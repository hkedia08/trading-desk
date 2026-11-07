"""Compare a fixed 200-session trend filter with the original 5/20 crossover."""

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from compare_all_index_ml import load_official_history


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "trend-model-comparison"
FEE = 0.0005
STARTING_CASH = 100_000.0
TRADING_DAYS = 252
FAST_WINDOW = 5
SLOW_WINDOW = 20
TREND_WINDOW = 200


def target_positions(prices):
    """Return close-time target positions; each can only be traded next session."""
    close = prices["Close"].astype(float)
    fast = close.rolling(FAST_WINDOW, min_periods=FAST_WINDOW).mean()
    slow = close.rolling(SLOW_WINDOW, min_periods=SLOW_WINDOW).mean()
    long_term = close.rolling(TREND_WINDOW, min_periods=TREND_WINDOW).mean()

    cross = pd.Series(False, index=prices.index)
    up = (fast.shift(1) < slow.shift(1)) & (fast > slow)
    down = (fast.shift(1) > slow.shift(1)) & (fast < slow)

    eligible = long_term.notna()
    if not eligible.any():
        raise ValueError(f"Need at least {TREND_WINDOW} valid closes; got {len(prices)}.")
    first = int(np.flatnonzero(eligible.to_numpy())[0])
    state = False
    for i in range(first, len(prices)):
        if up.iloc[i]:
            state = True
        elif down.iloc[i]:
            state = False
        cross.iloc[i] = state

    trend = (close > long_term).fillna(False)
    hold = pd.Series(False, index=prices.index)
    hold.iloc[first:] = True
    return {
        "5/20 crossover": cross,
        "200-day trend": trend,
        "buy and hold": hold,
    }, first


def simulate(prices, close_targets, first_signal, fee=FEE, starting_cash=STARTING_CASH):
    """Execute close-time targets at next open with cash-funded fractional units."""
    if not 0 <= fee < 1:
        raise ValueError("Fee must be between zero and one.")
    if first_signal + 1 >= len(prices):
        raise ValueError("No following open is available for the first signal.")

    cash, units = float(starting_cash), 0.0
    fees_paid = entries = exits = 0
    max_exposure = 0.0
    equity = [cash]
    dates = [prices.index[first_signal]]

    for i in range(first_signal + 1, len(prices)):
        open_price = float(prices["Open"].iloc[i])
        # Do not open a new position at the last open when no return interval remains.
        target = bool(close_targets.iloc[i - 1]) if i < len(prices) - 1 else False

        if target and units == 0:
            units = cash / (open_price * (1 + fee))
            cost = units * open_price * fee
            cash -= units * open_price + cost
            fees_paid += cost
            entries += 1
        elif not target and units > 0:
            cost = units * open_price * fee
            cash += units * open_price - cost
            fees_paid += cost
            units = 0.0
            exits += 1

        if abs(cash) < 1e-8:
            cash = 0.0
        if cash < -1e-8:
            raise AssertionError("Trade exceeded available cash.")
        account_value = cash + units * open_price
        exposure = units * open_price / account_value if account_value else 0.0
        if exposure > 1 + 1e-10:
            raise AssertionError("Holdings exceed account equity; leverage is not allowed.")
        max_exposure = max(max_exposure, min(exposure, 1.0))
        equity.append(account_value)
        dates.append(prices.index[i])

    curve = pd.Series(equity, index=pd.DatetimeIndex(dates), name="equity")
    if not math.isclose(curve.iloc[-1], cash, rel_tol=0, abs_tol=1e-7):
        raise AssertionError("Final account value does not reconcile.")
    if cash < 0:
        raise AssertionError("Final account value cannot be negative.")

    returns = curve.pct_change().dropna()
    years = len(returns) / TRADING_DAYS
    volatility = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    return {
        "ending_equity": cash,
        "return_percent": (cash / starting_cash - 1) * 100,
        "cagr_percent": ((cash / starting_cash) ** (1 / years) - 1) * 100 if years else 0.0,
        "sharpe": float(returns.mean() / volatility * math.sqrt(TRADING_DAYS))
        if volatility > 0
        else 0.0,
        "max_drawdown_percent": float((curve / curve.cummax() - 1).min() * 100),
        "entries": entries,
        "exits": exits,
        "fees": fees_paid,
        "max_exposure_percent": max_exposure * 100,
        "curve": curve,
    }


def evaluate_index(label, prices):
    targets, first_signal = target_positions(prices)
    results = {
        name: simulate(prices, target, first_signal)
        for name, target in targets.items()
    }
    return results


def latest_signals(label, prices):
    targets, _ = target_positions(prices)
    if len(prices) < 2:
        raise ValueError(f"{label}: at least two official sessions are needed for latest signals.")
    close = prices["Close"].astype(float)
    sma = close.rolling(TREND_WINDOW, min_periods=TREND_WINDOW).mean()
    latest, previous = prices.index[-1], prices.index[-2]
    row = {
        "index": label,
        "official_data_through": latest.strftime("%Y-%m-%d"),
        "latest_close": float(close.iloc[-1]),
        "sma_200": float(sma.iloc[-1]),
        "200_day_target_at_latest_close": "INVESTED"
        if targets["200-day trend"].iloc[-1]
        else "CASH",
        "200_day_target_action_next_open": _pending_action(targets["200-day trend"]),
        "200_day_position_after_latest_available_open": "INVESTED"
        if targets["200-day trend"].iloc[-2]
        else "CASH",
        "5_20_target_at_latest_close": "INVESTED"
        if targets["5/20 crossover"].iloc[-1]
        else "CASH",
        "5_20_target_action_next_open": _pending_action(targets["5/20 crossover"]),
        "buy_and_hold_target_action_next_open": "BUY"
        if not targets["buy and hold"].iloc[-2]
        else "HOLD",
    }
    if pd.isna(row["sma_200"]):
        raise ValueError(f"{label}: latest 200-session SMA is unavailable.")
    return row


def _pending_action(target):
    previous, current = bool(target.iloc[-2]), bool(target.iloc[-1])
    if current and not previous:
        return "BUY"
    if previous and not current:
        return "SELL"
    return "HOLD" if current else "STAY_CASH"


def main():
    histories, excluded, coverage, manifest = load_official_history()
    if excluded:
        raise ValueError(f"Expected all 25 indexes; unavailable: {excluded}")

    results, curves, signal_rows = [], [], []
    for label, prices in histories.items():
        runs = evaluate_index(label, prices)
        signal_rows.append(latest_signals(label, prices))
        row = {"index": label}
        for name, result in runs.items():
            prefix = name.replace("-", "_").replace(" ", "_").replace("/", "_").lower()
            row.update(
                {
                    f"{prefix}_return_percent": result["return_percent"],
                    f"{prefix}_cagr_percent": result["cagr_percent"],
                    f"{prefix}_sharpe": result["sharpe"],
                    f"{prefix}_max_drawdown_percent": result["max_drawdown_percent"],
                    f"{prefix}_entries": result["entries"],
                    f"{prefix}_fees": result["fees"],
                    f"{prefix}_max_exposure_percent": result["max_exposure_percent"],
                }
            )
            curves.extend(
                {
                    "index": label,
                    "strategy": name,
                    "date": date.strftime("%Y-%m-%d"),
                    "equity": value,
                }
                for date, value in result["curve"].items()
            )
        results.append(row)
        print(
            f"{label}: 200-day {runs['200-day trend']['return_percent']:+.2f}%, "
            f"5/20 {runs['5/20 crossover']['return_percent']:+.2f}%, "
            f"hold {runs['buy and hold']['return_percent']:+.2f}%",
            flush=True,
        )

    table = pd.DataFrame(results)
    latest_table = pd.DataFrame(signal_rows)
    trend = table["200_day_trend_return_percent"]
    cross = table["5_20_crossover_return_percent"]
    hold = table["buy_and_hold_return_percent"]
    summary = {
        "scope": "The same 25 previously explored Indian indexes; not all exchange indexes.",
        "data": "Cached official NSE index OHLC and BSE Sensex OHLC; 2019 through 2026-11-05.",
        "model": "Fixed long-only 200-session SMA regime: target 100% at close when close is above SMA, otherwise cash.",
        "baseline": "Original strict 5/20 SMA crossover, starting in cash.",
        "signal_and_fill": "Signals use close t only and execute at open t+1; open-to-open account marking.",
        "accounting": "Independent cash-funded fractional-unit paper accounts; no leverage; 0.05% fee on each buy or sell.",
        "common_start": "Each index starts all three accounts at the first close with a valid 200-session SMA; 200-day warmup is excluded.",
        "terminal_valuation": "Remaining units sold at final session open and charged an exit fee.",
        "indexes_requested": len(coverage),
        "indexes_tested": len(table),
        "latest_official_data_through": max(prices.index.max() for prices in histories.values()).strftime("%Y-%m-%d"),
        "unseen_official_sessions_after_backtest_cutoff": 0,
        "prospective_paper_test_status": "Not started: no official session after 2026-11-05 is available. Latest-close targets are recorded; a forward result requires next-session official open and subsequent closes.",
        "latest_200_day_targets": {
            key: int(value)
            for key, value in latest_table["200_day_target_at_latest_close"].value_counts().items()
        },
        "latest_200_day_next_open_actions": {
            key: int(value)
            for key, value in latest_table["200_day_target_action_next_open"].value_counts().items()
        },
        "median_200_day_return_percent": float(trend.median()),
        "median_5_20_return_percent": float(cross.median()),
        "median_buy_and_hold_return_percent": float(hold.median()),
        "200_day_beats_5_20_count": int((trend > cross).sum()),
        "200_day_beats_buy_and_hold_count": int((trend > hold).sum()),
        "5_20_beats_buy_and_hold_count": int((cross > hold).sum()),
        "median_200_day_max_drawdown_percent": float(table["200_day_trend_max_drawdown_percent"].median()),
        "median_5_20_max_drawdown_percent": float(table["5_20_crossover_max_drawdown_percent"].median()),
        "median_buy_and_hold_max_drawdown_percent": float(table["buy_and_hold_max_drawdown_percent"].median()),
        "max_observed_exposure_percent": float(
            table[
                [
                    "200_day_trend_max_exposure_percent",
                    "5_20_crossover_max_exposure_percent",
                    "buy_and_hold_max_exposure_percent",
                ]
            ].to_numpy().max()
        ),
        "limitations": [
            "The historical window through November 2026 has already been inspected; this is not a pristine holdout.",
            "The 200-session rule is fixed and conventional, not selected by optimizing these 25 results, but this comparison is still exploratory.",
            "Indexes are theoretical benchmarks, not directly tradable assets; no dividends, taxes, slippage, bid-ask spread, financing, fund fees, or tracking differences are included.",
            "The indexes overlap and are not independent samples; medians and counts are not a combined portfolio result.",
            "Past simulated performance is not a forecast or guarantee of future returns or accuracy.",
            "Paper-only implementation; it has no broker connection or order submission.",
        ],
    }
    OUTPUT.mkdir(exist_ok=True)
    table.round(6).to_csv(OUTPUT / "comparison.csv", index=False)
    pd.DataFrame(curves).round(8).to_csv(OUTPUT / "daily_equity.csv", index=False)
    latest_table.to_csv(OUTPUT / "latest_signals.csv", index=False)
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\nSUMMARY", json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
