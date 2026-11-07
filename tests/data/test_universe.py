import hashlib
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_system.core.models import Market
from trading_system.data.errors import DataError, DataUnavailableError, SchemaError
from trading_system.data.http import HttpClient, RetryPolicy
from trading_system.data.universe import (
    IN_DEFAULT_MIN_PRICE,
    IN_DEFAULT_MIN_TRADED_VALUE,
    NASDAQ_LISTED_URL,
    NSE_EQUITY_LIST_URL,
    NSE_ETF_LIST_URL,
    NSE_NIFTY500_URL,
    OTHER_LISTED_URL,
    US_DEFAULT_MIN_DOLLAR_VOLUME,
    US_DEFAULT_MIN_PRICE,
    UniverseMember,
    build_nse_etf_universe,
    build_nse_universe,
    build_us_universe,
    fetch_nse_etf_universe,
    fetch_nse_universe,
    fetch_us_universe,
    liquidity_filter,
    nse_session_liquidity_filter,
    parse_csv_table,
    parse_pipe_table,
)

FIXTURES = Path(__file__).parent / "fixtures" / "universe"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- parsing


def test_parse_csv_table_strips_bom_keys_and_values():
    rows = parse_csv_table("\ufeff A , B \n x , y \n1,2,extra\n")
    assert rows == [{"A": "x", "B": "y"}, {"A": "1", "B": "2"}]


def test_parse_csv_table_short_rows_become_empty_strings():
    assert parse_csv_table("A,B\n1\n") == [{"A": "1", "B": ""}]


def test_parse_pipe_table_skips_footer():
    rows = parse_pipe_table(fixture("nasdaqlisted.txt"))
    assert len(rows) == 7
    assert all(not row["Symbol"].startswith("File Creation") for row in rows)


# --------------------------------------------------------------------------- NSE


@pytest.fixture
def nse_universe():
    return build_nse_universe(fixture("EQUITY_L.csv"), fixture("eq_etfseclist.csv"),
                              fixture("ind_nifty500list.csv"))


def test_nse_keeps_eq_and_be_common_equity(nse_universe):
    assert nse_universe.market is Market.IN
    assert nse_universe.symbols() == ["RELIANCE", "SUZLON", "INFY"]
    by_symbol = {m.symbol: m for m in nse_universe.members}
    assert by_symbol["SUZLON"].series == "BE"
    assert by_symbol["RELIANCE"].isin == "INE002A01018"
    assert by_symbol["RELIANCE"].exchange == "NSE"


def test_nse_counts(nse_universe):
    assert nse_universe.counts == {
        "official_equity_rows": 11, "series_excluded": 1, "non_common_or_etf_excluded": 6,
        "duplicate_symbols": 1, "common_equity_candidates": 3, "official_industry_covered": 2,
    }


def test_nse_exclusions(nse_universe):
    symbols = set(nse_universe.symbols())
    assert "SBIN" not in symbols          # N1 series
    assert "NONINE" not in symbols        # non-INE ISIN
    assert "GOLDBEES" not in symbols      # INF ISIN / ETF list
    assert "MYETFSYM" not in symbols      # ETF list symbol
    assert "OTHERSYM" not in symbols      # ETF list ISIN
    assert "EMBASSY" not in symbols       # REIT name
    assert "IRBINVIT" not in symbols      # InvIT name


def test_nse_etf_exclusion_by_symbol_and_isin_independently():
    equity = ("SYMBOL,NAME OF COMPANY,SERIES,ISIN NUMBER\n"
              "AAA,Aaa Limited,EQ,INE000A00001\nBBB,Bbb Limited,EQ,INE000B00001\nCCC,Ccc Limited,EQ,INE000C00001\n")
    etf = "Symbol,ISINNumber\nAAA,INF000000001\nZZZ,INE000B00001\n"
    universe = build_nse_universe(equity, etf)
    assert universe.symbols() == ["CCC"]
    assert universe.counts["non_common_or_etf_excluded"] == 2


def test_nse_industry_mapping(nse_universe):
    by_symbol = {m.symbol: m for m in nse_universe.members}
    assert by_symbol["RELIANCE"].industry == "Oil Gas & Consumable Fuels"
    assert by_symbol["INFY"].industry == "Information Technology"
    assert by_symbol["SUZLON"].industry is None


def test_nse_without_industry():
    universe = build_nse_universe(fixture("EQUITY_L.csv"), fixture("eq_etfseclist.csv"))
    assert universe.counts["official_industry_covered"] == 0
    assert all(m.industry is None for m in universe.members)


@pytest.mark.parametrize("equity, etf, industry", [
    ("SYMBOL,SERIES\nAAA,EQ\n", "Symbol,ISINNumber\nX,Y\n", ""),
    ("", "Symbol,ISINNumber\nX,Y\n", ""),
    (None, "Symbol,Name\nX,Y\n", ""),
    (None, "", ""),
    (None, None, "Company Name,Sector\nA,B\n"),
])
def test_nse_schema_errors(equity, etf, industry):
    equity = fixture("EQUITY_L.csv") if equity is None else equity
    etf = fixture("eq_etfseclist.csv") if etf is None else etf
    with pytest.raises(SchemaError):
        build_nse_universe(equity, etf, industry)


def test_nse_html_input_is_schema_error():
    with pytest.raises(SchemaError):
        build_nse_universe("<html><body>blocked</body></html>", fixture("eq_etfseclist.csv"))


def test_nse_etf_universe():
    universe = build_nse_etf_universe(fixture("eq_etfseclist.csv"))
    assert universe.symbols() == ["GOLDBEES", "MYETFSYM", "OTHERETF"]
    gold = universe.members[0]
    assert gold.name == "Nippon India ETF Gold BeES"
    assert gold.isin == "INF204KB17I5"
    assert universe.counts["duplicate_symbols"] == 1
    assert universe.counts["etf_candidates"] == 3
    assert gold.to_instrument().currency == "INR"
    with pytest.raises(SchemaError):
        build_nse_etf_universe("Symbol,Underlying\nX,Y\n")


# --------------------------------------------------------------------------- US


@pytest.fixture
def us_universe():
    return build_us_universe(fixture("nasdaqlisted.txt"), fixture("otherlisted.txt"))


def test_us_members_and_exchange_mapping(us_universe):
    assert us_universe.market is Market.US
    assert [(m.symbol, m.exchange) for m in us_universe.members] == [
        ("AAPL", "Nasdaq"), ("MSFT", "Nasdaq"), ("IBM", "NYSE"), ("IMO", "NYSE American"),
    ]


def test_us_counts(us_universe):
    assert us_universe.counts == {
        "nasdaq_listed_rows": 7, "nyse_listed_rows": 5, "nyse_american_listed_rows": 1,
        "exchange_listed_rows": 13, "test_issues_excluded": 2, "etfs_and_nextshares_excluded": 2,
        "non_common_symbol_formats_excluded": 1, "non_common_security_names_excluded": 3,
        "duplicate_symbols_excluded": 1, "common_stock_candidates": 4,
    }


def test_us_exclusions(us_universe):
    symbols = set(us_universe.symbols())
    for excluded in ("QQQ", "ZAZZT", "NXTS", "ABCDW", "EFGHU", "BAC$K", "XYZ.PR", "SPY", "CBX", "ZTST", "msft"):
        assert excluded not in symbols


def test_us_nextshares_blank_is_allowed():
    nasdaq = "Symbol|Security Name|Test Issue|ETF|NextShares\nAAA|Aaa Common Stock|N|N|\n"
    other = "ACT Symbol|Security Name|Exchange|Test Issue|ETF\n"
    other += "BBB|Bbb Common Stock|N|N|N\n"
    universe = build_us_universe(nasdaq, other)
    assert universe.symbols() == ["AAA", "BBB"]


@pytest.mark.parametrize("nasdaq, other", [
    ("Symbol|Security Name\nAAA|Aaa\n", None),
    ("", None),
    (None, "ACT Symbol|Security Name|ETF|Test Issue\nAAA|Aaa|N|N\n"),
    (None, "<html>oops</html>"),
])
def test_us_schema_errors(nasdaq, other):
    nasdaq = fixture("nasdaqlisted.txt") if nasdaq is None else nasdaq
    other = fixture("otherlisted.txt") if other is None else other
    with pytest.raises(SchemaError):
        build_us_universe(nasdaq, other)


# --------------------------------------------------------------------------- instruments


def test_to_instrument_currency_and_exchange(nse_universe, us_universe):
    reliance = nse_universe.instruments()[0]
    assert (reliance.symbol, reliance.market, reliance.exchange, reliance.currency, reliance.isin) == (
        "RELIANCE", Market.IN, "NSE", "INR", "INE002A01018")
    instruments = {i.symbol: i for i in us_universe.instruments()}
    assert instruments["AAPL"].currency == "USD" and instruments["AAPL"].exchange == "Nasdaq"
    assert instruments["IMO"].exchange == "NYSE American"
    assert instruments["IBM"].market is Market.US


# --------------------------------------------------------------------------- liquidity_filter


def bars(closes, volumes):
    index = pd.DatetimeIndex(pd.bdate_range("2026-01-01", periods=len(closes)), name="date")
    closes = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes,
                         "adj_close": closes * 0.5, "volume": np.asarray(volumes, dtype=float)}, index=index)


def member(symbol, market=Market.US):
    return UniverseMember(symbol, symbol, market, "Nasdaq" if market is Market.US else "NSE")


def test_liquidity_filter_pass_and_reasons():
    members = [member(s) for s in ("OK", "CHEAP", "THIN", "SHORT", "NONE", "BOTH")]
    data = {
        "OK": bars([10.0] * 25, [200_000] * 25),          # value 2e6
        "CHEAP": bars([4.0] * 20, [1_000_000] * 20),
        "THIN": bars([10.0] * 20, [50_000] * 20),         # 5e5
        "SHORT": bars([10.0] * 5, [1e6] * 5),
        "BOTH": bars([1.0] * 20, [10] * 20),
    }
    result = liquidity_filter(members, data, min_price=US_DEFAULT_MIN_PRICE,
                              min_median_traded_value=US_DEFAULT_MIN_DOLLAR_VOLUME)
    assert [m.symbol for m in result.passed] == ["OK"]
    assert result.rejected["CHEAP"] == "price 4.00 < 5"
    assert result.rejected["THIN"] == "median traded value 5e5 < 1e6"
    assert result.rejected["SHORT"] == "insufficient history 5/20 sessions"
    assert result.rejected["NONE"] == "no bars"
    assert "price" in result.rejected["BOTH"] and "traded value" in result.rejected["BOTH"]
    assert result.metrics["OK"] == {"last_close": 10.0, "median_traded_value": 2e6,
                                    "mean_traded_value": 2e6, "sessions": 20.0}


def test_liquidity_filter_uses_last_window_and_raw_close():
    # Old rows are illiquid; only the last 20 count. adj_close is half the close and must be ignored.
    frame = bars([1.0] * 30 + [60.0] * 20, [1] * 30 + [1_000_000] * 20)
    result = liquidity_filter([member("X", Market.IN)], {"X": frame}, min_price=IN_DEFAULT_MIN_PRICE,
                              min_median_traded_value=IN_DEFAULT_MIN_TRADED_VALUE)
    assert result.rejected == {}
    assert result.metrics["X"]["last_close"] == 60.0


def test_liquidity_filter_partial_window_allowed():
    result = liquidity_filter([member("S")], {"S": bars([10.0] * 5, [1e6] * 5)}, min_price=5,
                              min_median_traded_value=1e6, require_full_window=False)
    assert [m.symbol for m in result.passed] == ["S"]
    assert result.metrics["S"]["sessions"] == 5.0


def test_liquidity_filter_mean_vs_median():
    # One block-trade day inflates the mean but not the median.
    volumes = [10_000] * 19 + [10_000_000]
    data = {"B": bars([10.0] * 20, volumes)}
    median = liquidity_filter([member("B")], data, min_price=5, min_median_traded_value=1e6)
    mean = liquidity_filter([member("B")], data, min_price=5, min_median_traded_value=1e6, statistic="mean")
    assert median.passed == () and median.rejected["B"].startswith("median traded value")
    assert [m.symbol for m in mean.passed] == ["B"]


def test_liquidity_filter_non_finite_and_bad_schema():
    frame = bars([10.0] * 20, [1e6] * 20)
    frame.iloc[-1, frame.columns.get_loc("volume")] = np.nan
    result = liquidity_filter([member("N")], {"N": frame}, min_price=5, min_median_traded_value=1)
    assert "non-finite" in result.rejected["N"]
    with pytest.raises(SchemaError):
        liquidity_filter([member("Q")], {"Q": frame.drop(columns=["volume"])}, min_price=5,
                         min_median_traded_value=1)


# --------------------------------------------------------------------------- nse_session_liquidity_filter


def session(rows):
    frame = pd.DataFrame(rows, columns=["SYMBOL", "series", "close", "volume", "traded_value"])
    return frame.set_index("SYMBOL")


def make_sessions(n, *, extra=None):
    out = {}
    for i in range(n):
        day = date(2026, 10, 1) + pd.Timedelta(days=i)
        rows = [
            ("LIQ", "EQ", 100.0 + i, 1e6, 1e8),
            ("CHEAP", "BE", 40.0, 1e7, 4e8),
            ("THIN", "EQ", 500.0, 1e3, 5e5),
            ("LIQ", "BL", 100.0, 1, 1.0),  # block-deal series row must be ignored
        ]
        if i % 5 != 0:
            rows.append(("GAPPY", "EQ", 200.0, 1e6, 2e8))
        if extra:
            rows.extend(extra(i))
        out[day] = session(rows)
    return out


def test_nse_session_liquidity_filter():
    members = [member(s, Market.IN) for s in ("LIQ", "CHEAP", "THIN", "GAPPY", "ABSENT")]
    result = nse_session_liquidity_filter(members, make_sessions(25))
    assert [m.symbol for m in result.passed] == ["LIQ"]
    assert result.metrics["LIQ"]["last_close"] == 124.0
    assert result.metrics["LIQ"]["median_traded_value"] == 1e8
    assert result.rejected["CHEAP"] == "price 40.00 < 50"
    assert result.rejected["THIN"] == "median traded value 5e5 < 5e7"
    assert result.rejected["GAPPY"] == "missing 4/20 sessions"   # days 5,10,15,20 in the last 20
    assert result.rejected["ABSENT"] == "missing 20/20 sessions"


def test_nse_session_too_few_sessions_refused():
    with pytest.raises(DataUnavailableError):
        nse_session_liquidity_filter([member("LIQ", Market.IN)], make_sessions(19))
    assert issubclass(DataUnavailableError, DataError)


def test_nse_session_schema_errors():
    bad = {date(2026, 10, 1) + pd.Timedelta(days=i): pd.DataFrame({"close": [1.0]}, index=["A"])
           for i in range(20)}
    with pytest.raises(SchemaError):
        nse_session_liquidity_filter([member("A", Market.IN)], bad)
    dup = make_sessions(20, extra=lambda i: [("LIQ", "EQ", 1.0, 1.0, 1.0)])
    with pytest.raises(SchemaError):
        nse_session_liquidity_filter([member("LIQ", Market.IN)], dup)


# --------------------------------------------------------------------------- fetch


class FakeResponse:
    def __init__(self, status_code, content):
        self.status_code = status_code
        self.content = content
        self.headers = {}


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(url)
        status, body = self.routes.get(url, (404, b""))
        return FakeResponse(status, body)


FETCHED_AT = datetime(2026, 11, 7, 10, 0, tzinfo=UTC)


def client(routes):
    session = FakeSession(routes)
    http = HttpClient(name="test", session=session, min_interval=0.0, sleep=lambda s: None,
                      clock=lambda: FETCHED_AT,
                      retry=RetryPolicy(max_attempts=2, deny_statuses=frozenset({403, 429}),
                                        retry_statuses=frozenset({408, 425, 500, 502, 503, 504})))
    return http, session


def raw(name):
    return (FIXTURES / name).read_bytes()


def test_fetch_nse_universe_records_sources():
    routes = {NSE_EQUITY_LIST_URL: (200, raw("EQUITY_L.csv")), NSE_ETF_LIST_URL: (200, raw("eq_etfseclist.csv")),
              NSE_NIFTY500_URL: (200, raw("ind_nifty500list.csv"))}
    http, session = client(routes)
    universe = fetch_nse_universe(http)
    assert session.calls == [NSE_EQUITY_LIST_URL, NSE_ETF_LIST_URL, NSE_NIFTY500_URL]
    assert universe.symbols() == ["RELIANCE", "SUZLON", "INFY"]
    assert universe.counts["industry_unavailable"] == 0
    assert universe.counts["official_industry_covered"] == 2
    assert [(s.name, s.url, s.sha256, s.fetched_at) for s in universe.sources] == [
        (name, url, hashlib.sha256(routes[url][1]).hexdigest(), FETCHED_AT)
        for name, url in (("EQUITY_L.csv", NSE_EQUITY_LIST_URL), ("eq_etfseclist.csv", NSE_ETF_LIST_URL),
                          ("ind_nifty500list.csv", NSE_NIFTY500_URL))]


@pytest.mark.parametrize("industry_route", [(404, b""), (200, b"<html>maintenance</html>"),
                                            (200, b"Company Name,Sector\nA,B\n"), (503, b"")])
def test_fetch_nse_universe_industry_failure_non_fatal(industry_route):
    http, _ = client({NSE_EQUITY_LIST_URL: (200, raw("EQUITY_L.csv")),
                      NSE_ETF_LIST_URL: (200, raw("eq_etfseclist.csv")), NSE_NIFTY500_URL: industry_route})
    universe = fetch_nse_universe(http)
    assert universe.counts["industry_unavailable"] == 1
    assert len(universe.sources) == 2
    assert all(m.industry is None for m in universe.members)


def test_fetch_nse_universe_without_industry_skips_request():
    http, session = client({NSE_EQUITY_LIST_URL: (200, raw("EQUITY_L.csv")),
                            NSE_ETF_LIST_URL: (200, raw("eq_etfseclist.csv"))})
    universe = fetch_nse_universe(http, include_industry=False)
    assert NSE_NIFTY500_URL not in session.calls
    assert universe.counts["common_equity_candidates"] == 3


@pytest.mark.parametrize("body", [b"<!DOCTYPE html><html><body>Access</body></html>",
                                  b"  \n<html>blocked</html>", b""])
def test_fetch_nse_universe_rejects_html_or_empty(body):
    http, _ = client({NSE_EQUITY_LIST_URL: (200, body), NSE_ETF_LIST_URL: (200, raw("eq_etfseclist.csv"))})
    with pytest.raises(SchemaError):
        fetch_nse_universe(http)


def test_fetch_nse_etf_universe():
    http, session = client({NSE_ETF_LIST_URL: (200, raw("eq_etfseclist.csv"))})
    universe = fetch_nse_etf_universe(http)
    assert session.calls == [NSE_ETF_LIST_URL]
    assert universe.counts["etf_candidates"] == 3
    assert universe.sources[0].url == NSE_ETF_LIST_URL


def test_fetch_us_universe():
    routes = {NASDAQ_LISTED_URL: (200, raw("nasdaqlisted.txt")), OTHER_LISTED_URL: (200, raw("otherlisted.txt"))}
    http, session = client(routes)
    universe = fetch_us_universe(http)
    assert session.calls == [NASDAQ_LISTED_URL, OTHER_LISTED_URL]
    assert universe.symbols() == ["AAPL", "MSFT", "IBM", "IMO"]
    assert universe.sources[0].sha256 == hashlib.sha256(routes[NASDAQ_LISTED_URL][1]).hexdigest()
    assert universe.sources[1].fetched_at == FETCHED_AT


def test_fetch_us_universe_rejects_html():
    http, _ = client({NASDAQ_LISTED_URL: (200, b"<html><head></head></html>"),
                      OTHER_LISTED_URL: (200, raw("otherlisted.txt"))})
    with pytest.raises(SchemaError):
        fetch_us_universe(http)


def test_fetch_access_denied_propagates():
    from trading_system.data.errors import AccessDeniedError
    http, _ = client({NASDAQ_LISTED_URL: (403, b"")})
    with pytest.raises(AccessDeniedError):
        fetch_us_universe(http)
