"""Production-copy rehearsal of the first fractional U.S. run (opt-in, read-only source).

Set ``TS_PRODUCTION_VAR`` to a production ``var\\paper`` directory (e.g. the main checkout's) to run it.
The directory is copied (SQLite via the online-backup API, opened read-only) into a temporary home;
the source is never written. Offline: bars come from the copied ``market_data.sqlite``, with the
2026-11-10 session synthesised as a flat bar at the 2026-11-09 close (the real bar does not exist yet).

Scenario (state at 2026-11-10 09:12 IST): the 2026-11-09 U.S. plan sent 28 whole-share MOO orders and
skipped 26 momentum names ("whole shares only"). The Wed 2026-11-11 09:00 IST run must
  1. fill the 28 SUBMITTED orders at the 2026-11-10 open (code path unchanged), and
  2. plan only the delta: fractional BUYs of exactly the skipped names - no sells, nothing else.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from trading_system.app.config import load_app_config
from trading_system.app.factory import MarketPaths, assemble
from trading_system.broker.paper import PaperBroker
from trading_system.core.models import Market, OrderStatus, Side
from trading_system.data.calendars import USCalendar
from trading_system.ops.config import load_settings
from trading_system.ops.killswitch import FileKillSwitch, Heartbeat
from trading_system.ops.notify import AlertManager, MemoryNotifier
from trading_system.ops.orchestrator import Orchestrator
from trading_system.ops.state import StateStore

from .harness import Clock, env_for, sf

SOURCE = os.environ.get("TS_PRODUCTION_VAR")
pytestmark = pytest.mark.skipif(not SOURCE, reason="set TS_PRODUCTION_VAR to a production var\\paper directory")

PLAN_SESSION = date(2026, 11, 9)
FILL_SESSION = date(2026, 11, 10)
WED_RUN = datetime(2026, 11, 11, 3, 30, tzinfo=UTC)  # 09:00 IST


def copy_state(source: Path, dest: Path) -> None:
    for path in source.rglob("*"):
        if path.is_dir() or path.suffix in (".lock",) or "logs" in path.relative_to(source).parts:
            continue
        target = dest / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".sqlite":
            src = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
            dst = sqlite3.connect(target)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
        else:
            shutil.copy2(path, target)


def frames_from_store(db: Path) -> dict[str, pd.DataFrame]:
    conn = sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True)
    try:
        rows = pd.read_sql_query(
            "SELECT symbol, date, open, high, low, close, adj_close, volume FROM bars "
            "WHERE market='US' AND source='yahoo' ORDER BY symbol, date", conn)
    finally:
        conn.close()
    frames: dict[str, pd.DataFrame] = {}
    for symbol, frame in rows.groupby("symbol"):
        frame = frame.drop(columns="symbol").set_index(pd.DatetimeIndex(pd.to_datetime(frame["date"]), name="date"))
        frame = frame.drop(columns="date").astype(float)
        if frame.index.max() != pd.Timestamp(PLAN_SESSION):
            continue
        last = frame.iloc[-1]
        flat = pd.DataFrame([{c: last["close"] if c != "volume" else last["volume"] for c in frame.columns}],
                            index=pd.DatetimeIndex([pd.Timestamp(FILL_SESSION)], name="date"))
        flat["adj_close"] = last["adj_close"]
        frames[str(symbol)] = pd.concat([frame, flat])
    return frames


def test_wednesday_run_plans_only_the_skipped_names_fractionally(tmp_path: Path) -> None:
    source = Path(str(SOURCE))
    home = tmp_path / "home"
    copy_state(source, home / "var" / "paper")
    settings = load_settings("paper", environ=env_for(home))
    paths = MarketPaths.for_settings(settings, Market.US)
    app = load_app_config("paper", Market.US)
    clock = Clock(WED_RUN)

    store = StateStore(settings.paths.state_db, clock=clock)
    plan_run = store.last_successful("daily", "US", "PAPER")
    assert plan_run is not None and plan_run.session_date == PLAN_SESSION.isoformat()
    skipped = {r["symbol"]: r for r in plan_run.summary["skipped_targets"] if "whole shares only" in r["reason"]}
    before = PaperBroker(paths.broker_db, market=Market.US, initial_cash=app.initial_cash,
                         account_id=app.account_id, clock=clock)
    submitted = {r.order.client_order_id: r.order for r in before.open_orders()}
    held_before = {p.instrument.symbol for p in before.get_account().positions}
    before.close()
    assert submitted and all(o.side is Side.BUY for o in submitted.values())
    assert not set(skipped) & {o.instrument.symbol for o in submitted.values()}

    frames = frames_from_store(home / "var" / "paper" / "state" / "market_data.sqlite")
    sessions = USCalendar().sessions(date(2025, 6, 1), date(2026, 12, 31))
    provider = sf.FakeMarketData(Market.US, sessions, frames)
    notifier = MemoryNotifier()
    alerts = AlertManager(notifier, environment="paper", store=store)

    def factory(s: Any, market: Market, session_date: date | None = None) -> Any:
        return assemble(app, s, reconciled=provider, scan=None, universe=lambda _d: [], clock=clock, alerts=alerts)

    orchestrator = Orchestrator(settings, store=store, alerts=alerts,
                                kill_switch=FileKillSwitch.for_paths(settings.paths, clock=clock),
                                components_factory=factory, heartbeat=Heartbeat(settings.heartbeat_file, clock=clock),
                                clock=clock)
    outcome = orchestrator.run_daily(Market.US, session_date=FILL_SESSION)
    assert outcome.status == "succeeded", outcome

    broker = PaperBroker(paths.broker_db, market=Market.US, initial_cash=app.initial_cash,
                         account_id=app.account_id, clock=clock)
    try:
        assert all(broker.get_order_status(cid) is OrderStatus.FILLED for cid in submitted)
        held = {p.instrument.symbol: p for p in broker.get_account().positions}
        assert set(held) == held_before | {o.instrument.symbol for o in submitted.values()}
        new = broker.open_orders()
        plan = sorted((r.order.instrument.symbol, r.order.quantity) for r in new)
        assert {s for s, _ in plan} == set(skipped)
        assert all(r.order.side is Side.BUY and r.order.instrument.fractionable for r in new)
        assert all(not isinstance(q, int) for _, q in plan)
        assert outcome.summary["orders_sent"] == len(skipped)
        closes = {s: Decimal(str(frames[s]["close"].iloc[-1])) for s, _ in plan}
        equity = Decimal(str(outcome.summary["equity"]))
        rows = [{"symbol": s, "quantity": str(q), "ref_close": str(closes[s]),
                 "est_notional": str((q * closes[s]).quantize(Decimal("0.01"))),
                 "target_weight": skipped[s]["target_weight"]} for s, q in plan]
        for row in rows:
            target = equity * Decimal(row["target_weight"])
            assert Decimal("0.9") * target < Decimal(row["est_notional"]) <= target
        report = {"equity": str(equity), "orders": rows,
                  "total_notional": str(sum((Decimal(r["est_notional"]) for r in rows), Decimal(0)))}
        out = os.environ.get("TS_PRODUCTION_PLAN_OUT")
        if out:
            Path(out).write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
    finally:
        broker.close()
