from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from trading_system.ops.config import ConfigError, load_settings
from trading_system.ops.killswitch import FileKillSwitch, Heartbeat, atomic_write_json
from trading_system.ops.logging_setup import (
    JsonFormatter,
    RedactingFilter,
    TextFormatter,
    configure_logging,
    current_context,
    log_context,
)
from trading_system.ops.notify import (
    AlertManager,
    CompositeNotifier,
    ConsoleNotifier,
    EmailNotifier,
    FileNotifier,
    LevelFilter,
    MemoryNotifier,
    WebhookNotifier,
    build_notifier,
)
from trading_system.ops.state import StateStore

from .conftest import Clock, base_env

# --------------------------------------------------------------------------- kill switch / heartbeat


def test_kill_switch_engage_release_history(tmp_path: Path) -> None:
    ks = FileKillSwitch(tmp_path / "ks.json", audit_path=tmp_path / "ks_audit.jsonl")
    assert not ks.is_active() and ks.state().reason is None
    st = ks.engage("broker outage", actor="ops@host")
    assert st.active and ks.kill_switch_active() and ks.state().changed_by == "ops@host"
    ks.release("resolved")
    assert not ks.is_active()
    events = [json.loads(line)["event"] for line in (tmp_path / "ks_audit.jsonl").read_text().splitlines()]
    assert events == ["kill_switch_activated", "kill_switch_reset"]
    with pytest.raises(ValueError, match="reason"):
        ks.engage("  ")


def test_kill_switch_is_shared_with_risk_engine_latch(tmp_path: Path) -> None:
    from trading_system.risk.kill_switch import KillSwitch

    ks = FileKillSwitch(tmp_path / "ks.json", flag_path=tmp_path / "KILL")
    risk_view = KillSwitch(tmp_path / "ks.json", tmp_path / "KILL")
    risk_view.activate("portfolio drawdown", actor="risk_engine", source="portfolio")
    assert ks.is_active() and ks.state().reason == "portfolio drawdown"
    ks.release("reconciled and reviewed", actor="ops")
    assert not risk_view.is_active()
    (tmp_path / "KILL").write_text("operator flag", encoding="utf-8")
    assert risk_view.is_active() and ks.is_active()
    (tmp_path / "KILL").unlink()
    assert ks.is_active(), "flag-file activation must stay latched until an explicit reset"


def test_kill_switch_fails_safe_on_corruption(tmp_path: Path) -> None:
    p = tmp_path / "ks.json"
    p.write_text("{not json", encoding="utf-8")
    ks = FileKillSwitch(p)
    assert ks.is_active() and "failing closed" in (ks.state().reason or "")
    ks.engage("recover")  # writing over a corrupt file works
    assert ks.state().reason == "recover"


def test_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    atomic_write_json(tmp_path / "a" / "x.json", {"a": 1})
    assert [p.name for p in (tmp_path / "a").iterdir()] == ["x.json"]


def test_heartbeat_health(tmp_path: Path) -> None:
    clock = Clock(datetime(2026, 11, 6, tzinfo=UTC))
    hb = Heartbeat(tmp_path / "hb.json", clock=clock)
    assert not hb.check(timedelta(minutes=5)).ok
    hb.beat("idle", run_id="r1")
    assert hb.read()["run_id"] == "r1"  # type: ignore[index]
    clock.advance(minutes=4)
    assert hb.check(timedelta(minutes=5)).ok
    clock.advance(minutes=2)
    st = hb.check(timedelta(minutes=5))
    assert not st.ok and "stale" in st.message
    hb.beat("failed", error="boom")
    assert "boom" in hb.check(timedelta(minutes=5)).message
    (tmp_path / "hb.json").write_text("{}", encoding="utf-8")
    assert "malformed" in hb.check(timedelta(minutes=5)).message


# --------------------------------------------------------------------------- notifiers


def test_console_and_file_notifiers(tmp_path: Path) -> None:
    buf = io.StringIO()
    ConsoleNotifier(buf).send("warning", "Title", "line1\nline2")
    assert buf.getvalue() == "[WARNING] Title\n    line1\n    line2\n"
    f = tmp_path / "logs" / "alerts.jsonl"
    fn = FileNotifier(f, clock=lambda: datetime(2026, 1, 1, tzinfo=UTC))
    fn.send("ERROR", "t1", "b1")
    fn.send("INFO", "t2", "")
    rows = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    assert [r["title"] for r in rows] == ["t1", "t2"] and rows[0]["level"] == "ERROR"


class FakeSMTP:
    instances: ClassVar[list[FakeSMTP]] = []

    def __init__(self, host: str, port: int, **kw: Any) -> None:
        self.host, self.port, self.kw = host, port, kw
        self.calls: list[str] = []
        self.sent: list[Any] = []
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *a: Any) -> None:
        self.calls.append("quit")

    def starttls(self, **kw: Any) -> None:
        self.calls.append("starttls")

    def login(self, u: str, p: str) -> None:
        self.calls.append(f"login:{u}")

    def send_message(self, msg: Any) -> None:
        self.sent.append(msg)


def test_email_notifier() -> None:
    FakeSMTP.instances.clear()
    n = EmailNotifier(host="smtp.x", port=587, sender="a@x.com", recipients=["b@x.com", "c@x.com"],
                      username="a@x.com", password="pw", smtp_factory=FakeSMTP)
    n.send("error", "Run failed", "details")
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.x", 587)
    assert smtp.calls == ["starttls", "login:a@x.com", "quit"]
    msg = smtp.sent[0]
    assert msg["Subject"] == "[ERROR] Run failed" and msg["To"] == "b@x.com, c@x.com"
    assert msg.get_content().strip() == "details"
    ssl_n = EmailNotifier(host="h", port=465, sender="a@x.com", recipients=["b@x.com"], use_ssl=True,
                          use_tls=False, smtp_factory=FakeSMTP)
    ssl_n.send("INFO", "t", "")
    assert "context" in FakeSMTP.instances[-1].kw and FakeSMTP.instances[-1].calls == ["quit"]
    with pytest.raises(ValueError):
        EmailNotifier(host="h", port=1, sender="a@x.com", recipients=[])


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *a: Any) -> None:
        return None


def test_webhook_payloads_and_retries() -> None:
    requests: list[Any] = []
    outcomes: list[Any] = [OSError("down"), FakeResponse(500), FakeResponse(204)]

    def opener(req: Any, timeout: float) -> Any:
        requests.append(req)
        o = outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o

    sleeps: list[float] = []
    wh = WebhookNotifier("https://hooks.example/x", retries=2, opener=opener, sleep=sleeps.append)
    wh.send("ERROR", "t", "b")
    assert len(requests) == 3 and sleeps == [1, 2]
    body = json.loads(requests[0].data)
    assert body["level"] == "ERROR" and body["title"] == "t"
    assert requests[0].get_header("Content-type") == "application/json"

    failing = WebhookNotifier("https://h", retries=1, opener=lambda r, timeout: FakeResponse(500), sleep=lambda s: None)
    with pytest.raises(OSError, match="after 2 attempts"):
        failing.send("INFO", "t", "b")
    assert WebhookNotifier("https://h", format="slack").payload("INFO", "t", "b") == {"text": "*[INFO] t*\nb"}
    teams = WebhookNotifier("https://h", format="teams").payload("INFO", "t", "a\nb")
    assert teams["@type"] == "MessageCard" and teams["text"] == "a<br>b"
    with pytest.raises(ValueError, match="https"):
        WebhookNotifier("http://evil.example/x")
    WebhookNotifier("http://localhost:8080/x")


def test_level_filter_and_composite_isolation() -> None:
    mem = MemoryNotifier()
    LevelFilter(mem, "WARNING").send("INFO", "skip", "")
    LevelFilter(mem, "WARNING").send("ERROR", "keep", "")
    assert [m[1] for m in mem.messages] == ["keep"]

    class Boom:
        def send(self, level: str, title: str, body: str) -> None:
            raise RuntimeError("smtp down")

    ok = MemoryNotifier()
    comp = CompositeNotifier([Boom(), ok])
    comp.send("ERROR", "x", "y")
    assert ok.messages and comp.failures == [("Boom", "smtp down")]
    fallback = io.StringIO()
    CompositeNotifier([Boom()], fallback=fallback).send("ERROR", "lost", "body")
    assert "ALL NOTIFIERS FAILED" in fallback.getvalue()


def test_build_notifier_from_settings(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text("[notifications]\nchannels = ['console', 'file', 'email', 'webhook']\nmin_level = 'INFO'\n"
                   "[notifications.email]\nsmtp_host = 's'\nsender = 'a@x.com'\nrecipients = ['b@x.com']\n"
                   "min_level = 'ERROR'\n", encoding="utf-8")
    env = base_env(tmp_path, TS_SMTP_PASSWORD="pw-1234", TS_WEBHOOK_URL="https://hook.example/abc")
    s = load_settings(config_file=cfg, environ=env)
    comp = build_notifier(s, s.secret_provider(env), stream=io.StringIO())
    kinds = [(type(n.inner).__name__, n.min_level) for n in comp.notifiers]  # type: ignore[attr-defined]
    assert kinds == [("ConsoleNotifier", "INFO"), ("FileNotifier", "INFO"), ("EmailNotifier", "ERROR"),
                     ("WebhookNotifier", "WARNING")]
    with pytest.raises(ConfigError, match="TS_WEBHOOK_URL"):
        build_notifier(s, s.secret_provider({"TS_SMTP_PASSWORD": "x"}))


def test_alert_manager_titles_and_events(tmp_path: Path) -> None:
    mem = MemoryNotifier()
    store = StateStore(tmp_path / "s.sqlite")
    am = AlertManager(mem, environment="paper", store=store)
    am.failure(market="IN", run_id="r1", step="risk", error=ValueError("bad"))
    am.kill_switch(active=True, reason="manual", actor="me")
    am.kill_switch(active=False, reason="ok")
    am.risk_breach(market="US", run_id="r2", message="2 rejected", details={"rejected": [1, 2]})
    am.data_quality(market="IN", run_id="r1", passed=False, issues=["stale bars"])
    am.data_quality(market="IN", run_id="r1", passed=True, issues=[])
    am.reconcile_break(market="IN", run_id="r1", breaks=["qty mismatch SPY"])
    am.daily_summary(market="IN", run_id="r1", summary={"session_date": "2026-11-06", "status": "succeeded"})
    am.daily_summary(market="IN", run_id="r1", summary={"status": "failed"})
    am.info("hello")
    levels_titles = [(lvl, t) for lvl, t, _ in mem.messages]
    assert levels_titles[0] == ("ERROR", "[PAPER] [IN] Run failed at step 'risk'")
    assert levels_titles[1] == ("CRITICAL", "[PAPER] Kill switch ENGAGED")
    assert levels_titles[2][0] == "WARNING"
    assert "Data quality gate FAILED" in levels_titles[4][1]
    assert levels_titles[6] == ("INFO", "[PAPER] [IN] Daily summary 2026-11-06")
    assert levels_titles[7][0] == "WARNING"
    assert len(mem.messages) == 9  # passing data quality is recorded but not notified
    cats = [e.category for e in store.events(limit=100)]
    assert cats.count("data_quality") == 2 and "summary" in cats and "risk" in cats

    class BrokenStore:
        def record_event(self, *a: Any, **k: Any) -> None:
            raise RuntimeError("db locked")

    mem2 = MemoryNotifier()
    AlertManager(mem2, environment="paper", store=BrokenStore()).info("still delivered")
    assert mem2.messages


# --------------------------------------------------------------------------- logging


def _record(msg: str = "hello", **extra: Any) -> logging.LogRecord:
    rec = logging.makeLogRecord({"name": "trading_system.x", "levelname": "INFO", "levelno": 20, "msg": msg})
    for k, v in extra.items():
        setattr(rec, k, v)
    return rec


def test_json_formatter_with_context_and_extras() -> None:
    with log_context(run_id="r1", market="IN"):
        with log_context(step="risk", ignored=None):
            assert current_context() == {"run_id": "r1", "market": "IN", "step": "risk"}
            out = json.loads(JsonFormatter().format(_record(orders=3)))
        assert "step" not in current_context()
    assert out["msg"] == "hello" and out["run_id"] == "r1" and out["step"] == "risk" and out["orders"] == 3
    assert out["level"] == "INFO" and out["ts"].endswith("+00:00")
    try:
        raise ValueError("bad")
    except ValueError:
        import sys
        rec = _record()
        rec.exc_info = sys.exc_info()
    out = json.loads(JsonFormatter().format(rec))
    assert out["exc_type"] == "ValueError" and "bad" in out["exc"]
    with log_context(run_id="r9"):
        txt = TextFormatter().format(_record())
    assert "INFO" in txt and "run_id=r9" in txt


def test_redaction_and_configure_logging(tmp_path: Path) -> None:
    f = RedactingFilter(["supersecret", "abc"])
    assert f.secrets == ["supersecret"]
    rec = _record("token=%s", detail="has supersecret inside")
    rec.args = ("supersecret",)
    f.filter(rec)
    assert rec.getMessage() == "token=***" and rec.detail == "has *** inside"  # type: ignore[attr-defined]

    stream = io.StringIO()
    logger = configure_logging(level="DEBUG", log_file=tmp_path / "l" / "app.jsonl", stream=stream,
                               secrets=["p@ssw0rd!"])
    configure_logging(level="DEBUG", log_file=tmp_path / "l" / "app.jsonl", stream=stream, secrets=["p@ssw0rd!"])
    assert len([h for h in logger.handlers if getattr(h, "_trading_system_ops", False)]) == 2  # idempotent
    logging.getLogger("trading_system.ops.test").info("login with p@ssw0rd!")
    for h in logger.handlers:
        h.flush()
    line = json.loads(stream.getvalue().strip().splitlines()[-1])
    assert line["msg"] == "login with ***"
    assert "p@ssw0rd!" not in (tmp_path / "l" / "app.jsonl").read_text(encoding="utf-8")
    configure_logging(json_format=False, console=True, stream=stream)
    logging.getLogger("trading_system.ops.test").warning("plain")
    assert "WARNING  trading_system.ops.test: plain" in stream.getvalue()


def test_secret_lookups_are_redacted_from_logs_tracebacks_and_alerts() -> None:
    from trading_system import secrets as ts_secrets
    from trading_system.broker.credentials import get_secret
    from trading_system.ops.logging_setup import redactor

    fake = "FAKE-tiingo-0123456789abcdef"
    fake_broker = "FAKE-kite-token-ABCDEFGHIJ"
    assert ts_secrets.lookup("tiingo", environ={"TS_TIINGO_API_KEY": fake}, use_keyring=False) == fake
    assert get_secret("KITE_ACCESS_TOKEN", env={"KITE_ACCESS_TOKEN": fake_broker}, use_keyring=False) == fake_broker
    ts_secrets.note_secret_value("12345")  # too short: would mask common substrings
    assert fake in redactor().secrets and fake_broker in redactor().secrets and "12345" not in redactor().secrets

    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    log = logging.getLogger("trading_system.ops.test")
    log.info("token %s and %s", fake, fake_broker, extra={"url": f"https://x/?k={fake}"})
    try:
        raise RuntimeError(f"HTTP 401 for https://api.example/?token={fake}")
    except RuntimeError:
        log.exception("fetch failed")
    for h in logging.getLogger("trading_system").handlers:
        h.flush()
    text = stream.getvalue()
    assert fake not in text and fake_broker not in text and "HTTP 401" in text and text.count("***") >= 4

    notifier = MemoryNotifier()
    AlertManager(CompositeNotifier([notifier]), environment="paper").info(f"key {fake}", f"body {fake_broker}")
    assert notifier.messages == [("INFO", "[PAPER] key ***", "body ***")]


def test_redacting_filter_never_raises_on_bad_format_args() -> None:
    f = RedactingFilter(["FAKE-secret-value"])
    rec = logging.LogRecord("trading_system.x", logging.INFO, __file__, 1, "%d items", ("FAKE-secret-value",), None)
    assert f.filter(rec) and "FAKE-secret-value" not in rec.getMessage()
