"""Laptop sleep / restart / DST behaviour of the single scheduler tick (fake clock, in-memory components)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from trading_system.app.jobs.health import check_missed_runs
from trading_system.core.models import Market
from trading_system.ops.components import Components, QualityResult
from trading_system.ops.config import Settings
from trading_system.ops.maintenance import MaintenanceJob, load_state, run_maintenance
from trading_system.ops.notify import AlertManager, MemoryNotifier
from trading_system.ops.orchestrator import Orchestrator, RunOutcome, Scheduler
from trading_system.ops.schedule import ExchangeTradingCalendar
from trading_system.ops.state import BLOCKED, FAILED, SKIPPED, SUCCEEDED, StateStore
from trading_system.ops.testing import BrokerReconciler, FakeQualityGate, RecordingExecutor

from .conftest import Clock, make_components

IST = ZoneInfo("Asia/Kolkata")
CALENDAR = ExchangeTradingCalendar()


def ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)  # type: ignore[misc]


def missed_alerts(n: MemoryNotifier) -> list[str]:
    return [t for _, t, _ in n.messages if "missed run" in t]


@pytest.fixture
def executor() -> RecordingExecutor:
    return RecordingExecutor()


@pytest.fixture
def scheduler(make_orchestrator: Any, settings: Settings, alerts: AlertManager,
              executor: RecordingExecutor) -> Callable[..., Scheduler]:
    """Scheduler on the shared store; maintenance limited to the hermetic missed_runs job."""
    jobs = {"missed_runs": MaintenanceJob("missed_runs", timedelta(hours=1), check_missed_runs)}

    def _make(factory: Any = None) -> Scheduler:
        orch: Orchestrator = make_orchestrator(factory or (lambda s, m: make_components(m, executor=executor)),
                                               calendar=CALENDAR)
        return Scheduler(orch, poll_seconds=900, sleep=lambda s: None, maintenance=True,
                         maintenance_runner=lambda now: run_maintenance(settings, alerts, now, jobs=jobs))
    return _make


def by_market(outcomes: list[RunOutcome]) -> dict[str, RunOutcome]:
    return {o.market: o for o in outcomes}


def test_wake_inside_catchup_window_runs_session_exactly_once(scheduler: Callable[..., Scheduler], clock: Clock,
                                                               executor: RecordingExecutor, store: StateStore,
                                                               notifier: MemoryNotifier) -> None:
    sched = scheduler()
    clock.now = ist(2026, 11, 6, 18, 30).astimezone(UTC)  # last tick before the lid closes (US Thu expired)
    assert [o.status for o in sched.tick()] == [SKIPPED, SKIPPED]
    clock.now = ist(2026, 11, 7, 7, 30).astimezone(UTC)   # wake 12.5 h after the 19:00 IST run time
    first = by_market(sched.tick())
    assert first["IN"].status == SUCCEEDED and first["IN"].session_date == date(2026, 11, 6)
    assert first["US"].status == SKIPPED  # Friday's U.S. run is at 09:00 IST
    for _ in range(4):  # Task Scheduler fires again (resume event, 15-minute repetition, logon)
        clock.advance(minutes=5)
        assert by_market(sched.tick())["IN"].status == SKIPPED
    assert len([o for o in executor.orders if o.instrument.market is Market.IN]) == 3
    assert len(store.session_attempts("daily", "IN", date(2026, 11, 6), "PAPER")) == 1
    assert missed_alerts(notifier) == []


def test_wake_after_window_skips_and_alerts_missed_run_once(scheduler: Callable[..., Scheduler], clock: Clock,
                                                             executor: RecordingExecutor, store: StateStore,
                                                             notifier: MemoryNotifier, settings: Settings) -> None:
    sched = scheduler()
    clock.now = ist(2026, 11, 6, 18, 30).astimezone(UTC)  # running before; missed-run baseline recorded
    assert [o.status for o in sched.tick()] == [SKIPPED, SKIPPED]
    clock.now = ist(2026, 11, 7, 8, 30).astimezone(UTC)   # asleep 18:30 -> 08:30 (IN window ended 08:00)
    out = by_market(sched.tick())
    assert out["IN"].status == SKIPPED and "expired" in out["IN"].reason
    assert executor.orders == []  # never trades a stale session
    alerts = missed_alerts(notifier)
    assert len(alerts) == 1 and "IN 2026-11-06" in alerts[0] and "not traded" in alerts[0]
    assert "US" not in alerts[0]  # US Thursday was before the baseline; Friday's window not over yet
    clock.now = ist(2026, 11, 7, 9, 5).astimezone(UTC)
    assert by_market(sched.tick())["US"].status == SUCCEEDED
    for hours in (1, 2, 30):  # hourly job runs again, also after a restart: no repeat alert
        clock.now = ist(2026, 11, 7, 9, 5).astimezone(UTC) + timedelta(hours=hours)
        scheduler().tick()
    assert len(missed_alerts(notifier)) == 1
    events = store.events(category="maintenance")
    assert any(e.details.get("sessions") == ["2026-11-06"] for e in events)


def test_missed_runs_baseline_prevents_false_alarm_after_install(scheduler: Callable[..., Scheduler],
                                                                 clock: Clock, notifier: MemoryNotifier) -> None:
    clock.now = ist(2026, 11, 9, 12, 0).astimezone(UTC)  # first ever tick: Friday/Thursday windows long gone
    scheduler().tick()
    clock.advance(hours=2)
    scheduler().tick()
    assert missed_alerts(notifier) == []


def test_overlapping_ticks_never_both_run(scheduler: Callable[..., Scheduler], clock: Clock,
                                          executor: RecordingExecutor) -> None:
    nested: list[list[RunOutcome]] = []
    holder: dict[str, Scheduler] = {}

    def factory(s: Settings, m: Market) -> Components:
        if m is Market.IN and not nested:
            nested.append(holder["other"].tick())  # a second tick (other process) while IN is running
        return make_components(m, executor=executor)

    holder["other"] = scheduler()
    first = scheduler(factory)
    clock.now = ist(2026, 11, 6, 19, 5).astimezone(UTC)
    out = by_market(first.tick())
    assert out["IN"].status == SUCCEEDED
    inner = by_market(nested[0])
    assert inner["IN"].status == SKIPPED and "in_progress" in inner["IN"].reason
    assert len(executor.orders) == 3


def test_session_with_submitted_orders_is_never_retried_after_restart(scheduler: Callable[..., Scheduler],
                                                                      clock: Clock, executor: RecordingExecutor,
                                                                      notifier: MemoryNotifier) -> None:
    def factory(s: Settings, m: Market) -> Components:
        c = make_components(m, executor=executor)
        c.reconciler = BrokerReconciler(c.broker, breaks=["MOO orders still open"])  # type: ignore[arg-type]
        return c

    clock.now = ist(2026, 11, 6, 19, 0).astimezone(UTC)
    first = by_market(scheduler(factory).tick())
    assert first["IN"].status == FAILED and first["IN"].summary["orders_submitted"] is True
    # Laptop sleeps/reboots repeatedly through the whole catch-up window: fresh scheduler every wake.
    while clock.now < ist(2026, 11, 7, 8, 0).astimezone(UTC):
        clock.advance(minutes=15)
        again = by_market(scheduler(factory).tick())["IN"]
        assert again.status == SKIPPED and again.run_id is None
    assert len(executor.orders) == 3
    assert any("after order submission" in t for _, t, _ in notifier.messages)


def test_data_failures_are_retried_with_backoff_until_data_arrives(scheduler: Callable[..., Scheduler],
                                                                   clock: Clock, executor: RecordingExecutor,
                                                                   store: StateStore) -> None:
    gate = FakeQualityGate(passed=False, issues=["bhavcopy not published yet"])
    sched = scheduler(lambda s, m: make_components(m, executor=executor, quality_gate=gate))
    start = ist(2026, 11, 6, 19, 0).astimezone(UTC)
    attempts: list[tuple[datetime, str]] = []
    for i in range(17):  # 4 hours of 15-minute ticks
        clock.now = start + timedelta(minutes=15 * i)
        o = by_market(sched.tick())["IN"]
        if o.run_id is not None:
            attempts.append((clock.now, o.status))
        if i == 9:
            gate.passed = True  # data shows up at 21:15 IST
    offsets = [(t - start).total_seconds() / 60 for t, _ in attempts]
    assert offsets == [0, 15, 45, 105, 225]  # backoff 15, 30, 60, 120 minutes (cap 2 h)
    assert [s for _, s in attempts] == [BLOCKED] * 4 + [SUCCEEDED]
    assert executor.orders and all(o.instrument.market is Market.IN for o in executor.orders)
    assert store.session_settled("daily", "IN", date(2026, 11, 6), "PAPER") == "succeeded"


class PendingGate(FakeQualityGate):
    """Official session data not published yet (what the app QualityGate reports for stale-only issues)."""

    def evaluate(self, market: Market, session_date: date) -> QualityResult:
        self.calls.append((market, session_date))
        details = {"checked": "fake"} if self.passed else {"checked": "fake", "data_pending": True}
        return QualityResult(self.passed, self.issues, details)


def test_unpublished_data_retries_every_30_minutes_alerts_once_then_succeeds(
        scheduler: Callable[..., Scheduler], clock: Clock, executor: RecordingExecutor, store: StateStore,
        notifier: MemoryNotifier) -> None:
    gate = PendingGate(passed=False,
                       issues=["NIFTYBEES: last bar 2026-11-05 != session 2026-11-06 (stale; not yet published)"])
    sched = scheduler(lambda s, m: make_components(m, executor=executor, quality_gate=gate))
    start = ist(2026, 11, 6, 19, 0).astimezone(UTC)
    attempts: list[tuple[float, str]] = []
    for i in range(13):  # 3 hours of 15-minute ticks; the OS timer fires ~50 s early relative to the run
        clock.now = start + timedelta(minutes=15 * i) - timedelta(seconds=50 if i else 0)
        o = by_market(sched.tick())["IN"]
        if o.run_id is not None:
            attempts.append(((clock.now - start).total_seconds() / 60, o.status))
        if i == 7:
            gate.passed = True  # bhavcopy published at ~20:50 IST
    assert [round(t) for t, _ in attempts] == [0, 29, 59, 89, 119], attempts
    assert [s for _, s in attempts] == [BLOCKED] * 4 + [SUCCEEDED]
    titles = [t for _, t, _ in notifier.messages]
    assert sum("Waiting for official data" in t for t in titles) == 1, titles
    assert not any("Run failed" in t or "Data quality gate FAILED" in t for t in titles), titles
    assert sum("Daily summary" in t for t in titles) == 1  # only the successful attempt
    first = store.session_attempts("daily", "IN", date(2026, 11, 6), "PAPER")[0]
    assert first.summary["data_quality"] == "pending" and first.summary["data_pending"]


def test_unpublished_data_until_cutoff_is_alerted_once_as_not_traded(
        scheduler: Callable[..., Scheduler], clock: Clock, executor: RecordingExecutor, store: StateStore,
        notifier: MemoryNotifier) -> None:
    gate = PendingGate(passed=False, issues=["No valid NSE bhavcopy for 2026-11-06 (DataNotYetPublishedError)"])
    sched = scheduler(lambda s, m: make_components(m, executor=executor, quality_gate=gate))
    start = ist(2026, 11, 6, 18, 45).astimezone(UTC)
    clock.now = start
    while clock.now <= ist(2026, 11, 7, 9, 0).astimezone(UTC):
        sched.tick()
        clock.advance(minutes=15)
    in_attempts = store.session_attempts("daily", "IN", date(2026, 11, 6), "PAPER")
    assert 25 <= len(in_attempts) <= 27 and all(a.status == BLOCKED for a in in_attempts)  # every 30 min
    assert in_attempts[-1].started_at <= ist(2026, 11, 7, 8, 0).astimezone(UTC)
    assert not [o for o in executor.orders if o.instrument.market is Market.IN]
    titles = [t for _, t, _ in notifier.messages]
    assert sum("Waiting for official data" in t and "[IN]" in t for t in titles) == 1, titles
    gave_up = [t for t in titles if "not traded: official data still missing" in t]
    assert len(gave_up) == 1 and "IN session 2026-11-06" in gave_up[0], titles
    assert missed_alerts(notifier) == []  # not a "machine asleep" miss


def test_failed_attempt_retry_is_not_pushed_a_tick_late_by_timer_jitter(
        scheduler: Callable[..., Scheduler], clock: Clock, executor: RecordingExecutor) -> None:
    gate = FakeQualityGate(passed=False, issues=["benchmark: untradeable data"])
    sched = scheduler(lambda s, m: make_components(m, executor=executor, quality_gate=gate))
    start = ist(2026, 11, 6, 19, 0, 53).astimezone(UTC)  # first attempt finished at 19:00:53
    clock.now = start
    assert by_market(sched.tick())["IN"].status == BLOCKED
    clock.now = ist(2026, 11, 6, 19, 15, 4).astimezone(UTC)  # next tick only 14m11s later (production log)
    assert by_market(sched.tick())["IN"].run_id is not None


def test_dst_week_ticks_every_15_minutes(scheduler: Callable[..., Scheduler], clock: Clock,
                                         notifier: MemoryNotifier, settings: Settings) -> None:
    sched = scheduler()
    clock.now = ist(2027, 3, 12, 8, 15).astimezone(UTC)
    end = ist(2027, 3, 16, 23, 59).astimezone(UTC)
    runs: list[tuple[str, date | None, datetime]] = []
    while clock.now <= end:
        for o in sched.tick():
            if o.status == SUCCEEDED:
                runs.append((o.market, o.session_date, clock.now.astimezone(IST)))
        clock.advance(minutes=15)
    assert runs == [
        ("US", date(2027, 3, 11), ist(2027, 3, 12, 9, 0)),   # EST: closed 02:30 IST
        ("IN", date(2027, 3, 12), ist(2027, 3, 12, 19, 0)),
        ("US", date(2027, 3, 12), ist(2027, 3, 13, 9, 0)),   # Sat morning IST; DST starts Sun 03-14
        ("IN", date(2027, 3, 15), ist(2027, 3, 15, 19, 0)),
        ("US", date(2027, 3, 15), ist(2027, 3, 16, 9, 0)),   # EDT: closed 01:30 IST
        ("IN", date(2027, 3, 16), ist(2027, 3, 16, 19, 0)),
    ]
    assert missed_alerts(notifier) == []
    hb = sched.orchestrator.heartbeat.read()  # type: ignore[union-attr]
    assert hb is not None and hb["status"] == "scheduler-idle" and "maintenance_ran" in hb
    state = load_state(settings.paths.state_dir)["missed_runs"]  # hourly job ran throughout the week
    assert state["last_success"] == ist(2027, 3, 16, 23, 15).astimezone(UTC).isoformat()
    assert state["failures"] == 0


def test_unavailable_broker_skips_alert_once_retry_every_tick_then_runs(
        scheduler: Callable[..., Scheduler], clock: Clock, executor: RecordingExecutor, store: StateStore,
        notifier: MemoryNotifier) -> None:
    from trading_system.ops.components import ComponentsUnavailableError

    gateway = {"up": False}

    def factory(s: Settings, m: Market) -> Components:
        if m is Market.US and not gateway["up"]:
            raise ComponentsUnavailableError("IB Gateway/TWS is not listening on 127.0.0.1:4002")
        return make_components(m, executor=executor)

    sched = scheduler(factory)
    clock.now = ist(2026, 11, 10, 9, 0).astimezone(UTC)
    for _ in range(8):  # 2 hours of ticks with the Gateway logged out
        assert by_market(sched.tick())["US"].status == SKIPPED
        clock.advance(minutes=15)
    attempts = store.session_attempts("daily", "US", date(2026, 11, 9), "PAPER")
    assert len(attempts) == 8 and all(a.summary.get("components_unavailable") for a in attempts)
    titles = [t for _, t, _ in notifier.messages]
    assert sum("broker unavailable" in t for t in titles) == 1, titles
    assert not any(t.split("] ")[-1] == "Run skipped" for t in titles)
    gateway["up"] = True  # the operator logs in; the next tick inside the window trades the session
    assert by_market(sched.tick())["US"].status == SUCCEEDED
    assert any(o.instrument.market is Market.US for o in executor.orders)


def test_unavailable_broker_until_cutoff_is_alerted_once_as_not_traded(
        scheduler: Callable[..., Scheduler], clock: Clock, executor: RecordingExecutor,
        notifier: MemoryNotifier) -> None:
    from trading_system.ops.components import ComponentsUnavailableError

    def factory(s: Settings, m: Market) -> Components:
        if m is Market.US:
            raise ComponentsUnavailableError("IB Gateway session not usable")
        return make_components(m, executor=executor)

    sched = scheduler(factory)
    clock.now = ist(2026, 11, 10, 8, 45).astimezone(UTC)
    while clock.now <= ist(2026, 11, 10, 19, 0).astimezone(UTC):
        sched.tick()
        clock.advance(minutes=15)
    titles = [t for _, t, _ in notifier.messages]
    gave_up = [t for t in titles if "not traded: broker still unavailable" in t]
    assert len(gave_up) == 1 and "US session 2026-11-09" in gave_up[0], titles
    assert missed_alerts(notifier) == []
    assert not [o for o in executor.orders if o.instrument.market is Market.US]


def test_after_tick_hook_runs_last_and_its_failure_does_not_change_the_tick(
        scheduler: Callable[..., Scheduler], clock: Clock) -> None:
    sched = scheduler()
    calls: list[str] = []

    def hook() -> None:
        hb = sched.orchestrator.heartbeat.read()  # type: ignore[union-attr]
        calls.append(hb["status"] if hb else "?")
        raise RuntimeError("companion exploded")

    sched._after_tick = hook
    clock.now = ist(2026, 11, 10, 9, 5).astimezone(UTC)
    out = by_market(sched.tick())
    assert out["US"].status == SUCCEEDED and calls == ["scheduler-idle"] and sched.tick_errors == 0
