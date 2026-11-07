"""Compare the 5/20-day crossover with buy-and-hold over one month."""

import json
import warnings

import pandas as pd

from check_nifty_2026_11_05 import load_prices
from demo import COMMISSION, FAST_DAYS, ROOT, SLOW_DAYS, STARTING_CASH, MovingAverageCross, moving_average
from backtesting import Backtest, Strategy


START_DATE = pd.Timestamp("2026-10-06")
SIGNAL_CUTOFF = pd.Timestamp("2026-10-05")
END_DATE = pd.Timestamp("2026-11-05")


class MonthlyMovingAverageCross(MovingAverageCross):
    def next(self):
        if self.data.index[-1] < SIGNAL_CUTOFF:
            return
        super().next()


class MonthlyBuyAndHold(Strategy):
    def init(self):
        self.warmup = self.I(moving_average, self.data.Close, SLOW_DAYS)

    def next(self):
        if self.data.index[-1] >= SIGNAL_CUTOFF and not self.position:
            self.buy()


def simulate(prices, strategy):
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


def summarize(stats, prices):
    strategy = stats["_strategy"]
    if stats["_trades"].empty and len(strategy.trades) == 1:
        trade = strategy.trades[0]
        entry_fee = trade.size * trade.entry_price * COMMISSION
        exit_price = float(prices.loc[END_DATE, "Close"])
        exit_fee = trade.size * exit_price * COMMISSION
        ending_equity = float(stats["_equity_curve"].loc[END_DATE, "Equity"]) - exit_fee
        trade_pnl = trade.size * (exit_price - trade.entry_price) - entry_fee - exit_fee
        if abs(ending_equity - STARTING_CASH - trade_pnl) > 0.01:
            raise AssertionError("The closing-price valuation did not reconcile.")
        drawdown_curve = stats["_equity_curve"].loc[SIGNAL_CUTOFF:END_DATE, "Equity"].copy()
        drawdown_curve.iloc[-1] = ending_equity
        drawdown = (drawdown_curve / drawdown_curve.cummax() - 1).min() * 100
        return {
            "ending_equity_rs": round(ending_equity, 2),
            "net_profit_loss_rs": round(ending_equity - STARTING_CASH, 2),
            "return_percent": round((ending_equity / STARTING_CASH - 1) * 100, 2),
            "completed_trades": 1,
            "commission_rs": round(entry_fee + exit_fee, 2),
            "max_drawdown_percent": round(float(drawdown), 2),
            "trades": [
                {
                    "entry_date": str(pd.Timestamp(trade.entry_time).date()),
                    "exit_date": str(END_DATE.date()),
                    "entry_index_level": round(float(trade.entry_price), 2),
                    "exit_index_level": round(exit_price, 2),
                    "net_pnl_rs": round(float(trade_pnl), 2),
                    "commission_rs": round(entry_fee + exit_fee, 2),
                }
            ],
        }

    raise AssertionError(
        "Expected exactly one open position on the final day for each monthly test."
    )


def main():
    prices = load_prices()
    if START_DATE not in prices.index or END_DATE not in prices.index:
        raise ValueError("The chosen one-month window is missing an endpoint.")

    start_index = prices.index.get_loc(START_DATE)
    if start_index == 0:
        raise ValueError("Need the preceding close to make a no-lookahead comparison.")
    entry_open = float(prices.loc[START_DATE, "Open"])
    starting_close = float(prices.iloc[start_index - 1]["Close"])
    ending_close = float(prices.loc[END_DATE, "Close"])

    with warnings.catch_warnings():
        # Open positions are intentional until their close-price valuation.
        warnings.filterwarnings(
            "ignore",
            message="Some trades remain open at the end of backtest.*",
            category=UserWarning,
        )
        strategy_stats = simulate(prices, MonthlyMovingAverageCross)
        benchmark_stats = simulate(prices, MonthlyBuyAndHold)
    strategy_result = summarize(strategy_stats, prices)
    benchmark_result = summarize(benchmark_stats, prices)

    if len(strategy_result["trades"]) != 1:
        raise AssertionError("Expected exactly one completed crossover trade in the window.")
    entry = strategy_result["trades"][0]
    if entry["entry_date"] != "2026-10-21" or entry["exit_date"] != str(END_DATE.date()):
        raise AssertionError(f"Unexpected crossover trade dates: {entry}.")
    if benchmark_result["trades"][0]["entry_date"] != str(START_DATE.date()):
        raise AssertionError("The buy-and-hold comparison did not enter at the window open.")

    result = {
        "instrument": "Nifty 50 index, not directly tradable",
        "measurement_window": "2026-10-06 opening to 2026-11-05 closing",
        "starting_cash_rs": STARTING_CASH,
        "warmup_data_starts": str(prices.index.min().date()),
        "rule": "Enter on a 5-day moving-average cross above the 20-day average; exit on a cross below.",
        "execution": "Signals use completed daily closes and fill at the next session open; final positions are marked/sold at the final close.",
        "commission_per_side_percent": COMMISSION * 100,
        "excluded_costs": ["taxes", "slippage", "bid-ask spread", "fund/ETF tracking error"],
        "nifty_index_change_percent_from_prior_close": round(
            (ending_close / starting_close - 1) * 100, 2
        ),
        "nifty_change_percent_from_window_open": round(
            (ending_close / entry_open - 1) * 100, 2
        ),
        "moving_average_strategy": strategy_result,
        "buy_and_hold": benchmark_result,
        "conclusion_scope": "A single one-month historical window does not establish predictive ability or future profitability.",
        "official_nse_data": [
            "https://archives.nseindia.com/content/indices/ind_close_all_06102026.csv",
            "https://archives.nseindia.com/content/indices/ind_close_all_19102026.csv",
            "https://archives.nseindia.com/content/indices/ind_close_all_21102026.csv",
            "https://archives.nseindia.com/content/indices/ind_close_all_05112026.csv",
        ],
    }

    out = ROOT / "nifty_one_month_2026-10-06_to_2026-11-05.json"
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    closes = prices.loc[START_DATE:END_DATE, ["Open", "High", "Low", "Close"]]
    closes.to_csv(ROOT / "nifty_one_month_2026-10-06_to_2026-11-05.csv", index_label="Date")

    print("One-month paper test: 6 October opening through 5 November closing")
    print(f"Nifty index move: +{result['nifty_change_percent_from_window_open']:.2f}%")
    print(f"5/20 moving average: {json.dumps(strategy_result)}")
    print(f"Buy-and-hold: {json.dumps(benchmark_result)}")
    print("No real security was traded; this is a backtest on the index level.")


if __name__ == "__main__":
    main()
