"""Zero-maintenance housekeeping jobs run by the scheduler (``scheduler`` / ``scheduler --once``).

A job is a named callable with a cadence. The scheduler calls :func:`run_due_jobs` on every tick;
each job's last success is persisted in ``<state_dir>/maintenance.json`` so jobs run at most once per
interval and catch up after the machine was asleep. Jobs never place or modify orders: they refresh
reference data (calendars, universes), check staleness of hand-maintained rates, verify health and
rotate backups, and report problems through the AlertManager.

Register a job by adding it to :data:`JOBS` (or calling :func:`register`); modules in
``trading_system.app.jobs`` are discovered automatically (:func:`discover_jobs`). Run them by hand with
``python -m trading_system maintenance [--list] [--job NAME] [--force]``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from trading_system.core.layout import StateLayout

log = logging.getLogger("trading_system.ops.maintenance")


class AlertSink(Protocol):
    """Subset of ``AlertManager`` used by jobs: ``maintenance(level, title, body, market=, details=)``."""

    def maintenance(self, level: str, title: str, body: str = "", *, market: str | None = None,
                    details: Mapping[str, Any] | None = None) -> None: ...


@dataclass(frozen=True)
class JobContext:
    settings: Any                      # trading_system.ops.config.Settings
    alerts: Any                        # trading_system.ops.notify.AlertManager (or AlertSink-like)
    now: datetime                      # timezone-aware
    state_dir: Path


JobFn = Callable[[JobContext], Mapping[str, Any] | None]


@dataclass(frozen=True)
class MaintenanceJob:
    name: str
    interval: timedelta
    func: JobFn
    description: str = ""


JOBS: dict[str, MaintenanceJob] = {}


def register(job: MaintenanceJob) -> MaintenanceJob:
    JOBS[job.name] = job
    return job


def _state_path(state_dir: Path) -> Path:
    return StateLayout(state_dir).maintenance_file


def load_state(state_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(state_dir).read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state_dir: Path, state: Mapping[str, Any]) -> None:
    from .killswitch import atomic_write_json

    atomic_write_json(_state_path(state_dir), dict(state))


def is_due(job: MaintenanceJob, state: Mapping[str, Any], now: datetime) -> bool:
    last = (state.get(job.name) or {}).get("last_success")
    if not last:
        return True
    try:
        return now - datetime.fromisoformat(last) >= job.interval
    except ValueError:
        return True


ALERT_REPEAT_AFTER = timedelta(hours=24)


def run_due_jobs(ctx: JobContext, jobs: Mapping[str, MaintenanceJob] | None = None,
                 *, force: bool = False) -> dict[str, Any]:
    """Run every due job; failures are recorded and alerted, never raised (the next tick retries).

    A failing job is retried on every tick, but alerted only on the first failure of a streak and
    then at most once per :data:`ALERT_REPEAT_AFTER`; recovery after a failure is reported once.
    """
    jobs = JOBS if jobs is None else jobs
    state = load_state(ctx.state_dir)
    results: dict[str, Any] = {}
    dirty = False
    for name, job in jobs.items():
        if not force and not is_due(job, state, ctx.now):
            continue
        entry = dict(state.get(name) or {})
        entry["last_attempt"] = ctx.now.isoformat()
        failures = int(entry.get("failures") or 0)
        try:
            out = dict(job.func(ctx) or {})
            entry.update(last_success=ctx.now.isoformat(), last_result=out, last_error=None, failures=0)
            results[name] = {"ok": True, **out}
            if failures:
                _alert(ctx, "INFO", f"Maintenance job {name} recovered", f"after {failures} failed attempt(s)")
        except Exception as exc:
            log.exception("maintenance job %s failed", name)
            entry["last_error"] = f"{type(exc).__name__}: {exc}"
            entry["failures"] = failures + 1
            results[name] = {"ok": False, "error": entry["last_error"]}
            if _should_alert(entry, ctx.now):
                entry["last_alert"] = ctx.now.isoformat()
                _alert(ctx, "ERROR", f"Maintenance job {name} failed",
                       f"{entry['last_error']}\n(attempt {entry['failures']}; retried on every scheduler tick)")
        state[name] = entry
        dirty = not _save_state_safely(ctx.state_dir, state)
    if dirty:
        _save_state_safely(ctx.state_dir, state)  # one more attempt so the last results are not lost
    return results


def _save_state_safely(state_dir: Path, state: Mapping[str, Any]) -> bool:
    """Persist job state; a failure (file briefly locked, disk full) is logged, never stops the other jobs."""
    try:
        save_state(state_dir, state)
        return True
    except Exception:
        log.exception("could not persist maintenance state to %s", _state_path(state_dir))
        return False


def _should_alert(entry: Mapping[str, Any], now: datetime) -> bool:
    if int(entry.get("failures") or 0) <= 1 or not entry.get("last_alert"):
        return True
    try:
        return now - datetime.fromisoformat(str(entry["last_alert"])) >= ALERT_REPEAT_AFTER
    except ValueError:
        return True


def _alert(ctx: JobContext, level: str, title: str, body: str) -> None:
    try:
        ctx.alerts.maintenance(level, title, body)
    except Exception:
        log.exception("could not alert on maintenance job state")


def discover_jobs() -> dict[str, MaintenanceJob]:
    """Import every job module in ``trading_system.app.jobs`` (auto-discovery) and return the registry.

    A broken job module is logged and skipped; it never stops the scheduler or the other jobs.
    """
    try:
        from trading_system.app import jobs as jobs_pkg

        jobs_pkg.load_all()
    except Exception:
        log.exception("maintenance job discovery failed; importing job modules one by one")
        try:
            import importlib
            import pkgutil

            from trading_system.app import jobs as jobs_pkg

            for module in pkgutil.iter_modules(jobs_pkg.__path__):
                try:
                    importlib.import_module(f"{jobs_pkg.__name__}.{module.name}")
                except Exception:
                    log.exception("maintenance job module %s failed to import", module.name)
        except Exception:
            log.exception("maintenance jobs package unavailable")
    return dict(JOBS)


def select_jobs(settings: Any, jobs: Mapping[str, MaintenanceJob], only: Sequence[str] | None = None
                ) -> dict[str, MaintenanceJob]:
    """``only`` (explicit names; unknown -> KeyError) or every job not in ``maintenance.skip_jobs``."""
    if only:
        missing = [n for n in only if n not in jobs]
        if missing:
            raise KeyError(f"unknown maintenance job(s): {', '.join(missing)}; known: {', '.join(sorted(jobs))}")
        return {n: jobs[n] for n in only}
    skip = set(getattr(settings, "maintenance_skip_jobs", ()) or ())
    return {n: j for n, j in jobs.items() if n not in skip}


def run_maintenance(settings: Any, alerts: Any, now: datetime, *, force: bool = False,
                    only: Sequence[str] | None = None,
                    jobs: Mapping[str, MaintenanceJob] | None = None) -> dict[str, Any]:
    """Discover jobs and run the due ones (what every scheduler tick does after the market runs)."""
    selected = select_jobs(settings, discover_jobs() if jobs is None else jobs, only)
    return run_due_jobs(JobContext(settings, alerts, now, settings.paths.state_dir), selected, force=force)


def job_status(state_dir: Path, jobs: Mapping[str, MaintenanceJob], now: datetime) -> dict[str, dict[str, Any]]:
    """Per-job last success/error and whether it is due now (for ``status`` / ``maintenance --list``)."""
    state = load_state(state_dir)
    out: dict[str, dict[str, Any]] = {}
    for name in sorted(set(jobs) | set(state)):
        entry = dict(state.get(name) or {})
        job = jobs.get(name)
        out[name] = {
            "interval": str(job.interval) if job else None,
            "description": job.description if job else "(not registered)",
            "last_success": entry.get("last_success"),
            "last_attempt": entry.get("last_attempt"),
            "last_error": entry.get("last_error"),
            "failures": int(entry.get("failures") or 0),
            "due": is_due(job, state, now) if job else False,
        }
    return out


def utcnow() -> datetime:
    return datetime.now(UTC)
