"""Opt-in live smoke tests. Run: ``$env:TRADING_SYSTEM_NETWORK_TESTS="1"; python -m pytest -m network tests/data``.

They make a handful of polite requests to public, credential-free endpoints.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from trading_system.core.models import Instrument, Market
from trading_system.data import (
    NasdaqProvider, NseBhavcopyProvider, YahooProvider, build_market_data, default_calendars,
)

pytestmark = pytest.mark.network

RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")


def _window(days: int = 45) -> tuple[date, date]:
    end = datetime.now(timezone.utc).date()
    return end - timedelta(days=days), end


def test_live_yahoo_both_markets():
    start, end = _window()
    provider = YahooProvider()
    for instrument in (RELIANCE, SPY):
        frame = provider.get_daily_bars(instrument, start, end)
        assert len(frame) > 10 and (frame["close"] > 0).all()
        assert frame.attrs["provenance"]["basis"] == "provider_split_dividend_adjusted"


def test_live_nse_bhavcopy_latest_session():
    provider = NseBhavcopyProvider()
    calendar = default_calendars()[Market.IN]
    day = calendar.last_completed_session(datetime.now(timezone.utc))
    try:
        snapshot = provider.market_snapshot(day)
    except Exception:  # archive may publish late in the evening; try the previous session
        snapshot = provider.market_snapshot(calendar.previous_session(day))
    assert "RELIANCE" in snapshot.index and snapshot.loc["RELIANCE", "traded_value"] > 0


def test_live_nasdaq_fallback():
    start, end = _window()
    frame = NasdaqProvider().get_daily_bars(SPY, start, end)
    assert len(frame) > 10


def test_live_gated_stack_end_to_end(tmp_path):
    start, end = _window(120)
    data = build_market_data(tmp_path / "md.sqlite")
    for instrument in (RELIANCE, SPY):
        frame, report = data.evaluate(instrument, start, end)
        assert report.check("reconciliation").severity.name != "FAIL", report.to_json()
        assert len(frame) > 50
    again, _ = data.evaluate(SPY, start, end)
    assert again.attrs["provenance"]["extra"]["update_log"] == []
