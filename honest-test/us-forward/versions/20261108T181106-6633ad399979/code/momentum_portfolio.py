"""Survivorship-biased, paper-only U.S. cross-sectional momentum research."""

import argparse
import csv
import gzip
import json
import math
import statistics
import sys
import time as time_module
import urllib.error
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from paper_signals import completed_session_prices
from audit_momentum_data import adjust_verified_splits, provider_price_check, AUDIT_CACHE
from us_market_scan import (
    CACHE_ROOT,
    EXCHANGE_TZ,
    SCAN_ROOT,
    US_CLOSE,
    _decode_bars,
    _fetch_yahoo,
    _load_cache,
    _save_cache,
)


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "momentum-portfolio"
PAPER_LEDGER = OUTPUT / "paper_portfolio_ledger.csv"
TOP_FRACTION = 0.10
MAX_POSITION_WEIGHT = 0.02
PORTFOLIO_VOL_TARGET = 0.15
VOL_WINDOW = 21
ANNUAL_DAYS = 252
HISTORY_DAYS = 252
SKIP_DAYS = 21
VOL_ESTIMATE_WINDOW = 63
VOL_ESTIMATE_MINIMUM = 42
MIN_PRICE = 5.0
MIN_AVG_DOLLAR_VOLUME = 1_000_000.0
FEE_BPS_BY_ADV = (
    (100_000_000.0, 5.0),
    (25_000_000.0, 10.0),
    (5_000_000.0, 25.0),
    (0.0, 50.0),
)
COOLDOWN_SESSIONS = 21
STRATEGY_TRIALS = 3  # Two current variants plus the previously inspected permanent lock.


@dataclass
class DrawdownState:
    high_watermark: float
    scale: float = 1.0
    stopped_at: int | None = None

    def update(self, equity, session, monthly, spy_above, enabled=True):
        """Close-only risk decision, executed at the following open."""
        if not enabled:
            self.scale = 1.0
            return False
        if self.stopped_at is not None:
            if monthly and session - self.stopped_at >= COOLDOWN_SESSIONS and spy_above:
                self.high_watermark = equity
                self.scale = 1.0
                self.stopped_at = None
                return True
            self.scale = 0.0
            return False
        self.high_watermark = max(self.high_watermark, equity)
        drawdown = equity / self.high_watermark - 1
        if drawdown <= -0.15:
            self.scale = 0.0
            self.stopped_at = session
        elif drawdown <= -0.10:
            self.scale = 0.5
        elif monthly:
            self.scale = 1.0
        return False

    @property
    def control(self):
        return "COOLDOWN_CASH" if self.stopped_at is not None else (
            "HALF_EXPOSURE" if self.scale == 0.5 else "NORMAL"
        )


def build_features(closes, volumes):
    """Create point-in-time 12-1 momentum, risk, and liquidity features."""
    if not closes.index.equals(volumes.index) or not closes.columns.equals(
        volumes.columns
    ):
        raise ValueError("Close and volume matrices must have identical axes.")
    if not closes.index.is_monotonic_increasing or closes.index.has_duplicates:
        raise ValueError("Prices must have unique, increasing session dates.")

    mark_closes = closes.ffill(limit=3)
    daily_returns = mark_closes.pct_change(fill_method=None)
    momentum = mark_closes.shift(SKIP_DAYS) / mark_closes.shift(HISTORY_DAYS) - 1
    volatility = (
        daily_returns.rolling(
            VOL_ESTIMATE_WINDOW, min_periods=VOL_ESTIMATE_MINIMUM
        ).std(ddof=1)
        * math.sqrt(ANNUAL_DAYS)
    )
    average_dollar_volume = (closes * volumes).rolling(20, min_periods=20).mean()
    return {
        "closes": closes,
        "mark_closes": mark_closes,
        "daily_returns": daily_returns,
        "momentum": momentum,
        "volatility": volatility,
        "average_dollar_volume": average_dollar_volume,
    }


def cost_rate_for_adv(average_dollar_volume):
    """Simple, disclosed spread/impact proxy: 5 to 50 basis points per side."""
    if average_dollar_volume is None or pd.isna(average_dollar_volume):
        return 0.005
    for threshold, basis_points in FEE_BPS_BY_ADV:
        if average_dollar_volume >= threshold:
            return basis_points / 10_000
    return 0.005


def capped_inverse_vol_weights(volatility_by_symbol, cap=MAX_POSITION_WEIGHT):
    """Normalize inverse-volatility weights subject to a per-name hard cap."""
    if not 0 < cap <= 1:
        raise ValueError("Position cap must be in (0, 1].")
    valid = {
        symbol: 1.0 / max(float(volatility), 0.01)
        for symbol, volatility in volatility_by_symbol.items()
        if pd.notna(volatility) and float(volatility) > 0
    }
    if not valid:
        return {}
    remaining = set(valid)
    weights = {}
    budget = 1.0
    while remaining:
        score_total = sum(valid[symbol] for symbol in remaining)
        capped = {
            symbol
            for symbol in remaining
            if budget * valid[symbol] / score_total > cap
        }
        if not capped:
            for symbol in remaining:
                weights[symbol] = budget * valid[symbol] / score_total
            break
        for symbol in capped:
            weights[symbol] = cap
            budget -= cap
            remaining.remove(symbol)
    return weights


def rank_at_close(features, signal_date, top_fraction=TOP_FRACTION, cap=MAX_POSITION_WEIGHT):
    """Rank the date's eligible universe using only data through its close."""
    if not 0 < top_fraction <= 1:
        raise ValueError("Top fraction must be in (0, 1].")
    date = pd.Timestamp(signal_date)
    if date not in features["closes"].index:
        raise ValueError(f"Signal date is missing from the price calendar: {date}.")
    close = features["closes"].loc[date]
    momentum = features["momentum"].loc[date]
    volatility = features["volatility"].loc[date]
    adv = features["average_dollar_volume"].loc[date]

    eligible = (
        close.ge(MIN_PRICE)
        & adv.ge(MIN_AVG_DOLLAR_VOLUME)
        & momentum.notna()
        & volatility.notna()
        & volatility.gt(0)
    )
    candidates = pd.DataFrame(
        {
            "momentum": momentum.loc[eligible],
            "volatility": volatility.loc[eligible],
            "average_dollar_volume": adv.loc[eligible],
            "close": close.loc[eligible],
        }
    ).sort_values(["momentum"], ascending=False, kind="stable")
    if candidates.empty:
        return candidates.assign(weight=pd.Series(dtype=float)), 0

    top_count = max(1, math.ceil(len(candidates) * top_fraction))
    selected = candidates.head(top_count).copy()
    weights = capped_inverse_vol_weights(selected["volatility"].to_dict(), cap=cap)
    selected["weight"] = pd.Series(weights)
    return selected, len(candidates)


def monthly_signal_dates(calendar):
    if not calendar.is_monotonic_increasing or calendar.has_duplicates:
        raise ValueError("Calendar must be unique and increasing.")
    positions = pd.Series(np.arange(len(calendar)), index=calendar)
    return positions.groupby(calendar.to_period("M"), sort=True).max().astype(int).tolist()


def expected_max_sharpe(trials):
    """Normal-approximation expected maximum Sharpe benchmark for DSR."""
    if trials < 1:
        raise ValueError("At least one strategy variant must be counted.")
    if trials == 1:
        return 0.0
    normal = statistics.NormalDist()
    gamma = 0.5772156649015329
    high = normal.inv_cdf(1 - 1 / trials)
    low = normal.inv_cdf(1 - 1 / (trials * math.e))
    return (1 - gamma) * high + gamma * low


def deflated_sharpe_ratio(returns, trials=1, trial_sharpe_std=None):
    """Compute DSR from daily returns; kurtosis uses Pearson (non-excess) form."""
    values = np.asarray(returns, dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 3 or np.std(values, ddof=1) == 0:
        return None
    period_sharpe = float(np.mean(values) / np.std(values, ddof=1))
    annualized_sharpe = period_sharpe * math.sqrt(ANNUAL_DAYS)
    skew = float(pd.Series(values).skew())
    kurtosis = float(pd.Series(values).kurtosis() + 3)
    n = len(values)
    variance = (
        1
        - skew * period_sharpe
        + ((kurtosis - 1) / 4) * period_sharpe**2
    )
    if variance <= 0:
        return None
    sr_std = math.sqrt(variance / (n - 1))
    threshold = expected_max_sharpe(trials) * (
        sr_std if trial_sharpe_std is None else trial_sharpe_std
    )
    z = (period_sharpe - threshold) / sr_std
    return {
        "daily_sharpe_annualized": annualized_sharpe,
        "skew": skew,
        "kurtosis_pearson": kurtosis,
        "trials_tested": trials,
        "trial_sharpe_std_daily": trial_sharpe_std,
        "expected_max_sharpe_threshold": threshold,
        "deflated_sharpe_probability": statistics.NormalDist().cdf(z),
    }


def _rebalance_fee(current_values, target_weights, cost_rates, equity):
    fee = 0.0
    for _ in range(20):
        post_fee_equity = max(equity - fee, 0)
        symbols = set(current_values) | set(target_weights)
        updated = sum(
            abs(post_fee_equity * target_weights.get(symbol, 0.0)
                - current_values.get(symbol, 0.0))
            * cost_rates.get(symbol, 0.005)
            for symbol in symbols
        )
        if abs(updated - fee) < 1e-8:
            return updated
        fee = updated
    return fee


def _execute_weights(cash, units, target_weights, open_prices, prior_closes, cost_rates):
    if any(not np.isfinite(weight) or weight < 0 for weight in target_weights.values()):
        raise ValueError("Target weights must be finite and nonnegative.")
    if sum(target_weights.values()) > 1 + 1e-8:
        raise ValueError("Target weights must not require leverage.")
    symbols = set(units) | set(target_weights)
    prices = {}
    for symbol in symbols:
        open_price = open_prices.get(symbol, np.nan)
        if pd.isna(open_price) or float(open_price) <= 0:
            open_price = prior_closes.get(symbol, np.nan)
        if pd.isna(open_price) or float(open_price) <= 0:
            continue
        prices[symbol] = float(open_price)

    current_values = {
        symbol: units.get(symbol, 0.0) * prices[symbol]
        for symbol in symbols
        if symbol in prices and units.get(symbol, 0.0) > 0
    }
    open_equity = cash + sum(current_values.values())
    if open_equity <= 0:
        raise ValueError("Paper portfolio equity must remain positive.")

    frozen = {
        symbol for symbol in units
        if pd.isna(open_prices.get(symbol, np.nan))
        or open_prices.get(symbol, 0) <= 0
    }
    if any(symbol not in prices for symbol in frozen):
        raise ValueError("Cannot value a frozen holding without a prior close.")
    frozen_value = sum(current_values.get(symbol, 0.0) for symbol in frozen)
    feasible = {
        symbol: weight
        for symbol, weight in target_weights.items()
        if symbol in prices and symbol not in frozen
        and pd.notna(open_prices.get(symbol, np.nan))
        and open_prices.get(symbol, 0) > 0
    }
    active_current = {symbol: value for symbol, value in current_values.items() if symbol not in frozen}
    original_feasible = dict(feasible)
    active_total = sum(original_feasible.values())
    fee = 0.0
    for _ in range(100):
        post_fee = open_equity - fee
        budget = max(0.0, post_fee - frozen_value)
        scale = min(1.0, budget / (post_fee * active_total)) if active_total else 1.0
        feasible = {symbol: weight * scale for symbol, weight in original_feasible.items()}
        updated = sum(
            abs(post_fee * feasible.get(symbol, 0.0) - active_current.get(symbol, 0.0))
            * cost_rates.get(symbol, 0.005)
            for symbol in set(active_current) | set(feasible)
        )
        if abs(updated - fee) <= 1e-9:
            fee = updated
            break
        fee = updated
    else:
        raise ValueError("Transaction fee/frozen-capital allocation did not converge.")
    post_fee_equity = open_equity - fee
    budget = max(0.0, post_fee_equity - frozen_value)
    scale = min(1.0, budget / (post_fee_equity * active_total)) if active_total else 1.0
    feasible = {symbol: weight * scale for symbol, weight in original_feasible.items()}
    new_units = {
        symbol: post_fee_equity * weight / prices[symbol]
        for symbol, weight in feasible.items()
        if weight > 0
    }
    new_units.update({symbol: units[symbol] for symbol in frozen})
    new_cash = post_fee_equity * (1 - sum(feasible.values())) - frozen_value
    if abs(new_cash) < 1e-8:
        new_cash = 0.0
    turnover = sum(
        abs(
            post_fee_equity * feasible.get(symbol, 0.0)
            - current_values.get(symbol, 0.0)
        )
        for symbol in symbols - frozen
    ) / open_equity
    trades = []
    for symbol in symbols - frozen:
        old_value = current_values.get(symbol, 0.0)
        new_value = post_fee_equity * feasible.get(symbol, 0.0)
        change = new_value - old_value
        if abs(change) > 1e-7:
            trades.append(
                {
                    "symbol": symbol,
                    "action": "BUY" if change > 0 else "SELL",
                    "fill_price": prices[symbol],
                    "notional": abs(change),
                    "estimated_fee": abs(change) * cost_rates.get(symbol, 0.005),
                }
            )
    return new_cash, new_units, fee, turnover, trades


def _portfolio_metrics(daily_rows, trades, starting_cash, dsr_trials=1, trial_sharpe_std=None):
    if not daily_rows:
        raise ValueError("The simulation produced no daily portfolio values.")
    equity = pd.Series(
        [row["equity"] for row in daily_rows],
        index=pd.to_datetime([row["date"] for row in daily_rows]),
    )
    daily_returns = equity.pct_change()
    daily_returns.iloc[0] = equity.iloc[0] / starting_cash - 1
    years = max(len(daily_returns) / ANNUAL_DAYS, 1 / ANNUAL_DAYS)
    ending_equity = float(equity.iloc[-1])
    max_drawdown = float(
        (equity / equity.cummax().clip(lower=starting_cash) - 1).min()
    )
    daily_std = float(daily_returns.std(ddof=1)) if len(daily_returns) > 1 else 0
    sharpe = (
        float(daily_returns.mean() / daily_std * math.sqrt(ANNUAL_DAYS))
        if daily_std
        else 0
    )
    total_fees = float(
        sum(
            row.get("estimated_fee", 0.0)
            for row in trades
            if row.get("action") in ("BUY", "SELL")
        )
    )
    turnover = float(sum(row.get("turnover", 0.0) for row in trades))
    return {
        "start_date": equity.index[0].strftime("%Y-%m-%d"),
        "end_date": equity.index[-1].strftime("%Y-%m-%d"),
        "sessions": len(equity),
        "ending_equity": ending_equity,
        "cumulative_return_percent": (ending_equity / starting_cash - 1) * 100,
        "cagr_percent": ((ending_equity / starting_cash) ** (1 / years) - 1) * 100
        if ending_equity > 0
        else -100,
        "annualized_volatility_percent": daily_std * math.sqrt(ANNUAL_DAYS) * 100,
        "sharpe_ratio": sharpe,
        "max_drawdown_percent": max_drawdown * 100,
        "estimated_transaction_costs": total_fees,
        "cumulative_one_way_turnover": turnover,
        "average_annual_one_way_turnover": turnover / years,
        "dsr": deflated_sharpe_ratio(daily_returns, dsr_trials, trial_sharpe_std),
    }


def simulate_strategy(features, opens, benchmark, starting_cash=100_000.0, circuit_breaker=True):
    """Monthly close ranks, next-open executions, and daily portfolio marking."""
    dates = features["closes"].index
    positions = monthly_signal_dates(dates)
    signals = {
        position: rank_at_close(features, dates[position])[0]
        for position in positions
        if position + 1 < len(dates)
    }
    event_dates = {}
    for signal_position, selected in signals.items():
        if len(selected) > 0:
            event_dates[signal_position + 1] = signal_position
    if not event_dates:
        raise ValueError("No dates had enough data to form a momentum portfolio.")

    first_execution = min(event_dates)
    cash, units = float(starting_cash), {}
    high_watermark = float(starting_cash)
    risk_state = DrawdownState(float(starting_cash))
    current_drawdown_scale = 1.0
    prior_closes = {}
    daily_rows, trade_rows = [], []
    prior_equity = float(starting_cash)

    # Include the benchmark data as a non-ranked column in the aligned open/close matrix.
    opens = opens.reindex(index=dates)
    spy = benchmark["Close"].reindex(dates)
    spy_sma = spy.rolling(200, min_periods=200).mean()
    for day_index in range(first_execution, len(dates)):
        date = dates[day_index]
        signal_position = event_dates.get(day_index)
        reentered = risk_state.update(
            prior_equity, day_index - 1, signal_position is not None,
            bool(spy.iloc[day_index - 1] > spy_sma.iloc[day_index - 1]),
            enabled=circuit_breaker,
        )
        new_drawdown_scale = risk_state.scale

        open_row = opens.loc[date].to_dict()
        current_open_values = {}
        for symbol, quantity in units.items():
            price = open_row.get(symbol, np.nan)
            if pd.isna(price) or price <= 0:
                price = prior_closes.get(symbol, np.nan)
            if not pd.isna(price):
                current_open_values[symbol] = quantity * float(price)
        open_equity = cash + sum(current_open_values.values())

        rebalance = signal_position is not None
        risk_cut = new_drawdown_scale != current_drawdown_scale
        if rebalance or risk_cut:
            if risk_state.stopped_at is not None:
                desired_weights = {}
                cost_rates = {
                    symbol: cost_rate_for_adv(
                        features["average_dollar_volume"].iloc[max(0, day_index - 1)].get(
                            symbol, np.nan
                        )
                    )
                    for symbol in units
                }
            elif rebalance:
                selected = signals[signal_position]
                base_weights = selected["weight"].to_dict()
                adv = features["average_dollar_volume"].iloc[signal_position]
                cost_rates = {
                    symbol: cost_rate_for_adv(adv.get(symbol, np.nan))
                    for symbol in set(base_weights) | set(units)
                }
                recent_returns = [
                    row["daily_return"]
                    for row in daily_rows[-VOL_WINDOW:]
                    if row["daily_return"] is not None
                ]
                if len(recent_returns) >= VOL_WINDOW:
                    realized_vol = float(np.std(recent_returns, ddof=1) * math.sqrt(ANNUAL_DAYS))
                    vol_scale = min(1.0, PORTFOLIO_VOL_TARGET / realized_vol) if realized_vol > 0 else 1.0
                else:
                    vol_scale = 1.0
                signal_date = dates[signal_position]
                regime_scale = 1.0 if spy.iloc[signal_position] > spy_sma.iloc[signal_position] else 0.5
                risk_scale = vol_scale * regime_scale * new_drawdown_scale
                desired_weights = {
                    symbol: float(weight) * risk_scale
                    for symbol, weight in base_weights.items()
                }
            else:
                dd_ratio = (
                    new_drawdown_scale / current_drawdown_scale
                    if current_drawdown_scale
                    else 0.0
                )
                desired_weights = {
                    symbol: (value / open_equity) * dd_ratio
                    for symbol, value in current_open_values.items()
                }
                adv = features["average_dollar_volume"].iloc[max(0, day_index - 1)]
                cost_rates = {
                    symbol: cost_rate_for_adv(adv.get(symbol, np.nan))
                    for symbol in units
                }
            old_values = dict(current_open_values)
            cash, units, fee, turnover, trades = _execute_weights(
                cash,
                units,
                desired_weights,
                open_row,
                prior_closes,
                cost_rates,
            )
            for trade in trades:
                trade_rows.append(
                    {
                        "date": date.strftime("%Y-%m-%d"),
                        "signal_date": dates[signal_position].strftime("%Y-%m-%d")
                        if rebalance
                        else dates[day_index - 1].strftime("%Y-%m-%d"),
                        **trade,
                    }
                )
            trade_rows.append(
                {
                    "date": date.strftime("%Y-%m-%d"),
                    "signal_date": dates[signal_position].strftime("%Y-%m-%d")
                    if rebalance
                    else dates[day_index - 1].strftime("%Y-%m-%d"),
                    "symbol": "",
                    "action": "REENTRY" if reentered else "REBALANCE" if rebalance else "DRAWDOWN_DE_RISK",
                    "fill_price": "",
                    "notional": "",
                    "estimated_fee": "",
                    "fee": fee,
                    "turnover": turnover,
                }
            )
            current_drawdown_scale = new_drawdown_scale
        else:
            fee, turnover = 0.0, 0.0

        close_row = features["closes"].loc[date]
        mark_row = features["mark_closes"].loc[date]
        market_value = 0.0
        for symbol, quantity in units.items():
            close_price = close_row.get(symbol, np.nan)
            if pd.isna(close_price):
                close_price = mark_row.get(symbol, np.nan)
            if pd.isna(close_price):
                close_price = prior_closes.get(symbol, np.nan)
            if not pd.isna(close_price):
                market_value += quantity * float(close_price)
                prior_closes[symbol] = float(close_price)
        equity = cash + market_value
        if equity <= 0 or cash < -1e-6:
            raise AssertionError("Portfolio equity/cash invariant failed.")
        high_watermark = max(high_watermark, equity)
        drawdown = equity / high_watermark - 1
        daily_return = equity / prior_equity - 1 if prior_equity else None
        gross_exposure = market_value / equity if equity else 0.0
        daily_rows.append(
            {
                "date": date.strftime("%Y-%m-%d"),
                "equity": equity,
                "cash": cash,
                "market_value": market_value,
                "gross_exposure_percent": gross_exposure * 100,
                "daily_return": daily_return,
                "drawdown_percent": drawdown * 100,
                "fee": fee,
                "turnover": turnover,
                "holding_count": len(units),
                "drawdown_circuit_breaker": risk_state.control if circuit_breaker else "DISABLED",
                "risk_high_watermark": risk_state.high_watermark,
                "missing_held_closes": sum(pd.isna(close_row.get(symbol, np.nan)) for symbol in units),
            }
        )
        prior_equity = equity

    return daily_rows, trade_rows


def simulate_buy_and_hold(prices, start_date, starting_cash=100_000.0):
    eligible_dates = prices.index[prices.index >= pd.Timestamp(start_date)]
    if eligible_dates.empty:
        raise ValueError("No benchmark prices exist for the portfolio period.")
    entry_date = eligible_dates[0]
    entry_price = float(prices.loc[entry_date, "Open"])
    units = starting_cash / (entry_price * 1.0005)
    cash = starting_cash - units * entry_price * 1.0005
    rows = []
    for date in eligible_dates:
        row = prices.loc[date]
        close = float(row["Close"])
        equity = cash + units * close
        rows.append(
            {
                "date": date.strftime("%Y-%m-%d"),
                "equity": equity,
                "daily_return": equity / (rows[-1]["equity"] if rows else starting_cash) - 1,
                "cash": cash,
                "market_value": units * close,
                "gross_exposure_percent": units * close / equity * 100,
                "drawdown_percent": 0.0,
                "fee": units * entry_price * 0.0005 if not rows else 0.0,
                "turnover": 1.0 if not rows else 0.0,
                "holding_count": 1,
                "drawdown_circuit_breaker": "NOT_APPLICABLE",
            }
        )
    return rows, [
        {
            "date": entry_date.strftime("%Y-%m-%d"),
            "signal_date": "",
            "symbol": "SPY",
            "action": "BUY",
            "fill_price": entry_price,
            "notional": units * entry_price,
            "estimated_fee": units * entry_price * 0.0005,
            "fee": units * entry_price * 0.0005,
            "turnover": 1.0,
        }
    ]


def simulate_equal_weight(features, opens, start_date, starting_cash=100_000.0):
    dates = features["closes"].index
    positions = monthly_signal_dates(dates)
    signals = {}
    cost_rates = {}
    for position in positions:
        if position + 1 >= len(dates):
            continue
        date = dates[position]
        selected, _ = rank_at_close(features, date, top_fraction=1.0, cap=1.0)
        if not selected.empty:
            signals[position + 1] = {
                symbol: 1.0 / len(selected) for symbol in selected.index
            }
    first = next((idx for idx in sorted(signals) if dates[idx] >= pd.Timestamp(start_date)), None)
    if first is None:
        raise ValueError("No equal-weight benchmark rebalance is available.")
    cash, units = float(starting_cash), {}
    prior_closes = {}
    rows, trades = [], []
    prior_equity = float(starting_cash)
    attribution = {}
    for i in range(first, len(dates)):
        date = dates[i]
        prior_values = {symbol: quantity * prior_closes.get(symbol, 0.0) for symbol, quantity in units.items()}
        open_row = opens.loc[date].to_dict()
        mark_row = features["mark_closes"].loc[date]
        close_row = features["closes"].loc[date]
        current_values = {}
        for symbol, quantity in units.items():
            price = open_row.get(symbol, np.nan)
            if pd.isna(price):
                price = prior_closes.get(symbol, np.nan)
            if not pd.isna(price):
                current_values[symbol] = quantity * float(price)
        open_equity = cash + sum(current_values.values())
        fee, turnover = 0.0, 0.0
        day_trades = []
        if i in signals:
            adv = features["average_dollar_volume"].iloc[i - 1]
            cost_rates = {
                symbol: cost_rate_for_adv(adv.get(symbol, np.nan))
                for symbol in set(units) | set(signals[i])
            }
            cash, units, fee, turnover, day_trades = _execute_weights(
                cash,
                units,
                signals[i],
                open_row,
                prior_closes,
                cost_rates,
            )
            for trade in day_trades:
                trades.append({"date": date.strftime("%Y-%m-%d"), **trade})
            trades.append(
                {
                    "date": date.strftime("%Y-%m-%d"),
                    "symbol": "",
                    "action": "REBALANCE",
                    "fee": fee,
                    "turnover": turnover,
                }
            )
        market_value = 0.0
        for symbol, quantity in units.items():
            price = close_row.get(symbol, np.nan)
            if pd.isna(price):
                price = mark_row.get(symbol, np.nan)
            if pd.isna(price):
                price = prior_closes.get(symbol, np.nan)
            if not pd.isna(price):
                market_value += quantity * float(price)
                prior_closes[symbol] = float(price)
        equity = cash + market_value
        flows = {}
        for trade in day_trades:
            symbol = trade["symbol"]
            flows[symbol] = flows.get(symbol, 0.0) + (
                trade["notional"] if trade["action"] == "BUY" else -trade["notional"]
            )
            item = attribution.setdefault(symbol, {"gross_pnl": 0.0, "costs": 0.0})
            item["costs"] += trade["estimated_fee"]
        for symbol in set(prior_values) | set(units) | set(flows):
            ending_value = units.get(symbol, 0.0) * prior_closes.get(symbol, 0.0)
            item = attribution.setdefault(symbol, {"gross_pnl": 0.0, "costs": 0.0})
            item["gross_pnl"] += ending_value - prior_values.get(symbol, 0.0) - flows.get(symbol, 0.0)
        rows.append(
            {
                "date": date.strftime("%Y-%m-%d"),
                "equity": equity,
                "cash": cash,
                "market_value": market_value,
                "gross_exposure_percent": market_value / equity * 100 if equity else 0,
                "daily_return": equity / prior_equity - 1 if prior_equity else None,
                "drawdown_percent": 0.0,
                "fee": fee,
                "turnover": turnover,
                "holding_count": len(units),
                "drawdown_circuit_breaker": "NOT_APPLICABLE",
                "missing_held_closes": sum(pd.isna(close_row.get(symbol, np.nan)) for symbol in units),
            }
        )
        prior_equity = equity
    features["equal_weight_attribution"] = attribution
    return rows, trades


def _annual_rows(daily_rows, starting_cash):
    table = pd.DataFrame(daily_rows)
    table["date"] = pd.to_datetime(table["date"])
    rows = []
    prior_equity = starting_cash
    for year, group in table.groupby(table["date"].dt.year):
        first_equity = prior_equity
        last_equity = float(group["equity"].iloc[-1])
        values = [first_equity, *group["equity"].astype(float).tolist()]
        drawdown = min(
            value / max(values[:index + 1]) - 1
            for index, value in enumerate(values[1:], start=1)
        )
        returns = pd.Series(values).pct_change().dropna()
        std = float(returns.std(ddof=1)) if len(returns) > 1 else 0
        sharpe = float(returns.mean() / std * math.sqrt(ANNUAL_DAYS)) if std else 0
        rows.append(
            {
                "year": int(year),
                "sessions": len(group),
                "return_percent": (last_equity / first_equity - 1) * 100,
                "max_drawdown_percent": drawdown * 100,
                "sharpe_ratio": sharpe,
            }
        )
        prior_equity = last_equity
    return rows


def _session_close_ist(date):
    local_close = pd.Timestamp(f"{pd.Timestamp(date).date()} 16:00").tz_localize(
        EXCHANGE_TZ
    )
    return local_close.tz_convert("Asia/Kolkata").strftime("%Y-%m-%d %I:%M %p IST")


def _us_market_is_closed(now=None):
    local_now = (now or datetime.now(timezone.utc)).astimezone(
        ZoneInfo(EXCHANGE_TZ)
    )
    return local_now.weekday() >= 5 or local_now.time() >= US_CLOSE


PAPER_FIELDS = [
    "date",
    "event",
    "signal_date",
    "symbol",
    "action",
    "target_weight",
    "units",
    "cash_balance",
    "market_value",
    "equity",
    "daily_return",
    "high_watermark",
    "drawdown_percent",
    "drawdown_control",
    "fill_price",
    "notional",
    "estimated_fee",
    "average_dollar_volume_20d",
    "note",
    "risk_high_watermark",
    "stopped_date",
]


def _append_paper_ledger(rows):
    if not rows:
        return
    OUTPUT.mkdir(parents=True, exist_ok=True)
    exists = PAPER_LEDGER.exists()
    if exists:
        with PAPER_LEDGER.open(newline="", encoding="utf-8") as file:
            if next(csv.reader(file)) != PAPER_FIELDS:
                raise ValueError("Paper ledger uses the old permanent-lock schema; preserve it and start a separately named ledger.")
    with PAPER_LEDGER.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=PAPER_FIELDS, extrasaction="ignore")
        if not exists:
            writer.writeheader()
        writer.writerows(rows)


def _ledger_rows():
    if not PAPER_LEDGER.exists():
        return []
    with PAPER_LEDGER.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def _signal_ledger_rows(date, selected, features, spy, equity, high_watermark, returns, locked, drawdown_scale=None):
    signal_date = pd.Timestamp(date)
    date_position = features["closes"].index.get_loc(signal_date)
    if locked:
        scale, control, reason = 0.0, "COOLDOWN_CASH", "Drawdown stop: await 21 sessions and monthly SPY-above-SMA200 re-entry."
    else:
        drawdown = equity / high_watermark - 1 if high_watermark else 0
        control = "HALF_EXPOSURE" if drawdown <= -0.10 else "NORMAL"
        dd_scale = 0.5 if control == "HALF_EXPOSURE" else 1.0
        if drawdown_scale is not None:
            dd_scale = drawdown_scale
            control = "HALF_EXPOSURE" if dd_scale == 0.5 else "NORMAL"
        trailing = np.asarray(returns[-VOL_WINDOW:], dtype=float)
        if len(trailing) >= VOL_WINDOW and np.std(trailing, ddof=1) > 0:
            vol_scale = min(
                1.0,
                PORTFOLIO_VOL_TARGET
                / (float(np.std(trailing, ddof=1)) * math.sqrt(ANNUAL_DAYS)),
            )
        else:
            vol_scale = 1.0
        spy_series = spy["Close"].reindex(features["closes"].index)
        spy_sma = spy_series.rolling(200, min_periods=200).mean()
        regime_scale = (
            1.0
            if spy_series.iloc[date_position] > spy_sma.iloc[date_position]
            else 0.5
        )
        scale = dd_scale * vol_scale * regime_scale
        reason = (
            "Monthly close rank; next-session-open paper execution. "
            f"Exposure scaler={scale:.3f} (vol={vol_scale:.3f}, "
            f"SPY regime={regime_scale:.1f}, drawdown={dd_scale:.1f})."
        )
    signal_rows = []
    for symbol, row in selected.iterrows():
        signal_rows.append(
            {
                "date": signal_date.strftime("%Y-%m-%d"),
                "event": "SIGNAL",
                "signal_date": signal_date.strftime("%Y-%m-%d"),
                "symbol": symbol,
                "action": "TARGET",
                "target_weight": float(row["weight"]) * scale,
                "average_dollar_volume_20d": float(row["average_dollar_volume"]),
                "note": reason,
            }
        )
    if not signal_rows:
        signal_rows.append(
            {
                "date": signal_date.strftime("%Y-%m-%d"),
                "event": "SIGNAL",
                "signal_date": signal_date.strftime("%Y-%m-%d"),
                "symbol": "",
                "action": "CASH",
                "target_weight": 0.0,
                "note": reason + " No eligible momentum holdings; remain in cash.",
            }
        )
    return signal_rows, control


def update_paper_ledger(features, opens, spy, missing_symbols):
    """Append daily paper fills/marks and monthly targets without broker access."""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    ledger = _ledger_rows()
    dates = features["closes"].index
    append_rows = []

    snapshot_rows = [row for row in ledger if row["event"] == "SNAPSHOT"]
    last_snapshot_date = max(
        (pd.Timestamp(row["date"]) for row in snapshot_rows), default=None
    )
    signal_rows_by_date = {}
    for row in ledger:
        if row["event"] == "SIGNAL":
            signal_rows_by_date.setdefault(pd.Timestamp(row["signal_date"]), []).append(row)
    executed_signals = {
        row["signal_date"] for row in ledger if row["event"] == "EXECUTION"
    }

    if not ledger and _us_market_is_closed():
        latest_date = dates[-1]
        selected, _ = rank_at_close(features, latest_date)
        new_signals, _ = _signal_ledger_rows(
            latest_date, selected, features, spy, 100_000.0, 100_000.0, [], False
        )
        _append_paper_ledger(new_signals)
        ledger.extend(new_signals)
        signal_rows_by_date[latest_date] = new_signals
        print(
            f"Paper portfolio initialized at {latest_date.date()}; "
            f"{len(selected)} ranked targets are pending next-open fills."
        )
    elif not ledger:
        print(
            "Paper portfolio initialization skipped: the U.S. regular session "
            "is still open. Run again after its close."
        )
    elif last_snapshot_date is None:
        print("Paper ledger has pending targets; waiting for the next completed session.")

    if last_snapshot_date is None:
        start_position = max(
            dates.get_loc(signal_date) + 1
            for signal_date in signal_rows_by_date
            if signal_date in dates
        ) if signal_rows_by_date else len(dates)
        cash, units, prior_closes = 100_000.0, {}, {}
        high_watermark = cash
        prior_equity = cash
        prior_returns = []
        prior_control = "NORMAL"
        risk_state = DrawdownState(cash)
    else:
        last_snapshot_rows = [
            row for row in snapshot_rows if pd.Timestamp(row["date"]) == last_snapshot_date
        ]
        cash_row = next(row for row in last_snapshot_rows if row["symbol"] == "CASH")
        cash = float(cash_row["cash_balance"])
        units, prior_closes = {}, {}
        for row in last_snapshot_rows:
            symbol = row["symbol"]
            if symbol and symbol != "CASH":
                units[symbol] = float(row["units"])
                if units[symbol] > 0:
                    prior_closes[symbol] = float(row["market_value"]) / units[symbol]
        prior_equity = float(cash_row["equity"])
        high_watermark = float(cash_row["high_watermark"])
        prior_control = cash_row["drawdown_control"]
        cash_snapshots = sorted(
            (row for row in snapshot_rows if row["symbol"] == "CASH"),
            key=lambda row: row["date"],
        )
        prior_returns = [
            float(row["daily_return"])
            for row in cash_snapshots
            if row["daily_return"] not in ("", None)
        ]
        start_position = dates.searchsorted(last_snapshot_date, side="right")
        stopped_date = cash_row.get("stopped_date", "")
        risk_state = DrawdownState(
            float(cash_row.get("risk_high_watermark") or high_watermark),
            0.0 if prior_control == "COOLDOWN_CASH" else 0.5 if prior_control == "HALF_EXPOSURE" else 1.0,
            dates.get_loc(pd.Timestamp(stopped_date)) if stopped_date else None,
        )

    closes = features["closes"]
    marks = features["mark_closes"]
    missing_set = {item["symbol"]: item["error"] for item in missing_symbols}

    for day_index in range(start_position, len(dates)):
        date = dates[day_index]
        previous_date = dates[day_index - 1]
        pending = signal_rows_by_date.get(previous_date)
        if pending and previous_date.strftime("%Y-%m-%d") not in executed_signals:
            targets = {
                row["symbol"]: float(row["target_weight"])
                for row in pending
                if row["symbol"] and row["target_weight"] not in ("", None)
            }
            cost_rates = {
                row["symbol"]: cost_rate_for_adv(
                    float(row["average_dollar_volume_20d"])
                    if row["average_dollar_volume_20d"] else None
                )
                for row in pending
                if row["symbol"]
            }
            signal_adv = features["average_dollar_volume"].loc[previous_date]
            for symbol in set(units) | set(targets):
                cost_rates[symbol] = cost_rate_for_adv(signal_adv.get(symbol, np.nan))
            open_row = opens.loc[date].to_dict()
            old_values = {
                symbol: quantity * (
                    float(open_row[symbol])
                    if symbol in open_row and pd.notna(open_row[symbol]) and open_row[symbol] > 0
                    else prior_closes.get(symbol, 0)
                )
                for symbol, quantity in units.items()
            }
            cash, units, fee, turnover, fills = _execute_weights(
                cash, units, targets, open_row, prior_closes, cost_rates
            )
            for fill in fills:
                append_rows.append(
                    {
                        "date": date.strftime("%Y-%m-%d"),
                        "event": "FILL",
                        "signal_date": previous_date.strftime("%Y-%m-%d"),
                        "symbol": fill["symbol"],
                        "action": fill["action"],
                        "fill_price": fill["fill_price"],
                        "notional": fill["notional"],
                        "estimated_fee": fill["estimated_fee"],
                        "note": "Hypothetical next-session-open fill; paper only.",
                    }
                )
            append_rows.append(
                {
                    "date": date.strftime("%Y-%m-%d"),
                    "event": "EXECUTION",
                    "signal_date": previous_date.strftime("%Y-%m-%d"),
                    "action": "REBALANCE",
                    "equity": prior_equity,
                    "note": f"Estimated fees ${fee:.2f}; one-way turnover {turnover:.4f}.",
                }
            )
            executed_signals.add(previous_date.strftime("%Y-%m-%d"))

        close_row = closes.loc[date]
        mark_row = marks.loc[date]
        market_values = {}
        for symbol, quantity in units.items():
            close = close_row.get(symbol, np.nan)
            if pd.isna(close):
                close = mark_row.get(symbol, np.nan)
            if pd.isna(close):
                close = prior_closes.get(symbol, np.nan)
                append_rows.append(
                    {
                        "date": date.strftime("%Y-%m-%d"),
                        "event": "DATA_MISSING",
                        "symbol": symbol,
                        "action": "RETAIN_LAST_MARK",
                        "note": missing_set.get(symbol, "No close for held symbol; previous close used."),
                    }
                )
            if not pd.isna(close):
                market_values[symbol] = quantity * float(close)
                prior_closes[symbol] = float(close)
        equity = cash + sum(market_values.values())
        high_watermark = max(high_watermark, equity)
        drawdown = equity / high_watermark - 1 if high_watermark else 0
        daily_return = equity / prior_equity - 1 if prior_equity else 0
        next_month_change = (
            day_index + 1 < len(dates)
            and dates[day_index + 1].month != date.month
        )
        month_end = bool(
            date == date + pd.offsets.BMonthEnd(0) or next_month_change
        )
        spy_series = spy["Close"].reindex(dates)
        spy_sma = spy_series.rolling(200, min_periods=200).mean()
        risk_state.update(
            equity, day_index, month_end,
            bool(spy_series.loc[date] > spy_sma.loc[date]),
        )
        drawdown_control = risk_state.control
        portfolio_row = {
            "date": date.strftime("%Y-%m-%d"),
            "event": "SNAPSHOT",
            "cash_balance": cash,
            "equity": equity,
            "daily_return": daily_return,
            "high_watermark": high_watermark,
            "drawdown_percent": drawdown * 100,
            "drawdown_control": drawdown_control,
            "note": "Close mark; no broker or real position.",
            "risk_high_watermark": risk_state.high_watermark,
            "stopped_date": dates[risk_state.stopped_at].strftime("%Y-%m-%d") if risk_state.stopped_at is not None else "",
        }
        append_rows.append(
            {**portfolio_row, "symbol": "CASH", "market_value": 0.0, "units": 0.0}
        )
        for symbol, market_value in market_values.items():
            append_rows.append(
                {
                    **portfolio_row,
                    "symbol": symbol,
                    "units": units[symbol],
                    "cash_balance": cash,
                    "market_value": market_value,
                    "target_weight": market_value / equity if equity else 0.0,
                }
            )
        prior_equity = equity
        prior_returns.append(daily_return)
        if month_end and date not in signal_rows_by_date:
            selected, _ = rank_at_close(features, date)
            generated, signal_control = _signal_ledger_rows(
                date,
                selected,
                features,
                spy,
                equity,
                high_watermark,
                prior_returns,
                drawdown_control == "COOLDOWN_CASH",
                drawdown_scale=risk_state.scale,
            )
            append_rows.extend(generated)
            signal_rows_by_date[date] = generated
            prior_control = signal_control
        elif (
            drawdown_control != prior_control
            and drawdown_control in ("HALF_EXPOSURE", "COOLDOWN_CASH")
            and date not in signal_rows_by_date
        ):
            generated = []
            risk_scale = 0.5 if drawdown_control == "HALF_EXPOSURE" else 0.0
            for symbol, market_value in market_values.items():
                generated.append(
                    {
                        "date": date.strftime("%Y-%m-%d"),
                        "event": "SIGNAL",
                        "signal_date": date.strftime("%Y-%m-%d"),
                        "symbol": symbol,
                        "action": "TARGET",
                        "target_weight": market_value / equity * risk_scale,
                        "average_dollar_volume_20d": features[
                            "average_dollar_volume"
                        ].loc[date].get(symbol, np.nan),
                        "note": (
                            "Drawdown circuit-breaker; next-open de-risk. "
                            f"Target exposure is scaled to {risk_scale:.1f}."
                        ),
                    }
                )
            if not generated:
                generated.append(
                    {
                        "date": date.strftime("%Y-%m-%d"),
                        "event": "SIGNAL",
                        "signal_date": date.strftime("%Y-%m-%d"),
                        "symbol": "",
                        "action": "CASH",
                        "target_weight": 0.0,
                        "note": "Drawdown circuit-breaker; target cash at next open.",
                    }
                )
            append_rows.extend(generated)
            signal_rows_by_date[date] = generated
        prior_control = drawdown_control

    if append_rows:
        _append_paper_ledger(append_rows)
        print(
            f"Paper ledger appended {len(append_rows)} events through "
            f"{dates[-1].date()}; {PAPER_LEDGER}"
        )
    latest = dates[-1]
    latest_rank, eligible_count = rank_at_close(features, latest)
    ranked_output = latest_rank.copy()
    ranked_output.insert(0, "rank", np.arange(1, len(ranked_output) + 1))
    ranked_output["signal_date"] = latest.strftime("%Y-%m-%d")
    ranked_output["risk_note"] = (
        "Mechanical 12-1 momentum rank, not a buy recommendation; rule has no proven edge."
    )
    _write_csv(
        OUTPUT / "latest_ranked_portfolio.csv",
        ranked_output.reset_index().rename(columns={"index": "symbol"}).to_dict("records"),
        ["rank", "symbol", "momentum", "volatility", "average_dollar_volume", "close", "weight", "signal_date", "risk_note"],
    )
    print(
        f"Latest close {latest.date()}: {eligible_count:,} liquid names, "
        f"{len(latest_rank):,} top-decile targets; see latest_ranked_portfolio.csv."
    )


def completed_cached_prices(cache, now=None):
    as_of = min(
        now or datetime.now(timezone.utc),
        datetime.fromisoformat(cache["fetched_at_utc"]),
    )
    return completed_session_prices(_decode_bars(cache), EXCHANGE_TZ, US_CLOSE, as_of)


def load_market_data(scan_csv=None):
    """Load the scanner's surviving universe and its cached five-year OHLCV."""
    scan_csv = scan_csv or max(
        SCAN_ROOT.glob("ranked_stocks_*.csv"),
        key=lambda path: path.stat().st_mtime,
    )
    with scan_csv.open(newline="", encoding="utf-8") as file:
        metadata = list(csv.DictReader(file))
    if not metadata:
        raise ValueError(f"No symbols are available in {scan_csv}.")

    histories, raw_histories, missing = {}, {}, []
    for index, item in enumerate(metadata, start=1):
        symbol = item["symbol"]
        cache = _load_cache(symbol)
        if cache is None:
            missing.append({"symbol": symbol, "error": "No cached history."})
            continue
        # A cached intraday candle does not become a final close just because time passed.
        frame = completed_cached_prices(cache)
        if len(frame) < HISTORY_DAYS + SKIP_DAYS + 20:
            missing.append(
                {"symbol": symbol, "error": f"Only {len(frame)} completed bars; needs 293."}
            )
            continue
        raw_histories[symbol] = frame.copy()
        audit_path = AUDIT_CACHE / f"{urllib.parse.quote(symbol, safe='')}.json.gz"
        if audit_path.exists():
            with gzip.open(audit_path, "rt", encoding="utf-8") as file:
                audited = json.load(file)
            frame, _ = adjust_verified_splits(frame, audited.get("events", {}).get("splits", {}))
        histories[symbol] = frame
        if index % 500 == 0:
            print(f"Loaded cached histories: {index:,}/{len(metadata):,}")

    spy_cache = _load_cache("SPY")
    if spy_cache is None:
        spy_cache, error = None, None
        for attempt in range(4):
            try:
                spy_cache = _fetch_yahoo("SPY")
                _save_cache("SPY", spy_cache)
                break
            except (OSError, ValueError, urllib.error.URLError, TimeoutError) as exc:
                error = exc
                time_module.sleep(2**attempt)
        if spy_cache is None:
            raise ValueError(f"Unable to fetch SPY benchmark history: {error}")
    spy = completed_cached_prices(spy_cache)
    if len(spy) < HISTORY_DAYS + SKIP_DAYS + 20:
        raise ValueError("SPY benchmark history is too short for a 12-1 momentum test.")

    calendar = spy.index
    symbols = list(histories)
    closes = pd.DataFrame(
        {symbol: frame["Close"].reindex(calendar) for symbol, frame in histories.items()},
        index=calendar,
    )
    opens = pd.DataFrame(
        {symbol: frame["Open"].reindex(calendar) for symbol, frame in histories.items()},
        index=calendar,
    )
    volumes = pd.DataFrame(
        {symbol: frame["Volume"].reindex(calendar) for symbol, frame in histories.items()},
        index=calendar,
    )
    spy_frame = spy.reindex(calendar)
    features = build_features(closes, volumes)
    features["volumes"] = volumes
    features["uncorrected_features"] = build_features(
        pd.DataFrame({symbol: frame["Close"].reindex(calendar) for symbol, frame in raw_histories.items()}, index=calendar),
        pd.DataFrame({symbol: frame["Volume"].reindex(calendar) for symbol, frame in raw_histories.items()}, index=calendar),
    )
    features["uncorrected_opens"] = pd.DataFrame(
        {symbol: frame["Open"].reindex(calendar) for symbol, frame in raw_histories.items()}, index=calendar
    )
    return features, opens, spy_frame, missing, scan_csv, symbols


def run_backtest(scan_csv=None, backtest_only=False):
    started = time_module.monotonic()
    features, opens, spy, missing, scan_csv, symbols = load_market_data(scan_csv)
    print(
        f"Loaded {len(symbols):,} current common-stock histories; "
        f"{len(missing):,} missing or too short."
    )
    if not backtest_only:
        update_paper_ledger(features, opens, spy, missing)
    strategy_daily, strategy_trades = simulate_strategy(features, opens, spy)
    no_breaker_daily, no_breaker_trades = simulate_strategy(
        features, opens, spy, circuit_breaker=False
    )
    first_date = strategy_daily[0]["date"]
    equal_daily, equal_trades = simulate_equal_weight(
        features, opens, first_date
    )
    spy_daily, spy_trades = simulate_buy_and_hold(spy, first_date)
    starting_cash = 100_000.0
    trials = STRATEGY_TRIALS
    legacy_path = OUTPUT / "legacy_permanent_lock_summary.json"
    trial_sharpes = [
        _portfolio_metrics(rows, [], starting_cash)["sharpe_ratio"] / math.sqrt(ANNUAL_DAYS)
        for rows in (strategy_daily, no_breaker_daily)
    ]
    if legacy_path.exists():
        legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
        trial_sharpes.append(
            legacy["performance"]["12-1 momentum top decile, inverse volatility"]["sharpe_ratio"]
            / math.sqrt(ANNUAL_DAYS)
        )
    trial_sharpe_std = float(np.std(trial_sharpes, ddof=1))
    performance = {
        "12-1 momentum top decile, inverse volatility": _portfolio_metrics(
            strategy_daily, strategy_trades, starting_cash, trials, trial_sharpe_std
        ),
        "Same momentum, no drawdown breaker": _portfolio_metrics(
            no_breaker_daily, no_breaker_trades, starting_cash, trials, trial_sharpe_std
        ),
        "Monthly equal-weight liquid current universe": _portfolio_metrics(
            equal_daily, equal_trades, starting_cash, 1
        ),
        "SPY buy and hold": _portfolio_metrics(
            spy_daily, spy_trades, starting_cash, 1
        ),
    }
    all_dates = {
        name: {row["date"] for row in rows}
        for name, rows in (
            ("strategy", strategy_daily),
            ("equal_weight", equal_daily),
            ("spy", spy_daily),
        )
    }
    common = set.intersection(*all_dates.values())
    performance["common_evaluation_dates"] = sorted(common)[0], sorted(common)[-1]
    annual = {
        "12-1 momentum top decile, inverse volatility": _annual_rows(
            strategy_daily, starting_cash
        ),
        "Same momentum, no drawdown breaker": _annual_rows(no_breaker_daily, starting_cash),
        "Monthly equal-weight liquid current universe": _annual_rows(
            equal_daily, starting_cash
        ),
        "SPY buy and hold": _annual_rows(spy_daily, starting_cash),
    }
    split = (
        ("early", "2023-01-01", "2024-12-31"),
        ("later", "2025-01-01", None),
    )
    walk_forward = {}
    for label, start, end in split:
        walk_forward[label] = {}
        for name, rows, all_trades in (
            ("strategy", strategy_daily, strategy_trades),
            ("no_breaker", no_breaker_daily, no_breaker_trades),
            ("equal_weight", equal_daily, equal_trades),
            ("spy", spy_daily, spy_trades),
        ):
            window = [
                row
                for row in rows
                if row["date"] >= start and (end is None or row["date"] <= end)
            ]
            if not window:
                walk_forward[label][name] = None
                continue
            prior_rows = [row for row in rows if row["date"] < window[0]["date"]]
            start_equity = (
                starting_cash
                if not prior_rows
                else float(prior_rows[-1]["equity"])
            )
            window_trades = [
                row
                for row in all_trades
                if row.get("date", "") >= window[0]["date"]
                and row.get("date", "") <= window[-1]["date"]
            ]
            walk_forward[label][name] = _portfolio_metrics(
                window,
                window_trades,
                start_equity,
                trials if name in ("strategy", "no_breaker") else 1,
                trial_sharpe_std if name in ("strategy", "no_breaker") else None,
            )

    output = OUTPUT
    output.mkdir(parents=True, exist_ok=True)
    daily_fields = list(strategy_daily[0])
    _write_csv(output / "strategy_daily.csv", strategy_daily, daily_fields)
    trade_fields = sorted(
        set().union(*(row.keys() for row in strategy_trades))
        | {"date", "signal_date", "symbol", "action"}
    )
    _write_csv(output / "strategy_rebalances.csv", strategy_trades, trade_fields)
    _write_csv(output / "no_breaker_daily.csv", no_breaker_daily, list(no_breaker_daily[0]))
    _write_csv(output / "no_breaker_rebalances.csv", no_breaker_trades, trade_fields)
    _write_csv(
        output / "equal_weight_daily.csv", equal_daily, list(equal_daily[0])
    )
    _write_csv(
        output / "equal_weight_rebalances.csv",
        equal_trades,
        sorted(set().union(*(row.keys() for row in equal_trades))),
    )
    _write_csv(output / "spy_buy_hold_daily.csv", spy_daily, list(spy_daily[0]))
    _write_csv(output / "spy_buy_hold_trades.csv", spy_trades, list(spy_trades[0]))
    _write_csv(output / "annual_walk_forward.csv", [
        {"portfolio": name, **row}
        for name, entries in annual.items() for row in entries
    ], ["portfolio", "year", "sessions", "return_percent", "max_drawdown_percent", "sharpe_ratio"])
    _write_csv(output / "data_failures.csv", missing, ["symbol", "error"])
    attribution = features.get("equal_weight_attribution", {})
    _write_csv(
        output / "equal_weight_attribution.csv",
        sorted(
            [
                {"symbol": symbol, **values, "net_pnl": values["gross_pnl"] - values["costs"]}
                for symbol, values in attribution.items()
            ],
            key=lambda row: row["net_pnl"],
        ),
        ["symbol", "gross_pnl", "costs", "net_pnl"],
    )
    audit_report_path = output / "data_audit.json"
    audit_report = json.loads(audit_report_path.read_text(encoding="utf-8")) if audit_report_path.exists() else {
        "status": "No corporate-action audit available; data quality is unverified."
    }
    spy_audit_path = AUDIT_CACHE / "SPY.json.gz"
    if spy_audit_path.exists():
        with gzip.open(spy_audit_path, "rt", encoding="utf-8") as file:
            audited_spy = json.load(file)
        audit_report.setdefault("controls", {}).setdefault("SPY", {}).update(
            provider_price_check("SPY", audited_spy, spy)
        )
    accounting_baseline = None
    if "uncorrected_features" in features:
        baseline_daily, baseline_trades = simulate_equal_weight(
            features["uncorrected_features"], features["uncorrected_opens"], first_date
        )
        accounting_baseline = _portfolio_metrics(baseline_daily, baseline_trades, starting_cash)

    summary = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_universe_csv": str(scan_csv),
        "current_symbols_loaded": len(symbols),
        "missing_or_short_history_symbols": len(missing),
        "missing_symbol_file": str(output / "data_failures.csv"),
        "session_start": strategy_daily[0]["date"],
        "session_end": strategy_daily[-1]["date"],
        "latest_completed_close_ist": _session_close_ist(features["closes"].index[-1]),
        "common_evaluation_dates": list(performance.pop("common_evaluation_dates")),
        "universe": (
            "Current Nasdaq, NYSE, and NYSE American common-stock listings, "
            "filtered at each historical rebalance using point-in-time prices/liquidity."
        ),
        "survivorship_bias": (
            "Material. Yahoo histories are available only for securities that survive "
            "to today's listing universe; delisted securities are not included. Historical "
            "returns are not point-in-time-universe or investable evidence."
        ),
        "fundamentals": (
            "Skipped: no free point-in-time profitability/fundamentals panel is available "
            "in this data set."
        ),
        "ml": "Not used; two fixed current variants, no parameter tuning.",
        "data_audit": audit_report,
        "benchmark_audit": {
            "original_prices_with_accounting_fixes": accounting_baseline,
            "accounting_findings": [
                "Equal-weight fees formerly used liquidity accumulated from future rebalances; now use only the signal date, including exits.",
                "Missing-open holdings formerly shrank with post-fee equity and could incur fictitious sells; now units are frozen and their capital reserved.",
                "Performance formerly omitted the initial next-open-to-close return from Sharpe/DSR; it is included now.",
                "Cached unfinished candles are excluded according to fetch timestamp, not today's clock.",
            ],
            "attribution_net_pnl_sum": sum(item["gross_pnl"] - item["costs"] for item in attribution.values()),
            "missing_held_close_sessions": sum(row.get("missing_held_closes", 0) for row in equal_daily),
            "price_basis": "Split-corrected price return where dated events verify a raw jump; dividends and spinoff proceeds omitted for all portfolios.",
            "validation_status": "Residual provider jumps remain unresolved; not independently validated market performance.",
        },
        "strategy": {
            "signal": "12-1 month momentum: close[t-21] / close[t-252] - 1; skip most recent 21 sessions.",
            "selection": "Monthly rebalance at the next open; top 10% of the date's liquid common-stock universe.",
            "weights": "Inverse trailing 63-session volatility, capped at 2% per stock.",
            "volatility_target_percent": PORTFOLIO_VOL_TARGET * 100,
            "volatility_target_method": "Scale monthly portfolio exposure down to target using prior 21 daily portfolio returns; never lever above 100%.",
            "market_regime": "SPY close above 200-session SMA: 1.0 risk scale; otherwise 0.5.",
            "drawdown_circuit_breaker": "At episode drawdown -10% halve, at -15% exit next open. Re-enter at monthly signal after >=21 sessions in cash AND SPY close above SMA200; reset risk-episode HWM only. Restore half to full only monthly when episode drawdown is <10%.",
            "second_variant": "Same strategy with drawdown breaker disabled.",
            "transaction_cost_model": "Per-side rate by 20-session average dollar volume: 5bp >= $100m, 10bp >= $25m, 25bp >= $5m, otherwise 50bp; includes sells/buys, excludes actual spread/tax calibration.",
            "initial_cash_usd": starting_cash,
            "parameter_variants_tested": trials,
            "trial_count_note": "Three inspected specifications: legacy permanent lock, recoverable stop, no stop. Repeated bug-fix runs are not parameter searches.",
            "dsr_method": "Daily-return nonnormal PSR denominator; expected-max benchmark uses empirical daily Sharpe dispersion of inspected variants, counted as three despite correlation. Legacy sample/broken-data differences limit interpretation.",
            "quality_factor": "Skipped; no verified free point-in-time fundamentals.",
        },
        "performance": performance,
        "annual_walk_forward": annual,
        "chronological_splits": walk_forward,
        "limitations": [
            "The historical evaluation sample is short and uses a survivorship-biased current universe.",
            "Yahoo Finance daily OHLCV is free, unofficial, can be corrected, and is not dividend-adjusted total return.",
            "Equal-weight benchmark reconstitutes the same current survivor universe and has the same survivorship bias.",
            "The 12-1 rule and risk controls are a fixed research hypothesis, not a proven edge or recommendation.",
            "DSR counts three inspected strategy variants but does not adjust serial correlation, undocumented researcher choices or survivor bias. Trial Sharpe dispersion includes a legacy flawed-accounting result.",
            "No ML, paid data, broker connection, real orders, or security-level forward holdings are used.",
        ],
        "output_files": {
            "strategy_daily": str(output / "strategy_daily.csv"),
            "strategy_rebalances": str(output / "strategy_rebalances.csv"),
            "no_breaker_daily": str(output / "no_breaker_daily.csv"),
            "no_breaker_rebalances": str(output / "no_breaker_rebalances.csv"),
            "data_audit": str(output / "data_audit.json"),
            "equal_weight_attribution": str(output / "equal_weight_attribution.csv"),
            "equal_weight_daily": str(output / "equal_weight_daily.csv"),
            "spy_buy_and_hold_daily": str(output / "spy_buy_hold_daily.csv"),
            "annual_walk_forward": str(output / "annual_walk_forward.csv"),
            "data_failures": str(output / "data_failures.csv"),
            "paper_ledger": str(PAPER_LEDGER),
            "latest_ranked_portfolio": str(output / "latest_ranked_portfolio.csv"),
        },
        "runtime_seconds": round(time_module.monotonic() - started, 2),
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print("\nHISTORICAL WALK-FORWARD RESULTS (survivorship-biased)")
    for name, result in performance.items():
        print(
            f"{name}: return {result['cumulative_return_percent']:.2f}%, "
            f"CAGR {result['cagr_percent']:.2f}%, Sharpe {result['sharpe_ratio']:.3f}, "
            f"max DD {result['max_drawdown_percent']:.2f}%, "
            f"costs ${result['estimated_transaction_costs']:.2f}, "
            f"annual turnover {result['average_annual_one_way_turnover']:.2f}x"
        )
    model = performance["12-1 momentum top decile, inverse volatility"]
    print(f"DSR (three inspected variants): {model['dsr']}")
    print(f"Latest completed U.S. close: {summary['latest_completed_close_ist']}")
    print(f"Runtime: {summary['runtime_seconds']:.2f}s")
    print(f"Outputs: {output}")
    return summary


def _write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        with temporary.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-csv", type=Path)
    parser.add_argument("--backtest-only", action="store_true", help="Retest the frozen cache without mutating forward paper accounts.")
    args = parser.parse_args(argv)
    try:
        run_backtest(args.scan_csv, backtest_only=args.backtest_only)
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        print(f"Momentum portfolio evaluation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
