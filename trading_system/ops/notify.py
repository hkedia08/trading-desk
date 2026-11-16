"""Notifiers (console, file, email, webhook) and the alert policy layer.

Every notifier implements ``trading_system.core.interfaces.Notifier``
(``send(level, title, body)``). :class:`CompositeNotifier` isolates channel
failures so one broken channel never blocks the others or the pipeline.
"""

from __future__ import annotations

import json
import logging
import smtplib
import ssl
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any, TextIO

from trading_system.core.clock import utc_now
from trading_system.core.interfaces import Notifier

from .config import ConfigError, SecretProvider, Settings
from .logging_setup import redactor

log = logging.getLogger("trading_system.ops.notify")

LEVEL_ORDER = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
_SAFE_URL_PREFIXES = ("https://", "http://localhost", "http://127.0.0.1")


def level_value(level: str) -> int:
    return LEVEL_ORDER.get(level.upper(), 20)


class ConsoleNotifier:
    def __init__(self, stream: TextIO | None = None) -> None:
        self.stream = stream

    def send(self, level: str, title: str, body: str) -> None:
        out = self.stream or sys.stderr
        out.write(f"[{level.upper()}] {title}\n")
        if body:
            out.write("".join(f"    {line}\n" for line in body.splitlines()))
        out.flush()


class FileNotifier:
    """Append alerts as JSON lines (an audit trail of everything alerted)."""

    def __init__(self, path: Path, *, clock: Callable[[], datetime] = utc_now) -> None:
        self.path = Path(path)
        self._clock = clock

    def send(self, level: str, title: str, body: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": self._clock().isoformat(), "level": level.upper(),
                                 "title": title, "body": body}, ensure_ascii=False) + "\n")


class EmailNotifier:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        sender: str,
        recipients: Sequence[str],
        username: str | None = None,
        password: str | None = None,
        use_tls: bool = True,
        use_ssl: bool = False,
        timeout: float = 20.0,
        smtp_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not recipients:
            raise ValueError("EmailNotifier requires at least one recipient")
        self.host, self.port, self.sender = host, port, sender
        self.recipients = list(recipients)
        self.username, self.password = username, password
        self.use_tls, self.use_ssl, self.timeout = use_tls, use_ssl, timeout
        self._factory = smtp_factory or (smtplib.SMTP_SSL if use_ssl else smtplib.SMTP)

    def build_message(self, level: str, title: str, body: str) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = f"[{level.upper()}] {title}"[:250]
        msg["From"] = self.sender
        msg["To"] = ", ".join(self.recipients)
        msg.set_content(body or title)
        return msg

    def send(self, level: str, title: str, body: str) -> None:
        msg = self.build_message(level, title, body)
        kwargs: dict[str, Any] = {"timeout": self.timeout}
        if self.use_ssl:
            kwargs["context"] = ssl.create_default_context()
        with self._factory(self.host, self.port, **kwargs) as smtp:
            if self.use_tls and not self.use_ssl:
                smtp.starttls(context=ssl.create_default_context())
            if self.username and self.password:
                smtp.login(self.username, self.password)
            smtp.send_message(msg)


class WebhookNotifier:
    """POST JSON to a webhook. ``format``: generic | slack | teams."""

    def __init__(self, url: str, *, format: str = "generic", timeout: float = 10.0, retries: int = 2,
                 opener: Callable[..., Any] | None = None, sleep: Callable[[float], None] = time.sleep,
                 source: str = "trading-system") -> None:
        if not url.startswith(_SAFE_URL_PREFIXES):
            raise ValueError("webhook URL must be https (http only for localhost)")
        self.url, self.format, self.timeout, self.retries = url, format, timeout, retries
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep
        self.source = source

    def payload(self, level: str, title: str, body: str) -> dict[str, Any]:
        if self.format == "slack":
            return {"text": f"*[{level.upper()}] {title}*\n{body}".strip()}
        if self.format == "teams":
            return {"@type": "MessageCard", "@context": "https://schema.org/extensions",
                    "summary": title, "title": f"[{level.upper()}] {title}", "text": body.replace("\n", "<br>")}
        return {"source": self.source, "level": level.upper(), "title": title, "body": body,
                "ts": utc_now().isoformat()}

    def send(self, level: str, title: str, body: str) -> None:
        data = json.dumps(self.payload(level, title, body)).encode("utf-8")
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(self.url, data=data, method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": "trading-system-ops/1"})
            try:
                with self._open(req, timeout=self.timeout) as resp:
                    status = int(getattr(resp, "status", 200))
                    if 200 <= status < 300:
                        return
                    raise OSError(f"webhook returned HTTP {status}")
            except Exception as exc:
                last = exc
                if attempt < self.retries:
                    self._sleep(min(2 ** attempt, 30))
        raise OSError(f"webhook delivery failed after {self.retries + 1} attempts: {last}")


class LevelFilter:
    def __init__(self, inner: Notifier, min_level: str) -> None:
        self.inner, self.min_level = inner, min_level.upper()

    def send(self, level: str, title: str, body: str) -> None:
        if level_value(level) >= level_value(self.min_level):
            self.inner.send(level, title, body)


class CompositeNotifier:
    """Fan out to all channels; log and swallow per-channel errors."""

    def __init__(self, notifiers: Sequence[Notifier], *, fallback: TextIO | None = None) -> None:
        self.notifiers = list(notifiers)
        self.fallback = fallback
        self.failures: list[tuple[str, str]] = []

    def send(self, level: str, title: str, body: str) -> None:
        title, body = redactor().redact(title), redactor().redact(body)  # never send/store a known secret
        delivered = 0
        for n in self.notifiers:
            name = type(getattr(n, "inner", n)).__name__
            try:
                n.send(level, title, body)
                delivered += 1
            except Exception as exc:
                self.failures.append((name, str(exc)))
                log.error("notifier %s failed: %s", name, exc, extra={"notifier": name})
        if self.notifiers and delivered == 0:
            out = self.fallback or sys.stderr
            out.write(f"[ALL NOTIFIERS FAILED][{level.upper()}] {title}\n{body}\n")


class MemoryNotifier:
    """Test/demo notifier collecting messages."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str, str]] = []

    def send(self, level: str, title: str, body: str) -> None:
        self.messages.append((level.upper(), title, body))


def build_notifier(settings: Settings, secrets: SecretProvider | None = None, *,
                   stream: TextIO | None = None, strict: bool = True) -> CompositeNotifier:
    """Build configured channels. ``strict=False`` skips channels whose secrets are missing (with a warning)."""
    n = settings.notifications
    secrets = secrets or settings.secret_provider()
    channels: list[Notifier] = []
    for ch in n.channels:
        try:
            channels.append(_build_channel(ch, settings, secrets, stream))
        except (ConfigError, ValueError) as exc:
            if strict:
                raise
            log.warning("notification channel %s disabled: %s", ch, exc)
    return CompositeNotifier(channels)


def _build_channel(ch: str, settings: Settings, secrets: SecretProvider, stream: TextIO | None) -> Notifier:
    n = settings.notifications
    if ch == "console":
        return LevelFilter(ConsoleNotifier(stream), n.min_level)
    if ch == "file":
        return LevelFilter(FileNotifier(n.file_path), n.min_level)
    if ch == "email":
        e = n.email
        return LevelFilter(EmailNotifier(
            host=e.smtp_host, port=e.smtp_port, sender=e.sender, recipients=e.recipients,
            username=secrets.get(e.username_secret) or e.sender, password=secrets.require(e.password_secret),
            use_tls=e.use_tls, use_ssl=e.use_ssl, timeout=e.timeout_seconds,
        ), max(n.min_level, e.min_level, key=level_value))
    if ch == "webhook":
        w = n.webhook
        return LevelFilter(WebhookNotifier(
            secrets.require(w.url_secret), format=w.format, timeout=w.timeout_seconds, retries=w.retries,
            source=f"trading-system/{settings.environment}",
        ), max(n.min_level, w.min_level, key=level_value))
    raise ConfigError(f"unknown channel {ch}")  # pragma: no cover - guarded by config validation


class AlertManager:
    """Alert policy: consistent titles, severity and event persistence."""

    def __init__(self, notifier: Notifier, *, environment: str, store: Any = None) -> None:
        self.notifier = notifier
        self.environment = environment
        self.store = store

    def _title(self, market: str | None, text: str) -> str:
        parts = [f"[{self.environment.upper()}]"]
        if market:
            parts.append(f"[{market}]")
        return " ".join([*parts, text])

    def _emit(self, category: str, level: str, market: str | None, title: str, body: str,
              run_id: str | None = None, details: Mapping[str, Any] | None = None) -> None:
        red = redactor()
        title, body = red.redact(title), red.redact(body)
        details = {k: red.redact(v) if isinstance(v, str) else v for k, v in (details or {}).items()}
        if self.store is not None:
            try:
                self.store.record_event(category, level, title, market=market, run_id=run_id,
                                        details=dict(details or {}))
            except Exception as exc:  # never let persistence block alerting
                log.error("failed to persist alert event: %s", exc)
        self.notifier.send(level, self._title(market, title), body)

    def failure(self, *, market: str | None, run_id: str | None, step: str | None, error: BaseException | str,
                session_date: Any = None) -> None:
        body = f"run_id: {run_id}\nsession: {session_date}\nstep: {step}\nerror: {error}"
        self._emit("failure", "ERROR", market, f"Run failed at step '{step}'", body, run_id,
                   {"step": step, "error": str(error), "type": type(error).__name__})

    def kill_switch(self, *, active: bool, reason: str, actor: str | None = None, market: str | None = None,
                    run_id: str | None = None) -> None:
        state = "ENGAGED" if active else "released"
        self._emit("kill_switch", "CRITICAL" if active else "WARNING", market, f"Kill switch {state}",
                   f"reason: {reason}\nby: {actor}", run_id, {"active": active, "reason": reason, "actor": actor})

    def kill_switch_blocked(self, *, market: str, run_id: str, reason: str | None) -> None:
        self._emit("kill_switch", "WARNING", market, "Trading halted by kill switch; orders not sent",
                   f"run_id: {run_id}\nreason: {reason}", run_id, {"reason": reason})

    def risk_breach(self, *, market: str, run_id: str | None, message: str,
                    details: Mapping[str, Any] | None = None) -> None:
        body = message + ("\n" + json.dumps(dict(details), default=str, indent=2) if details else "")
        self._emit("risk", "WARNING", market, "Risk check breach", body, run_id, details)

    def data_quality(self, *, market: str, run_id: str | None, passed: bool, issues: Sequence[str],
                     details: Mapping[str, Any] | None = None) -> None:
        if passed:
            if self.store is not None:
                self.store.record_event("data_quality", "INFO", "Data quality passed", market=market,
                                        run_id=run_id, details={"issues": list(issues), **dict(details or {})})
            return
        body = "\n".join(f"- {i}" for i in issues) or "no details"
        self._emit("data_quality", "ERROR", market, "Data quality gate FAILED; trading skipped", body, run_id,
                   {"issues": list(issues), **dict(details or {})})

    def target_quality(self, *, market: str, run_id: str | None, withheld: Mapping[str, str],
                       details: Mapping[str, Any]) -> None:
        """Quality check of the strategy's buy targets (event; WARNING alert only if a target is withheld)."""
        payload = {"issues": [f"{s}: {r}" for s, r in withheld.items()], **dict(details)}
        if not withheld:
            if self.store is not None:
                self.store.record_event("data_quality", "INFO", "Target data quality passed", market=market,
                                        run_id=run_id, details=payload)
            return
        body = ("Strategy targets withheld (no order; strategy selection unchanged):\n"
                + "\n".join(f"- {s}: {r}" for s, r in withheld.items()))
        self._emit("data_quality", "WARNING", market, f"{len(withheld)} target(s) withheld: data quality",
                   body, run_id, payload)

    def data_pending(self, *, market: str, run_id: str | None, session_date: Any, reason: str,
                     retry_every: Any, cutoff: Any) -> None:
        """Official post-close data not published yet: sent once per session (run key), not per retry."""
        body = (f"session: {session_date}\nreason: {reason}\n"
                f"Retrying automatically every {retry_every} until {cutoff}. No orders were sent. "
                "If the data never appears, a 'missed run' alert follows after the cutoff.")
        self._emit("data_pending", "WARNING", market, f"Waiting for official data for session {session_date}",
                   body, run_id, {"session_date": str(session_date), "reason": reason,
                                  "retry_every": str(retry_every), "cutoff": str(cutoff)})

    def broker_unavailable(self, *, market: str, run_id: str | None, session_date: Any, reason: str,
                           cutoff: Any) -> None:
        """A daily run skipped because its broker is unavailable: sent once per session, not per retry."""
        body = (f"session: {session_date}\nreason: {reason}\n"
                f"No orders were sent and nothing switched to another broker. The run is retried on every "
                f"scheduler tick until {cutoff}; after that the session is not traded.")
        self._emit("broker_unavailable", "WARNING", market, f"Run skipped: broker unavailable for session "
                   f"{session_date}", body, run_id, {"session_date": str(session_date), "reason": reason,
                                                     "cutoff": str(cutoff)})

    def reconcile_break(self, *, market: str, run_id: str | None, breaks: Sequence[str]) -> None:
        self._emit("reconcile", "ERROR", market, "Reconciliation breaks detected",
                   "\n".join(f"- {b}" for b in breaks), run_id, {"breaks": list(breaks)})

    def daily_summary(self, *, market: str, run_id: str, summary: Mapping[str, Any]) -> None:
        lines: list[str] = []
        for k, v in summary.items():
            if k == "skipped_targets" and isinstance(v, list):
                lines.append(f"{k}:")
                lines += [f"  - {r.get('symbol')}: {r.get('reason')}" if isinstance(r, Mapping) else f"  - {r}"
                          for r in v]
            else:
                lines.append(f"{k}: {v}")
        level = "INFO" if summary.get("status") in (None, "succeeded") else "WARNING"
        self._emit("summary", level, market, f"Daily summary {summary.get('session_date', '')}".strip(),
                   "\n".join(lines), run_id, dict(summary))

    def info(self, title: str, body: str = "", *, market: str | None = None) -> None:
        self._emit("info", "INFO", market, title, body)

    def maintenance(self, level: str, title: str, body: str = "", *, market: str | None = None,
                    details: Mapping[str, Any] | None = None) -> None:
        """Housekeeping alerts (calendar sync, rate staleness, missed runs, disk/backup)."""
        self._emit("maintenance", level.upper(), market, title, body, None, details)
