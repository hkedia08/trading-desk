"""Kill switch adapter and heartbeat/health files.

There is exactly ONE kill switch in the system: the latching
:class:`trading_system.risk.kill_switch.KillSwitch` state file. :class:`FileKillSwitch`
is the ops-facing view of that same file (the application factory points every risk
engine's ``paths.kill_switch_state_path`` at ``Settings.paths.kill_switch_file``), so an
activation by the CLI, by an operator flag file or by a risk-engine portfolio breach
is seen by every component and survives restarts. It fails closed: an unreadable or
vanished state file counts as ACTIVE.
"""

from __future__ import annotations

import getpass
import json
import os
import socket
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.fsutil import replace_with_retry
from trading_system.risk.audit import RiskAuditLog
from trading_system.risk.kill_switch import KillSwitch, KillSwitchError


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        replace_with_retry(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _actor() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return f"{user}@{socket.gethostname()}"


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class KillSwitchState:
    active: bool
    reason: str | None
    changed_at: datetime | None
    changed_by: str | None


def _parse_ts(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


class FileKillSwitch:
    """Ops view of the single latching kill switch (risk ``KillSwitch`` state file).

    * ``path``: the JSON state file shared with every risk engine.
    * ``flag_path``: optional operator flag file; creating it engages the switch (latched).
    * ``audit_path``: optional hash-chained audit log recording every activation/reset.
    """

    def __init__(self, path: Path, *, clock: Callable[[], datetime] = _utcnow,
                 flag_path: Path | None = None, audit_path: Path | None = None) -> None:
        self.path = Path(path)
        self.flag_path = Path(flag_path) if flag_path is not None else None
        self._clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        audit = RiskAuditLog(audit_path, clock=clock) if audit_path is not None else None
        self._switch = KillSwitch(self.path, self.flag_path, audit=audit, clock=clock)

    def state(self) -> KillSwitchState:
        try:
            st = self._switch.status()
        except Exception as exc:  # fail safe
            return KillSwitchState(True, f"kill switch unreadable ({exc}); failing safe", None, None)
        if st.active:
            return KillSwitchState(True, st.reason, _parse_ts(st.activated_at), st.activated_by)
        return KillSwitchState(False, st.last_reset_reason, _parse_ts(st.last_reset_at), st.last_reset_by)

    def is_active(self) -> bool:
        return self.state().active

    def kill_switch_active(self) -> bool:
        return self.is_active()

    def engage(self, reason: str, actor: str | None = None) -> KillSwitchState:
        if not reason or not reason.strip():
            raise ValueError("a reason is required to change the kill switch")
        try:
            self._switch.activate(reason, actor=actor or _actor(), source="operator")
        except KillSwitchError as exc:
            raise ValueError(str(exc)) from exc
        return self.state()

    def release(self, reason: str, actor: str | None = None) -> KillSwitchState:
        if not reason or not reason.strip():
            raise ValueError("a reason is required to change the kill switch")
        try:
            self._switch.reset(reason, actor or _actor())
        except KillSwitchError as exc:
            raise ValueError(str(exc)) from exc
        return self.state()

    @classmethod
    def for_paths(cls, paths: Any, *, clock: Callable[[], datetime] = _utcnow) -> FileKillSwitch:
        """The system kill switch for an ops ``PathsConfig`` (state file, flag file, audit log)."""
        return cls(paths.kill_switch_file, clock=clock, flag_path=paths.kill_switch_flag_file,
                   audit_path=paths.kill_switch_audit_file)


@dataclass(frozen=True)
class HealthStatus:
    ok: bool
    age_seconds: float | None
    message: str
    data: dict[str, Any]


class Heartbeat:
    """Small JSON file updated by long-running processes and each pipeline step.

    ``STICKY`` scheduler fields (last completed tick, tick start, next runs) are carried over by every
    beat that does not set them, so in-run beats never erase when the scheduler last completed a tick.
    """

    STICKY = ("last_tick", "tick_started", "next_runs")

    def __init__(self, path: Path, *, clock: Callable[[], datetime] = _utcnow) -> None:
        self.path = Path(path)
        self._clock = clock

    def beat(self, status: str, **fields: Any) -> None:
        previous = self.read() or {}
        carried = {k: previous[k] for k in self.STICKY if k in previous and k not in fields}
        atomic_write_json(self.path, {
            "ts": self._clock().isoformat(), "status": status, "pid": os.getpid(),
            "host": socket.gethostname(), **carried, **fields,
        })

    def read(self) -> dict[str, Any] | None:
        try:
            return dict(json.loads(self.path.read_text(encoding="utf-8")))
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def check(self, stale_after: timedelta) -> HealthStatus:
        data = self.read()
        if data is None:
            return HealthStatus(False, None, f"no heartbeat at {self.path}", {})
        try:
            age = (self._clock() - datetime.fromisoformat(data["ts"])).total_seconds()
        except (KeyError, ValueError):
            return HealthStatus(False, None, "heartbeat file malformed", data)
        if data.get("status") == "failed":
            return HealthStatus(False, age, f"last run failed: {data.get('error', '')}", data)
        if age > stale_after.total_seconds():
            return HealthStatus(False, age, f"heartbeat stale ({age:.0f}s old)", data)
        return HealthStatus(True, age, f"ok ({data.get('status')}, {age:.0f}s ago)", data)
