"""Pure, pandas-based signal functions ported from the frozen ``honest-test`` research.

Every function reproduces the research numerics exactly: the same rolling windows, the same
``pct_change(fill_method=None)`` returns, the same thresholds and the same *stable* sort order
(ties keep column order).  Sources:

* ``india_features`` / ``india_stock_rank`` / ``india_etf_momentum_values``  <- ``honest-test/india_momentum.py``
  and ``india_forward_paper.make_pending``.
* ``us_stock_features`` / ``us_liquid_rank`` / ``buffered_holdings`` / ``dual_weights`` / ``us_etf_momentum_values``
  <- ``honest-test/momentum_improvements.py`` and ``us_forward_paper.pending_targets``.

Inputs are wide frames (rows = ascending session dates, columns = symbols).  Nothing here performs I/O.
"""

from __future__ import annotations

import calendar as _calendar
import math
from collections.abc import Iterable, Sequence
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import Any

import numpy as np
import pandas as pd

Features = dict[str, pd.DataFrame]

ANNUALIZATION = 252
JUMP_UP = 0.5
JUMP_DOWN = -0.6
WEIGHT_QUANTUM = Decimal("1e-10")


def required_sessions(*, momentum_lookback: int = 252, lookback: int = 253, vol_sessions: int = 63,
                      adv_sessions: int = 63, sma_sessions: int = 0) -> int:
    """Minimum window (sessions) for last-row features to equal a full-history computation.

    The 253-session jump window needs one extra prior close for its first daily return.
    """
    return max(momentum_lookback + 1, lookback + 1, vol_sessions + 1, adv_sessions, sma_sessions)


def india_features(closes: pd.DataFrame, raw: pd.DataFrame, volume: pd.DataFrame, *,
                   momentum_skip: int = 21, momentum_lookback: int = 252, vol_sessions: int = 63,
                   adv_sessions: int = 63, short_sessions: int = 20, lookback: int = 253,
                   jump_up: float = JUMP_UP, jump_down: float = JUMP_DOWN) -> Features:
    """Port of ``india_momentum.features``: ``closes`` adjusted, ``raw`` unadjusted closes, ``volume`` shares."""
    jumps = raw.pct_change(fill_method=None).gt(jump_up) | raw.pct_change(fill_method=None).lt(jump_down)
    adjusted_jumps = closes.pct_change(fill_method=None).gt(jump_up) | closes.pct_change(fill_method=None).lt(
        jump_down
    )
    value = raw * volume
    return {
        "price": raw,
        "momentum": closes.shift(momentum_skip) / closes.shift(momentum_lookback) - 1,
        "vol63": closes.pct_change(fill_method=None).rolling(vol_sessions, min_periods=vol_sessions).std()
        * math.sqrt(ANNUALIZATION),
        "adv63": value.rolling(adv_sessions, min_periods=adv_sessions).mean(),
        "adv20": value.rolling(short_sessions, min_periods=short_sessions).mean(),
        "median20": value.rolling(short_sessions, min_periods=short_sessions).median(),
        "complete": closes.notna().rolling(lookback, min_periods=lookback).sum().eq(lookback),
        "jump": (jumps | adjusted_jumps).astype(float).rolling(lookback, min_periods=lookback).sum().gt(0),
        "events": jumps | adjusted_jumps,
    }


def india_stock_rank(f: Features, when: pd.Timestamp, *, min_price: float = 50.0, top_liquidity: int = 200,
                     max_annual_vol: float = 0.8) -> tuple[pd.Series, dict[str, Any]]:
    """Port of ``india_momentum.stock_rank``: liquidity top-N, quality filters, momentum ranking (descending)."""
    price, adv = f["price"].loc[when], f["adv63"].loc[when]
    candidates = adv.loc[price.ge(min_price) & adv.notna()].sort_values(ascending=False, kind="stable").head(
        top_liquidity
    )
    complete, vol = f["complete"].loc[when], f["vol63"].loc[when]
    quality = complete & vol.le(max_annual_vol) & ~f["jump"].loc[when] & f["momentum"].loc[when].notna()
    ranking = f["momentum"].loc[when, candidates.index].loc[quality.reindex(candidates.index)].sort_values(
        ascending=False, kind="stable"
    )
    stages = {
        "date": str(when.date()),
        "price_adv63": int((price.ge(min_price) & adv.notna()).sum()),
        "top_liquidity": len(candidates),
        "complete_lookback": int(complete.reindex(candidates.index).sum()),
        "volatility_pass": int((complete & vol.le(max_annual_vol)).reindex(candidates.index).sum()),
        "quality_pass": len(ranking),
    }
    return ranking, stages


def india_low_vol_rank(f: Features, when: pd.Timestamp, *, vol252: pd.Series | None = None,
                       min_price: float = 50.0, top_liquidity: int = 200,
                       max_annual_vol: float = 0.8) -> tuple[pd.Series, dict[str, Any]]:
    """Port of ``india_factors.eligible`` + ``rank`` / ``india_forward_lv_paper.lv_rank``.

    Same liquidity and data-quality filters as ``india_stock_rank`` (without the momentum requirement),
    scored by ``-vol252`` descending (lowest 252-session annualized volatility first) with ties broken by
    symbol ascending.
    """
    price, adv = f["price"].loc[when], f["adv63"].loc[when]
    candidates = adv.loc[price.ge(min_price) & adv.notna()].sort_values(ascending=False, kind="stable").head(
        top_liquidity
    )
    complete, vol63 = f["complete"].loc[when], f["vol63"].loc[when]
    quality = (complete & vol63.le(max_annual_vol) & ~f["jump"].loc[when]).reindex(candidates.index).fillna(
        False
    ).astype(bool)
    eligible = [symbol for symbol in candidates.index if bool(quality.at[symbol])]
    vol_series = f["vol252"].loc[when] if vol252 is None else vol252
    vol = vol_series.reindex(eligible).astype(float)
    vol = vol[np.isfinite(vol)]
    frame = pd.DataFrame({"score": -vol, "symbol": vol.index}, index=vol.index)
    ranking = frame.sort_values(["score", "symbol"], ascending=[False, True], kind="stable")["score"]
    stages = {
        "date": str(when.date()),
        "price_adv63": int((price.ge(min_price) & adv.notna()).sum()),
        "top_liquidity": len(candidates),
        "complete_lookback": int(complete.reindex(candidates.index).sum()),
        "volatility_pass": int((complete & vol63.le(max_annual_vol)).reindex(candidates.index).sum()),
        "quality_pass": len(eligible),
        "ranked": len(ranking),
    }
    return ranking, stages


def india_regime_off(regime_close: pd.Series, when: pd.Timestamp, *, sma_sessions: int = 200,
                     max_stale_sessions: int = 5, symbol: str = "NIFTYBEES") -> tuple[bool, dict[str, Any]]:
    """Port of ``india_momentum_v2.regime_off`` / ``india_forward_v4_paper.regime_off``.

    Risk-off when the latest split-adjusted close of ``symbol`` is strictly below the mean of the last
    ``sma_sessions`` valid closes ending at ``when``. Fails closed if there is no valid close within
    ``max_stale_sessions`` sessions of ``when`` or fewer than ``sma_sessions`` valid closes.
    """
    if sma_sessions <= 0 or max_stale_sessions <= 0:
        raise ValueError("sma_sessions and max_stale_sessions must be positive.")
    history = regime_close.loc[:when]
    if len(history) == 0 or history.iloc[-max_stale_sessions:].isna().all():
        raise ValueError(f"no {symbol} close within {max_stale_sessions} sessions of {when.date()}; "
                         "refusing to guess the regime")
    closes = history.dropna()
    if len(closes) < sma_sessions:
        raise ValueError(f"fewer than {sma_sessions} {symbol} closes before {when.date()} (got {len(closes)})")
    last_close = float(closes.iloc[-1])
    sma = float(closes.iloc[-sma_sessions:].mean())
    if not (math.isfinite(last_close) and last_close > 0 and math.isfinite(sma) and sma > 0):
        raise ValueError(f"invalid {symbol} regime values at {when.date()} (close={last_close}, sma={sma})")
    risk_off = bool(last_close < sma)
    return risk_off, {
        "symbol": symbol,
        "risk_off": risk_off,
        "close": last_close,
        "sma": sma,
        "sma_sessions": sma_sessions,
        "close_date": str(pd.Timestamp(closes.index[-1]).date()),
    }


def us_stock_features(closes: pd.DataFrame, raw_closes: pd.DataFrame, volumes: pd.DataFrame,
                      flags: pd.DataFrame | None = None, *, momentum_skip: int = 21, momentum_lookback: int = 252,
                      vol_sessions: int = 63, adv_sessions: int = 63, short_sessions: int = 20,
                      lookback: int = 253, jump_up: float = JUMP_UP, jump_down: float = JUMP_DOWN) -> Features:
    """Port of ``momentum_improvements.stock_features``.

    ``flags`` are externally audited jump flags (research: ``unresolved_price_jumps.csv``); production passes
    ``None`` (all False).  Raw-close jumps are always added, exactly as research does.
    """
    if flags is None:
        flags = pd.DataFrame(False, index=closes.index, columns=closes.columns)
    if not (closes.index.equals(raw_closes.index) and closes.columns.equals(raw_closes.columns)
            and closes.index.equals(volumes.index) and closes.columns.equals(volumes.columns)
            and closes.index.equals(flags.index) and closes.columns.equals(flags.columns)):
        raise ValueError("Stock data axes must match.")
    returns = closes.pct_change(fill_method=None)
    raw_returns = raw_closes.pct_change(fill_method=None)
    jumps = flags | raw_returns.gt(jump_up) | raw_returns.lt(jump_down)
    return {
        "close": raw_closes,
        "momentum": closes.shift(momentum_skip) / closes.shift(momentum_lookback) - 1,
        "vol63": returns.rolling(vol_sessions, min_periods=vol_sessions).std() * math.sqrt(ANNUALIZATION),
        "adv63": (raw_closes * volumes).rolling(adv_sessions, min_periods=adv_sessions).mean(),
        "adv20": (raw_closes * volumes).rolling(short_sessions, min_periods=short_sessions).mean(),
        "complete253": closes.notna().rolling(lookback, min_periods=lookback).sum().eq(lookback),
        "jump253": jumps.astype(float).rolling(lookback, min_periods=lookback).sum().gt(0),
        "flags": jumps,
    }


def us_liquid_rank(features: Features, when: pd.Timestamp, *, min_price: float = 10.0, top_liquidity: int = 500,
                   max_annual_vol: float = 0.8) -> tuple[pd.Series, dict[str, Any]]:
    """Port of ``momentum_improvements.liquid_rank``."""
    price = features["close"].loc[when]
    adv = features["adv63"].loc[when]
    candidates = adv.loc[price.ge(min_price) & adv.notna()].sort_values(ascending=False, kind="stable").head(
        top_liquidity
    )
    complete = features["complete253"].loc[when]
    vol = features["vol63"].loc[when]
    jump = features["jump253"].loc[when]
    momentum = features["momentum"].loc[when]
    valid = complete & vol.le(max_annual_vol) & vol.gt(0) & ~jump & momentum.notna()
    eligible = [symbol for symbol in candidates.index if valid.get(symbol, False)]
    ranking = momentum.loc[eligible].sort_values(ascending=False, kind="stable")
    stages = {
        "date": str(pd.Timestamp(when).date()),
        "price_adv63": int((price.ge(min_price) & adv.notna()).sum()),
        "top_liquidity": len(candidates),
        "complete_lookback": int(complete.reindex(candidates.index).sum()),
        "volatility_pass": int((complete & vol.le(max_annual_vol) & vol.gt(0)).reindex(candidates.index).sum()),
        "quality_pass": len(eligible),
    }
    return ranking, stages


def trailing_volatility(closes: pd.DataFrame, when: pd.Timestamp, vol_sessions: int = 63) -> pd.Series:
    """Annualized std of the last ``vol_sessions`` daily returns ending at ``when`` (exact two-pass, ddof=1).

    Equals the research ``rolling(63, min_periods=63).std() * sqrt(252)`` value at ``when`` up to float rounding
    (~1e-15), but - unlike pandas' online rolling algorithm - does not depend on how much earlier history is in
    the frame, so a flat (zero-variance) series is exactly 0 for every lookback window.
    """
    returns = closes.loc[:when].pct_change(fill_method=None).tail(vol_sessions)
    values = returns.to_numpy(dtype=float)
    if len(returns) < vol_sessions:
        result = np.full(values.shape[1], np.nan)
    else:
        complete = ~np.isnan(values).any(axis=0)
        result = np.full(values.shape[1], np.nan)
        if complete.any():
            result[complete] = values[:, complete].std(axis=0, ddof=1) * math.sqrt(ANNUALIZATION)
    return pd.Series(result, index=closes.columns, dtype=float)


def with_exact_volatility(features: Features, closes: pd.DataFrame, when: pd.Timestamp,
                          vol_sessions: int = 63) -> Features:
    """Copy of ``features`` whose ``vol63`` row at ``when`` is replaced by ``trailing_volatility``."""
    vol = features["vol63"].copy()
    vol.loc[when] = trailing_volatility(closes, when, vol_sessions)
    return {**features, "vol63": vol}


def buffered_holdings(ranking: pd.Series, previous: Iterable[str], count: int = 50,
                      buffer_rank: int = 100) -> list[str]:
    """Port of ``momentum_improvements.buffered_holdings``.

    Keep eligible incumbents ranked within ``buffer_rank`` (in ``previous`` order, at most ``count``), then fill
    vacancies from the best ranks.
    """
    ranked = list(ranking.index)
    allowed = set(ranked[:buffer_rank])
    retained = [symbol for symbol in previous if symbol in allowed][:count]
    for symbol in ranked:
        if len(retained) >= count:
            break
        if symbol not in retained:
            retained.append(symbol)
        if len(retained) >= count:
            break
    return retained


def dual_weights(momentum: pd.Series, defensive: str, holdings: int = 3) -> dict[str, float]:
    """Port of the research ETF dual momentum (``india_momentum.dual_weights`` / ``momentum_improvements``).

    The top ``holdings`` risk ETFs whose momentum beats the defensive ETF's momentum get ``1/holdings`` each; the
    unfilled remainder goes to the defensive ETF.  NaN momentum means ineligible.
    """
    if defensive not in momentum.index or not np.isfinite(momentum[defensive]):
        raise ValueError(f"Defensive ETF {defensive} must have valid eligible momentum.")
    ranked = momentum.drop(labels=[defensive], errors="ignore").dropna().sort_values(ascending=False, kind="stable")
    winners = ranked.loc[ranked > momentum[defensive]].head(holdings).index
    weights = dict.fromkeys(winners, 1 / holdings)
    if len(winners) < holdings:
        weights[defensive] = (holdings - len(winners)) / holdings
    return weights


def india_etf_momentum_values(f: Features, when: pd.Timestamp, symbols: Sequence[str], *,
                              min_median_value: float = 10_000_000.0) -> pd.Series:
    """Eligible ETF momentum per ``india_forward_paper.make_pending`` (NaN = ineligible).

    Eligible = complete 253-session history, 20-session median traded value >= INR 1 crore, no 253-session jump.
    """
    names = list(symbols)
    eligible = f["complete"].loc[when, names] & f["median20"].loc[when, names].ge(min_median_value)
    eligible &= ~f["jump"].loc[when, names]
    return f["momentum"].loc[when, names].where(eligible)


def us_etf_momentum_values(closes: pd.DataFrame, when: pd.Timestamp, *, momentum_skip: int = 21,
                           momentum_lookback: int = 252, lookback: int = 253) -> pd.Series:
    """Eligible ETF momentum per ``us_forward_paper.pending_targets`` (complete history only; NaN = ineligible)."""
    frame = closes.loc[:when]
    values = (frame.shift(momentum_skip) / frame.shift(momentum_lookback) - 1).loc[when]
    return values.where(frame.notna().rolling(lookback, min_periods=lookback).sum().eq(lookback).loc[when])


def last_day_of_month(day: date) -> date:
    return date(day.year, day.month, _calendar.monthrange(day.year, day.month)[1])


def month_end_signal(as_of: date, sessions: Iterable[date]) -> bool:
    """True when ``as_of`` is a session and no later session falls in the same calendar month.

    ``sessions`` must cover ``as_of`` through the last calendar day of its month (research ``month_end`` /
    ``is_month_end``: the next official session is in a different month).
    """
    days = list(sessions)
    if as_of not in days:
        return False
    return not any(day > as_of and (day.year, day.month) == (as_of.year, as_of.month) for day in days)


def month_end_sessions(sessions: Iterable[date]) -> list[date]:
    """Last session of each calendar month present in ``sessions`` (research ``monthly_signal_dates``).

    The final month is only a true month end if ``sessions`` extends to that month's last calendar day.
    """
    last: dict[tuple[int, int], date] = {}
    for day in sorted(set(sessions)):
        last[(day.year, day.month)] = day
    return [last[key] for key in sorted(last)]


def to_decimal_weight(weight: float) -> Decimal:
    """Convert a float weight to ``Decimal`` truncated (ROUND_DOWN) to 1e-10.

    Truncation guarantees that weights summing to <= 1 as floats still sum to <= 1 as Decimals
    (e.g. 3 x 1/3 -> 0.9999999999); the error per weight is < 1e-10.
    """
    if not math.isfinite(weight) or weight < 0:
        raise ValueError(f"Weight must be finite and non-negative, got {weight!r}.")
    return Decimal(str(weight)).quantize(WEIGHT_QUANTUM, rounding=ROUND_DOWN)
