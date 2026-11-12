"""Pre-registered intraday research round (India NSE 60-minute, U.S. 5-minute). Research and paper only.

Rules, windows, costs and the decision rule are fixed in ``intraday-research/PREREGISTRATION.md``. This module
places no orders and touches no production state; it reads the bar cache written by ``intraday_data.py``.

    python -B honest-test/intraday_research.py --stage dev       # truncated at each market's dev end
    python -B honest-test/intraday_research.py --stage holdout   # once; refuses if results exist
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import intraday_data as data  # noqa: E402

OUT = HERE / "intraday-research"
PREREG = OUT / "PREREGISTRATION.md"
ANNUAL_DAYS = 252
PRIOR_TRIALS = 106
TRIALS = PRIOR_TRIALS + 8
MIN_TRIAL_SHARPE_STD = 0.0144
SIGMA_WINDOW = 20
GAP_SIGMA_MULT = 1.0
VWAP_SIGMA_MULT = 0.5
IN_MAX_GAP = 0.08
IN_KNOWN_DEMERGERS = {("ITC", date(2025, 1, 6))}
COST_MULTIPLES = (0.0, 0.5, 1.0, 2.0, 3.0)
STRATEGIES = ("S1_ORB", "S2_INTRADAY_MOM", "S3_VWAP_REV", "S4_GAP_FADE")

WINDOWS = {
    "US": {"dev": (date(2016, 1, 4), date(2022, 12, 30)), "holdout": (date(2023, 1, 3), date(2026, 11, 12))},
    "IN": {"dev": (date(2023, 11, 1), date(2025, 5, 30)), "holdout": (date(2025, 6, 2), date(2026, 11, 12))},
}
CAPITAL = {"US": 100_000.0, "IN": 1_000_000.0}
BENCHMARK = {"US": "SPY", "IN": "NIFTYBEES"}


# ------------------------------------------------------------------------------------------- market spec

@dataclass(frozen=True)
class Spec:
    market: str
    or_bars: int            # opening-range bars (U.S. 6 x 5 min, India 1 x 60 min)
    fill_cutoff: int        # last entry fill index = n - fill_cutoff (60 minutes before the exit point)
    s2_from_end: int        # S2 entry index = n - s2_from_end
    exit_on_last_open: bool  # India exits at the open of the last (15:15) bar; U.S. at the last bar's close


US_SPEC = Spec("US", or_bars=6, fill_cutoff=12, s2_from_end=6, exit_on_last_open=False)
IN_SPEC = Spec("IN", or_bars=1, fill_cutoff=2, s2_from_end=2, exit_on_last_open=True)
SPECS = {"US": US_SPEC, "IN": IN_SPEC}


@dataclass(frozen=True)
class Session:
    day: date
    o: np.ndarray
    h: np.ndarray
    lo: np.ndarray
    c: np.ndarray
    v: np.ndarray

    @property
    def n(self) -> int:
        return len(self.o)


@dataclass(frozen=True)
class Context:
    prev_close: float | None      # previous calendar session's last-bar close (None if unavailable)
    sigma_oc: float | None        # stdev of previous 20 open->exit returns
    sigma_gap: float | None       # stdev of previous 20 valid gaps
    prev_close_ok: bool = True    # False on India corporate-action / >8% gap sessions


@dataclass(frozen=True)
class Trade:
    side: int
    entry_idx: int
    entry_px: float
    exit_idx: int             # bar index whose open (or, at the U.S. exit point, close) was the exit fill
    exit_px: float

    @property
    def gross_return(self) -> float:
        return self.side * (self.exit_px / self.entry_px - 1.0)


def exit_point(s: Session, spec: Spec) -> float:
    return float(s.o[-1] if spec.exit_on_last_open else s.c[-1])


def _hold(s: Session, spec: Spec, side: int, fill: int, exit_when: Callable[[int], bool] | None) -> Trade:
    """Enter at the open of bar ``fill``; exit at the next open after a bar close triggers, else exit point."""
    if exit_when is not None:
        for j in range(fill, s.n - 1):
            if exit_when(j):
                return Trade(side, fill, float(s.o[fill]), j + 1, float(s.o[j + 1]))
    return Trade(side, fill, float(s.o[fill]), s.n - 1, exit_point(s, spec))


def entry_signal_bars(s: Session, spec: Spec) -> range:
    return range(spec.or_bars, s.n - spec.fill_cutoff)


def s1_orb(s: Session, ctx: Context, spec: Spec) -> Trade | None:
    orh, orl = float(s.h[:spec.or_bars].max()), float(s.lo[:spec.or_bars].min())
    for i in entry_signal_bars(s, spec):
        if s.c[i] > orh:
            return _hold(s, spec, 1, i + 1, lambda j: bool(s.c[j] < orl))
        if s.c[i] < orl:
            return _hold(s, spec, -1, i + 1, lambda j: bool(s.c[j] > orh))
    return None


def s2_intraday_momentum(s: Session, ctx: Context, spec: Spec) -> Trade | None:
    if ctx.prev_close is None or not ctx.prev_close_ok:
        return None
    r1 = s.c[spec.or_bars - 1] / ctx.prev_close - 1.0
    if r1 == 0 or not np.isfinite(r1):
        return None
    return _hold(s, spec, 1 if r1 > 0 else -1, s.n - spec.s2_from_end, None)


def session_vwap(s: Session) -> np.ndarray:
    typical = (s.h + s.lo + s.c) / 3.0
    cum_v = np.cumsum(s.v)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(cum_v > 0, np.cumsum(typical * s.v) / cum_v, np.nan)


def s3_vwap_reversion(s: Session, ctx: Context, spec: Spec) -> Trade | None:
    if ctx.sigma_oc is None:
        return None
    k = VWAP_SIGMA_MULT * ctx.sigma_oc
    vwap = session_vwap(s)
    for i in entry_signal_bars(s, spec):
        if not np.isfinite(vwap[i]):
            continue
        if s.c[i] < vwap[i] * (1 - k):
            return _hold(s, spec, 1, i + 1, lambda j: bool(s.c[j] >= vwap[j]))
        if s.c[i] > vwap[i] * (1 + k):
            return _hold(s, spec, -1, i + 1, lambda j: bool(s.c[j] <= vwap[j]))
    return None


def s4_gap_fade(s: Session, ctx: Context, spec: Spec) -> Trade | None:
    if ctx.prev_close is None or not ctx.prev_close_ok or ctx.sigma_gap is None:
        return None
    prev = ctx.prev_close
    gap = s.o[0] / prev - 1.0
    if abs(gap) <= GAP_SIGMA_MULT * ctx.sigma_gap:
        return None
    if gap > 0:
        return _hold(s, spec, -1, 1, lambda j: bool(s.c[j] <= prev))
    return _hold(s, spec, 1, 1, lambda j: bool(s.c[j] >= prev))


STRATEGY_FUNCS: dict[str, Callable[[Session, Context, Spec], Trade | None]] = {
    "S1_ORB": s1_orb, "S2_INTRADAY_MOM": s2_intraday_momentum,
    "S3_VWAP_REV": s3_vwap_reversion, "S4_GAP_FADE": s4_gap_fade,
}


# ------------------------------------------------------------------------------------------------- costs

def india_order_cost(value: float, is_sell: bool) -> float:
    """Zerodha-style intraday equity charges for one order of ``value`` INR (incl. 3 bp slippage)."""
    brokerage = min(20.0, 0.0003 * value)
    exchange = 0.0000297 * value
    sebi = 0.000001 * value
    gst = 0.18 * (brokerage + exchange + sebi)
    stt = 0.00025 * value if is_sell else 0.0
    stamp = 0.0 if is_sell else 0.00003 * value
    slippage = 0.0003 * value
    return brokerage + exchange + sebi + gst + stt + stamp + slippage


def us_order_cost(value: float, is_sell: bool, price: float, etf: bool) -> float:
    """Zero commission; SEC fee + FINRA TAF on sells; 1 bp (ETF) / 2 bp (stock) slippage."""
    slippage = (0.0001 if etf else 0.0002) * value
    if not is_sell:
        return slippage
    sec = 27.80e-6 * value
    taf = min(0.000166 * (value / price), 8.30)
    return slippage + sec + taf


def round_trip_cost(market: str, symbol: str, trade: Trade, notional: float) -> tuple[float, float]:
    """(cost, traded value) for one round trip of ``notional`` at entry."""
    exit_value = notional * trade.exit_px / trade.entry_px
    entry_sell, exit_sell = trade.side < 0, trade.side > 0
    if market == "IN":
        cost = india_order_cost(notional, entry_sell) + india_order_cost(exit_value, exit_sell)
    else:
        etf = symbol in data.US_ETFS
        cost = (us_order_cost(notional, entry_sell, trade.entry_px, etf)
                + us_order_cost(exit_value, exit_sell, trade.exit_px, etf))
    return cost, notional + exit_value


# ------------------------------------------------------------------------------------------ session data

def build_sessions(market: str, bars: pd.DataFrame, calendar: Any, start: date,
                   end: date) -> dict[date, Session | None]:
    """Every calendar session in [start, end]: a complete Session, or None (incomplete / skipped)."""
    out: dict[date, Session | None] = {}
    groups = {d: g for d, g in bars.groupby(bars.index.date)}
    for day in calendar.sessions(start, end):
        expected = data.expected_bar_starts(market, day, calendar)
        frame = groups.get(day)
        if expected is None or frame is None:
            out[day] = None
            continue
        sub = frame.reindex(pd.DatetimeIndex(expected))
        values = sub[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
        ohlc = values[:, :4]
        if not np.isfinite(values).all() or (ohlc <= 0).any() or (values[:, 4] < 0).any():
            out[day] = None
            continue
        out[day] = Session(day, values[:, 0], values[:, 1], values[:, 2], values[:, 3], values[:, 4])
    return out


def contexts(market: str, symbol: str, sessions: dict[date, Session | None],
             ca_days: Iterable[date] = ()) -> dict[date, Context]:
    """Per-session context from strictly earlier sessions only (no look-ahead)."""
    spec = SPECS[market]
    ca = set(ca_days)
    oc_hist: deque[float] = deque(maxlen=SIGMA_WINDOW)
    gap_hist: deque[float] = deque(maxlen=SIGMA_WINDOW)
    out: dict[date, Context] = {}
    prev: Session | None = None
    for day in sorted(sessions):
        s = sessions[day]
        prev_close = float(prev.c[-1]) if prev is not None else None
        sigma_oc = float(np.std(oc_hist, ddof=1)) if len(oc_hist) == SIGMA_WINDOW else None
        sigma_gap = float(np.std(gap_hist, ddof=1)) if len(gap_hist) == SIGMA_WINDOW else None
        ok = True
        if s is not None and prev_close is not None and market == "IN":
            gap = s.o[0] / prev_close - 1.0
            ok = not (day in ca or (symbol, day) in IN_KNOWN_DEMERGERS or abs(gap) > IN_MAX_GAP)
        out[day] = Context(prev_close, sigma_oc, sigma_gap, ok)
        if s is not None:
            oc_hist.append(exit_point(s, spec) / s.o[0] - 1.0)
            if prev_close is not None and ok:
                gap_hist.append(s.o[0] / prev_close - 1.0)
        prev = s
    return out


@dataclass
class MarketData:
    market: str
    days: list[date]                                   # calendar sessions (incl. skipped ones)
    sessions: dict[str, dict[date, Session | None]]
    ctx: dict[str, dict[date, Context]]
    benchmark: pd.Series                               # daily total-return close, indexed by date
    missing: dict[str, int] = field(default_factory=dict)
    notes: dict[str, Any] = field(default_factory=dict)


def load_market(market: str, end: date | None = None) -> MarketData:
    """Load bars for one market; ``end`` truncates every input (look-ahead / dev-stage check)."""
    symbols = data.US_SYMBOLS if market == "US" else data.IN_SYMBOLS
    calendar = data.calendar_for(market)
    first = WINDOWS[market]["dev"][0]
    last = end or WINDOWS[market]["holdout"][1]
    sessions: dict[str, dict[date, Session | None]] = {}
    ctxs: dict[str, dict[date, Context]] = {}
    missing: dict[str, int] = {}
    for symbol in symbols:
        bars = data.load_bars(market, symbol)
        bars = bars[bars.index.date <= last]
        start = max(first, bars.index[0].date()) if market == "IN" else first
        sess = build_sessions(market, bars, calendar, start, last)
        ca = data.corporate_action_days(symbol) if market == "IN" else set()
        sessions[symbol] = sess
        ctxs[symbol] = contexts(market, symbol, sess, ca)
        missing[symbol] = sum(1 for d, s in sess.items() if s is None and
                              data.expected_bar_starts(market, d, calendar) is not None)
    days = sorted(set().union(*[set(s) for s in sessions.values()]))
    daily = data.load_daily(market, BENCHMARK[market])
    filled: list[str] = []
    bench_sessions = sessions.get(BENCHMARK[market], {})
    for d, s in bench_sessions.items():
        ts = pd.Timestamp(d)
        if s is not None and (ts not in daily.index or not np.isfinite(daily.loc[ts, "close"])):
            daily.loc[ts, ["open", "close"]] = [float(s.o[0]), float(s.c[-1])]  # intraday fallback, adjclose NaN
            filled.append(str(d))
    daily = daily.sort_index()
    bench = benchmark_prices(daily, market)
    bench = bench[bench.index.date <= last]
    missing["_benchmark_daily_filled_from_intraday"] = len(filled)
    return MarketData(market, days, sessions, ctxs, bench, missing, {"benchmark_daily_filled_days": filled})


def benchmark_prices(daily: pd.DataFrame, market: str) -> pd.DataFrame:
    """Total-return ``open``/``close`` per day. India: Yahoo adjclose; a missing adjclose (latest row) uses
    close x the latest known adjustment factor; the open uses the same day's factor."""
    if market == "US":
        return daily[["open", "close"]].astype(float)
    factor = (daily["adjclose"] / daily["close"]).ffill()
    return pd.DataFrame({"open": daily["open"] * factor, "close": daily["close"] * factor}).astype(float)


# -------------------------------------------------------------------------------------------- simulation

@dataclass(frozen=True)
class TradeRow:
    day: date
    symbol: str
    trade: Trade


def generate_trades(md: MarketData, strategy: str, symbols: list[str] | None = None) -> list[TradeRow]:
    spec, func = SPECS[md.market], STRATEGY_FUNCS[strategy]
    rows = []
    for symbol in symbols or list(md.sessions):
        for day, s in md.sessions[symbol].items():
            if s is None:
                continue
            trade = func(s, md.ctx[symbol][day], spec)
            if trade is not None:
                rows.append(TradeRow(day, symbol, trade))
    return rows


@dataclass
class Account:
    days: list[date]
    gross: np.ndarray      # daily gross return (on start-of-day equity)
    net: np.ndarray        # daily net return at the cost multiple
    cost: np.ndarray       # daily cost / start-of-day equity (base costs x multiple)
    turnover: np.ndarray   # traded value / start-of-day equity
    trade_net: list[float]
    trade_gross: list[float]


def run_account(market: str, trades: list[TradeRow], days: list[date], n_sleeves: int,
                multiple: float = 1.0) -> Account:
    """Compounding account: each session the equity is split into ``n_sleeves`` equal sleeves."""
    by_day: dict[date, list[TradeRow]] = {}
    for row in trades:
        by_day.setdefault(row.day, []).append(row)
    equity = CAPITAL[market]
    gross, net, cost, turnover = (np.zeros(len(days)) for _ in range(4))
    trade_net: list[float] = []
    trade_gross: list[float] = []
    for k, day in enumerate(days):
        notional = equity / n_sleeves
        pnl_g = pnl_c = traded = 0.0
        for row in by_day.get(day, []):
            g = notional * row.trade.gross_return
            c, value = round_trip_cost(market, row.symbol, row.trade, notional)
            c *= multiple
            pnl_g += g
            pnl_c += c
            traded += value
            trade_gross.append(row.trade.gross_return)
            trade_net.append((g - c) / notional)
        gross[k], cost[k], turnover[k] = pnl_g / equity, pnl_c / equity, traded / equity
        net[k] = gross[k] - cost[k]
        equity *= 1 + net[k]
    return Account(days, gross, net, cost, turnover, trade_net, trade_gross)


# ---------------------------------------------------------------------------------------------- metrics

def max_drawdown(returns: np.ndarray) -> float:
    curve = np.cumprod(1 + np.asarray(returns, dtype=float))
    peak = np.maximum.accumulate(np.concatenate([[1.0], curve]))[1:]
    return float((curve / peak - 1).min()) if len(curve) else 0.0


def cagr(returns: np.ndarray) -> float:
    r = np.asarray(returns, dtype=float)
    if not len(r):
        return float("nan")
    growth = float(np.prod(1 + r))
    return growth ** (ANNUAL_DAYS / len(r)) - 1 if growth > 0 else -1.0


def sharpe(returns: np.ndarray) -> float:
    r = np.asarray(returns, dtype=float)
    sd = float(np.std(r, ddof=1)) if len(r) > 1 else 0.0
    return float(np.mean(r) / sd * math.sqrt(ANNUAL_DAYS)) if sd > 0 else float("nan")


def daily_sharpe(returns: np.ndarray) -> float:
    r = np.asarray(returns, dtype=float)
    sd = float(np.std(r, ddof=1)) if len(r) > 1 else 0.0
    return float(np.mean(r) / sd) if sd > 0 else float("nan")


def dsr(returns: np.ndarray, trials: int, dispersion: float) -> float | None:
    from momentum_portfolio import deflated_sharpe_ratio
    result = deflated_sharpe_ratio(returns, trials=trials, trial_sharpe_std=dispersion)
    return None if result is None else float(result["deflated_sharpe_probability"])


def series_metrics(returns: np.ndarray) -> dict[str, float]:
    r = np.asarray(returns, dtype=float)
    return {"sessions": len(r), "mean_bp_per_day": float(np.mean(r) * 1e4) if len(r) else float("nan"),
            "cagr": cagr(r), "vol": float(np.std(r, ddof=1) * math.sqrt(ANNUAL_DAYS)) if len(r) > 1 else float("nan"),
            "sharpe": sharpe(r), "max_dd": max_drawdown(r)}


def window_mask(days: list[date], lo: date, hi: date) -> np.ndarray:
    return np.array([lo <= d <= hi for d in days], dtype=bool)


def benchmark_returns(md: MarketData, lo: date, hi: date) -> np.ndarray:
    """Buy-and-hold daily total return over the window's calendar sessions (bought at the first session's open)."""
    window_days = [d for d in md.days if lo <= d <= hi]
    prices = md.benchmark.copy()
    prices.index = pd.Index(prices.index.date)
    calendar = data.calendar_for(md.market)
    out: list[float] = []
    last: float | None = None
    for d in window_days:
        if d in prices.index and np.isfinite(prices.loc[d, "close"]):
            close = float(prices.loc[d, "close"])
            out.append(close / (float(prices.loc[d, "open"]) if last is None else last) - 1.0)
            last = close  # bought at the first window session's open
        elif (data.expected_bar_starts(md.market, d, calendar) is None
              or all(md.sessions[s].get(d) is None for s in md.sessions)):
            out.append(0.0)  # skipped special session, or no data for any instrument: flat like the strategies
        else:
            raise ValueError(f"{md.market}: benchmark close missing for regular session {d}")
    return np.array(out)


def evaluate(md: MarketData, strategy: str, lo: date, hi: date, symbols: list[str] | None = None,
             multiples: Iterable[float] = (1.0,)) -> dict[str, Any]:
    syms = symbols or list(md.sessions)
    days = [d for d in md.days if lo <= d <= hi]
    trades = [t for t in generate_trades(md, strategy, syms) if lo <= t.day <= hi]
    base = run_account(md.market, trades, days, len(syms), 1.0)
    gross_only = run_account(md.market, trades, days, len(syms), 0.0)
    net_m = series_metrics(base.net)
    gross_m = series_metrics(gross_only.net)
    cost_sum, gross_sum = float(base.cost.sum()), float(base.gross.sum())
    sens = {f"x{m:g}": series_metrics(run_account(md.market, trades, days, len(syms), m).net)
            for m in multiples}
    return {
        "market": md.market, "strategy": strategy, "window": f"{lo}..{hi}", "symbols": len(syms),
        "trades": len(trades), "trades_per_day": len(trades) / len(days) if days else float("nan"),
        "hit_rate_net": float(np.mean(np.array(base.trade_net) > 0)) if trades else float("nan"),
        "hit_rate_gross": float(np.mean(np.array(base.trade_gross) > 0)) if trades else float("nan"),
        "turnover_per_day": float(base.turnover.mean()), "cost_bp_per_day": float(base.cost.mean() * 1e4),
        "cost_drag_cagr": gross_m["cagr"] - net_m["cagr"],
        "breakeven_cost_multiple": gross_sum / cost_sum if cost_sum > 0 else float("nan"),
        "breakeven_round_trip_bp": float(np.mean(base.trade_gross) * 1e4) if trades else float("nan"),
        "gross": gross_m, "net": net_m, "sensitivity": sens,
        "_net_returns": base.net, "_days": days, "_trades": trades,
    }


# ------------------------------------------------------------------------------------------------ stages

def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=HERE.parent, capture_output=True, text=True, check=False).stdout.strip()


def preregistration_committed() -> bool:
    rel = PREREG.relative_to(HERE.parent).as_posix()
    return bool(git("log", "--format=%H", "--", rel)) and not git("status", "--porcelain", "--", rel)


def code_hash() -> str:
    h = hashlib.sha256()
    for path in (HERE / "intraday_research.py", HERE / "intraday_data.py", HERE / "momentum_portfolio.py",
                 HERE.parent / "trading_system" / "data" / "calendars.py",
                 HERE.parent / "trading_system" / "data" / "resources" / "nse_calendar.json"):
        h.update(path.read_bytes())
    return h.hexdigest()


def flat_row(res: dict[str, Any], window_name: str, basis: str, bench: dict[str, float] | None = None,
             dsr_value: float | None = None) -> dict[str, Any]:
    m = res[basis]
    row = {"market": res["market"], "strategy": res["strategy"], "window": window_name, "dates": res["window"],
           "basis": basis, **{k: m[k] for k in ("sessions", "mean_bp_per_day", "cagr", "vol", "sharpe", "max_dd")},
           "hit_rate": res[f"hit_rate_{basis}"], "trades_per_day": res["trades_per_day"],
           "turnover_per_day": res["turnover_per_day"],
           "cost_bp_per_day": res["cost_bp_per_day"] if basis == "net" else 0.0,
           "cost_drag_cagr": res["cost_drag_cagr"] if basis == "net" else 0.0,
           "breakeven_cost_multiple": res["breakeven_cost_multiple"],
           "breakeven_round_trip_bp": res["breakeven_round_trip_bp"], "dsr_114": dsr_value}
    if bench:
        row.update({f"bench_{k}": bench[k] for k in ("cagr", "vol", "sharpe", "max_dd")})
    return row


def run_stage(stage: str, rerun_reason: str | None = None) -> dict[str, Any]:
    if not preregistration_committed():
        raise SystemExit("PREREGISTRATION.md must be committed (and unmodified) before any run.")
    OUT.mkdir(exist_ok=True)
    started = datetime.now(UTC).isoformat(timespec="seconds")
    results_path = OUT / ("dev_results.csv" if stage == "dev" else "results.csv")
    if stage == "holdout" and results_path.exists() and not rerun_reason:
        raise SystemExit("Holdout results exist; a rerun needs --rerun-reason (disclosed in run_log.json).")
    rows: list[dict[str, Any]] = []
    sens_rows: list[dict[str, Any]] = []
    daily: dict[str, pd.Series] = {}
    summary: dict[str, Any] = {"stage": stage, "trials": TRIALS, "markets": {}}
    holdout_res: dict[tuple[str, str], dict[str, Any]] = {}
    for market in ("US", "IN"):
        dev_lo, dev_hi = WINDOWS[market]["dev"]
        ho_lo, ho_hi = WINDOWS[market]["holdout"]
        if stage == "dev":
            md = load_market(market, end=dev_hi)
            windows = {"dev": (dev_lo, dev_hi)}
        else:
            md = load_market(market)
            truncated = load_market(market, end=dev_hi)
            windows = {"dev": (dev_lo, dev_hi), "holdout": (ho_lo, ho_hi), "full": (dev_lo, ho_hi)}
        etfs = data.US_ETFS if market == "US" else data.IN_ETFS
        summary["markets"][market] = {"missing_sessions": md.missing, "notes": md.notes, "windows": {}}
        for wname, (lo, hi) in windows.items():
            lo = max(lo, md.days[0])
            bench = series_metrics(benchmark_returns(md, lo, hi))
            summary["markets"][market]["windows"][wname] = {"dates": f"{lo}..{hi}", "benchmark": bench}
            for strategy in STRATEGIES:
                res = evaluate(md, strategy, lo, hi, multiples=COST_MULTIPLES)
                if wname == "holdout":
                    holdout_res[(market, strategy)] = res
                if stage == "holdout" and wname == "dev":
                    check = evaluate(truncated, strategy, lo, hi)
                    diff = float(np.max(np.abs(check["_net_returns"] - res["_net_returns"]))) \
                        if len(check["_net_returns"]) == len(res["_net_returns"]) else float("inf")
                    if diff > 1e-12:
                        raise SystemExit(f"Look-ahead check failed: {market} {strategy} dev differs by {diff}")
                    summary["markets"][market].setdefault("lookahead_check_max_abs_diff", {})[strategy] = diff
                rows.append({"_res": res, "_w": wname, "_bench": bench})
                daily[f"{market}_{strategy}_{wname}_net"] = pd.Series(res["_net_returns"], index=res["_days"])
                for mult, m in res["sensitivity"].items():
                    sens_rows.append({"market": market, "strategy": strategy, "window": wname,
                                      "cost_multiple": mult, **m})
                etf_res = evaluate(md, strategy, lo, hi, symbols=etfs)
                rows.append({"_res": etf_res, "_w": f"{wname}_etf_only", "_bench": bench})
            daily[f"{market}_benchmark_{wname}"] = pd.Series(benchmark_returns(md, lo, hi),
                                                            index=[d for d in md.days if lo <= d <= hi])
    # DSR dispersion: holdout daily net Sharpes of the 8 trials (dev stage: dev Sharpes, informational).
    key_window = "holdout" if stage == "holdout" else "dev"
    trial_sharpes = [daily_sharpe(r["_res"]["_net_returns"]) for r in rows if r["_w"] == key_window]
    empirical = float(np.std(trial_sharpes, ddof=1)) if len(trial_sharpes) > 1 else 0.0
    dispersion = max(empirical, MIN_TRIAL_SHARPE_STD)
    summary["dsr"] = {"trials": TRIALS, "empirical_trial_sharpe_std_daily": empirical, "dispersion_used": dispersion,
                      "window": key_window}
    flat = []
    for r in rows:
        res, wname, bench = r["_res"], r["_w"], r["_bench"]
        d_net = dsr(res["_net_returns"], TRIALS, dispersion)
        for basis in ("gross", "net"):
            flat.append(flat_row(res, wname, basis, bench, d_net if basis == "net" else None))
    pd.DataFrame(flat).to_csv(results_path, index=False, float_format="%.6g")
    if stage == "holdout":
        pd.DataFrame(sens_rows).to_csv(OUT / "cost_sensitivity.csv", index=False, float_format="%.6g")
        pd.DataFrame(daily).sort_index().to_csv(OUT / "daily_returns.csv.gz", float_format="%.8g")
        trades = [{"market": k[0], "strategy": k[1], "day": t.day, "symbol": t.symbol, **asdict(t.trade),
                   "gross_return": t.trade.gross_return} for k, res in holdout_res.items() for t in res["_trades"]]
        pd.DataFrame(trades).to_csv(OUT / "holdout_trades.csv.gz", index=False, float_format="%.8g")
        summary["decision"] = decide(flat)
    (OUT / f"summary_{stage}.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
    log_path = OUT / "run_log.json"
    log = json.loads(log_path.read_text()) if log_path.exists() else []
    log.append({"stage": stage, "started_utc": started, "finished_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "git_head": git("rev-parse", "HEAD"), "code_sha256": code_hash(), "rerun_reason": rerun_reason})
    log_path.write_text(json.dumps(log, indent=1) + "\n")
    return summary


def decide(flat: list[dict[str, Any]]) -> dict[str, Any]:
    """Pre-registered decision rule (section 10) for each strategy x market."""
    def get(market: str, strategy: str, window: str) -> dict[str, Any]:
        return next(r for r in flat if r["market"] == market and r["strategy"] == strategy
                    and r["window"] == window and r["basis"] == "net")
    out = {}
    for market in ("US", "IN"):
        for strategy in STRATEGIES:
            ho, dev = get(market, strategy, "holdout"), get(market, strategy, "dev")
            checks = {
                "a_cagr_pos_and_sharpe_ge_bench": bool(ho["cagr"] > 0 and ho["sharpe"] >= ho["bench_sharpe"]),
                "b_dsr_ge_0.90": bool(ho["dsr_114"] is not None and ho["dsr_114"] >= 0.90),
                "c_breakeven_multiple_ge_2": bool(ho["breakeven_cost_multiple"] >= 2),
                "d_dev_net_sharpe_pos": bool(dev["sharpe"] > 0),
            }
            out[f"{market}_{strategy}"] = {"checks": checks, "pass": all(checks.values())}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("dev", "holdout"), required=True)
    ap.add_argument("--rerun-reason")
    args = ap.parse_args()
    try:
        summary = run_stage(args.stage, args.rerun_reason)
    except Exception as exc:  # record aborted attempts too, then re-raise
        log_path = OUT / "run_log.json"
        log = json.loads(log_path.read_text()) if log_path.exists() else []
        log.append({"stage": args.stage, "aborted_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                    "git_head": git("rev-parse", "HEAD"), "code_sha256": code_hash(), "error": repr(exc)[:300]})
        log_path.write_text(json.dumps(log, indent=1) + "\n")
        raise
    print(json.dumps({k: v for k, v in summary.items() if k != "markets"}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
