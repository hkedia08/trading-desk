"""Built-in self-health jobs: missed runs, backups, disk space and a daily heartbeat.

They run from every scheduler tick (``scheduler --once`` / the long-running loop) via
:func:`trading_system.ops.maintenance.run_due_jobs` and never place, modify or retry orders.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.layout import MISSED_RUNS_NAME, StateLayout
from trading_system.ops import backup as backup_mod
from trading_system.ops.killswitch import FileKillSwitch, atomic_write_json
from trading_system.ops.maintenance import JobContext, MaintenanceJob, register
from trading_system.ops.schedule import TradingCalendar, expired_sessions, next_run, trading_calendar
from trading_system.ops.state import StateStore

MISSED_RUNS_FILE = MISSED_RUNS_NAME
MISSED_LOOKBACK_DAYS = 14
_KEEP_ALERTED = 60


def _calendar(settings: Any) -> TradingCalendar:
    return trading_calendar(settings)


def _store(settings: Any) -> StateStore:
    return StateStore(settings.paths.state_db)


# ----------------------------------------------------------------------------- missed runs


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def check_missed_runs(ctx: JobContext, *, calendar: TradingCalendar | None = None) -> Mapping[str, Any]:
    """Alert once per session whose whole run window passed without any recorded run.

    Only sessions scheduled after this check first ran are considered (no false alarms right after
    installation). Any recorded attempt (succeeded, blocked, skipped, failed, abandoned) counts: the
    failure paths already alert on their own. Missed sessions are never traded retroactively.
    """
    settings = ctx.settings
    path = StateLayout(ctx.state_dir).missed_runs_file
    state = _load_json(path)
    if not state.get("since"):
        state = {"since": ctx.now.isoformat(), "alerted": {}}
        atomic_write_json(path, state)
        return {"baseline": state["since"], "missed": {}}
    since = datetime.fromisoformat(str(state["since"]))
    calendar = calendar or _calendar(settings)
    store = _store(settings)
    mode = settings.mode.value
    alerted: dict[str, list[str]] = {k: list(v) for k, v in dict(state.get("alerted") or {}).items()}
    found: dict[str, list[str]] = {}
    for market in settings.markets:
        schedule = settings.schedules[market]
        seen = set(alerted.get(market.value, []))
        new: list[tuple[date, datetime]] = []
        gave_up: list[tuple[date, datetime, str]] = []
        unavailable: list[tuple[date, datetime, str]] = []
        for session, run_at in expired_sessions(schedule, calendar, ctx.now, since=since,
                                                lookback_days=MISSED_LOOKBACK_DAYS):
            if session.isoformat() in seen:
                continue
            attempts = store.session_attempts("daily", market.value, session, mode)
            if attempts:
                latest = attempts[-1]
                traded = any(a.status == "succeeded" or a.orders_submitted for a in attempts)
                if latest.summary.get("data_pending") and not traded:
                    gave_up.append((session, run_at, str(latest.summary["data_pending"])))
                elif latest.summary.get("components_unavailable") and not traded:
                    unavailable.append((session, run_at, str(latest.summary.get("reason") or "")))
                continue
            new.append((session, run_at))
        tz = settings.display_timezone
        for session, run_at, reason in unavailable:
            cutoff = (run_at + schedule.max_catchup).astimezone(tz)
            ctx.alerts.maintenance(
                "WARNING", f"{market.value} session {session} not traded: broker still unavailable at the "
                f"{cutoff:%H:%M %Z} cutoff",
                f"Retried on every tick from {run_at.astimezone(tz):%Y-%m-%d %H:%M %Z} until "
                f"{cutoff:%Y-%m-%d %H:%M %Z}; last reason: {reason}\nNo orders were sent. The next session "
                "rebalances per schedule.", market=market.value,
                details={"session": session.isoformat(), "reason": reason, "cutoff": cutoff.isoformat()})
            found.setdefault(market.value, []).append(session.isoformat())
            seen.add(session.isoformat())
        if unavailable:
            alerted[market.value] = sorted(seen)[-_KEEP_ALERTED:]
        for session, run_at, reason in gave_up:
            cutoff = (run_at + schedule.max_catchup).astimezone(tz)
            ctx.alerts.maintenance(
                "WARNING", f"{market.value} session {session} not traded: official data still missing at the "
                f"{cutoff:%H:%M %Z} cutoff",
                f"Retried every {schedule.data_retry} from {run_at.astimezone(tz):%Y-%m-%d %H:%M %Z} until "
                f"{cutoff:%Y-%m-%d %H:%M %Z}; last reason: {reason}\nNo orders were sent. The next session "
                "rebalances per schedule.", market=market.value,
                details={"session": session.isoformat(), "reason": reason, "cutoff": cutoff.isoformat()})
            found.setdefault(market.value, []).append(session.isoformat())
            seen.add(session.isoformat())
        if gave_up:
            alerted[market.value] = sorted(seen)[-_KEEP_ALERTED:]
        if not new:
            continue
        sessions = [d.isoformat() for d, _ in new]
        found.setdefault(market.value, []).extend(sessions)
        window_end = max(at for _, at in new) + schedule.max_catchup
        lines = [f"- session {d.isoformat()}: run window {at.astimezone(tz):%Y-%m-%d %H:%M %Z} .. "
                 f"{(at + schedule.max_catchup).astimezone(tz):%H:%M %Z}" for d, at in new]
        body = ("No run was recorded for these sessions (machine asleep/off, or the scheduler was failing). "
                "They were NOT traded and will not be traded retroactively; the next session rebalances per "
                "schedule.\n" + "\n".join(lines))
        title = (f"missed run for {market.value} {', '.join(sessions)} (machine asleep/off?) - not traded; "
                 "next session will rebalance per schedule")
        ctx.alerts.maintenance("WARNING", title, body, market=market.value,
                               details={"sessions": sessions, "window_end": window_end.isoformat()})
        alerted[market.value] = sorted(seen | set(sessions))[-_KEEP_ALERTED:]
    state["alerted"] = alerted
    atomic_write_json(path, state)
    return {"missed": found}


# ----------------------------------------------------------------------------- backup / disk


def run_backup_job(ctx: JobContext) -> Mapping[str, Any]:
    """Daily verified backup with retention; a failure raises (alerted by the job runner)."""
    # A failed secondary copy is retried on the next ticks by copying the same (recent) archive again,
    # not by creating a new primary archive every 15 minutes.
    res = backup_mod.backup_settings(ctx.settings, now=ctx.now, reuse_within=timedelta(days=1))
    return {"archive": str(res.archive), "files": res.files, "bytes": res.bytes, "pruned": len(res.pruned),
            "secondary": None if res.secondary is None else str(res.secondary),
            "secondary_pruned": len(res.secondary_pruned)}


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return int(shutil.disk_usage(probe).free)


def check_disk_space(ctx: JobContext) -> Mapping[str, Any]:
    settings = ctx.settings
    threshold = float(settings.health_min_free_gb)
    free_gb = _free_bytes(settings.paths.state_dir) / 1024**3
    if free_gb < threshold:
        ctx.alerts.maintenance(
            "WARNING", f"Low disk space: {free_gb:.1f} GB free (threshold {threshold:g} GB)",
            f"Volume holding {settings.paths.state_dir} is nearly full. Old backups are pruned automatically "
            f"([backup] keep_last/max_age_days, at most max_archives); free space or lower the retention.",
            details={"free_gb": round(free_gb, 2), "threshold_gb": threshold})
    return {"free_gb": round(free_gb, 2), "threshold_gb": threshold, "low": free_gb < threshold}


# ----------------------------------------------------------------------------- daily heartbeat


def daily_heartbeat(ctx: JobContext) -> Mapping[str, Any]:
    """Once-a-day "still alive" summary (INFO): last run, next run per market, kill switch, disk."""
    settings = ctx.settings
    calendar = _calendar(settings)
    store = _store(settings)
    tz = settings.display_timezone
    lines: list[str] = []
    for market in settings.markets:
        last = store.recent_runs(1, market=market.value, kind="daily", include_skipped=False)
        nxt = next_run(settings.schedules[market], calendar, ctx.now)
        lines.append(f"[{market.value}] last run: "
                     + (f"{last[0].status} session {last[0].session_date}" if last else "none")
                     + "; next: " + (f"session {nxt[0]} at {nxt[1].astimezone(tz):%Y-%m-%d %H:%M %Z}" if nxt else "-"))
    ks = FileKillSwitch.for_paths(settings.paths).state()
    lines.append(f"kill switch: {'ENGAGED - ' + str(ks.reason) if ks.active else 'off'}")
    free_gb = round(_free_bytes(settings.paths.state_dir) / 1024**3, 1)
    lines.append(f"disk free: {free_gb} GB")
    ctx.alerts.maintenance("INFO", "Daily heartbeat: scheduler alive", "\n".join(lines),
                           details={"kill_switch": ks.active, "free_gb": free_gb})
    return {"kill_switch": ks.active, "free_gb": free_gb}


register(MaintenanceJob("missed_runs", timedelta(hours=1), check_missed_runs,
                        "alert once per session whose run window passed with no run (never trades)"))
register(MaintenanceJob("backup", timedelta(days=1), run_backup_job,
                        "verified backup of state/logs with retention ([backup])"))
register(MaintenanceJob("disk_space", timedelta(days=1), check_disk_space,
                        "alert when free space on the var/ volume < [health] min_free_gb"))
register(MaintenanceJob("daily_heartbeat", timedelta(days=1), daily_heartbeat,
                        "daily INFO summary proving the scheduler is alive"))
