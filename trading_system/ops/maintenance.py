"""Zero-maintenance housekeeping jobs run by the scheduler (``scheduler`` / ``scheduler --once``).

A job is a named callable with a cadence. The scheduler calls :func:`run_due_jobs` on every tick;
each job's last success is persisted in ``<state_dir>/maintenance.json`` so jobs run at most once per
interval and catch up after the machine was asleep. Jobs never place or modify orders: they refresh
reference data (calendars, universes), check staleness of hand-maintained rates, verify health and
rotate backups, and report problems through the AlertManager.

Register a job by adding it to :data:`JOBS` (or calling :func:`register`).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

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
    return state_dir / "maintenance.json"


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


def run_due_jobs(ctx: JobContext, jobs: Mapping[str, MaintenanceJob] | None = None,
                 *, force: bool = False) -> dict[str, Any]:
    """Run every due job; failures are recorded and alerted, never raised (the next tick retries)."""
    jobs = JOBS if jobs is None else jobs
    state = load_state(ctx.state_dir)
    results: dict[str, Any] = {}
    for name, job in jobs.items():
        if not force and not is_due(job, state, ctx.now):
            continue
        entry = dict(state.get(name) or {})
        entry["last_attempt"] = ctx.now.isoformat()
        try:
            out = dict(job.func(ctx) or {})
            entry.update(last_success=ctx.now.isoformat(), last_result=out, last_error=None)
            results[name] = {"ok": True, **out}
        except Exception as exc:
            log.exception("maintenance job %s failed", name)
            entry["last_error"] = f"{type(exc).__name__}: {exc}"
            results[name] = {"ok": False, "error": entry["last_error"]}
            try:
                ctx.alerts.maintenance("ERROR", f"Maintenance job {name} failed", entry["last_error"])
            except Exception:
                log.exception("could not alert on maintenance failure")
        state[name] = entry
        save_state(ctx.state_dir, state)
    return results


def utcnow() -> datetime:
    return datetime.now(UTC)
