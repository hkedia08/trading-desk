"""Append-only, hash-chained JSONL audit log of every order event."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .serialization import canonical_json, to_jsonable

GENESIS_HASH = "0" * 64


class AuditIntegrityError(Exception):
    """The audit file was edited, truncated mid-chain or reordered."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _digest(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode()).hexdigest()


class AuditLog:
    """Each line carries ``seq``, ``prev_hash`` and ``hash`` so tampering is detectable.

    Records are only ever appended (file opened in ``a`` mode); there is no update/delete API.
    """

    def __init__(self, path: str | os.PathLike[str], *, clock: Callable[[], datetime] = _utcnow,
                 fsync: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._fsync = fsync
        self._lock = threading.Lock()
        self._seq, self._last_hash = self._tail()

    def _tail(self) -> tuple[int, str]:
        if not self.path.exists():
            return 0, GENESIS_HASH
        last: dict[str, Any] | None = None
        for record in self._iter_raw():
            last = record
        if last is None:
            return 0, GENESIS_HASH
        return int(last["seq"]), str(last["hash"])

    def _iter_raw(self) -> Iterator[dict[str, Any]]:
        with self.path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    yield json.loads(line)
                except ValueError as exc:
                    raise AuditIntegrityError(f"Corrupt audit line {line_no}") from exc

    def append(self, event: str, *, client_order_id: str | None = None,
               **payload: Any) -> dict[str, Any]:
        with self._lock:
            record: dict[str, Any] = {
                "seq": self._seq + 1,
                "ts": self._clock().isoformat(),
                "event": event,
                "client_order_id": client_order_id,
                "payload": to_jsonable(payload),
                "prev_hash": self._last_hash,
            }
            record["hash"] = _digest(record)
            line = json.dumps(record, sort_keys=True, separators=(",", ":"))
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                if self._fsync:
                    os.fsync(handle.fileno())
            self._seq = record["seq"]
            self._last_hash = record["hash"]
            return record

    def read(self, *, client_order_id: str | None = None,
             event: str | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [r for r in self._iter_raw()
                if (client_order_id is None or r.get("client_order_id") == client_order_id)
                and (event is None or r.get("event") == event)]

    def verify(self) -> int:
        """Validate the whole chain; return the number of records or raise AuditIntegrityError."""
        if not self.path.exists():
            return 0
        prev, count = GENESIS_HASH, 0
        for record in self._iter_raw():
            count += 1
            if record.get("seq") != count:
                raise AuditIntegrityError(f"Sequence break at record {count}")
            if record.get("prev_hash") != prev:
                raise AuditIntegrityError(f"Chain break at seq {count}")
            if record.get("hash") != _digest(record):
                raise AuditIntegrityError(f"Hash mismatch at seq {count}")
            prev = record["hash"]
        return count
