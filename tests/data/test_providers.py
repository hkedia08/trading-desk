"""Offline tests for the Yahoo, NSE bhavcopy and Nasdaq market-data providers."""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
import pytest
from data_testkit import (
    FakeResponse,
    FakeSession,
    fake_http,
    fixed_now,
    fixture_bytes,
    fixture_text,
    utc,
)

from trading_system.core.models import Instrument, Market
from trading_system.data.calendars import NSECalendar
from trading_system.data.corporate_actions import CorporateAction
from trading_system.data.errors import (
    AccessDeniedError,
    DataNotYetPublishedError,
    DataUnavailableError,
    SchemaError,
)
from trading_system.data.frames import (
    BAR_COLUMNS,
    BASIS_PROVIDER_ADJUSTED,
    BASIS_TOTAL_RETURN,
    BASIS_UNADJUSTED,
    frame_sha256,
)
from trading_system.data.http import RetryPolicy
from trading_system.data.providers.nasdaq import (
    NasdaqProvider,
    decode_nasdaq,
    nasdaq_symbol,
)
from trading_system.data.providers.nse import (
    NseBhavcopyProvider,
    nse_http,
    parse_bhavcopy,
)
from trading_system.data.providers.yahoo import (
    YahooProvider,
    decode_chart,
    yahoo_symbol,
)
from trading_system.data.store import BarStore, MemoryDocumentCache

RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")
TCS = Instrument("TCS", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")

NOW_IN = utc(2024, 11, 9, 12)     # Saturday: last completed NSE session is 2024-11-08
NOW_US = utc(2026, 11, 7, 10)     # Saturday: last completed US session is 2026-11-06
SPLIT_EPOCH = 1730087100          # 2024-10-28 09:15 IST
DAY = 86_400


def _json_response(payload: Any) -> FakeResponse:
    return FakeResponse(200, json.dumps(payload).encode())


def _assert_provider_protocol(provider: Any) -> None:
    for method in ("get_daily_bars", "is_session_complete", "trading_calendar"):
        assert callable(getattr(provider, method, None)), method


# ======================================================================== Yahoo


def reliance_payload() -> dict[str, Any]:
    return json.loads(fixture_text("yahoo_reliance_2024_10.json"))


def spy_payload() -> dict[str, Any]:
    return json.loads(fixture_text("yahoo_spy_2026_09.json"))


def _result(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["chart"]["result"][0]


def _quote(payload: dict[str, Any]) -> dict[str, list[Any]]:
    return _result(payload)["indicators"]["quote"][0]


def _adj(payload: dict[str, Any]) -> list[Any]:
    return _result(payload)["indicators"]["adjclose"][0]["adjclose"]


def _truncate(payload: dict[str, Any], n: int) -> dict[str, Any]:
    out = copy.deepcopy(payload)
    result = _result(out)
    result["timestamp"] = result["timestamp"][:n]
    for key, values in _quote(out).items():
        _quote(out)[key] = values[:n]
    result["indicators"]["adjclose"][0]["adjclose"] = _adj(out)[:n]
    return out


def _append_row(payload: dict[str, Any], epoch: int, price: float, volume: int = 1000) -> dict[str, Any]:
    out = copy.deepcopy(payload)
    _result(out)["timestamp"].append(epoch)
    quote = _quote(out)
    for key in ("open", "high", "low", "close"):
        quote[key].append(price)
    quote["volume"].append(volume)
    _adj(out).append(price)
    return out


def yahoo_provider(payload: Any, now: datetime = NOW_IN) -> tuple[YahooProvider, FakeSession]:
    session = FakeSession({"query1.finance.yahoo.com": _json_response(payload)})
    return YahooProvider(fake_http(session, name="yahoo"), calendars=None, now_fn=fixed_now(now)), session


def minimal_chart(timestamps: list[int], closes: list[float | None], **meta: Any) -> dict[str, Any]:
    return {
        "meta": {"symbol": "X", "dataGranularity": "1d", **meta},
        "timestamp": timestamps,
        "indicators": {
            "quote": [{"open": list(closes), "high": list(closes), "low": list(closes), "close": list(closes),
                       "volume": [100 if c is not None else None for c in closes]}],
            "adjclose": [{"adjclose": list(closes)}],
        },
    }


@pytest.mark.parametrize(("instrument", "expected"), [
    (Instrument("RELIANCE", Market.IN, "NSE", "INR"), "RELIANCE.NS"),
    (Instrument("reliance ", Market.IN, "NSE", "INR"), "RELIANCE.NS"),
    (Instrument("RELIANCE", Market.IN, "BSE", "INR"), "RELIANCE.BO"),
    (Instrument("RELIANCE.BO", Market.IN, "NSE", "INR"), "RELIANCE.BO"),
    (Instrument("TCS.NS", Market.IN, "NSE", "INR"), "TCS.NS"),
    (Instrument("^NSEI", Market.IN, "NSE", "INR"), "^NSEI"),
    (Instrument("^GSPC", Market.US, "NYSE", "USD"), "^GSPC"),
    (Instrument("BRK.B", Market.US, "NYSE", "USD"), "BRK-B"),
    (Instrument("SPY", Market.US, "NYSE Arca", "USD"), "SPY"),
])
def test_yahoo_symbol_mapping(instrument: Instrument, expected: str) -> None:
    assert yahoo_symbol(instrument) == expected


def test_decode_chart_rejects_non_daily_granularity() -> None:
    result = minimal_chart([1729741500, 1729827900], [1.0, 2.0], dataGranularity="1wk")
    with pytest.raises(SchemaError, match="Non-daily"):
        decode_chart(result, Market.IN)


def test_decode_chart_rejects_missing_adjclose() -> None:
    result = minimal_chart([1729741500, 1729827900], [1.0, 2.0])
    del result["indicators"]["adjclose"]
    with pytest.raises(SchemaError, match="adjusted closes missing"):
        decode_chart(result, Market.IN)


def test_decode_chart_rejects_length_mismatch() -> None:
    result = minimal_chart([1729741500, 1729827900], [1.0, 2.0])
    result["indicators"]["quote"][0]["volume"] = [100]
    with pytest.raises(SchemaError, match="volume"):
        decode_chart(result, Market.IN)


def test_decode_chart_rejects_downsampled_history() -> None:
    weekly = [1729741500 + i * 7 * DAY for i in range(4)]
    with pytest.raises(SchemaError, match="downsampled"):
        decode_chart(minimal_chart(weekly, [1.0, 2.0, 3.0, 4.0]), Market.IN)


def test_decode_chart_empty_timestamps_is_unavailable() -> None:
    with pytest.raises(DataUnavailableError):
        decode_chart(minimal_chart([], []), Market.IN)


def test_decode_chart_uses_exchange_local_dates_and_drops_all_null_rows() -> None:
    # 2024-10-24 20:00 UTC is already 2024-10-25 in IST.
    in_ts = [int(datetime(2024, 10, 24, 20, tzinfo=UTC).timestamp()),
             int(datetime(2024, 10, 28, 3, 45, tzinfo=UTC).timestamp()),
             int(datetime(2024, 10, 29, 3, 45, tzinfo=UTC).timestamp())]
    frame, actions = decode_chart(minimal_chart(in_ts, [10.0, None, 12.0]), Market.IN)
    assert list(frame.index) == [pd.Timestamp("2024-10-25"), pd.Timestamp("2024-10-29")]
    assert frame.index.name == "date"
    assert frame.index.tz is None
    assert actions == []

    # 2026-09-02 02:00 UTC is still 2026-09-01 in New York.
    us_ts = [int(datetime(2026, 9, 2, 2, tzinfo=UTC).timestamp()),
             int(datetime(2026, 9, 2, 13, 30, tzinfo=UTC).timestamp())]
    frame, _ = decode_chart(minimal_chart(us_ts, [1.0, 2.0]), Market.US)
    assert list(frame.index) == [pd.Timestamp("2026-09-01"), pd.Timestamp("2026-09-02")]


def test_yahoo_get_daily_bars_reliance_fixture() -> None:
    provider, session = yahoo_provider(reliance_payload())
    _assert_provider_protocol(provider)

    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 11, 8))

    assert list(frame.columns) == list(BAR_COLUMNS)
    assert frame.index.name == "date"
    assert len(frame) == 20
    assert frame.index[0] == pd.Timestamp("2024-10-14")
    assert frame.index[-1] == pd.Timestamp("2024-11-08")
    assert pd.Timestamp("2024-11-01") in frame.index  # Muhurat special session
    assert frame.loc["2024-10-28", "close"] == pytest.approx(1334.3500244140625)
    assert frame.loc["2024-10-25", "close"] == pytest.approx(1327.8499755859375)  # already split-adjusted
    assert (frame.dtypes == "float64").all()

    prov = frame.attrs["provenance"]
    assert prov["source"] == "yahoo"
    assert prov["basis"] == BASIS_TOTAL_RETURN
    assert prov["sha256"] == frame_sha256(frame)
    assert "RELIANCE.NS" in prov["url"]
    for fragment in ("period1=", "period2=", "events=div,splits", "interval=1d"):
        assert fragment in prov["url"]
    assert prov["notes"] == []
    assert prov["extra"]["yahoo_symbol"] == "RELIANCE.NS"
    assert prov["extra"]["split_corrections"] == []
    assert frame.attrs["symbol"] == "RELIANCE"
    assert frame.attrs["market"] == "IN"
    assert frame.attrs["rejected_non_session_dates"] == []
    assert frame.attrs["dropped_unfinished"] == []
    assert frame.attrs["corporate_actions"] == [
        CorporateAction("RELIANCE", date(2024, 10, 28), "split", 2.0, "yahoo")]

    params = session.calls[0]["params"]
    assert params["period1"] == int(datetime(2024, 10, 11, tzinfo=UTC).timestamp())
    assert params["period2"] == int(datetime(2024, 11, 10, tzinfo=UTC).timestamp())
    assert params["interval"] == "1d"


def test_yahoo_corrects_unadjusted_split_jump() -> None:
    original = reliance_payload()
    payload = copy.deepcopy(original)
    pre_split = [i for i, ts in enumerate(_result(payload)["timestamp"]) if ts < SPLIT_EPOCH]
    assert len(pre_split) == 10
    quote = _quote(payload)
    for i in pre_split:
        for key in ("open", "high", "low", "close"):
            quote[key][i] *= 2
        quote["volume"][i] /= 2
        _adj(payload)[i] *= 2

    expected = yahoo_provider(original)[0].get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 11, 8))
    frame = yahoo_provider(payload)[0].get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 11, 8))

    assert list(frame.index) == list(expected.index)
    for column in BAR_COLUMNS:
        assert frame[column].to_numpy() == pytest.approx(expected[column].to_numpy(), rel=1e-12), column
    prov = frame.attrs["provenance"]
    assert any("corrected unadjusted split on 2024-10-28" in note for note in prov["notes"])
    (correction,) = prov["extra"]["split_corrections"]
    assert correction["date"] == "2024-10-28"
    assert correction["price_factor"] == 0.5
    assert correction["adj_close"] == "adjusted"


def test_yahoo_rejects_bar_dated_on_non_session() -> None:
    saturday = SPLIT_EPOCH - 2 * DAY  # 2024-10-26 09:15 IST (Saturday)
    provider, _ = yahoo_provider(_append_row(reliance_payload(), saturday, 1330.0))

    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 11, 8))

    assert pd.Timestamp("2024-10-26") not in frame.index
    assert frame.attrs["rejected_non_session_dates"] == ["2024-10-26"]
    assert len(frame) == 20


def test_yahoo_drops_unfinished_current_session() -> None:
    payload = _truncate(reliance_payload(), 12)  # through 2024-10-29
    now = utc(2024, 10, 29, 8)  # 13:30 IST, before 15:30 close + 30 min buffer
    provider, _ = yahoo_provider(payload, now)

    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 10, 29))

    assert frame.index[-1] == pd.Timestamp("2024-10-28")
    assert frame.attrs["dropped_unfinished"] == ["2024-10-29"]
    assert provider.is_session_complete(Market.IN, date(2024, 10, 28))
    assert not provider.is_session_complete(Market.IN, date(2024, 10, 29))


def test_yahoo_keeps_session_once_complete() -> None:
    payload = _truncate(reliance_payload(), 12)
    provider, _ = yahoo_provider(payload, utc(2024, 10, 29, 10, 30))  # 16:00 IST
    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 10, 29))
    assert frame.index[-1] == pd.Timestamp("2024-10-29")
    assert frame.attrs["dropped_unfinished"] == []


def test_yahoo_no_completed_session_raises_without_request() -> None:
    provider, session = yahoo_provider(reliance_payload(), utc(2024, 10, 14, 8))  # Monday 13:30 IST
    with pytest.raises(DataUnavailableError, match="No completed"):
        provider.get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 10, 14))
    assert session.calls == []


def test_yahoo_start_after_end_raises_value_error() -> None:
    provider, session = yahoo_provider(reliance_payload())
    with pytest.raises(ValueError):
        provider.get_daily_bars(RELIANCE, date(2024, 11, 8), date(2024, 10, 14))
    assert session.calls == []


def test_yahoo_chart_error_is_unavailable() -> None:
    payload = {"chart": {"result": None, "error": {"code": "Not Found", "description": "No data found"}}}
    provider, _ = yahoo_provider(payload)
    with pytest.raises(DataUnavailableError, match="chart error"):
        provider.get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 11, 8))


def test_yahoo_non_chart_payload_is_schema_error() -> None:
    provider, _ = yahoo_provider({"finance": {"result": None}})
    with pytest.raises(SchemaError):
        provider.get_daily_bars(RELIANCE, date(2024, 10, 14), date(2024, 11, 8))


def test_yahoo_us_spy_fixture_with_dividend() -> None:
    provider, session = yahoo_provider(spy_payload(), NOW_US)

    frame = provider.get_daily_bars(SPY, date(2026, 9, 1), date(2026, 11, 6))

    sessions = provider.trading_calendar(Market.US, date(2026, 9, 1), date(2026, 11, 6))
    assert list(frame.index) == [pd.Timestamp(d) for d in sessions]
    assert pd.Timestamp("2026-09-07") not in frame.index  # Labor Day
    assert frame.attrs["corporate_actions"] == [
        CorporateAction("SPY", date(2026, 9, 18), "dividend", 1.889, "yahoo")]
    assert frame.attrs["provenance"]["basis"] == BASIS_TOTAL_RETURN
    assert "/SPY?" in frame.attrs["provenance"]["url"]
    assert (frame["adj_close"] <= frame["close"] + 1e-9).all()
    assert session.calls[0]["url"].endswith("/SPY")


def test_yahoo_get_corporate_actions_filters_window() -> None:
    provider, _ = yahoo_provider(reliance_payload())
    assert provider.get_corporate_actions(RELIANCE, date(2024, 10, 14), date(2024, 11, 8)) == [
        CorporateAction("RELIANCE", date(2024, 10, 28), "split", 2.0, "yahoo")]
    assert provider.get_corporate_actions(RELIANCE, date(2024, 10, 29), date(2024, 11, 8)) == []


def test_calendar_protocol_methods_delegate_to_calendars() -> None:
    provider, _ = yahoo_provider(reliance_payload())
    assert provider.trading_calendar(Market.IN, date(2024, 10, 24), date(2024, 10, 29)) == [
        date(2024, 10, 24), date(2024, 10, 25), date(2024, 10, 28), date(2024, 10, 29)]
    assert provider.trading_calendar(Market.IN, date(2024, 10, 24), date(2024, 10, 29)) == \
        NSECalendar.bundled().sessions(date(2024, 10, 24), date(2024, 10, 29))
    assert provider.is_session_complete(Market.IN, date(2024, 11, 8))
    assert not provider.is_session_complete(Market.IN, date(2024, 11, 9))  # Saturday
    assert not provider.is_session_complete(Market.IN, date(2024, 11, 15))  # Guru Nanak Jayanti
    assert provider.is_session_complete(Market.US, date(2024, 11, 8))
    assert not provider.is_session_complete(Market.US, date(2024, 11, 28))  # Thanksgiving


# ========================================================================== NSE


BHAV_DATES = (date(2024, 10, 24), date(2024, 10, 25), date(2024, 10, 28), date(2024, 10, 29))


def bhav_name(d: date) -> str:
    return f"sec_bhavdata_full_{d:%d%m%Y}"


def bhav_text(d: date) -> str:
    return fixture_text(f"bhav/{bhav_name(d)}.csv")


def bhav_session(**overrides: Any) -> FakeSession:
    routes: dict[str, Any] = {bhav_name(d): FakeResponse(200, fixture_bytes(f"bhav/{bhav_name(d)}.csv"))
                              for d in BHAV_DATES}
    routes.update({bhav_name(d) if isinstance(d, date) else d: v for d, v in overrides.items()})
    return FakeSession(routes)


def nse_provider(session: FakeSession, *, now: datetime = NOW_IN, documents: Any = None,
                 **http_kwargs: Any) -> NseBhavcopyProvider:
    http = nse_http(session=session, min_interval=0.0, sleep=lambda _: None, **http_kwargs)
    return NseBhavcopyProvider(http, documents=documents, calendars=None, now_fn=fixed_now(now))


def test_parse_bhavcopy_strips_headers_and_values() -> None:
    table = parse_bhavcopy(bhav_text(date(2024, 10, 28)), date(2024, 10, 28))

    row = table.loc[table["symbol"] == "RELIANCE"].iloc[0]
    assert row["series"] == "EQ"
    assert row["close"] == pytest.approx(1334.35)
    assert row["prev_close"] == pytest.approx(2655.70)
    assert row["volume"] == 10824350
    assert row["traded_value"] == pytest.approx(144797.34 * 1e5)
    assert row["date"] == pd.Timestamp("2024-10-28")
    assert set(table["series"]) == {"EQ", "BE"}
    assert not table["symbol"].str.contains(" ").any()
    be = table.loc[table["symbol"] == "20MICRONS"].iloc[0]
    assert pd.isna(be["delivery_qty"])  # "-" becomes NaN


def test_parse_bhavcopy_accepts_bom() -> None:
    table = parse_bhavcopy("\ufeff" + bhav_text(date(2024, 10, 24)), date(2024, 10, 24))
    assert len(table) == 6


def test_parse_bhavcopy_rejects_html() -> None:
    with pytest.raises(SchemaError, match="HTML"):
        parse_bhavcopy("<!DOCTYPE html><html><body>Access denied</body></html>", date(2024, 10, 24))


def test_parse_bhavcopy_rejects_missing_columns() -> None:
    text = "SYMBOL, SERIES, DATE1, CLOSE_PRICE\nRELIANCE, EQ, 24-Oct-2024, 2679.60\n"
    with pytest.raises(SchemaError, match="schema"):
        parse_bhavcopy(text, date(2024, 10, 24))


def test_parse_bhavcopy_rejects_empty_file() -> None:
    with pytest.raises(SchemaError):
        parse_bhavcopy("", date(2024, 10, 24))


def test_parse_bhavcopy_rejects_wrong_date_file() -> None:
    with pytest.raises(DataUnavailableError, match="2024-10-24 was requested"):
        parse_bhavcopy(bhav_text(date(2024, 10, 25)), date(2024, 10, 24))


def test_parse_bhavcopy_rejects_unparseable_date() -> None:
    text = bhav_text(date(2024, 10, 24)).replace("24-Oct-2024", "2024/10/24")
    with pytest.raises(SchemaError, match="DATE1"):
        parse_bhavcopy(text, date(2024, 10, 24))


def test_nse_get_daily_bars_raw_unadjusted() -> None:
    session = bhav_session()
    provider = nse_provider(session)
    _assert_provider_protocol(provider)

    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))

    assert list(frame.columns) == list(BAR_COLUMNS)
    assert list(frame.index) == [pd.Timestamp(d) for d in BHAV_DATES]
    assert list(frame["close"]) == pytest.approx([2679.60, 2655.70, 1334.35, 1340.00])  # bonus halves price
    assert (frame["adj_close"] == frame["close"]).all()
    assert list(frame["volume"]) == [11077967, 9298748, 10824350, 12008361]
    prov = frame.attrs["provenance"]
    assert prov["source"] == "nse_bhavcopy"
    assert prov["basis"] == BASIS_UNADJUSTED
    assert prov["sha256"] == frame_sha256(frame)
    assert "<DDMMYYYY>" in prov["url"]
    assert prov["extra"]["series"] == ["EQ"]
    assert prov["extra"]["unavailable_sessions"] == []
    assert frame.attrs["corporate_actions"] is None
    assert len(session.calls) == 4
    assert all(any(bhav_name(d) in url for url in session.urls()) for d in BHAV_DATES)
    assert all(call["headers"]["Referer"] == "https://www.nseindia.com/" for call in session.calls)


def test_nse_prefers_eq_over_be() -> None:
    text = bhav_text(date(2024, 10, 24))
    be_row = ("RELIANCE, BE, 24-Oct-2024, 2677.05, 9000.00, 9100.00, 8900.00, 9000.00, 9999.00, 9000.00, "
              "10, 1.00, 1, -, -\n")
    header, rest = text.split("\n", 1)
    crafted = header + "\n" + be_row + rest
    session = bhav_session(**{bhav_name(date(2024, 10, 24)): FakeResponse(200, crafted.encode())})
    provider = nse_provider(session)

    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 24))
    assert frame.loc["2024-10-24", "close"] == pytest.approx(2679.60)

    with pytest.raises(SchemaError, match="Duplicate"):
        provider.market_snapshot(date(2024, 10, 24))


def test_nse_be_series_used_when_no_eq_row() -> None:
    provider = nse_provider(bhav_session())
    frame = provider.get_daily_bars(Instrument("20MICRONS", Market.IN, "NSE", "INR"),
                                    date(2024, 10, 24), date(2024, 10, 29))
    assert len(frame) == 4
    assert frame.attrs["provenance"]["extra"]["series"] == ["BE"]


@pytest.mark.parametrize("cache_factory", [MemoryDocumentCache, lambda: BarStore(":memory:")],
                         ids=["memory", "barstore"])
def test_nse_documents_are_cached(cache_factory: Any) -> None:
    documents = cache_factory()
    session = bhav_session()
    provider = nse_provider(session, documents=documents)
    first = provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert len(session.calls) == 4

    provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert len(session.calls) == 4

    doc = documents.get_document("nse_bhavcopy", "sec_bhavdata_full/2024-10-28")
    assert doc is not None and doc.content == fixture_bytes("bhav/sec_bhavdata_full_28102024.csv")

    empty_session = FakeSession()
    fresh = nse_provider(empty_session, documents=documents)
    again = fresh.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert empty_session.calls == []
    pd.testing.assert_frame_equal(again, first)


def test_nse_missing_session_file_is_skipped_and_reported() -> None:
    session = bhav_session(**{bhav_name(date(2024, 10, 25)): FakeResponse(404, b"Not Found")})
    provider = nse_provider(session)

    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))

    assert pd.Timestamp("2024-10-25") not in frame.index
    assert len(frame) == 3
    unavailable = frame.attrs["provenance"]["extra"]["unavailable_sessions"]
    assert len(unavailable) == 1 and unavailable[0].startswith("2024-10-25")
    assert any("1 session file(s) unavailable" in n for n in frame.attrs["provenance"]["notes"])

    provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    # 4 files + one next-day-filename fallback attempt for the 404; nothing re-requested afterwards
    assert len(session.calls) == 5, "an unavailable session is remembered, not re-requested"


def test_nse_stale_holiday_style_file_is_rejected() -> None:
    documents = MemoryDocumentCache()
    stale = FakeResponse(200, fixture_bytes("bhav/sec_bhavdata_full_28102024.csv"))
    session = bhav_session(**{bhav_name(date(2024, 10, 29)): stale})
    provider = nse_provider(session, documents=documents)

    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))

    assert frame.index[-1] == pd.Timestamp("2024-10-28")
    unavailable = frame.attrs["provenance"]["extra"]["unavailable_sessions"]
    assert len(unavailable) == 1 and unavailable[0].startswith("2024-10-29")
    assert documents.get_document("nse_bhavcopy", "sec_bhavdata_full/2024-10-29") is None


@pytest.mark.parametrize("status", [403, 429])
def test_nse_denial_raises_and_blocks(status: int) -> None:
    session = bhav_session(**{bhav_name(date(2024, 10, 24)): FakeResponse(status, b"denied")})
    provider = nse_provider(session)

    with pytest.raises(AccessDeniedError):
        provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert provider.http.blocked
    assert len(session.calls) == 1

    with pytest.raises(AccessDeniedError):
        provider.market_snapshot(date(2024, 10, 25))
    assert len(session.calls) == 1


def test_nse_retries_server_errors() -> None:
    session = bhav_session(**{bhav_name(date(2024, 10, 24)): [
        FakeResponse(503), FakeResponse(200, fixture_bytes("bhav/sec_bhavdata_full_24102024.csv"))]})
    provider = nse_provider(session)
    frame = provider.get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 24))
    assert len(frame) == 1
    assert len(session.calls) == 2


def test_nse_market_snapshot() -> None:
    provider = nse_provider(bhav_session())
    snap = provider.market_snapshot(date(2024, 10, 28))

    assert snap.index.name == "symbol"
    assert {"series", "close", "volume", "traded_value"} <= set(snap.columns)
    assert set(snap.index) == {"INFY", "NIFTYBEES", "RELIANCE", "TCS", "20MICRONS", "21STCENMGM"}
    assert snap.loc["RELIANCE", "close"] == pytest.approx(1334.35)
    assert snap.loc["TCS", "traded_value"] == pytest.approx(62711.98 * 1e5)
    assert snap.loc["20MICRONS", "series"] == "BE"

    eq_only = provider.market_snapshot(date(2024, 10, 28), series=["EQ"])
    assert set(eq_only["series"]) == {"EQ"}
    assert len(eq_only) == 4


def test_nse_session_table_refuses_incomplete_session() -> None:
    session = bhav_session()
    provider = nse_provider(session, now=utc(2024, 10, 29, 8))  # 13:30 IST
    with pytest.raises(DataNotYetPublishedError, match="not a completed"):
        provider.session_table(date(2024, 10, 29))
    with pytest.raises(DataUnavailableError) as saturday:
        provider.session_table(date(2024, 10, 26))  # Saturday
    assert not isinstance(saturday.value, DataNotYetPublishedError), "a non-session is never 'pending'"
    assert session.calls == []


def test_nse_todays_unpublished_bhavcopy_is_pending_then_overdue_is_unavailable() -> None:
    # Muhurat 2026-11-08 style: the archive serves the previous session's file under today's name.
    previous = FakeResponse(200, fixture_bytes("bhav/sec_bhavdata_full_28102024.csv"))
    overrides = {bhav_name(date(2024, 10, 29)): previous, bhav_name(date(2024, 10, 30)): FakeResponse(404)}
    evening = nse_provider(bhav_session(**overrides), now=utc(2024, 10, 29, 13, 30))  # 19:00 IST
    with pytest.raises(DataNotYetPublishedError, match="No valid NSE bhavcopy for 2024-10-29"):
        evening.session_table(date(2024, 10, 29))
    with pytest.raises(DataNotYetPublishedError):  # not memoised: retried on the next attempt
        evening.session_table(date(2024, 10, 29))
    overdue = nse_provider(bhav_session(**overrides), now=utc(2024, 10, 31, 13, 30))
    with pytest.raises(DataUnavailableError) as late:
        overdue.session_table(date(2024, 10, 29))
    assert not isinstance(late.value, DataNotYetPublishedError)


def test_nse_recent_snapshots_returns_exactly_n() -> None:
    provider = nse_provider(bhav_session())
    snaps = provider.recent_snapshots(3, as_of=date(2024, 10, 29))
    assert list(snaps) == [date(2024, 10, 29), date(2024, 10, 28), date(2024, 10, 25)]
    assert all(isinstance(s, pd.DataFrame) and "RELIANCE" in s.index for s in snaps.values())

    weekend = provider.recent_snapshots(2, as_of=date(2024, 10, 27))
    assert list(weekend) == [date(2024, 10, 25), date(2024, 10, 24)]


def test_nse_recent_snapshots_defaults_to_last_completed_session() -> None:
    provider = nse_provider(bhav_session(), now=utc(2024, 10, 29, 12))  # 17:30 IST
    assert list(provider.recent_snapshots(2)) == [date(2024, 10, 29), date(2024, 10, 28)]


def test_nse_recent_snapshots_fails_rather_than_returning_fewer() -> None:
    provider = nse_provider(bhav_session())
    with pytest.raises(DataUnavailableError):
        provider.recent_snapshots(5, as_of=date(2024, 10, 29))  # 2024-10-23 has no file


def test_nse_is_india_only() -> None:
    session = bhav_session()
    provider = nse_provider(session)
    assert not provider.supports(Market.US)
    with pytest.raises(DataUnavailableError):
        provider.get_daily_bars(SPY, date(2026, 10, 26), date(2026, 11, 6))
    assert session.calls == []


def test_nse_symbol_without_rows_is_unavailable() -> None:
    provider = nse_provider(bhav_session())
    with pytest.raises(DataUnavailableError, match="No NSE bhavcopy rows"):
        provider.get_daily_bars(Instrument("NOSUCH", Market.IN, "NSE", "INR"), date(2024, 10, 24),
                                date(2024, 10, 29))


# ======================================================================= Nasdaq


def nasdaq_payload(rows: list[dict[str, str]]) -> dict[str, Any]:
    return {"data": {"symbol": "AAPL", "tradesTable": {"rows": rows}}, "message": None}


def nasdaq_provider(session: FakeSession) -> NasdaqProvider:
    return NasdaqProvider(fake_http(session, name="nasdaq", retry=RetryPolicy(deny_statuses=frozenset({403}))),
                          calendars=None, now_fn=fixed_now(NOW_US))


def test_decode_nasdaq_parses_dollar_and_comma_strings() -> None:
    frame = decode_nasdaq(nasdaq_payload([
        {"date": "10/27/2026", "close": "$342.37", "volume": "44,703,810", "open": "$340.00",
         "high": "$343.10", "low": "$339.50"},
        {"date": "10/26/2026", "close": "$338.00", "volume": "1,000", "open": "N/A",
         "high": "$339.00", "low": "$337.00"},
    ]))
    assert frame is not None
    assert list(frame.index) == [pd.Timestamp("2026-10-26"), pd.Timestamp("2026-10-27")]
    assert frame.loc["2026-10-27", "close"] == pytest.approx(342.37)
    assert frame.loc["2026-10-27", "volume"] == 44_703_810
    assert pd.isna(frame.loc["2026-10-26", "open"])
    assert (frame["adj_close"] == frame["close"]).all()


def test_decode_nasdaq_no_data_returns_none() -> None:
    assert decode_nasdaq(json.loads(fixture_text("nasdaq_wrong_class.json"))) is None
    assert decode_nasdaq(nasdaq_payload([])) is None
    assert decode_nasdaq([]) is None  # type: ignore[arg-type]


def test_decode_nasdaq_bad_row_is_schema_error() -> None:
    with pytest.raises(SchemaError):
        decode_nasdaq(nasdaq_payload([{"date": "2026-10-27", "close": "1", "volume": "1", "open": "1",
                                       "high": "1", "low": "1"}]))
    with pytest.raises(SchemaError):
        decode_nasdaq(nasdaq_payload([{"date": "10/27/2026", "close": "1"}]))


def test_nasdaq_symbol_mapping() -> None:
    assert nasdaq_symbol(Instrument("brk-b", Market.US, "NYSE", "USD")) == "BRK.B"
    assert nasdaq_symbol(SPY) == "SPY"


def test_nasdaq_falls_back_to_etf_asset_class() -> None:
    session = FakeSession({"api.nasdaq.com": [
        FakeResponse(200, fixture_bytes("nasdaq_wrong_class.json")),
        FakeResponse(200, fixture_bytes("nasdaq_spy_2026_10.json")),
    ]})
    provider = nasdaq_provider(session)
    _assert_provider_protocol(provider)

    frame = provider.get_daily_bars(SPY, date(2026, 10, 26), date(2026, 11, 6))

    assert [call["params"]["assetclass"] for call in session.calls] == ["stocks", "etf"]
    assert all(call["url"] == "https://api.nasdaq.com/api/quote/SPY/historical" for call in session.calls)
    assert session.calls[0]["params"]["fromdate"] == "2026-10-26"
    assert session.calls[0]["params"]["todate"] == "2026-11-07"
    assert list(frame.columns) == list(BAR_COLUMNS)
    assert len(frame) == 10
    assert frame.index[0] == pd.Timestamp("2026-10-26")
    assert frame.index[-1] == pd.Timestamp("2026-11-06")
    assert frame.index.is_monotonic_increasing
    assert frame.loc["2026-11-06", "close"] == pytest.approx(735.29)
    assert frame.loc["2026-11-06", "volume"] == 58_978_820
    assert (frame["adj_close"] == frame["close"]).all()
    prov = frame.attrs["provenance"]
    assert prov["source"] == "nasdaq"
    assert prov["basis"] == BASIS_PROVIDER_ADJUSTED
    assert prov["extra"]["asset_class"] == "etf"
    assert "assetclass=etf" in prov["url"]
    assert frame.attrs["corporate_actions"] is None


def test_nasdaq_stocks_class_hit_needs_one_call() -> None:
    session = FakeSession({"api.nasdaq.com": FakeResponse(200, fixture_bytes("nasdaq_spy_2026_10.json"))})
    frame = nasdaq_provider(session).get_daily_bars(SPY, date(2026, 10, 26), date(2026, 11, 6))
    assert len(session.calls) == 1
    assert frame.attrs["provenance"]["extra"]["asset_class"] == "stocks"


def test_nasdaq_no_data_in_any_class_is_unavailable() -> None:
    session = FakeSession({"api.nasdaq.com": FakeResponse(200, fixture_bytes("nasdaq_wrong_class.json"))})
    with pytest.raises(DataUnavailableError, match="no historical data"):
        nasdaq_provider(session).get_daily_bars(SPY, date(2026, 10, 26), date(2026, 11, 6))
    assert [call["params"]["assetclass"] for call in session.calls] == ["stocks", "etf"]


def test_nasdaq_non_json_is_schema_error() -> None:
    session = FakeSession({"api.nasdaq.com": FakeResponse(200, b"<html>blocked</html>")})
    with pytest.raises(SchemaError, match="non-JSON"):
        nasdaq_provider(session).get_daily_bars(SPY, date(2026, 10, 26), date(2026, 11, 6))


def test_nasdaq_is_us_only() -> None:
    session = FakeSession({"api.nasdaq.com": FakeResponse(200, fixture_bytes("nasdaq_spy_2026_10.json"))})
    with pytest.raises(DataUnavailableError):
        nasdaq_provider(session).get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert session.calls == []


def test_nasdaq_403_blocks() -> None:
    session = FakeSession({"api.nasdaq.com": FakeResponse(403, b"denied")})
    provider = nasdaq_provider(session)
    with pytest.raises(AccessDeniedError):
        provider.get_daily_bars(SPY, date(2026, 10, 26), date(2026, 11, 6))
    with pytest.raises(AccessDeniedError):
        provider.get_daily_bars(SPY, date(2026, 10, 26), date(2026, 11, 6))
    assert len(session.calls) == 1


def test_nse_xlsx_archive_is_rejected_and_reported_missing() -> None:
    with pytest.raises(SchemaError, match="zip/XLSX"):
        parse_bhavcopy("PK\x03\x04binary", date(2024, 10, 25))
    session = bhav_session(**{bhav_name(date(2024, 10, 25)): FakeResponse(200, b"PK\x03\x04\x00\x00xlsx")})
    frame = nse_provider(session).get_daily_bars(RELIANCE, date(2024, 10, 24), date(2024, 10, 29))
    assert pd.Timestamp("2024-10-25") not in frame.index and len(frame) == 3
    assert "zip/XLSX" in frame.attrs["provenance"]["extra"]["unavailable_sessions"][0]


def test_nse_session_filed_under_next_day_name_is_recovered() -> None:
    # Real quirk: the 2021-11-04 Muhurat bhavcopy is archived as sec_bhavdata_full_05112021.csv,
    # while ..._04112021.csv holds the 03-Nov file.
    oct25 = bhav_text(date(2024, 10, 25))
    as_nov3 = oct25.replace("25-Oct-2024", "03-Nov-2021").encode()
    as_nov4 = oct25.replace("25-Oct-2024", "04-Nov-2021").encode()
    session = FakeSession({"sec_bhavdata_full_04112021": FakeResponse(200, as_nov3),
                           "sec_bhavdata_full_05112021": FakeResponse(200, as_nov4)})
    provider = nse_provider(session, now=datetime(2021, 11, 7, tzinfo=UTC))
    table = provider.session_table(date(2021, 11, 4))
    assert set(table["date"]) == {pd.Timestamp("2021-11-04")}
    assert [call["url"].rsplit("_", 1)[-1] for call in session.calls] == ["04112021.csv", "05112021.csv"]
    stored = provider.documents.get_document(provider.name, "sec_bhavdata_full/2021-11-04")
    assert stored is not None and stored.url.endswith("05112021.csv")
