#!/usr/bin/env python
"""Dry-run of a scheduled sleeve-mix changeover on a READ-ONLY COPY of a production ``var\\paper`` directory.

    python scripts\\changeover_dry_run.py --source C:\\...\\var\\paper --work %TEMP%\\changeover [--market IN]

Shows the orders the changeover month-end rebalance WOULD produce today: the latest completed session of
each market is replayed through the real pipeline (data refresh, quality gate, strategies, planner, risk
engine) with the packaged paper wiring, but with the sleeve mix that becomes active at the next changeover
(``effective_from``) forced to be due, as if that session were the changeover month end. Current holdings,
cash and the latest closes are used; nothing is sent (``dry_run``).

1. ``--source`` is copied into ``--work`` (SQLite via the online-backup API on read-only connections; the
   source is never written). Network fetches and every run/risk/OMS record go into the copy only.
2. The pipeline clock is pinned to the scheduled run time after the replayed session (so the risk engine's
   MOO session/cut-off rules see a normal evening/morning run, not the current wall-clock time).

Prints, per market, every planned order with the risk decision (approved / downsized / rejected and why), and
writes ``<work>/changeover_dry_run.json``. Exit 1 when a replay fails.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from parity_india_official import copy_state, positions  # noqa: E402

from trading_system.core.models import Market  # noqa: E402

RUN_AT = {Market.IN: (ZoneInfo("Asia/Kolkata"), time(19, 5), 0),       # 19:00 IST, same day
          Market.US: (ZoneInfo("Asia/Kolkata"), time(9, 5), 1)}        # 09:00 IST, next calendar day


def run_clock(market: Market, session: date) -> Any:
    tz, at, days = RUN_AT[market]
    base = datetime.combine(session + timedelta(days=days), at, tz).astimezone(UTC)
    started = datetime.now(UTC)
    return lambda: base + (datetime.now(UTC) - started)


def forced_changeover_factory(session: date, clock: Any, captured: dict[str, Any]) -> Any:
    """Production ``components_factory`` with a pinned clock, the next changeover's sleeve mix forced due on
    ``session``, and the planned orders / risk decisions captured."""
    import trading_system.app.factory as factory

    def build(settings: Any, market: Market, session_date: date | None = None) -> Any:
        original = factory.assemble

        def assemble(*a: Any, **k: Any) -> Any:
            return original(*a, **{**k, "clock": clock})

        factory.assemble = assemble  # type: ignore[assignment]
        try:
            components = factory.components_factory(settings, market, session_date)
        finally:
            factory.assemble = original  # type: ignore[assignment]
        allocator = components.extras["allocator"]
        upcoming = [day for day in allocator.changeovers if day > session]
        if not upcoming:
            raise SystemExit(f"{market.value}: no sleeve changeover after {session}")
        mix = [dataclasses.replace(s, effective_from=None, effective_until=None)
               for s in allocator.active_sleeves(upcoming[0])]
        allocator.sleeves, allocator.changeovers = mix, []
        allocator.due_sleeves = lambda as_of, data: [s.strategy.strategy_id for s in mix]  # forced month end
        captured["changeover"] = upcoming[0].isoformat()
        captured["mix"] = {s.strategy.strategy_id: str(s.allocation) for s in mix}
        planner, risk = components.order_planner, components.risk_engine
        plan, check = planner.plan, risk.check

        def plan_and_capture(*a: Any, **k: Any) -> Any:
            orders = plan(*a, **k)
            captured["orders"] = list(orders)
            return orders

        def check_and_capture(order: Any, account: Any, prices: Any) -> Any:
            decision = check(order, account, prices)
            captured["decisions"][order.client_order_id] = decision
            captured["account"], captured["prices"] = account, prices
            return decision

        planner.plan = plan_and_capture
        risk.check = check_and_capture
        return components

    return build


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", type=Path, required=True, help="production var\\paper (read only)")
    ap.add_argument("--work", type=Path, required=True, help="empty work directory for the copy")
    ap.add_argument("--market", choices=["IN", "US"], action="append", help="default: both")
    ap.add_argument("--reuse", action="store_true", help="reuse an existing copy in --work")
    args = ap.parse_args()

    from trading_system.ops.config import load_settings
    from trading_system.ops.killswitch import FileKillSwitch, Heartbeat
    from trading_system.ops.notify import AlertManager, MemoryNotifier
    from trading_system.ops.orchestrator import Orchestrator
    from trading_system.ops.state import StateStore

    home = args.work / "home"
    state_root = home / "var" / "paper"
    if not (args.reuse and state_root.exists()):
        if state_root.exists():
            raise SystemExit(f"{state_root} exists; use an empty --work or --reuse")
        copy_state(args.source, state_root)
    env = {"TS_HOME": str(home), "TS__SECRETS__USE_KEYRING": "false", "TS__LOGGING__CONSOLE": "false",
           "TS__NOTIFICATIONS__CHANNELS": "file"}
    settings = load_settings("paper", environ=env)
    store = StateStore(settings.paths.state_db)
    report: dict[str, Any] = {"generated_at": datetime.now(UTC).isoformat(), "source": str(args.source),
                              "markets": {}}
    failed = False
    for market in [Market(m) for m in (args.market or ["IN", "US"])]:
        last = store.last_successful("daily", market.value, "PAPER")
        if last is None:
            raise SystemExit(f"no successful {market.value} run in the copy")
        session = date.fromisoformat(last.session_date)
        clock = run_clock(market, session)
        captured: dict[str, Any] = {"orders": [], "decisions": {}}
        build = forced_changeover_factory(session, clock, captured)
        before = positions(settings, market)
        orchestrator = Orchestrator(settings, store=store, alerts=AlertManager(MemoryNotifier(), environment="paper",
                                                                              store=store),
                                    kill_switch=FileKillSwitch.for_paths(settings.paths), components_factory=build,
                                    heartbeat=Heartbeat(settings.heartbeat_file), clock=clock)
        outcome = orchestrator.run_daily(market, session_date=session, force=True, dry_run=True)
        failed |= outcome.status != "succeeded"
        account, prices = captured.get("account"), captured.get("prices") or {}
        equity = Decimal(str(account.equity)) if account is not None else None
        held = {s: Decimal(q) for s, q in before["positions"].items()}
        rows = []
        for order in captured["orders"]:
            symbol = order.instrument.symbol
            decision = captured["decisions"].get(order.client_order_id)
            price = prices.get(symbol)
            notional = Decimal(order.quantity) * price if price is not None else None
            final_qty = (decision.adjusted_quantity if decision is not None and decision.adjusted_quantity
                         is not None else order.quantity) if decision is not None and decision.approved else 0
            rows.append({
                "symbol": symbol, "side": order.side.value, "quantity": str(order.quantity),
                "held_before": str(held.get(symbol, 0)), "close": None if price is None else str(price),
                "est_notional": None if notional is None else str(notional.quantize(Decimal("0.01"))),
                "pct_equity": None if notional is None or not equity else f"{notional / equity:.2%}",
                "risk": ("not checked" if decision is None else
                         "approved" if decision.approved and decision.adjusted_quantity in (None, order.quantity)
                         else f"downsized to {decision.adjusted_quantity}" if decision.approved else "rejected"),
                "approved_quantity": str(final_qty),
                "risk_reasons": [] if decision is None or (decision.approved and decision.adjusted_quantity
                                                           in (None, order.quantity))
                else list(decision.reasons)})
        rows.sort(key=lambda r: (r["side"] != "SELL", r["symbol"]))
        report["markets"][market.value] = {
            "replayed_session": session.isoformat(), "changeover": captured.get("changeover"),
            "mix": captured.get("mix"), "status": outcome.status, "reason": outcome.reason,
            "equity": None if equity is None else str(equity),
            "cash": None if account is None else str(account.cash), "orders": rows,
            "summary": {k: (outcome.summary or {}).get(k) for k in
                        ("targets", "orders_planned", "orders_approved", "orders_rejected", "orders_sent",
                         "targets_skipped")}}
        print(f"\n[{market.value}] session {session} as changeover {captured.get('changeover')} "
              f"mix {captured.get('mix')}: {outcome.status} {outcome.reason or ''}")
        print(f"  equity {equity}  cash {None if account is None else account.cash}  "
              f"summary {report['markets'][market.value]['summary']}")
        for r in rows:
            note = "" if r["risk"] == "approved" else f"  <- {r['risk']}: {'; '.join(r['risk_reasons'])[:240]}"
            print(f"  {r['side']:4} {r['symbol']:12} qty {r['quantity']:>14} (held {r['held_before']:>12}) "
                  f"~{r['est_notional']:>12} {r['pct_equity']:>7}{note}")
    out = args.work / "changeover_dry_run.json"
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\nreport: {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
