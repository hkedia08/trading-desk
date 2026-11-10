#!/usr/bin/env python
"""Parity check for official-first India bars on a READ-ONLY COPY of a production ``var\\paper`` directory.

    python scripts\\parity_india_official.py --source C:\\...\\var\\paper --work %TEMP%\\parity [--targets]

1. Copies ``--source`` into ``--work`` (SQLite via the online-backup API on read-only connections; the
   source is never written). All network fetches (NSE bhavcopy history, Yahoo increments) go into the copy.
2. Compares, for every IN holding and required ETF/benchmark, the previous stack (Yahoo ``.NS`` primary,
   bhavcopy reference) with the new one (``nse_official`` primary, Yahoo cross-check): serving source,
   quality status, last bar, session close (the paper mark) and open, 12-1 momentum and 63-session
   volatility from ``adj_close``. Index-based feature differences are *explained* (not failures) when they
   come from sessions only the official series has (e.g. the 2026-02-01 Budget-day session Yahoo lacks) or
   from Yahoo zero-volume bad prints; the official series lacking a session, or a common-date ``adj_close``
   gap above ``ADJ_GAP_TOL`` on a real Yahoo bar, is a failure.
3. Replays the latest IN daily run on the copy with the new production wiring (``--force --dry-run``):
   same holdings and quantities before/after, marks within tolerance, nothing frozen, no orders planned.
4. ``--targets``: also computes every IN sleeve's full rebalance targets for that session with both stacks
   (as if it were month-end) and compares symbols and weights.

Writes ``<work>/parity_report.json``; exit 1 when a parity assertion fails.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from trading_system.core.models import Market  # noqa: E402

PRICE_TOL = 1e-6
MOMENTUM_TOL = 1e-3
# Largest common-date adj_close gap (Yahoo bar with real volume) accepted as a Yahoo glitch rather than an
# adjustment error; a missed split/bonus is >= 1/3 and a missed dividend in the window shows up everywhere.
ADJ_GAP_TOL = 0.01


def copy_state(source: Path, dest: Path) -> None:
    for path in source.rglob("*"):
        if path.is_dir() or path.suffix in (".lock", ".sqlite-shm", ".sqlite-wal") \
                or "logs" in path.relative_to(source).parts:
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


def legacy_stack(store_path: Path) -> Any:
    """The data stack as wired before official-first India (Yahoo primary, bhavcopy reference)."""
    from trading_system.data import (
        BarStore,
        FallbackProvider,
        MarketRouter,
        NasdaqProvider,
        NseBhavcopyProvider,
        QualityGatedProvider,
        StoreBackedProvider,
        YahooProvider,
    )
    from trading_system.data.calendar_sync import load_calendars
    from trading_system.data.providers.nasdaq import nasdaq_http
    from trading_system.data.providers.nse import nse_http

    calendars = load_calendars(store_path.parent)
    store = BarStore(store_path)
    common: dict[str, Any] = {"calendars": calendars}
    yahoo = StoreBackedProvider(YahooProvider(**common), store)
    nasdaq = StoreBackedProvider(NasdaqProvider(nasdaq_http(), **common), store)
    nse = StoreBackedProvider(NseBhavcopyProvider(nse_http(), documents=store, **common), store)
    reference = MarketRouter({Market.IN: nse, Market.US: nasdaq}, **common)
    return QualityGatedProvider(FallbackProvider([yahoo, nasdaq], **common), reference=reference,
                                calendars=calendars), QualityGatedProvider(yahoo, calendars=calendars)


def features(frame: Any) -> dict[str, float | None]:
    adj = frame["adj_close"].astype(float)
    if len(adj) < 253:
        return {"momentum_12_1": None, "vol63": None}
    momentum = float(adj.iloc[-22] / adj.iloc[-253] - 1)
    vol = float(adj.pct_change(fill_method=None).tail(63).std() * math.sqrt(252))
    return {"momentum_12_1": momentum, "vol63": vol}


def series_diff(old: Any, new: Any) -> dict[str, Any]:
    """Explain index-based feature differences: sessions only one side has, and common-date price gaps.

    ``adj_close`` is compared after normalising both series to their last bar over the 12-1 window (the
    two sources may differ by a constant dividend-adjustment scale). A gap on a day where Yahoo printed
    zero volume is a Yahoo bad print (stale/placeholder bar), not an adjustment error.
    """
    window = new.index[-260:] if len(new) >= 260 else new.index
    common = old.index.intersection(new.index)
    common = common[common >= window[0]]
    only_new = [str(d.date()) for d in new.index.difference(old.index) if d >= window[0]]
    only_old = [str(d.date()) for d in old.index.difference(new.index) if d >= window[0]]
    rel = ((new.loc[common, "adj_close"] / new["adj_close"].iloc[-1])
           / (old.loc[common, "adj_close"] / old["adj_close"].iloc[-1]) - 1).abs()
    gaps = rel[rel > PRICE_TOL]
    yahoo_zero_volume = [str(d.date()) for d in gaps.index if float(old.loc[d, "volume"]) == 0.0]
    unexplained = gaps.drop([d for d in gaps.index if float(old.loc[d, "volume"]) == 0.0])
    return {"sessions_only_official": only_new, "sessions_only_yahoo": only_old,
            "common_max_adj_rel_diff": float(rel.max()) if len(rel) else 0.0,
            "gap_days": len(gaps), "gap_days_yahoo_zero_volume": yahoo_zero_volume,
            "max_unexplained_gap": float(unexplained.max()) if len(unexplained) else 0.0,
            "max_unexplained_gap_date": str(unexplained.idxmax().date()) if len(unexplained) else None}


def compare_instruments(old: Any, new: Any, instruments: list[Any], session: date, lookback: int) -> dict[str, Any]:
    start = session - timedelta(days=lookback)
    rows: dict[str, Any] = {}
    for inst in instruments:
        row: dict[str, Any] = {}
        frames: dict[str, Any] = {}
        for label, provider in (("old", old), ("new", new)):
            try:
                frame, report = provider.evaluate(inst, start, session)
            except Exception as exc:
                row[label] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
                continue
            frames[label] = frame
            prov = frame.attrs.get("provenance", {})
            row[label] = {"source": prov.get("source"), "basis": prov.get("basis"),
                          "status": report.status.name, "tradeable": report.tradeable,
                          "last": str(frame.index[-1].date()), "close": float(frame["close"].iloc[-1]),
                          "open": float(frame["open"].iloc[-1]), "bars": len(frame), **features(frame),
                          "failures": [f"{c.name}: {c.message}" for c in report.failures]}
        o, n = row.get("old", {}), row.get("new", {})
        if frames.get("old") is not None and frames.get("new") is not None:
            row["series"] = series_diff(frames["old"], frames["new"])
        if "close" in o and "close" in n:
            row["close_rel_diff"] = abs(n["close"] / o["close"] - 1)
            row["open_rel_diff"] = abs(n["open"] / o["open"] - 1)
            if o["momentum_12_1"] is not None and n["momentum_12_1"] is not None:
                row["momentum_abs_diff"] = abs(n["momentum_12_1"] - o["momentum_12_1"])
                row["vol63_abs_diff"] = abs(n["vol63"] - o["vol63"])
        rows[inst.symbol] = row
    return rows


def positions(settings: Any, market: Market) -> dict[str, Any]:
    from trading_system.app.config import load_app_config
    from trading_system.app.factory import MarketPaths
    from trading_system.broker.paper import PaperBroker

    app = load_app_config("paper", market)
    paths = MarketPaths.for_settings(settings, market)
    broker = PaperBroker(paths.broker_db, market=market, initial_cash=app.initial_cash, account_id=app.account_id)
    try:
        account = broker.get_account()
        marks = broker.marks()
        return {"cash": str(account.cash), "open_orders": len(broker.open_orders()),
                "positions": {p.instrument.symbol: str(p.quantity) for p in account.positions},
                "marks": {k: str(v) for k, v in marks.items()}}
    finally:
        broker.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", type=Path, required=True, help="production var\\paper (read only)")
    ap.add_argument("--work", type=Path, required=True, help="empty work directory for the copy")
    ap.add_argument("--session", type=date.fromisoformat, default=None, help="IN session (default: last run)")
    ap.add_argument("--targets", action="store_true", help="also compare full rebalance targets (slow)")
    ap.add_argument("--reuse", action="store_true", help="reuse an existing copy in --work")
    args = ap.parse_args()

    from trading_system.app.config import load_app_config
    from trading_system.app.data import RunCachedProvider, TieredProvider, build_data_stack
    from trading_system.app.factory import components_factory, required_symbols_of
    from trading_system.ops.config import load_settings
    from trading_system.ops.killswitch import FileKillSwitch, Heartbeat
    from trading_system.ops.notify import AlertManager, MemoryNotifier
    from trading_system.ops.orchestrator import Orchestrator
    from trading_system.ops.state import StateStore
    from trading_system.strategies.instruments import default_instrument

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
    last = store.last_successful("daily", Market.IN.value, "PAPER")
    session = args.session or (date.fromisoformat(last.session_date) if last else None)
    if session is None:
        raise SystemExit("no successful IN run in the copy; pass --session")
    report: dict[str, Any] = {"generated_at": datetime.now(UTC).isoformat(), "session": session.isoformat(),
                              "source": str(args.source), "checks": {}}
    app = load_app_config("paper", Market.IN)
    before = positions(settings, Market.IN)
    held = sorted(before["positions"])
    db = settings.paths.state_dir / "market_data.sqlite"
    old_reconciled, old_scan = legacy_stack(db)
    stack = build_data_stack(db, environ={})
    new_reconciled = stack.reconciled
    from trading_system.app.factory import _sleeve_strategy

    sleeves = [(_sleeve_strategy(s.strategy, Market.IN, dict(s.params), lambda _d: [], lambda: set(held)), s)
               for s in app.sleeves]
    required = {app.benchmark}
    for strategy, _ in sleeves:
        required |= required_symbols_of(strategy)
    instruments = [default_instrument(s, Market.IN) for s in sorted(required | set(held))]
    print(f"comparing {len(instruments)} instruments for {session} (first run downloads the bhavcopy history)...",
          flush=True)
    rows = compare_instruments(old_reconciled, new_reconciled, instruments, session, app.data_lookback_days)
    report["instruments"] = rows
    problems: list[str] = []
    explained: list[str] = []
    for symbol, row in rows.items():
        new = row.get("new", {})
        if new.get("source") != "nse_official":
            problems.append(f"{symbol}: new stack served by {new.get('source') or new.get('error')}")
        if not new.get("tradeable"):
            problems.append(f"{symbol}: new stack not tradeable ({new.get('failures') or new.get('error')})")
        if new.get("last") != session.isoformat():
            problems.append(f"{symbol}: new last bar {new.get('last')} != {session}")
        for key, tol in (("close_rel_diff", PRICE_TOL), ("open_rel_diff", PRICE_TOL)):
            if row.get(key) is not None and row[key] > tol:
                problems.append(f"{symbol}: {key} {row[key]:.3g} > {tol}")
        series = row.get("series") or {}
        if series.get("sessions_only_yahoo"):
            problems.append(f"{symbol}: official series lacks sessions {series['sessions_only_yahoo'][:5]}")
        if series.get("max_unexplained_gap", 0.0) > ADJ_GAP_TOL:
            problems.append(f"{symbol}: adj_close gap {series['max_unexplained_gap']:.3g} on "
                            f"{series['max_unexplained_gap_date']} > {ADJ_GAP_TOL}")
        if row.get("momentum_abs_diff") is not None and row["momentum_abs_diff"] > MOMENTUM_TOL:
            why = []
            if series.get("sessions_only_official"):
                why.append(f"Yahoo lacks sessions {series['sessions_only_official']}")
            if series.get("gap_days_yahoo_zero_volume"):
                why.append(f"Yahoo zero-volume bad prints {series['gap_days_yahoo_zero_volume']}")
            if series.get("max_unexplained_gap", 0.0) > PRICE_TOL:
                why.append(f"Yahoo price gap {series['max_unexplained_gap']:.3g} on "
                           f"{series['max_unexplained_gap_date']}")
            entry = f"{symbol}: 12-1 momentum {row['momentum_abs_diff']:.3g} apart; " + ("; ".join(why) or "?")
            (explained if why else problems).append(entry)
    report["checks"]["instrument_parity"] = problems or "ok"
    report["checks"]["explained_feature_differences"] = explained
    print(f"instrument parity: {len(problems)} problem(s), {len(explained)} explained difference(s)", flush=True)

    if args.targets:
        target_cmp: dict[str, Any] = {}
        universe = None
        from trading_system.app.factory import _universe

        universe = _universe(app, stack)
        for _strategy, sleeve in sleeves:
            out: dict[str, Any] = {}
            for label, reconciled, scan in (("old", old_reconciled, old_scan), ("new", new_reconciled, stack.scan)):
                strategy = _sleeve_strategy(sleeve.strategy, Market.IN, dict(sleeve.params), universe,
                                            lambda: set(held))
                gated = RunCachedProvider(reconciled)
                provider = TieredProvider(gated, scan, lambda: set(required) | set(held))
                try:
                    targets = strategy.compute_targets(session, provider)
                    out[label] = {t.instrument.symbol: float(t.weight) for t in targets}
                except Exception as exc:
                    out[label] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
            same = out["old"] == out["new"] or (
                set(out["old"]) == set(out["new"])
                and all(abs(out["old"][k] - out["new"][k]) < 1e-9 for k in out["old"]))
            target_cmp[sleeve.strategy] = {"identical": same, **out}
            if not same:
                problems.append(f"targets differ for sleeve {sleeve.strategy}")
            print(f"targets {sleeve.strategy}: {'identical' if same else 'DIFFERENT'}", flush=True)
        report["targets"] = target_cmp

    notifier = MemoryNotifier()
    alerts = AlertManager(notifier, environment="paper", store=store)
    orchestrator = Orchestrator(settings, store=store, alerts=alerts,
                                kill_switch=FileKillSwitch.for_paths(settings.paths),
                                components_factory=components_factory,
                                heartbeat=Heartbeat(settings.heartbeat_file))
    outcome = orchestrator.run_daily(Market.IN, session_date=session, force=True, dry_run=True)
    after = positions(settings, Market.IN)
    frozen_path = settings.paths.state_dir / "markets" / "IN" / "frozen.json"
    frozen = json.loads(frozen_path.read_text(encoding="utf-8")) if frozen_path.exists() else {}
    mark_diffs = {s: abs(Decimal(after["marks"][s]) / Decimal(before["marks"][s]) - 1)
                  for s in before["marks"] if s in after["marks"] and Decimal(before["marks"][s])}
    replay = {"status": outcome.status, "reason": outcome.reason,
              "orders_planned": (outcome.summary or {}).get("orders_planned", (outcome.summary or {}).get("targets")),
              "orders_sent": (outcome.summary or {}).get("orders_sent"),
              "positions_before": len(before["positions"]), "positions_after": len(after["positions"]),
              "same_positions": before["positions"] == after["positions"],
              "open_orders_before": before["open_orders"], "open_orders_after": after["open_orders"],
              "max_mark_rel_diff": float(max(mark_diffs.values(), default=Decimal(0))),
              "frozen": frozen, "summary": outcome.summary}
    report["replay"] = replay
    if outcome.status != "succeeded":
        problems.append(f"replay {outcome.status}: {outcome.reason}")
    if not replay["same_positions"]:
        problems.append("holdings changed during the replay")
    if replay["max_mark_rel_diff"] > PRICE_TOL:
        problems.append(f"marks moved by {replay['max_mark_rel_diff']:.3g}")
    if frozen:
        problems.append(f"frozen holdings after replay: {sorted(frozen)}")
    if after["open_orders"] != before["open_orders"] or (replay["orders_planned"] or 0):
        problems.append(f"orders planned/left open: {replay['orders_planned']} / {after['open_orders']}")
    report["problems"] = problems
    out_path = args.work / "parity_report.json"
    out_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps({"session": session.isoformat(), "instruments": len(rows), "holdings": len(held),
                      "replay": {k: replay[k] for k in ("status", "orders_planned", "orders_sent", "same_positions",
                                                        "max_mark_rel_diff", "positions_after")},
                      "problems": problems, "explained_differences": len(explained),
                      "report": str(out_path)}, indent=2, default=str))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
