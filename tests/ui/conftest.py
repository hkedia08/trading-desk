"""Fixture state for the read-only dashboard: databases built with the production schemas."""
# ruff: noqa: E501  (fixture rows read best on one line)

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trading_system.broker.paper import _SCHEMA as BROKER_SCHEMA
from trading_system.data.store import _SCHEMA as BARS_SCHEMA
from trading_system.oms.store import _SCHEMA as OMS_SCHEMA
from trading_system.ops.state import _SCHEMA as OPS_SCHEMA
from trading_system.ui.production import UiConfig

NOW = datetime(2026, 11, 9, 9, 30, tzinfo=UTC)  # 15:00 IST


def _db(path: Path, schema: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(schema)
    return conn


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def build_state(root: Path) -> Path:
    """A small but complete IN account (one filled buy, one pending order); no US state."""
    state = root / "var" / "paper" / "state"
    ops = _db(state / "ops.sqlite", OPS_SCHEMA)
    summary = {"orders_sent": 2, "equity": "1001500.00", "targets_skipped": 1}
    ops.executemany("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        ("daily-IN-1", "daily:IN:2026-11-06:PAPER", "daily", "IN", "2026-11-06", "PAPER", "failed",
         "2026-11-06T13:30:05+00:00", "2026-11-06T13:30:53+00:00", "2026-11-06T13:30:53+00:00", "h", 1, 0, 0,
         "DataUnavailableError: bhavcopy not published", json.dumps({"failed_step": "data_refresh"})),
        ("daily-IN-2", "daily:IN:2026-11-06:PAPER", "daily", "IN", "2026-11-06", "PAPER", "succeeded",
         "2026-11-06T14:00:00+00:00", "2026-11-06T14:02:00+00:00", "2026-11-06T14:02:00+00:00", "h", 2, 0, 1,
         None, json.dumps(summary)),
    ])
    sources = {"by_source": {"nse_official": 8, "yahoo": 1},
               "cross_check_issues": {"ACUTAAS": "WARN: yahoo close differs 0.6% on 2026-11-05"},
               "secondary_checks": {}, "fallbacks": {"GOLDBEES": ["nse_official: split not verified"]},
               "configured": {"tiingo": "not configured", "alpaca_data": "not configured", "sec_edgar": "configured"},
               "instruments": {"NIFTYBEES": {"source": "nse_official", "reference": "yahoo", "reconciliation": "PASS"},
                               "GOLDBEES": {"source": "yahoo", "reference": "nse_bhavcopy",
                                            "reconciliation": "PASS"}}}
    steps = [("data_refresh", {"refreshed": 9, "failed": {}, "sources": sources}),
             ("quality_gate", {"passed": True, "issues": []}),
             ("order_planning", {"orders": 2, "skipped": [["POWERINDIA", "target 16333 is below one lot; whole shares only"]]}),
             ("risk", {"approved": 1, "rejected": 1}), ("execute", {"sent": 2}), ("report", {})]
    for i, (name, out) in enumerate(steps):
        ops.execute("INSERT INTO steps VALUES (?,?,?,?,?,?,?,?,?)",
                    ("daily-IN-2", i, name, "succeeded", f"2026-11-06T14:00:{i * 5:02d}+00:00",
                     f"2026-11-06T14:00:{i * 5 + 3:02d}+00:00", 3000, None, json.dumps(out)))
    ops.executemany("INSERT INTO events (ts, category, severity, market, run_id, message, details) VALUES (?,?,?,?,?,?,?)", [
        ("2026-11-06T13:30:53+00:00", "failure", "ERROR", "IN", "daily-IN-1", "Run failed at step 'data_refresh'", "{}"),
        ("2026-11-06T14:00:20+00:00", "data_quality", "INFO", "IN", "daily-IN-2", "Data quality passed",
         json.dumps({"warnings": {"BANKBEES": ["missing_sessions: 1 within tolerance"]}})),
        ("2026-11-06T14:01:00+00:00", "risk", "WARNING", "IN", "daily-IN-2", "1 order rejected by risk", "{}"),
    ])
    ops.executemany("INSERT INTO equity VALUES (?,?,?,?)", [
        ("IN", "portfolio:paper", "2026-10-30", 1000000.0), ("IN", "portfolio:paper", "2026-11-05", 1003000.0),
        ("IN", "portfolio:paper", "2026-11-06", 1001500.0), ("IN", "benchmark:NIFTYBEES", "2026-10-30", 280.0),
        ("IN", "benchmark:NIFTYBEES", "2026-11-05", 282.0), ("IN", "benchmark:NIFTYBEES", "2026-11-06", 284.0),
    ])
    ops.commit()
    ops.close()

    inst = {"currency": "INR", "exchange": "NSE", "isin": "INF204KB14I2", "lot_size": 1, "market": "IN",
            "symbol": "NIFTYBEES", "tick_size": "0.01"}
    order_a = {"client_order_id": "INcore-A", "created_at": "2026-11-05T14:00:00+00:00", "instrument": inst,
               "order_type": "MOO", "quantity": 1000, "side": "BUY", "strategy_id": "IN-core"}
    order_b = {**order_a, "client_order_id": "INcore-B", "created_at": "2026-11-06T14:01:00+00:00",
               "instrument": {**inst, "symbol": "ACUTAAS", "isin": "INE00FF01025"}, "quantity": 4}
    oms = _db(state / "markets" / "IN" / "oms.sqlite", OMS_SCHEMA)
    oms.executemany("INSERT INTO orders (client_order_id, strategy_id, symbol, order_json, status, broker_order_id, "
                    "filled_qty, avg_fill_price, attempts, reasons_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
        ("INcore-A", "IN-core", "NIFTYBEES", json.dumps(order_a), "FILLED", "paper-a", 1000, "281.5", 1,
         '["approved by pipeline risk step"]', "2026-11-05T14:00:00+00:00", "2026-11-06T13:30:51+00:00"),
        ("INcore-B", "IN-core", "ACUTAAS", json.dumps(order_b), "SUBMITTED", "paper-b", 0, None, 1,
         '["approved by pipeline risk step"]', "2026-11-06T14:01:00+00:00", "2026-11-06T14:01:01+00:00"),
    ])
    oms.executemany("INSERT INTO order_events (client_order_id, from_status, to_status, at, detail) VALUES (?,?,?,?,?)", [
        ("INcore-A", None, "NEW", "2026-11-05T14:00:00+00:00", "created"),
        ("INcore-A", "NEW", "SUBMITTED", "2026-11-05T14:00:01+00:00", "accepted by broker"),
        ("INcore-A", "SUBMITTED", "FILLED", "2026-11-06T13:30:51+00:00", "filled 1000 @ 281.5"),
        ("INcore-B", None, "NEW", "2026-11-06T14:01:00+00:00", "created"),
        ("INcore-B", "NEW", "SUBMITTED", "2026-11-06T14:01:01+00:00", "accepted by broker"),
    ])
    oms.execute("INSERT INTO fills (fill_key, client_order_id, broker_order_id, instrument_json, side, quantity, price, "
                "fees, filled_at, realized_pnl, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("f1", "INcore-A", "paper-a", json.dumps(inst), "BUY", 1000, "281.5", "45.10",
                 "2026-11-06T03:45:00+00:00", "0", "2026-11-06T13:30:51+00:00"))
    oms.executemany("INSERT INTO ledger_meta VALUES (?,?)", [("cash", "718454.90"), ("currency", "INR"),
                                                              ("account_id", "paper-in"),
                                                              ("seeded_at", "2026-10-30T13:30:50+00:00")])
    oms.execute("INSERT INTO ledger_positions VALUES (?,?,?,?)", ("NIFTYBEES", json.dumps(inst), 1000, "281.5451"))
    oms.execute("INSERT INTO reconciliations (at, ok, report_json) VALUES (?,?,?)",
                ("2026-11-06T14:02:00+00:00", 1, json.dumps({"ok": True, "cash_difference": "0", "currency": "INR",
                                                              "notes": ["1 order(s) still open"],
                                                              "position_discrepancies": []})))
    oms.commit()
    oms.close()

    broker = _db(state / "markets" / "IN" / "paper_broker.sqlite", BROKER_SCHEMA)
    broker.executemany("INSERT INTO meta VALUES (?,?)", [("account_id", "paper-in"), ("market", "IN"),
                                                          ("currency", "INR"), ("initial_cash", "1000000"),
                                                          ("cash", "718454.90"), ("mode", "PAPER")])
    broker.execute("INSERT INTO positions VALUES (?,?,?,?,?)", ("NIFTYBEES", json.dumps(inst), 1000, "281.5451", "0"))
    broker.execute("INSERT INTO marks VALUES (?,?,?)", ("NIFTYBEES", "283.00", "2026-11-05"))
    broker.execute("INSERT INTO fills (fill_id, client_order_id, broker_order_id, instrument_json, side, quantity, price, "
                   "fees, fee_items, filled_at, session_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   ("bf1", "INcore-A", "paper-a", json.dumps(inst), "BUY", 1000, "281.5", "45.10",
                    json.dumps({"brokerage": "0", "stt": "28.15", "stamp_duty": "4.22"}), "2026-11-06T03:45:00+00:00",
                    "2026-11-06"))
    broker.commit()
    broker.close()

    bars = _db(state / "market_data.sqlite", BARS_SCHEMA)
    bars.execute("PRAGMA journal_mode=WAL")  # like BarStore: readers must not leave -wal/-shm files
    for d, c in [("2026-10-30", 280.0), ("2026-11-05", 282.0), ("2026-11-06", 284.0)]:
        bars.execute("INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", ("IN", "NIFTYBEES", "nse_bhavcopy", d, c, c, c, c, c, 1e6, 1))
    bars.execute("INSERT INTO coverage VALUES (?,?,?,?,?,?)", ("IN", "NIFTYBEES", "nse_bhavcopy", "2026-10-30",
                                                               "2026-11-06", "2026-11-06T14:00:00+00:00"))
    bars.execute("INSERT INTO fetches (market, symbol, source, url, fetched_at, written_at, start, end, rows, sha256, "
                 "basis, inserted, updated, meta_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 ("IN", "NIFTYBEES", "nse_bhavcopy", "https://example.invalid", "2026-11-06T14:00:00+00:00",
                  "2026-11-06T14:00:01+00:00", "2026-10-30", "2026-11-06", 3, "x", "unadjusted", 3, 0,
                  json.dumps({"notes": ["1 session file(s) unavailable"]})))
    bars.commit()
    bars.close()

    risk_dir = state / "markets" / "IN" / "risk"
    _write(risk_dir / "state.json", {"version": 1, "accounts": {"paper-in": {
        "high_water_mark": "1003000.00", "high_water_mark_at": "2026-11-05T14:00:00+00:00", "sod_equity": "1001500.00",
        "sod_day": "2026-11-09", "sod_source": "pinned", "loss_breached_day": None,
        "orders": {"INcore-B": {"trading_day": "2026-11-09", "open": True}}}}})
    decisions = [
        {"event": "engine_started", "ts": "2026-11-05T13:30:00+00:00", "seq": 1},
        {"event": "decision", "approved": True, "ts": "2026-11-06T14:01:00+00:00", "reasons": ["approved: checks passed"],
         "warnings": [], "adjusted_quantity": None, "order": {"client_order_id": "INcore-B", "symbol": "ACUTAAS",
                                                              "side": "BUY", "quantity": 4}},
        {"event": "decision", "approved": False, "ts": "2026-11-06T14:01:02+00:00", "reasons": ["position weight 12% > 10%"],
         "warnings": [], "adjusted_quantity": None, "order": {"client_order_id": "INcore-C", "symbol": "HFCL",
                                                              "side": "BUY", "quantity": 900}},
    ]
    (risk_dir / "audit.jsonl").write_text("\n".join(json.dumps(d) for d in decisions) + "\n", encoding="utf-8")
    _write(state / "markets" / "IN" / "corporate_action_review.json", {"market": "IN", "items": {
        "IN:ACUTAAS:demerger:2026-11-20:543349": {
            "symbol": "ACUTAAS", "kind": "demerger", "action": "freeze", "date": "2026-11-20", "date_kind": "ex_date",
            "source": "bse", "summary": "Scheme of Arrangement - Demerger", "status": "pending",
            "url": "https://www.bseindia.com/stock-share-price/x/acutaas/543349/",
            "detected_at": "2026-11-06T14:00:00+00:00"},
        "IN:NIFTYBEES:rights:2026-10-01:1": {
            "symbol": "NIFTYBEES", "kind": "rights", "action": "freeze", "date": "2026-10-01", "source": "bse",
            "summary": "Rights issue", "status": "resolved", "resolved_at": "2026-10-02T10:00:00+00:00",
            "resolved_by": "ops", "resolved_reason": "not applicable to ETF units"}}})
    _write(state / "KILL_SWITCH.json", {"active": False, "initialized_at": "2026-10-30T13:30:05+00:00"})
    _write(state / "heartbeat.json", {"ts": "2026-11-09T09:15:03+00:00", "status": "scheduler-idle",
                                      "last_tick": "2026-11-09T09:15:02+00:00",
                                      "next_runs": {"IN": "2026-11-09T19:00:00+05:30", "US": "2026-11-10T09:00:00+05:30"}})
    _write(state / "maintenance.json", {"backup": {"last_success": "2026-11-09T08:00:00+00:00", "last_error": None,
                                                   "failures": 0},
                                        "disk_space": {"last_success": None, "last_error": "boom", "failures": 2}})
    _write(root / "var" / "paper" / "reports" / "statements" / "IN" / "eod_2026-11-06_paper.json",
           {"session_date": "2026-11-06", "currency": "INR", "equity": "1001500.00", "fills": 1, "fees": "45.10",
            "realized_pnl": "0", "reconciled": True})
    return state


def build_research(root: Path) -> Path:
    ht = root / "honest-test"
    fw = ht / "india-forward"
    _write(fw / "active.json", {"version": "v2-20261108T172659-abc"})
    _write(fw / "superseded.json", {"20261107T152756-old": {"status": "superseded", "superseded_by": "v2-20261108T172659-abc",
                                                           "reason": "V1 aborted; no fills"}})
    v1 = fw / "versions" / "20261107T152756-old"
    v1.mkdir(parents=True)
    (v1 / "trades.csv").write_text("date,account,symbol,action\n", encoding="utf-8")
    v2 = fw / "versions" / "v2-20261108T172659-abc"
    _write(v2 / "manifest.json", {"version": "v2-20261108T172659-abc", "sha256_config_and_code": "f" * 64,
                                  "config": {"version_label": "v2", "rebalance": "month end",
                                             "capital_inr_per_account": 1000000}})
    accounts = {n: {"cash": 0.0, "equity": e, "high": max(e, 1000000.0), "units": {"X": 1}, "marks": {}}
                for n, e in [("stock_momentum", 1020000.0), ("etf_dual_momentum", 990000.0), ("NIFTYBEES_buy_hold", 1005000.0)]}
    _write(v2 / "state.json", {"accounts": accounts, "start_date": "2026-11-09", "last_date": "2026-11-10", "pending": None})
    (v2 / "daily.csv").write_text("date,account,equity_inr\n" + "".join(
        f"{d},{n},{v}\n" for d, vals in [("2026-11-09", (1000000, 1000000, 1000000)), ("2026-11-10", (1020000, 990000, 1005000))]
        for n, v in zip(("stock_momentum", "etf_dual_momentum", "NIFTYBEES_buy_hold"), vals, strict=True)), encoding="utf-8")
    (v2 / "trades.csv").write_text("date,account,symbol,action\n2026-11-09,stock_momentum,X,BUY\n", encoding="utf-8")
    ledger = sqlite3.connect(v2 / "ledger.sqlite")
    ledger.executescript("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), json TEXT NOT NULL);"
                         "CREATE TABLE days (date TEXT PRIMARY KEY, json TEXT NOT NULL);"
                         "INSERT INTO days VALUES ('2026-11-09', '{}'), ('2026-11-10', '{}');")
    ledger.commit()
    ledger.close()
    (fw / "reports").mkdir()
    (fw / "reports" / "2026-11-10.md").write_text("# India forward\n\n- **Paper only**; no proven edge.\n", encoding="utf-8")

    im = ht / "india-momentum"
    im.mkdir(parents=True)
    (im / "comparison.csv").write_text(
        "basis,period,portfolio,start_date,end_date,cagr_percent,cumulative_return_percent,annualized_volatility_percent,"
        "sharpe_ratio,max_drawdown_percent,dsr_probability,trials_tested\n"
        "total_return_proxy,common,liquid_stock_momentum,2023-07-03,2026-11-05,31.6,145.7,26.1,1.18,-32.5,0.84,74\n"
        "total_return_proxy,common,NIFTYBEES_buy_hold,2023-07-03,2026-11-05,8.5,30.7,11.9,0.75,-15.2,,\n", encoding="utf-8")
    for name, k in [("liquid_stock_momentum", 1.001), ("NIFTYBEES_buy_hold", 1.0005)]:
        rows = "".join(f"2024-01-{d:02d},{1000000 * k ** d}\n" for d in range(1, 29))
        (im / f"total_return_proxy_{name}_common_daily.csv").write_text("date,equity\n" + rows, encoding="utf-8")
    return ht


@pytest.fixture
def env(tmp_path: Path) -> dict[str, object]:
    state = build_state(tmp_path)
    research = build_research(tmp_path)
    cfg = UiConfig(environment="paper", mode="PAPER", state_dir=state, report_dir=state.parent / "reports",
                   research_dir=research, heartbeat_file=state / "heartbeat.json")
    return {"root": tmp_path, "state": state, "research": research, "cfg": cfg}


@pytest.fixture
def client(env: dict[str, object], request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from trading_system.ui.app import create_app

    monkeypatch.delenv("TRADING_DESK_AI_BASE_URL", raising=False)
    if getattr(request, "param", None) == "configured_planner":
        monkeypatch.setenv("TRADING_DESK_AI_BASE_URL", "http://127.0.0.1:1/v1")
        monkeypatch.setenv("TRADING_DESK_AI_API_KEY", "unused")
        monkeypatch.setenv("TRADING_DESK_AI_MODEL", "unused")
    app = create_app(env["cfg"], clock=lambda: NOW)  # type: ignore[arg-type]
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c
