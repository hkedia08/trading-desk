"""File-backed kill switch and heartbeat/health files.

The kill switch is a JSON file so it can be flipped by any process (CLI,
operator shell, risk engine) and survives restarts. Writes are atomic.
Risk engines may wrap :class:`FileKillSwitch` to implement
``RiskEngine.kill_switch_active``.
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


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        Path(tmp).replace(path)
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


class FileKillSwitch:
    """Persistent kill switch. Fail-safe: an unreadable/corrupt file counts as ACTIVE."""

    def __init__(self, path: Path, *, clock: Callable[[], datetime] = _utcnow) -> None:
        self.path = Path(path)
        self._clock = clock

    def state(self) -> KillSwitchState:
        if not self.path.exists():
            return KillSwitchState(False, None, None, None)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return KillSwitchState(
                bool(data["active"]), data.get("reason"),
                datetime.fromisoformat(data["changed_at"]) if data.get("changed_at") else None,
                data.get("changed_by"),
            )
        except Exception as exc:
            return KillSwitchState(True, f"kill switch file unreadable ({exc}); failing safe", None, None)

    def is_active(self) -> bool:
        return self.state().active

    def kill_switch_active(self) -> bool:
        return self.is_active()

    def _write(self, active: bool, reason: str, actor: str | None) -> KillSwitchState:
        if not reason.strip():
            raise ValueError("a reason is required to change the kill switch")
        now = self._clock()
        history: list[dict[str, Any]] = []
        if self.path.exists():
            try:
                history = list(json.loads(self.path.read_text(encoding="utf-8")).get("history", []))[-49:]
            except Exception:
                history = []
        entry = {"active": active, "reason": reason, "changed_at": now.isoformat(), "changed_by": actor or _actor()}
        atomic_write_json(self.path, {**entry, "history": [*history, entry]})
        return KillSwitchState(active, reason, now, str(entry["changed_by"]))

    def engage(self, reason: str, actor: str | None = None) -> KillSwitchState:
        return self._write(True, reason, actor)

    def release(self, reason: str, actor: str | None = None) -> KillSwitchState:
        return self._write(False, reason, actor)


@dataclass(frozen=True)
class HealthStatus:
    ok: bool
    age_seconds: float | None
    message: str
    data: dict[str, Any]


class Heartbeat:
    """Small JSON file updated by long-running processes and each pipeline step."""

    def __init__(self, path: Path, *, clock: Callable[[], datetime] = _utcnow) -> None:
        self.path = Path(path)
        self._clock = clock

    def beat(self, status: str, **fields: Any) -> None:
        atomic_write_json(self.path, {
            "ts": self._clock().isoformat(), "status": status, "pid": os.getpid(),
            "host": socket.gethostname(), **fields,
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
