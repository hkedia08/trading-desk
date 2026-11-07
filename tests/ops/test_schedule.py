from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_system.core.models import Market
from trading_system.ops.config import Settings
from trading_system.ops.schedule import (
    ProviderCalendar,
    WeekdayCalendar,
    due_decision,
    latest_session,
    load_holidays,
    next_run,
    scheduled_run_at,
)

IST = ZoneInfo("Asia/Kolkata")


def ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)  # type: ignore[misc]


def test_india_run_time_and_due(settings: Settings) -> None:
    sched, cal = settings.schedules[Market.IN], WeekdayCalendar()
    assert scheduled_run_at(sched, date(2026, 11, 6)) == ist(2026, 11, 6, 16, 15)
    before = due_decision(sched, cal, ist(2026, 11, 6, 16, 0))
    assert before.session_date == date(2026, 11, 5)  # Thursday's run is the latest passed
    after = due_decision(sched, cal, ist(2026, 11, 6, 16, 16))
    assert after.due and after.session_date == date(2026, 11, 6)


def test_india_weekend_points_to_friday_and_next_is_monday(settings: Settings) -> None:
    sched, cal = settings.schedules[Market.IN], WeekdayCalendar()
    sat = ist(2026, 11, 7, 10, 0)
    assert latest_session(sched, cal, sat) == date(2026, 11, 6)
    assert next_run(sched, cal, sat) == (date(2026, 11, 9), ist(2026, 11, 9, 16, 15))


def test_us_run_handles_dst_in_ist(settings: Settings) -> None:
    sched = settings.schedules[Market.US]
    summer = scheduled_run_at(sched, date(2026, 7, 1)).astimezone(IST)
    winter = scheduled_run_at(sched, date(2026, 12, 1)).astimezone(IST)
    assert (summer.date(), summer.hour, summer.minute) == (date(2026, 7, 2), 2, 0)   # EDT -> 02:00 IST
    assert (winter.date(), winter.hour, winter.minute) == (date(2026, 12, 2), 3, 0)  # EST -> 03:00 IST
    # Around the Nov 1 2026 DST change.
    fri_before = scheduled_run_at(sched, date(2026, 10, 30)).astimezone(IST)
    mon_after = scheduled_run_at(sched, date(2026, 11, 2)).astimezone(IST)
    assert fri_before.hour == 2 and mon_after.hour == 3


def test_us_due_from_ist_early_morning(settings: Settings) -> None:
    sched, cal = settings.schedules[Market.US], WeekdayCalendar()
    # Saturday 02:05 IST in winter: Friday's US run (03:00 IST) not yet reached -> Thursday is latest.
    d1 = due_decision(sched, cal, ist(2026, 11, 7, 2, 5))
    assert d1.session_date == date(2026, 11, 5)
    d2 = due_decision(sched, cal, ist(2026, 11, 7, 3, 5))
    assert d2.due and d2.session_date == date(2026, 11, 6)
    # Summer: 02:05 IST is already past the 02:00 IST run.
    d3 = due_decision(sched, cal, ist(2026, 7, 4, 2, 5))
    assert d3.due and d3.session_date == date(2026, 7, 3)


def test_holidays_and_catchup_window(settings: Settings) -> None:
    sched = settings.schedules[Market.IN]
    cal = WeekdayCalendar({Market.IN: [date(2026, 11, 6)]})
    d = due_decision(sched, cal, ist(2026, 11, 6, 17, 0))
    assert d.session_date == date(2026, 11, 5)
    assert not d.due and "expired" in d.reason  # > 16h catch-up since Thursday 16:15
    assert next_run(sched, cal, ist(2026, 11, 6, 17, 0))[0] == date(2026, 11, 9)  # type: ignore[index]
    assert not cal.is_trading_day(Market.IN, date(2026, 11, 7))
    assert cal.is_trading_day(Market.US, date(2026, 11, 6))


def test_no_session_in_lookback(settings: Settings) -> None:
    sched = settings.schedules[Market.IN]

    class Closed:
        def is_trading_day(self, market: Market, d: date) -> bool:
            return False

    d = due_decision(sched, Closed(), ist(2026, 11, 6, 17, 0))
    assert not d.due and d.session_date is None
    assert next_run(sched, Closed(), ist(2026, 11, 6, 17, 0)) is None


def test_naive_now_rejected(settings: Settings) -> None:
    import pytest

    with pytest.raises(ValueError, match="timezone-aware"):
        latest_session(settings.schedules[Market.IN], WeekdayCalendar(), datetime(2026, 11, 6, 17))


def test_load_holidays_and_from_schedules(tmp_path: Path, settings: Settings) -> None:
    f = tmp_path / "nse.txt"
    f.write_text("# NSE holidays\n2026-11-09, Diwali Balipratipada\n\n2026-11-24 # Guru Nanak\n", encoding="utf-8")
    assert load_holidays(f) == {date(2026, 11, 9), date(2026, 11, 24)}
    assert load_holidays(None) == set()
    from dataclasses import replace

    sched = {Market.IN: replace(settings.schedules[Market.IN], holidays_file=f)}
    cal = WeekdayCalendar.from_schedules(sched)
    assert not cal.is_trading_day(Market.IN, date(2026, 11, 9))
    assert cal.is_trading_day(Market.IN, date(2026, 11, 10))


def test_provider_calendar_and_fallback() -> None:
    class Provider:
        calls = 0

        def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
            Provider.calls += 1
            return [date(2026, 11, 6)]

    cal = ProviderCalendar(Provider())  # type: ignore[arg-type]
    assert cal.is_trading_day(Market.IN, date(2026, 11, 6))
    assert not cal.is_trading_day(Market.IN, date(2026, 11, 5))
    assert Provider.calls == 1  # cached per year

    class Broken:
        def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
            raise RuntimeError("offline")

    fb = ProviderCalendar(Broken())  # type: ignore[arg-type]
    assert fb.is_trading_day(Market.IN, date(2026, 11, 6))
    assert not fb.is_trading_day(Market.IN, date(2026, 11, 7))


def test_due_uses_utc_now(settings: Settings) -> None:
    sched = settings.schedules[Market.IN]
    now = datetime(2026, 11, 6, 10, 46, tzinfo=UTC)  # 16:16 IST
    assert due_decision(sched, WeekdayCalendar(), now).due
    assert due_decision(sched, WeekdayCalendar(), now - timedelta(minutes=2)).session_date == date(2026, 11, 5)
