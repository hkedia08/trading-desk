import unittest

import numpy as np
import pandas as pd

from compare_trend_model import latest_signals, simulate, target_positions


class TrendModelTests(unittest.TestCase):
    def test_signal_is_close_based_and_has_no_lookahead(self):
        dates = pd.bdate_range("2020-01-01", periods=260)
        close = pd.Series(np.linspace(100, 150, len(dates)), index=dates)
        prices = pd.DataFrame(
            {"Open": close, "Close": close, "High": close + 1, "Low": close - 1},
            index=dates,
        )
        before, _ = target_positions(prices)
        changed = prices.copy()
        changed.iloc[-1, changed.columns.get_loc("Close")] = 1.0
        after, _ = target_positions(changed)
        for name in before:
            pd.testing.assert_series_equal(before[name].iloc[:-1], after[name].iloc[:-1])

    def test_entry_is_funded_and_fee_is_charged_on_buy_and_sell(self):
        dates = pd.bdate_range("2024-01-01", periods=3)
        prices = pd.DataFrame(
            {"Open": [100.0, 100.0, 110.0]},
            index=dates,
        )
        target = pd.Series([True, False, False], index=dates)
        result = simulate(prices, target, first_signal=0, fee=0.001, starting_cash=100.0)
        expected = 100 / 1.001 * 1.1 * (1 - 0.001)
        self.assertAlmostEqual(result["ending_equity"], expected)
        self.assertEqual((result["entries"], result["exits"]), (1, 1))
        self.assertGreater(result["fees"], 0)

    def test_holding_cash_and_final_liquidation_reconcile(self):
        dates = pd.bdate_range("2024-01-01", periods=3)
        prices = pd.DataFrame({"Open": [100.0, 200.0, 300.0]}, index=dates)
        target = pd.Series([True, True, True], index=dates)
        result = simulate(prices, target, first_signal=0, fee=0.001, starting_cash=100.0)
        expected = 100 / 1.001 * 1.5 * (1 - 0.001)
        self.assertAlmostEqual(result["ending_equity"], expected)
        self.assertAlmostEqual(result["curve"].iloc[-1], result["ending_equity"])
        self.assertLessEqual(result["ending_equity"], 300.0)
        self.assertLessEqual(result["max_exposure_percent"], 100.0)

    def test_targets_are_binary_and_start_after_full_warmup(self):
        dates = pd.bdate_range("2020-01-01", periods=205)
        close = pd.Series(np.arange(100.0, 305.0), index=dates)
        prices = pd.DataFrame({"Open": close, "Close": close}, index=dates)
        targets, first = target_positions(prices)
        self.assertEqual(first, 199)
        self.assertTrue(all(target.dtype == bool for target in targets.values()))
        self.assertTrue(targets["200-day trend"].iloc[first:].all())

    def test_final_close_signal_does_not_create_instant_round_trip(self):
        dates = pd.bdate_range("2024-01-01", periods=3)
        prices = pd.DataFrame({"Open": [100.0, 100.0, 100.0]}, index=dates)
        target = pd.Series([False, False, True], index=dates)
        result = simulate(prices, target, first_signal=0, fee=0.001, starting_cash=100.0)
        self.assertEqual(result["entries"], 0)
        self.assertEqual(result["exits"], 0)
        self.assertEqual(result["fees"], 0)
        self.assertEqual(result["ending_equity"], 100.0)

    def test_latest_signal_is_reported_as_next_open_paper_action(self):
        dates = pd.bdate_range("2020-01-01", periods=205)
        close = pd.Series(np.arange(100.0, 305.0), index=dates)
        prices = pd.DataFrame({"Open": close, "Close": close}, index=dates)
        report = latest_signals("sample", prices)
        self.assertEqual(report["official_data_through"], dates[-1].strftime("%Y-%m-%d"))
        self.assertEqual(report["200_day_target_at_latest_close"], "INVESTED")
        self.assertEqual(report["200_day_target_action_next_open"], "HOLD")
        self.assertEqual(report["5_20_target_action_next_open"], "STAY_CASH")


if __name__ == "__main__":
    unittest.main()
