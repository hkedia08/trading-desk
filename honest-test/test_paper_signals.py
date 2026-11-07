import csv
import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import paper_signals
from paper_signals import (
    STARTING_CASH,
    apply_target_at_open,
    build_signal_table,
    completed_session_prices,
    signal_action,
)


class PaperSignalTests(unittest.TestCase):
    def test_200_session_rule_and_50_session_context(self):
        dates = pd.bdate_range("2025-01-01", periods=210)
        close = pd.Series(100 + np.arange(210, dtype=float), index=dates)
        prices = pd.DataFrame({"Open": close, "Close": close}, index=dates)
        signals = build_signal_table(prices)

        self.assertTrue(pd.isna(signals["sma_200"].iloc[198]))
        self.assertTrue(pd.isna(signals["target"].iloc[198]))
        self.assertAlmostEqual(signals["sma_50"].iloc[-1], close.iloc[-50:].mean())
        self.assertAlmostEqual(signals["sma_200"].iloc[-1], close.iloc[-200:].mean())
        self.assertTrue(bool(signals["target"].iloc[-1]))

    def test_future_close_cannot_change_earlier_signals(self):
        dates = pd.bdate_range("2025-01-01", periods=260)
        close = pd.Series(200 - np.arange(260, dtype=float) * 0.1, index=dates)
        prices = pd.DataFrame({"Open": close, "Close": close}, index=dates)
        baseline = build_signal_table(prices)

        changed = prices.copy()
        changed.iloc[-1, changed.columns.get_loc("Close")] = 10_000.0
        recalculated = build_signal_table(changed)
        pd.testing.assert_frame_equal(baseline.iloc[:-1], recalculated.iloc[:-1])

    def test_action_reflects_target_and_existing_paper_position(self):
        self.assertEqual(signal_action(True, False), "BUY")
        self.assertEqual(signal_action(True, True), "HOLD")
        self.assertEqual(signal_action(False, True), "SELL")
        self.assertEqual(signal_action(False, False), "CASH")

    def test_close_target_fills_only_at_the_next_open_with_fee(self):
        cash, units, action, fee = apply_target_at_open(
            STARTING_CASH, 0.0, True, 100.0
        )
        self.assertEqual(action, "BUY")
        self.assertAlmostEqual(fee, units * 100.0 * 0.0005)
        self.assertAlmostEqual(cash + units * 100.0 + fee, STARTING_CASH)

        cash_after_sale, units_after_sale, action, exit_fee = apply_target_at_open(
            cash, units, False, 110.0
        )
        self.assertEqual(action, "SELL")
        self.assertEqual(units_after_sale, 0.0)
        self.assertAlmostEqual(
            cash_after_sale, units * 110.0 * (1 - 0.0005)
        )
        self.assertGreater(exit_fee, 0)

    def test_open_price_does_not_change_same_close_signal(self):
        dates = pd.bdate_range("2025-01-01", periods=210)
        close = pd.Series(100 + np.arange(210, dtype=float), index=dates)
        baseline = pd.DataFrame({"Open": close, "Close": close}, index=dates)
        changed_open = baseline.copy()
        changed_open.iloc[-1, changed_open.columns.get_loc("Open")] = 1_000_000.0
        pd.testing.assert_series_equal(
            build_signal_table(baseline)["target"],
            build_signal_table(changed_open)["target"],
        )

    def test_incomplete_us_daily_bar_is_excluded_until_regular_close(self):
        dates = pd.to_datetime(["2026-11-05", "2026-11-06"])
        prices = pd.DataFrame(
            {"Open": [100.0, 101.0], "Close": [100.0, 102.0]}, index=dates
        )
        before_close = datetime(2026, 11, 6, 23, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
        after_close = datetime(2026, 11, 7, 2, 31, tzinfo=ZoneInfo("Asia/Kolkata"))

        pending = completed_session_prices(
            prices, "America/New_York", time(16, 0), before_close
        )
        completed = completed_session_prices(
            prices, "America/New_York", time(16, 0), after_close
        )
        self.assertEqual(pending.index[-1], dates[0])
        self.assertEqual(completed.index[-1], dates[1])

    def test_ledger_fills_prior_close_target_once_at_next_session_open(self):
        dates = pd.bdate_range("2025-01-01", periods=202)
        close = pd.Series(100 + np.arange(202, dtype=float), index=dates)
        prices = pd.DataFrame({"Open": close, "Close": close}, index=dates)
        config = {
            "currency": "USD",
            "proxy_note": "Test paper instrument.",
        }

        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "ledger.csv"
            with patch.object(paper_signals, "LEDGER", ledger):
                first, additions = paper_signals.update_instrument_ledger(
                    "TEST", config, prices.iloc[:201], []
                )
                self.assertEqual(len(additions), 1)
                self.assertEqual(first["date"], dates[200].strftime("%Y-%m-%d"))
                self.assertEqual(first["action"], "BUY")
                self.assertEqual(first["executed_action"], "")

                second, additions = paper_signals.update_instrument_ledger(
                    "TEST", config, prices, [first]
                )
                self.assertEqual(len(additions), 1)
                self.assertEqual(second["date"], dates[201].strftime("%Y-%m-%d"))
                self.assertEqual(second["executed_action"], "BUY")
                self.assertEqual(second["action"], "HOLD")
                self.assertGreater(float(second["fill_fee"]), 0)
                self.assertNotEqual(float(second["pnl"]), 0)

                unchanged, additions = paper_signals.update_instrument_ledger(
                    "TEST", config, prices, [first, second]
                )
                self.assertEqual(additions, [])
                self.assertEqual(unchanged, second)
                with ledger.open(newline="", encoding="utf-8") as file:
                    self.assertEqual(len(list(csv.DictReader(file))), 2)


if __name__ == "__main__":
    unittest.main()
