"""Run an offline trading demonstration on entirely fictional stock prices."""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backtesting.py"))

from backtesting import Backtest, Strategy
from backtesting.lib import crossover


STARTING_CASH = 100_000
COMMISSION = 0.0005
PERIODS = 200
SEED = 42
FAST_DAYS = 5
SLOW_DAYS = 20


def fictional_prices():
    rng = np.random.default_rng(SEED)
    closes = np.round(100 * np.exp(np.cumsum(rng.normal(0.0002, 0.012, PERIODS))), 2)
    previous_closes = np.concatenate(([100.0], closes[:-1]))
    opens = np.round(previous_closes * (1 + rng.normal(0, 0.002, PERIODS)), 2)
    highs = np.round(np.maximum(opens, closes) * (1 + rng.uniform(0.002, 0.01, PERIODS)), 2)
    lows = np.round(np.minimum(opens, closes) * (1 - rng.uniform(0.002, 0.01, PERIODS)), 2)
    return pd.DataFrame(
        {
            "Open": opens,
            "High": highs,
            "Low": lows,
            "Close": closes,
            "Volume": rng.integers(10_000, 100_000, PERIODS),
        },
        index=pd.date_range("2025-01-06", periods=PERIODS, freq="B", name="Date"),
    )


def moving_average(values, days):
    return pd.Series(values).rolling(days).mean().to_numpy()


def liquidate_at_end(strategy):
    # Submit the final liquidation one bar early, so it fills at the next open.
    if len(strategy.data) == PERIODS - 1:
        if strategy.position:
            strategy.position.close()
        return True
    return len(strategy.data) >= PERIODS


class MovingAverageCross(Strategy):
    liquidate_end = True

    def init(self):
        self.fast = self.I(moving_average, self.data.Close, FAST_DAYS)
        self.slow = self.I(moving_average, self.data.Close, SLOW_DAYS)

    def next(self):
        if self.liquidate_end and liquidate_at_end(self):
            return
        if not self.position and crossover(self.fast, self.slow):
            self.buy()
        elif self.position and crossover(self.slow, self.fast):
            self.position.close()


class BuyAndHold(Strategy):
    def init(self):
        # Match the moving-average strategy's initial observation period.
        self.warmup = self.I(moving_average, self.data.Close, SLOW_DAYS)

    def next(self):
        if liquidate_at_end(self):
            return
        if not self.position:
            self.buy()


def run_strategy(prices, strategy):
    return Backtest(
        prices,
        strategy,
        cash=STARTING_CASH,
        commission=COMMISSION,
        spread=0,
        margin=1,
        trade_on_close=False,
        exclusive_orders=True,
        finalize_trades=False,
    ).run()


def verify_results(prices, stats, check_crossovers):
    trades = stats["_trades"]
    if trades.empty:
        raise RuntimeError("The simulation produced no completed trades.")

    fast = prices["Close"].rolling(FAST_DAYS).mean()
    slow = prices["Close"].rolling(SLOW_DAYS).mean()
    for trade in trades.itertuples():
        entry_bar, exit_bar = int(trade.EntryBar), int(trade.ExitBar)
        if trade.Size <= 0 or entry_bar >= exit_bar:
            raise AssertionError("Expected a long trade with entry before exit.")
        if not np.isclose(trade.EntryPrice, prices["Open"].iloc[entry_bar]):
            raise AssertionError("The entry did not fill at the next bar's open.")
        if not np.isclose(trade.ExitPrice, prices["Open"].iloc[exit_bar]):
            raise AssertionError("The exit did not fill at the next bar's open.")
        fee = trade.Size * (trade.EntryPrice + trade.ExitPrice) * COMMISSION
        profit = trade.Size * (trade.ExitPrice - trade.EntryPrice) - fee
        if not np.isclose(trade.Commission, fee) or not np.isclose(trade.PnL, profit):
            raise AssertionError("Trade fees or net profit did not reconcile.")
        if check_crossovers:
            signal_bar = entry_bar - 1
            if not (
                fast.iloc[signal_bar - 1] < slow.iloc[signal_bar - 1]
                and fast.iloc[signal_bar] > slow.iloc[signal_bar]
            ):
                raise AssertionError("A buy was not preceded by an upward crossover.")
            if exit_bar != PERIODS - 1:
                signal_bar = exit_bar - 1
                if not (
                    fast.iloc[signal_bar - 1] > slow.iloc[signal_bar - 1]
                    and fast.iloc[signal_bar] < slow.iloc[signal_bar]
                ):
                    raise AssertionError("A sale was not preceded by a downward crossover.")

    ending_cash = float(stats["Equity Final [$]"])
    if not np.isclose(ending_cash, STARTING_CASH + trades["PnL"].sum()):
        raise AssertionError("The final portfolio value did not reconcile with closed trades.")


def summary_for(stats):
    trades = stats["_trades"]
    final_value = float(stats["Equity Final [$]"])
    return {
        "final_value_rs": round(final_value, 2),
        "profit_or_loss_rs": round(final_value - STARTING_CASH, 2),
        "return_percent": round((final_value / STARTING_CASH - 1) * 100, 2),
        "completed_trades": int(len(trades)),
        "commission_rs": round(float(trades["Commission"].sum()), 2),
        "max_drawdown_percent": round(float(stats["Max. Drawdown [%]"]), 2),
    }


def main():
    prices = fictional_prices()
    if (
        not np.isfinite(prices.to_numpy(dtype=float)).all()
        or (prices["Low"] <= 0).any()
        or (prices["High"] < prices[["Open", "Close"]].max(axis=1)).any()
        or (prices["Low"] > prices[["Open", "Close"]].min(axis=1)).any()
    ):
        raise AssertionError("Invalid fictional price data.")

    strategy = run_strategy(prices, MovingAverageCross)
    benchmark = run_strategy(prices, BuyAndHold)
    verify_results(prices, strategy, check_crossovers=True)
    verify_results(prices, benchmark, check_crossovers=False)

    prices.to_csv(ROOT / "fictional_prices.csv")
    columns = [
        "EntryTime", "ExitTime", "Size", "EntryPrice", "ExitPrice", "Commission", "PnL"
    ]
    for stats, filename in (
        (strategy, "strategy_trades.csv"),
        (benchmark, "buy_and_hold_trades.csv"),
    ):
        ledger = stats["_trades"][columns].copy()
        money_columns = ["EntryPrice", "ExitPrice", "Commission", "PnL"]
        ledger[money_columns] = ledger[money_columns].round(2)
        ledger.to_csv(ROOT / filename, index=False)

    summary = {
        "data": "Entirely fictional prices; weekdays are not an exchange calendar.",
        "seed": SEED,
        "starting_cash_rs": STARTING_CASH,
        "commission_per_side_percent": COMMISSION * 100,
        "execution": "Signals at close; orders fill at next bar's open.",
        "final_liquidation": "Any remaining position is sold at the last bar's open.",
        "excluded_costs": "Taxes, slippage and bid-ask spread.",
        "moving_average_strategy": summary_for(strategy),
        "buy_and_hold": summary_for(benchmark),
    }
    (ROOT / "results.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    first = strategy["_trades"].iloc[0]
    print("\nFICTIONAL STOCK - NOT REAL MARKET DATA")
    print(f"Starting money: Rs {STARTING_CASH:,.2f}")
    print(f"Moving-average strategy: {json.dumps(summary['moving_average_strategy'])}")
    print(f"Buy-and-hold comparison: {json.dumps(summary['buy_and_hold'])}")
    print(
        f"First simulated trade: buy {int(first['Size'])} shares on "
        f"{first['EntryTime'].date()} at Rs {first['EntryPrice']:.2f}; sell on "
        f"{first['ExitTime'].date()} at Rs {first['ExitPrice']:.2f}; "
        f"net P/L Rs {first['PnL']:.2f}."
    )
    print("Outputs: fictional_prices.csv, strategy_trades.csv, buy_and_hold_trades.csv, results.json")


if __name__ == "__main__":
    main()
