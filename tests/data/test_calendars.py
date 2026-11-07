import json
from datetime import date, datetime, time, timedelta, timezone

import pytest

from data_testkit import FIXTURES, FakeResponse, FakeSession, fake_http
from trading_system.core.models import Market
from trading_system.data.calendars import (
    ET, IST, NSECalendar, USCalendar, default_calendars, fetch_nse_holiday_master, parse_nse_holiday_master,
    us_early_closes, us_holidays,
)
from trading_system.data.errors import CalendarCoverageError, SchemaError

NSE = NSECalendar.bundled()
US = USCalendar()


def ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)  # type: ignore[misc]


def et(*args: int) -> datetime:
    return datetime(*args, tzinfo=ET)  # type: ignore[misc]


def test_nse_calendar_matches_official_archive_2020_to_2026():
    """Regression against a full scan of NSE bhavcopy DATE1 values (2020-01-01..2026-11-06)."""
    fixture = json.loads((FIXTURES / "nse_sessions_2020_2026.json").read_text())
    sessions = [d.isoformat() for d in NSE.sessions(date(2020, 1, 1), date(2026, 11, 6))]
    assert sessions == fixture["sessions"]


def test_us_calendar_matches_spy_trading_days_since_2000():
    fixture = json.loads((FIXTURES / "us_sessions_spy_2000_2026.json").read_text())
    sessions = [d.isoformat() for d in US.sessions(date(2000, 1, 3), date(2026, 11, 6))]
    assert sessions == fixture["sessions"]


@pytest.mark.parametrize("day, expected", [
    (date(2026, 1, 15), False),   # Maharashtra municipal election (unscheduled holiday)
    (date(2026, 1, 26), False),   # Republic Day
    (date(2026, 2, 1), True),     # Sunday Union Budget session
    (date(2024, 1, 20), True),    # Saturday full session
    (date(2024, 3, 2), True),     # Saturday DR special session
    (date(2024, 11, 1), True),    # Muhurat (listed as holiday, special session overrides)
    (date(2026, 11, 8), True),    # Sunday Muhurat 2026
    (date(2026, 11, 10), False),  # Diwali Balipratipada
    (date(2026, 11, 7), False),   # ordinary Saturday
    (date(2026, 11, 6), True),
    (date(2021, 11, 4), True),    # Muhurat (archived under the next day's filename)
    (date(2022, 8, 8), True),     # session archived as XLSX
    (date(2020, 2, 1), True),     # Saturday budget session
    (date(2022, 8, 9), False),    # Muharram
])
def test_nse_sessions(day, expected):
    assert NSE.is_session(day) is expected


def test_nse_special_session_hours_and_completion():
    hours = NSE.session_hours(date(2026, 11, 8))
    assert hours is not None and hours.kind == "special"
    assert (hours.open, hours.close) == (time(14, 20), time(16, 15))
    assert not NSE.is_session_complete(date(2026, 11, 8), ist(2026, 11, 8, 16, 30))
    assert NSE.is_session_complete(date(2026, 11, 8), ist(2026, 11, 8, 16, 45))
    dr = NSE.session_hours(date(2024, 3, 2))
    assert dr is not None and dr.close == time(12, 30)


def test_nse_completion_uses_ist_regardless_of_input_zone():
    day = date(2026, 11, 6)
    assert not NSE.is_session_complete(day, ist(2026, 11, 6, 15, 59))
    assert NSE.is_session_complete(day, ist(2026, 11, 6, 16, 0))
    # 16:00 IST == 10:30 UTC == 05:30 ET
    assert NSE.is_session_complete(day, datetime(2026, 11, 6, 10, 30, tzinfo=timezone.utc))
    assert not NSE.is_session_complete(day, et(2026, 11, 6, 5, 29))
    assert not NSE.is_session_complete(date(2026, 11, 7), ist(2026, 11, 8))  # non-session


def test_nse_last_completed_session():
    assert NSE.last_completed_session(ist(2026, 11, 6, 12)) == date(2026, 11, 5)
    assert NSE.last_completed_session(ist(2026, 11, 6, 18)) == date(2026, 11, 6)
    assert NSE.last_completed_session(ist(2026, 11, 7, 12)) == date(2026, 11, 6)
    assert NSE.last_completed_session(ist(2026, 11, 9, 9)) == date(2026, 11, 8)  # Muhurat Sunday
    assert NSE.next_session(date(2026, 11, 9)) == date(2026, 11, 11)
    assert NSE.previous_session(date(2026, 11, 11)) == date(2026, 11, 9)


def test_nse_refuses_unverified_years():
    with pytest.raises(CalendarCoverageError):
        NSE.is_session(date(2019, 6, 3))
    with pytest.raises(CalendarCoverageError):
        NSE.sessions(date(2027, 1, 1), date(2027, 1, 10))


def test_nse_holiday_master_merge_extends_coverage():
    payload = {"CM": [{"tradingDate": "26-Jan-2027", "description": "Republic Day"},
                      {"tradingDate": "05-Mar-2027", "description": "Example"}]}
    assert parse_nse_holiday_master(payload)[date(2027, 1, 26)] == "Republic Day"
    merged = NSE.with_holiday_master(payload)
    assert not merged.is_session(date(2027, 1, 26))
    assert merged.is_session(date(2027, 1, 27))
    assert merged.holiday_name(date(2027, 3, 5)) == "Example"
    assert merged.is_session(date(2026, 11, 6)) and not merged.is_session(date(2026, 1, 26))
    with pytest.raises(SchemaError):
        parse_nse_holiday_master({"FO": []})
    with pytest.raises(SchemaError):
        NSE.with_holiday_master({"CM": []})


def test_nse_add_special_session():
    cal = NSE.with_special_session(date(2026, 11, 14), time(9, 15), time(12, 30), description="DR drill")
    assert cal.is_session(date(2026, 11, 14)) and not NSE.is_session(date(2026, 11, 14))


def test_fetch_nse_holiday_master_validates_payload():
    body = json.dumps({"CM": [{"tradingDate": "26-Jan-2027", "description": "Republic Day"}]}).encode()
    http = fake_http(FakeSession({"holiday-master": FakeResponse(200, body)}))
    payload, digest = fetch_nse_holiday_master(http)
    assert payload["CM"][0]["tradingDate"] == "26-Jan-2027" and len(digest) == 64
    bad = fake_http(FakeSession({"holiday-master": FakeResponse(200, b"<html>")}))
    with pytest.raises(SchemaError):
        fetch_nse_holiday_master(bad)


@pytest.mark.parametrize("year, holidays", [
    (2024, ["2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19", "2024-07-04",
            "2024-09-02", "2024-11-28", "2024-12-25"]),
    (2025, ["2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19",
            "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25"]),
    (2026, ["2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03",
            "2026-09-07", "2026-11-26", "2026-12-25"]),
    (2027, ["2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05",
            "2027-09-06", "2027-11-25", "2027-12-24"]),
])
def test_us_holidays(year, holidays):
    assert sorted(d.isoformat() for d in us_holidays(year)) == holidays


def test_us_new_year_on_saturday_not_observed_on_friday():
    assert date(2021, 12, 31) not in us_holidays(2021) and US.is_session(date(2021, 12, 31))
    assert date(2022, 1, 1) not in us_holidays(2022)


def test_us_early_closes():
    assert set(us_early_closes(2024)) == {date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24)}
    assert set(us_early_closes(2026)) == {date(2026, 11, 27), date(2026, 12, 24)}  # Jul 3 is the holiday
    assert set(us_early_closes(2021)) == {date(2021, 11, 26)}  # Dec 24 2021 was the observed holiday
    hours = US.session_hours(date(2025, 11, 28))
    assert hours is not None and hours.close == time(13, 0) and hours.kind == "early_close"


def test_us_completion_in_eastern_time_across_dst():
    # Winter (EST, UTC-5): 16:15 ET = 21:15 UTC
    assert not US.is_session_complete(date(2026, 11, 6), datetime(2026, 11, 6, 21, 14, tzinfo=timezone.utc))
    assert US.is_session_complete(date(2026, 11, 6), datetime(2026, 11, 6, 21, 15, tzinfo=timezone.utc))
    # Summer (EDT, UTC-4): 16:15 ET = 20:15 UTC
    assert US.is_session_complete(date(2026, 7, 6), datetime(2026, 7, 6, 20, 15, tzinfo=timezone.utc))
    assert not US.is_session_complete(date(2026, 7, 6), datetime(2026, 7, 6, 20, 14, tzinfo=timezone.utc))
    # Early close: 13:15 ET
    assert US.is_session_complete(date(2025, 11, 28), et(2025, 11, 28, 13, 15))
    assert not US.is_session_complete(date(2025, 11, 28), et(2025, 11, 28, 13, 14))
    # Late-evening IST is still the same US trading day
    assert US.last_completed_session(ist(2026, 11, 7, 1, 0)) == date(2026, 11, 5)
    assert US.last_completed_session(ist(2026, 11, 7, 3, 0)) == date(2026, 11, 6)


def test_naive_now_rejected_and_is_open():
    with pytest.raises(ValueError):
        US.is_session_complete(date(2026, 11, 6), datetime(2026, 11, 6, 22))
    assert US.is_open(et(2026, 11, 6, 10)) and not US.is_open(et(2026, 11, 6, 16))
    assert NSE.is_open(ist(2026, 11, 6, 9, 15)) and not NSE.is_open(ist(2026, 11, 7, 10))


def test_us_extra_closures_and_coverage():
    cal = USCalendar(extra_closures={date(2026, 12, 1): "hypothetical"})
    assert not cal.is_session(date(2026, 12, 1)) and US.is_session(date(2026, 12, 1))
    assert cal.holiday_name(date(2026, 12, 1)) == "hypothetical"
    with pytest.raises(CalendarCoverageError):
        US.is_session(date(1999, 12, 31))


def test_default_calendars_registry():
    cals = default_calendars()
    assert set(cals) == {Market.IN, Market.US}
    assert cals[Market.IN].tz == IST and cals[Market.US].tz == ET
    assert cals[Market.US].completion_buffer == timedelta(minutes=15)
