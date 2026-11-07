"""Zero-maintenance E2E: the real scheduler tick driving the real pipeline (synthetic data), plus the
automatic calendar sync feeding the scheduler. Symbol renames: see test_corporate_actions_e2e.py."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trading_system.core.models import Market
from trading_system.data.calendar_sync import load_calendars, sync_nse_holidays
from trading_system.data.calendars import NSECalendar
from trading_system.data.errors import CalendarCoverageError
from trading_system.ops.orchestrator import Orchestrator, Scheduler
from trading_system.ops.schedule import next_run, scheduled_run_at, trading_calendar

from .harness import Harness, mid_month_session

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from data_testkit import FakeResponse, FakeSession, fake_http

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")


class FixtureCalendar:
    """Scheduler calendar = the synthetic market's sessions (stands in for the synced exchange calendar)."""

    def __init__(self, sessions: list[date]) -> None:
        self.sessions = set(sessions)

    def is_trading_day(self, market: Market, d: date) -> bool:
        return d in self.sessions


def scheduler_for(h: Harness) -> Scheduler:
    orch = Orchestrator(h.settings, store=h.store, alerts=h.alerts, kill_switch=h.kill_switch,
                        components_factory=h.factory, clock=h.clock, calendar=FixtureCalendar(h.fx.sessions))
    return Scheduler(orch, poll_seconds=900, maintenance=False)


def tick_until(h: Harness, sched: Scheduler, start: datetime, end: datetime, every: timedelta) -> list:
    outcomes = []
    h.clock.now = start
    while h.clock.now <= end:
        outcomes.extend(o for o in sched.tick() if o.status != "skipped" or o.run_id)
        h.clock.now += every
    return outcomes


def ran(outcomes: list, market: Market) -> dict[date, object]:
    return {o.session_date: o for o in outcomes if o.market == market.value and o.kind == "daily"
            and o.status in ("succeeded", "blocked", "failed")}


def test_missed_day_after_sleep_is_caught_up_once_and_never_double_submits(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    h.settings = _only(h, Market.IN)
    sched = scheduler_for(h)
    d1 = mid_month_session(Market.IN)
    d2, d3 = h.sessions_after(d1, 2)
    run_at = scheduled_run_at(h.settings.schedules[Market.IN], d1)
    assert run_at.astimezone(IST).time().isoformat() == "19:00:00"
    first = tick_until(h, sched, run_at - timedelta(minutes=30), run_at + timedelta(hours=1), timedelta(minutes=15))
    assert list(ran(first, Market.IN)) == [d1]
    sent = h.broker().open_orders()
    # laptop asleep from d1 20:00 until d3 18:00 (d2's 19:00 run and its catch-up window to 08:00 missed)
    wake = datetime.combine(d3, datetime.min.time(), IST).replace(hour=18)
    later = tick_until(h, sched, wake, wake + timedelta(hours=3), timedelta(minutes=15))
    runs = ran(later, Market.IN)
    assert list(runs) == [d3], "d2 is not traded late; d3 runs once at 19:00"
    assert not h.store.session_attempts("daily", "IN", d2, "PAPER")
    out = runs[d3]
    assert out.summary["settled_fills"] == len(sent), "d1 orders filled at d2's open, replayed on wake"
    again = tick_until(h, sched, wake + timedelta(hours=4), wake + timedelta(hours=5), timedelta(minutes=15))
    assert not ran(again, Market.IN), "idempotent: no second run for d3"


def test_dst_switch_week_us_runs_each_morning_at_0900_ist(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.US)
    h.settings = _only(h, Market.US)
    sched = scheduler_for(h)
    sessions = [s for s in h.fx.sessions if date(2026, 3, 4) <= s <= date(2026, 3, 11)]
    start = datetime(2026, 3, 5, 6, 0, tzinfo=IST)
    end = datetime(2026, 3, 12, 12, 0, tzinfo=IST)
    outcomes = tick_until(h, sched, start, end, timedelta(minutes=15))
    runs = ran(outcomes, Market.US)
    expected = [s for s in sessions if datetime.combine(s + timedelta(days=1), datetime.min.time(), IST)
                .replace(hour=9) <= end and s >= date(2026, 3, 4)]
    assert sorted(runs) == expected and all(o.status == "succeeded" for o in runs.values()), runs
    for session in expected:
        record = h.store.session_attempts("daily", "US", session, "PAPER")[0]
        started = record.started_at.astimezone(IST)
        close = datetime.combine(session, datetime.min.time(), NY).replace(hour=16).astimezone(IST)
        assert started.date() == session + timedelta(days=1) and started.hour == 9 and started.minute < 15
        assert started > close
        nxt = min(s for s in h.fx.sessions if s > session)
        assert started < datetime.combine(nxt, datetime.min.time(), NY).replace(hour=9, minute=30).astimezone(IST)
    # around the switch (Sun 2026-03-08) the U.S. close moved from 02:30 to 01:30 IST; the run stayed 09:00
    assert date(2026, 3, 6) in runs and date(2026, 3, 9) in runs


def _payload(holidays: dict[date, str]) -> bytes:
    rows = [{"tradingDate": d.strftime("%d-%b-%Y"), "weekDay": d.strftime("%A"), "description": name,
             "morning_session": None, "evening_session": None, "Sr_no": i + 1}
            for i, (d, name) in enumerate(sorted(holidays.items()))]
    return json.dumps({"CM": rows, "FO": rows}).encode()


def test_year_rollover_and_new_holiday_reach_the_scheduler_without_manual_edits(tmp_path: Path) -> None:
    h = Harness(tmp_path, Market.IN)
    state_dir = h.settings.paths.state_dir
    schedule = h.settings.schedules[Market.IN]
    now = datetime(2026, 12, 1, 9, tzinfo=IST)
    with pytest.raises(CalendarCoverageError):
        load_calendars(state_dir)[Market.IN].is_session(date(2027, 1, 4))  # unknown year: fail closed

    bundled = {d: n for d, n in NSECalendar.bundled().holidays.items() if d.year == 2026}
    new_holiday = {**bundled, date(2026, 12, 15): "Special holiday (published mid-year)"}
    year_2027 = {date(2027, 1, 1): "New Year", date(2027, 1, 26): "Republic Day", date(2027, 3, 22): "Holi",
                 date(2027, 3, 26): "Good Friday", date(2027, 4, 14): "Ambedkar Jayanti",
                 date(2027, 5, 1): "Maharashtra Day", date(2027, 10, 29): "Diwali"}
    for payload in (_payload(new_holiday), _payload(year_2027)):
        report = sync_nse_holidays(state_dir, fake_http(FakeSession({"holiday-master": [FakeResponse(200, payload)]})),
                                   now=now)
        assert report.status == "updated", report

    cal = trading_calendar(h.settings)  # what the scheduler tick uses: bundled + synced snapshots
    assert not cal.is_trading_day(Market.IN, date(2026, 12, 15)), "newly published holiday closes the date"
    assert cal.is_trading_day(Market.IN, date(2026, 12, 16))
    assert not cal.is_trading_day(Market.IN, date(2027, 1, 1)) and cal.is_trading_day(Market.IN, date(2027, 1, 4))
    nxt = next_run(schedule, cal, datetime(2026, 12, 31, 20, tzinfo=IST))
    assert nxt is not None and nxt[0] == date(2027, 1, 4)
    assert nxt[1].astimezone(IST) == datetime(2027, 1, 4, 19, tzinfo=IST)
    before = next_run(schedule, cal, datetime(2026, 12, 14, 20, tzinfo=IST))
    assert before is not None and before[0] == date(2026, 12, 16), "no run is scheduled on the new holiday"


def _only(h: Harness, market: Market):  # type: ignore[no-untyped-def]
    from dataclasses import replace

    return replace(h.settings, markets=(market,), schedules={market: h.settings.schedules[market]})
