"""Read-only dashboard: pages render, API shape, and the UI can never write state or trade."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import sqlite3
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from trading_system.ui import LOOPBACK_HOST, fmt, readonly
from trading_system.ui.app import NAV, create_app
from trading_system.ui.production import UiConfig

from .conftest import NOW

PAGES = [path for _, path, _ in NAV]
UI_DIR = Path(readonly.__file__).parent


def snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = (p.stat().st_size, p.stat().st_mtime_ns,
                                             hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def hit_everything(client: Any) -> None:
    for path in PAGES:
        assert client.get(path).status_code == 200, path
        assert client.get(path, headers={"X-Partial": "1"}).status_code == 200, path
    for key, _, _ in NAV:
        assert client.get(f"/api/{key}").status_code == 200, key
    client.get("/orders?market=IN&status=OPEN&q=ACU")
    client.get("/runs?run=daily-IN-1&severity=WARNING")


# ---------------------------------------------------------------------------- smoke: pages render


@pytest.mark.parametrize("path", PAGES)
def test_every_page_renders_with_paper_badge(client: Any, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "PAPER" in r.text and "READ-ONLY" in r.text
    assert "page could not be built" not in r.text
    assert 'id="charts-data"' in r.text
    json.loads(re.search(r'<script type="application/json" id="charts-data">(.*?)</script>', r.text, re.S).group(1))


def test_overview_shows_account_benchmark_and_schedule(client: Any) -> None:
    html = client.get("/").text
    # 718,454.90 cash + 1000 NIFTYBEES @ 284 (latest bar, newer than the 283 broker mark) = 1,002,454.90
    assert "₹10,02,455" in html
    assert "NIFTYBEES" in html
    assert "US paper account not started yet" in html
    assert "IST" in html
    assert "Kill switch" in html


def test_partial_refresh_returns_fragments_only(client: Any) -> None:
    r = client.get("/positions", headers={"X-Partial": "1"})
    assert 'id="content-fragment"' in r.text and 'id="status-fragment"' in r.text
    assert "<html" not in r.text


def test_positions_api(client: Any) -> None:
    data = client.get("/api/positions").json()
    (acct_in, acct_us) = data["accounts"]
    assert acct_in["exists"] and not acct_us["exists"]
    (pos,) = acct_in["positions"]
    assert pos["symbol"] == "NIFTYBEES" and pos["quantity"] == 1000
    assert pos["last"] == 284.0 and pos["price_source"] == "nse_bhavcopy"
    assert pos["unrealized"] == pytest.approx((284.0 - 281.5451) * 1000)
    assert pos["strategy"] == "IN-core" and pos["kind"] == "ETF"
    assert acct_in["equity"] == pytest.approx(718454.90 + 284000)


def test_orders_page_lifecycle_fills_and_filters(client: Any) -> None:
    data = client.get("/api/orders").json()
    assert {o["client_order_id"] for o in data["orders"]} == {"INcore-A", "INcore-B"}
    (pending,) = data["pending"]
    assert pending["client_order_id"] == "INcore-B" and pending["fill_day"] == "2026-11-09"
    assert pending["decision"]["approved"] is True
    (fill,) = data["fills"]
    assert fill["fees"] == 45.10 and fill["fee_items"]["stt"] == "28.15"
    filtered = client.get("/api/orders?status=FILLED").json()
    assert [o["client_order_id"] for o in filtered["orders"]] == ["INcore-A"]
    assert client.get("/api/orders?market=US").json()["orders"] == []
    assert [o["symbol"] for o in client.get("/api/orders?q=acu").json()["orders"]] == ["ACUTAAS"]
    html = client.get("/orders").text
    assert "Fill at open" in html and "accepted by broker" in html


def test_performance_and_risk_pages(client: Any) -> None:
    perf = client.get("/api/performance").json()
    m = perf["markets"][0]
    assert m["benchmark"] == "NIFTYBEES"
    assert m["benchmark_return"] == pytest.approx(284 / 280 - 1)
    assert perf["charts"]["mr-IN"]["type"] == "heatmap" and perf["charts"]["mr-IN"]["data"]
    risk = client.get("/api/risk").json()
    r_in = risk["markets"][0]
    assert r_in["approved"] == 1 and len(r_in["rejected"]) == 1
    assert r_in["skipped"][0]["symbol"] == "POWERINDIA"
    assert {lim["name"] for lim in r_in["limits"]} >= {"Gross exposure", "Largest position", "Positions"}
    assert "whole shares only" in client.get("/risk").text


def test_runs_page_shows_failure_retry_and_steps(client: Any) -> None:
    data = client.get("/api/runs").json()
    assert data["counts"] == {"succeeded": 1, "failed": 1}
    assert data["selected"]["run_id"] == "daily-IN-2" and len(data["steps"]) == 6
    assert all(r["attempts"] == 2 for r in data["retried"])
    assert data["charts"]["gantt"]["steps"][0]["name"] == "data_refresh"
    html = client.get("/runs?run=daily-IN-1").text
    assert "bhavcopy not published" in html
    failing = [j for j in data["maintenance"] if not j["ok"]]
    assert [j["name"] for j in failing] == ["disk_space"]


def test_source_coverage_and_action_review_on_risk_and_runs_pages(client: Any) -> None:
    risk = client.get("/api/risk").json()
    r_in = risk["markets"][0]
    assert r_in["sources"]["by_source"] == {"nse_official": 8, "yahoo": 1}
    assert r_in["sources"]["references"] == {"yahoo": 1, "nse_bhavcopy": 1}
    assert [i["symbol"] for i in r_in["reviews"]["pending"]] == ["ACUTAAS"] and r_in["reviews"]["frozen"] == 1
    assert [i["symbol"] for i in r_in["reviews"]["resolved"]] == ["NIFTYBEES"]
    states = {o["name"]: o["state"] for o in risk["optional_sources"]}
    assert states == {"tiingo": "not configured", "alpaca_data": "not configured", "sec_edgar": "configured"}
    html = client.get("/risk").text
    assert "Source coverage" in html and "nse_official" in html and "1 cross-check mismatch" in html
    assert "Corporate actions under review" in html and "Scheme of Arrangement - Demerger" in html
    assert "review-actions resolve --market IN" in html and "not configured" in html
    runs = client.get("/api/runs").json()
    assert runs["data_sources"]["IN"]["fallbacks"] == {"GOLDBEES": ["nse_official: split not verified"]}
    assert runs["data_sources"]["US"] is None
    html = client.get("/runs").text
    assert "Data sources" in html and "secrets set tiingo" in html and "served by a fallback" in html


def test_source_coverage_absent_for_legacy_runs(env: dict[str, Any]) -> None:
    from trading_system.ui.production import Production

    prod = Production(env["cfg"])
    runs = [{"run_id": "r1", "market": "IN", "session_date": "2026-11-06"}]
    steps = {"r1": [{"name": "data_refresh", "output": {"refreshed": 9}, "started_at": "x"}]}
    assert prod.source_coverage(runs, steps, "IN") is None
    rows = prod.optional_sources([None])
    assert {r["state"] for r in rows} == {"unknown (no run recorded it yet)"} and not any(r["configured"] for r in rows)


def test_research_page_labels_v2_archived_v1_and_backtests(client: Any) -> None:
    html = client.get("/research").text
    assert "V2 · current" in html and "V1 · archived" in html
    assert "BACKTEST" in html and "Hypothetical" in html
    data = client.get("/api/research").json()
    fw = data["forward"][0]
    acct = {a["name"]: a for a in fw["accounts"]}
    assert acct["stock_momentum"]["return"] == pytest.approx(0.02)
    assert acct["stock_momentum"]["excess"] == pytest.approx(0.015)
    assert fw["ledger_days"] == 2 and fw["trade_count"] == 1
    fws = {f["spec"]["key"]: f for f in data["forward"]}
    assert fws["us-forward"]["exists"] is False  # absent in the fixture
    assert fws["india-forward-v4"]["exists"] is False
    assert data["charts"]["bt-india-momentum"]["backtest"] is True


def test_research_page_shows_v4_forward_ledger_read_only(env: dict[str, Any], client: Any) -> None:
    fw = env["research"] / "india-forward-v4"
    vdir = fw / "versions" / "v4-20261112T020000-abc"
    vdir.mkdir(parents=True)
    (fw / "active.json").write_text(json.dumps({"version": vdir.name}), encoding="utf-8")
    (vdir / "manifest.json").write_text(json.dumps({"version": vdir.name, "sha256_config_and_code": "a" * 64,
                                                    "config": {"version_label": "v4", "capital_inr_per_account":
                                                               1000000}}), encoding="utf-8")
    marks = {"v4_regime_voltarget": 1010000.0, "v0_control": 1020000.0, "NIFTYBEES_buy_hold": 1005000.0}
    (vdir / "state.json").write_text(json.dumps({"freeze_date": "2026-11-11", "start_date": "2026-11-12",
                                                 "last_date": "2026-11-12", "pending": None, "accounts": {
                                                     n: {"cash": 0.0, "equity": v, "high": v, "units": {"X": 1}}
                                                     for n, v in marks.items()}}), encoding="utf-8")
    (vdir / "daily.csv").write_text("date,account,equity_inr\n" + "".join(
        f"2026-11-12,{n},{v}\n" for n, v in marks.items()), encoding="utf-8")
    before = {p: p.stat().st_mtime_ns for p in fw.rglob("*") if p.is_file()}
    html = client.get("/research").text
    assert "India V4 forward paper test" in html and "V4 · current" in html
    assert "V4 momentum + regime filter + vol target" in html and "V0 control (current momentum rules)" in html
    fwd = {f["spec"]["key"]: f for f in client.get("/api/research").json()["forward"]}["india-forward-v4"]
    acct = {a["name"]: a for a in fwd["accounts"]}
    assert acct["v4_regime_voltarget"]["return"] == pytest.approx(0.01)
    assert acct["v4_regime_voltarget"]["excess"] == pytest.approx(0.005)
    assert {p: p.stat().st_mtime_ns for p in fw.rglob("*") if p.is_file()} == before


def test_forward_returns_measured_from_starting_capital_not_first_daily_row(env: dict[str, Any], client: Any) -> None:
    """Regression: with one marked day the first daily row *is* the latest equity, so returns were 0.00%."""
    v2 = env["research"] / "india-forward" / "versions" / "v2-20261108T172659-abc"
    marks = {"stock_momentum": 1002315.19, "etf_dual_momentum": 988910.14, "NIFTYBEES_buy_hold": 998814.0}
    (v2 / "daily.csv").write_text("date,account,equity_inr\n" + "".join(
        f"2026-11-09,{n},{v}\n" for n, v in marks.items()), encoding="utf-8")
    state = json.loads((v2 / "state.json").read_text(encoding="utf-8"))
    state["freeze_date"] = "2026-11-08"
    for n, v in marks.items():
        state["accounts"][n].update(equity=v, high=max(v, 1000000.0))
    (v2 / "state.json").write_text(json.dumps(state), encoding="utf-8")

    for api in ("/api/research", "/api/overview"):
        fw = client.get(api).json()["forward"][0]
        acct = {a["name"]: a for a in fw["accounts"]}
        assert acct["stock_momentum"]["return"] == pytest.approx(0.0023152, abs=1e-6), api
        assert acct["etf_dual_momentum"]["return"] == pytest.approx(-0.0110899, abs=1e-6), api
        assert acct["NIFTYBEES_buy_hold"]["return"] == pytest.approx(-0.001186, abs=1e-6), api
        assert acct["stock_momentum"]["excess"] == pytest.approx(0.0023152 + 0.001186, abs=1e-6), api
    curve = client.get("/api/research").json()["charts"]["fw-india-forward"]["series"][0]["data"]
    assert curve[0] == ["2026-11-08", 100.0] and curve[1][1] == pytest.approx(100.2315, abs=1e-3)
    for path in ("/", "/research"):
        html = client.get(path).text
        assert "+0.23%" in html and "-1.11%" in html and "-0.12%" in html, path


def test_empty_state_everything_missing(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    cfg = UiConfig(environment="paper", mode="PAPER", state_dir=tmp_path / "state", report_dir=tmp_path / "reports",
                   research_dir=tmp_path / "honest-test")
    with TestClient(create_app(cfg, clock=lambda: NOW), base_url="http://127.0.0.1") as c:
        for path in PAGES:
            r = c.get(path)
            assert r.status_code == 200, path
            assert "page could not be built" not in r.text
        assert "No fills yet" in c.get("/orders").text
    assert not (tmp_path / "state").exists(), "the dashboard must never create state directories"


# ---------------------------------------------------------------------------- strictly read-only


def test_ui_never_writes_any_file(env: dict[str, Any], client: Any) -> None:
    before = snapshot(env["root"])
    hit_everything(client)
    assert snapshot(env["root"]) == before


def test_every_sqlite_connection_is_read_only(env: dict[str, Any], client: Any,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    real = sqlite3.connect

    def spy(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        calls.append((str(database), kwargs))
        return real(database, *args, **kwargs)

    monkeypatch.setattr(readonly.sqlite3, "connect", spy)
    hit_everything(client)
    assert len(calls) > 20
    for database, kwargs in calls:
        assert kwargs.get("uri") is True, database
        assert database.startswith("file:") and "?mode=ro" in database, database
        assert "mode=rw" not in database and "mode=rwc" not in database


def test_wal_database_read_without_creating_side_files(env: dict[str, Any], client: Any) -> None:
    db = env["state"] / "market_data.sqlite"
    assert readonly._is_wal(db)
    assert not Path(f"{db}-wal").exists() and not Path(f"{db}-shm").exists()
    assert "immutable=1" in readonly.ro_uri(db)
    assert client.get("/api/positions").json()["accounts"][0]["positions"][0]["last"] == 284.0
    assert not Path(f"{db}-wal").exists() and not Path(f"{db}-shm").exists()


@pytest.mark.parametrize("path", PAGES)
def test_builder_failure_renders_banner_not_500(client: Any, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    from trading_system.ui import pages

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("synthetic failure")

    for name in ("overview", "positions", "orders", "performance", "risk", "runs", "research_page"):
        monkeypatch.setattr(pages.Pages, name, boom)
    for headers in ({}, {"X-Partial": "1"}):
        r = client.get(path, headers=headers)
        assert r.status_code == 200, path
        assert "This page could not be built" in r.text and "synthetic failure" in r.text


def test_read_only_connection_rejects_writes(env: dict[str, Any]) -> None:
    db = env["state"] / "ops.sqlite"
    with readonly.connect_ro(db) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")
    with pytest.raises(FileNotFoundError), readonly.connect_ro(env["state"] / "missing.sqlite"):
        pass
    assert not (env["state"] / "missing.sqlite").exists()


def test_locked_database_degrades_gracefully(env: dict[str, Any], client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readonly, "BUSY_TIMEOUT_S", 0.05)
    holder = sqlite3.connect(env["state"] / "ops.sqlite", isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        r = client.get("/runs")
        assert r.status_code == 200
        assert "database busy" in r.text or "locked" in r.text
        assert client.get("/").status_code == 200
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_only_get_is_allowed(client: Any) -> None:
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        for path in ("/", "/orders", "/api/orders", "/api/overview"):
            r = client.request(method, path)
            assert r.status_code == 405, (method, path)
    app = client.app
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if methods:
            assert set(methods) <= {"GET", "HEAD"}, route


def test_security_headers_and_host_check(client: Any) -> None:
    r = client.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400


def test_ui_source_has_no_trading_or_write_paths() -> None:
    forbidden = re.compile(r"FileKillSwitch|\.engage\(|\.release\(|\.activate\(|\.reset\(|submit_order|cancel_order|"
                           r"place_order|\bINSERT\b|\bUPDATE\b|\bDELETE\b|\bDROP\b|mode=rw|write_text|write_bytes|"
                           r"\.unlink\(|mkdir\(|open\([^)]*[\"'][wa]")
    for path in UI_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not forbidden.search(text), f"{path.name}: {forbidden.search(text).group(0)}"
    js = (UI_DIR / "static" / "app.js").read_text(encoding="utf-8")
    assert 'method: "GET"' in js and not re.search(r"method:\s*\"(POST|PUT|PATCH|DELETE)\"", js)


# ---------------------------------------------------------------------------- launcher & CLI


def test_serve_binds_loopback_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import io

    import uvicorn

    from trading_system.ops.config import load_settings
    from trading_system.ui import server

    seen: dict[str, Any] = {}

    class FakeServer:
        def __init__(self, config: Any) -> None:
            seen["host"], seen["port"] = config.host, config.port
            self.started = True

        def run(self) -> None:
            seen["ran"] = True

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(server, "port_available", lambda port: True)
    settings = load_settings("paper", environ={"TS_HOME": str(tmp_path)}, validate_secrets=False)
    out = io.StringIO()
    assert server.serve(settings, out, port=8799, open_browser=False) == 0
    assert seen == {"host": "127.0.0.1", "port": 8799, "ran": True}
    assert LOOPBACK_HOST == "127.0.0.1"
    assert "READ-ONLY" in out.getvalue()
    assert list(tmp_path.iterdir()) == [], "launching the dashboard must not create var/ directories"


def test_cli_ui_refuses_busy_port_without_side_effects(tmp_path: Path) -> None:
    import io

    from trading_system.ops import cli

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        out = io.StringIO()
        code = cli.main(["--env", "paper", "ui", "--no-browser", "--port", str(port)], stdout=out,
                        environ={"TS_HOME": str(tmp_path), "TS__SECRETS__USE_KEYRING": "false"})
    assert code == 1 and "already in use" in out.getvalue()
    assert list(tmp_path.iterdir()) == []
    out = io.StringIO()
    assert cli.main(["ui", "--port", "70000"], stdout=out, environ={"TS_HOME": str(tmp_path)}) == 3


# ---------------------------------------------------------------------------- formatting


def test_indian_and_usd_formatting() -> None:
    assert fmt.group_indian("1000000") == "10,00,000"
    assert fmt.money(12345678.9, "INR") == "₹1,23,45,678.90"
    assert fmt.money(-1500, "INR", 0) == "-₹1,500"
    assert fmt.money(1234567.5, "USD") == "$1,234,567.50"
    assert fmt.compact(12500000, "INR") == "₹1.25 Cr"
    assert fmt.compact(1000000, "INR") == "₹10.00 L"
    assert fmt.compact(125000, "USD") == "$125.0K"
    assert fmt.pct(0.0123) == "+1.23%" and fmt.pct(-0.5, 0) == "-50%"
    assert fmt.ist("2026-11-08T13:30:00+00:00") == "08 Nov 2026, 19:00 IST"
    assert fmt.fmt_day_iso("2026-11-08T20:00:00+00:00") == "2026-11-09"
    assert fmt.money(None) == "—" and fmt.money(1, None) == "1.00"


@pytest.mark.parametrize("boundary", [False, True])
def test_oversized_jsonl_shows_the_newest_rows(tmp_path: Path, boundary: bool) -> None:
    path = tmp_path / "kill_switch_audit.jsonl"
    rows = [json.dumps({"n": i, "pad": "x" * 40}) + "\n" for i in range(200)]
    path.write_text("".join(rows), encoding="utf-8", newline="\n")
    data = path.read_bytes()
    limit = len("".join(rows[-50:]).encode()) + (0 if boundary else 7)  # window starts on / inside a line
    issues = readonly.Issues()
    out = readonly.read_jsonl(path, issues=issues, limit=limit)
    assert len(data) > limit
    assert [r["n"] for r in out] == list(range(150, 200))
    assert any("newest rows" in i["message"] for i in issues.items) and not any(
        "unparsable" in i["message"] for i in issues.items)
