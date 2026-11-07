"""Reproduce the 5 November 2026 Nifty 50 crossover example."""

import json
import warnings
from datetime import timedelta, timezone

import numpy as np
import pandas as pd

from demo import COMMISSION, FAST_DAYS, ROOT, SLOW_DAYS, STARTING_CASH, MovingAverageCross
from backtesting import Backtest


START = pd.Timestamp("2026-09-01")
PREVIOUS_DAY = pd.Timestamp("2026-11-04")
TARGET_DAY = pd.Timestamp("2026-11-05")
OFFICIAL_DAYS = (
    "2026-10-19",
    "2026-10-21",
    "2026-10-06",
    "2026-10-30",
    "2026-11-02",
    "2026-11-03",
    "2026-11-04",
    "2026-11-05",
)
PRICE_COLUMNS = ("Open", "High", "Low", "Close")


def load_prices():
    history_path = ROOT / "nifty_yahoo_2025-11-01_to_2026-11-05.json"
    payload = json.loads(history_path.read_text(encoding="utf-8"))
    result = payload["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    timestamps = (
        pd.to_datetime(result["timestamp"], unit="s", utc=True)
        .tz_convert(timezone(timedelta(minutes=330)))
        .tz_localize(None)
        .normalize()
    )
    prices = pd.DataFrame(
        {column: quote[column.lower()] for column in PRICE_COLUMNS},
        index=timestamps,
    )
    if not prices.index.is_unique:
        raise ValueError("The downloaded Nifty history contains duplicate dates.")
    prices = prices.sort_index().loc[START:PREVIOUS_DAY].copy()

    for day in OFFICIAL_DAYS:
        date = pd.Timestamp(day)
        report = pd.read_csv(ROOT / f"nse_indices_{day}.csv")
        rows = report.loc[report["Index Name"] == "Nifty 50"]
        if len(rows) != 1:
            raise ValueError(f"Expected one Nifty 50 record in the NSE report for {day}.")
        row = rows.iloc[0]
        if pd.to_datetime(row["Index Date"], format="%d-%m-%Y") != date:
            raise ValueError(f"Unexpected date in the NSE report for {day}.")
        official = {
            "Open": float(row["Open Index Value"]),
            "High": float(row["High Index Value"]),
            "Low": float(row["Low Index Value"]),
            "Close": float(row["Closing Index Value"]),
        }
        if date != TARGET_DAY:
            if date not in prices.index:
                raise ValueError(f"Yahoo history is missing the NSE trading day {day}.")
            for column in ("Open", "Close"):
                if not np.isclose(prices.loc[date, column], official[column], rtol=0, atol=0.02):
                    raise ValueError(f"Yahoo and NSE disagree on {day} {column}.")
        prices.loc[date, list(PRICE_COLUMNS)] = list(official.values())

    prices = prices.sort_index()
    if (
        prices.index[-1] != TARGET_DAY
        or len(prices) <= SLOW_DAYS + 2
        or not np.isfinite(prices.to_numpy(dtype=float)).all()
        or (prices["Low"] <= 0).any()
        or (prices["High"] < prices[["Open", "Close"]].max(axis=1)).any()
        or (prices["Low"] > prices[["Open", "Close"]].min(axis=1)).any()
    ):
        raise ValueError("The Nifty price history is incomplete or invalid.")
    return prices


def run(prices):
    with warnings.catch_warnings():
        # Open positions are intentional: each historical close is marked to market.
        warnings.filterwarnings(
            "ignore",
            message="Some trades remain open at the end of backtest.*",
            category=UserWarning,
        )
        return Backtest(
            prices,
            MovingAverageCross,
            cash=STARTING_CASH,
            commission=COMMISSION,
            spread=0,
            margin=1,
            trade_on_close=False,
            exclusive_orders=True,
            finalize_trades=False,
        ).run(liquidate_end=False)


def main():
    prices = load_prices()
    prior = run(prices.loc[:PREVIOUS_DAY])
    through_target = run(prices)
    prior_strategy = prior["_strategy"]
    target_strategy = through_target["_strategy"]

    if prior_strategy.orders:
        raise AssertionError("A pending pre-session order needs separate execution analysis.")
    if not prior_strategy.position.is_long or not target_strategy.position.is_long:
        raise AssertionError("The expected continuous long position was not present.")
    if len(prior_strategy.trades) != 1 or len(target_strategy.trades) != 1:
        raise AssertionError("Expected one continuing open position.")

    prior_trade = prior_strategy.trades[0]
    trade = target_strategy.trades[0]
    if prior_trade.entry_time != trade.entry_time or prior_trade.size != trade.size:
        raise AssertionError("The position changed during the target session.")

    entry_date = pd.Timestamp(trade.entry_time)
    entry_bar = prices.index.get_loc(entry_date)
    signal_date = prices.index[entry_bar - 1]
    fast = prices["Close"].rolling(FAST_DAYS).mean()
    slow = prices["Close"].rolling(SLOW_DAYS).mean()
    if not (
        fast.iloc[entry_bar - 2] < slow.iloc[entry_bar - 2]
        and fast.iloc[entry_bar - 1] > slow.iloc[entry_bar - 1]
    ):
        raise AssertionError("The position was not entered after an upward crossover.")

    prior_equity = float(prior["_equity_curve"].loc[PREVIOUS_DAY, "Equity"])
    target_prior_equity = float(through_target["_equity_curve"].loc[PREVIOUS_DAY, "Equity"])
    target_equity = float(through_target["_equity_curve"].loc[TARGET_DAY, "Equity"])
    expected_change = trade.size * (
        prices.loc[TARGET_DAY, "Close"] - prices.loc[PREVIOUS_DAY, "Close"]
    )
    if not np.isclose(prior_equity, target_prior_equity, rtol=0, atol=0.01):
        raise AssertionError("Adding the next day changed the prior-day portfolio value.")
    if not np.isclose(target_equity - prior_equity, expected_change, rtol=0, atol=0.01):
        raise AssertionError("The target-day portfolio change did not reconcile.")

    previous_close = float(prices.loc[PREVIOUS_DAY, "Close"])
    target_open = float(prices.loc[TARGET_DAY, "Open"])
    target_close = float(prices.loc[TARGET_DAY, "Close"])
    summary = {
        "index": "Nifty 50; an index is not itself directly tradable",
        "analysis_start": str(START.date()),
        "target_date": str(TARGET_DAY.date()),
        "rule": "5-day moving average crossing the 20-day moving average",
        "signal_date": str(signal_date.date()),
        "simulated_entry_date": str(entry_date.date()),
        "simulated_entry_index_level": round(float(trade.entry_price), 2),
        "position_before_target": "long",
        "pending_order_before_target": False,
        "five_day_average_at_previous_close": round(float(fast.loc[PREVIOUS_DAY]), 2),
        "twenty_day_average_at_previous_close": round(float(slow.loc[PREVIOUS_DAY]), 2),
        "previous_close": previous_close,
        "target_open": target_open,
        "target_close": target_close,
        "index_close_to_close_change_percent": round((target_close / previous_close - 1) * 100, 4),
        "scope": "One historical day, not a prediction accuracy estimate.",
        "sources": [
            "https://finance.yahoo.com/quote/%5ENSEI/history/",
            "https://archives.nseindia.com/content/indices/ind_close_all_04112026.csv",
            "https://archives.nseindia.com/content/indices/ind_close_all_05112026.csv",
            "https://archives.nseindia.com/content/indices/ind_close_all_19102026.csv",
            "https://archives.nseindia.com/content/indices/ind_close_all_21102026.csv",
        ],
    }
    prices.to_csv(ROOT / "nifty_ohlc_2026-09-01_to_2026-11-05.csv", index_label="Date")
    (ROOT / "nifty_2026-11-05_result.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    print("\nThe open position is intentional; the index is marked to market, not sold.")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
