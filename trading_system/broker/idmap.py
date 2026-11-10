"""Persistent client_order_id -> broker order id map used by real-broker adapters.

Provides crash-safe idempotency: an id is *reserved* (with a payload hash) before the HTTP call
and *bound* to the broker id afterwards, so a retry after a crash can detect the earlier attempt.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from trading_system.core.models import Order

from .errors import DuplicateOrderError
from .serialization import canonical_json, order_to_dict


def order_fingerprint(order: Order) -> str:
    """Hash of the economically meaningful payload (excludes created_at)."""
    data = order_to_dict(order)
    data.pop("created_at", None)
    return hashlib.sha256(canonical_json(data).encode()).hexdigest()


@dataclass(frozen=True)
class OrderIdRecord:
    client_order_id: str
    fingerprint: str
    broker_order_id: str | None
    order_json: str
    reserved_at: str
    dry_run: bool


class OrderIdMap:
    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        if str(path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS order_ids (client_order_id TEXT PRIMARY KEY, "
            "fingerprint TEXT NOT NULL, broker_order_id TEXT, order_json TEXT NOT NULL, "
            "reserved_at TEXT NOT NULL, dry_run INTEGER NOT NULL DEFAULT 0)"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS order_ids_broker ON order_ids(broker_order_id) "
            "WHERE broker_order_id IS NOT NULL"
        )
        # Additive table (no migration of order_ids): first time a write request was actually attempted.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS order_attempts (client_order_id TEXT PRIMARY KEY, "
            "first_attempt_at TEXT NOT NULL)"
        )

    def get(self, client_order_id: str) -> OrderIdRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT client_order_id, fingerprint, broker_order_id, order_json, reserved_at, dry_run "
                "FROM order_ids WHERE client_order_id=?", (client_order_id,)).fetchone()
        if row is None:
            return None
        return OrderIdRecord(row[0], row[1], row[2], row[3], row[4], bool(row[5]))

    def by_broker_id(self, broker_order_id: str) -> OrderIdRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT client_order_id FROM order_ids WHERE broker_order_id=?",
                (broker_order_id,)).fetchone()
        return None if row is None else self.get(row[0])

    def reserve(self, order: Order, *, dry_run: bool = False) -> OrderIdRecord:
        """Insert or return the existing record; raise DuplicateOrderError on payload mismatch."""
        fingerprint = order_fingerprint(order)
        existing = self.get(order.client_order_id)
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise DuplicateOrderError(
                    f"client_order_id {order.client_order_id} reused with a different payload")
            return existing
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO order_ids VALUES (?,?,?,?,?,?)",
                (order.client_order_id, fingerprint, None, canonical_json(order_to_dict(order)),
                 datetime.now(UTC).isoformat(), int(dry_run)))
        record = self.get(order.client_order_id)
        if record is None:
            raise RuntimeError(f"order id mapping for {order.client_order_id} was not persisted")
        return record

    def bind(self, client_order_id: str, broker_order_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE order_ids SET broker_order_id=? WHERE client_order_id=?",
                               (broker_order_id, client_order_id))

    def mark_attempted(self, client_order_id: str, when: datetime) -> None:
        """Record (once) that a placement request for ``client_order_id`` is about to be sent."""
        with self._lock:
            self._conn.execute("INSERT OR IGNORE INTO order_attempts VALUES (?, ?)",
                               (client_order_id, when.astimezone(UTC).isoformat()))

    def attempted_at(self, client_order_id: str) -> datetime | None:
        with self._lock:
            row = self._conn.execute("SELECT first_attempt_at FROM order_attempts WHERE client_order_id=?",
                                     (client_order_id,)).fetchone()
        return None if row is None else datetime.fromisoformat(row[0])

    def all(self) -> list[OrderIdRecord]:
        with self._lock:
            ids = [r[0] for r in self._conn.execute(
                "SELECT client_order_id FROM order_ids ORDER BY reserved_at, client_order_id")]
        return [rec for cid in ids if (rec := self.get(cid)) is not None]

    def close(self) -> None:
        self._conn.close()
