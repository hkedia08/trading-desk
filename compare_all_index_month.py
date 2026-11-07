"""Compare a fixed crossover rule on the 25 previously explored indexes."""

import hashlib
import json
import math
import warnings
from unittest.mock import patch

import numpy as np
import pandas as pd

from demo import COMMISSION, ROOT, STARTING_CASH
from check_nifty_month_2026_11_05 import MonthlyBuyAndHold, MonthlyMovingAverageCross
from backtesting import Backtest
from backtesting.lib import FractionalBacktest


OUTPUT = ROOT / "all-index-month"
CUTOFF = pd.Timestamp("2026-10-05")
START = pd.Timestamp("2026-10-06")
END = pd.Timestamp("2026-11-05")
UNIVERSE = [
    ("NIFTY 50", "Nifty 50"),
    ("NIFTY Next 50", "Nifty Next 50"),
    ("NIFTY 100", "Nifty 100"),
    ("NIFTY 200", "Nifty 200"),
    ("NIFTY Midcap 150", "Nifty Midcap 150"),
    ("NIFTY Smallcap 250", "Nifty Smallcap 250"),
    ("NIFTY 500", "Nifty 500"),
    ("NIFTY Microcap 250", "Nifty Microcap 250"),
    ("NIFTY Total Market", "Nifty Total Market"),
    ("SENSEX", "SENSEX"),
    ("NIFTY Bank", "Nifty Bank"),
    ("NIFTY PSU Bank", "Nifty PSU Bank"),
    ("NIFTY Private Bank", "Nifty Private Bank"),
    ("NIFTY Financial Services", "Nifty Financial Services"),
    ("NIFTY IT", "Nifty IT"),
    ("NIFTY Auto", "Nifty Auto"),
    ("NIFTY Pharma", "Nifty Pharma"),
    ("NIFTY Healthcare", "Nifty Healthcare Index"),
    ("NIFTY FMCG", "Nifty FMCG"),
    ("NIFTY Metal", "Nifty Metal"),
    ("NIFTY Realty", "Nifty Realty"),
    ("NIFTY Energy", "Nifty Energy"),
    ("NIFTY Oil and Gas", "Nifty Oil & Gas"),
    ("NIFTY Media", "Nifty Media"),
    ("NIFTY Consumer Durables", "Nifty Consumer Durables"),
]


class FixedMonthCross(MonthlyMovingAverageCross):
    liquidate_end = False


def key(name):
    return " ".join(name.casefold().split())


def load_universe():
    manifest = json.loads((OUTPUT / "source_manifest.json").read_text(encoding="utf-8"))
    sessions = pd.DatetimeIndex(pd.to_datetime(manifest["sessions"]))
    frames = []
    sensex = None
    for source in manifest["sources"]:
        path = ROOT / source["path"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != source["sha256"]:
            raise ValueError(f"Source checksum changed: {path.name}.")
        data = pd.read_csv(path)
        if source["provider"] == "NSE":
            data["Date"] = pd.to_datetime(data["Index Date"], format="%d-%m-%Y")
            data["Key"] = data["Index Name"].map(key)
            data = data.rename(
                columns={
                    "Open Index Value": "Open",
                    "High Index Value": "High",
                    "Low Index Value": "Low",
                    "Closing Index Value": "Close",
                }
            )
            frames.append(data[["Key", "Date", "Open", "High", "Low", "Close"]])
        else:
            data["Date"] = pd.to_datetime(data["Date"], format="%d-%B-%Y")
            sensex = data.set_index("Date")[["Open", "High", "Low", "Close"]]
    all_nse = pd.concat(frames, ignore_index=True)
    if all_nse.duplicated(["Key", "Date"]).any():
        raise ValueError("Duplicate daily index records.")

    valid, coverage = {}, []
    for label, canonical in UNIVERSE:
        if canonical == "SENSEX":
            prices = sensex
        else:
            prices = all_nse.loc[all_nse["Key"] == key(canonical)].set_index("Date")
            prices = prices[["Open", "High", "Low", "Close"]]
        reason = None
        if prices is None or prices.empty:
            reason = "No official historical series found."
        elif not prices.index.sort_values().equals(sessions):
            reason = "Missing or unexpected sessions; no prices were filled or invented."
        else:
            prices = prices.sort_index().apply(pd.to_numeric, errors="coerce")
            if not np.isfinite(prices.to_numpy()).all():
                reason = "Missing or nonnumeric OHLC values."
            elif (prices <= 0).any().any():
                reason = "Nonpositive index level."
            elif (
                (prices["High"] < prices[["Open", "Close"]].max(axis=1)).any()
                or (prices["Low"] > prices[["Open", "Close"]].min(axis=1)).any()
            ):
                reason = "OHLC bounds are internally inconsistent."
        coverage.append(
            {
                "Index": label,
                "Official_name": canonical,
                "Status": "EXCLUDED" if reason else "TESTED",
                "Reason": reason or "",
                "History_sessions": 0 if prices is None else len(prices),
            }
        )
        if reason:
            print(f"EXCLUDED {label}: {reason}")
        else:
            valid[label] = prices
    return valid, coverage, manifest


def simulate(prices, method, allocation):
    fast = prices["Close"].rolling(5).mean()
    slow = prices["Close"].rolling(20).mean()
    cash, quantity, pending, entry = float(STARTING_CASH), 0.0, None, None
    ledger, curve, rejections = [], [], []
    exposed = 0

    def close_trade(date, price, reason, signal_date):
        nonlocal cash, quantity, entry
        fee = quantity * price * COMMISSION
        trade = {
            **entry,
            "Exit_date": str(date.date()),
            "Exit_price": float(price),
            "Exit_reason": reason,
            "Exit_signal_date": signal_date,
            "Exit_fee": fee,
            "Net_PnL": quantity * (price - entry["Entry_price"]) - entry["Entry_fee"] - fee,
        }
        ledger.append(trade)
        cash += quantity * price - fee
        quantity, entry = 0.0, None

    for index, (date, bar) in enumerate(prices.iterrows()):
        if pending:
            action, signal_date = pending
            pending = None
            if action == "BUY":
                quantity = cash / (bar["Open"] * (1 + COMMISSION))
                if allocation == "whole":
                    quantity = float(math.floor(quantity))
                if quantity <= 0:
                    rejections.append(
                        {"date": str(date.date()), "reason": "Insufficient cash for a whole unit."}
                    )
                else:
                    fee = quantity * bar["Open"] * COMMISSION
                    cash -= quantity * bar["Open"] + fee
                    entry = {
                        "Entry_signal_date": signal_date,
                        "Entry_date": str(date.date()),
                        "Entry_price": float(bar["Open"]),
                        "Quantity": float(quantity),
                        "Entry_fee": float(fee),
                    }
            else:
                close_trade(date, bar["Open"], "Downward crossover", signal_date)

        if date < CUTOFF:
            continue
        curve.append(
            {"Date": str(date.date()), "Gross_equity": float(cash + quantity * bar["Close"])}
        )
        if date >= START and quantity > 0:
            exposed += 1
        if date == prices.index[-1]:
            continue
        if method == "hold":
            if quantity == 0:
                pending = ("BUY", str(date.date()))
        elif index > 0:
            up = fast.iloc[index - 1] < slow.iloc[index - 1] and fast.iloc[index] > slow.iloc[index]
            down = fast.iloc[index - 1] > slow.iloc[index - 1] and fast.iloc[index] < slow.iloc[index]
            if quantity == 0 and up:
                pending = ("BUY", str(date.date()))
            elif quantity > 0 and down:
                pending = ("SELL", str(date.date()))

    open_at_end = quantity > 0
    if open_at_end:
        close_trade(
            prices.index[-1],
            prices["Close"].iloc[-1],
            "Window-end close valuation, not a signal exit",
            "",
        )
    final = cash
    if not math.isclose(sum(t["Net_PnL"] for t in ledger), final - STARTING_CASH, abs_tol=0.0001):
        raise AssertionError("Trade ledger and final account value do not reconcile.")
    equity = pd.Series([c["Gross_equity"] for c in curve], dtype=float)
    equity.iloc[-1] = final
    drawdown = float((equity / equity.cummax() - 1).min() * 100)
    return {
        "ending_equity": final,
        "return_percent": (final / STARTING_CASH - 1) * 100,
        "max_drawdown_percent": drawdown,
        "entries": len(ledger),
        "signal_exits": sum(t["Exit_reason"] == "Downward crossover" for t in ledger),
        "open_at_end": open_at_end,
        "fees": sum(t["Entry_fee"] + t["Exit_fee"] for t in ledger),
        "exposure_percent": exposed / sum(prices.index >= START) * 100,
        "ledger": ledger,
        "curve": curve,
        "rejections": rejections,
    }


def verify_with_library(prices, method, allocation, expected):
    data = prices.assign(Volume=0).copy(deep=True)
    strategy = FixedMonthCross if method == "algo" else MonthlyBuyAndHold
    engine = FractionalBacktest if allocation == "fractional" else Backtest
    scale = 1e-8 if allocation == "fractional" else 1.0
    kwargs = {"fractional_unit": scale} if allocation == "fractional" else {}
    with warnings.catch_warnings(), patch(
        "backtesting.backtesting._tqdm", lambda values, **unused: values
    ):
        warnings.filterwarnings(
            "ignore", message="Some trades remain open at the end of backtest.*", category=UserWarning
        )
        stats = engine(
            data,
            strategy,
            cash=STARTING_CASH,
            commission=COMMISSION,
            spread=0,
            margin=1,
            trade_on_close=False,
            exclusive_orders=True,
            finalize_trades=False,
            **kwargs,
        ).run()
    active = stats["_strategy"].trades
    exit_fee = sum(t.size for t in active) * prices["Close"].iloc[-1] * scale * COMMISSION
    final = float(stats["_equity_curve"]["Equity"].iloc[-1]) - exit_fee
    if abs(final - expected["ending_equity"]) > 0.02:
        raise AssertionError(
            f"{method}/{allocation}: independent engine value {final} != {expected['ending_equity']}."
        )
    if len(stats["_trades"]) + len(active) != expected["entries"]:
        raise AssertionError("Independent engine trade count differs.")


def main():
    OUTPUT.mkdir(exist_ok=True)
    indexes, coverage, manifest = load_universe()
    rows, trades, curves = [], [], []
    for label, prices in indexes.items():
        runs = {}
        for allocation in ("fractional", "whole"):
            for method in ("algo", "hold"):
                result = simulate(prices, method, allocation)
                verify_with_library(prices, method, allocation, result)
                runs[allocation, method] = result
                for trade in result["ledger"]:
                    trades.append({"Index": label, "Allocation": allocation, "Method": method, **trade})
                for value in result["curve"]:
                    curves.append({"Index": label, "Allocation": allocation, "Method": method, **value})
                if result["rejections"]:
                    print(f"ORDER REJECTIONS {label}/{allocation}/{method}: {result['rejections']}")

        # A truncated future must not change any already-observed account value.
        full = runs["fractional", "algo"]
        for date in (pd.Timestamp("2026-10-19"), pd.Timestamp("2026-10-30")):
            prefix = simulate(prices.loc[:date], "algo", "fractional")
            previous = next(c["Gross_equity"] for c in full["curve"] if c["Date"] == str(date.date()))
            if abs(prefix["curve"][-1]["Gross_equity"] - previous) > 0.0001:
                raise AssertionError(f"Look-ahead detected for {label} on {date.date()}.")

        algo, hold = runs["fractional", "algo"], runs["fractional", "hold"]
        original_algo, original_hold = runs["whole", "algo"], runs["whole", "hold"]
        rows.append(
            {
                "Index": label,
                "Algo_return_percent": algo["return_percent"],
                "Hold_return_percent": hold["return_percent"],
                "Algo_minus_hold_percentage_points": algo["return_percent"] - hold["return_percent"],
                "Algo_max_drawdown_percent": algo["max_drawdown_percent"],
                "Hold_max_drawdown_percent": hold["max_drawdown_percent"],
                "Algo_entries": algo["entries"],
                "Algo_signal_exits": algo["signal_exits"],
                "Algo_still_in_position_at_end": algo["open_at_end"],
                "Algo_invested_sessions_percent": algo["exposure_percent"],
                "Algo_final_value_per_100000": algo["ending_equity"],
                "Hold_final_value_per_100000": hold["ending_equity"],
                "Algo_fees": algo["fees"],
                "Hold_fees": hold["fees"],
                "Original_whole_unit_algo_return_percent": original_algo["return_percent"],
                "Original_whole_unit_hold_return_percent": original_hold["return_percent"],
                "Original_whole_unit_algo_final_value": original_algo["ending_equity"],
                "Original_whole_unit_hold_final_value": original_hold["ending_equity"],
            }
        )
        print(
            f"{label}: algo {algo['return_percent']:+.2f}%, hold {hold['return_percent']:+.2f}%, "
            f"entries {algo['entries']}; independent engine verified.",
            flush=True,
        )

    table = pd.DataFrame(rows)
    if table.empty:
        raise RuntimeError("No index met the data requirements.")
    pd.DataFrame(coverage).to_csv(OUTPUT / "coverage.csv", index=False)
    table.round(6).to_csv(OUTPUT / "comparison.csv", index=False)
    trade_table = pd.DataFrame(trades)
    trade_table.round(8).to_csv(OUTPUT / "trade_ledger.csv", index=False)
    trade_table.loc[
        trade_table["Allocation"].eq("fractional") & trade_table["Method"].eq("algo")
    ].round(8).to_csv(OUTPUT / "algo_trades.csv", index=False)
    simple = table[
        [
            "Index",
            "Algo_return_percent",
            "Hold_return_percent",
            "Algo_minus_hold_percentage_points",
            "Algo_entries",
            "Original_whole_unit_algo_return_percent",
            "Original_whole_unit_hold_return_percent",
        ]
    ].round(2)
    simple.to_csv(OUTPUT / "simple_comparison.csv", index=False)
    pd.DataFrame(curves).round(8).to_csv(OUTPUT / "daily_equity.csv", index=False)
    excess = table["Algo_minus_hold_percentage_points"]
    original_excess = (
        table["Original_whole_unit_algo_return_percent"]
        - table["Original_whole_unit_hold_return_percent"]
    )
    summary = {
        "scope": "The 25 Indian indexes in the earlier Indian Indexes & Companies workbook; not all worldwide or all BSE/NSE indexes.",
        "window": "6 October 2026 opening through 5 November 2026 close",
        "history_starts": "1 September 2026; no orders before the 5 October close",
        "requested": len(UNIVERSE),
        "tested": len(table),
        "excluded": [c for c in coverage if c["Status"] == "EXCLUDED"],
        "primary_allocation": "Full-capital fractional notional exposure, no leverage",
        "original_allocation": "Whole index units, preserved in separate columns to reproduce earlier examples",
        "initial_cash_per_separate_test": STARTING_CASH,
        "per_side_commission_percent": COMMISSION * 100,
        "rule": "Strict 5/20-day simple-moving-average crossover; close-based signal, next-session open fill",
        "initial_position": "Cash. Existing trends alone do not trigger a buy without a new crossover.",
        "terminal_valuation": "Final close less an estimated exit fee; not a natural strategy sell signal",
        "algo_positive_count": int((table["Algo_return_percent"] > 0).sum()),
        "algo_negative_count": int((table["Algo_return_percent"] < 0).sum()),
        "algo_zero_count": int((table["Algo_return_percent"] == 0).sum()),
        "beat_hold_count": int((excess > 1e-6).sum()),
        "lagged_hold_count": int((excess < -1e-6).sum()),
        "tied_hold_count": int((excess.abs() <= 1e-6).sum()),
        "original_whole_unit_beat_hold_count": int((original_excess > 1e-6).sum()),
        "original_whole_unit_lagged_hold_count": int((original_excess < -1e-6).sum()),
        "median_algo_return_percent": float(table["Algo_return_percent"].median()),
        "median_hold_return_percent": float(table["Hold_return_percent"].median()),
        "median_excess_percentage_points": float(excess.median()),
        "independent_engine_comparisons_passed": len(table) * 4,
        "causality_prefix_checks_passed": len(table) * 2,
        "source_reports": len(manifest["sources"]),
        "limitations": [
            "Indexes are theoretical benchmarks, not directly tradable securities.",
            "No slippage, bid-ask spread, taxes, financing, fund fees or ETF tracking differences.",
            "Cash earns no interest. All windows and crossover parameters were fixed before this comparison.",
            "These indexes overlap heavily and are not independent statistical samples.",
            "One month cannot establish general profitability, next-day forecasting accuracy or statistical significance.",
            "Separate-account medians and counts are not a combined portfolio return.",
            "Fractional primary results differ from earlier whole-unit examples because arbitrary cash drag is removed.",
        ],
    }
    (OUTPUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\nSUMMARY", json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
