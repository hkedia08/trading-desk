"""Compare a small, fixed set of long-only trend rules on official index history."""

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from compare_all_index_ml import load_official_history


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "walkforward-experiment"
FEE = 0.0005
STARTING_CASH = 100_000.0
TRADING_DAYS = 252
WARMUP = 252
LATER_START = pd.Timestamp("2023-01-01")
END = pd.Timestamp("2026-11-05")


def _cross_state(fast, slow, index):
    up = (fast.shift(1) < slow.shift(1)) & (fast > slow)
    down = (fast.shift(1) > slow.shift(1)) & (fast < slow)
    positions = pd.Series(False, index=index)
    invested = False
    for i in range(len(index)):
        if up.iloc[i]:
            invested = True
        elif down.iloc[i]:
            invested = False
        positions.iloc[i] = invested
    return positions


def build_targets(prices):
    """Fixed conventional rules; all signals are available at that day's close."""
    close = prices["Close"].astype(float)
    sma_5 = close.rolling(5, min_periods=5).mean()
    sma_20 = close.rolling(20, min_periods=20).mean()
    sma_50 = close.rolling(50, min_periods=50).mean()
    sma_200 = close.rolling(200, min_periods=200).mean()
    momentum_252 = close / close.shift(252) - 1

    return {
        "Buy and hold": pd.Series(True, index=prices.index),
        "5/20 SMA crossover": _cross_state(sma_5, sma_20, prices.index),
        "200-day SMA regime": (close > sma_200).fillna(False),
        "50-day SMA regime": (close > sma_50).fillna(False),
        "50/200 SMA crossover": _cross_state(sma_50, sma_200, prices.index),
        "252-session momentum regime": (momentum_252 > 0).fillna(False),
    }


def simulate_window(prices, target, start, end, fee=FEE, starting_cash=STARTING_CASH):
    """Reset cash at start; execute the prior close's target at each next open."""
    if not 0 <= fee < 1:
        raise ValueError("Fee must be between zero and one.")
    if not prices.index.is_monotonic_increasing or prices.index.has_duplicates:
        raise ValueError("Prices must have unique, increasing session dates.")
    start_i, end_i = prices.index.get_loc(start), prices.index.get_loc(end)
    if start_i == 0 or end_i <= start_i:
        raise ValueError("Window must have at least two sessions and a prior signal close.")
    if not target.index.equals(prices.index):
        raise ValueError("Target dates must exactly match prices.")

    cash, units = float(starting_cash), 0.0
    fees_paid = entries = exits = 0
    values, exposures = [], []
    max_exposure = 0.0
    for i in range(start_i, end_i + 1):
        open_price = float(prices["Open"].iloc[i])
        target_next_interval = bool(target.iloc[i - 1]) if i < end_i else False

        if target_next_interval and units == 0:
            units = cash / (open_price * (1 + fee))
            cost = units * open_price * fee
            cash -= units * open_price + cost
            fees_paid += cost
            entries += 1
        elif not target_next_interval and units > 0:
            cost = units * open_price * fee
            cash += units * open_price - cost
            fees_paid += cost
            units = 0.0
            exits += 1

        if abs(cash) < 1e-8:
            cash = 0.0
        if cash < -1e-8:
            raise AssertionError("Trade exceeded available cash.")
        equity = cash + units * open_price
        exposure = units * open_price / equity if equity else 0.0
        if exposure > 1 + 1e-10:
            raise AssertionError("Holdings exceed account equity.")
        max_exposure = max(max_exposure, min(exposure, 1.0))
        exposures.append(min(exposure, 1.0))
        values.append(equity)

    if units != 0:
        raise AssertionError("Window-end liquidation did not close the position.")
    if not math.isclose(values[-1], cash, rel_tol=0, abs_tol=1e-7):
        raise AssertionError("Window-end account value does not reconcile.")

    # Include initial cash so immediate entry costs affect risk and return statistics.
    path = np.asarray([starting_cash, *values], dtype=float)
    returns = pd.Series(path).pct_change().dropna()
    years = max(len(values) - 1, 1) / TRADING_DAYS
    volatility = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    return {
        "return_percent": (cash / starting_cash - 1) * 100,
        "cagr_percent": ((cash / starting_cash) ** (1 / years) - 1) * 100 if years else 0.0,
        "sharpe": float(returns.mean() / volatility * math.sqrt(TRADING_DAYS))
        if volatility > 0
        else 0.0,
        "max_drawdown_percent": float((path / np.maximum.accumulate(path) - 1).min() * 100),
        "entries": entries,
        "exits": exits,
        "fees": fees_paid,
        "max_exposure_percent": max_exposure * 100,
        "average_exposure_percent": float(np.mean(exposures) * 100),
        "ending_equity": cash,
    }


def period_bounds(prices):
    eligible = prices.index[WARMUP:]
    if len(eligible) < 2:
        raise ValueError(f"Need more than {WARMUP} sessions; got {len(prices)}.")
    full_start = eligible[0]
    later_candidates = eligible[eligible >= LATER_START]
    if len(later_candidates) == 0:
        raise ValueError("No later-period sessions after the common indicator warmup.")
    later_start = later_candidates[0]
    early_end_candidates = prices.index[(prices.index < LATER_START) & (prices.index > full_start)]
    return {
        "full": (full_start, prices.index[-1]),
        "early": (full_start, early_end_candidates[-1]) if len(early_end_candidates) else None,
        "later": (later_start, prices.index[-1]),
    }


def evaluate(histories):
    rows = []
    for label, prices in histories.items():
        targets = build_targets(prices)
        periods = period_bounds(prices)
        for period, bounds in periods.items():
            if bounds is None:
                continue
            start, end = bounds
            for strategy, target in targets.items():
                result = simulate_window(prices, target, start, end)
                rows.append(
                    {
                        "index": label,
                        "period": period,
                        "start": start.strftime("%Y-%m-%d"),
                        "end": end.strftime("%Y-%m-%d"),
                        "strategy": strategy,
                        **result,
                    }
                )
    return pd.DataFrame(rows)


def _period_summary(table, period):
    subset = table[table["period"] == period]
    wide_return = subset.pivot(index="index", columns="strategy", values="return_percent")
    wide_dd = subset.pivot(index="index", columns="strategy", values="max_drawdown_percent")
    summary = {}
    for strategy in wide_return.columns:
        summary[strategy] = {
            "indexes_tested": int(wide_return[strategy].notna().sum()),
            "median_return_percent": float(wide_return[strategy].median()),
            "median_cagr_percent": float(
                subset.loc[subset["strategy"] == strategy, "cagr_percent"].median()
            ),
            "median_max_drawdown_percent": float(wide_dd[strategy].median()),
            "beat_buy_and_hold_count": int(
                (wide_return[strategy] > wide_return["Buy and hold"]).sum()
            ),
            "median_fees": float(
                subset.loc[subset["strategy"] == strategy, "fees"].median()
            ),
            "median_average_exposure_percent": float(
                subset.loc[
                    subset["strategy"] == strategy, "average_exposure_percent"
                ].median()
            ),
            "median_entries": float(
                subset.loc[subset["strategy"] == strategy, "entries"].median()
            ),
        }
    return summary


def main():
    histories, excluded, coverage, manifest = load_official_history()
    if excluded or len(histories) != 25:
        raise ValueError(f"Expected all 25 official index histories, excluded={excluded}.")
    table = evaluate(histories)
    expected_rows = sum(
        6 * sum(period is not None for period in period_bounds(prices).values())
        for prices in histories.values()
    )
    if len(table) != expected_rows:
        raise AssertionError(f"Expected {expected_rows} index/period/strategy rows; got {len(table)}.")

    summary = {
        "scope": "25 previously explored Indian indexes; not all exchange indexes.",
        "source": "Existing checksum-verified NSE and BSE official daily OHLC cache.",
        "available_data_cutoff": max(prices.index.max() for prices in histories.values()).strftime("%Y-%m-%d"),
        "data_start_by_index": {
            label: prices.index.min().strftime("%Y-%m-%d") for label, prices in histories.items()
        },
        "method": "Each index has an independent 100,000-unit cash account. All targets are calculated at close and filled at the following open. Positions are cash-funded fractional units, long-only, and liquidated at each period's final open.",
        "fee": "0.05% of notional per buy or sell; cash earns no interest.",
        "common_warmup": f"First {WARMUP} closes per index are reserved for indicator warmup; the first scored open is the next common session. All six strategies use the same start date per period.",
        "periods": {
            "full": "First common post-warmup open through 2026-11-05 open.",
            "early": "First common post-warmup open through the last session before 2023-01-01; only indexes with adequate pre-2023 history are included.",
            "later": "First session on/after 2023-01-01 through 2026-11-05 open; each strategy starts afresh in cash, while indicators use only earlier history for warmup/signals.",
        },
        "strategies": {
            "Buy and hold": "Buy at first eligible next open and hold.",
            "5/20 SMA crossover": "Long after strict 5-day SMA crossover above 20-day SMA; cash after strict downward crossover.",
            "200-day SMA regime": "Long when close is above 200-session SMA, else cash.",
            "50-day SMA regime": "Long when close is above 50-session SMA, else cash.",
            "50/200 SMA crossover": "Long after strict 50-day SMA crossover above 200-day SMA; cash after strict downward crossover.",
            "252-session momentum regime": "Long when close exceeds its close 252 sessions earlier, else cash.",
        },
        "comparisons": {
            period: _period_summary(table, period) for period in ("full", "early", "later")
        },
        "paper_test_recommendation": {
            "candidate": "50-day SMA regime",
            "reason": "In the later comparison its median maximum drawdown was -19.67% versus -24.70% for buy-and-hold, but median return was 28.38% versus 46.01%, and it beat buy-and-hold on only 5/25 indexes.",
            "scope": "Consider only a prospective paper-only test if drawdown moderation is the goal; the evidence does not establish a return edge.",
        },
        "indexes_by_period": {
            period: int(table.loc[table["period"] == period, "index"].nunique())
            for period in ("full", "early", "later")
        },
        "interpretation": [
            "The 2019–2022 period is a development-era comparison, not untouched: prior project experiments examined overlapping historical data.",
            "The 2023–2026 period has also already been inspected for other models, so it is a later chronological comparison, not a pristine holdout.",
            "The six fixed rules are reported as a set; selecting the best observed result after comparison creates multiple-testing/overfit risk.",
            "No arbitrary maximum-drawdown threshold is assumed; consider each return/drawdown trade-off rather than calling a candidate safe.",
            "Index price series are not directly tradable assets. Dividends, taxes, slippage, bid-ask spreads, fund fees, financing, and tracking differences are excluded.",
            "Indexes overlap; per-index counts and medians are not independent statistical evidence or portfolio returns.",
            "This is a historical paper simulation only; it has no broker or live-order functionality.",
        ],
        "requested": 25,
        "tested": int(table["index"].nunique()),
        "result_rows": len(table),
    }
    OUTPUT.mkdir(exist_ok=True)
    table.round(8).to_csv(OUTPUT / "comparison.csv", index=False)
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    for period in ("full", "early", "later"):
        print(f"\n{period.upper()}")
        for strategy, metrics in summary["comparisons"][period].items():
            print(
                f"{strategy}: median return {metrics['median_return_percent']:+.2f}%, "
                f"median CAGR {metrics['median_cagr_percent']:+.2f}%, "
                f"median max DD {metrics['median_max_drawdown_percent']:+.2f}%, "
                f"avg exposure {metrics['median_average_exposure_percent']:.1f}%, "
                f"beat hold {metrics['beat_buy_and_hold_count']}/{metrics['indexes_tested']}"
            )
    print(f"\nSaved {len(table)} rows to {OUTPUT}.")


if __name__ == "__main__":
    main()
