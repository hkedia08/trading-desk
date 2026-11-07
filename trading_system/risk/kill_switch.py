"""Latching kill switch that survives restarts and needs a reasoned manual reset.

Activation sources:
* programmatic: :meth:`KillSwitch.activate` (also used by portfolio breaches);
* operator flag file: creating ``kill_switch_flag_path`` (e.g. ``echo why > KILL``).

Once observed, activation is latched into the JSON state file, so deleting the
flag file does not re-enable trading. Only :meth:`KillSwitch.reset` with a
non-empty reason and actor clears it. An unreadable state file is treated as
active (fail closed).
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._io import LockTimeout, atomic_write_json, file_lock
from .audit import RiskAuditLog

MIN_RESET_REASON_LENGTH = 5


class KillSwitchError(RuntimeError):
    """Raised for invalid kill switch operations, e.g. a reset without a reason."""


@dataclass(frozen=True)
class KillSwitchStatus:
    active: bool
    reason: str | None = None
    source: str | None = None
    activated_at: str | None = None
    activated_by: str | None = None
    last_reset_at: str | None = None
    last_reset_by: str | None = None
    last_reset_reason: str | None = None


class KillSwitch:
    def __init__(self, state_path: str | os.PathLike[str] | None = None,
                 flag_path: str | os.PathLike[str] | None = None,
                 audit: RiskAuditLog | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.state_path = Path(state_path) if state_path is not None else None
        self.flag_path = Path(flag_path) if flag_path is not None else None
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._memory: dict[str, Any] = {"active": False}
        self._seen_file = False
        self._missing_since: str | None = None

    def _read(self) -> dict[str, Any]:
        if self.state_path is None:
            return dict(self._memory)
        if not self.state_path.exists():
            if self._seen_file:
                self._missing_since = self._missing_since or self._clock().isoformat()
                return self._missing_status()
            return {"active": False}
        self._seen_file = True
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("active"), bool):
                raise ValueError("missing boolean 'active'")
        except (OSError, ValueError) as exc:
            return {"active": True, "reason": f"kill switch state unreadable ({exc}); failing closed",
                    "source": "corrupt_state", "_corrupt": True}
        if self._missing_since and not data["active"]:
            # A reappearing inactive file only counts if it records a reset after the disappearance.
            if str(data.get("last_reset_at") or "") >= self._missing_since:
                self._missing_since = None
            else:
                return self._missing_status()
        return data

    def _missing_status(self) -> dict[str, Any]:
        return {"active": True, "reason": f"kill switch state file {self.state_path} disappeared; failing closed",
                "source": "missing_state", "_corrupt": True}

    def _write(self, data: dict[str, Any]) -> None:
        if self.state_path is None:
            self._memory = dict(data)
        else:
            atomic_write_json(self.state_path, data)
            self._seen_file = True

    def _flag_reason(self) -> str | None:
        if self.flag_path is None or not self.flag_path.exists():
            return None
        try:
            text = self.flag_path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        return text or f"flag file present: {self.flag_path}"

    def status(self) -> KillSwitchStatus:
        with self._lock:
            data = self._read()
            if data.get("_corrupt") and data.get("source") == "missing_state":
                # Persist the latch so a reappearing stale file cannot silently re-enable trading;
                # failures are suppressed because the synthetic status is already active.
                with suppress(Exception):
                    self.activate(str(data["reason"]), actor="risk_engine", source="missing_state")
                    data = self._read()
            flag = self._flag_reason()
            if flag is not None and not data.get("active"):
                self.activate(flag, actor="flag_file", source="flag_file")
                data = self._read()
            return KillSwitchStatus(
                active=bool(data.get("active")),
                reason=data.get("reason"),
                source=data.get("source"),
                activated_at=data.get("activated_at"),
                activated_by=data.get("activated_by"),
                last_reset_at=data.get("last_reset_at"),
                last_reset_by=data.get("last_reset_by"),
                last_reset_reason=data.get("last_reset_reason"),
            )

    def is_active(self) -> bool:
        return self.status().active

    def activate(self, reason: str, actor: str = "system", source: str = "programmatic") -> KillSwitchStatus:
        if not reason or not reason.strip():
            raise KillSwitchError("kill switch activation requires a reason")
        with self._transition():
            return self._activate_locked(reason, actor, source)

    def _activate_locked(self, reason: str, actor: str, source: str) -> KillSwitchStatus:
        current = self._read()
        if current.get("active") and not current.get("_corrupt"):
            return self._status_from(current)
        data = {k: v for k, v in current.items() if k.startswith("last_reset")}
        data.update({
            "active": True, "reason": reason.strip(), "source": source,
            "activated_at": self._clock().isoformat(), "activated_by": actor,
        })
        self._write(data)
        if self._audit is not None:
            self._audit.append("kill_switch_activated",
                               {"reason": reason.strip(), "actor": actor, "source": source})
        return self._status_from(data)

    def reset(self, reason: str, actor: str) -> KillSwitchStatus:
        reason = (reason or "").strip()
        actor = (actor or "").strip()
        if len(reason) < MIN_RESET_REASON_LENGTH:
            raise KillSwitchError(f"reset requires an explicit reason of at least {MIN_RESET_REASON_LENGTH} characters")
        if not actor:
            raise KillSwitchError("reset requires the operator name (actor)")
        with self._transition():
            previous = self._read()
            data = {
                "active": False,
                "last_reset_at": self._clock().isoformat(),
                "last_reset_by": actor,
                "last_reset_reason": reason,
            }
            # Audit before clearing: if the audit append fails the switch stays active.
            if self._audit is not None:
                self._audit.append("kill_switch_reset", {
                    "reason": reason, "actor": actor,
                    "was_active": bool(previous.get("active")),
                    "previous_reason": previous.get("reason"),
                    "previous_source": previous.get("source"),
                })
            if self.flag_path is not None and self.flag_path.exists():
                try:
                    self.flag_path.unlink()
                except OSError as exc:
                    raise KillSwitchError(f"cannot remove flag file {self.flag_path}: {exc}") from exc
            try:
                self._write(data)
            except OSError as exc:
                if self._audit is not None:
                    self._audit.append("kill_switch_reset_failed", {"reason": str(exc), "actor": actor})
                raise KillSwitchError(f"reset not applied, kill switch remains active: {exc}") from exc
            self._missing_since = None
            return self._status_from(data)

    def initialize(self, prior_run: bool) -> None:
        """Create the state file on first run; if it vanished after a prior run, latch active."""
        if self.state_path is None:
            return
        with self._transition():
            if self.state_path.exists():
                self._seen_file = True
                return
            if prior_run:
                self._activate_locked(f"kill switch state file {self.state_path} missing after a prior run; "
                                      "verify nothing was lost, then reset", "risk_engine", "missing_state")
            else:
                self._write({"active": False, "initialized_at": self._clock().isoformat()})

    @contextmanager
    def _transition(self) -> Iterator[None]:
        """Serialise state transitions across threads and processes (lock order: switch, then audit)."""
        with self._lock:
            if self.state_path is None:
                yield
                return
            try:
                with file_lock(f"{self.state_path}.lock"):
                    yield
            except LockTimeout as exc:
                raise KillSwitchError(str(exc)) from exc

    @staticmethod
    def _status_from(data: dict[str, Any]) -> KillSwitchStatus:
        return KillSwitchStatus(
            active=bool(data.get("active")), reason=data.get("reason"), source=data.get("source"),
            activated_at=data.get("activated_at"), activated_by=data.get("activated_by"),
            last_reset_at=data.get("last_reset_at"), last_reset_by=data.get("last_reset_by"),
            last_reset_reason=data.get("last_reset_reason"),
        )
