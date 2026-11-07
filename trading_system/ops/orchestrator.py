"""Orchestrator: locks, scheduling decisions, pipeline execution, alerts."""

from __future__ import annotations

import importlib
import inspect
import logging
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from trading_system.core.models import Market, TradingMode

from .components import Components
from .config import ConfigError, MarketSchedule, Settings
from .killswitch import FileKillSwitch, Heartbeat
from .logging_setup import log_context
from .notify import AlertManager
from .pipeline import Pipeline, RunContext, Step, default_steps, reconcile_steps, report_steps
from .schedule import TradingCalendar, WeekdayCalendar, due_decision, latest_session, next_run
from .state import BLOCKED, FAILED, SKIPPED, SUCCEEDED, StateStore

log = logging.getLogger("trading_system.ops.orchestrator")

ComponentsFactory = Callable[[Settings, Market], Components]

EXIT_CODES = {SUCCEEDED: 0, SKIPPED: 0, FAILED: 1, BLOCKED: 2}


@dataclass(frozen=True)
class RunOutcome:
    status: str
    kind: str
    market: str
    run_id: str | None
    session_date: date | None
    reason: str = ""
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.status, 1)


def load_factory(dotted: str) -> ComponentsFactory:
    module_name, _, attr = dotted.partition(":")
    if not module_name or not attr:
        raise ConfigError(f"components factory must be 'module:function', got {dotted!r}")
    try:
        obj: Any = importlib.import_module(module_name)
    except ImportError as exc:
        raise ConfigError(f"cannot import components factory module {module_name!r}: {exc}") from exc
    for part in attr.split("."):
        obj = getattr(obj, part, None)
        if obj is None:
            raise ConfigError(f"components factory {dotted!r} not found")
    if not callable(obj):
        raise ConfigError(f"components factory {dotted!r} is not callable")
    return obj  # type: ignore[no-any-return,unused-ignore]


def new_run_id(kind: str, market: str, now: datetime) -> str:
    return f"{kind}-{market}-{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        *,
        store: StateStore,
        alerts: AlertManager,
        kill_switch: FileKillSwitch,
        components_factory: ComponentsFactory,
        heartbeat: Heartbeat | None = None,
        calendar: TradingCalendar | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        steps_factory: Callable[[], Sequence[Step]] = default_steps,
        on_finished: Callable[[RunOutcome], None] | None = None,
    ) -> None:
        if settings.mode is TradingMode.LIVE and not settings.allow_live:
            raise ConfigError("refusing to orchestrate LIVE mode without trading.allow_live = true")
        self.settings = settings
        self.store = store
        self.alerts = alerts
        self.kill_switch = kill_switch
        self.components_factory = components_factory
        self.heartbeat = heartbeat
        self.calendar = calendar or WeekdayCalendar.from_schedules(settings.schedules)
        self.clock = clock
        self.steps_factory = steps_factory
        self.on_finished = on_finished

    @property
    def mode(self) -> TradingMode:
        return self.settings.mode

    def _schedule(self, market: Market) -> MarketSchedule:
        if market not in self.settings.schedules:
            raise ConfigError(f"market {market.value} is not enabled (trading.markets)")
        return self.settings.schedules[market]

    # ------------------------------------------------------------------ public API

    def resolve_session(self, market: Market, *, if_due: bool) -> tuple[date | None, str]:
        sched = self._schedule(market)
        now = self.clock()
        if if_due:
            decision = due_decision(sched, self.calendar, now)
            if not decision.due:
                return None, decision.reason
            if decision.session_date and self.store.has_succeeded("daily", market.value, decision.session_date,
                                                                  self.mode.value):
                return None, f"session {decision.session_date} already completed"
            return decision.session_date, "due"
        session = latest_session(sched, self.calendar, now)
        return session, "latest completed session" if session else "no recent trading session"

    def run_daily(self, market: Market, *, session_date: date | None = None, if_due: bool = False,
                  force: bool = False, dry_run: bool = False) -> RunOutcome:
        if session_date is None:
            session_date, reason = self.resolve_session(market, if_due=if_due)
            if session_date is None:
                log.info("daily run not due: %s", reason, extra={"market": market.value})
                return RunOutcome(SKIPPED, "daily", market.value, None, None, reason)
        elif not self.calendar.is_trading_day(market, session_date) and not force:
            return self._skip("daily", market, session_date, f"{session_date} is not a trading day")
        return self._execute("daily", market, session_date, self.steps_factory(), force=force, dry_run=dry_run)

    def reconcile(self, market: Market, *, session_date: date | None = None) -> RunOutcome:
        session_date = session_date or latest_session(self._schedule(market), self.calendar, self.clock())
        if session_date is None:
            return RunOutcome(SKIPPED, "reconcile", market.value, None, None, "no recent session")
        return self._execute("reconcile", market, session_date, reconcile_steps(), force=True, dry_run=False)

    def report(self, market: Market, *, session_date: date | None = None) -> RunOutcome:
        session_date = session_date or latest_session(self._schedule(market), self.calendar, self.clock())
        if session_date is None:
            return RunOutcome(SKIPPED, "report", market.value, None, None, "no recent session")
        return self._execute("report", market, session_date, report_steps(), force=True, dry_run=True,
                             notify_summary=False)

    def next_runs(self) -> dict[str, tuple[date, datetime] | None]:
        now = self.clock()
        return {m.value: next_run(self._schedule(m), self.calendar, now) for m in self.settings.markets}

    # ------------------------------------------------------------------ internals

    def _build_components(self, market: Market, session_date: date) -> Components:
        """Call the factory; pass ``session_date`` only if the factory accepts it."""
        try:
            params = inspect.signature(self.components_factory).parameters
        except (TypeError, ValueError):
            params = {}  # type: ignore[assignment]
        if "session_date" in params:
            return self.components_factory(self.settings, market, session_date=session_date)  # type: ignore[call-arg]
        return self.components_factory(self.settings, market)

    def _skip(self, kind: str, market: Market, session_date: date | None, reason: str) -> RunOutcome:
        run_id = new_run_id(kind, market.value, self.clock())
        self.store.record_skip(run_id=run_id, kind=kind, market=market.value, session_date=session_date,
                               mode=self.mode.value, reason=reason)
        log.info("run skipped: %s", reason, extra={"market": market.value})
        return RunOutcome(SKIPPED, kind, market.value, run_id, session_date, reason)

    def _execute(self, kind: str, market: Market, session_date: date, steps: Sequence[Step], *, force: bool,
                 dry_run: bool, notify_summary: bool = True) -> RunOutcome:
        started = self.clock()
        run_id = new_run_id(kind, market.value, started)
        with log_context(run_id=run_id, market=market.value, kind=kind, session_date=session_date.isoformat(),
                         mode=self.mode.value):
            lock = self.store.acquire_run(run_id=run_id, kind=kind, market=market.value, session_date=session_date,
                                          mode=self.mode.value, stale_after=self.settings.lock_stale_after,
                                          force=force)
            if not lock.acquired:
                reason = f"{lock.reason} (run {lock.existing_run_id})"
                log.info("run not started: %s", reason)
                if lock.reason == "in_progress":
                    self.alerts.info("Run already in progress; duplicate trigger ignored", reason,
                                     market=market.value)
                return RunOutcome(SKIPPED, kind, market.value, None, session_date, reason)
            if lock.takeover_of:
                log.warning("took over stale run %s", lock.takeover_of)
                self.alerts.failure(market=market.value, run_id=lock.takeover_of, step="(abandoned)",
                                    error="previous run stopped heartbeating; marked abandoned",
                                    session_date=session_date)
            log.info("run started", extra={"force": force, "dry_run": dry_run})
            if self.heartbeat is not None:
                self.heartbeat.beat("running", run_id=run_id, market=market.value, kind=kind)

            status, error, failed_step = FAILED, None, None
            ctx: RunContext | None = None
            try:
                components = self._build_components(market, session_date)
                if components.calendar is not None and kind == "daily" and not force \
                        and not components.calendar.is_trading_day(market, session_date):
                    self.store.finish_run(run_id, SKIPPED, summary={"reason": "holiday per data calendar"})
                    return RunOutcome(SKIPPED, kind, market.value, run_id, session_date, "holiday per data calendar")
                ctx = RunContext(run_id=run_id, kind=kind, market=market, session_date=session_date, mode=self.mode,
                                 components=components, store=self.store, alerts=self.alerts,
                                 kill_switch=self.kill_switch, heartbeat=self.heartbeat, dry_run=dry_run,
                                 clock=self.clock)
                ctx.artifacts["abort_on_reconcile_break"] = self.settings.abort_on_reconcile_break
                result = Pipeline(steps).run(ctx)
                status, failed_step = result.status, result.failed_step
                error = f"{type(result.error).__name__}: {result.error}" if result.error else None
            except Exception as exc:  # factory/setup failures
                error = f"{type(exc).__name__}: {exc}"
                log.exception("run setup failed")
                self.alerts.failure(market=market.value, run_id=run_id, step="setup", error=exc,
                                    session_date=session_date)
            finished = self.clock()
            summary: dict[str, Any] = {
                "session_date": session_date.isoformat(), "status": status, "mode": self.mode.value,
                "duration_s": round((finished - started).total_seconds(), 1),
            }
            if ctx is not None:
                summary.update(ctx.summary)
                if ctx.trading_halted:
                    summary.update(trading_halted=True, halt_reason=ctx.halt_reason)
                    # Orders were withheld: keep the session retryable after the switch is released.
                    if status == SUCCEEDED and ctx.artifacts.get("approved"):
                        status = BLOCKED
                        summary["status"] = status
                        error = f"kill switch: {ctx.halt_reason}"
            if failed_step:
                summary["failed_step"] = failed_step
            if dry_run:
                summary["dry_run"] = True
            self.store.finish_run(run_id, status, error=error, summary=summary)
            if self.heartbeat is not None:
                self.heartbeat.beat("failed" if status == FAILED else "idle", run_id=run_id, market=market.value,
                                    last_status=status, error=error)
            log.info("run finished: %s", status, extra={"summary": summary})
            outcome = RunOutcome(status, kind, market.value, run_id, session_date, error or "", summary)
            if notify_summary and kind == "daily":
                self.alerts.daily_summary(market=market.value, run_id=run_id, summary=summary)
            if self.on_finished is not None:
                try:
                    self.on_finished(outcome)
                except Exception:
                    log.exception("on_finished hook failed")
            return outcome


class Scheduler:
    """Long-running loop (containers/systemd alternative to OS timers). ``stop()`` interrupts the sleep."""

    def __init__(self, orchestrator: Orchestrator, *, poll_seconds: int,
                 sleep: Callable[[float], None] | None = None) -> None:
        self.orchestrator = orchestrator
        self.poll_seconds = poll_seconds
        self._wake = threading.Event()
        self._sleep = sleep or (lambda seconds: self._wake.wait(seconds) and None)
        self.stopped = False

    def stop(self, *_: Any) -> None:
        self.stopped = True
        self._wake.set()

    def tick(self) -> list[RunOutcome]:
        outcomes = []
        for market in self.orchestrator.settings.markets:
            try:
                outcome = self.orchestrator.run_daily(market, if_due=True)
            except Exception as exc:  # keep the loop alive
                log.exception("scheduler tick failed for %s", market.value)
                self.orchestrator.alerts.failure(market=market.value, run_id=None, step="scheduler", error=exc)
                continue
            outcomes.append(outcome)
        if self.orchestrator.heartbeat is not None:
            self.orchestrator.heartbeat.beat("scheduler-idle", next_runs={
                k: (v[1].isoformat() if v else None) for k, v in self.orchestrator.next_runs().items()})
        return outcomes

    def seconds_until_next(self) -> float:
        now = self.orchestrator.clock()
        upcoming = [v[1] for v in self.orchestrator.next_runs().values() if v]
        if not upcoming:
            return float(self.poll_seconds)
        delta = (min(upcoming) - now) + timedelta(seconds=5)
        return max(1.0, min(float(self.poll_seconds), delta.total_seconds()))

    def run_forever(self, *, max_ticks: int | None = None) -> None:
        ticks = 0
        while not self.stopped:
            self.tick()
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                return
            self._sleep(self.seconds_until_next())
