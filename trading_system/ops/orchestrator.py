"""Orchestrator: locks, scheduling decisions, pipeline execution, alerts."""

from __future__ import annotations

import importlib
import inspect
import logging
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from trading_system.core.models import Market, TradingMode

from .components import Components, ComponentsUnavailableError
from .config import ConfigError, MarketSchedule, Settings
from .killswitch import FileKillSwitch, Heartbeat
from .logging_setup import log_context
from .notify import AlertManager
from .pipeline import Pipeline, RunContext, Step, default_steps, reconcile_steps, report_steps
from .schedule import (
    TradingCalendar,
    WeekdayCalendar,
    due_decision,
    latest_session,
    next_run,
    session_run_at,
)
from .state import ABANDONED, BLOCKED, FAILED, SKIPPED, SUCCEEDED, StateStore

log = logging.getLogger("trading_system.ops.orchestrator")

ComponentsFactory = Callable[[Settings, Market], Components]

EXIT_CODES = {SUCCEEDED: 0, SKIPPED: 0, FAILED: 1, BLOCKED: 2}
RETRY_BASE = timedelta(minutes=15)   # one scheduler tick
RETRY_MAX = timedelta(hours=2)
TICK_SLACK = timedelta(minutes=2)    # OS timer jitter vs. the previous attempt's finish time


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
            if decision.session_date:
                for dead in self.store.reap_stale(kind="daily", market=market.value,
                                                  session_date=decision.session_date, mode=self.mode.value,
                                                  stale_after=self.settings.lock_stale_after):
                    self._alert_abandoned(market, dead.run_id, decision.session_date, dead.orders_submitted)
                settled = self.store.session_settled("daily", market.value, decision.session_date, self.mode.value)
                if settled == "succeeded":
                    return None, f"session {decision.session_date} already completed"
                if settled == "orders_submitted":
                    return None, (f"session {decision.session_date}: orders already submitted by an earlier "
                                  f"attempt; automatic retry disabled (reconcile, then --force if needed)")
                wait = self._retry_wait(market, decision.session_date, now)
                if wait is not None:
                    return None, wait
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

    def _retry_wait(self, market: Market, session_date: date, now: datetime) -> str | None:
        """Backoff for automatic retries of failed/blocked attempts (data outages, quality gate, kill switch).

        Only attempts that never submitted orders reach here (those are never retried automatically).
        "Data not published yet" attempts retry every ``schedule.data_retry`` (default 30 min); other
        failures wait RETRY_BASE, 2x, 4x ... capped at RETRY_MAX after the latest unsuccessful attempt.
        Waits are compared with TICK_SLACK so a 15-minute OS timer that fires a few seconds "early"
        relative to the previous run's finish does not push the retry a whole tick later.
        """
        failed = [r for r in self.store.session_attempts("daily", market.value, session_date, self.mode.value)
                  if r.status in (FAILED, BLOCKED, ABANDONED)]
        if not failed:
            return None
        latest = max(failed, key=lambda r: r.finished_at or r.heartbeat_at)
        last = latest.finished_at or latest.heartbeat_at
        if latest.summary.get("data_pending"):
            wait = self._schedule(market).data_retry
        else:
            wait = min(RETRY_BASE * 2 ** (len(failed) - 1), RETRY_MAX)
        if now - last >= wait - TICK_SLACK:
            return None
        kind = "waiting for official data" if latest.summary.get("data_pending") else latest.status
        return (f"session {session_date}: attempt {len(failed)} was {kind}; automatic retry "
                f"after {(last + wait).isoformat(timespec='minutes')}")

    def _data_pending_cutoff(self, market: Market, session_date: date) -> datetime | None:
        try:
            sched = self._schedule(market)
            return session_run_at(sched, self.calendar, session_date) + sched.max_catchup
        except Exception:
            log.debug("data-pending cutoff unknown for %s %s", market.value, session_date, exc_info=True)
            return None

    def _alert_data_pending(self, market: Market, run_id: str, session_date: date, reason: str) -> None:
        """One alert per run key: earlier data-pending attempts for this session already alerted."""
        earlier = [r for r in self.store.session_attempts("daily", market.value, session_date, self.mode.value)
                   if r.run_id != run_id and r.summary.get("data_pending")]
        if earlier:
            log.info("still waiting for official data (%d earlier attempt(s)); not re-alerting", len(earlier))
            return
        cutoff = self._data_pending_cutoff(market, session_date)
        tz = self.settings.display_timezone
        self.alerts.data_pending(market=market.value, run_id=run_id, session_date=session_date, reason=reason,
                                 retry_every=self._schedule(market).data_retry,
                                 cutoff="the catch-up cutoff" if cutoff is None
                                 else cutoff.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z"))

    def _alert_unavailable(self, kind: str, market: Market, run_id: str, session_date: date, reason: str) -> None:
        """A daily run skipped because its broker/components are unavailable (e.g. IB Gateway not logged in).

        Daily skips are retried on every tick until the catch-up cutoff; alert once per session (WARNING), not
        per tick. Other run kinds keep the plain INFO notice."""
        if kind != "daily":
            self.alerts.info("Run skipped", reason, market=market.value)
            return
        earlier = [r for r in self.store.session_attempts("daily", market.value, session_date, self.mode.value)
                   if r.run_id != run_id and r.summary.get("components_unavailable")]
        if earlier:
            log.info("still unavailable (%d earlier skip(s) this session); not re-alerting", len(earlier))
            return
        cutoff = self._data_pending_cutoff(market, session_date)
        until = ("the catch-up cutoff" if cutoff is None
                 else cutoff.astimezone(self.settings.display_timezone).strftime("%Y-%m-%d %H:%M %Z"))
        self.alerts.broker_unavailable(market=market.value, run_id=run_id, session_date=session_date,
                                       reason=reason, cutoff=until)

    def _build_components(self, market: Market, session_date: date) -> Components:
        """Call the factory; pass ``session_date`` only if the factory accepts it."""
        try:
            params = inspect.signature(self.components_factory).parameters
        except (TypeError, ValueError):
            params = {}  # type: ignore[assignment]
        if "session_date" in params:
            return self.components_factory(self.settings, market, session_date=session_date)  # type: ignore[call-arg]
        return self.components_factory(self.settings, market)

    def _alert_abandoned(self, market: Market, run_id: str, session_date: date, orders_submitted: bool) -> None:
        error = ("previous run stopped heartbeating AFTER submitting orders; marked abandoned. Reconcile with the "
                 "broker before any --force re-run" if orders_submitted
                 else "previous run stopped heartbeating; marked abandoned")
        self.alerts.failure(market=market.value, run_id=run_id, step="(abandoned)", error=error,
                            session_date=session_date)

    def _skip(self, kind: str, market: Market, session_date: date | None, reason: str) -> RunOutcome:
        run_id = new_run_id(kind, market.value, self.clock())
        self.store.record_skip(run_id=run_id, kind=kind, market=market.value, session_date=session_date,
                               mode=self.mode.value, reason=reason)
        log.info("run skipped: %s", reason, extra={"market": market.value})
        return RunOutcome(SKIPPED, kind, market.value, run_id, session_date, reason)

    def _execute(self, kind: str, market: Market, session_date: date, steps: Sequence[Step], *, force: bool,
                 dry_run: bool, notify_summary: bool = True) -> RunOutcome:
        if self.mode is TradingMode.LIVE and not self.settings.allow_live:
            raise ConfigError("refusing to run in LIVE mode without trading.allow_live = true")
        started = self.clock()
        run_id = new_run_id(kind, market.value, started)
        with log_context(run_id=run_id, market=market.value, kind=kind, session_date=session_date.isoformat(),
                         mode=self.mode.value):
            lock = self.store.acquire_run(run_id=run_id, kind=kind, market=market.value, session_date=session_date,
                                          mode=self.mode.value, stale_after=self.settings.lock_stale_after,
                                          force=force)
            if lock.takeover_of:
                log.warning("took over stale run %s", lock.takeover_of)
                prior = self.store.get_run(lock.takeover_of)
                self._alert_abandoned(market, lock.takeover_of, session_date,
                                      bool(prior and prior.orders_submitted))
            if not lock.acquired:
                reason = f"{lock.reason} (run {lock.existing_run_id})"
                log.info("run not started: %s", reason)
                if lock.reason == "in_progress":
                    self.alerts.info("Run already in progress; duplicate trigger ignored", reason,
                                     market=market.value)
                if lock.reason == "orders_already_submitted":
                    self.alerts.failure(
                        market=market.value, run_id=lock.existing_run_id, step="(retry refused)",
                        error="orders were already submitted for this session; reconcile, then use --force "
                              "only after verifying positions", session_date=session_date)
                    return RunOutcome(BLOCKED, kind, market.value, None, session_date, reason)
                return RunOutcome(SKIPPED, kind, market.value, None, session_date, reason)
            log.info("run started", extra={"force": force, "dry_run": dry_run})
            if self.heartbeat is not None:
                self.heartbeat.beat("running", run_id=run_id, market=market.value, kind=kind)

            status, error, failed_step = FAILED, None, None
            ctx: RunContext | None = None
            setup_error: Exception | None = None
            components: Components | None = None
            try:
                components = self._build_components(market, session_date)
            except ComponentsUnavailableError as exc:
                reason = f"components unavailable: {exc}"
                log.warning("run skipped: %s", reason)
                self.store.finish_run(run_id, SKIPPED, summary={"reason": reason, "components_unavailable": True})
                self._alert_unavailable(kind, market, run_id, session_date, reason)
                if self.heartbeat is not None:
                    self.heartbeat.beat("idle", run_id=run_id, market=market.value, last_status=SKIPPED)
                return RunOutcome(SKIPPED, kind, market.value, run_id, session_date, reason)
            except Exception as exc:
                setup_error = exc
            try:
                if setup_error is not None or components is None:
                    raise setup_error or RuntimeError("components factory returned nothing")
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
            finally:
                if components is not None:
                    components.close()
            finished = self.clock()
            summary: dict[str, Any] = {
                "session_date": session_date.isoformat(), "status": status, "mode": self.mode.value,
                "duration_s": round((finished - started).total_seconds(), 1),
            }
            if ctx is not None:
                summary.update(ctx.summary)
                withheld = int(ctx.artifacts.get("withheld_orders", 0) or 0)
                if withheld:
                    summary.update(trading_halted=True, halt_reason=ctx.halt_reason)
                    # Orders were withheld (none sent): keep the session retryable after release.
                    if status == SUCCEEDED:
                        status = BLOCKED
                        summary["status"] = status
                        error = f"kill switch: {ctx.halt_reason}"
            if failed_step:
                summary["failed_step"] = failed_step
            if dry_run:
                summary["dry_run"] = True
            if status in (FAILED, BLOCKED) and summary.get("orders_submitted"):
                self.alerts.failure(
                    market=market.value, run_id=run_id, step=f"{failed_step or 'run'} (after order submission)",
                    error="orders were already submitted; automatic retries are disabled for this session. "
                          "Reconcile with the broker; use run-daily --force only after verifying positions.",
                    session_date=session_date)
            if not self.store.finish_run(run_id, status, error=error, summary=summary):
                log.error("run %s no longer owned its lock; final status %s not recorded", run_id, status)
            if self.heartbeat is not None:
                self.heartbeat.beat("failed" if status == FAILED else "idle", run_id=run_id, market=market.value,
                                    last_status=status, error=error)
            log.info("run finished: %s", status, extra={"summary": summary})
            outcome = RunOutcome(status, kind, market.value, run_id, session_date, error or "", summary)
            data_pending = bool(summary.get("data_pending")) and not summary.get("orders_submitted")
            if data_pending and kind == "daily" and not force:
                self._alert_data_pending(market, run_id, session_date, str(summary["data_pending"]))
            elif notify_summary and kind == "daily":
                self.alerts.daily_summary(market=market.value, run_id=run_id, summary=summary)
            if self.on_finished is not None:
                try:
                    self.on_finished(outcome)
                except Exception:
                    log.exception("on_finished hook failed")
            return outcome


class Scheduler:
    """The single scheduler: ``tick()`` runs every due market session, then the due maintenance jobs.

    ``scheduler --once`` (one tick) is what the OS timer runs every 15 minutes (Windows Task Scheduler,
    systemd timer); ``run_forever`` is the long-running alternative (containers). Ticks are idempotent:
    a session runs at most once (SQLite run lock), catches up after sleep within its catch-up window and
    is never re-submitted automatically once orders went out. ``stop()`` interrupts the sleep.
    """

    def __init__(self, orchestrator: Orchestrator, *, poll_seconds: int,
                 sleep: Callable[[float], None] | None = None, maintenance: bool | None = None,
                 maintenance_runner: Callable[[datetime], Mapping[str, Any]] | None = None,
                 after_tick: Callable[[], Any] | None = None) -> None:
        self.orchestrator = orchestrator
        self.poll_seconds = poll_seconds
        self._wake = threading.Event()
        self._sleep = sleep or (lambda seconds: self._wake.wait(seconds) and None)
        self.stopped = False
        settings = orchestrator.settings
        self.maintenance = settings.maintenance_enabled if maintenance is None else maintenance
        self._maintenance_runner = maintenance_runner
        # Runs after this tick's markets, maintenance and heartbeat (e.g. the sandbox companion process);
        # its errors are logged only and never change this tick's outcome.
        self._after_tick = after_tick
        self.last_maintenance: dict[str, Any] = {}
        self.last_after_tick: Any = None
        self.tick_errors = 0

    def stop(self, *_: Any) -> None:
        self.stopped = True
        self._wake.set()

    def _run_maintenance(self, now: datetime) -> dict[str, Any]:
        orch = self.orchestrator
        try:
            if self._maintenance_runner is not None:
                return dict(self._maintenance_runner(now))
            from .maintenance import run_maintenance

            return run_maintenance(orch.settings, orch.alerts, now)
        except Exception as exc:  # keep the scheduler alive
            log.exception("maintenance failed")
            try:
                orch.alerts.failure(market=None, run_id=None, step="maintenance", error=exc)
            except Exception:
                log.exception("could not alert on maintenance failure")
            return {"(maintenance)": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}}

    def tick(self) -> list[RunOutcome]:
        outcomes = []
        self.tick_errors = 0
        if self.orchestrator.heartbeat is not None:
            self.orchestrator.heartbeat.beat("scheduler-tick", tick_started=self.orchestrator.clock().isoformat())
        for market in self.orchestrator.settings.markets:
            try:
                outcome = self.orchestrator.run_daily(market, if_due=True)
            except Exception as exc:  # keep the loop alive
                self.tick_errors += 1
                log.exception("scheduler tick failed for %s", market.value)
                self.orchestrator.alerts.failure(market=market.value, run_id=None, step="scheduler", error=exc)
                continue
            outcomes.append(outcome)
        now = self.orchestrator.clock()
        if self.maintenance:
            self.last_maintenance = self._run_maintenance(now)
        if self.orchestrator.heartbeat is not None:
            self.orchestrator.heartbeat.beat(
                "scheduler-idle", last_tick=now.isoformat(),
                runs={o.market: {"status": o.status, "session_date": o.session_date, "reason": o.reason}
                      for o in outcomes},
                maintenance_ran={k: bool(v.get("ok")) for k, v in self.last_maintenance.items()
                                 if isinstance(v, Mapping)},
                next_runs={k: (v[1].isoformat() if v else None) for k, v in self.orchestrator.next_runs().items()})
        if self._after_tick is not None:
            try:
                self.last_after_tick = self._after_tick()
            except Exception:
                log.exception("after-tick hook failed (ignored; this tick's outcome is unchanged)")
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
