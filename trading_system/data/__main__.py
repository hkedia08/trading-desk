"""Command-line entry point for the data layer (paper trading only).

    python -m trading_system.data update  --store var/md.sqlite --market IN --symbols RELIANCE TCS --start 2025-01-01
    python -m trading_system.data check   --store var/md.sqlite --market US --symbols SPY --start 2025-01-01
    python -m trading_system.data calendar --market IN --start 2026-11-01 --end 2026-11-30

``check`` exits with status 2 when any instrument fails its quality gate, so a
scheduler can refuse to run strategies on bad data.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime

from trading_system.core.models import Instrument, Market

from .calendars import default_calendars
from .errors import DataError
from .factory import build_market_data

EXCHANGE = {Market.IN: ("NSE", "INR"), Market.US: ("US", "USD")}


def _instrument(symbol: str, market: Market) -> Instrument:
    exchange, currency = EXCHANGE[market]
    return Instrument(symbol.upper(), market, exchange, currency)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m trading_system.data")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("update", "check"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--store", required=True)
        cmd.add_argument("--market", choices=[m.value for m in Market], required=True)
        cmd.add_argument("--symbols", nargs="+", required=True)
        cmd.add_argument("--start", type=date.fromisoformat, required=True)
        cmd.add_argument("--end", type=date.fromisoformat, default=None)
        cmd.add_argument("--no-reconcile", action="store_true")
    cal = sub.add_parser("calendar")
    cal.add_argument("--market", choices=[m.value for m in Market], required=True)
    cal.add_argument("--start", type=date.fromisoformat, required=True)
    cal.add_argument("--end", type=date.fromisoformat, required=True)
    fin = sub.add_parser("financials", help="India quarterly financials from filed XBRL (point-in-time)")
    fin.add_argument("--symbols", nargs="+", required=True)
    fin.add_argument("--as-of", type=datetime.fromisoformat, default=None,
                     help="ISO timestamp (default now); only filings broadcast on/before it are used")
    fin.add_argument("--store", default=None, help="SQLite document cache (e.g. var\\paper\\state\\reference\\"
                                                   "reference.sqlite); default: in memory")
    fin.add_argument("--standalone", action="store_true", help="prefer standalone over consolidated results")
    fin.add_argument("--max-requests", type=int, default=30)
    args = parser.parse_args(argv)
    if args.command == "financials":
        from .india_financials import IndiaFinancials
        from .store import BarStore

        documents = BarStore(args.store) if args.store else None
        as_of = args.as_of or datetime.now(UTC)
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=UTC)
        source = IndiaFinancials(documents=documents, max_requests=args.max_requests)
        for symbol in args.symbols:
            row = source.point_in_time(symbol, as_of, consolidated=not args.standalone)
            print(json.dumps(row if row is not None else {"symbol": symbol.upper(), "status": "unavailable",
                                                          "error": source.status.get(symbol.upper())}))
        return 0 if all(s not in source.status for s in (x.upper() for x in args.symbols)) else 1
    market = Market(args.market)

    if args.command == "calendar":
        calendar = default_calendars()[market]
        now = datetime.now(UTC)
        for day in calendar.sessions(args.start, args.end):
            hours = calendar.session_hours(day)
            if hours is None:
                raise RuntimeError(f"{market.value} calendar has no session hours for session {day}")
            print(json.dumps({"date": str(day), "open": str(hours.open), "close": str(hours.close),
                              "kind": hours.kind, "complete": calendar.is_session_complete(day, now)}))
        return 0

    data = build_market_data(args.store, reconcile=not args.no_reconcile)
    end = args.end or datetime.now(UTC).date()
    failed = 0
    for symbol in args.symbols:
        instrument = _instrument(symbol, market)
        try:
            frame, report = data.evaluate(instrument, args.start, end)
        except DataError as exc:
            failed += 1
            print(json.dumps({"symbol": symbol, "status": "ERROR", "error": str(exc)}))
            continue
        failed += 0 if report.tradeable else 1
        if args.command == "update":
            print(json.dumps({"symbol": symbol, "bars": len(frame), "last": str(frame.index[-1].date()),
                              "status": report.status.name, "tradeable": report.tradeable}))
        else:
            print(report.to_json())
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
