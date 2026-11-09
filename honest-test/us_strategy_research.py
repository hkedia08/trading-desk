"""U.S. strategy research: can a price-only, evidence-based strategy beat holding SPY?

Pre-registered in ``us-strategy-research/PREREGISTRATION.md`` (committed before any run). Families:
risk-managed SPY (vol targeting, 10-month SMA trend, absolute momentum, 60/40), factor tilts inside the
point-in-time S&P 500 (low volatility, momentum, composite, residual momentum, 52-week high), a LightGBM
cross-sectional ranker with purged/embargoed CV, and core/satellite combinations.

Two stages, each run once::

    python -B us_strategy_research.py --stage dev       # every input truncated at 2022-12-30; finalists
    python -B us_strategy_research.py --stage holdout   # once; refuses if holdout results already exist

Signals use completed closes only; fills at the next open (``momentum_improvements.simulate``). Paper
research only: no forward ledger, production strategy or configuration is read or changed.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))  # the trading_system package of this checkout

from momentum_improvements import (  # noqa: E402
    buffered_holdings,
    cost_matrix,
    fetch_many,
    matrices,
    simulate,
)
from momentum_portfolio import deflated_sharpe_ratio, monthly_signal_dates  # noqa: E402
from us_market_scan import EXCHANGE_TZ  # noqa: E402

from trading_system.data.sp500 import Sp500Membership, yahoo_symbol  # noqa: E402

OUTPUT = ROOT / "us-strategy-research"
CACHE = ROOT / ".us-strategy-data-cache"            # gitignored (*-data-cache/)
PREREG = OUTPUT / "PREREGISTRATION.md"
FINALISTS = OUTPUT / "finalists.json"
DEV_EQUITY = OUTPUT / "dev_equity.csv.gz"
HOLDOUT_RESULTS = OUTPUT / "results.csv"
END = pd.Timestamp("2026-11-05")
DEV_END = pd.Timestamp("2022-12-30")
REQUEST_END = "2026-11-06"
ETF_DATA_START = "2003-01-01"
STOCK_DATA_START = "2006-01-01"
ETF_START = pd.Timestamp("2005-01-03")
STOCK_START = pd.Timestamp("2010-01-04")
WINDOWS = {
    "etf": {"train": ("2005-01-03", "2016-12-30"), "validation": ("2017-01-03", "2022-12-30"),
            "holdout": ("2023-01-03", "2026-11-05"), "full": ("2005-01-03", "2026-11-05")},
    "stock": {"train": ("2010-01-04", "2016-12-30"), "validation": ("2017-01-03", "2022-12-30"),
              "holdout": ("2023-01-03", "2026-11-05"), "full": ("2010-01-04", "2026-11-05")},
}
VARIANTS = {
    "E1": ("etf", "Vol-managed SPY, 15% target, unlevered"),
    "E2": ("etf", "SPY 10-month SMA trend, off -> cash"),
    "E3": ("etf", "SPY 10-month SMA trend, off -> IEF"),
    "E4": ("etf", "Absolute momentum SPY vs cash, off -> IEF"),
    "E5": ("etf", "SMA-10 trend + 15% vol target"),
    "E6": ("etf", "60/40 SPY/IEF"),
    "S1": ("stock", "Low volatility (252d), top 100 PIT S&P 500"),
    "S2": ("stock", "Momentum 12-1, top 100 PIT S&P 500"),
    "S3": ("stock", "Low-vol + momentum composite, top 100"),
    "S4": ("stock", "Residual momentum (36m SPY regression), top 100"),
    "S5": ("stock", "52-week high, top 100"),
    "M1": ("stock", "LightGBM cross-sectional ranker, top 50"),
    "C1": ("stock", "70% SPY + 30% best stock/ML satellite"),
    "C2": ("etf", "50% SPY + 50% best risk-managed sleeve"),
}
BENCHMARKS = {"SPY": ("etf", "SPY buy-and-hold (total-return proxy)"),
              "EW_PIT": ("stock", "Equal-weight eligible PIT S&P 500 members (diagnostic)")}
PRIOR_TRIALS = 78
TRIALS = PRIOR_TRIALS + len(VARIANTS)
PRIOR_SHARPE_STD = 0.0144
ETF_COST = 0.0005
BIL_EXPENSE = 0.001354
VOL_TARGET = 0.15
STOCK_COUNT, STOCK_BUFFER = 100, 150
ML_COUNT, ML_BUFFER = 50, 100
EMBARGO = 21
CV_FOLDS = 5
LGBM_PARAMS = dict(n_estimators=300, learning_rate=0.03, num_leaves=15, min_child_samples=500, subsample=0.8,
                   subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0, random_state=7, deterministic=True,
                   n_jobs=4, force_row_wise=True, verbose=-1)
# The same pre-registered settings in LightGBM's native names (no scikit-learn dependency).
LGBM_NATIVE = dict(objective="regression", learning_rate=0.03, num_leaves=15, min_data_in_leaf=500,
                   bagging_fraction=0.8, bagging_freq=1, feature_fraction=0.8, lambda_l2=1.0, seed=7,
                   deterministic=True, num_threads=4, force_row_wise=True, verbose=-1)
LGBM_ROUNDS = 300
ML_FEATURES = ["r1", "r3", "r6", "mom12_1", "vol21", "vol63", "vol252", "beta252", "high52", "max21",
               "log_adv63", "amihud63"]
SUCCESS = {"cagr_tolerance_pp": 1.0, "drawdown_ratio": 0.75, "dsr": 0.9, "finalists": 3}


# --------------------------------------------------------------------------- data


def history_range(start: str) -> str:
    return f"segment_{start}_{REQUEST_END}"


def fetch_irx() -> tuple[pd.Series, dict]:
    """^IRX close (13-week T-bill yield, percent). Cached raw; zero yields are valid (not prices)."""
    path = CACHE / "IRX.json.gz"
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            envelope = json.load(fh)
    else:
        start = int(pd.Timestamp(ETF_DATA_START, tz="UTC").timestamp())
        stop = int(pd.Timestamp(REQUEST_END, tz="UTC").timestamp())
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote('^IRX')}"
               f"?period1={start}&period2={stop}&interval=1d")
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.load(response)["chart"]["result"][0]
        envelope = {"symbol": "^IRX", "fetched_at_utc": datetime.now(UTC).isoformat(), "source_url": url,
                    "result": result}
        CACHE.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            json.dump(envelope, fh)
    result = envelope["result"]
    if result.get("meta", {}).get("dataGranularity", "1d") != "1d":
        raise ValueError("^IRX is not daily")
    dates = (pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(EXCHANGE_TZ)
             .normalize().tz_localize(None))
    series = pd.Series(result["indicators"]["quote"][0]["close"], index=dates, dtype=float)
    series = series[~series.index.duplicated(keep="last")].sort_index().dropna().loc[:END]
    if series.empty or (series < -1).any() or (series > 25).any():  # bills traded slightly negative in 2015/2020
        raise ValueError("^IRX yields missing or implausible")
    return series, {"source_url": envelope["source_url"], "fetched_at_utc": envelope["fetched_at_utc"],
                    "first_date": str(series.index[0].date()), "last_date": str(series.index[-1].date())}


def build_cash(calendar: pd.DatetimeIndex, irx: pd.Series, bil: pd.DataFrame | None) -> tuple[pd.Series, pd.Series]:
    """CASH close/open: synthetic T-bill (prior-close ^IRX, act/360, minus BIL's fee), BIL from its inception."""
    yields = irx.reindex(calendar.union(irx.index)).ffill().reindex(calendar)
    if yields.isna().any():
        raise ValueError("^IRX does not cover the calendar start")
    days = calendar.to_series().diff().dt.days.fillna(0).to_numpy()
    growth = 1 + yields.shift(1).fillna(0).to_numpy() / 100 * days / 360 - BIL_EXPENSE * days / 365
    close = pd.Series(100 * np.cumprod(growth), index=calendar)
    opened = close.shift(1).fillna(close.iloc[0])
    if bil is not None:
        valid = bil["AdjustedClose"].reindex(calendar).dropna()
        if not valid.empty:
            first = valid.index[0]
            position = calendar.get_loc(first)
            if position == 0:
                raise ValueError("BIL cannot start the calendar; synthetic cash needs a prior close")
            scale = close.iloc[position - 1] / float(bil["AdjustedOpen"].reindex(calendar).iloc[position])
            after = calendar >= first
            close = close.where(~after, bil["AdjustedClose"].reindex(calendar) * scale)
            opened = opened.where(~after, bil["AdjustedOpen"].reindex(calendar) * scale)
    return close, opened


def resolve_membership(membership: Sp500Membership, start, end, weak_histories: set[str]):
    """Ticker -> Yahoo symbol, following inferred renames (same rule as ``survivorship_bias.py``)."""
    renames = membership.infer_renames()
    window = membership.tickers_between(start, end)
    final = {r.old: r.new for r in sorted(renames, key=lambda r: r.effective)}
    for old in list(final):
        seen, new = {old}, final[old]
        while new in final and new not in seen:
            seen.add(new)
            new = final[new]
        final[old] = new
    applied, skipped = [], []
    for rename in renames:
        if rename.old not in window:
            continue
        if not rename.strong and yahoo_symbol(rename.old) in weak_histories:
            skipped.append({**rename.to_dict(), "reason": "old ticker still has Yahoo history"})
            final.pop(rename.old, None)
        else:
            applied.append(rename.to_dict())

    def resolve(ticker):
        return yahoo_symbol(final.get(ticker, ticker))

    return resolve, window, applied, skipped


def weak_rename_olds(membership: Sp500Membership, start, end) -> list[str]:
    window = membership.tickers_between(start, end)
    return sorted({s for r in membership.infer_renames() if not r.strong and r.old in window
                   for s in [yahoo_symbol(r.old)] if s})


@dataclass
class Inputs:
    etf_closes: pd.DataFrame
    etf_opens: pd.DataFrame
    stock_closes: pd.DataFrame
    stock_opens: pd.DataFrame
    stock_raw: pd.DataFrame
    stock_volumes: pd.DataFrame
    members: dict[pd.Timestamp, set[str]]  # signal date -> resolved Yahoo symbols (None dropped)
    member_counts: dict[pd.Timestamp, int]  # signal date -> resolved+unresolved member count
    rf: pd.Series                            # daily CASH return on the ETF calendar
    meta: dict = field(default_factory=dict)


def truncate(frame, cutoff):
    return frame.loc[:cutoff]


def load_inputs(stage: str) -> Inputs:
    """Download/cached data. In the dev stage every series is cut at DEV_END before anything else."""
    cutoff = DEV_END if stage == "dev" else END
    started = time.monotonic()
    irx, irx_meta = fetch_irx()
    etf, etf_failures, etf_meta = fetch_many(["SPY", "IEF", "BIL"], history_range(ETF_DATA_START))
    if etf_failures or "SPY" not in etf or "IEF" not in etf:
        raise RuntimeError(f"Required ETF history unavailable: {etf_failures}")
    etf = {k: truncate(v, cutoff) for k, v in etf.items()}
    irx = truncate(irx, cutoff)
    calendar = etf["SPY"].dropna(subset=["Open", "Close"]).index
    calendar = calendar[calendar >= pd.Timestamp(ETF_DATA_START)]
    etf_closes, etf_opens = matrices({k: etf[k] for k in ("SPY", "IEF")}, calendar, "total_return_proxy")
    cash_close, cash_open = build_cash(calendar, irx, etf.get("BIL"))
    etf_closes["CASH"], etf_opens["CASH"] = cash_close, cash_open
    rf = cash_close.pct_change(fill_method=None).fillna(0.0)

    membership = Sp500Membership.vendored()
    start = pd.Timestamp(STOCK_DATA_START).date()
    weak, _, _ = fetch_many(weak_rename_olds(membership, start, END.date()), history_range(STOCK_DATA_START))
    # A weak rename is rejected only if the old ticker has Yahoo history on/before DEV_END (same rule in both
    # stages, so post-2022 data never changes pre-2023 symbol resolution).
    weak_with_history = {s for s, frame in weak.items() if not frame.loc[:DEV_END].dropna(subset=["Close"]).empty}
    resolve, window, applied, skipped = resolve_membership(membership, start, END.date(), weak_with_history)
    symbols = sorted({s for s in (resolve(t) for t in window) if s} | {"SPY"})
    stocks, failures, stock_meta = fetch_many(symbols, history_range(STOCK_DATA_START))
    if "SPY" not in stocks:
        raise RuntimeError("SPY missing from the stock download")
    stocks = {k: truncate(v, cutoff) for k, v in stocks.items()}
    stock_calendar = calendar[calendar >= pd.Timestamp(STOCK_DATA_START)]
    closes, opens = matrices(stocks, stock_calendar, "total_return_proxy")
    raw, _ = matrices(stocks, stock_calendar, "price_only")
    volumes = pd.DataFrame({s: f["Volume"].reindex(stock_calendar) for s, f in stocks.items()},
                           index=stock_calendar)
    members, counts = {}, {}
    for position in monthly_signal_dates(stock_calendar):
        day = stock_calendar[position]
        tickers = membership.members_on(day.date())
        counts[day] = len(tickers)
        members[day] = {s for s in (resolve(t) for t in tickers) if s}
    meta = {
        "stage": stage, "cutoff": str(cutoff.date()), "irx": irx_meta,
        "etf_sources": {k: {kk: v[kk] for kk in ("first_date", "last_date", "bars", "fetched_at_utc", "frame_sha256")}
                        for k, v in etf_meta.items()},
        "membership": {"origin": membership.provenance.get("origin"), "first_date": str(membership.first_date),
                       "last_date": str(membership.last_date),
                       "note": "dates after last_date carry the last known membership"},
        "window_tickers": len(window), "renames_applied": applied, "renames_skipped": skipped,
        "stock_symbols_requested": len(symbols), "stock_fetch_failures": failures,
        "stock_frame_sha256": hashlib.sha256(json.dumps(
            {k: v["frame_sha256"] for k, v in sorted(stock_meta.items())}).encode()).hexdigest(),
        "load_seconds": round(time.monotonic() - started, 1),
    }
    return Inputs(etf_closes, etf_opens, closes, opens, raw, volumes, members, counts, rf, meta)


# --------------------------------------------------------------------------- signals (closes <= signal date only)


def signal_positions(calendar: pd.DatetimeIndex, first_execution: pd.Timestamp) -> list[int]:
    """Month-end signal positions with an executable next session on/after ``first_execution``."""
    return [p for p in monthly_signal_dates(calendar)
            if p + 1 < len(calendar) and calendar[p + 1] >= first_execution]


def to_targets(calendar, weights_by_signal: dict[int, dict[str, float]]) -> dict:
    return {p + 1: {"signal_date": calendar[p], "weights": {s: w for s, w in weights.items() if w > 0}}
            for p, weights in weights_by_signal.items()}


def etf_weights(closes: pd.DataFrame, positions: list[int]) -> dict[str, dict[int, dict[str, float]]]:
    """E1-E6 target weights at each month-end signal position (total-return closes)."""
    spy, cash = closes["SPY"], closes["CASH"]
    vol21 = spy.pct_change(fill_method=None).rolling(21, min_periods=21).std() * math.sqrt(252)
    month_ends = monthly_signal_dates(closes.index)
    month_close = spy.iloc[month_ends]
    sma10 = pd.Series(month_close.rolling(10, min_periods=10).mean().to_numpy(), index=month_ends)
    mom_spy, mom_cash = spy / spy.shift(252) - 1, cash / cash.shift(252) - 1
    out: dict[str, dict[int, dict[str, float]]] = {k: {} for k in ("E1", "E2", "E3", "E4", "E5", "E6")}
    for p in positions:
        vol, sma, close = vol21.iloc[p], sma10.get(p, np.nan), spy.iloc[p]
        if np.isfinite(vol) and vol > 0:
            spy_weight = min(1.0, VOL_TARGET / vol)
            out["E1"][p] = {"SPY": spy_weight, "CASH": 1 - spy_weight}
        if np.isfinite(sma):
            trend = close > sma
            out["E2"][p] = {"SPY": 1.0} if trend else {"CASH": 1.0}
            out["E3"][p] = {"SPY": 1.0} if trend else {"IEF": 1.0}
            if p in out["E1"]:
                out["E5"][p] = out["E1"][p] if trend else {"CASH": 1.0}
        if np.isfinite(mom_spy.iloc[p]) and np.isfinite(mom_cash.iloc[p]):
            out["E4"][p] = {"SPY": 1.0} if mom_spy.iloc[p] > mom_cash.iloc[p] else {"IEF": 1.0}
        out["E6"][p] = {"SPY": 0.6, "IEF": 0.4}
    return out


def stock_features(closes: pd.DataFrame, raw: pd.DataFrame, volumes: pd.DataFrame) -> dict[str, pd.DataFrame]:
    ret = closes.pct_change(fill_method=None)
    raw_ret = raw.pct_change(fill_method=None)
    jumps = (raw_ret.gt(0.5) | raw_ret.lt(-0.6)).astype(float)
    present = closes.notna().astype(float)
    return {
        "complete253": present.rolling(253, min_periods=253).sum().eq(253),
        "complete757": present.rolling(757, min_periods=757).sum().eq(757),
        "jump253": jumps.rolling(253, min_periods=253).sum().gt(0),
        "mom12_1": closes.shift(21) / closes.shift(252) - 1,
        "vol252": ret.rolling(252, min_periods=252).std() * math.sqrt(252),
        "high52": closes / closes.rolling(252, min_periods=252).max(),
        "adv20": (raw * volumes).rolling(20, min_periods=20).mean(),
    }


def eligible_at(features, closes, members: set[str], p: int, *, need757=False) -> list[str]:
    columns = [s for s in sorted(members) if s in closes.columns]
    if not columns:
        return []
    ok = (features["complete253"].iloc[p][columns] & ~features["jump253"].iloc[p][columns]
          & closes.iloc[p][columns].notna())
    if need757:
        ok &= features["complete757"].iloc[p][columns]
    return list(ok[ok].index)


def residual_momentum(closes: pd.DataFrame, spy: pd.Series, p: int, symbols: list[str]) -> pd.Series:
    """Blitz-Huij-Martens: 36 monthly (21-session) returns regressed on SPY; months t-12..t-2 residuals."""
    idx = [p - 21 * k for k in range(37)]
    if idx[-1] < 0 or not symbols:
        return pd.Series(dtype=float)
    c = closes.iloc[idx][symbols].to_numpy(dtype=float)
    r = c[:-1] / c[1:] - 1                      # row k: return over (p-21(k+1), p-21k]
    s = spy.iloc[idx].to_numpy(dtype=float)
    rs = s[:-1] / s[1:] - 1
    design = np.column_stack([np.ones_like(rs), rs])
    finite = np.isfinite(r).all(axis=0)
    score = np.full(len(symbols), np.nan)
    if finite.any() and np.isfinite(rs).all():
        coef, *_ = np.linalg.lstsq(design, r[:, finite], rcond=None)
        resid = r[:, finite] - design @ coef
        window = resid[1:12]
        spread = window.std(axis=0, ddof=1)
        score[finite] = np.where(spread > 0, window.sum(axis=0) / np.where(spread > 0, spread, 1), np.nan)
    return pd.Series(score, index=symbols)


def rule_scores(name, features, closes, spy, p, symbols) -> pd.Series:
    if name == "S1":
        return -features["vol252"].iloc[p][symbols]
    if name == "S2":
        return features["mom12_1"].iloc[p][symbols]
    if name == "S3":
        low_vol = (-features["vol252"].iloc[p][symbols]).rank(pct=True)
        mom = features["mom12_1"].iloc[p][symbols].rank(pct=True)
        return (low_vol + mom) / 2
    if name == "S4":
        return residual_momentum(closes, spy, p, symbols)
    if name == "S5":
        return features["high52"].iloc[p][symbols]
    raise KeyError(name)


def ranked(scores: pd.Series) -> pd.Series:
    """Highest first; ties broken by symbol so results never depend on dict order."""
    scores = scores.dropna().sort_index()
    return scores.sort_values(ascending=False, kind="stable")


def stock_rule_weights(name, features, closes, spy, members_by_date, positions,
                       count=STOCK_COUNT, buffer_rank=STOCK_BUFFER) -> dict[int, dict[str, float]]:
    out, previous = {}, []
    for p in positions:
        symbols = eligible_at(features, closes, members_by_date.get(closes.index[p], set()), p,
                              need757=(name == "S4"))
        previous = buffered_holdings(ranked(rule_scores(name, features, closes, spy, p, symbols)), previous,
                                     count=count, buffer_rank=buffer_rank)
        if previous:
            out[p] = {s: 1 / count for s in previous}
    return out


def equal_weight_universe(features, closes, members_by_date, positions) -> dict[int, dict[str, float]]:
    out = {}
    for p in positions:
        symbols = eligible_at(features, closes, members_by_date.get(closes.index[p], set()), p)
        if symbols:
            out[p] = {s: 1 / len(symbols) for s in symbols}
    return out


def delisting_exits(closes: pd.DataFrame, opens: pd.DataFrame, execution_positions: list[int],
                    stale_sessions: int = 1) -> tuple[pd.DataFrame, list[dict]]:
    """Causal exit for vanished stocks: a stock with no close at the signal close (but an earlier one) and no
    next open is sold at that next rebalance open at its last close (cash-merger approximation, no
    haircut). A stock whose history ends is therefore sold at the first rebalance after its last close."""
    opens = opens.copy()
    recent = closes.notna().astype(float).rolling(stale_sessions, min_periods=1).sum()
    last_close = closes.ffill()
    events = []
    for e in execution_positions:
        p = e - 1
        if p < 0:
            continue
        gone = recent.iloc[p].eq(0) & last_close.iloc[p].notna() & opens.iloc[e].isna()
        for symbol in gone[gone].index:
            opens.iat[e, opens.columns.get_loc(symbol)] = last_close.iat[p, closes.columns.get_loc(symbol)]
            events.append({"execution_date": str(closes.index[e].date()), "symbol": symbol,
                           "last_close_date": str(closes[symbol].iloc[:p + 1].last_valid_index().date()),
                           "exit_price": float(last_close.iat[p, closes.columns.get_loc(symbol)])})
    return opens, events


# --------------------------------------------------------------------------- LightGBM ranker


def purged_kfold(start_pos, end_pos, n_folds: int = CV_FOLDS, embargo: int = EMBARGO):
    """López de Prado purged k-fold with embargo on label intervals [start_pos, end_pos] (session indices).

    Folds are contiguous blocks of unique sample start positions. A training sample is dropped when its
    label interval overlaps the test block's span (purge) or it starts within ``embargo`` sessions after
    the span ends (embargo)."""
    starts, ends = np.asarray(start_pos), np.asarray(end_pos)
    if np.any(ends < starts):
        raise ValueError("label intervals must end on/after they start")
    for block in np.array_split(np.unique(starts), n_folds):
        if len(block) == 0:
            continue
        test = np.isin(starts, block)
        t0, t1 = starts[test].min(), ends[test].max()
        overlap = (starts <= t1) & (ends >= t0)
        embargoed = (starts > t1) & (starts <= t1 + embargo)
        yield np.flatnonzero(~test & ~overlap & ~embargoed), np.flatnonzero(test)


def walk_forward_mask(label_end_pos, label_ok, fit_pos: int, embargo: int = EMBARGO) -> np.ndarray:
    """Training rows for a fit at signal position ``fit_pos``: labels fully realized ``embargo`` sessions
    before the fit (purge + embargo), so no training label overlaps the prediction period."""
    return np.asarray(label_ok) & (np.asarray(label_end_pos) <= fit_pos - embargo)


def ml_samples(closes, raw, volumes, spy, opens, features, members_by_date, positions_all: list[int],
               first_signal: pd.Timestamp) -> pd.DataFrame:
    """One row per (month-end signal, eligible member): ranked features at the signal close, and the label
    (next open -> following rebalance open total return) with the session index where it is realized."""
    ret = closes.pct_change(fill_method=None)
    spy_ret = spy.pct_change(fill_method=None)
    dollar = raw * volumes
    positions = [p for p in positions_all if closes.index[p] >= first_signal and p + 1 < len(closes)]
    rows = []
    for p in positions:
        symbols = eligible_at(features, closes, members_by_date.get(closes.index[p], set()), p)
        rows.extend((p, s) for s in symbols)
    index = pd.MultiIndex.from_tuples(rows, names=["position", "symbol"])
    frame = pd.DataFrame(index=index)
    pos_index = index.get_level_values(0).to_numpy()
    sym_codes = closes.columns.get_indexer(index.get_level_values(1))

    def take(name, matrix):
        frame[name] = matrix.to_numpy(dtype=float)[pos_index, sym_codes]

    take("r1", closes / closes.shift(21) - 1)
    take("r3", closes / closes.shift(63) - 1)
    take("r6", closes / closes.shift(126) - 1)
    take("mom12_1", features["mom12_1"])
    take("vol21", ret.rolling(21, min_periods=21).std())
    take("vol63", ret.rolling(63, min_periods=63).std())
    take("vol252", features["vol252"])
    mean_r = ret.rolling(252, min_periods=252).mean()
    mean_s = spy_ret.rolling(252, min_periods=252).mean()
    cov = ret.mul(spy_ret, axis=0).rolling(252, min_periods=252).mean() - mean_r.mul(mean_s, axis=0)
    take("beta252", cov.div(spy_ret.rolling(252, min_periods=252).var(ddof=0), axis=0))
    take("high52", features["high52"])
    take("max21", ret.rolling(21, min_periods=21).max())
    adv63 = dollar.rolling(63, min_periods=63).mean()
    take("log_adv63", np.log(adv63.where(adv63 > 0)))
    take("amihud63", (ret.abs() / dollar.where(dollar > 0)).rolling(63, min_periods=63).mean())
    # Labels: realized at the next rebalance open (or the last close if the stock vanished first).
    month_ends = monthly_signal_dates(closes.index)
    next_signal = {a: b for a, b in zip(month_ends, month_ends[1:])}
    entry_pos = pos_index + 1
    exit_pos = np.array([next_signal.get(p, len(closes) - 1) + 1 for p in pos_index])
    realized = exit_pos < len(closes)
    exit_pos = np.where(realized, exit_pos, len(closes) - 1)
    open_m = opens.to_numpy(dtype=float)
    last_close = closes.ffill().to_numpy(dtype=float)
    entry = open_m[entry_pos, sym_codes]
    exit_open = open_m[exit_pos, sym_codes]
    exit_price = np.where(np.isfinite(exit_open), exit_open, last_close[exit_pos - 1, sym_codes])
    frame["label_return"] = np.where(realized & np.isfinite(entry) & (entry > 0), exit_price / entry - 1, np.nan)
    frame["label_end_pos"] = np.where(realized, exit_pos, np.iinfo(np.int64).max)
    ranked_features = frame[ML_FEATURES].groupby(level="position").rank(pct=True)
    frame[ML_FEATURES] = ranked_features
    frame["label_rank"] = frame.groupby(level="position")["label_return"].rank(pct=True)
    return frame


def fit_predict(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    import lightgbm as lgb  # optional research dependency

    dataset = lgb.Dataset(train[ML_FEATURES].to_numpy(), label=train["label_rank"].to_numpy(),
                          params={"verbose": -1})
    model = lgb.train(LGBM_NATIVE, dataset, num_boost_round=LGBM_ROUNDS)
    return model.predict(test[ML_FEATURES].to_numpy())


def walk_forward_predictions(samples: pd.DataFrame, calendar: pd.DatetimeIndex, first_fit: pd.Timestamp
                             ) -> tuple[pd.Series, list[dict]]:
    """Refit every December signal (expanding window, purged + embargoed); predict until the next refit."""
    positions = np.unique(samples.index.get_level_values("position"))
    fits = [p for p in positions if calendar[p].month == 12 and calendar[p] >= first_fit]
    preds = pd.Series(np.nan, index=samples.index)
    label_ok = samples["label_rank"].notna().to_numpy()
    end_pos = samples["label_end_pos"].to_numpy()
    sample_pos = samples.index.get_level_values("position").to_numpy()
    log = []
    for i, fit in enumerate(fits):
        stop = fits[i + 1] if i + 1 < len(fits) else np.iinfo(np.int64).max
        train_mask = walk_forward_mask(end_pos, label_ok, fit)
        test_mask = (sample_pos >= fit) & (sample_pos < stop)
        if not test_mask.any():
            continue
        if train_mask.sum() < 1000:
            raise ValueError(f"Too few training samples for the {calendar[fit].date()} fit")
        preds.iloc[np.flatnonzero(test_mask)] = fit_predict(samples[train_mask], samples[test_mask])
        log.append({"fit_signal_date": str(calendar[fit].date()), "train_rows": int(train_mask.sum()),
                    "last_train_label_end": str(calendar[int(end_pos[train_mask].max())].date()),
                    "first_signal_predicted": str(calendar[int(sample_pos[test_mask].min())].date()),
                    "last_signal_predicted": str(calendar[int(sample_pos[test_mask].max())].date())})
    return preds, log


def information_coefficients(samples: pd.DataFrame, preds: pd.Series, calendar) -> pd.DataFrame:
    rows = []
    frame = samples[["label_return"]].assign(pred=preds).dropna()
    for position, group in frame.groupby(level="position"):
        if len(group) < 20:
            continue
        decile = np.minimum((group["pred"].rank(pct=True, method="first") * 10).apply(math.ceil), 10)
        rows.append({"signal_date": calendar[position], "execution_date": calendar[position + 1],
                     "names": len(group), "ic": group["pred"].corr(group["label_return"], method="spearman"),
                     "top_decile_return": group["label_return"][decile == 10].mean(),
                     "bottom_decile_return": group["label_return"][decile == 1].mean()})
    out = pd.DataFrame(rows)
    if not out.empty:
        out["decile_spread"] = out["top_decile_return"] - out["bottom_decile_return"]
    return out


def purged_cv_ic(samples: pd.DataFrame, calendar, train_start: pd.Timestamp, train_end: pd.Timestamp) -> dict:
    """Diagnostic 5-fold purged/embargoed CV on train-window samples (signal on/after ``train_start``,
    label realized by ``train_end``)."""
    end_pos = samples["label_end_pos"].to_numpy()
    realized = end_pos < len(calendar)
    end_dates = calendar[np.where(realized, end_pos, 0)]
    signal_dates = calendar[samples.index.get_level_values("position").to_numpy()]
    in_train = (samples["label_rank"].notna().to_numpy() & realized & (end_dates <= train_end)
                & (signal_dates >= train_start))
    data = samples[in_train]
    starts = data.index.get_level_values("position").to_numpy()
    folds = []
    for train_idx, test_idx in purged_kfold(starts, data["label_end_pos"].to_numpy()):
        preds = pd.Series(fit_predict(data.iloc[train_idx], data.iloc[test_idx]), index=data.index[test_idx])
        ic = information_coefficients(data.iloc[test_idx], preds, calendar)
        folds.append({"test_first_signal": str(calendar[starts[test_idx].min()].date()),
                      "test_last_signal": str(calendar[starts[test_idx].max()].date()),
                      "train_rows": len(train_idx), "test_rows": len(test_idx),
                      "mean_ic": float(ic["ic"].mean()), "mean_decile_spread": float(ic["decile_spread"].mean())})
    return {"folds": folds, "mean_ic": float(np.mean([f["mean_ic"] for f in folds])),
            "embargo_sessions": EMBARGO, "n_folds": CV_FOLDS}


def ml_weights(samples, preds, positions, count=ML_COUNT, buffer_rank=ML_BUFFER) -> dict[int, dict[str, float]]:
    out, previous = {}, []
    by_position = preds.dropna().groupby(level="position")
    available = set(by_position.groups)
    for p in positions:
        if p not in available:
            continue
        scores = by_position.get_group(p).droplevel("position")
        previous = buffered_holdings(ranked(scores), previous, count=count, buffer_rank=buffer_rank)
        if previous:
            out[p] = {s: 1 / count for s in previous}
    return out


# --------------------------------------------------------------------------- accounts


def run_account(closes, opens, targets, costs, start) -> tuple[pd.DataFrame, list[dict]]:
    daily, trades = simulate(closes, opens, targets, costs, start)
    frame = pd.DataFrame(daily)
    frame.index = pd.to_datetime(frame["date"])
    # One-way turnover: max(buys, sells) per rebalance over the prior close's equity (shared helper's
    # ``turnover`` is two-sided |buys| + |sells|).
    fills = pd.DataFrame([t for t in trades if t.get("action") in ("BUY", "SELL")])
    one_way = pd.Series(0.0, index=frame.index)
    if not fills.empty:
        sums = fills.pivot_table(index="date", columns="action", values="notional", aggfunc="sum").fillna(0.0)
        sums.index = pd.to_datetime(sums.index)
        prior_equity = frame["equity"].shift(1).fillna(100_000.0)
        one_way.loc[sums.index] = sums.max(axis=1) / prior_equity.loc[sums.index]
    frame["one_way_turnover"] = one_way
    return frame, trades


def blend(core: str, core_weight: float, sleeve: dict[int, dict[str, float]]) -> dict[int, dict[str, float]]:
    out = {}
    for p, weights in sleeve.items():
        merged = {core: core_weight}
        for symbol, weight in weights.items():
            merged[symbol] = merged.get(symbol, 0.0) + weight * (1 - core_weight)
        out[p] = merged
    return out


@dataclass
class Run:
    accounts: dict[str, tuple[pd.DataFrame, list[dict]]]
    ml: dict
    coverage: list[dict]
    delisting_events: list[dict]
    choices: dict


def run_all(inputs: Inputs, choices: dict | None = None, *, etf_start=None, stock_start=None,
            first_fit=pd.Timestamp("2009-12-01"), cv_train_end=None, dev_validation=None) -> Run:
    """Every account, each run exactly once. ``choices`` (C1/C2 sleeves) come from the dev stage; when
    absent they are selected here by validation excess Sharpe (dev stage only)."""
    etf_start = pd.Timestamp(etf_start or WINDOWS["etf"]["train"][0])
    stock_start = pd.Timestamp(stock_start or WINDOWS["stock"]["train"][0])
    cv_train_end = pd.Timestamp(cv_train_end or WINDOWS["stock"]["train"][1])
    dev_validation = dev_validation or WINDOWS["stock"]["validation"]
    accounts: dict[str, tuple[pd.DataFrame, list[dict]]] = {}
    ec, eo = inputs.etf_closes, inputs.etf_opens
    etf_costs = pd.DataFrame(ETF_COST, index=ec.index, columns=ec.columns)
    etf_positions = signal_positions(ec.index, etf_start)
    etf_w = etf_weights(ec, etf_positions)
    spy_start = ec.index.searchsorted(etf_start)
    accounts["SPY"] = run_account(ec, eo, {spy_start: {"signal_date": ec.index[spy_start - 1],
                                                       "weights": {"SPY": 1.0}}}, etf_costs, etf_start)
    for name, weights in etf_w.items():
        accounts[name] = run_account(ec, eo, to_targets(ec.index, weights), etf_costs, etf_start)
        print(f"  {name}: equity {accounts[name][0]['equity'].iloc[-1]:,.0f}", flush=True)

    sc, raw, vol = inputs.stock_closes, inputs.stock_raw, inputs.stock_volumes
    features = stock_features(sc, raw, vol)
    month_ends = monthly_signal_dates(sc.index)
    stock_positions = signal_positions(sc.index, stock_start)
    so = inputs.stock_opens.where(sc.notna())  # never fill where the close is missing
    so, delisted = delisting_exits(sc, so, [p + 1 for p in month_ends if p + 1 < len(sc)])
    stock_costs = cost_matrix(features["adv20"]).fillna(0.005)
    stock_costs["SPY"] = ETF_COST
    spy = sc["SPY"]
    members = {day: set(m) for day, m in inputs.members.items()}
    stock_w: dict[str, dict[int, dict[str, float]]] = {}
    for name in ("S1", "S2", "S3", "S4", "S5"):
        stock_w[name] = stock_rule_weights(name, features, sc, spy, members, stock_positions)
    stock_w["EW_PIT"] = equal_weight_universe(features, sc, members, stock_positions)

    started = time.monotonic()
    samples = ml_samples(sc, raw, vol, spy, so, features, members, month_ends, sc.index[0])
    preds, fit_log = walk_forward_predictions(samples, sc.index, first_fit)
    cv = purged_cv_ic(samples, sc.index, stock_start, cv_train_end)
    ic = information_coefficients(samples, preds, sc.index)
    stock_w["M1"] = ml_weights(samples, preds, stock_positions)
    ml = {"fits": fit_log, "purged_cv": cv, "monthly_ic": ic, "samples": int(len(samples)),
          "labelled_samples": int(samples["label_rank"].notna().sum()), "seconds": round(time.monotonic() - started, 1)}

    for name, weights in stock_w.items():
        accounts[name] = run_account(sc, so, to_targets(sc.index, weights), stock_costs, stock_start)
        print(f"  {name}: equity {accounts[name][0]['equity'].iloc[-1]:,.0f}", flush=True)

    if choices is None:
        rf = inputs.rf
        spy_returns = accounts["SPY"][0]["daily_return"]

        def validation_sharpe(name):
            return window_metrics(accounts[name][0], spy_returns, rf, *dev_validation)["sharpe"]

        choices = {"C1_satellite": max(("S1", "S2", "S3", "S4", "S5", "M1"), key=validation_sharpe),
                   "C2_sleeve": max(("E1", "E2", "E3", "E4", "E5", "E6"), key=validation_sharpe)}
    accounts["C1"] = run_account(sc, so, to_targets(sc.index, blend("SPY", 0.7, stock_w[choices["C1_satellite"]])),
                                 stock_costs, stock_start)
    accounts["C2"] = run_account(ec, eo, to_targets(ec.index, blend("SPY", 0.5, etf_w[choices["C2_sleeve"]])),
                                 etf_costs, etf_start)

    coverage = []
    available = set(sc.columns)
    for p in stock_positions:
        day = sc.index[p]
        resolved = members.get(day, set())
        with_data = {s for s in resolved if s in available and pd.notna(sc.at[day, s])}
        coverage.append({"signal_date": str(day.date()), "pit_members": inputs.member_counts.get(day, 0),
                         "resolved_symbols": len(resolved), "with_price_data": len(with_data),
                         "eligible": len(eligible_at(features, sc, resolved, p)),
                         "coverage_percent": round(100 * len(with_data) / max(inputs.member_counts.get(day, 1), 1), 2)})
    held_exits = []
    exit_keys = {(e["execution_date"], e["symbol"]): e for e in delisted}
    for name in ("S1", "S2", "S3", "S4", "S5", "M1", "C1", "EW_PIT"):
        for trade in accounts[name][1]:
            key = (trade.get("date"), trade.get("symbol"))
            if trade.get("action") == "SELL" and key in exit_keys:
                held_exits.append({"account": name, **exit_keys[key], "notional": trade["notional"]})
    return Run(accounts, ml, coverage, held_exits, choices)


# --------------------------------------------------------------------------- metrics


def window_metrics(daily: pd.DataFrame, spy_returns: pd.Series, rf: pd.Series, start, end,
                   trials: int = TRIALS, sharpe_std: float | None = None) -> dict:
    window = daily.loc[pd.Timestamp(start):pd.Timestamp(end)]
    if window.empty:
        return {}
    r = window["daily_return"].astype(float)
    excess = r - rf.reindex(r.index).fillna(0.0)
    years = len(r) / 252
    growth = float((1 + r).prod())
    path = (1 + r).cumprod()
    drawdown = float((path / path.cummax().clip(lower=1.0) - 1).min())
    sd = float(excess.std(ddof=1))
    downside = float(np.sqrt(np.mean(np.minimum(excess, 0) ** 2)))
    active = r - spy_returns.reindex(r.index)
    active_sd = float(active.std(ddof=1))
    prior_equity = window["equity"].iloc[0] / (1 + r.iloc[0])
    cagr = growth ** (1 / years) - 1 if growth > 0 else -1.0
    dsr = deflated_sharpe_ratio(excess.to_numpy(), trials, sharpe_std) if sharpe_std is not None else None
    return {
        "start": str(window.index[0].date()), "end": str(window.index[-1].date()), "sessions": len(r),
        "total_return": growth - 1, "cagr": cagr, "volatility": float(r.std(ddof=1) * math.sqrt(252)),
        "sharpe": float(excess.mean() / sd * math.sqrt(252)) if sd > 0 else float("nan"),
        "daily_sharpe": float(excess.mean() / sd) if sd > 0 else float("nan"),
        "sortino": float(excess.mean() / downside * math.sqrt(252)) if downside > 0 else float("nan"),
        "max_drawdown": drawdown, "calmar": cagr / abs(drawdown) if drawdown < 0 else float("nan"),
        "turnover_per_year": float(window["one_way_turnover"].sum() / years),
        "two_sided_turnover_per_year": float(window["turnover"].sum() / years),
        "costs_dollars": float(window["fee"].sum()),
        "cost_drag_per_year": float((window["fee"] / window["equity"].shift(1).fillna(prior_equity)).sum() / years),
        "avg_gross_exposure": float(window["gross_exposure_percent"].mean() / 100),
        "information_ratio": float(active.mean() / active_sd * math.sqrt(252)) if active_sd > 0 else float("nan"),
        "dsr": None if dsr is None else dsr["deflated_sharpe_probability"],
    }


def all_metrics(run: Run, rf: pd.Series, windows: tuple[str, ...]) -> pd.DataFrame:
    spy_returns = run.accounts["SPY"][0]["daily_return"]
    rows = []
    for window in windows:
        base = {}
        for name in [*VARIANTS, *BENCHMARKS]:
            family = (VARIANTS.get(name) or BENCHMARKS[name])[0]
            base[name] = window_metrics(run.accounts[name][0], spy_returns, rf, *WINDOWS[family][window])
        empirical = float(np.nanstd([base[n]["daily_sharpe"] for n in VARIANTS], ddof=1))
        dispersion = max(empirical, PRIOR_SHARPE_STD)
        for name in [*VARIANTS, *BENCHMARKS]:
            family = (VARIANTS.get(name) or BENCHMARKS[name])[0]
            metrics = window_metrics(run.accounts[name][0], spy_returns, rf, *WINDOWS[family][window],
                                     trials=TRIALS, sharpe_std=dispersion)
            if name in BENCHMARKS:
                metrics["dsr"] = None
            label = (VARIANTS.get(name) or BENCHMARKS[name])[1]
            rows.append({"window": window, "variant": name, "family": family, "description": label,
                         "kind": "trial" if name in VARIANTS else "benchmark",
                         "trial_sharpe_std_daily": dispersion, "empirical_sharpe_std_daily": empirical, **metrics})
    return pd.DataFrame(rows)


def equity_table(run: Run) -> pd.DataFrame:
    return pd.DataFrame({name: frame["equity"] for name, (frame, _) in run.accounts.items()})


def evaluate_success(results: pd.DataFrame, finalists: list[str]) -> list[dict]:
    hold = results[results["window"] == "holdout"].set_index("variant")
    spy = hold.loc["SPY"]
    out = []
    for name in VARIANTS:
        row = hold.loc[name]
        beat = row["total_return"] > spy["total_return"]
        match_lower_dd = (row["cagr"] >= spy["cagr"] - SUCCESS["cagr_tolerance_pp"] / 100
                          and row["max_drawdown"] >= SUCCESS["drawdown_ratio"] * spy["max_drawdown"])
        dsr_ok = row["dsr"] is not None and row["dsr"] > SUCCESS["dsr"]
        out.append({"variant": name, "finalist": name in finalists, "beats_spy_total_return": bool(beat),
                    "matches_spy_with_lower_drawdown": bool(match_lower_dd), "dsr_above_0_9": bool(dsr_ok),
                    "passes": bool(name in finalists and (beat or match_lower_dd) and dsr_ok)})
    return out


# --------------------------------------------------------------------------- outputs


def _json_safe(value):
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (np.floating, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    return value


def write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(_json_safe(payload), indent=2, sort_keys=False) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ml_window_summary(ic: pd.DataFrame) -> list[dict]:
    rows = []
    if ic.empty:
        return rows
    for window, (start, end) in WINDOWS["stock"].items():
        part = ic[(ic["execution_date"] >= pd.Timestamp(start)) & (ic["execution_date"] <= pd.Timestamp(end))]
        if part.empty:
            continue
        sd = part["ic"].std(ddof=1)
        spread_sd = part["decile_spread"].std(ddof=1)
        rows.append({"window": window, "months": len(part), "mean_ic": part["ic"].mean(),
                     "ic_t_stat": part["ic"].mean() / sd * math.sqrt(len(part)) if sd > 0 else float("nan"),
                     "share_positive_ic": (part["ic"] > 0).mean(),
                     "mean_monthly_decile_spread": part["decile_spread"].mean(),
                     "decile_spread_t_stat": (part["decile_spread"].mean() / spread_sd * math.sqrt(len(part))
                                              if spread_sd > 0 else float("nan"))})
    return rows


def preflight() -> None:
    """Fail before downloading anything if the ML dependency is missing (pip install -e .[research])."""
    import lightgbm  # noqa: F401


def stage_dev() -> None:
    if FINALISTS.exists():
        raise SystemExit(f"{FINALISTS.name} already exists: the dev stage was run once; not re-running it.")
    preflight()
    started = time.monotonic()
    inputs = load_inputs("dev")
    if inputs.etf_closes.index[-1] > DEV_END or inputs.stock_closes.index[-1] > DEV_END:
        raise RuntimeError("Dev inputs extend past the holdout boundary.")
    run = run_all(inputs)
    results = all_metrics(run, inputs.rf, ("train", "validation"))
    validation = results[(results["window"] == "validation") & (results["kind"] == "trial")]
    finalists = list(validation.sort_values("sharpe", ascending=False, kind="stable")["variant"]
                     .head(SUCCESS["finalists"]))
    results.to_csv(OUTPUT / "dev_results.csv", index=False, float_format="%.6g")
    with gzip.open(DEV_EQUITY, "wt", encoding="utf-8", newline="") as fh:
        equity_table(run).to_csv(fh, float_format="%.17g")
    write_json(FINALISTS, {
        "created_utc": datetime.now(UTC).isoformat(), "preregistration_sha256": sha256_file(PREREG),
        "rule": "top 3 validation (2017-2022) excess Sharpe among the 14 trials", "finalists": finalists,
        "choices": run.choices, "dev_equity_sha256": sha256_file(DEV_EQUITY),
        "validation_sharpe": dict(zip(validation["variant"], validation["sharpe"])),
        "inputs": inputs.meta, "ml_fits": run.ml["fits"], "runtime_seconds": round(time.monotonic() - started, 1),
    })
    print(f"Dev stage done: finalists {finalists}, choices {run.choices}")


def stage_holdout() -> None:
    if not FINALISTS.exists():
        raise SystemExit("Run the dev stage first; finalists must be fixed before the holdout.")
    if HOLDOUT_RESULTS.exists():
        raise SystemExit(f"{HOLDOUT_RESULTS.name} already exists: the holdout is evaluated only once.")
    started = time.monotonic()
    fixed = json.loads(FINALISTS.read_text(encoding="utf-8"))
    if fixed["preregistration_sha256"] != sha256_file(PREREG):
        raise SystemExit("PREREGISTRATION.md changed after the dev stage; refusing.")
    if fixed["dev_equity_sha256"] != sha256_file(DEV_EQUITY):
        raise SystemExit("dev_equity.csv.gz changed after the dev stage; refusing.")
    preflight()
    inputs = load_inputs("holdout")
    run = run_all(inputs, choices=fixed["choices"])
    dev_equity = pd.read_csv(DEV_EQUITY, index_col=0, parse_dates=True)
    full_equity = equity_table(run)
    common = dev_equity.index.intersection(full_equity.index)
    diff = (full_equity.loc[common, dev_equity.columns] / dev_equity.loc[common] - 1).abs()
    max_diff = float(np.nanmax(diff.to_numpy()))
    lookahead = {"dates_compared": len(common), "accounts_compared": len(dev_equity.columns),
                 "max_relative_equity_difference": max_diff, "identical_within_1e-9": max_diff <= 1e-9}
    if not lookahead["identical_within_1e-9"]:
        write_json(OUTPUT / "holdout_lookahead_failure.json", lookahead)
        raise SystemExit(f"Look-ahead check FAILED before any holdout result was written: {lookahead}")
    results = all_metrics(run, inputs.rf, ("train", "validation", "holdout", "full"))
    success = evaluate_success(results, fixed["finalists"])
    ml_summary = ml_window_summary(run.ml["monthly_ic"])
    run.ml["monthly_ic"].to_csv(OUTPUT / "ml_monthly_ic.csv", index=False, float_format="%.6g")
    pd.DataFrame(ml_summary).to_csv(OUTPUT / "ml_ic_summary.csv", index=False, float_format="%.6g")
    pd.DataFrame(run.coverage).to_csv(OUTPUT / "pit_coverage.csv", index=False)
    pd.DataFrame(run.delisting_events or [{"account": ""}]).to_csv(OUTPUT / "delisting_exits.csv", index=False)
    with gzip.open(OUTPUT / "daily_equity.csv.gz", "wt", encoding="utf-8", newline="") as fh:
        full_equity.to_csv(fh, float_format="%.10g")
    write_json(OUTPUT / "summary.json", {
        "created_utc": datetime.now(UTC).isoformat(), "preregistration_sha256": fixed["preregistration_sha256"],
        "trials": {"prior": PRIOR_TRIALS, "new": len(VARIANTS), "total_for_dsr": TRIALS,
                   "not_run_not_counted": ["gross profitability", "quality", "momentum+quality", "PEAD"]},
        "finalists": fixed["finalists"], "choices": fixed["choices"], "success": success,
        "any_pass": any(s["passes"] for s in success), "lookahead_check": lookahead,
        "ml": {"purged_cv": run.ml["purged_cv"], "window_ic": ml_summary, "fits": run.ml["fits"],
               "samples": run.ml["samples"], "labelled_samples": run.ml["labelled_samples"]},
        "coverage_mean_percent": float(np.mean([c["coverage_percent"] for c in run.coverage])),
        "coverage_min_percent": float(np.min([c["coverage_percent"] for c in run.coverage])),
        "delisting_exits_while_held": len(run.delisting_events), "inputs": inputs.meta,
        "runtime_seconds": round(time.monotonic() - started, 1),
    })
    write_charts(full_equity, results, fixed["finalists"], run.ml["monthly_ic"])
    temporary = HOLDOUT_RESULTS.with_suffix(".tmp")
    results.to_csv(temporary, index=False, float_format="%.6g")
    temporary.replace(HOLDOUT_RESULTS)  # written last: the completion marker for the single holdout run
    print(f"Holdout done. Pass: {[s['variant'] for s in success if s['passes']]}; look-ahead check {lookahead}")


# --------------------------------------------------------------------------- charts (static HTML + inline SVG)

PALETTE = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b", "#e377c2", "#17becf",
           "#bcbd22", "#7f7f7f", "#393b79", "#637939", "#8c6d31", "#843c39", "#7b4173"]


def svg_lines(series: dict[str, pd.Series], title: str, *, log=False, bold=(), width=960, height=400,
              percent=False) -> str:
    series = {k: v.dropna() for k, v in series.items() if not v.dropna().empty}
    if not series:
        return ""
    left, right, top, bottom = 60, 190, 30, 30
    x0 = min(s.index[0] for s in series.values()).value
    x1 = max(s.index[-1] for s in series.values()).value
    values = pd.concat(series.values())
    lo, hi = float(values.min()), float(values.max())
    tf = (lambda v: math.log(v)) if log else (lambda v: v)
    ylo, yhi = tf(lo), tf(hi)
    if yhi == ylo:
        yhi = ylo + 1

    def px(t):
        return left + (t - x0) / max(x1 - x0, 1) * (width - left - right)

    def py(v):
        return top + (yhi - tf(v)) / (yhi - ylo) * (height - top - bottom)

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'style="background:#fff;border:1px solid #ddd">',
             f'<text x="{left}" y="18" font-size="14" font-weight="bold">{title}</text>']
    for tick in np.linspace(ylo, yhi, 5):
        value = math.exp(tick) if log else tick
        y = top + (yhi - tick) / (yhi - ylo) * (height - top - bottom)
        label = f"{value:.0%}" if percent else f"{value:.2f}"
        parts.append(f'<line x1="{left}" x2="{width - right}" y1="{y:.1f}" y2="{y:.1f}" stroke="#eee"/>'
                     f'<text x="4" y="{y + 4:.1f}" font-size="11">{label}</text>')
    for year in range(pd.Timestamp(x0).year + 1, pd.Timestamp(x1).year + 1):
        t = pd.Timestamp(f"{year}-01-01").value
        if x0 <= t <= x1:
            parts.append(f'<text x="{px(t) - 14:.1f}" y="{height - 10}" font-size="10">{year}</text>')
    for i, (name, s) in enumerate(series.items()):
        color = "#000" if name == "SPY" else PALETTE[i % len(PALETTE)]
        heavy = name == "SPY" or name in bold
        step = max(1, len(s) // 1200)
        sample = s.iloc[::step]
        points = " ".join(f"{px(t.value):.1f},{py(v):.1f}" for t, v in sample.items())
        parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="{2.2 if heavy else 1}" '
                     f'opacity="{1 if heavy else 0.55}" points="{points}"/>')
        ly = top + 14 * i
        parts.append(f'<line x1="{width - right + 10}" x2="{width - right + 30}" y1="{ly}" y2="{ly}" '
                     f'stroke="{color}" stroke-width="{2.2 if heavy else 1}"/>'
                     f'<text x="{width - right + 35}" y="{ly + 4}" font-size="11">{name}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def svg_bars(values: pd.Series, title: str, width=960, height=260) -> str:
    left, top, bottom = 60, 30, 40
    span = max(float(values.abs().max()), 1e-9)
    mid = top + (height - top - bottom) / 2
    bar = (width - left - 20) / max(len(values), 1)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'style="background:#fff;border:1px solid #ddd">',
             f'<text x="{left}" y="18" font-size="14" font-weight="bold">{title}</text>',
             f'<line x1="{left}" x2="{width - 20}" y1="{mid}" y2="{mid}" stroke="#999"/>',
             f'<text x="4" y="{top + 4}" font-size="11">{span:.3f}</text>'
             f'<text x="4" y="{height - bottom + 4}" font-size="11">{-span:.3f}</text>']
    for i, (label, value) in enumerate(values.items()):
        h = value / span * (height - top - bottom) / 2
        x = left + i * bar
        y = mid - max(h, 0)
        parts.append(f'<rect x="{x + 1:.1f}" y="{y:.1f}" width="{bar - 2:.1f}" height="{abs(h):.1f}" '
                     f'fill="{"#2ca02c" if value >= 0 else "#d62728"}"/>'
                     f'<text x="{x + 2:.1f}" y="{height - 10}" font-size="10">{label}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def _growth(equity: pd.Series, start, end) -> pd.Series:
    part = equity.loc[pd.Timestamp(start):pd.Timestamp(end)].dropna()
    return part / part.iloc[0] if not part.empty else part


def write_charts(equity: pd.DataFrame, results: pd.DataFrame, finalists: list[str], ic: pd.DataFrame) -> None:
    hs, he = WINDOWS["etf"]["holdout"]
    holdout = {name: _growth(equity[name], hs, he) for name in ["SPY", *VARIANTS, "EW_PIT"]}
    drawdown = {name: s / s.cummax() - 1 for name, s in holdout.items() if name in ("SPY", *finalists)}
    etf = {name: _growth(equity[name], *WINDOWS["etf"]["full"]) for name in ["SPY", "E1", "E2", "E3", "E4", "E5",
                                                                           "E6", "C2"]}
    stock = {name: _growth(equity[name], *WINDOWS["stock"]["full"]) for name in ["SPY", "S1", "S2", "S3", "S4",
                                                                               "S5", "M1", "C1", "EW_PIT"]}
    yearly_ic = (ic.assign(year=pd.to_datetime(ic["execution_date"]).dt.year).groupby("year")["ic"].mean()
                 if not ic.empty else pd.Series(dtype=float))
    table = results[results["window"] == "holdout"][
        ["variant", "description", "total_return", "cagr", "sharpe", "sortino", "max_drawdown", "calmar",
         "turnover_per_year", "cost_drag_per_year", "information_ratio", "dsr"]]
    html_rows = "".join(
        "<tr>" + "".join(f"<td>{_fmt(col, row[col])}</td>" for col in table.columns) + "</tr>"
        for _, row in table.iterrows())
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>U.S. strategy research</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;max-width:1000px}}td,th{{padding:3px 8px;
border-bottom:1px solid #eee;font-size:12px;text-align:right}}td:nth-child(2){{text-align:left}}</style></head><body>
<h1>U.S. strategy research — honest results</h1>
<p>Pre-registered; finalists fixed on validation (2017–2022) before the 2023-01-03 – 2026-11-05 holdout:
<b>{", ".join(finalists)}</b>. Paper research only; costs included; SPY = total-return proxy.</p>
{svg_lines(holdout, "Holdout: growth of $1 (2023-01-03 to 2026-11-05)", bold=finalists)}
{svg_lines(drawdown, "Holdout drawdown: SPY vs finalists", bold=finalists, percent=True)}
{svg_lines(etf, "Risk-managed SPY family since 2005 (log scale, growth of $1)", log=True)}
{svg_lines(stock, "Stock / ML family since 2010, point-in-time S&P 500 (log scale)", log=True)}
{svg_bars(yearly_ic, "LightGBM walk-forward mean monthly Spearman IC by year") if not yearly_ic.empty else ""}
<h2>Holdout table</h2><table><tr>{"".join(f"<th>{c}</th>" for c in table.columns)}</tr>{html_rows}</table>
</body></html>"""
    (OUTPUT / "charts.html").write_text(page, encoding="utf-8")


def _fmt(column, value):
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "--"
    if column in ("total_return", "cagr", "max_drawdown", "cost_drag_per_year", "dsr"):
        return f"{value:.1%}" if column != "dsr" else f"{value:.2f}"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stage", choices=("dev", "holdout"), required=True)
    args = parser.parse_args(argv)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    stage_dev() if args.stage == "dev" else stage_holdout()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
