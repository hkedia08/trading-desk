"""Opt-in live smoke tests. Run: ``$env:TRADING_SYSTEM_NETWORK_TESTS="1"; python -m pytest -m network tests/data``.

They make a handful of polite requests to public, credential-free endpoints.
"""

from datetime import UTC, date, datetime, timedelta

import pytest

from trading_system.core.models import Instrument, Market
from trading_system.data import (
    NasdaqProvider,
    NseBhavcopyProvider,
    YahooProvider,
    build_market_data,
    default_calendars,
)

pytestmark = pytest.mark.network

RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")


def _window(days: int = 45) -> tuple[date, date]:
    end = datetime.now(UTC).date()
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
    day = calendar.last_completed_session(datetime.now(UTC))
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


# --------------------------------------------------------------------------- free reference sources


def test_live_nse_delisted_list(tmp_path):
    from trading_system.data.nse_archive import NseDelistedFeed
    from trading_system.data.providers.nse import nse_http

    feed = NseDelistedFeed(tmp_path, nse_http)
    assert feed.refresh()["refreshed"], feed.status
    items = feed.securities()
    assert len(items) > 300 and any(i.reason.startswith("Compulsory") for i in items)


def test_live_nse_archive_both_formats():
    from trading_system.data.nse_archive import NseBhavcopyArchive

    archive = NseBhavcopyArchive()
    legacy = archive.session(date(2022, 7, 28)).set_index("symbol")
    assert archive.sources[date(2022, 7, 28)]["format"] == "legacy" and legacy.at["TATASTEEL", "close"] == 100.35
    udiff = archive.session(date(2024, 10, 28))
    assert archive.sources[date(2024, 10, 28)]["format"] == "udiff" and len(udiff) > 2000


def test_live_bse_corporate_actions(tmp_path):
    from trading_system.data.bse import BseCorporateActionFeed, bse_http

    feed = BseCorporateActionFeed(tmp_path, bse_http)
    status = feed.refresh([2024], include_scrips=False)
    if "AccessDenied" in status.get("error", ""):
        pytest.skip(f"BSE (Akamai) refused this client right now: {status['error']}")
    actions = feed.actions([2024])
    assert len(actions) > 1000 and any(a.bse_symbol == "RELIANCE" and a.ratio == 2.0 for a in actions)


def test_live_nifty_tri_official_or_labelled_estimate():
    from trading_system.data.nifty_indices import NseIndexSnapshotArchive, TotalReturnIndexSource, nifty_http

    end = default_calendars()[Market.IN].last_completed_session(datetime.now(UTC)) - timedelta(days=1)
    series, provenance = TotalReturnIndexSource(NseIndexSnapshotArchive(), nifty_http()).get(
        "NIFTY 50", end - timedelta(days=10), end)
    assert len(series) >= 3 and provenance["basis"] in ("official_tri", "estimated_tri_from_official_price_and_yield")


def test_live_sp500_membership_refresh(tmp_path):
    from trading_system.data.sp500 import Sp500Membership, github_http, refresh_sp500

    status = refresh_sp500(github_http(), tmp_path, force=True)
    assert status.get("refreshed"), status
    assert Sp500Membership.load(tmp_path).last_date >= Sp500Membership.vendored().last_date


def test_live_sec_edgar_point_in_time_factors():
    from trading_system.data.sec_edgar import SecEdgarClient, fundamental_factors
    from trading_system.secrets import lookup

    contact = lookup("sec_contact")  # TS_SEC_CONTACT or keyring (python -m trading_system secrets set sec_contact)
    if not contact:
        pytest.skip("set TS_SEC_CONTACT='<name> <email>' or 'secrets set sec_contact' to run the SEC smoke test")
    client = SecEdgarClient(contact=contact)
    cik = client.company_tickers()["AAPL"]
    factors = fundamental_factors(client.company_facts(cik), date(2024, 11, 15), price=225.0)
    assert 0.3 < factors["gross_profitability"] < 0.7 and factors["book_to_market"] > 0
    assert client.form_index(2024, 1)


# --------------------------------------------------------------------------- official-first India + optional sources


def test_live_official_india_provider_matches_bhavcopy(tmp_path):
    """The production India stack serves NSE bhavcopy prices (split/dividend-adjusted from verified actions)."""
    from trading_system.app.data import build_data_stack

    start, end = _window(40)
    stack = build_data_stack(tmp_path / "md.sqlite", environ={})
    frame, report = stack.reconciled.evaluate(RELIANCE, start, end)
    prov = frame.attrs["provenance"]
    if prov["source"] != "nse_official":  # e.g. Yahoo actions unavailable right now: fell back, say so
        pytest.skip(f"official provider not used right now: {frame.attrs.get('fallback_attempts')}")
    day = frame.index[-1].date()
    raw = NseBhavcopyProvider().market_snapshot(day)
    assert frame["close"].iloc[-1] == pytest.approx(raw.loc["RELIANCE", "close"], rel=1e-9)
    assert report.tradeable, report.to_json()


def test_live_india_financials_point_in_time():
    from trading_system.data.india_financials import IndiaFinancials

    fin = IndiaFinancials(max_requests=4)
    stmt = fin.point_in_time("INFY", datetime(2025, 1, 31, tzinfo=UTC))
    if stmt is None:
        pytest.skip(f"NSE results/XBRL not reachable right now (Akamai?): {fin.status}")
    assert stmt["revenue"] > 0 and stmt["net_profit"] > 0 and stmt["filed_at"] <= "2025-01-31"


def _key(name):
    from trading_system.secrets import lookup

    return lookup(name)


def test_live_tiingo_eod_and_delisted_ticker():
    from trading_system.data.providers.tiingo import TiingoProvider

    key = _key("tiingo")
    if not key:
        pytest.skip("Tiingo not configured (python -m trading_system secrets set tiingo)")
    provider = TiingoProvider(key, max_requests=2)
    start, end = _window()
    assert len(provider.get_daily_bars(SPY, start, end)) > 10
    twtr = Instrument("TWTR", Market.US, "NYSE", "USD")  # delisted 2022-11 after the take-private
    frame = provider.get_daily_bars(twtr, date(2022, 9, 1), date(2022, 10, 31))
    assert len(frame) > 30 and frame.index[-1] <= datetime(2022, 10, 31)


def test_live_alpaca_market_data():
    from trading_system.data.providers.alpaca import AlpacaDataProvider

    key_id, secret = _key("alpaca_key_id"), _key("alpaca_secret_key")
    if not (key_id and secret):
        pytest.skip("Alpaca not configured (secrets set alpaca_key_id / alpaca_secret_key)")
    start, end = _window()
    frame = AlpacaDataProvider(key_id, secret).get_daily_bars(SPY, start, end)
    assert len(frame) > 10 and (frame["adj_close"] > 0).all()
