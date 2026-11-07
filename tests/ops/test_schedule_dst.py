"""Exhaustive schedule checks against the exchange calendars, including every U.S. DST switch.

For every session the packaged default schedule must run strictly after the actual close (13:00 early
closes, Muhurat and Budget-day special sessions included) and its catch-up window must end before the
next session opens, so a run never trades on an unfinished session nor overlaps the next one.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trading_system.core.models import Market
from trading_system.data.calendars import NSECalendar, USCalendar
from trading_system.ops.config import Settings, load_settings
from trading_system.ops.schedule import (
    ExchangeTradingCalendar,
    due_decision,
    expired_sessions,
    latest_session,
    next_run,
    scheduled_run_at,
    session_run_at,
)

IST = ZoneInfo("Asia/Kolkata")
ET = ZoneInfo("America/New_York")


def ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)  # type: ignore[misc]


@pytest.fixture(scope="module")
def defaults(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    home = tmp_path_factory.mktemp("home")
    return load_settings("paper", environ={"TS_HOME": str(Path(home)), "TS__SECRETS__USE_KEYRING": "false"})


@pytest.fixture(scope="module")
def calendar() -> ExchangeTradingCalendar:
    return ExchangeTradingCalendar()


def test_every_us_session_2026_2028(defaults: Settings, calendar: ExchangeTradingCalendar) -> None:
    sched, us = defaults.schedules[Market.US], USCalendar()
    sessions = us.sessions(date(2026, 1, 1), date(2028, 12, 31))
    assert len(sessions) > 750
    early = 0
    for d in sessions:
        run_at = scheduled_run_at(sched, d)
        assert run_at == session_run_at(sched, calendar, d)
        local = run_at.astimezone(IST)
        assert (local.date(), local.time()) == (d + timedelta(days=1), time(9, 0)), d
        close = us.session_close(d).astimezone(IST)
        assert run_at > close, d
        assert close.time() in (time(1, 30), time(2, 30), time(22, 30), time(23, 30)), d  # 16:00 / 13:00 ET
        early += us.session_hours(d).kind == "early_close"  # type: ignore[union-attr]
        next_open = us.session_open(us.next_session(d)).astimezone(IST)
        assert run_at + sched.max_catchup < next_open, d
        assert next_open.time() in (time(19, 0), time(20, 0)), d
    assert early == 5  # 13:00 ET closes: 2026-11-27, 2026-12-24, 2027-11-26, 2028-07-03, 2028-11-24


def test_every_nse_session_2026(defaults: Settings, calendar: ExchangeTradingCalendar) -> None:
    sched, nse = defaults.schedules[Market.IN], NSECalendar.bundled()
    sessions = nse.sessions(date(2026, 1, 1), date(2026, 12, 31))
    assert date(2026, 11, 8) in sessions and date(2026, 2, 1) in sessions  # Muhurat (Sun), Budget (Sun)
    for i, d in enumerate(sessions):
        for run_at in (scheduled_run_at(sched, d), session_run_at(sched, calendar, d)):
            assert run_at == ist(d.year, d.month, d.day, 19, 0), d
            assert run_at > nse.session_close(d), d
            nxt = sessions[i + 1] if i + 1 < len(sessions) else date(2027, 1, 1)  # 2027 list not bundled
            next_open = datetime.combine(nxt, time(9, 15), tzinfo=IST) if nxt.year > 2026 else nse.session_open(nxt)
            assert run_at + sched.max_catchup < next_open, d
    muhurat = nse.session_hours(date(2026, 11, 8))
    assert muhurat is not None and (muhurat.open, muhurat.close) == (time(14, 20), time(16, 15))


@pytest.mark.parametrize(("switch", "before", "after"), [
    (date(2026, 3, 8), date(2026, 3, 6), date(2026, 3, 9)),      # EST -> EDT
    (date(2026, 11, 1), date(2026, 10, 30), date(2026, 11, 2)),  # EDT -> EST
    (date(2027, 3, 14), date(2027, 3, 12), date(2027, 3, 15)),   # EST -> EDT
    (date(2027, 11, 7), date(2027, 11, 5), date(2027, 11, 8)),   # EDT -> EST
])
def test_us_run_is_0900_ist_across_dst_switches(defaults: Settings, calendar: ExchangeTradingCalendar,
                                                 switch: date, before: date, after: date) -> None:
    sched, us = defaults.schedules[Market.US], USCalendar()
    offsets = {}
    for d in (before, after):
        run_at = scheduled_run_at(sched, d)
        close = us.session_close(d).astimezone(IST)
        offsets[d] = close.time()
        assert run_at.astimezone(IST) == ist((d + timedelta(days=1)).year, (d + timedelta(days=1)).month,
                                             (d + timedelta(days=1)).day, 9, 0)
        assert run_at > close
        assert due_decision(sched, calendar, run_at - timedelta(minutes=1)).session_date != d
        due = due_decision(sched, calendar, run_at + timedelta(minutes=1))
        assert due.due and due.session_date == d
    edt_first = switch.month == 11
    assert offsets[before] == (time(1, 30) if edt_first else time(2, 30))
    assert offsets[after] == (time(2, 30) if edt_first else time(1, 30))
    assert ET.utcoffset(datetime.combine(before, time(12))) != ET.utcoffset(datetime.combine(after, time(12)))


def test_exchange_calendar_holidays_and_special_sessions(defaults: Settings,
                                                         calendar: ExchangeTradingCalendar) -> None:
    us, ind = defaults.schedules[Market.US], defaults.schedules[Market.IN]
    # Thanksgiving 2026-11-26 is closed: Friday morning IST belongs to Wednesday's session.
    assert latest_session(us, calendar, ist(2026, 11, 27, 10, 0)) == date(2026, 11, 25)
    assert next_run(us, calendar, ist(2026, 11, 27, 10, 0)) == (date(2026, 11, 27), ist(2026, 11, 28, 9, 0))
    # Sunday Muhurat session is scheduled and due at 19:00 IST; the Diwali holiday (Tue) is not.
    d = due_decision(ind, calendar, ist(2026, 11, 8, 19, 5))
    assert d.due and d.session_date == date(2026, 11, 8)
    assert next_run(ind, calendar, ist(2026, 11, 9, 19, 5)) == (date(2026, 11, 11), ist(2026, 11, 11, 19, 0))


def test_actual_close_after_run_time_pushes_the_run(defaults: Settings) -> None:
    ind = defaults.schedules[Market.IN]
    late = NSECalendar.bundled().with_special_session(date(2026, 12, 27), time(18, 15), time(19, 15),
                                                      description="hypothetical evening Muhurat")
    cal = ExchangeTradingCalendar({Market.IN: late})
    run_at = session_run_at(ind, cal, date(2026, 12, 27))
    assert run_at == ist(2026, 12, 28, 19, 0) and run_at > late.session_close(date(2026, 12, 27))
    assert scheduled_run_at(ind, date(2026, 12, 27)) == ist(2026, 12, 27, 19, 0)  # nominal close only


def test_uncovered_year_falls_back_to_weekdays(defaults: Settings, calendar: ExchangeTradingCalendar) -> None:
    # The bundled NSE list ends in 2026; until calendar sync adds 2027 weekdays are assumed.
    assert calendar.is_trading_day(Market.IN, date(2027, 1, 4))
    assert not calendar.is_trading_day(Market.IN, date(2027, 1, 2))
    assert calendar.session_close(Market.IN, date(2027, 1, 4)) is None
    cal = ExchangeTradingCalendar.from_schedules(defaults.schedules)
    assert not cal.is_trading_day(Market.IN, date(2026, 11, 10))  # Diwali Balipratipada


def test_expired_sessions(defaults: Settings, calendar: ExchangeTradingCalendar) -> None:
    us = defaults.schedules[Market.US]
    now = ist(2026, 11, 11, 18, 1)  # Tuesday's U.S. window (Wed 09:00-18:00 IST) just ended
    got = [d for d, _ in expired_sessions(us, calendar, now, since=ist(2026, 11, 6, 0, 0))]
    assert got == [date(2026, 11, 5), date(2026, 11, 6), date(2026, 11, 9), date(2026, 11, 10)]
    assert expired_sessions(us, calendar, ist(2026, 11, 11, 17, 59), since=ist(2026, 11, 11, 0, 0)) == []
