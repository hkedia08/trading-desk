"""Read-only dashboard: pages render, API shape, and the UI can never write state or trade."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from trading_system.ui import LOOPBACK_HOST, fmt, readonly
from trading_system.ui.app import NAV, create_app
from trading_system.ui.production import UiConfig

from .conftest import NOW

PAGES = [path for _, path, _, _ in NAV]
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
    for key, _, _, _ in NAV:
        assert client.get(f"/api/{key}").status_code == 200, key
    client.get("/orders?market=IN&status=OPEN&q=ACU")
    client.get("/runs?run=daily-IN-1&severity=WARNING")


# ---------------------------------------------------------------------------- smoke: pages render


@pytest.mark.parametrize("path", PAGES)
def test_every_page_renders_with_paper_badge(client: Any, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "READ-ONLY" in r.text
    if path == "/":
        assert "YOUR ACTUAL HOLDINGS" in r.text
        assert "SIMULATED · NO REAL MONEY" not in r.text
    else:
        assert "PAPER" in r.text and "SIMULATED · NO REAL MONEY" in r.text
    assert "◆ <b>TRADING</b>DESK" in r.text
    assert re.search(r"<title>[^<]*Trading Desk[^<]*</title>", r.text)
    assert "page could not be built" not in r.text
    assert 'id="charts-data"' in r.text
    json.loads(re.search(r'<script type="application/json" id="charts-data">(.*?)</script>', r.text, re.S).group(1))


def test_overview_shows_account_benchmark_and_schedule(client: Any) -> None:
    html = client.get("/paper").text
    # 718,454.90 cash + 1000 NIFTYBEES @ 284 (latest bar, newer than the 283 broker mark) = 1,002,454.90
    assert "₹10,02,455" in html
    assert "NIFTYBEES" in html
    assert "US account not started yet" in html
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


def test_missing_broker_db_values_oms_ledger_not_cash_only(env: dict[str, Any]) -> None:
    from fastapi.testclient import TestClient

    (env["state"] / "markets" / "IN" / "paper_broker.sqlite").unlink()
    with TestClient(create_app(env["cfg"], clock=lambda: NOW), base_url="http://127.0.0.1") as client:
        data = client.get("/api/positions").json()
    acct_in = data["accounts"][0]
    assert acct_in["exists"]
    assert [(p["symbol"], p["quantity"]) for p in acct_in["positions"]] == [("NIFTYBEES", 1000)]
    assert acct_in["equity"] == pytest.approx(718454.90 + 284000)
    assert "valued from the OMS ledger" in json.dumps(data["issues"])


def test_later_quote_does_not_rewrite_recorded_equity_day(env: dict[str, Any]) -> None:
    from trading_system.ui.pages import Pages
    from trading_system.ui.production import Production
    from trading_system.ui.research import Research

    pages = Pages(Production(env["cfg"], clock=lambda: NOW), Research(env["cfg"]))
    s = {"series": {"portfolio:paper": [("2026-11-05", 95.0), ("2026-11-06", 100.0)]},
         "settled_through": "2026-11-06", "positions": [{"last_as_of": "2026-11-09"}], "equity": 120.0,
         "exists": True, "benchmark": None, "start_day": "2026-11-05", "benchmark_history": []}
    port, _, recorded = pages._curves(readonly.Issues(), "IN", s)
    assert recorded == 2
    assert port == [("2026-11-05", 95.0), ("2026-11-06", 100.0), ("2026-11-09", 120.0)]


def test_order_search_is_case_insensitive(client: Any) -> None:
    for q in ("INcore-A", "incore-a", "INCORE-A"):
        data = client.get(f"/api/orders?q={q}").json()
        assert [o["client_order_id"] for o in data["orders"]] == ["INcore-A"], q
        assert [f["client_order_id"] for f in data["fills"]] == ["INcore-A"], q


def test_order_totals_cover_rows_beyond_display_limit(env: dict[str, Any]) -> None:
    from fastapi.testclient import TestClient

    from trading_system.ui.pages import ROW_LIMIT

    extra = ROW_LIMIT + 1
    oms = sqlite3.connect(env["state"] / "markets" / "IN" / "oms.sqlite")
    try:
        order_json = oms.execute("SELECT order_json FROM orders WHERE client_order_id = 'INcore-A'").fetchone()[0]
        inst_json = oms.execute("SELECT instrument_json FROM fills WHERE fill_key = 'f1'").fetchone()[0]
        for i in range(extra):
            coid = f"INbulk-{i:04d}"
            ts = f"2026-11-0{1 + i % 5}T0{i % 10}:00:00+00:00"
            oms.execute("INSERT INTO orders (client_order_id, strategy_id, symbol, order_json, status, "
                        "broker_order_id, filled_qty, avg_fill_price, attempts, reasons_json, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (coid, "IN-core", "NIFTYBEES", order_json, "FILLED", f"paper-{i}", 1, "100", 1, "[]", ts, ts))
            oms.execute("INSERT INTO fills (fill_key, client_order_id, broker_order_id, instrument_json, side, "
                        "quantity, price, fees, filled_at, realized_pnl, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (f"fb-{i}", coid, f"paper-{i}", inst_json, "BUY", 1, "100", "1", ts, "0", ts))
        oms.commit()
    finally:
        oms.close()

    with TestClient(create_app(env["cfg"], clock=lambda: NOW), base_url="http://127.0.0.1") as client:
        data = client.get("/api/orders").json()
        html = client.get("/orders").text
    assert len(data["orders"]) == ROW_LIMIT and len(data["fills"]) == ROW_LIMIT
    assert data["order_count"] == extra + 2 and data["fill_count"] == extra + 1
    assert data["totals"]["fees"] == pytest.approx(45.10 + extra * 1.0)
    assert data["totals"]["buy"] == pytest.approx(281.5 * 1000 + extra * 100.0)
    assert f"showing the newest {ROW_LIMIT} of {extra + 2}" in html
    assert f"showing the newest {ROW_LIMIT} of {extra + 1}" in html


def test_performance_and_risk_pages(client: Any) -> None:
    perf = client.get("/api/performance").json()
    m = perf["markets"][0]
    assert m["benchmark"] == "NIFTYBEES"
    assert perf["charts"]["eq-IN"]["series"][0]["name"] == "Portfolio"
    assert m["benchmark_return"] == pytest.approx(284 / 280 - 1)
    assert perf["charts"]["mr-IN"]["type"] == "heatmap" and perf["charts"]["mr-IN"]["data"]
    risk = client.get("/api/risk").json()
    r_in = risk["markets"][0]
    assert r_in["approved"] == 1 and len(r_in["rejected"]) == 1
    assert r_in["skipped"][0]["symbol"] == "POWERINDIA"
    assert {lim["name"] for lim in r_in["limits"]} >= {"Gross exposure", "Largest position", "Positions"}
    assert "whole shares only" in client.get("/risk").text


def test_risk_page_ignores_string_skipped_on_non_rebalance_days(env: dict[str, Any], client: Any) -> None:
    """Regression: non-rebalance order_planning outputs {"skipped": "no targets"} (str), not a list."""
    ops = sqlite3.connect(env["state"] / "ops.sqlite")
    try:
        for i in range(6):
            day = f"2026-11-{10 + i:02d}"
            rid = f"daily-IN-noop-{i}"
            ts = f"{day}T14:00:00+00:00"
            ops.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, f"daily:IN:{day}:PAPER", "daily", "IN", day, "PAPER", "succeeded",
                 ts, ts, ts, "h", 3 + i, 0, 0, None, json.dumps({"targets": 0})),
            )
            ops.execute(
                "INSERT INTO steps VALUES (?,?,?,?,?,?,?,?,?)",
                (rid, 0, "order_planning", "succeeded", ts, ts, 10, None, json.dumps({"skipped": "no targets"})),
            )
        ops.commit()
    finally:
        ops.close()

    r_in = client.get("/api/risk").json()["markets"][0]
    assert [row["symbol"] for row in r_in["skipped"]] == ["POWERINDIA"]
    html = client.get("/risk").text
    assert "POWERINDIA" in html and "whole shares only" in html


def test_weekend_charts_use_last_marked_session(env: dict[str, Any]) -> None:
    from fastapi.testclient import TestClient

    app = create_app(env["cfg"], clock=lambda: datetime(2026, 11, 7, 12, tzinfo=UTC))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        perf = client.get("/api/performance").json()
        for chart in ("eq-IN", "dd-IN"):
            for series in perf["charts"][chart]["series"]:
                assert all(point[0] <= "2026-11-06" for point in series["data"])
        assert all(point[0] <= "2026-11-06" for point in perf["charts"]["pnl-IN"]["data"])


@pytest.mark.parametrize("risk_hwm", [900000.0, 1100000.0])
def test_drawdown_gauge_matches_summary_hwm(env: dict[str, Any], monkeypatch: Any, risk_hwm: float) -> None:
    from trading_system.ui.pages import Pages
    from trading_system.ui.production import Production
    from trading_system.ui.research import Research

    prod = Production(env["cfg"], clock=lambda: NOW)
    monkeypatch.setattr(prod, "risk_state", lambda issues, market: {"high_water_mark": risk_hwm})
    summary = prod.summary(readonly.Issues(), "IN")
    pages = Pages(prod, Research(env["cfg"]))
    gauge = next(row for row in pages._limit_usage("IN", summary, summary["risk"], {})
                 if row.get("short") == "Drawdown")
    assert gauge["value"] == pytest.approx(max(0.0, -summary["drawdown"]))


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
    assert fws["india-forward-lv"]["exists"] is False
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
    for path in ("/paper", "/research"):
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
        assert "research —" in c.get("/paper").text  # a missing research repository is shown as "—", never an error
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

    for name in ("overview", "positions", "orders", "performance", "risk", "runs", "research_page", "lab_page"):
        monkeypatch.setattr(pages.Pages, name, boom)
    for headers in ({}, {"X-Partial": "1"}):
        r = client.get(path, headers=headers)
        assert r.status_code == 200, path
        if path == "/":
            assert "YOUR ACTUAL HOLDINGS" in r.text and "synthetic failure" not in r.text
        else:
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


def test_only_stateless_planner_has_post_route(client: Any) -> None:
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        for path in ("/", "/orders", "/api/orders", "/api/overview"):
            r = client.request(method, path)
            assert r.status_code == 405, (method, path)
    app = client.app
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if getattr(route, "path", None) == "/api/lab/ai/draft":
            assert methods == {"POST"}
            assert client.post(route.path, json={}).status_code == 503
        elif methods:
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
    trading_only = re.compile(r"FileKillSwitch|\.engage\(|\.release\(|\.activate\(|\.reset\(|submit_order|"
                              r"cancel_order|place_order|TradingMode\.LIVE")
    for path in UI_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if path.name == "demo_seed.py":
            # Offline synthetic demo seeder writes only into a dedicated demo dir; never trades or touches kill switch.
            assert not trading_only.search(text), f"{path.name}: {trading_only.search(text).group(0)}"
            continue
        assert "demo_seed" not in text, f"{path.name} must not import demo_seed"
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


# ---------------------------------------------------------------------------- trading-desk views


def test_desk_has_gauges_blotter_treemap_and_runs_timeline(client: Any) -> None:
    data = client.get("/api/overview").json()
    m_in = data["markets"][0]
    assert [g["short"] for g in m_in["gauges"]] == ["Gross exposure", "Single name", "Cash", "Drawdown", "Daily loss"]
    cash = next(g for g in m_in["gauges"] if g["short"] == "Cash")
    assert cash["kind"] == "floor" and cash["value"] == pytest.approx(718454.90 / (718454.90 + 284000))
    assert m_in["concentration"]["count"] == 1 and m_in["concentration"]["top10"] == pytest.approx(284000 / 1002454.90)
    tm = data["charts"]["tm-IN"]
    assert tm["type"] == "treemap" and tm["data"][0]["name"] == "NIFTYBEES"
    assert data["charts"]["uw-IN"]["type"] == "line" and data["charts"]["runs-tl"]["lanes"] == ["IN"]
    assert {o["client_order_id"] for o in data["blotter"]} == {"INcore-A", "INcore-B"}
    html = client.get("/paper").text
    for text in ("Order blotter", "Underwater", "Holdings map", "Maintenance jobs", "SEPARATE RESEARCH LEDGERS",
                 "Data freshness", 'data-countdown="', 'data-clock="Asia/Kolkata"', 'data-clock="America/New_York"'):
        assert text in html, text


def test_positions_days_held_exposure_groups_and_concentration(client: Any) -> None:
    data = client.get("/api/positions").json()
    (pos,) = data["accounts"][0]["positions"]
    assert pos["opened"] == "2026-11-06" and pos["days_held"] == 3  # opening fill 06 Nov, now 09 Nov (IST)
    assert pos["group"] == "NIFTYBEES · Nifty 50"
    sec = data["charts"]["sec-IN"]
    assert sec["type"] == "hbar" and [d["name"] for d in sec["data"]] == ["NIFTYBEES · Nifty 50", "Cash"]
    assert data["accounts"][0]["concentration"]["effective_n"] == pytest.approx(1.0)
    html = client.get("/positions").text
    assert "Days held" in html and "Top-10 weight" in html and "Holdings map" in html


def test_us_stocks_grouped_by_gics_sector(env: dict[str, Any]) -> None:
    from trading_system.ui.production import Production

    path = env["state"] / "reference" / "US" / "sp500" / "sp500-current.csv"
    path.parent.mkdir(parents=True)
    path.write_text("Symbol,Security,GICS Sector\nBRK.B,Berkshire,Financials\nMU,Micron,Information Technology\n",
                    encoding="utf-8")
    prod = Production(env["cfg"], clock=lambda: NOW)
    sectors = prod.sectors(readonly.Issues(), "US")
    assert sectors["MU"] == "Information Technology" and sectors["BRK-B"] == "Financials"
    assert prod.exposure_group("US", "MU", "Stock", sectors) == "Information Technology"
    assert prod.exposure_group("US", "ZZZ", "Stock", sectors) == "Stocks · sector n/a"
    assert prod.exposure_group("US", "XLE", "ETF", sectors) == "XLE · Energy"
    assert prod.sectors(readonly.Issues(), "IN") == {}


def test_pnl_direction_is_never_colour_only(client: Any) -> None:
    html = client.get("/positions").text
    # unrealised P&L of the NIFTYBEES position (+₹2,454.90): arrow + sign + colour class
    assert re.search(r'class="pos"><span class="arr" aria-hidden="true">▲</span>\+₹2,455', html)
    assert "▼" in client.get("/research").text  # negative forward-test returns carry a down arrow


class _FakeNse:
    """Weekday 09:15-15:30 IST sessions; complete at the close."""

    def __init__(self) -> None:
        from zoneinfo import ZoneInfo

        self.tz = ZoneInfo("Asia/Kolkata")

    def session_hours(self, d: Any) -> Any:
        from datetime import time

        from trading_system.data.calendars import SessionHours

        return SessionHours(time(9, 15), time(15, 30)) if d.weekday() < 5 else None

    def holiday_name(self, d: Any) -> str | None:
        return None

    def sessions(self, start: Any, end: Any) -> list[Any]:
        from datetime import timedelta

        out, d = [], start
        while d <= end:
            if d.weekday() < 5:
                out.append(d)
            d += timedelta(days=1)
        return out

    def last_completed_session(self, now: Any) -> Any:
        from datetime import datetime, timedelta

        d = now.astimezone(self.tz).date()
        while True:
            hours = self.session_hours(d)
            if hours and now >= datetime.combine(d, hours.close, tzinfo=self.tz):
                return d
            d -= timedelta(days=1)


def test_exchange_sessions_and_price_freshness_from_the_calendar(env: dict[str, Any]) -> None:
    import time
    from types import SimpleNamespace

    from trading_system.core.models import Market
    from trading_system.ui.production import Production

    prod = Production(env["cfg"], clock=lambda: NOW)  # Mon 09 Nov 2026, 15:00 IST: NSE open
    assert prod.market_sessions()["IN"]["sessions"] == []  # no calendar: nothing is guessed
    prod._calendar = (time.monotonic(), SimpleNamespace(calendars={Market.IN: _FakeNse()}))
    sessions = prod.market_sessions()
    first = sessions["IN"]["sessions"][0]
    assert (first["date"], first["open"], first["close"]) == ("2026-11-09", "2026-11-09T03:45:00+00:00",
                                                              "2026-11-09T10:00:00+00:00")
    assert sessions["IN"]["exchange"] == "NSE" and sessions["US"]["sessions"] == []
    issues = readonly.Issues()
    fresh = prod.freshness(issues, "IN", prod.account(issues, "IN"))
    # prices are from Fri 06 Nov, the latest completed session (Monday's is still trading)
    assert fresh["latest_session"] == "2026-11-06" and fresh["sessions_behind"] == 0 and fresh["level"] == "ok"
    later = Production(env["cfg"], clock=lambda: NOW.replace(day=11, hour=12))  # Wed 11 Nov, after the close
    later._calendar = prod._calendar
    fresh = later.freshness(issues, "IN", later.account(issues, "IN"))
    assert fresh["latest_session"] == "2026-11-11" and fresh["sessions_behind"] == 3 and fresh["level"] == "bad"
    assert fresh["stale"] == ["NIFTYBEES"]


def test_page_cache_reuses_until_state_changes(env: dict[str, Any], client: Any) -> None:
    first = client.get("/api/positions").json()["accounts"][0]["cash"]
    assert client.get("/api/positions").json()["accounts"][0]["cash"] == first == pytest.approx(718454.90)
    conn = sqlite3.connect(env["state"] / "markets" / "IN" / "paper_broker.sqlite")
    conn.execute("UPDATE meta SET value = '700000.00' WHERE key = 'cash'")  # test fixture only
    conn.commit()
    conn.close()
    assert client.get("/api/positions").json()["accounts"][0]["cash"] == pytest.approx(700000.00)


def test_snapshot_cache_semantics() -> None:
    from trading_system.ui.cache import SnapshotCache

    now = [0.0]
    cache = SnapshotCache(clock=lambda: now[0])
    calls: list[int] = []

    def compute(iss: readonly.Issues) -> int:
        calls.append(1)
        iss.add("src", "partial data")
        return len(calls)

    issues = readonly.Issues()
    assert cache.get("k", ("a",), compute, issues, ttl=10) == 1
    replay = readonly.Issues()
    assert cache.get("k", ("a",), compute, replay, ttl=10) == 1 and replay.items == issues.items  # hit + issues
    assert cache.get("k", ("b",), compute, None, ttl=10) == 2  # inputs changed
    now[0] = 11.0
    assert cache.get("k", ("b",), compute, None, ttl=10) == 3  # expired

    def busy(iss: readonly.Issues) -> int:
        iss.busy.add("db")
        return 0

    cache.get("x", (), busy, None, ttl=10)
    assert cache.get("x", (), lambda iss: 7, None, ttl=10) == 7  # results from a locked database are not cached


def test_terminal_chrome_shortcuts_density_and_server_timing(client: Any) -> None:
    r = client.get("/paper")
    for _key, _path, _label, hotkey in NAV:
        assert f'data-hotkey="{hotkey}"' in r.text
    assert 'id="density-toggle"' in r.text and 'id="help"' in r.text and 'id="chrome-data"' in r.text
    assert "page;dur=" in r.headers["server-timing"]
    assert client.get("/healthz").json()["read_only"] is True
    assert not re.search(r"<form[^>]*method=\"?post", r.text, re.I)
    assert "<button" not in re.sub(r'<div class="tools">.*?</div>', "", r.text, flags=re.S)  # only view toggles


def test_no_external_assets_or_fonts() -> None:
    texts = [p.read_text(encoding="utf-8") for p in (UI_DIR / "templates").glob("*.html")]
    texts += [(UI_DIR / "static" / n).read_text(encoding="utf-8") for n in ("app.css", "app.js", "theme.js")]
    for text in texts:
        assert not re.search(r"<(?!a\b)[a-z]+\b[^>]*\b(src|href)=\"(https?:)?//", text, re.I)
        assert "@import" not in text and "@font-face" not in text and "fonts.googleapis" not in text


def test_freshness_is_unknown_without_a_calendar_and_page_cache_is_bounded(env: dict[str, Any], client: Any) -> None:
    from trading_system.ui.cache import SnapshotCache
    from trading_system.ui.production import Production

    prod = Production(env["cfg"], clock=lambda: NOW)  # no exchange calendar: staleness is not measured
    issues = readonly.Issues()
    fresh = prod.freshness(issues, "IN", prod.account(issues, "IN"))
    assert fresh["latest_session"] is None and fresh["level"] == "unknown"
    panel = client.get("/paper").text.split("Data freshness")[1].split("</section>")[0]
    assert "current" not in panel and "lamp-unknown" in panel

    cache = SnapshotCache(max_entries=3)
    for i in range(10):
        cache.get(("orders", (str(i),)), (), lambda iss, i=i: i, None, ttl=60)
    assert len(cache) == 3 and len(cache._locks) <= 3
    assert cache.get(("orders", ("9",)), (), lambda iss: -1, None, ttl=60) == 9  # newest kept


def test_nse_sessions_follow_the_ist_date_not_the_utc_hour(env: dict[str, Any]) -> None:
    import time
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from trading_system.core.models import Market
    from trading_system.ui.production import Production

    now = [datetime(2026, 11, 8, 18, 10, tzinfo=UTC)]  # Sun 23:40 IST
    prod = Production(env["cfg"], clock=lambda: now[0])
    prod._calendar = (time.monotonic(), SimpleNamespace(calendars={Market.IN: _FakeNse()}))
    assert prod.market_sessions()["IN"]["holiday"] == "weekend"
    now[0] = datetime(2026, 11, 8, 18, 40, tzinfo=UTC)  # Mon 00:10 IST, same UTC hour
    assert prod.market_sessions()["IN"]["holiday"] is None


def test_lv_forward_ledger_card_shows_dashes_before_the_first_marked_day(env: dict[str, Any], client: Any) -> None:
    fw = env["research"] / "india-forward-lv"
    vdir = fw / "versions" / "lv-20261116T182517-abc"
    vdir.mkdir(parents=True)
    (fw / "active.json").write_text(json.dumps({"version": vdir.name}), encoding="utf-8")
    (vdir / "manifest.json").write_text(json.dumps({"version": vdir.name, "sha256_config_and_code": "b" * 64,
                                                    "config": {"version_label": "lv", "capital_inr_per_account":
                                                               1000000}}), encoding="utf-8")
    accounts = {n: {"cash": 1000000.0, "equity": 1000000.0, "high": 1000000.0, "units": {}, "marks": {}}
                for n in ("lv_low_volatility", "v0_control", "NIFTYBEES_buy_hold")}
    (vdir / "state.json").write_text(json.dumps({
        "freeze_date": "2026-11-16", "start_date": None, "last_date": None, "accounts": accounts,
        "pending": {"signal_date": "2026-11-16", "fill_date": "2026-11-17",
                    "weights": {"lv_low_volatility": {"A": 0.5}}}}),
        encoding="utf-8")
    (vdir / "daily.csv").write_text("date,account,equity_inr\n", encoding="utf-8")
    before = {p: p.stat().st_mtime_ns for p in fw.rglob("*") if p.is_file()}

    fwd = {f["spec"]["key"]: f for f in client.get("/api/research").json()["forward"]}["india-forward-lv"]
    assert fwd["label"] == "LV · current" and fwd["marked"] is False and not fwd["series"]
    acct = {a["name"]: a for a in fwd["accounts"]}
    assert set(acct) == {"lv_low_volatility", "v0_control", "NIFTYBEES_buy_hold"}
    assert all(a["return"] is None and a["excess"] is None and a["drawdown"] is None for a in acct.values())
    for path in ("/paper", "/research"):
        html = client.get(path).text
        card = html.split("India LV forward paper test (low volatility)")[1].split('<div class="sm">')[0]
        assert "LV low-volatility factor" in card and "first fill at the 17 Nov 2026 open" in card, path
        assert "0.00%" not in card and "—" in card, path
    assert {p: p.stat().st_mtime_ns for p in fw.rglob("*") if p.is_file()} == before
