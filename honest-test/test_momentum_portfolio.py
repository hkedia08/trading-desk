import unittest
import csv
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import momentum_portfolio
from audit_momentum_data import adjust_verified_splits
from momentum_portfolio import (
    MAX_POSITION_WEIGHT,
    build_features,
    capped_inverse_vol_weights,
    cost_rate_for_adv,
    deflated_sharpe_ratio,
    rank_at_close,
    simulate_strategy,
    _execute_weights,
)


class MomentumPortfolioTests(unittest.TestCase):
    def make_market(self, periods=360, symbols=40):
        dates = pd.bdate_range("2024-01-02", periods=periods)
        closes, opens, volumes = {}, {}, {}
        for index in range(symbols):
            ticker = f"S{index:03d}"
            drift = 0.00015 + index * 0.00001
            close = 20 + index + np.arange(periods) * (0.03 + index * 0.0001)
            close = close * np.exp(np.arange(periods) * drift)
            closes[ticker] = close
            opens[ticker] = close * 0.999
            volumes[ticker] = np.full(periods, 2_000_000.0)
        close_frame = pd.DataFrame(closes, index=dates)
        open_frame = pd.DataFrame(opens, index=dates)
        volume_frame = pd.DataFrame(volumes, index=dates)
        return dates, close_frame, open_frame, volume_frame

    def test_filters_liquidity_then_selects_top_momentum_decile(self):
        _, closes, _, volumes = self.make_market()
        closes.iloc[-1, 0] = 4.0
        volumes.iloc[:, 1] = 1.0
        features = build_features(closes, volumes)

        selected, eligible_count = rank_at_close(features, closes.index[-1])

        self.assertEqual(eligible_count, 38)
        self.assertEqual(len(selected), 4)
        self.assertTrue((selected["weight"] <= MAX_POSITION_WEIGHT).all())
        self.assertAlmostEqual(float(selected["weight"].sum()), 4 * MAX_POSITION_WEIGHT)

    def test_future_prices_cannot_change_a_past_rank_or_weight(self):
        _, closes, _, volumes = self.make_market()
        signal_date = closes.index[300]
        original = rank_at_close(build_features(closes, volumes), signal_date)[0]
        changed_closes = closes.copy()
        changed_volumes = volumes.copy()
        changed_closes.loc[changed_closes.index > signal_date] *= 5
        changed_volumes.loc[changed_volumes.index > signal_date] = 10
        changed = rank_at_close(
            build_features(changed_closes, changed_volumes), signal_date
        )[0]

        pd.testing.assert_frame_equal(original, changed)

    def test_month_end_signal_fills_at_following_session_open(self):
        dates, closes, opens, volumes = self.make_market()
        features = build_features(closes, volumes)
        spy = pd.DataFrame(
            {
                "Open": np.linspace(100, 150, len(dates)),
                "Close": np.linspace(100, 150, len(dates)),
            },
            index=dates,
        )

        _, trades = simulate_strategy(features, opens, spy)
        first_fill = next(row for row in trades if row.get("action") in ("BUY", "SELL"))

        self.assertGreater(first_fill["date"], first_fill["signal_date"])
        self.assertEqual(
            pd.Timestamp(first_fill["date"]),
            closes.index[closes.index.get_loc(first_fill["signal_date"]) + 1],
        )
        self.assertTrue(any(row.get("action") == "REBALANCE" for row in trades))

    def test_cost_schedule_increases_for_less_liquid_names(self):
        self.assertEqual(cost_rate_for_adv(150_000_000), 0.0005)
        self.assertEqual(cost_rate_for_adv(30_000_000), 0.001)
        self.assertEqual(cost_rate_for_adv(6_000_000), 0.0025)
        self.assertEqual(cost_rate_for_adv(1_000_000), 0.005)
        self.assertEqual(cost_rate_for_adv(None), 0.005)

    def test_inverse_vol_weights_sum_to_one_and_respect_name_cap(self):
        weights = capped_inverse_vol_weights(
            {f"S{i:02d}": 0.1 + i * 0.03 for i in range(60)}
        )
        self.assertAlmostEqual(sum(weights.values()), 1.0)
        self.assertLessEqual(max(weights.values()), MAX_POSITION_WEIGHT)

    def test_deflated_sharpe_reports_single_variant_count(self):
        returns = np.linspace(-0.002, 0.003, 100)
        result = deflated_sharpe_ratio(returns, trials=1)
        self.assertEqual(result["trials_tested"], 1)
        self.assertGreaterEqual(result["deflated_sharpe_probability"], 0)
        self.assertLessEqual(result["deflated_sharpe_probability"], 1)
        self.assertGreater(expected := result["expected_max_sharpe_threshold"], -1)
        self.assertEqual(expected, 0)

    def test_fee_accounting_applies_cost_to_filled_notional(self):
        cash, units, fee, _, trades = _execute_weights(
            100_000.0,
            {},
            {"AAA": 0.5},
            {"AAA": 100.0},
            {},
            {"AAA": 0.001},
        )

        self.assertAlmostEqual(fee, trades[0]["estimated_fee"], places=5)
        self.assertAlmostEqual(trades[0]["notional"], units["AAA"] * 100.0)
        self.assertAlmostEqual(cash + units["AAA"] * 100.0 + fee, 100_000.0)

    def test_paper_ledger_fills_next_open_marks_positions_and_deduplicates(self):
        dates, all_closes, all_opens, all_volumes = self.make_market()
        spy = pd.DataFrame(
            {
                "Open": np.linspace(100, 150, len(dates)),
                "Close": np.linspace(100, 150, len(dates)),
            },
            index=dates,
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            ledger_path = output / "paper.csv"
            with patch.object(momentum_portfolio, "OUTPUT", output), patch.object(
                momentum_portfolio, "PAPER_LEDGER", ledger_path
            ):
                initial_close = all_closes.index[-2]
                initial_features = build_features(
                    all_closes.loc[:initial_close], all_volumes.loc[:initial_close]
                )
                with patch.object(momentum_portfolio, "_us_market_is_closed", return_value=True):
                    momentum_portfolio.update_paper_ledger(
                        initial_features,
                        all_opens.loc[:initial_close],
                        spy.loc[:initial_close],
                        [],
                    )
                with ledger_path.open(newline="", encoding="utf-8") as file:
                    initial_rows = list(csv.DictReader(file))
                self.assertTrue(all(row["event"] == "SIGNAL" for row in initial_rows))

                current_features = build_features(all_closes, all_volumes)
                with patch.object(momentum_portfolio, "_us_market_is_closed", return_value=True):
                    momentum_portfolio.update_paper_ledger(
                        current_features, all_opens, spy, []
                    )
                with ledger_path.open(newline="", encoding="utf-8") as file:
                    updated_rows = list(csv.DictReader(file))
                events = {row["event"] for row in updated_rows}
                self.assertIn("FILL", events)
                self.assertIn("SNAPSHOT", events)
                self.assertTrue(
                    all(
                        row["date"] == dates[-1].strftime("%Y-%m-%d")
                        for row in updated_rows
                        if row["event"] in ("FILL", "SNAPSHOT")
                    )
                )

                with patch.object(momentum_portfolio, "_us_market_is_closed", return_value=True):
                    momentum_portfolio.update_paper_ledger(
                        current_features, all_opens, spy, []
                    )
                with ledger_path.open(newline="", encoding="utf-8") as file:
                    rerun_rows = list(csv.DictReader(file))
                self.assertEqual(len(updated_rows), len(rerun_rows))

    def test_paper_ledger_skips_initialization_before_market_close(self):
        dates, all_closes, all_opens, all_volumes = self.make_market()
        spy = pd.DataFrame(
            {
                "Open": np.linspace(100, 150, len(dates)),
                "Close": np.linspace(100, 150, len(dates)),
            },
            index=dates,
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            ledger_path = output / "paper.csv"
            with patch.object(momentum_portfolio, "OUTPUT", output), patch.object(
                momentum_portfolio, "PAPER_LEDGER", ledger_path
            ), patch.object(
                momentum_portfolio, "_us_market_is_closed", return_value=False
            ):
                momentum_portfolio.update_paper_ledger(
                    build_features(all_closes, all_volumes),
                    all_opens,
                    spy,
                    [],
                )
                self.assertFalse(ledger_path.exists())

    def test_drawdown_uses_initial_cash_as_high_water_mark(self):
        metrics = momentum_portfolio._portfolio_metrics(
            [
                {"date": "2025-01-02", "equity": 99_000.0},
                {"date": "2025-01-03", "equity": 85_000.0},
            ],
            [],
            100_000.0,
        )

        self.assertAlmostEqual(metrics["max_drawdown_percent"], -15.0)

    def test_backtest_writes_comparison_and_walk_forward_outputs(self):
        dates, closes, opens, volumes = self.make_market()
        spy = pd.DataFrame(
            {
                "Open": np.linspace(100, 150, len(dates)),
                "Close": np.linspace(100, 150, len(dates)),
            },
            index=dates,
        )
        features = build_features(closes, volumes)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with patch.object(momentum_portfolio, "OUTPUT", output), patch.object(
                momentum_portfolio, "PAPER_LEDGER", output / "paper.csv"
            ), patch.object(
                momentum_portfolio,
                "load_market_data",
                return_value=(features, opens, spy, [], Path("scan.csv"), list(closes.columns)),
            ), patch.object(
                momentum_portfolio, "_us_market_is_closed", return_value=True
            ):
                summary = momentum_portfolio.run_backtest()

            self.assertEqual(len(summary["performance"]), 4)
            self.assertEqual(
                summary["strategy"]["parameter_variants_tested"], 3
            )
            for name in ("12-1 momentum top decile, inverse volatility", "Same momentum, no drawdown breaker"):
                self.assertEqual(summary["performance"][name]["dsr"]["trials_tested"], 3)
            for name in (
                "summary.json",
                "annual_walk_forward.csv",
                "strategy_daily.csv",
                "strategy_rebalances.csv",
                "no_breaker_daily.csv",
                "no_breaker_rebalances.csv",
                "latest_ranked_portfolio.csv",
                "paper.csv",
            ):
                self.assertTrue((output / name).exists(), name)

    def test_reentry_requires_cooldown_monthly_signal_and_spy_regime(self):
        state = momentum_portfolio.DrawdownState(100_000.0)
        state.update(89_000, 10, False, True)
        self.assertEqual(state.scale, 0.5)
        state.update(84_000, 11, True, True)
        self.assertEqual(state.control, "COOLDOWN_CASH")
        self.assertFalse(state.update(84_000, 31, True, True))
        self.assertFalse(state.update(84_000, 32, False, True))
        self.assertFalse(state.update(84_000, 33, True, False))
        self.assertTrue(state.update(84_000, 34, True, True))
        self.assertEqual(state.scale, 1.0)
        self.assertEqual(state.high_watermark, 84_000)
        self.assertIsNone(state.stopped_at)
        # The old cumulative loss must not immediately retrigger the new episode.
        state.update(84_000, 35, False, True)
        self.assertEqual(state.scale, 1.0)

    def test_half_exposure_restores_only_on_monthly_signal(self):
        state = momentum_portfolio.DrawdownState(100_000.0)
        state.update(89_000, 0, False, True)
        state.update(95_000, 1, False, True)
        self.assertEqual(state.scale, 0.5)
        state.update(95_000, 2, True, True)
        self.assertEqual(state.scale, 1.0)

    def test_disabled_breaker_never_stops(self):
        state = momentum_portfolio.DrawdownState(100_000.0)
        state.update(50_000, 10, False, False, enabled=False)
        self.assertEqual(state.scale, 1.0)
        self.assertIsNone(state.stopped_at)

    def test_frozen_holding_units_do_not_change_or_pay_fictitious_fees(self):
        cash, units, fee, _, trades = _execute_weights(
            1000, {"FROZEN": 10, "ACTIVE": 10},
            {"ACTIVE": 0.5}, {"ACTIVE": 100, "FROZEN": np.nan},
            {"FROZEN": 100, "ACTIVE": 100}, {"ACTIVE": 0.001, "FROZEN": 0.005},
        )
        self.assertEqual(units["FROZEN"], 10)
        self.assertGreaterEqual(cash, -1e-6)
        self.assertFalse(any(trade["symbol"] == "FROZEN" for trade in trades))
        self.assertAlmostEqual(cash + sum(value * 100 for value in units.values()) + fee, 3000)

    def test_verified_reverse_split_corrects_prices_without_changing_dollar_volume(self):
        dates = pd.bdate_range("2025-01-01", periods=4)
        prices = pd.DataFrame(
            {"Open": [10., 10., 600., 600.], "Close": [10., 10., 600., 600.], "Volume": [6000., 6000., 100., 100.]},
            index=dates,
        )
        events = {"split": {"date": int((dates[2].tz_localize("America/New_York") + pd.Timedelta(hours=9)).timestamp()), "numerator": 1., "denominator": 60.}}
        adjusted, changes = adjust_verified_splits(prices, events)
        self.assertEqual(len(changes), 1)
        self.assertTrue((adjusted.Close == 600).all())
        np.testing.assert_allclose(prices.Close * prices.Volume, adjusted.Close * adjusted.Volume)
        # Do not double-adjust an already split-adjusted source.
        again, second_changes = adjust_verified_splits(adjusted, events)
        pd.testing.assert_frame_equal(adjusted, again)
        self.assertEqual(second_changes, [])

    def test_equal_weight_costs_do_not_use_future_liquidity(self):
        dates, closes, opens, volumes = self.make_market()
        baseline, _ = momentum_portfolio.simulate_equal_weight(
            build_features(closes, volumes), opens, dates[275]
        )
        changed_volumes = volumes.copy()
        changed_volumes.loc[dates[330]:] *= 1000
        changed, _ = momentum_portfolio.simulate_equal_weight(
            build_features(closes, changed_volumes), opens, dates[275]
        )
        cutoff = dates[330].strftime("%Y-%m-%d")
        pd.testing.assert_frame_equal(
            pd.DataFrame([row for row in baseline if row["date"] < cutoff]),
            pd.DataFrame([row for row in changed if row["date"] < cutoff]),
        )

    def test_equal_weight_attribution_reconciles_and_identical_stocks_match_buy_hold(self):
        dates = pd.bdate_range("2024-01-02", periods=310)
        prices = np.linspace(20., 50., len(dates))
        closes = pd.DataFrame({"AAA": prices, "BBB": prices}, index=dates)
        volumes = pd.DataFrame(2_000_000., index=dates, columns=closes.columns)
        features = build_features(closes, volumes)
        with patch.object(momentum_portfolio, "cost_rate_for_adv", return_value=0.0):
            daily, trades = momentum_portfolio.simulate_equal_weight(
                features, closes, dates[275]
            )
        first = pd.Timestamp(daily[0]["date"])
        expected = 100_000 * prices[-1] / closes.loc[first, "AAA"]
        self.assertAlmostEqual(daily[-1]["equity"], expected)
        attribution = features["equal_weight_attribution"]
        self.assertAlmostEqual(
            sum(item["gross_pnl"] - item["costs"] for item in attribution.values()),
            daily[-1]["equity"] - 100_000,
        )

    def test_forward_ledger_drawdown_stop_generates_next_open_cash_fill(self):
        dates, closes, opens, volumes = self.make_market(symbols=500)
        spy = pd.DataFrame({"Open": np.linspace(100, 150, len(dates)),
                            "Close": np.linspace(100, 150, len(dates))}, index=dates)
        # Initialize before entry; crash on the following completed close.
        initial_date = dates[-3]
        closes.loc[dates[-2]:] *= 0.6
        opens.loc[dates[-1]:] *= 0.6
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with patch.object(momentum_portfolio, "OUTPUT", output), patch.object(
                momentum_portfolio, "PAPER_LEDGER", output / "paper.csv"
            ), patch.object(momentum_portfolio, "_us_market_is_closed", return_value=True):
                momentum_portfolio.update_paper_ledger(
                    build_features(closes.loc[:initial_date], volumes.loc[:initial_date]),
                    opens.loc[:initial_date], spy.loc[:initial_date], [],
                )
                momentum_portfolio.update_paper_ledger(
                    build_features(closes, volumes), opens, spy, [],
                )
                rows = list(csv.DictReader((output / "paper.csv").open(encoding="utf-8", newline="")))
            stop_signals = [row for row in rows if row["event"] == "SIGNAL"
                            and row["date"] == dates[-2].strftime("%Y-%m-%d")]
            self.assertTrue(stop_signals)
            self.assertTrue(all(float(row["target_weight"]) == 0 for row in stop_signals))
            final_cash = next(row for row in rows if row["event"] == "SNAPSHOT"
                              and row["symbol"] == "CASH" and row["date"] == dates[-1].strftime("%Y-%m-%d"))
            self.assertEqual(final_cash["drawdown_control"], "COOLDOWN_CASH")
            self.assertAlmostEqual(float(final_cash["cash_balance"]), float(final_cash["equity"]))

    def test_cached_intraday_bar_never_becomes_completed_by_waiting(self):
        cache = {
            "fetched_at_utc": "2026-11-06T19:00:00+00:00",
            "bars": [
                [int(pd.Timestamp("2026-11-05T14:30:00Z").timestamp()), 100, 101, 1000],
                [int(pd.Timestamp("2026-11-06T14:30:00Z").timestamp()), 101, 102, 1000],
            ],
        }
        prices = momentum_portfolio.completed_cached_prices(
            cache, datetime(2026, 11, 7, tzinfo=timezone.utc)
        )
        self.assertEqual(prices.index.tolist(), [pd.Timestamp("2026-11-05")])

if __name__ == "__main__":
    unittest.main()
