import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import india_market_scan as scan
import india_momentum as momentum


class UniverseTests(unittest.TestCase):
    def test_only_main_board_eq_be_company_equity(self):
        equity = (
            "SYMBOL,NAME OF COMPANY,SERIES,ISIN NUMBER\n"
            "AAA,AAA Limited,EQ,INE000A01001\nBBB,BBB Limited,BE,INE000B01001\n"
            "SME,SME Limited,SM,INE000C01001\nPREF,ABC Preference shares,EQ,INE000D01001\n"
            "ETF,Example Fund,EQ,INF000A01001\nREIT,Example REIT,EQ,INE000E01001\n"
            "BOND,Company Bond,EQ,INE000F01001\nRIGHT,Company Rights,BE,INE000G01001\n"
            "LISTETF,Unusual Company,EQ,INE000H01001\n"
        )
        etfs = "Symbol,ISINNumber\nLISTETF,INE000H01001\nETF,INF000A01001\n"
        industry = "Symbol,Industry\nAAA,Industrials\n"
        universe, counts, _ = scan.build_universe(equity, etfs, industry)
        self.assertEqual([row["symbol"] for row in universe], ["AAA", "BBB"])
        self.assertEqual(counts["series_excluded"], 1)
        self.assertEqual(counts["non_common_or_etf_excluded"], 6)
        self.assertEqual(universe[1]["industry"], "Unavailable")

    def test_missing_etf_schema_refuses_unfiltered_universe(self):
        with self.assertRaises(ValueError):
            scan.build_universe("SYMBOL,SERIES,ISIN NUMBER\nA,EQ,INE001\n", "")

    def test_scan_uses_official_latest_close_and_actual_median_turnover(self):
        dates = pd.bdate_range("2025-01-01", periods=230)
        frame = pd.DataFrame({"Close": np.linspace(60, 100, 230)}, index=dates)
        sessions = {date: {"A": {"CLOSE_PRICE": "110", "TURNOVER_LACS": "500"}}
                    for date in dates[-20:]}
        frame = frame.iloc[:-1]
        row = scan.scan_row({"symbol": "A"}, frame, sessions)
        self.assertEqual(row["close"], 110.)
        self.assertEqual(row["median_traded_value_20d_inr"], 50_000_000.)
        self.assertEqual(row["signal"], "BUY")
        altered = frame.copy()
        altered.loc[dates[-1] + pd.Timedelta(days=7)] = 100_000.
        self.assertEqual(row, scan.scan_row({"symbol": "A"}, altered, sessions))
        sessions[dates[-2]].pop("A")
        self.assertEqual(scan.scan_row({"symbol": "A"}, frame, sessions)["signal"], "EXCLUDED")

    def test_scan_discloses_overlapping_official_disagreement(self):
        dates = pd.bdate_range("2025-01-01", periods=230)
        frame = pd.DataFrame({"Close": 100.}, index=dates)
        sessions = {date: {"A": {"CLOSE_PRICE": "110", "TURNOVER_LACS": "500"}}
                    for date in dates[-20:]}
        row = scan.scan_row({"symbol": "A"}, frame, sessions)
        self.assertFalse(row["source_quality_pass"])
        self.assertEqual(row["signal"], "EXCLUDED")

    def test_decode_adjusts_open_and_never_revives_unfinished_cached_bar(self):
        envelope = {
            "symbol": "A.NS", "fetched_at_utc": "2026-11-06T08:00:00+00:00",
            "result": {"meta": {"dataGranularity": "1d"},
                       "timestamp": [int(pd.Timestamp(f"2026-11-0{day}T03:45:00Z").timestamp()) for day in (4, 5, 6)],
                       "indicators": {"quote": [{"open": [100, 110, 120], "close": [100, 110, 120],
                                                 "volume": [1000, 1000, 1000]}],
                                      "adjclose": [{"adjclose": [90, 99, 108]}]}}
        }
        frame, _ = scan.decode_history(envelope)
        self.assertEqual(len(frame), 2)
        self.assertEqual(frame["AdjustedOpen"].tolist(), [90, 99])
        envelope["result"]["meta"]["dataGranularity"] = "1mo"
        with self.assertRaises(ValueError):
            scan.decode_history(envelope)

    def test_bad_open_is_missing_with_explicit_source_audit_not_fake_fill(self):
        envelope = {
            "symbol": "A.NS", "fetched_at_utc": "2026-11-07T08:00:00+00:00",
            "result": {"meta": {"dataGranularity": "1d"},
                       "timestamp": [int(pd.Timestamp("2026-11-05T03:45:00Z").timestamp())],
                       "indicators": {"quote": [{"open": [0], "close": [100], "volume": [1000]}],
                                      "adjclose": [{"adjclose": [100]}]}}
        }
        frame, _ = scan.decode_history(envelope)
        self.assertTrue(pd.isna(frame["Open"].iloc[0]))
        self.assertEqual(frame.attrs["invalid_source_prices"],
                         [{"date": "2026-11-05", "field": "Open", "source_value": 0.}])

    def test_verified_exchange_holiday_is_not_a_yahoo_trading_session(self):
        dates = ["2026-01-14", "2026-01-15", "2026-01-16"]
        envelope = {
            "symbol": "A.NS", "fetched_at_utc": "2026-11-07T08:00:00+00:00",
            "result": {"meta": {"dataGranularity": "1d"},
                       "timestamp": [int(pd.Timestamp(date + "T03:45:00Z").timestamp()) for date in dates],
                       "indicators": {"quote": [{"open": [100, 100, 101], "close": [100, 100, 101],
                                                 "volume": [1000, 0, 1000]}],
                                      "adjclose": [{"adjclose": [100, 100, 101]}]}}
        }
        frame, _ = scan.decode_history(envelope)
        self.assertNotIn(pd.Timestamp("2026-01-15"), frame.index)
        self.assertEqual(frame.attrs["rejected_non_session_dates"], ["2026-01-15"])


class CostTests(unittest.TestCase):
    def test_stock_statutory_costs_and_dp_are_asymmetric(self):
        buy = momentum.trade_cost(100_000., "BUY", "stock", 1e9)
        sell = momentum.trade_cost(100_000., "SELL", "stock", 1e9)
        self.assertEqual(buy["stt"], 100.)
        self.assertEqual(sell["stt"], 100.)
        self.assertAlmostEqual(buy["stamp"], 15.)
        self.assertEqual(sell["stamp"], 0.)
        self.assertAlmostEqual(buy["exchange"], 3.07)
        self.assertAlmostEqual(buy["sebi"], .1)
        self.assertEqual(buy["dp"], 0.)
        self.assertEqual(sell["dp"], 13.)
        self.assertAlmostEqual(sell["gst"], .18 * (3.07 + .1 + .00001 + 13))
        self.assertAlmostEqual(buy["slippage"], 50.)
        self.assertAlmostEqual(buy["total"], sum(value for key, value in buy.items() if key != "total"))

    def test_etf_stt_and_liquid_dp(self):
        self.assertEqual(momentum.trade_cost(100_000, "BUY", "equity_etf", 0)["stt"], 0)
        self.assertAlmostEqual(momentum.trade_cost(100_000, "SELL", "equity_etf", 0)["stt"], 1.)
        for symbol in ("GOLDBEES", "MON100", "LIQUIDBEES"):
            sell = momentum.trade_cost(100_000, "SELL", momentum.security_kind(symbol), 0, symbol)
            self.assertEqual(sell["stt"], 0)
        self.assertEqual(momentum.trade_cost(100_000, "SELL", "non_equity_etf", 0, "LIQUIDBEES")["dp"], 9.5)

    def test_slippage_tiers_and_invalid_input(self):
        for adv, rate in ((1e9, .0005), (2.5e8, .001), (5e7, .0025), (1e7, .005)):
            self.assertEqual(momentum.trade_cost(1000, "BUY", "stock", adv)["slippage"], 1000 * rate)
        for notional in (-1, np.nan):
            with self.assertRaises(ValueError):
                momentum.trade_cost(notional, "BUY", "stock", 1e9)
        with self.assertRaises(ValueError):
            momentum.trade_cost(100, "BUY", "unknown", 1e9)
        with self.assertRaises(ValueError):
            momentum.trade_cost(100, "BUY", "stock", np.nan)

    def test_exact_funding_costs_and_frozen_positions(self):
        cash, units, fee, _, fills = momentum.execute(
            1_000_000., {}, {"A": .5, "B": .5}, {"A": 100., "B": 200.}, {},
            {"A": 1e9, "B": 1e9},
        )
        self.assertGreaterEqual(cash, 0)
        self.assertAlmostEqual(cash + units["A"] * 100 + units["B"] * 200 + fee, 1_000_000.)
        old = units.copy()
        cash2, units2, fee2, _, fills2 = momentum.execute(
            cash, units, {"A": .8, "B": .2}, {"A": 120., "B": np.nan}, {"B": 200.},
            {"A": 1e9, "B": 1e9},
        )
        self.assertEqual(units2["B"], old["B"])
        self.assertGreaterEqual(cash2, 0)
        self.assertAlmostEqual(cash2 + units2["A"] * 120 + units2["B"] * 200 + fee2,
                               cash + old["A"] * 120 + old["B"] * 200, places=6)
        self.assertEqual(sum(row["action"] == "MISSING_OPEN_NO_FILL" for row in fills2), 1)
        self.assertAlmostEqual(fee, sum(row["estimated_fee"] for row in fills))

    def test_no_leverage_or_negative_targets(self):
        for weights in ({"A": 1.01}, {"A": -.1}, {"A": np.nan}):
            with self.assertRaises(ValueError):
                momentum.execute(1000, {}, weights, {"A": 100}, {}, {"A": 1e9})

    def test_missing_prior_liquidity_is_disclosed_with_conservative_exit_cost(self):
        _, _, fee, _, trades = momentum.execute(
            0., {"A": 10.}, {}, {"A": 100.}, {}, {"A": np.nan}
        )
        self.assertEqual(trades[0]["cost_slippage"], 5.)
        self.assertIn("Missing prior ADV20", trades[0]["liquidity_note"])
        self.assertGreater(fee, 5.)

    def test_fifo_tax_is_separate_and_non_equity_unavailable(self):
        trades = [
            {"date": "2024-01-01", "symbol": "A", "action": "BUY", "quantity": 100., "fill_price": 100.},
            {"date": "2024-03-01", "symbol": "A", "action": "SELL", "quantity": 50., "fill_price": 120.},
            {"date": "2025-02-01", "symbol": "A", "action": "SELL", "quantity": 50., "fill_price": 150.},
        ]
        tax = momentum.tax_sensitivity(trades, "price_only")
        self.assertAlmostEqual(tax["estimated_tax_inr"], 1000 * .2 * 1.04)
        self.assertTrue(momentum.tax_sensitivity(trades, "total_return_proxy")["status"].startswith("Unavailable"))

    def test_long_term_losses_cannot_offset_short_term_gains(self):
        trades = [
            {"date": "2023-01-01", "symbol": "A", "action": "BUY", "quantity": 100., "fill_price": 100.},
            {"date": "2024-05-01", "symbol": "B", "action": "BUY", "quantity": 100., "fill_price": 100.},
            {"date": "2024-06-01", "symbol": "A", "action": "SELL", "quantity": 100., "fill_price": 90.},
            {"date": "2024-06-01", "symbol": "B", "action": "SELL", "quantity": 100., "fill_price": 120.},
        ]
        self.assertAlmostEqual(momentum.tax_sensitivity(trades, "price_only")["estimated_tax_inr"],
                               2000 * .20 * 1.04)


class PortfolioTests(unittest.TestCase):
    def panel(self):
        dates = pd.bdate_range("2021-01-04", periods=700)
        t = np.arange(700)
        closes = pd.DataFrame({f"S{i:03d}": 100 * np.exp(.0001 * (i % 10 + 1) * t + .002 * np.sin(t))
                               for i in range(210)}, index=dates)
        volume = pd.DataFrame(1_000_000., index=dates, columns=closes.columns)
        return dates, closes, volume

    def test_top200_quality_and_buffer_top60(self):
        dates, closes, volume = self.panel()
        f = momentum.features(closes, closes, volume)
        date = dates[-1]
        f["vol63"].at[date, "S209"] = .81
        f["jump"].at[date, "S208"] = True
        f["price"].at[date, "S207"] = 49.
        rank, counts = momentum.stock_rank(f, date)
        self.assertEqual(counts["top200"], 200)
        self.assertNotIn("S209", rank)
        self.assertNotIn("S208", rank)
        self.assertNotIn("S207", rank)
        ranking = pd.Series(np.arange(70, 0, -1), index=[f"S{i}" for i in range(70)])
        previous = [f"S{i}" for i in range(30, 60)]
        self.assertEqual(momentum.buffered_holdings(ranking, previous, 30, 60), previous)
        updated = momentum.buffered_holdings(ranking, [*previous[:-1], "S69"], 30, 60)
        self.assertNotIn("S69", updated)
        self.assertIn("S0", updated)

    def test_future_changes_do_not_change_rank_or_target(self):
        dates, closes, volume = self.panel()
        f = momentum.features(closes, closes, volume)
        targets, _ = momentum.stock_targets(f)
        first = min(targets)
        changed = closes.copy()
        changed.iloc[first:] *= 100
        altered, _ = momentum.stock_targets(momentum.features(changed, changed, volume))
        self.assertEqual(targets[first], altered[first])
        self.assertEqual(targets[first]["signal_date"], dates[first - 1])
        self.assertEqual(len(targets[first]["weights"]), 30)
        self.assertAlmostEqual(sum(targets[first]["weights"].values()), 1.)

    def test_jump_expires_without_permanent_blacklist(self):
        dates, closes, volume = self.panel()
        closes.iloc[280:, 0] *= 3
        f = momentum.features(closes, closes, volume)
        self.assertTrue(f["jump"].iloc[532, 0])
        self.assertFalse(f["jump"].iloc[533, 0])

    def test_dual_momentum_partial_cash_and_strict_hurdle(self):
        weights = momentum.dual_weights(pd.Series({"LIQUIDBEES": .03, "A": .04, "B": .03, "C": -.1}))
        self.assertAlmostEqual(weights["A"], 1 / 3)
        self.assertAlmostEqual(weights["LIQUIDBEES"], 2 / 3)
        self.assertEqual(momentum.dual_weights(pd.Series({"LIQUIDBEES": .03, "A": .01})), {"LIQUIDBEES": 1.})
        with self.assertRaises(ValueError):
            momentum.dual_weights(pd.Series({"A": .1}))

    def test_etf_inception_liquidity_and_no_lookahead(self):
        dates = pd.bdate_range("2020-01-01", periods=400)
        closes = pd.DataFrame({symbol: 100 * np.exp(np.arange(400) * (.0001 if symbol == "LIQUIDBEES" else .001))
                               for symbol in momentum.ETFS}, index=dates)
        volumes = pd.DataFrame(1_000_000., index=dates, columns=closes.columns)
        closes.loc[:dates[300], "PHARMABEES"] = np.nan
        volumes["MON100"] = 1.
        f = momentum.features(closes, closes, volumes)
        targets, _ = momentum.etf_targets(f)
        first = min(targets)
        self.assertNotIn("PHARMABEES", targets[first]["weights"])
        self.assertNotIn("MON100", targets[first]["weights"])
        changed = closes.copy()
        changed.iloc[first:] *= 10
        other, _ = momentum.etf_targets(momentum.features(changed, changed, volumes))
        self.assertEqual(targets[first], other[first])

    def test_long_history_starts_after_last_cash_data_liquidity_gap(self):
        calendar = pd.bdate_range("2022-01-03", periods=120)
        positions = [position for position in momentum.monthly_signal_dates(calendar)
                     if position + 1 < len(calendar)]
        stages = [{"date": str(calendar[position].date()), "cash_eligible": i != 2}
                  for i, position in enumerate(positions)]
        targets = {position + 1: {"signal_date": calendar[position], "weights": {"LIQUIDBEES": 1.}}
                   for i, position in enumerate(positions) if i != 2}
        self.assertEqual(momentum.clean_etf_start(calendar, targets, stages), calendar[positions[3] + 1])
        stages[-1]["cash_eligible"] = False
        with self.assertRaises(ValueError):
            momentum.clean_etf_start(calendar, targets, stages)

    def test_next_open_fills_core_and_annual_reconciliation(self):
        dates = pd.bdate_range("2022-11-01", periods=80)
        close = pd.DataFrame({"NIFTYBEES": np.linspace(100, 120, 80), "A": np.linspace(100, 80, 80)}, index=dates)
        opens = close * 1.01
        adv = pd.DataFrame(1e9, index=dates, columns=close.columns)
        targets = {22: {"signal_date": dates[21], "weights": {"NIFTYBEES": .8, "A": .2}},
                   45: {"signal_date": dates[44], "weights": {"NIFTYBEES": .8, "A": .2}}}
        daily, trades = momentum.simulate(close, opens, targets, adv, dates[22])
        fills = [row for row in trades if row["action"] in ("BUY", "SELL")]
        self.assertTrue(all(row["date"] > row["signal_date"] for row in fills))
        self.assertTrue(all(row["cash"] >= 0 for row in daily))
        for row in fills:
            self.assertAlmostEqual(row["fill_price"], opens.at[pd.Timestamp(row["date"]), row["symbol"]])
        annual = momentum.annual_metrics(daily, trades, 74, .03)
        self.assertAlmostEqual(sum(row["estimated_transaction_costs"] for row in annual),
                               sum(row["estimated_fee"] for row in fills))
        self.assertAlmostEqual(np.prod([1 + row["cumulative_return_percent"] / 100 for row in annual]),
                               daily[-1]["equity"] / momentum.CAPITAL)

    def test_price_reference_never_fills_missing_or_labels_tri(self):
        series = pd.Series([100., 110., 120.], index=pd.bdate_range("2022-11-30", periods=3))
        template = [{"date": "2022-12-01"}, {"date": "2022-12-02"}]
        daily = momentum.price_reference(series, template)
        self.assertEqual(daily[-1]["equity"], 1_200_000.)
        with self.assertRaises(ValueError):
            momentum.price_reference(series.iloc[:-1], template)

    def test_full_report_bases_trials_costs_and_reference_failures(self):
        dates, closes, volume = self.panel()
        histories = {
            symbol: pd.DataFrame({"Open": closes[symbol], "Close": closes[symbol], "Volume": volume[symbol],
                                  "AdjustedOpen": closes[symbol] * .98, "AdjustedClose": closes[symbol] * .98})
            for symbol in closes.columns
        }
        etfs = {
            symbol: pd.DataFrame({"Open": closes.iloc[:, 0], "Close": closes.iloc[:, 0], "Volume": volume.iloc[:, 0],
                                  "AdjustedOpen": closes.iloc[:, 0] * .98, "AdjustedClose": closes.iloc[:, 0] * .98})
            for symbol in momentum.ETFS
        }
        official_list = [{"Symbol": symbol, "DateofListing": "01-Jan-20"} for symbol in momentum.ETFS]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = root / "momentum-improvements"
            prior.mkdir()
            (prior / "summary.json").write_text(json.dumps({"performance": {
                f"prior{i}_stock_period": {"sharpe_ratio": .1 + i * .1} for i in range(8)
            }}))
            with patch.object(momentum, "ROOT", root), patch.object(momentum, "OUTPUT", root / "new"), patch.object(
                momentum, "load_official", return_value=([], {}, official_list, {}, {})
            ), patch.object(
                momentum, "fetch_many", return_value=(histories, [], {})
            ), patch.object(
                momentum, "long_etf", side_effect=lambda symbol, listing: (etfs[symbol], {})
            ), patch.object(
                momentum, "official_references",
                return_value=({"Nifty200": closes.iloc[:, 0], "MissingReference": pd.Series(dtype=float)}, [])
            ):
                summary = momentum.run()
            self.assertEqual(summary["trials_tested"], 74)
            self.assertEqual(len(summary["performance"]), 14)
            self.assertEqual(len(summary["reference_failures"]), 2)
            for basis in ("total_return_proxy", "price_only"):
                for name in ("liquid_stock_momentum", "core80_satellite20", "etf_dual_momentum"):
                    metrics = summary["performance"][f"{basis}_{name}_common"]
                    self.assertEqual(metrics["dsr"]["trials_tested"], 74)
                    self.assertGreater(metrics["estimated_transaction_costs"], 0)
            self.assertTrue((root / "new" / "annual_walk_forward.csv").exists())
            self.assertTrue((root / "new" / "reference_failures.csv").exists())
            reference = summary["performance"]["official_price_reference_Nifty200_common"]
            self.assertEqual(reference["estimated_transaction_costs"], 0)
            before = {path.name: path.read_bytes() for path in (root / "new").glob("*_daily.csv")}
            momentum.refresh_reports(root / "new")
            self.assertEqual(before, {path.name: path.read_bytes() for path in (root / "new").glob("*_daily.csv")})
            annual = pd.read_csv(root / "new" / "annual_walk_forward.csv")
            self.assertAlmostEqual(
                annual.loc[(annual.basis == "price_only") & (annual.portfolio == "liquid_stock_momentum")
                           & (annual.period == "common"), "estimated_transaction_costs"].sum(),
                summary["performance"]["price_only_liquid_stock_momentum_common"]["estimated_transaction_costs"],
            )
            self.assertTrue((root / "new" / "capital_gains_sensitivity.json").exists())


if __name__ == "__main__":
    unittest.main()
