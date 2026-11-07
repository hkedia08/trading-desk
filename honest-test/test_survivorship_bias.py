import math
import unittest

import numpy as np
import pandas as pd

import survivorship_bias
from india_momentum import features, stock_rank
from momentum_improvements import liquid_rank, stock_features


def india_panel(names=12, periods=420):
    dates = pd.bdate_range("2021-01-04", periods=periods)
    t = np.arange(len(dates))
    close = pd.DataFrame({f"S{i:02d}": 100 * np.exp(.0004 * (i + 1) * t + .004 * np.sin(t + i))
                          for i in range(names)}, index=dates)
    volume = pd.DataFrame(5_000_000., index=dates, columns=close.columns)
    return dates, close, volume


class SurvivorshipTests(unittest.TestCase):
    def test_trial_count_adds_four_new_designs_to_the_documented_ledger(self):
        self.assertEqual(survivorship_bias.TRIALS, survivorship_bias.PRIOR_TRIALS + 4)
        self.assertEqual(survivorship_bias.PRIOR_TRIALS, 74)

    def test_rank_only_sees_members_and_incumbents_leaving_the_universe_are_sold(self):
        dates, close, volume = india_panel()
        f = features(close, close, volume)
        start = dates[300]
        everyone, _ = survivorship_bias.members_targets(
            f, dates, lambda _d: None, stock_rank, count=3, buffer_rank=6, weight=1 / 3, start=start,
            skip_empty=False)
        best = max(close.columns, key=lambda s: int(s[1:]))
        self.assertTrue(all(best in t["weights"] for t in everyone.values()))
        cutoff = dates[360]
        members = lambda day: set(close.columns) - ({best} if day >= cutoff else set())  # noqa: E731
        restricted, stages = survivorship_bias.members_targets(
            f, dates, members, stock_rank, count=3, buffer_rank=6, weight=1 / 3, start=start, skip_empty=False)
        for position, target in restricted.items():
            if target["signal_date"] >= cutoff:
                self.assertNotIn(best, target["weights"])
            else:
                self.assertIn(best, target["weights"])
        self.assertTrue(all(row["universe_size"] in (11, 12) for row in stages))
        for target in restricted.values():
            self.assertEqual(target["signal_date"], dates[dates.get_loc(target["signal_date"])])

    def test_us_rank_with_membership_mask_and_empty_months_skipped(self):
        dates, close, volume = india_panel(names=8, periods=320)
        flags = pd.DataFrame(False, index=dates, columns=close.columns)
        f = stock_features(close, close, volume, flags)
        targets, _ = survivorship_bias.members_targets(
            f, dates, lambda _d: set(), liquid_rank, count=50, buffer_rank=100, weight=.02, start=dates[260],
            skip_empty=True)
        self.assertEqual(targets, {})
        targets, _ = survivorship_bias.members_targets(
            f, dates, lambda _d: {"S01", "S02"}, liquid_rank, count=50, buffer_rank=100, weight=.02,
            start=dates[260], skip_empty=True)
        self.assertTrue(targets)
        self.assertTrue(all(set(t["weights"]) <= {"S01", "S02"} for t in targets.values()))

    def test_prior_sharpes_come_from_saved_comparable_runs(self):
        sharpes = survivorship_bias.prior_daily_sharpes()
        self.assertGreaterEqual(len(sharpes), 8)
        self.assertTrue(all(math.isfinite(s) for s in sharpes))

    def test_held_symbols_lists_bought_names_only(self):
        trades = [{"symbol": "A", "action": "BUY"}, {"symbol": "B", "action": "SELL"},
                  {"symbol": "", "action": "REBALANCE"}, {"symbol": "C", "action": "BUY"}]
        self.assertEqual(survivorship_bias.held_symbols(trades), ["A", "C"])


if __name__ == "__main__":
    unittest.main()
