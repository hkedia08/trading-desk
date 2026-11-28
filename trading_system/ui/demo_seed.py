"""Deterministic, 100% offline synthetic demo state generator for Trading Desk.

Populates a dedicated demo directory (default ``<TS_HOME>/var/demo`` — never ``var/paper``)
with realistic multi-month paper state matching the real production schemas and a synthetic
research ledger directory so every dashboard tab renders live charts and tables offline.

This module is strictly for generating synthetic demo fixtures; it is never imported by the
read-only web server or production trading pipeline.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import random
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.broker.paper import _SCHEMA as BROKER_SCHEMA
from trading_system.core.layout import StateLayout
from trading_system.core.models import Market
from trading_system.data.calendars import default_calendars
from trading_system.data.errors import CalendarCoverageError
from trading_system.data.store import _SCHEMA as BARS_SCHEMA
from trading_system.oms.store import _SCHEMA as OMS_SCHEMA
from trading_system.ops.state import _SCHEMA as OPS_SCHEMA

IST = ZoneInfo("Asia/Kolkata")
ET = ZoneInfo("America/New_York")
DEMO_SEED_VERSION = 1
DEMO_MARKER_NAME = "demo_seed.json"
DEMO_SEED_RNG = 20261128
DEMO_SESSIONS = 62
FORWARD_SESSIONS = 45


@dataclass(frozen=True)
class DemoPaths:
    """Paths populated by :func:`seed_demo_state`."""

    home: Path
    state_dir: Path
    report_dir: Path
    research_dir: Path
    seeded: bool
    snapshot_at: datetime


@dataclass(frozen=True)
class _StockSpec:
    symbol: str
    isin: str
    sleeve: str
    start_price: float
    drift: float
    vol: float
    target_weight: float
    sector: str = ""
    lot_size: int = 1


_IN_CORE = _StockSpec("NIFTYBEES", "INF204KB14I2", "in_buy_hold", 274.50, 0.0008, 0.0075, 0.392)

_IN_HOLDINGS: tuple[_StockSpec, ...] = (
    # in_low_vol (8 NSE names, ~29% combined)
    _StockSpec("ITC", "INE154A01025", "in_low_vol", 472.0, 0.0006, 0.0095, 0.036),
    _StockSpec("HDFCBANK", "INE040A01034", "in_low_vol", 1685.0, 0.0008, 0.0105, 0.036),
    _StockSpec("TCS", "INE467B01029", "in_low_vol", 4080.0, -0.0004, 0.0105, 0.036),
    _StockSpec("INFY", "INE009A01021", "in_low_vol", 1845.0, 0.0005, 0.0110, 0.036),
    _StockSpec("SUNPHARMA", "INE044A01036", "in_low_vol", 1780.0, 0.0010, 0.0100, 0.036),
    _StockSpec("POWERGRID", "INE752E01010", "in_low_vol", 324.0, 0.0004, 0.0100, 0.036),
    _StockSpec("MARICO", "INE196A01026", "in_low_vol", 652.0, -0.0005, 0.0105, 0.035),
    _StockSpec("HINDUNILVR", "INE030A01027", "in_low_vol", 2540.0, -0.0003, 0.0090, 0.035),
    # in_momentum_v1 (8 NSE names, ~29% combined)
    _StockSpec("RELIANCE", "INE002A01018", "in_momentum_v1", 1265.0, 0.0011, 0.0135, 0.037),
    _StockSpec("TITAN", "INE280A01028", "in_momentum_v1", 3390.0, 0.0009, 0.0145, 0.036),
    _StockSpec("BAJAJFINSV", "INE918I01026", "in_momentum_v1", 1640.0, 0.0012, 0.0150, 0.036),
    _StockSpec("BEL", "INE263A01024", "in_momentum_v1", 288.0, 0.0016, 0.0175, 0.037),
    _StockSpec("HAL", "INE066F01020", "in_momentum_v1", 4210.0, 0.0014, 0.0165, 0.036),
    _StockSpec("TRENT", "INE849A01020", "in_momentum_v1", 6720.0, -0.0006, 0.0180, 0.035),
    _StockSpec("LT", "INE018A01030", "in_momentum_v1", 3520.0, 0.0010, 0.0135, 0.036),
    _StockSpec("NTPC", "INE733E01010", "in_momentum_v1", 388.0, -0.0004, 0.0140, 0.035),
)

_IN_LEGACY: tuple[_StockSpec, ...] = (
    _StockSpec("GOLDBEES", "INF204KB17I5", "in_etf_dual_momentum", 63.50, 0.0007, 0.0080, 0.12),
    _StockSpec("PHARMABEES", "INF204KB18I3", "in_etf_dual_momentum", 22.40, 0.0005, 0.0095, 0.10),
)

_US_CORE = _StockSpec("SPY", "US78462F1030", "us_buy_hold", 568.00, 0.0009, 0.0072, 0.978)

_US_LEGACY: tuple[_StockSpec, ...] = (
    _StockSpec("QQQ", "US46090E1038", "us_etf_dual_momentum", 488.0, 0.0011, 0.0105, 0.16, "ETF"),
    _StockSpec("XLK", "US81369Y8030", "us_etf_dual_momentum", 228.0, 0.0010, 0.0110, 0.14, "ETF"),
    _StockSpec("XLE", "US81369Y5069", "us_etf_dual_momentum", 91.5, 0.0003, 0.0125, 0.10, "ETF"),
    _StockSpec("AAPL", "US0378331005", "us_core_satellite", 226.0, 0.0008, 0.0115, 0.04, "Information Technology"),
    _StockSpec("NVDA", "US67066G1040", "us_core_satellite", 132.0, 0.0015, 0.0210, 0.04, "Information Technology"),
    _StockSpec("AVGO", "US11135F1012", "us_core_satellite", 174.0, 0.0012, 0.0175, 0.04, "Information Technology"),
    _StockSpec("LLY", "US5324571083", "us_core_satellite", 885.0, -0.0003, 0.0145, 0.04, "Health Care"),
    _StockSpec("JPM", "US46625H1005", "us_core_satellite", 222.0, 0.0010, 0.0110, 0.04, "Financials"),
)

_MAINTENANCE_JOBS = (
    "backup",
    "calendar_sync",
    "calendar_verify",
    "corporate_action_watch",
    "daily_heartbeat",
    "disk_space",
    "missed_runs",
    "rates_staleness",
    "reference_data_refresh",
    "universe_refresh",
)


def _assert_not_production_paper(home: Path) -> None:
    """Refuse to write synthetic demo files into ``var/paper``."""
    resolved = home.resolve()
    parts = [p.lower() for p in resolved.parts]
    for i in range(len(parts) - 1):
        if parts[i] == "var" and parts[i + 1] == "paper":
            raise ValueError(
                f"Refusing to seed demo data into production var/paper directory ({resolved}); "
                "use a dedicated demo directory (e.g. var/demo)."
            )


def _trading_sessions(market: Market, count: int, anchor_now: datetime) -> list[date]:
    """Return ``count`` completed sessions ending at the latest completed session <= ``anchor_now``."""
    cals = default_calendars()
    cal = cals[market]
    try:
        end_day = cal.last_completed_session(anchor_now)
    except CalendarCoverageError:
        end_day = _prev_weekday(anchor_now.astimezone(cal.tz).date() - timedelta(days=1))

    sessions: list[date] = []
    cur = end_day
    while len(sessions) < count:
        try:
            is_open = cal.is_session(cur)
        except CalendarCoverageError:
            is_open = cur.weekday() < 5
        if is_open:
            sessions.append(cur)
        cur -= timedelta(days=1)
    sessions.reverse()
    return sessions


def _next_session(market: Market, d: date) -> date:
    cals = default_calendars()
    cal = cals[market]
    try:
        return cal.next_session(d)
    except CalendarCoverageError:
        nxt = d + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt


def _prev_weekday(d: date) -> date:
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _db(path: Path, schema: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(schema)
    return conn


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n", encoding="utf-8")


def _hash_chain(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add sequential ``seq`` and SHA-256 ``prev_hash``/``hash`` fields matching risk/kill-switch logs."""
    prev = "0" * 64
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        entry = {**row, "seq": idx, "prev_hash": prev}
        digest = hashlib.sha256(json.dumps(entry, sort_keys=True).encode("utf-8")).hexdigest()
        entry["hash"] = digest
        prev = digest
        out.append(entry)
    return out


def _synth_ohlcv(
    rng: random.Random,
    sessions: list[date],
    base_rets: list[float],
    spec: _StockSpec,
    beta: float,
) -> list[dict[str, Any]]:
    """Generate realistic daily OHLCV bars correlated with ``base_rets``."""
    bars: list[dict[str, Any]] = []
    price = spec.start_price
    base_vol = 2_400_000 if spec.symbol in ("NIFTYBEES", "SPY", "QQQ") else 620_000
    for i, d in enumerate(sessions):
        if i == 0:
            close = round(price, 2)
            op = round(close * (1.0 - rng.uniform(-0.003, 0.003)), 2)
        else:
            idio = rng.gauss(spec.drift, spec.vol)
            ret = max(-0.075, min(0.085, beta * base_rets[i] + (1.0 - beta * 0.5) * idio))
            op = round(price * (1.0 + rng.gauss(0.0, spec.vol * 0.25)), 2)
            close = round(max(1.0, price * (1.0 + ret)), 2)
        hi = round(max(op, close) * (1.0 + abs(rng.gauss(0.0, spec.vol * 0.45))), 2)
        lo = round(max(0.5, min(op, close) * (1.0 - abs(rng.gauss(0.0, spec.vol * 0.45)))), 2)
        vol = int(base_vol * rng.uniform(0.72, 1.45))
        bars.append({"date": d, "open": op, "high": hi, "low": lo, "close": close, "volume": vol})
        price = close
    return bars


def _market_factor_returns(rng: random.Random, n: int, *, drift: float, vol: float) -> list[float]:
    """Synthetic index return path with a realistic mid-window pullback and recovery."""
    rets = [0.0]
    for i in range(1, n):
        # Introduce a visible ~3-4% mid-window pullback so underwater drawdown charts look authentic.
        regime = -0.0032 if 18 <= i <= 29 else (0.0018 if 30 <= i <= 44 else drift)
        rets.append(max(-0.035, min(0.035, rng.gauss(regime, vol))))
    return rets


def _in_fees(side: str, notional: float) -> tuple[float, dict[str, str]]:
    """Indian CNC delivery statutory fee breakdown."""
    stt = round(notional * 0.001, 2)
    exch = round(notional * 0.0000297, 2)
    sebi = round(notional * 0.000001, 2)
    stamp = round(notional * 0.00015, 2) if side == "BUY" else 0.0
    gst = round((exch + sebi) * 0.18, 2)
    dp = 15.93 if side == "SELL" else 0.0
    total = round(stt + exch + sebi + stamp + gst + dp, 2)
    items = {
        "brokerage": "0.00",
        "stt": f"{stt:.2f}",
        "exchange_txn": f"{exch:.2f}",
        "sebi": f"{sebi:.2f}",
        "stamp_duty": f"{stamp:.2f}",
        "gst": f"{gst:.2f}",
    }
    if dp > 0:
        items["dp_charge"] = f"{dp:.2f}"
    return total, items


def _us_fees(side: str, notional: float) -> tuple[float, dict[str, str]]:
    """U.S. cash equity regulatory fee breakdown."""
    sec = round(notional * 0.0000278, 2) if side == "SELL" else 0.0
    taf = round(min(8.30, max(0.01, notional * 0.000005)), 2) if side == "SELL" else 0.0
    total = round(sec + taf, 2)
    return total, {"brokerage": "0.00", "sec_fee": f"{sec:.2f}", "finra_taf": f"{taf:.2f}"}


def _instrument_dict(market: str, spec: _StockSpec) -> dict[str, Any]:
    return {
        "currency": "INR" if market == "IN" else "USD",
        "exchange": "NSE" if market == "IN" else "NYSE",
        "isin": spec.isin,
        "lot_size": spec.lot_size,
        "market": market,
        "symbol": spec.symbol,
        "tick_size": "0.05" if market == "IN" else "0.01",
    }


def _session_run_ts(market: str, session_day: date, *, minute_offset: int = 0) -> datetime:
    if market == "IN":
        local = datetime.combine(session_day, time(19, 0), tzinfo=IST) + timedelta(minutes=minute_offset)
    else:
        local = datetime.combine(session_day + timedelta(days=1), time(9, 0), tzinfo=IST) + timedelta(
            minutes=minute_offset
        )
    return local.astimezone(UTC)


def _open_fill_ts(market: str, session_day: date) -> datetime:
    if market == "IN":
        return datetime.combine(session_day, time(9, 15), tzinfo=IST).astimezone(UTC)
    return datetime.combine(session_day, time(9, 30), tzinfo=ET).astimezone(UTC)


@dataclass
class _MarketResult:
    market: str
    currency: str
    account_id: str
    benchmark: str
    sessions: list[date]
    equity_curve: list[tuple[date, float]]
    bench_curve: list[tuple[date, float]]
    positions: dict[str, dict[str, Any]]
    cash: float
    initial_cash: float
    rebalance_day: date
    pending_order_count: int
    latest_fills: int
    latest_fees: float
    latest_realized: float
    symbols: list[str]


def _seed_market(
    *,
    market: str,
    layout: StateLayout,
    bars_conn: sqlite3.Connection,
    ops_conn: sqlite3.Connection,
    sessions: list[date],
    specs: list[_StockSpec],
    legacy_specs: list[_StockSpec],
    benchmark_spec: _StockSpec,
    initial_cash: float,
    fractional: bool,
    rng: random.Random,
    snapshot_at: datetime,
) -> _MarketResult:
    currency = "INR" if market == "IN" else "USD"
    account_id = f"paper-{market.lower()}"
    mkt_layout = layout.market(market)
    source = "nse_official" if market == "IN" else "yahoo"

    # 1. Generate synthetic OHLCV series for all symbols + benchmark + legacy symbols
    base_rets = _market_factor_returns(
        rng, len(sessions), drift=benchmark_spec.drift, vol=benchmark_spec.vol
    )
    all_specs = {s.symbol: s for s in [benchmark_spec, *specs, *legacy_specs]}
    bars_by_sym: dict[str, list[dict[str, Any]]] = {}
    for sym, spec in all_specs.items():
        beta = 1.0 if sym == benchmark_spec.symbol else (0.55 if "low_vol" in spec.sleeve else 0.85)
        bars_by_sym[sym] = _synth_ohlcv(rng, sessions, base_rets, spec, beta)

    # Persist bars, coverage, fetches into market_data.sqlite
    fetched_iso = _session_run_ts(market, sessions[-1]).isoformat(timespec="seconds")
    for sym, sbars in bars_by_sym.items():
        cur = bars_conn.execute(
            "INSERT INTO fetches (market, symbol, source, url, fetched_at, written_at, start, end, rows, "
            "sha256, basis, inserted, updated, meta_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                market, sym, source, f"synthetic://demo/{source}/{sym}", fetched_iso, fetched_iso,
                sessions[0].isoformat(), sessions[-1].isoformat(), len(sbars),
                hashlib.sha256(f"demo:{market}:{sym}".encode()).hexdigest(),
                "adjusted", len(sbars), 0, json.dumps({"demo": True, "notes": []}),
            ),
        )
        fetch_id = cur.lastrowid
        bars_conn.executemany(
            "INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    market, sym, source, b["date"].isoformat(),
                    b["open"], b["high"], b["low"], b["close"], b["close"], float(b["volume"]), fetch_id,
                )
                for b in sbars
            ],
        )
        bars_conn.execute(
            "INSERT INTO coverage VALUES (?,?,?,?,?,?)",
            (market, sym, source, sessions[0].isoformat(), sessions[-1].isoformat(), fetched_iso),
        )

    # 2. Simulate two clean rebalance cycles: initial build (day 0 -> fill day 1) and changeover (day ~24 / ~38)
    rebal_idx = 26 if market == "IN" else 38
    rebal_signal_day = sessions[rebal_idx]
    rebal_fill_day = sessions[rebal_idx + 1]
    slippage = 0.0005 if market == "IN" else 0.0003

    cash = initial_cash
    holdings: dict[str, dict[str, Any]] = {}  # sym -> {qty, avg_cost, realized, spec}
    orders_rows: list[tuple[Any, ...]] = []
    broker_orders_rows: list[tuple[Any, ...]] = []
    order_events_rows: list[tuple[Any, ...]] = []
    oms_fills_rows: list[tuple[Any, ...]] = []
    broker_fills_rows: list[tuple[Any, ...]] = []
    risk_audit_rows: list[dict[str, Any]] = [
        {"event": "engine_started", "ts": _session_run_ts(market, sessions[0], minute_offset=-5).isoformat(),
         "account_id": account_id, "mode": "PAPER"},
    ]
    risk_orders_state: dict[str, dict[str, Any]] = {}
    order_seq = 0

    def _round_qty(raw: float) -> int | float:
        if fractional:
            return round(math.floor(raw * 1_000_000) / 1_000_000, 6)
        return math.floor(raw)

    def _record_trade(
        *,
        signal_day: date,
        fill_day: date,
        spec: _StockSpec,
        side: str,
        qty: int | float,
        strategy_id: str,
        warnings: list[str] | None = None,
        adjusted_from: int | float | None = None,
    ) -> tuple[float, float]:
        nonlocal cash, order_seq
        order_seq += 1
        coid = f"{market}-{signal_day.strftime('%Y%m%d')}-{order_seq:03d}-{spec.symbol}"
        boid = "paper-" + hashlib.sha256(coid.encode()).hexdigest()[:16]
        inst = _instrument_dict(market, spec)
        fill_bar = bars_by_sym[spec.symbol][sessions.index(fill_day)]
        fill_px = round(fill_bar["open"] * (1.0 + slippage if side == "BUY" else 1.0 - slippage), 2)
        notional = fill_px * float(qty)
        fees, fee_items = _in_fees(side, notional) if market == "IN" else _us_fees(side, notional)

        created_ts = _session_run_ts(market, signal_day, minute_offset=2).isoformat()
        submitted_ts = _session_run_ts(market, signal_day, minute_offset=3).isoformat()
        filled_ts = _open_fill_ts(market, fill_day).isoformat()
        recorded_ts = _session_run_ts(market, fill_day, minute_offset=1).isoformat()

        realized = 0.0
        if side == "BUY":
            cash -= notional + fees
            h = holdings.get(spec.symbol)
            if h is None:
                holdings[spec.symbol] = {
                    "qty": qty,
                    "avg_cost": (notional + fees) / float(qty),
                    "realized": 0.0,
                    "spec": spec,
                }
            else:
                new_qty = round(float(h["qty"]) + float(qty), 6) if fractional else int(h["qty"]) + int(qty)
                total_cost = float(h["qty"]) * float(h["avg_cost"]) + notional + fees
                h["qty"] = new_qty
                h["avg_cost"] = total_cost / float(new_qty)
                h["spec"] = spec
        else:
            h = holdings[spec.symbol]
            sell_qty = min(float(qty), float(h["qty"]))
            qty = round(sell_qty, 6) if fractional else round(sell_qty)
            notional = fill_px * float(qty)
            fees, fee_items = _in_fees(side, notional) if market == "IN" else _us_fees(side, notional)
            realized = round((fill_px - float(h["avg_cost"])) * float(qty) - fees, 2)
            cash += notional - fees
            rem = round(float(h["qty"]) - float(qty), 6) if fractional else int(h["qty"]) - int(qty)
            h["qty"] = rem
            h["realized"] = round(float(h["realized"]) + realized, 2)

        qty_payload: Any = f"{qty:.6f}" if fractional else int(qty)
        order_obj = {
            "client_order_id": coid,
            "created_at": created_ts,
            "instrument": inst,
            "order_type": "MOO",
            "quantity": qty_payload,
            "side": side,
            "strategy_id": strategy_id,
        }
        order_json = json.dumps(order_obj, sort_keys=True)
        fp = hashlib.sha256(order_json.encode()).hexdigest()[:16]

        orders_rows.append((
            coid, strategy_id, spec.symbol, order_json, "FILLED", boid,
            qty, f"{fill_px:.2f}", 1, None, json.dumps(["approved by risk engine"]),
            created_ts, recorded_ts,
        ))
        broker_orders_rows.append((
            coid, boid, fp, order_json, spec.symbol, side, "FILLED", qty, created_ts, recorded_ts, None,
        ))
        order_events_rows.extend([
            (coid, None, "NEW", created_ts, "planned from month-end rebalance targets"),
            (coid, "NEW", "SUBMITTED", submitted_ts, "accepted by paper broker (MOO)"),
            (coid, "SUBMITTED", "FILLED", recorded_ts, f"filled {qty} @ {fill_px:.2f}"),
        ])
        fkey = hashlib.sha256(f"{coid}|{boid}|{filled_ts}".encode()).hexdigest()[:32]
        oms_fills_rows.append((
            fkey, coid, boid, json.dumps(inst, sort_keys=True), side, qty,
            f"{fill_px:.2f}", f"{fees:.2f}", filled_ts, f"{realized:.2f}", recorded_ts,
        ))
        broker_fills_rows.append((
            f"bf-{fkey[:16]}", coid, boid, json.dumps(inst, sort_keys=True), side, qty,
            f"{fill_px:.2f}", f"{fees:.2f}", json.dumps(fee_items, sort_keys=True),
            filled_ts, fill_day.isoformat(),
        ))
        decision_reasons = (
            [f"downsized from {adjusted_from} to {qty} to respect 10.0% single-name cap"]
            if adjusted_from is not None
            else ["approved: pre-trade and portfolio limits passed"]
        )
        risk_audit_rows.append({
            "event": "decision",
            "approved": True,
            "ts": created_ts,
            "reasons": decision_reasons,
            "warnings": warnings or [],
            "adjusted_quantity": qty_payload if adjusted_from is not None else None,
            "order": {
                "client_order_id": coid,
                "symbol": spec.symbol,
                "side": side,
                "quantity": adjusted_from if adjusted_from is not None else qty_payload,
                "strategy_id": strategy_id,
            },
        })
        risk_orders_state[coid] = {
            "client_order_id": coid,
            "strategy_id": strategy_id,
            "market": market,
            "symbol": spec.symbol,
            "side": side,
            "quantity": qty_payload,
            "order_type": "MOO",
            "limit_price": None,
            "approved_at": created_ts,
            "trading_day": fill_day.isoformat(),
            "notional": f"{notional:.2f}",
            "est_cost": f"{fees:.2f}",
            "fingerprint": fp,
            "filled_quantity": qty_payload,
            "open": False,
            "fill_keys": [fkey],
        }
        return fees, realized

    # Track daily equity by stepping through sessions chronologically
    equity_curve: list[tuple[date, float]] = []
    bench_curve: list[tuple[date, float]] = []
    rebal_fees = 0.0
    rebal_realized = 0.0
    rebal_fills_count = 0
    downsized_note: str | None = None

    for idx, day in enumerate(sessions):
        # Cycle 1 initial build fills at session 1 open
        if idx == 1:
            if market == "IN":
                # Build NIFTYBEES (~28%), legacy ETFs (~22%), and first wave of stocks (~46%)
                init_allocs: list[tuple[_StockSpec, float]] = [
                    (benchmark_spec, 0.28),
                    *[(s, s.target_weight) for s in legacy_specs],
                    *[(s, s.target_weight * 0.82) for s in specs],
                ]
            else:
                # Pre-changeover US mix: 38% SPY + legacy ETFs + legacy satellite stocks
                init_allocs = [
                    (benchmark_spec, 0.38),
                    *[(s, s.target_weight) for s in legacy_specs],
                ]
            for spec, w in init_allocs:
                px_ref = bars_by_sym[spec.symbol][0]["close"]
                q = _round_qty((initial_cash * w) / px_ref)
                if q > 0:
                    _record_trade(
                        signal_day=sessions[0], fill_day=day, spec=spec, side="BUY", qty=q, strategy_id=spec.sleeve
                    )

        # Cycle 2 month-end strategy changeover fills at rebal_idx + 1 open
        if idx == rebal_idx + 1:
            # 1) Exit legacy positions first (sells before buys)
            for lspec in legacy_specs:
                h = holdings.get(lspec.symbol)
                if h and float(h["qty"]) > 0:
                    f, r = _record_trade(
                        signal_day=rebal_signal_day, fill_day=rebal_fill_day, spec=lspec,
                        side="SELL", qty=h["qty"], strategy_id=lspec.sleeve,
                    )
                    rebal_fees += f
                    rebal_realized += r
                    rebal_fills_count += 1
            # 2) Compute current equity at signal close to size target weights cleanly
            sig_eq = cash + sum(
                float(h["qty"]) * bars_by_sym[sym][rebal_idx]["close"]
                for sym, h in holdings.items() if float(h["qty"]) > 0
            )
            targets: list[tuple[_StockSpec, float]] = [(benchmark_spec, benchmark_spec.target_weight)]
            if market == "IN":
                targets.extend((s, s.target_weight) for s in specs)
            for spec, w in targets:
                px_ref = bars_by_sym[spec.symbol][rebal_idx]["close"]
                target_qty = _round_qty((sig_eq * w) / px_ref)
                cur_qty = holdings[spec.symbol]["qty"] if spec.symbol in holdings else 0
                delta = round(float(target_qty) - float(cur_qty), 6) if fractional else int(target_qty) - int(cur_qty)
                if (fractional and abs(delta) * px_ref < 50.0) or (not fractional and delta == 0):
                    continue
                if delta > 0:
                    max_affordable = _round_qty(max(0.0, (cash - sig_eq * 0.015) / (px_ref * 1.015)))
                    buy_qty = min(delta, max_affordable)
                    if buy_qty > 0:
                        adj_from = (int(buy_qty) + 3) if (market == "IN" and spec.symbol == "HAL") else None
                        if adj_from is not None:
                            downsized_note = f"HAL {adj_from} -> {buy_qty}"
                        warns = (
                            ["daily turnover 168.4% within 200% changeover limit"]
                            if market == "US" and spec.symbol == "SPY"
                            else None
                        )
                        f, r = _record_trade(
                            signal_day=rebal_signal_day, fill_day=rebal_fill_day, spec=spec,
                            side="BUY", qty=buy_qty, strategy_id=spec.sleeve,
                            warnings=warns, adjusted_from=adj_from,
                        )
                        rebal_fees += f
                        rebal_realized += r
                        rebal_fills_count += 1
                elif delta < 0:
                    f, r = _record_trade(
                        signal_day=rebal_signal_day, fill_day=rebal_fill_day, spec=spec,
                        side="SELL", qty=abs(delta), strategy_id=spec.sleeve,
                    )
                    rebal_fees += f
                    rebal_realized += r
                    rebal_fills_count += 1

            # Illustrative risk rejection on IN so /risk showcases a real rejected order
            if market == "IN":
                risk_audit_rows.append({
                    "event": "decision",
                    "approved": False,
                    "ts": _session_run_ts(market, rebal_signal_day, minute_offset=4).isoformat(),
                    "reasons": ["position weight 11.4% exceeds 10.0% max_position_weight"],
                    "warnings": [],
                    "adjusted_quantity": None,
                    "order": {
                        "client_order_id": f"IN-{rebal_signal_day.strftime('%Y%m%d')}-999-TRENT",
                        "symbol": "TRENT",
                        "side": "BUY",
                        "quantity": 18,
                        "strategy_id": "in_momentum_v1",
                    },
                })

        # Mark portfolio at session close
        mv = sum(
            float(h["qty"]) * bars_by_sym[sym][idx]["close"]
            for sym, h in holdings.items() if float(h["qty"]) > 0
        )
        eq = round(cash + mv, 2)
        equity_curve.append((day, eq))
        bench_curve.append((day, bars_by_sym[benchmark_spec.symbol][idx]["close"]))

    # Add 1 pending next-open MOO order on IN so the Desk and Orders views demonstrate live MOO lifecycle
    pending_count = 0
    if market == "IN":
        pending_count = 1
        order_seq += 1
        p_spec = next(s for s in specs if s.symbol == "MARICO")
        p_qty = 10
        next_open_day = _next_session(Market.IN, sessions[-1])
        coid = f"IN-{sessions[-1].strftime('%Y%m%d')}-{order_seq:03d}-{p_spec.symbol}"
        boid = "paper-" + hashlib.sha256(coid.encode()).hexdigest()[:16]
        inst = _instrument_dict(market, p_spec)
        created_ts = _session_run_ts(market, sessions[-1], minute_offset=2).isoformat()
        submitted_ts = _session_run_ts(market, sessions[-1], minute_offset=3).isoformat()
        order_obj = {
            "client_order_id": coid,
            "created_at": created_ts,
            "instrument": inst,
            "order_type": "MOO",
            "quantity": p_qty,
            "side": "BUY",
            "strategy_id": p_spec.sleeve,
        }
        order_json = json.dumps(order_obj, sort_keys=True)
        fp = hashlib.sha256(order_json.encode()).hexdigest()[:16]
        orders_rows.append((
            coid, p_spec.sleeve, p_spec.symbol, order_json, "SUBMITTED", boid,
            0, None, 1, None, json.dumps(["approved by risk engine"]),
            created_ts, submitted_ts,
        ))
        broker_orders_rows.append((
            coid, boid, fp, order_json, p_spec.symbol, "BUY", "SUBMITTED", 0, created_ts, submitted_ts, None,
        ))
        order_events_rows.extend([
            (coid, None, "NEW", created_ts, "planned from drift-completion check"),
            (coid, "NEW", "SUBMITTED", submitted_ts, "accepted by paper broker (queued for next open)"),
        ])
        p_close = bars_by_sym[p_spec.symbol][-1]["close"]
        risk_audit_rows.append({
            "event": "decision",
            "approved": True,
            "ts": created_ts,
            "reasons": ["approved: pre-trade and portfolio limits passed"],
            "warnings": [],
            "adjusted_quantity": None,
            "order": {
                "client_order_id": coid,
                "symbol": p_spec.symbol,
                "side": "BUY",
                "quantity": p_qty,
                "strategy_id": p_spec.sleeve,
            },
        })
        risk_orders_state[coid] = {
            "client_order_id": coid,
            "strategy_id": p_spec.sleeve,
            "market": market,
            "symbol": p_spec.symbol,
            "side": "BUY",
            "quantity": p_qty,
            "order_type": "MOO",
            "limit_price": None,
            "approved_at": created_ts,
            "trading_day": next_open_day.isoformat(),
            "notional": f"{p_qty * p_close:.2f}",
            "est_cost": f"{_in_fees('BUY', p_qty * p_close)[0]:.2f}",
            "fingerprint": fp,
            "filled_quantity": 0,
            "open": True,
            "fill_keys": [],
        }

    # 3. Write oms.sqlite
    oms = _db(mkt_layout.oms_db, OMS_SCHEMA)
    oms.executemany(
        "INSERT INTO orders (client_order_id, strategy_id, symbol, order_json, status, broker_order_id, "
        "filled_qty, avg_fill_price, attempts, last_error, reasons_json, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        orders_rows,
    )
    oms.executemany(
        "INSERT INTO order_events (client_order_id, from_status, to_status, at, detail) VALUES (?,?,?,?,?)",
        order_events_rows,
    )
    oms.executemany(
        "INSERT INTO fills (fill_key, client_order_id, broker_order_id, instrument_json, side, quantity, "
        "price, fees, filled_at, realized_pnl, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        oms_fills_rows,
    )
    oms.executemany(
        "INSERT INTO ledger_meta VALUES (?,?)",
        [
            ("cash", f"{cash:.2f}"),
            ("currency", currency),
            ("account_id", account_id),
            ("seeded_at", _session_run_ts(market, sessions[0]).isoformat()),
            ("paper_settled_through", sessions[-1].isoformat()),
        ],
    )
    for sym, h in sorted(holdings.items()):
        if float(h["qty"]) > 0:
            oms.execute(
                "INSERT INTO ledger_positions VALUES (?,?,?,?)",
                (sym, json.dumps(_instrument_dict(market, h["spec"]), sort_keys=True),
                 h["qty"], f"{h['avg_cost']:.4f}"),
            )
    recon_notes = [f"{pending_count} order(s) queued for next open"] if pending_count else []
    oms.execute(
        "INSERT INTO reconciliations (at, ok, report_json) VALUES (?,?,?)",
        (
            _session_run_ts(market, sessions[-1], minute_offset=4).isoformat(),
            1,
            json.dumps({
                "ok": True,
                "cash_difference": "0.00",
                "currency": currency,
                "notes": recon_notes,
                "position_discrepancies": [],
            }),
        ),
    )
    oms.commit()
    oms.close()

    # 4. Write paper_broker.sqlite
    broker = _db(mkt_layout.broker_db, BROKER_SCHEMA)
    broker.executemany(
        "INSERT INTO meta VALUES (?,?)",
        [
            ("account_id", account_id),
            ("market", market),
            ("currency", currency),
            ("initial_cash", f"{initial_cash:.2f}"),
            ("cash", f"{cash:.2f}"),
            ("mode", "PAPER"),
        ],
    )
    broker.executemany(
        "INSERT INTO orders (client_order_id, broker_order_id, fingerprint, order_json, symbol, side, "
        "status, filled_qty, created_at, updated_at, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        broker_orders_rows,
    )
    broker.executemany(
        "INSERT INTO fills (fill_id, client_order_id, broker_order_id, instrument_json, side, quantity, "
        "price, fees, fee_items, filled_at, session_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        broker_fills_rows,
    )
    for sym, h in sorted(holdings.items()):
        # Keep closed legacy positions with qty=0 so realized_pnl totals include them cleanly.
        broker.execute(
            "INSERT INTO positions VALUES (?,?,?,?,?)",
            (
                sym,
                json.dumps(_instrument_dict(market, h["spec"]), sort_keys=True),
                h["qty"],
                f"{h['avg_cost']:.4f}",
                f"{h['realized']:.2f}",
            ),
        )
        if float(h["qty"]) > 0:
            last_bar = bars_by_sym[sym][-1]
            broker.execute(
                "INSERT INTO marks VALUES (?,?,?)",
                (sym, f"{last_bar['close']:.2f}", last_bar["date"].isoformat()),
            )
    broker.executemany(
        "INSERT INTO sessions VALUES (?,?)",
        [(d.isoformat(), _session_run_ts(market, d).isoformat()) for d in sessions],
    )
    broker.commit()
    broker.close()

    # 5. Write risk state.json & hash-chained audit.jsonl
    hwm_day, hwm_val = max(equity_curve, key=lambda kv: kv[1])
    _sod_day, sod_val = equity_curve[-2]
    _write_json(
        mkt_layout.risk_state,
        {
            "version": 1,
            "audit_seq": len(risk_audit_rows),
            "pending": None,
            "accounts": {
                account_id: {
                    "high_water_mark": f"{hwm_val:.2f}",
                    "high_water_mark_at": _session_run_ts(market, hwm_day, minute_offset=5).isoformat(),
                    "sod_day": sessions[-1].isoformat(),
                    "sod_equity": f"{sod_val:.2f}",
                    "sod_source": "pinned",
                    "loss_breached_day": None,
                    "equity_history": {d.isoformat(): f"{v:.2f}" for d, v in equity_curve[-15:]},
                    "orders": risk_orders_state,
                    "strategy_books": {},
                }
            },
        },
    )
    _write_jsonl(mkt_layout.risk_audit_log, _hash_chain(risk_audit_rows))

    # 6. Corporate action review queue (clean: 0 frozen pending, 1 resolved historical example on IN)
    ca_items: dict[str, Any] = {}
    if market == "IN":
        ca_items["IN:RELIANCE:bonus:2026-10-14:500325"] = {
            "symbol": "RELIANCE",
            "kind": "bonus",
            "action": "review",
            "date": sessions[20].isoformat(),
            "date_kind": "ex_date",
            "source": "bse",
            "summary": "Verified corporate action ratio matched official NSE bhavcopy adjustment",
            "status": "resolved",
            "detected_at": _session_run_ts(market, sessions[18]).isoformat(),
            "resolved_at": _session_run_ts(market, sessions[19], minute_offset=30).isoformat(),
            "resolved_by": "demo-ops",
            "resolved_reason": "verified against official exchange circular; auto-adjusted cleanly",
        }
    _write_json(mkt_layout.corporate_action_review, {"market": market, "items": ca_items})

    # 7. EOD statements (last 5 sessions + rebalance session)
    stmt_days = sorted({*sessions[-5:], rebal_fill_day})
    eq_by_day = dict(equity_curve)
    for d in stmt_days:
        is_rebal = d == rebal_fill_day
        _write_json(
            layout.statements_dir(market) / f"eod_{d.isoformat()}_paper.json",
            {
                "session_date": d.isoformat(),
                "currency": currency,
                "equity": f"{eq_by_day[d]:.2f}",
                "fills": rebal_fills_count if is_rebal else 0,
                "fees": f"{rebal_fees:.2f}" if is_rebal else "0.00",
                "realized_pnl": f"{rebal_realized:.2f}" if is_rebal else "0.00",
                "reconciled": True,
            },
        )

    # 8. Populate ops.sqlite equity, positions, runs, steps, events
    ops_conn.executemany(
        "INSERT INTO equity VALUES (?,?,?,?)",
        [
            *[(market, "portfolio:paper", d.isoformat(), v) for d, v in equity_curve],
            *[(market, f"benchmark:{benchmark_spec.symbol}", d.isoformat(), v) for d, v in bench_curve],
        ],
    )
    last_day = sessions[-1].isoformat()
    for sym, h in sorted(holdings.items()):
        if float(h["qty"]) > 0:
            last_px = bars_by_sym[sym][-1]["close"]
            ops_conn.execute(
                "INSERT INTO positions VALUES (?,?,?,?,?,?,?,?)",
                (market, last_day, sym, float(h["qty"]), round(float(h["avg_cost"]), 4),
                 last_px, round(float(h["qty"]) * last_px, 2), currency),
            )

    # Build source coverage summary for data_refresh step
    active_syms = sorted(sym for sym, h in holdings.items() if float(h["qty"]) > 0)
    ref_source = "yahoo" if market == "IN" else "nasdaq"
    by_source = (
        {"nse_official": max(1, len(active_syms) - 1), "yahoo": 1}
        if market == "IN"
        else {"yahoo": len(all_specs)}
    )
    instruments_cov = {
        sym: {
            "source": "yahoo" if (market == "IN" and sym == "MARICO") else source,
            "reference": "nse_bhavcopy" if (market == "IN" and sym == "MARICO") else ref_source,
            "reconciliation": "PASS",
        }
        for sym in (active_syms if market == "IN" else sorted(all_specs))
    }
    sources_payload = {
        "by_source": by_source,
        "cross_check_issues": {},
        "secondary_checks": {},
        "fallbacks": (
            {"MARICO": ["nse_official: dividend ex-date verification pending; reconciled vs bhavcopy"]}
            if market == "IN"
            else {}
        ),
        "configured": {
            "tiingo": "not configured",
            "alpaca_data": "not configured",
            "sec_edgar": "not configured",
        },
        "instruments": instruments_cov,
    }

    # Record recent ~14 runs + rebalance run (+ 1 self-healed data-pending retry on IN)
    run_days = sorted({*sessions[-14:], rebal_signal_day, rebal_fill_day})
    retry_day = sessions[-6]
    for d in run_days:
        if market == "IN" and d == retry_day:
            # Illustrative late-bhavcopy retry that self-recovered 30 minutes later
            t0 = _session_run_ts(market, d)
            t1 = t0 + timedelta(seconds=18)
            rid_fail = f"daily-IN-{d.strftime('%Y%m%d')}-1"
            ops_conn.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid_fail, f"daily:IN:{d.isoformat()}:PAPER", "daily", "IN", d.isoformat(), "PAPER", "failed",
                    t0.isoformat(), t1.isoformat(), t1.isoformat(), "demo-host", 1042, 0, 0,
                    "DataPendingError: NSE bhavcopy not published yet; retrying in 30m",
                    json.dumps({"failed_step": "data_refresh", "data_pending": True}),
                ),
            )
            ops_conn.execute(
                "INSERT INTO steps VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    rid_fail, 0, "data_refresh", "failed", t0.isoformat(), t1.isoformat(), 18000,
                    "DataPendingError: bhavcopy not published yet",
                    json.dumps({"data_pending": True}),
                ),
            )
            start_offset = 30
            suffix = "2"
        else:
            start_offset = 0
            suffix = "1"

        t0 = _session_run_ts(market, d, minute_offset=start_offset)
        dur_s = rng.uniform(9.5, 24.0) if d in (rebal_signal_day, sessions[-1]) else rng.uniform(5.2, 12.8)
        t1 = t0 + timedelta(seconds=round(dur_s, 1))
        rid = f"daily-{market}-{d.strftime('%Y%m%d')}-{suffix}"
        is_rebal_sig = d == rebal_signal_day
        is_latest = d == sessions[-1]
        sent = (len(specs) + len(legacy_specs)) if is_rebal_sig else (pending_count if is_latest else 0)
        summary = {
            "orders_sent": sent,
            "equity": f"{eq_by_day[d]:.2f}",
            "targets_skipped": 2 if (market == "IN" and is_rebal_sig) else 0,
        }
        ops_conn.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rid, f"daily:{market}:{d.isoformat()}:PAPER", "daily", market, d.isoformat(), "PAPER", "succeeded",
                t0.isoformat(), t1.isoformat(), t1.isoformat(), "demo-host", 1042, 0, 1 if sent else 0,
                None, json.dumps(summary),
            ),
        )

        # Populate full 11-step details for the latest run and the rebalance signal run
        if is_latest or is_rebal_sig:
            skipped_out: Any = (
                [
                    ["ULTRACEMCO", "target ₹9,450 is below one share (₹11,840); whole shares only"],
                    ["BAJAJ-AUTO", "target ₹9,450 is below one share (₹10,420); whole shares only"],
                ]
                if (market == "IN" and is_rebal_sig)
                else "no targets"
            )
            step_defs: list[tuple[str, str, int, dict[str, Any]]] = [
                ("data_refresh", "succeeded", 3100, {"refreshed": len(all_specs), "failed": {},
                                                     "sources": sources_payload}),
                ("quality_gate", "succeeded", 420, {"passed": True, "issues": []}),
                ("settle", "succeeded", 310, {"settled_through": d.isoformat(), "fills_synced": 0}),
                ("strategy_targets", "succeeded", 540, {"targets": len(active_syms) if is_rebal_sig else 0}),
                ("target_quality", "succeeded" if is_rebal_sig else "skipped", 290 if is_rebal_sig else 5,
                 {"checked": len(active_syms), "passed": len(active_syms), "excluded": []} if is_rebal_sig else {}),
                ("order_planning", "succeeded" if (is_rebal_sig or sent) else "skipped",
                 260 if (is_rebal_sig or sent) else 5, {"orders": sent, "skipped": skipped_out}),
                ("risk", "succeeded" if (is_rebal_sig or sent) else "skipped", 190 if (is_rebal_sig or sent) else 5,
                 {"approved": sent, "rejected": 1 if (market == "IN" and is_rebal_sig) else 0}),
                ("execute", "succeeded" if sent else "skipped", 240 if sent else 5, {"sent": sent}),
                ("reconcile", "succeeded", 180, {"ok": True, "cash_difference": "0.00"}),
                ("enforce_kill_switch", "succeeded", 40, {"active": False}),
                ("report", "succeeded", 320, {"equity": f"{eq_by_day[d]:.2f}"}),
            ]
            cursor_ts = t0
            for seq, (sname, sstatus, dms, sout) in enumerate(step_defs):
                end_ts = cursor_ts + timedelta(milliseconds=dms)
                ops_conn.execute(
                    "INSERT INTO steps VALUES (?,?,?,?,?,?,?,?,?)",
                    (rid, seq, sname, sstatus, cursor_ts.isoformat(), end_ts.isoformat(), dms, None, json.dumps(sout)),
                )
                cursor_ts = end_ts

    # Add realistic operational events
    latest_rid = f"daily-{market}-{sessions[-1].strftime('%Y%m%d')}-1"
    rebal_rid = f"daily-{market}-{rebal_signal_day.strftime('%Y%m%d')}-1"
    if market == "IN":
        ops_conn.executemany(
            "INSERT INTO events (ts, category, severity, market, run_id, message, details) VALUES (?,?,?,?,?,?,?)",
            [
                (
                    _session_run_ts(market, rebal_signal_day, minute_offset=4).isoformat(),
                    "risk", "WARNING", "IN", rebal_rid,
                    f"1 order rejected (TRENT > 10% cap) and 1 downsized ({downsized_note or 'HAL'}) by risk engine",
                    json.dumps({"rejected": 1, "downsized": 1}),
                ),
                (
                    _session_run_ts(market, retry_day, minute_offset=1).isoformat(),
                    "data_quality", "WARNING", "IN", f"daily-IN-{retry_day.strftime('%Y%m%d')}-1",
                    "Waiting for official NSE bhavcopy; auto-retried and succeeded 30m later",
                    json.dumps({"warnings": {"MARICO": ["yahoo_partial_bar: close missing; reconciled next day"]}}),
                ),
                (
                    _session_run_ts(market, sessions[-1], minute_offset=5).isoformat(),
                    "data_quality", "INFO", "IN", latest_rid,
                    "Quality gate passed for all 17 required NSE instruments",
                    json.dumps({"passed": True}),
                ),
                (
                    _session_run_ts(market, sessions[-1], minute_offset=6).isoformat(),
                    "reconcile", "INFO", "IN", latest_rid,
                    "Broker and OMS ledger reconciled with zero cash or position discrepancies",
                    json.dumps({"cash_difference": "0.00"}),
                ),
            ],
        )
    else:
        ops_conn.executemany(
            "INSERT INTO events (ts, category, severity, market, run_id, message, details) VALUES (?,?,?,?,?,?,?)",
            [
                (
                    _session_run_ts(market, rebal_signal_day, minute_offset=4).isoformat(),
                    "risk", "WARNING", "US", rebal_rid,
                    "Month-end changeover consolidated 8 legacy positions into SPY (turnover 168.4%)",
                    json.dumps({"turnover_pct": 168.4}),
                ),
                (
                    _session_run_ts(market, sessions[-1], minute_offset=5).isoformat(),
                    "data_quality", "INFO", "US", latest_rid,
                    "Quality gate passed for SPY and U.S. reference series (Yahoo + Nasdaq cross-check)",
                    json.dumps({"passed": True}),
                ),
                (
                    _session_run_ts(market, sessions[-1], minute_offset=6).isoformat(),
                    "reconcile", "INFO", "US", latest_rid,
                    "Broker and OMS ledger reconciled (0.00 USD difference)",
                    json.dumps({"cash_difference": "0.00"}),
                ),
            ],
        )

    return _MarketResult(
        market=market,
        currency=currency,
        account_id=account_id,
        benchmark=benchmark_spec.symbol,
        sessions=sessions,
        equity_curve=equity_curve,
        bench_curve=bench_curve,
        positions=holdings,
        cash=cash,
        initial_cash=initial_cash,
        rebalance_day=rebal_signal_day,
        pending_order_count=pending_count,
        latest_fills=rebal_fills_count,
        latest_fees=rebal_fees,
        latest_realized=rebal_realized,
        symbols=sorted(all_specs),
    )


def _seed_research(
    research_dir: Path,
    in_sessions: list[date],
    us_sessions: list[date],
    in_bench_curve: list[tuple[date, float]],
    us_bench_curve: list[tuple[date, float]],
    rng: random.Random,
) -> None:
    """Create synthetic forward-test ledgers and backtest studies matching ``ui/research.py``."""
    in_fwd_bench = in_bench_curve[-FORWARD_SESSIONS:]
    us_fwd_bench = us_bench_curve[-FORWARD_SESSIONS:]
    in_bench_base = in_fwd_bench[0][1]
    us_bench_base = us_fwd_bench[0][1]
    in_bench_rets = [
        0.0 if i == 0 else (in_fwd_bench[i][1] / in_fwd_bench[i - 1][1] - 1.0)
        for i in range(len(in_fwd_bench))
    ]
    us_bench_rets = [
        0.0 if i == 0 else (us_fwd_bench[i][1] / us_fwd_bench[i - 1][1] - 1.0)
        for i in range(len(us_fwd_bench))
    ]
    # Shared curves so NIFTYBEES_buy_hold and v0_control match identically across India forward ledgers.
    shared_curves: dict[str, list[float]] = {
        "NIFTYBEES_buy_hold": [round(1_000_000.0 * (px / in_bench_base), 2) for _, px in in_fwd_bench],
        "SPY_buy_hold": [round(100_000.0 * (px / us_bench_base), 2) for _, px in us_fwd_bench],
    }
    v0_vals = [1_000_000.0]
    for i in range(1, len(in_fwd_bench)):
        r = max(-0.04, min(0.04, 0.95 * in_bench_rets[i] + rng.gauss(0.0002, 0.0072)))
        v0_vals.append(round(v0_vals[-1] * (1.0 + r), 2))
    shared_curves["v0_control"] = v0_vals
    shared_curves["stock_momentum"] = list(v0_vals)
    forward_specs: list[dict[str, Any]] = [
        {
            "key": "india-forward",
            "version": "v2-20260901T140000-demo01",
            "version_label": "v2",
            "archived_version": "v1-20260820T110000-demo00",
            "archived_reason": "Superseded before first rebalance to add survivorship-safe NSE universe filter",
            "sessions": in_sessions[-FORWARD_SESSIONS:],
            "equity_col": "equity_inr",
            "capital_key": "capital_inr_per_account",
            "capital": 1_000_000.0,
            "accounts": [
                ("stock_momentum", 0.0014, 0.0115, 28),
                ("etf_dual_momentum", 0.0004, 0.0075, 3),
                ("NIFTYBEES_buy_hold", 0.0008, 0.0072, 1),
            ],
            "report_title": "India V2 Forward Paper Ledger (Synthetic Demo)",
        },
        {
            "key": "india-forward-v4",
            "version": "v4-20260901T140500-demo02",
            "version_label": "v4",
            "archived_version": None,
            "archived_reason": None,
            "sessions": in_sessions[-FORWARD_SESSIONS:],
            "equity_col": "equity_inr",
            "capital_key": "capital_inr_per_account",
            "capital": 1_000_000.0,
            "accounts": [
                ("v4_regime_voltarget", 0.0011, 0.0082, 24),
                ("v0_control", 0.0013, 0.0115, 28),
                ("NIFTYBEES_buy_hold", 0.0008, 0.0072, 1),
            ],
            "report_title": "India V4 Regime + Vol-Target Forward Ledger (Synthetic Demo)",
        },
        {
            "key": "india-forward-lv",
            "version": "lv-20260901T141000-demo03",
            "version_label": "lv",
            "archived_version": None,
            "archived_reason": None,
            "sessions": in_sessions[-FORWARD_SESSIONS:],
            "equity_col": "equity_inr",
            "capital_key": "capital_inr_per_account",
            "capital": 1_000_000.0,
            "accounts": [
                ("lv_low_volatility", 0.0012, 0.0068, 30),
                ("v0_control", 0.0013, 0.0115, 28),
                ("NIFTYBEES_buy_hold", 0.0008, 0.0072, 1),
            ],
            "report_title": "India Low-Volatility Forward Ledger (Synthetic Demo)",
        },
        {
            "key": "us-forward",
            "version": "v2-20260901T141500-demo04",
            "version_label": "v2",
            "archived_version": "v1-20260820T111500-demo00",
            "archived_reason": "Superseded to switch U.S. satellite sizing to fractional shares ($1 minimum)",
            "sessions": us_sessions[-FORWARD_SESSIONS:],
            "equity_col": "equity_usd",
            "capital_key": "initial_capital_usd",
            "capital": 100_000.0,
            "accounts": [
                ("core80_satellite20", 0.0008, 0.0080, 51),
                ("etf_dual_momentum", 0.0005, 0.0074, 3),
                ("SPY_buy_hold", 0.0009, 0.0070, 1),
            ],
            "report_title": "U.S. V2 Forward Paper Ledger (Synthetic Demo)",
        },
    ]

    for spec in forward_specs:
        base = research_dir / spec["key"]
        ver = spec["version"]
        vdir = base / "versions" / ver
        vdir.mkdir(parents=True, exist_ok=True)
        _write_json(base / "active.json", {"version": ver})
        if spec["archived_version"]:
            arch = spec["archived_version"]
            _write_json(
                base / "superseded.json",
                {
                    arch: {
                        "status": "superseded",
                        "superseded_by": ver,
                        "reason": spec["archived_reason"],
                        "superseded_at_ist": "2026-09-01T14:00:00+05:30",
                    }
                },
            )
            arch_dir = base / "versions" / arch
            arch_dir.mkdir(parents=True, exist_ok=True)
            (arch_dir / "trades.csv").write_text("date,account,symbol,action,quantity,price\n", encoding="utf-8")

        sess: list[date] = spec["sessions"]
        freeze_day = (sess[0] - timedelta(days=1)).isoformat()
        cap: float = spec["capital"]
        _write_json(
            vdir / "manifest.json",
            {
                "version": ver,
                "sha256_config_and_code": hashlib.sha256(f"demo:{ver}".encode()).hexdigest(),
                "config": {
                    "version_label": spec["version_label"],
                    "rebalance": "month-end (signal close -> next open)",
                    "costs": "statutory + 5 bps slippage",
                    "basis": "total_return_proxy",
                    spec["capital_key"]: cap,
                },
            },
        )

        # Generate correlated forward daily series anchored to the shared market benchmark
        bench_rets = in_bench_rets if "india" in spec["key"] else us_bench_rets
        daily_rows: list[tuple[str, str, float]] = []
        state_accounts: dict[str, Any] = {}
        for name, drift, vol, n_holdings in spec["accounts"]:
            preset = shared_curves.get(name)
            if preset is not None:
                vals = preset
            else:
                vals = [cap]
                for i in range(1, len(sess)):
                    beta = 0.55 if "low_vol" in name or "etf" in name else 0.85
                    ret = max(-0.04, min(0.04, beta * bench_rets[i] + rng.gauss(drift - 0.0005, vol * 0.55)))
                    vals.append(round(vals[-1] * (1.0 + ret), 2))
            high = max(vals)
            for d, v in zip(sess, vals, strict=True):
                daily_rows.append((d.isoformat(), name, v))
            val = vals[-1]
            state_accounts[name] = {
                "cash": round(val * 0.015, 2),
                "equity": val,
                "high": high,
                "units": {f"SYM{j + 1}": 10 for j in range(n_holdings)},
                "marks": {},
            }

        _write_json(
            vdir / "state.json",
            {
                "freeze_date": freeze_day,
                "start_date": sess[0].isoformat(),
                "last_date": sess[-1].isoformat(),
                "pending": None,
                "accounts": state_accounts,
            },
        )

        eq_col = spec["equity_col"]
        csv_lines = [f"date,account,{eq_col}\n"] + [f"{d},{n},{v:.2f}\n" for d, n, v in daily_rows]
        csv_text = "".join(csv_lines)
        (vdir / "daily.csv").write_text(csv_text, encoding="utf-8")
        # Also write cumulative.csv with cumulative return % for inspection / tooling convenience
        cum_lines = ["date,account,equity,cumulative_return_pct\n"] + [
            f"{d},{n},{v:.2f},{(v / cap - 1.0) * 100:.4f}\n" for d, n, v in daily_rows
        ]
        (vdir / "cumulative.csv").write_text("".join(cum_lines), encoding="utf-8")

        sample_syms = ("NIFTYBEES", "RELIANCE", "ITC", "BEL") if "india" in spec["key"] else ("SPY", "QQQ", "XLK")
        trades_lines = ["date,account,symbol,action,quantity,price\n"]
        for acct_name, _, _, _ in spec["accounts"]:
            sym = sample_syms[0] if "buy_hold" in acct_name else sample_syms[-1]
            trades_lines.append(f"{sess[0].isoformat()},{acct_name},{sym},BUY,100,280.00\n")
            trades_lines.append(f"{sess[len(sess) // 2].isoformat()},{acct_name},{sym},BUY,15,286.50\n")
        (vdir / "trades.csv").write_text("".join(trades_lines), encoding="utf-8")

        ledger = sqlite3.connect(vdir / "ledger.sqlite")
        ledger.executescript(
            "CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), json TEXT NOT NULL);"
            "CREATE TABLE days (date TEXT PRIMARY KEY, json TEXT NOT NULL);"
        )
        ledger.executemany("INSERT INTO days VALUES (?, ?)", [(d.isoformat(), "{}") for d in sess])
        ledger.commit()
        ledger.close()

        reports_dir = base / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        report_md = (
            f"# {spec['report_title']}\n\n"
            f"- **Synthetic demo ledger** (`{ver}`) · {len(sess)} marked sessions "
            f"({sess[0].isoformat()} to {sess[-1].isoformat()}).\n"
            "- **Paper only** — illustrative synthetic data; no proven edge and not investment advice.\n"
            "- Production accounts remain isolated from research forward ledgers.\n"
        )
        (reports_dir / f"{sess[-1].isoformat()}.md").write_text(report_md, encoding="utf-8")

    # Backtest studies (illustrative synthetic curves reflecting honest DSR < 0.90 findings)
    _seed_backtests(research_dir, rng)


def _seed_backtests(research_dir: Path, rng: random.Random) -> None:
    bt_dates = [date(2023, 7, 3) + timedelta(days=i * 7) for i in range(160)]

    def _write_curve(path: Path, drift: float, vol: float) -> None:
        val = 100.0
        lines = ["date,equity\n"]
        for d in bt_dates:
            val = round(val * (1.0 + rng.gauss(drift, vol)), 4)
            lines.append(f"{d.isoformat()},{val:.4f}\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(lines), encoding="utf-8")

    # 1. india-momentum
    im = research_dir / "india-momentum"
    im.mkdir(parents=True, exist_ok=True)
    (im / "comparison.csv").write_text(
        "basis,period,portfolio,start_date,end_date,cagr_percent,cumulative_return_percent,"
        "annualized_volatility_percent,sharpe_ratio,max_drawdown_percent,dsr_probability,trials_tested\n"
        "total_return_proxy,common,liquid_stock_momentum,2023-07-03,2026-07-20,18.4,67.2,22.8,0.82,-24.6,0.68,74\n"
        "total_return_proxy,common,core80_satellite20,2023-07-03,2026-07-20,14.1,49.8,14.6,0.79,-16.4,0.61,74\n"
        "total_return_proxy,common,etf_dual_momentum,2023-07-03,2026-07-20,9.8,33.1,13.1,0.58,-18.2,0.34,74\n"
        "total_return_proxy,common,NIFTYBEES_buy_hold,2023-07-03,2026-07-20,12.4,42.7,12.9,0.74,-15.1,,\n",
        encoding="utf-8",
    )
    for name, dr, vo in [
        ("liquid_stock_momentum", 0.0033, 0.024),
        ("core80_satellite20", 0.0026, 0.017),
        ("etf_dual_momentum", 0.0018, 0.015),
        ("NIFTYBEES_buy_hold", 0.0023, 0.015),
    ]:
        _write_curve(im / f"total_return_proxy_{name}_common_daily.csv", dr, vo)

    # 2. survivorship-bias
    sb = research_dir / "survivorship-bias"
    sb.mkdir(parents=True, exist_ok=True)
    (sb / "comparison.csv").write_text(
        "market,universe,start_date,end_date,cagr_percent,cumulative_return_percent,"
        "annualized_volatility_percent,sharpe_ratio,max_drawdown_percent,dsr_probability,trials_tested\n"
        "IN,in_pit_including_delisted,2023-07-03,2026-07-20,14.2,50.1,21.5,0.66,-26.8,0.52,18\n"
        "IN,in_survivors_only_control,2023-07-03,2026-07-20,18.9,69.5,21.1,0.85,-23.4,0.71,18\n"
        "US,us_pit_sp500_members,2023-07-03,2026-07-20,11.6,39.8,16.8,0.64,-18.9,0.44,18\n"
        "US,us_todays_members_control,2023-07-03,2026-07-20,15.3,54.4,16.5,0.81,-16.7,0.63,18\n",
        encoding="utf-8",
    )
    for fname, dr, vo in [
        ("in_pit_including_delisted", 0.0026, 0.022),
        ("in_survivors_only_control", 0.0034, 0.022),
        ("us_pit_sp500_members", 0.0021, 0.018),
        ("us_todays_members_control", 0.0028, 0.018),
    ]:
        _write_curve(sb / f"{fname}_daily.csv", dr, vo)

    # 3. us-strategy-research
    us = research_dir / "us-strategy-research"
    us.mkdir(parents=True, exist_ok=True)
    (us / "README.md").write_text(
        "# U.S. Strategy Research (Synthetic Demo Summary)\n\n"
        "**Answer:** Across 101+ pre-registered trials net of estimated U.S. costs and taxes, "
        "no active variant cleared the Deflated Sharpe Ratio (>= 0.90) hurdle against plain SPY buy-and-hold "
        "in the one-time holdout — motivating the move to 100% SPY in the U.S. paper account.\n",
        encoding="utf-8",
    )
    (us / "results.csv").write_text(
        "window,variant,description,family,cagr,total_return,volatility,sharpe,max_drawdown,"
        "information_ratio,dsr,start,end\n"
        "holdout,SPY,S&P 500 buy and hold,benchmark,0.128,0.442,0.148,0.78,-0.162,0.00,,2023-07-03,2026-07-20\n"
        "holdout,C1,80% SPY + 20% momentum,core_sat,0.121,0.415,0.154,0.71,-0.178,-0.14,0.42,2023-07-03,2026-07-20\n"
        "holdout,E1,ETF dual momentum top-3,etf,0.094,0.314,0.132,0.56,-0.185,-0.31,0.28,2023-07-03,2026-07-20\n"
        "holdout,M1,Top-30 stock momentum,momentum,0.112,0.381,0.198,0.54,-0.244,-0.19,0.24,2023-07-03,2026-07-20\n",
        encoding="utf-8",
    )
    wide_cols = ("SPY", "C1", "E1", "M1")
    wide_params = {"SPY": (0.0024, 0.015), "C1": (0.0022, 0.016), "E1": (0.0017, 0.014), "M1": (0.0020, 0.020)}
    vals = dict.fromkeys(wide_cols, 100.0)
    with gzip.open(us / "daily_equity.csv.gz", "wt", encoding="utf-8", newline="") as gz:
        w = csv.writer(gz)
        w.writerow(["date", *wide_cols])
        for d in bt_dates:
            shock = rng.gauss(0.0, 0.010)
            for c in wide_cols:
                dr, vo = wide_params[c]
                vals[c] = round(vals[c] * (1.0 + 0.6 * shock + rng.gauss(dr, vo * 0.7)), 4)
            w.writerow([d.isoformat(), *(f"{vals[c]:.4f}" for c in wide_cols)])


def _seed_sp500_sectors(layout: StateLayout) -> None:
    path = layout.reference_dir / "US" / "sp500" / "sp500-current.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        ("Symbol", "Security", "GICS Sector"),
        ("AAPL", "Apple Inc.", "Information Technology"),
        ("NVDA", "NVIDIA Corp.", "Information Technology"),
        ("AVGO", "Broadcom Inc.", "Information Technology"),
        ("LLY", "Eli Lilly and Company", "Health Care"),
        ("JPM", "JPMorgan Chase & Co.", "Financials"),
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)


def read_demo_snapshot_at(state_dir: Path) -> datetime | None:
    """Read ``snapshot_at`` recorded in ``<state_dir>/demo_seed.json`` if present."""
    marker = state_dir / DEMO_MARKER_NAME
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        raw = data.get("snapshot_at")
        return datetime.fromisoformat(str(raw)) if raw else None
    except (OSError, ValueError, TypeError):
        return None


def seed_demo_state(home: Path, *, force: bool = False, now: datetime | None = None) -> DemoPaths:
    """Populate ``home`` with deterministic offline synthetic paper & research state.

    Idempotent: if ``home/state/demo_seed.json`` already exists and ``force`` is False,
    the existing demo directory is reused untouched. Refuses to target ``var/paper``.
    """
    target = Path(home).resolve()
    _assert_not_production_paper(target)

    state_dir = target / "state"
    report_dir = target / "reports"
    research_dir = target / "research"
    marker = state_dir / DEMO_MARKER_NAME

    if marker.is_file() and not force:
        existing_snap = read_demo_snapshot_at(state_dir) or datetime.now(UTC).replace(microsecond=0)
        return DemoPaths(
            home=target, state_dir=state_dir, report_dir=report_dir, research_dir=research_dir,
            seeded=False, snapshot_at=existing_snap,
        )

    if force:
        for sub in (state_dir, report_dir, research_dir):
            if sub.exists():
                shutil.rmtree(sub)

    snapshot_at = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    rng = random.Random(DEMO_SEED_RNG)  # noqa: S311 - deterministic synthetic demo data, non-crypto
    layout = StateLayout(state_dir, report_dir)

    in_sessions = _trading_sessions(Market.IN, DEMO_SESSIONS, snapshot_at)
    us_sessions = _trading_sessions(Market.US, DEMO_SESSIONS, snapshot_at)

    ops_conn = _db(layout.ops_db, OPS_SCHEMA)
    ops_conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    bars_conn = _db(layout.market_data_db, BARS_SCHEMA)
    bars_conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")

    try:
        in_res = _seed_market(
            market="IN",
            layout=layout,
            bars_conn=bars_conn,
            ops_conn=ops_conn,
            sessions=in_sessions,
            specs=list(_IN_HOLDINGS),
            legacy_specs=list(_IN_LEGACY),
            benchmark_spec=_IN_CORE,
            initial_cash=1_000_000.0,
            fractional=False,
            rng=rng,
            snapshot_at=snapshot_at,
        )
        us_res = _seed_market(
            market="US",
            layout=layout,
            bars_conn=bars_conn,
            ops_conn=ops_conn,
            sessions=us_sessions,
            specs=[],
            legacy_specs=list(_US_LEGACY),
            benchmark_spec=_US_CORE,
            initial_cash=100_000.0,
            fractional=True,
            rng=rng,
            snapshot_at=snapshot_at,
        )
        ops_conn.commit()
        bars_conn.commit()
    finally:
        ops_conn.close()
        bars_conn.close()

    _seed_sp500_sectors(layout)

    # Kill switch (off, initialized cleanly) + hash-chained audit
    init_ts = _session_run_ts("IN", in_sessions[0], minute_offset=-10).isoformat()
    _write_json(
        layout.kill_switch_file,
        {"active": False, "initialized_at": init_ts, "last_reset_reason": "synthetic demo initialized"},
    )
    _write_jsonl(
        layout.kill_switch_audit_file,
        _hash_chain([{"event": "initialized", "ts": init_ts, "actor": "demo-seed", "reason": "initial paper state"}]),
    )

    # Fresh heartbeat + green maintenance jobs + empty missed runs
    hb_ts = (snapshot_at - timedelta(minutes=2)).isoformat()
    next_in_day = _next_session(Market.IN, in_sessions[-1])
    next_us_day = _next_session(Market.US, us_sessions[-1])
    _write_json(
        layout.heartbeat_file,
        {
            "ts": hb_ts,
            "status": "scheduler-idle",
            "last_tick": hb_ts,
            "next_runs": {
                "IN": datetime.combine(next_in_day, time(19, 0), tzinfo=IST).isoformat(),
                "US": datetime.combine(next_us_day + timedelta(days=1), time(9, 0), tzinfo=IST).isoformat(),
            },
        },
    )
    maint_payload: dict[str, Any] = {}
    for idx, job_name in enumerate(_MAINTENANCE_JOBS):
        job_ts = (snapshot_at - timedelta(minutes=15 + idx * 12)).isoformat()
        maint_payload[job_name] = {
            "last_attempt": job_ts,
            "last_success": job_ts,
            "last_error": None,
            "failures": 0,
        }
    _write_json(layout.maintenance_file, maint_payload)
    _write_json(layout.missed_runs_file, {"since": init_ts, "alerted": {}})

    # Synthetic research forward ledgers & backtest summaries
    _seed_research(research_dir, in_sessions, us_sessions, in_res.bench_curve, us_res.bench_curve, rng)

    _write_json(
        marker,
        {
            "version": DEMO_SEED_VERSION,
            "seeded_at": snapshot_at.isoformat(),
            "snapshot_at": snapshot_at.isoformat(),
            "markets": ["IN", "US"],
        },
    )
    return DemoPaths(
        home=target, state_dir=state_dir, report_dir=report_dir, research_dir=research_dir,
        seeded=True, snapshot_at=snapshot_at,
    )
