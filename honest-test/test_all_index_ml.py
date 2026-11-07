"""Focused tests for the all-index historical direction experiment."""

import unittest

import numpy as np
import pandas as pd

from compare_all_index_ml import (
    TEST_START,
    VALIDATION_START,
    clean_history,
    evaluate_index,
    samples,
    temporal_splits,
)
from collect_all_index_history import verify_report
from honest_test import evaluate
from ml_test import FEE, make_dataset, portfolio_return, score


class DirectionExperimentTests(unittest.TestCase):
    def setUp(self):
        dates = pd.bdate_range("2019-01-01", periods=300)
        values = 100 + np.arange(len(dates), dtype=float) * 0.1
        self.prices = pd.DataFrame(
            {"Open": values, "High": values + 1, "Low": values - 1, "Close": values + 0.2},
            index=dates,
        )

    def test_features_do_not_use_future_prices(self):
        features, _, _ = make_dataset(self.prices)
        day = self.prices.index[220]
        prefix_features, _, _ = make_dataset(self.prices.loc[:day])
        pd.testing.assert_series_equal(features.loc[day], prefix_features.loc[day])

    def test_report_date_accepts_only_formats_matching_requested_day(self):
        header = "Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value\n"
        names = ["Nifty 50"] + [f"Index {i}" for i in range(19)]
        body = "".join(f"{name},04-06-2023,1,1,1,1\n" for name in names)
        report = (header + body).encode("utf-8")
        self.assertEqual(verify_report(report, "2023-04-06"), (20, "%m-%d-%Y"))
        with self.assertRaises(ValueError):
            verify_report(report, "2023-04-05")

    def test_label_uses_the_two_following_opens(self):
        _, rows = samples(self.prices)
        day = rows.index[0]
        loc = self.prices.index.get_loc(day)
        self.assertEqual(rows.loc[day, "entry_date"], self.prices.index[loc + 1])
        self.assertEqual(rows.loc[day, "outcome_date"], self.prices.index[loc + 2])
        expected = self.prices["Open"].iloc[loc + 2] / self.prices["Open"].iloc[loc + 1] - 1
        self.assertAlmostEqual(rows.loc[day, "future_return"], expected)

    def test_incomplete_history_is_trimmed_without_filling(self):
        dates = pd.bdate_range("2022-01-03", periods=6)
        raw = pd.DataFrame(
            {"Open": [1.0] * 5, "High": [2.0] * 5, "Low": [0.5] * 5, "Close": [1.0] * 5},
            index=dates.delete(1),
        )
        raw.loc[dates[3], "Open"] = np.nan
        clean, detail = clean_history(raw, dates)
        self.assertTrue(clean.index.equals(dates[4:]))
        self.assertEqual(detail["unusable_sessions"], 2)
        self.assertEqual(detail["discarded_earlier_sessions"], 4)

    def test_no_training_labels_cross_split_boundaries(self):
        dates = pd.bdate_range("2020-12-20", "2023-01-10")
        rows = pd.DataFrame(
            {"outcome_date": pd.Series(dates, index=dates).shift(-2)}, index=dates
        ).dropna()
        training, fit, validation = temporal_splits(rows)
        self.assertLess(training["outcome_date"].max(), TEST_START)
        self.assertLess(fit["outcome_date"].max(), VALIDATION_START)
        self.assertGreaterEqual(validation.index.min(), VALIDATION_START)
        self.assertTrue((validation["outcome_date"] < TEST_START).all())

    def test_always_up_accuracy_and_two_sided_hold_fees(self):
        dates = pd.date_range("2023-01-01", periods=3)
        returns = pd.Series([0.1, -0.05, 0.02], index=dates)
        truth = pd.Series([1, 0, 1], index=dates)
        probability = pd.Series([0.8, 0.8, 0.8], index=dates)
        result = score(truth, returns, probability)
        expected_hold = ((1 + returns).prod() * (1 - FEE) / (1 + FEE) - 1) * 100
        self.assertEqual(result["accuracy_percent"], 66.67)
        self.assertEqual(result["always_up_baseline_percent"], 66.67)
        self.assertEqual(result["buy_hold_return_percent"], round(expected_hold, 1))
        self.assertAlmostEqual(result["long_or_cash_return_percent_unrounded"], expected_hold)
        self.assertAlmostEqual(result["buy_hold_return_percent_unrounded"], expected_hold)

    def test_fee_is_charged_on_actual_entry_and_exit(self):
        positions = np.array([1, 0, 1])
        returns = np.array([0.1, -0.05, 0.02])
        expected = (((1 + 0.1) * (1 + 0.02) * ((1 - FEE) / (1 + FEE)) ** 2) - 1) * 100
        self.assertAlmostEqual(portfolio_return(positions, returns), expected)

    def test_rule_test_excludes_labels_crossing_year_boundary(self):
        dates = pd.bdate_range("2022-12-27", "2023-01-06")
        prices = pd.DataFrame({"Open": 100 + np.arange(len(dates))}, index=dates)
        signal = pd.Series(True, index=dates)
        result = evaluate(prices, signal, "2022-01-01", "2022-12-31")
        self.assertEqual(result["days"], 2)
        self.assertAlmostEqual(result["strategy_return_percent"], result["buy_hold_return_percent"])

    def test_selective_prediction_reports_actual_coverage(self):
        dates = pd.date_range("2023-01-01", periods=3)
        returns = pd.Series([0.1, -0.05, 0.02], index=dates)
        truth = pd.Series([1, 0, 1], index=dates)
        probability = pd.Series([0.8, np.nan, 0.8], index=dates)
        result = score(truth, returns, probability)
        self.assertEqual(result["predicted_sessions"], 2)
        self.assertEqual(result["prediction_coverage_percent"], 66.67)
        self.assertEqual(result["accuracy_percent"], 100.0)

    def test_per_index_output_uses_forward_outcome_dates(self):
        dates = pd.bdate_range("2021-01-01", periods=800)
        values = 100 + np.arange(len(dates), dtype=float) * 0.1
        prices = pd.DataFrame(
            {"Open": values, "High": values + 1, "Low": values - 1, "Close": values + 0.2},
            index=dates,
        )
        features, _, _ = make_dataset(prices)
        model = (
            pd.Series(0.0, index=features.columns),
            pd.Series(1.0, index=features.columns),
            np.r_[10.0, np.zeros(len(features.columns))],
        )
        result, table = evaluate_index("test", prices, model, features.columns)
        self.assertEqual(result["accuracy_percent"], 100.0)
        self.assertEqual(result["always_up_accuracy_percent"], 100.0)
        self.assertTrue((table["signal_date"] < table["entry_date"]).all())
        self.assertTrue((table["entry_date"] < table["outcome_date"]).all())


if __name__ == "__main__":
    unittest.main()
