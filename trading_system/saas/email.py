"""Pluggable outbound transactional email (Azure Communication Services, Resend, SMTP).

Outbound email is off unless ``EMAIL_PROVIDER`` (``acs``, ``resend`` or ``smtp``), a valid ``EMAIL_FROM``
and all required provider credentials are configured. Partial or invalid configuration fails closed and logs
only variable names, never credentials. Uses ``oidc.http`` and stdlib ``smtplib`` / ``hmac`` / ``hashlib``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
import json
import logging
import re
import smtplib
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
from typing import Any
from urllib.parse import urlsplit

from .oidc import http

log = logging.getLogger("trading_system.saas")

EMAIL_PROVIDERS = frozenset({"acs", "resend", "smtp"})
ACS_API_PATH = "/emails:send?api-version=2023-03-31"
HTTP_TIMEOUT_S = 15.0
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


class EmailError(Exception):
    """Safe outbound email error. Never contains provider keys, passwords or connection strings."""


def validate_email(value: str | None) -> str | None:
    """Return a clean single email address, or ``None`` if invalid."""
    if not isinstance(value, str):
        return None
    addr = value.strip()
    if not addr or len(addr) > 254 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in addr):
        return None
    return addr if _EMAIL_RE.fullmatch(addr) else None


def _validate_from(value: str) -> tuple[str, str] | None:
    """Validate ``EMAIL_FROM`` (plain address or ``Display Name <addr@domain>``); returns ``(full, addr)``."""
    raw = value.strip()
    if not raw or len(raw) > 320 or "\r" in raw or "\n" in raw:
        return None
    _, addr = parseaddr(raw)
    clean = validate_email(addr)
    if clean is None:
        return None
    return raw, clean


def _parse_acs_connection_string(value: str) -> tuple[str, str] | None:
    """Parse ``endpoint=https://...;accesskey=...`` into ``(endpoint, base64_key)``."""
    parts: dict[str, str] = {}
    for segment in value.strip().split(";"):
        if not segment.strip():
            continue
        key, sep, val = segment.partition("=")
        if sep:
            parts[key.strip().lower()] = val.strip()
    endpoint = parts.get("endpoint", "").rstrip("/")
    key = parts.get("accesskey", "")
    if not endpoint or not key:
        return None
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
        return None
    try:
        decoded = base64.b64decode(key, validate=True)
    except (ValueError, binascii.Error):
        return None
    if not decoded:
        return None
    return endpoint, key


@dataclass(frozen=True)
class EmailConfig:
    provider: str
    from_header: str
    from_address: str
    # ACS
    acs_endpoint: str = ""
    acs_access_key: str = ""
    # Resend
    resend_api_key: str = ""
    # SMTP
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_tls: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> EmailConfig | None:
        """``None`` unless ``EMAIL_PROVIDER`` + ``EMAIL_FROM`` + valid provider credentials are present."""
        raw_provider = env.get("EMAIL_PROVIDER", "").strip().lower()
        if not raw_provider:
            return None
        if raw_provider not in EMAIL_PROVIDERS:
            log.warning("Email stays disabled: missing or invalid settings: EMAIL_PROVIDER (acs|resend|smtp)")
            return None
        problems: list[str] = []
        sender = _validate_from(env.get("EMAIL_FROM", ""))
        if sender is None:
            problems.append("EMAIL_FROM")
        if raw_provider == "acs":
            acs_raw = env.get("ACS_EMAIL_CONNECTION_STRING", "").strip()
            acs = _parse_acs_connection_string(acs_raw) if acs_raw else None
            if acs is None:
                problems.append("ACS_EMAIL_CONNECTION_STRING")
            if problems or sender is None or acs is None:
                log.warning("Email stays disabled: missing or invalid settings: %s", ", ".join(problems))
                return None
            return cls(
                provider="acs", from_header=sender[0], from_address=sender[1],
                acs_endpoint=acs[0], acs_access_key=acs[1],
            )
        if raw_provider == "resend":
            api_key = env.get("RESEND_API_KEY", "").strip()
            if not api_key:
                problems.append("RESEND_API_KEY")
            if problems or sender is None:
                log.warning("Email stays disabled: missing or invalid settings: %s", ", ".join(problems))
                return None
            return cls(provider="resend", from_header=sender[0], from_address=sender[1], resend_api_key=api_key)
        # SMTP
        host = env.get("SMTP_HOST", "").strip()
        user = env.get("SMTP_USERNAME", "").strip()
        password = env.get("SMTP_PASSWORD", "").strip()
        port_raw = env.get("SMTP_PORT", "587").strip() or "587"
        try:
            port = int(port_raw)
        except ValueError:
            port = -1
        tls_raw = env.get("SMTP_TLS", "1").strip()
        if not host or any(c.isspace() for c in host):
            problems.append("SMTP_HOST")
        if not 1 <= port <= 65535:
            problems.append("SMTP_PORT")
        if not user:
            problems.append("SMTP_USERNAME")
        if not password:
            problems.append("SMTP_PASSWORD")
        if tls_raw not in ("0", "1"):
            problems.append("SMTP_TLS")
        if problems or sender is None:
            log.warning("Email stays disabled: missing or invalid settings: %s", ", ".join(problems))
            return None
        return cls(
            provider="smtp", from_header=sender[0], from_address=sender[1],
            smtp_host=host, smtp_port=port, smtp_username=user, smtp_password=password, smtp_tls=(tls_raw != "0"),
        )


def sign_acs_request(
    endpoint: str,
    access_key: str,
    path_and_query: str,
    body: bytes,
    *,
    now: float | None = None,
) -> dict[str, str]:
    """Compute Azure Communication Services HMAC-SHA256 authentication headers."""
    parsed = urlsplit(endpoint)
    host = parsed.netloc
    x_ms_date = formatdate(timeval=time.time() if now is None else now, usegmt=True)
    content_hash = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
    string_to_sign = f"POST\n{path_and_query}\n{x_ms_date};{host};{content_hash}"
    secret = base64.b64decode(access_key)
    signature = base64.b64encode(
        hmac.new(secret, string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    return {
        "host": host,
        "x-ms-date": x_ms_date,
        "x-ms-content-sha256": content_hash,
        "Authorization": f"HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature={signature}",
        "Content-Type": "application/json",
    }


def _clean_header(value: str, max_len: int = 200) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())[:max_len]


def format_refresh_digest(
    plan_name: str,
    kind: str,
    title: str,
    body: str,
    public_origin: str,
) -> tuple[str, str, str]:
    """Format a plain-text and HTML scheduled-refresh digest email."""
    workspace_url = f"{public_origin.rstrip('/')}/workspace"
    safe_subject = _clean_header(f"[Trading Desk] {title}")
    plain = (
        f"{title}\n\n"
        f"{body}\n\n"
        f"Plan: {plan_name}\n"
        f"Open your workspace: {workspace_url}\n\n"
        "Hypothetical paper research only — no broker connection, orders or investment advice.\n"
        "Your holdings CSV stays on your device and is never included in emails.\n"
        "Turn off email digests anytime in Workspace -> Preferences & privacy.\n"
    )
    accent = "#ff8e99" if kind == "paused" else "#edb969"
    html_body = (
        '<!doctype html><html><body style="margin:0;padding:24px;background:#101113;color:#f3f1ec;'
        'font-family:system-ui,-apple-system,Segoe UI,Arial,sans-serif;line-height:1.55;">'
        '<div style="max-width:560px;margin:0 auto;background:#181a1d;border:1px solid #34373d;'
        'border-radius:12px;padding:24px;">'
        f'<p style="margin:0 0 8px;font-size:11px;font-weight:700;letter-spacing:.12em;color:{accent};">'
        "TRADING DESK · SCHEDULED RESEARCH REFRESH</p>"
        f'<h1 style="margin:0 0 12px;font-size:20px;color:#f3f1ec;">{html.escape(title)}</h1>'
        f'<p style="margin:0 0 16px;font-size:14px;color:#c5c5c7;">{html.escape(body)}</p>'
        f'<p style="margin:0 0 20px;"><a href="{html.escape(workspace_url, quote=True)}" '
        'style="display:inline-block;padding:10px 18px;border-radius:8px;background:#edb969;color:#241a0d;'
        'font-weight:600;text-decoration:none;">Open Workspace</a></p>'
        '<p style="margin:0;font-size:12px;color:#a4a6ad;border-top:1px solid #2a2d32;padding-top:12px;">'
        "Hypothetical paper research only · no broker connection, orders or advice. Holdings CSVs stay on your "
        "device. Turn off digests in Workspace → Preferences &amp; privacy.</p>"
        "</div></body></html>"
    )
    return safe_subject, plain, html_body


class EmailSender:
    """Delivers transactional emails via ACS, Resend or SMTP."""

    def __init__(
        self,
        cfg: EmailConfig,
        *,
        transport: http.BaseTransport | None = None,
        smtp_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self._transport = transport
        self._smtp_factory = smtp_factory
        self.clock = clock

    def send(self, to: str, subject: str, text: str, html_body: str | None = None) -> dict[str, Any]:
        recipient = validate_email(to)
        if recipient is None:
            raise EmailError("Invalid recipient email address.")
        clean_subject = _clean_header(subject)
        if not clean_subject:
            raise EmailError("Email subject is required.")
        if self.cfg.provider == "acs":
            return self._send_acs(recipient, clean_subject, text, html_body)
        if self.cfg.provider == "resend":
            return self._send_resend(recipient, clean_subject, text, html_body)
        return self._send_smtp(recipient, clean_subject, text, html_body)

    def _send_acs(self, to: str, subject: str, text: str, html_body: str | None) -> dict[str, Any]:
        content: dict[str, str] = {"subject": subject, "plainText": text}
        if html_body:
            content["html"] = html_body
        payload = {
            "senderAddress": self.cfg.from_address,
            "content": content,
            "recipients": {"to": [{"address": to}]},
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = sign_acs_request(self.cfg.acs_endpoint, self.cfg.acs_access_key, ACS_API_PATH, body, now=self.clock())
        try:
            with http.Client(timeout=HTTP_TIMEOUT_S, transport=self._transport) as client:
                resp = client.post(f"{self.cfg.acs_endpoint}{ACS_API_PATH}", headers=headers, content=body)
        except Exception as exc:
            raise EmailError("Could not reach Azure Communication Services email endpoint.") from exc
        if not 200 <= resp.status_code < 300:
            raise EmailError(f"Email delivery rejected by ACS (HTTP {resp.status_code}).")
        return {"provider": "acs", "status": resp.status_code}

    def _send_resend(self, to: str, subject: str, text: str, html_body: str | None) -> dict[str, Any]:
        payload: dict[str, Any] = {"from": self.cfg.from_header, "to": [to], "subject": subject, "text": text}
        if html_body:
            payload["html"] = html_body
        try:
            with http.Client(timeout=HTTP_TIMEOUT_S, transport=self._transport) as client:
                resp = client.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {self.cfg.resend_api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
        except Exception as exc:
            raise EmailError("Could not reach Resend email API.") from exc
        if not 200 <= resp.status_code < 300:
            raise EmailError(f"Email delivery rejected by Resend (HTTP {resp.status_code}).")
        return {"provider": "resend", "status": resp.status_code}

    def _send_smtp(self, to: str, subject: str, text: str, html_body: str | None) -> dict[str, Any]:
        msg = EmailMessage()
        msg["From"] = self.cfg.from_header
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate(timeval=self.clock(), usegmt=True)
        msg.set_content(text)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        try:
            if self._smtp_factory is not None:
                conn = self._smtp_factory(self.cfg.smtp_host, self.cfg.smtp_port, timeout=HTTP_TIMEOUT_S)
            elif self.cfg.smtp_tls and self.cfg.smtp_port == 465:
                conn = smtplib.SMTP_SSL(
                    self.cfg.smtp_host, self.cfg.smtp_port, timeout=HTTP_TIMEOUT_S,
                    context=ssl.create_default_context(),
                )
            else:
                conn = smtplib.SMTP(self.cfg.smtp_host, self.cfg.smtp_port, timeout=HTTP_TIMEOUT_S)
            with conn as smtp:
                if self.cfg.smtp_tls and self.cfg.smtp_port != 465:
                    smtp.starttls(context=ssl.create_default_context())
                smtp.login(self.cfg.smtp_username, self.cfg.smtp_password)
                smtp.send_message(msg)
        except Exception as exc:
            raise EmailError("SMTP email delivery failed.") from exc
        return {"provider": "smtp", "status": 250}
