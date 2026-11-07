import unittest
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from us_market_scan import (
    MIN_AVG_DOLLAR_VOLUME,
    MIN_PRICE,
    RANKED_FIELDS,
    _rank_rows,
    _scan_symbol,
    _cache_usable,
    _load_cache,
    _save_cache,
    CACHE_ROOT,
    build_scan_signal_table,
    build_universe,
)


NASDAQ_HEADER = (
    "Symbol|Security Name|Market Category|Test Issue|Financial Status|"
    "Round Lot Size|ETF|NextShares\n"
)
OTHER_HEADER = (
    "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|"
    "Test Issue|NASDAQ Symbol\n"
)


class USMarketScanTests(unittest.TestCase):
    def test_universe_keeps_common_stocks_and_excludes_other_instruments(self):
        nasdaq = NASDAQ_HEADER + "".join(
            [
                "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\n",
                "DUP|Duplicate Inc. - Common Stock|Q|N|N|100|N|N\n",
                "ETFQ|Sample ETF|Q|N|N|100|Y|N\n",
                "TESTQ|Test Common Stock|Q|Y|N|100|N|N\n",
                "WARR|Sample Warrants|Q|N|N|100|N|N\n",
                "PFDQ|Sample Depositary Shares Pfd Series E|Q|N|N|100|N|N\n",
            ]
        )
        other = OTHER_HEADER + "".join(
            [
                "MSFT|Microsoft Corporation - Common Stock|N|MSFT|N|100|N|MSFT\n",
                "DUP|Duplicate Inc. - Common Stock|N|DUP|N|100|N|DUP\n",
                "AMR|Sample Corp. - Class A Ordinary Shares|A|AMR|N|100|N|AMR\n",
                "ARCA|Sample Company - Common Stock|P|ARCA|N|100|N|ARCA\n",
                "PREF|Sample Preferred Stock|N|PREF|N|100|N|PREF\n",
                "GS$D|Sample Depositary Shares Series D|N|GS$D|N|100|N|GS$D\n",
                "ETF|Sample ETF|A|ETF|Y|100|N|ETF\n",
            ]
        )

        universe, counts = build_universe(nasdaq, other)

        self.assertEqual(
            {(item["symbol"], item["exchange"]) for item in universe},
            {
                ("AAPL", "Nasdaq"),
                ("DUP", "Nasdaq"),
                ("MSFT", "NYSE"),
                ("AMR", "NYSE American"),
            },
        )
        self.assertEqual(counts["common_stock_candidates"], 4)
        self.assertEqual(counts["test_issues_excluded"], 1)
        self.assertEqual(counts["etfs_and_nextshares_excluded"], 2)
        self.assertEqual(counts["non_common_security_names_excluded"], 3)
        self.assertEqual(counts["non_common_symbol_formats_excluded"], 1)
        self.assertEqual(counts["duplicate_symbols_excluded"], 1)

    def test_scan_signal_uses_only_current_and_prior_closes(self):
        dates = pd.bdate_range("2025-01-01", periods=260)
        close = pd.Series(100 + np.arange(260, dtype=float), index=dates)
        prices = pd.DataFrame(
            {"Open": close, "Close": close, "Volume": 1_000_000.0}, index=dates
        )
        baseline = build_scan_signal_table(prices)
        changed = prices.copy()
        changed.iloc[-1, changed.columns.get_loc("Close")] = 10.0
        recalculated = build_scan_signal_table(changed)

        pd.testing.assert_frame_equal(baseline.iloc[:-1], recalculated.iloc[:-1])

    def test_scan_reports_signal_and_applies_price_and_dollar_volume_filters(self):
        dates = pd.bdate_range("2025-01-01", periods=220)
        close = pd.Series(20 + np.arange(220, dtype=float) * 0.1, index=dates)
        prices = pd.DataFrame(
            {"Open": close, "Close": close, "Volume": 100_000.0}, index=dates
        )
        item = {
            "symbol": "TEST",
            "name": "Test Common Stock",
            "exchange": "Nasdaq",
        }

        row = _scan_symbol(item, prices)

        self.assertEqual(row["signal"], "BUY")
        self.assertGreaterEqual(row["close"], MIN_PRICE)
        self.assertGreaterEqual(
            row["average_dollar_volume_20d"], MIN_AVG_DOLLAR_VOLUME
        )
        self.assertTrue(row["price_pass"])
        self.assertTrue(row["liquidity_pass"])
        self.assertEqual(row["sector"], "")
        self.assertIn("not a buy recommendation", row["risk_note"])

    def test_low_price_and_low_liquidity_are_reported_but_not_eligible(self):
        dates = pd.bdate_range("2025-01-01", periods=220)
        close = pd.Series(4.0, index=dates)
        prices = pd.DataFrame(
            {"Open": close, "Close": close, "Volume": 10.0}, index=dates
        )
        row = _scan_symbol(
            {"symbol": "SMALL", "name": "Small Common Stock", "exchange": "NYSE"},
            prices,
        )

        self.assertEqual(row["signal"], "CASH")
        self.assertFalse(row["price_pass"])
        self.assertFalse(row["liquidity_pass"])
        self.assertEqual(row["distance_from_sma200_percent"], 0.0)

    def test_ranking_sorts_by_distance_from_sma200_and_keeps_all_scanned_rows(self):
        rows = []
        for symbol, distance, signal in [("CASH", -2.0, "CASH"), ("BUY", 3.0, "BUY")]:
            row = {field: "" for field in RANKED_FIELDS}
            row.update(
                symbol=symbol,
                distance_from_sma200_percent=distance,
                signal=signal,
            )
            rows.append(row)
        ranked = _rank_rows(rows)
        self.assertEqual([row["symbol"] for row in ranked], ["BUY", "CASH"])
        self.assertEqual([row["rank"] for row in ranked], [1, 2])

    def test_completed_same_session_cache_is_resumable_and_refreshable(self):
        symbol = "CACHE_TEST"
        dates = pd.bdate_range(end="2026-11-06", periods=1_000)
        cache = {
            "symbol": symbol,
            "fetched_at_utc": "2026-11-06T21:01:00+00:00",
            "bars": [
                [int((date + pd.Timedelta(hours=18)).timestamp()), 100.0, 101.0, 1000.0]
                for date in dates
            ],
        }
        now = datetime(2026, 11, 6, 21, 5, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as directory:
            with patch("us_market_scan.CACHE_ROOT", Path(directory)):
                _save_cache(symbol, cache)
                restored = _load_cache(symbol)
                self.assertEqual(restored, cache)
                self.assertTrue(_cache_usable(restored, now, refresh=False))
                self.assertFalse(_cache_usable(restored, now, refresh=True))


if __name__ == "__main__":
    unittest.main()
