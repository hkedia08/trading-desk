"""Reproduce the 2–5 November Nifty 50 paper simulation."""

import json

import pandas as pd

from check_nifty_2026_11_05 import (
    OFFICIAL_DAYS,
    START,
    load_prices,
    run,
)


WEEK_START = pd.Timestamp("2026-10-30")
WEEK = pd.date_range("2026-11-02", "2026-11-05", freq="B")


def main():
    prices = load_prices()
    fast = prices["Close"].rolling(5).mean()
    slow = prices["Close"].rolling(20).mean()
    upward_cross = (fast.shift(1) < slow.shift(1)) & (fast > slow)
    downward_cross = (fast.shift(1) > slow.shift(1)) & (fast < slow)

    previous_run = run(prices.loc[:WEEK_START])
    previous_equity = float(previous_run["_equity_curve"].loc[WEEK_START, "Equity"])
    rows = []

    for day in WEEK:
        day_run = run(prices.loc[:day])
        strategy = day_run["_strategy"]
        if strategy.orders:
            raise AssertionError(f"Unfilled order at the close on {day.date()}.")
        equity = float(day_run["_equity_curve"].loc[day, "Equity"])
        change = float(prices.loc[day, "Close"] / prices["Close"].shift(1).loc[day] - 1)
        position = "long" if strategy.position.is_long else "flat"
        signal = (
            "BUY signal"
            if bool(upward_cross.loc[day])
            else "SELL signal"
            if bool(downward_cross.loc[day])
            else "No new signal"
        )
        if position != "long" or signal != "No new signal":
            raise AssertionError(
                f"Unexpected signal/position on {day.date()}: {signal}, {position}."
            )
        rows.append(
            {
                "date": str(day.date()),
                "nifty_close": round(float(prices.loc[day, "Close"]), 2),
                "nifty_change_percent": round(change * 100, 2),
                "five_day_average": round(float(fast.loc[day]), 2),
                "twenty_day_average": round(float(slow.loc[day]), 2),
                "signal_at_close": signal,
                "paper_position_at_close": position,
                "paper_equity_rs": round(equity, 2),
                "paper_daily_change_rs": round(equity - previous_equity, 2),
                "paper_return_from_week_start_percent": round(
                    (equity / float(previous_run["Equity Final [$]"]) - 1) * 100,
                    2,
                ),
            }
        )
        previous_equity = equity

    start_equity = float(previous_run["Equity Final [$]"])
    final_equity = rows[-1]["paper_equity_rs"]
    summary = {
        "index": "Nifty 50; the index is not directly tradable",
        "data_window_start": str(START.date()),
        "sessions_checked": "2-5 November 2026; 6 November excluded because its session had not opened when requested",
        "rule": "5-day moving average crossing above/below 20-day moving average",
        "starting_simulated_cash_rs": 100000,
        "commission_per_side_percent": 0.05,
        "entry_signal": "19 October close",
        "entry_fill": "21 October open (20 October exchange holiday)",
        "trades_during_checked_week": 0,
        "position_during_checked_week": "Long throughout; no new entry or exit signal",
        "paper_equity_at_2026_10_30_close_rs": round(start_equity, 2),
        "paper_equity_at_2026_11_05_close_rs": round(final_equity, 2),
        "paper_change_during_checked_week_rs": round(final_equity - start_equity, 2),
        "paper_return_during_checked_week_percent": round(
            (final_equity / start_equity - 1) * 100, 2
        ),
        "daily_results": rows,
        "limitations": [
            "The assumed index units are a theoretical proxy; the Nifty 50 itself is not a security.",
            "Taxes, slippage, bid-ask spread, dividends, and real ETF tracking error are excluded.",
            "This is one short historical sample, not a forecast or a reliability test.",
        ],
        "official_nse_reports": [
            f"https://archives.nseindia.com/content/indices/ind_close_all_{day[8:10]}{day[5:7]}{day[0:4]}.csv"
            for day in (*OFFICIAL_DAYS, "2026-10-30")
        ],
    }

    pd.DataFrame(rows).to_csv(
        "nifty_week_2026-11-02_to_2026-11-05.csv", index=False
    )
    with open("nifty_week_2026-11-02_to_2026-11-05.json", "w", encoding="utf-8") as file:
        json.dump(summary, file, indent=2)
        file.write("\n")

    print("\nMonday-Thursday, last fully completed sessions")
    print(pd.DataFrame(rows).to_string(index=False))
    print(
        f"\nWeek start equity: Rs {start_equity:,.2f}; Thursday close: "
        f"Rs {final_equity:,.2f}; simulated change: Rs {final_equity-start_equity:,.2f} "
        f"({(final_equity / start_equity - 1) * 100:.2f}%)."
    )
    print("No strategy entry or exit occurred during these sessions.")
    print("Friday 6 November is excluded; the session had not opened at request time.")


if __name__ == "__main__":
    main()
