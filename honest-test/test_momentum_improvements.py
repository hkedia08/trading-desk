import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import momentum_improvements

from momentum_improvements import (
    buffered_holdings,
    decode_history,
    dual_weights,
    etf_targets,
    liquid_rank,
    simulate,
    stock_features,
    stock_targets,
    unresolved_flags,
)


class ImprovementTests(unittest.TestCase):
    def stock_panel(self):
        dates = pd.bdate_range("2021-01-04", periods=700)
        names = [f"S{i:03d}" for i in range(520)]
        t = np.arange(len(dates))
        close = pd.DataFrame(
            {name: 20 * np.exp(.0001 * (i % 10 + 1) * t + .005 * np.sin(t))
             for i, name in enumerate(names)}, index=dates
        )
        volume = pd.DataFrame(2_000_000., index=dates, columns=names)
        flags = pd.DataFrame(False, index=dates, columns=names)
        return dates, close, volume, flags

    def test_quality_excludes_price_volatility_and_trailing_jump(self):
        dates, close, volume, flags = self.stock_panel()
        features = stock_features(close, close, volume, flags)
        date = dates[-1]
        features["close"].at[date, "S519"] = 9.
        features["vol63"].at[date, "S518"] = .81
        features["jump253"].at[date, "S517"] = True
        rank, counts = liquid_rank(features, date)
        self.assertNotIn("S519", rank.index)
        self.assertNotIn("S518", rank.index)
        self.assertNotIn("S517", rank.index)
        self.assertEqual(counts["top_liquidity_universe"], 500)
        self.assertLess(counts["data_quality_pass"], 500)

    def test_flag_expires_and_future_flags_do_not_change_prior_rank(self):
        dates, close, volume, flags = self.stock_panel()
        flags.at[dates[280], "S519"] = True
        features = stock_features(close, close, volume, flags)
        self.assertTrue(features["jump253"].at[dates[532], "S519"])
        self.assertFalse(features["jump253"].at[dates[533], "S519"])
        original = liquid_rank(features, dates[500])[0]
        flags.at[dates[600], "S518"] = True
        changed = liquid_rank(stock_features(close, close, volume, flags), dates[500])[0]
        pd.testing.assert_series_equal(original, changed)

    def test_buffer_keeps_top100_incumbents_and_fills_best_new_names(self):
        rank = pd.Series(np.arange(120, 0, -1), index=[f"S{i:03d}" for i in range(120)])
        previous = [f"S{i:03d}" for i in range(50, 100)]
        selected = buffered_holdings(rank, previous)
        self.assertEqual(len(selected), 50)
        self.assertEqual(selected, previous)
        selected = buffered_holdings(rank, [*previous[:-1], "S119"])
        self.assertNotIn("S119", selected)
        self.assertIn("S000", selected)
        self.assertEqual(len(selected), 50)

    def test_dual_momentum_defensive_and_partial_switch(self):
        self.assertEqual(dual_weights(pd.Series({"BIL": .03, "SPY": .02, "QQQ": -.1})), {"BIL": 1.})
        weights = dual_weights(pd.Series({"BIL": .03, "SPY": .04, "QQQ": .02, "IWM": .03}))
        self.assertAlmostEqual(weights["SPY"], 1 / 3)
        self.assertAlmostEqual(weights["BIL"], 2 / 3)
        winners = dual_weights(pd.Series({"BIL": .0, "SPY": .1, "QQQ": .3, "IWM": .2, "TLT": .01}))
        self.assertEqual(set(winners), {"SPY", "QQQ", "IWM"})
        self.assertAlmostEqual(sum(winners.values()), 1.)

    def test_targets_and_fills_use_prior_close_not_next_open(self):
        dates, close, volume, flags = self.stock_panel()
        features = stock_features(close, close, volume, flags)
        targets, _ = stock_targets(features, dates, spy_close=close.iloc[:, 0])
        first = next(position for position in sorted(targets) if dates[position] >= pd.Timestamp("2022-12-01"))
        altered = close.copy()
        altered.iloc[first:] *= 10
        changed, _ = stock_targets(
            stock_features(altered, altered, volume, flags), dates, spy_close=altered.iloc[:, 0]
        )
        self.assertEqual(targets[first], changed[first])
        costs = pd.DataFrame(.0005, index=dates, columns=close.columns)
        _, trades = simulate(close, close * 1.01, targets, costs, "2022-12-01")
        self.assertTrue(all(row["date"] > row["signal_date"] for row in trades))
        buy = next(row for row in trades if row["action"] == "BUY")
        self.assertAlmostEqual(buy["fill_price"], close.at[pd.Timestamp(buy["date"]), buy["symbol"]] * 1.01)

    def test_decode_adjusts_open_and_excludes_cached_unfinished_bar(self):
        envelope = {
            "symbol": "TEST", "fetched_at_utc": "2026-11-06T19:00:00+00:00",
            "result": {
                "timestamp": [int(pd.Timestamp(f"2026-11-0{day}T14:30:00Z").timestamp()) for day in (4, 5, 6)],
                "indicators": {
                    "quote": [{"open": [10, 20, 30], "close": [10, 20, 30], "volume": [1000, 1000, 1000]}],
                    "adjclose": [{"adjclose": [9, 19, 29]}],
                },
            },
        }
        frame, _ = decode_history(envelope)
        self.assertEqual(len(frame), 2)
        self.assertEqual(frame["AdjustedOpen"].tolist(), [9, 19])
        self.assertEqual(frame["Close"].tolist(), [10, 20])
        envelope["result"]["meta"] = {"dataGranularity": "1mo"}
        with self.assertRaisesRegex(ValueError, "not daily"):
            decode_history(envelope)

    def test_core_satellite_accounts_for_monthly_trades_not_equity_average(self):
        dates = pd.bdate_range("2022-11-01", periods=70)
        close = pd.DataFrame({"SPY": np.linspace(100, 110, 70),
                              "S": np.linspace(100, 80, 70)}, index=dates)
        targets = {
            22: {"signal_date": dates[21], "weights": {"SPY": .8, "S": .2}},
            44: {"signal_date": dates[43], "weights": {"SPY": .8, "S": .2}},
        }
        costs = pd.DataFrame(.001, index=dates, columns=close.columns)
        daily, trades = simulate(close, close, targets, costs, dates[22])
        self.assertEqual(sum(row["action"] == "REBALANCE" for row in trades), 2)
        self.assertGreater(sum(row["fee"] for row in daily), 0)
        self.assertTrue(all(row["gross_exposure_percent"] <= 100.000001 for row in daily))

    def test_etf_switching_has_no_future_data_or_preinception_backfill(self):
        from momentum_improvements import ETF_SYMBOLS

        dates = pd.bdate_range("2020-01-02", periods=400)
        closes = pd.DataFrame(
            {symbol: np.exp(np.arange(400) * (.001 if symbol != "BIL" else .0001)) * 100
             for symbol in ETF_SYMBOLS}, index=dates
        )
        closes.loc[:dates[300], "XLC"] = np.nan
        targets = etf_targets(closes)
        first = min(targets)
        self.assertNotIn("XLC", targets[first]["weights"])
        self.assertNotIn("RSP", targets[first]["weights"])
        self.assertAlmostEqual(sum(targets[first]["weights"].values()), 1.)
        changed = closes.copy()
        changed.iloc[first:] *= 5
        self.assertEqual(targets[first], etf_targets(changed)[first])
        self.assertEqual(targets[first]["signal_date"], dates[first - 1])

    def test_dated_unresolved_filter_does_not_blacklist_future_events(self):
        dates = pd.bdate_range("2020-01-02", periods=4)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.csv"
            path.write_text("symbol,date,close_return\nAAA,2020-01-06,0.6\n", encoding="utf-8")
            flags = unresolved_flags(dates, ["AAA", "BBB"], path)
        self.assertFalse(flags.loc["2020-01-03", "AAA"])
        self.assertTrue(flags.loc["2020-01-06", "AAA"])
        self.assertFalse(flags["BBB"].any())

    def test_annual_metrics_chain_capital_and_yearly_costs(self):
        daily = [
            {"date": "2022-12-29", "equity": 90_000., "gross_exposure_percent": 100.},
            {"date": "2022-12-30", "equity": 99_000., "gross_exposure_percent": 100.},
            {"date": "2023-01-03", "equity": 108_900., "gross_exposure_percent": 50.},
            {"date": "2023-01-04", "equity": 103_455., "gross_exposure_percent": 50.},
        ]
        trades = [
            {"date": "2022-12-29", "action": "BUY", "estimated_fee": 3., "turnover": 1.},
            {"date": "2023-01-03", "action": "SELL", "estimated_fee": 4., "turnover": .5},
        ]
        rows = momentum_improvements.detailed_annual_rows(daily, trades, 11, .03)
        self.assertAlmostEqual(rows[0]["return_percent"], -1.)
        self.assertAlmostEqual(rows[1]["return_percent"], 4.5)
        self.assertEqual([row["estimated_transaction_costs"] for row in rows], [3., 4.])
        self.assertEqual([row["average_gross_exposure_percent"] for row in rows], [100., 50.])
        self.assertTrue(all(row["trials_tested"] == 11 for row in rows))

    def test_full_report_keeps_bases_benchmarks_and_trial_count(self):
        dates, closes, volumes, flags = self.stock_panel()
        prior = {"closes": closes, "volumes": volumes}
        stock_histories = {
            name: pd.DataFrame(
                {"Open": closes[name], "Close": closes[name], "Volume": volumes[name],
                 "AdjustedOpen": closes[name] * .98, "AdjustedClose": closes[name] * .98}
            )
            for name in closes.columns
        }
        etfs = {
            name: pd.DataFrame(
                {"Open": closes.iloc[:, 0], "Close": closes.iloc[:, 0],
                 "Volume": volumes.iloc[:, 0], "AdjustedOpen": closes.iloc[:, 0],
                 "AdjustedClose": closes.iloc[:, 0]}
            )
            for name in momentum_improvements.ETF_SYMBOLS
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            legacy = {"performance": {
                "12-1 momentum top decile, inverse volatility": {"sharpe_ratio": -.03},
                "Same momentum, no drawdown breaker": {"sharpe_ratio": .2},
            }}
            for filename in ("summary.json", "legacy_permanent_lock_summary.json"):
                (output / filename).write_text(json.dumps(legacy), encoding="utf-8")
            with patch.object(momentum_improvements, "OUTPUT", output / "new"), patch.object(
                momentum_improvements, "PRIOR_OUTPUT", output
            ), patch.object(
                momentum_improvements, "load_market_data",
                return_value=(prior, closes, closes.iloc[:, 0], [], output / "scan.csv", list(closes.columns))
            ), patch.object(
                momentum_improvements, "unresolved_flags", return_value=flags
            ), patch.object(
                momentum_improvements, "fetch_many",
                side_effect=[(etfs, [], {}), (stock_histories, [], {})]
            ):
                summary = momentum_improvements.run()
            self.assertEqual(summary["trials_tested"], 11)
            self.assertEqual(len(summary["performance"]), 18)
            for basis in ("total_return_proxy", "price_only"):
                for name in ("liquid_stock_momentum", "liquid_stock_spy_regime", "core80_satellite20", "etf_dual_momentum"):
                    result = summary["performance"][f"{basis}_{name}_stock_period"]
                    self.assertEqual(result["dsr"]["trials_tested"], 11)
                for name in ("SPY_buy_hold", "RSP_buy_hold"):
                    self.assertIn(f"{basis}_{name}_etf_long", summary["performance"])
            report = output / "new"
            self.assertTrue((report / "annual_walk_forward.csv").exists())
            before = {path.name: path.read_bytes() for path in report.iterdir()
                      if path.name != "annual_walk_forward.csv"}
            momentum_improvements.refresh_annual_report(report)
            after = {path.name: path.read_bytes() for path in report.iterdir()
                     if path.name != "annual_walk_forward.csv"}
            self.assertEqual(before, after)
            annual = pd.read_csv(report / "annual_walk_forward.csv")
            for identifier, result in summary["performance"].items():
                basis = "total_return_proxy" if identifier.startswith("total_return_proxy_") else "price_only"
                period = "stock_period" if identifier.endswith("_stock_period") else "etf_long"
                name = identifier[len(basis) + 1:-(len(period) + 1)]
                rows = annual.loc[(annual["basis"] == basis) & (annual["portfolio"] == name)
                                  & (annual["period"] == period)]
                self.assertAlmostEqual(
                    (np.prod(1 + rows["return_percent"] / 100) - 1) * 100,
                    result["cumulative_return_percent"],
                )
                self.assertAlmostEqual(rows["estimated_transaction_costs"].sum(),
                                       result["estimated_transaction_costs"])

    def test_mixed_frozen_names_remain_cash_funded_when_fees_change_budget(self):
        from momentum_portfolio import _execute_weights

        rng = np.random.default_rng(123)
        names = [f"S{i:03d}" for i in range(50)]
        units = dict(zip(names, rng.uniform(10, 50, 50)))
        frozen = set(names[:3])
        opens = {name: np.nan if name in frozen else float(rng.uniform(20, 200)) for name in names}
        marks = dict(zip(names, rng.uniform(20, 200, 50)))
        rates = dict(zip(names, rng.choice([.0005, .001, .0025, .005], 50)))
        targets = {name: .02 for name in names}
        initial = sum(units[name] * (marks[name] if name in frozen else opens[name]) for name in names)
        cash, new_units, fee, _, trades = _execute_weights(
            0., units, targets, opens, marks, rates
        )
        self.assertGreaterEqual(cash, -1e-8)
        for name in frozen:
            self.assertEqual(new_units[name], units[name])
        marked = sum(new_units[name] * (marks[name] if name in frozen else opens[name]) for name in new_units)
        self.assertAlmostEqual(cash + marked + fee, initial, places=6)
        self.assertAlmostEqual(fee, sum(trade["estimated_fee"] for trade in trades), places=6)


if __name__ == "__main__":
    unittest.main()
