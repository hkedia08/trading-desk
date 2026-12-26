"""SQLite run history, idempotent run locks, events, equity and positions.

The store is the single source of truth for the dashboard and ``status``.
All writes are short transactions; ``BEGIN IMMEDIATE`` serialises lock
acquisition across processes so the same run key can never run twice
concurrently, and a succeeded run key is never re-run unless forced.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
BLOCKED = "blocked"
ABANDONED = "abandoned"
SKIPPED = "skipped"
FINAL_STATUSES = (SUCCEEDED, FAILED, BLOCKED, ABANDONED, SKIPPED)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    run_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    market TEXT,
    session_date TEXT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    finished_at TEXT,
    host TEXT,
    pid INTEGER,
    forced INTEGER NOT NULL DEFAULT 0,
    orders_submitted INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    summary TEXT
);
CREATE INDEX IF NOT EXISTS runs_key ON runs(run_key, status);
CREATE INDEX IF NOT EXISTS runs_started ON runs(started_at);
CREATE TABLE IF NOT EXISTS steps (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    error TEXT,
    output TEXT,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    market TEXT,
    run_id TEXT,
    message TEXT NOT NULL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS events_cat ON events(category, ts);
CREATE TABLE IF NOT EXISTS equity (
    market TEXT NOT NULL,
    series TEXT NOT NULL,
    as_of TEXT NOT NULL,
    value REAL NOT NULL,
    PRIMARY KEY (market, series, as_of)
);
CREATE TABLE IF NOT EXISTS positions (
    market TEXT NOT NULL,
    as_of TEXT NOT NULL,
    symbol TEXT NOT NULL,
    quantity REAL NOT NULL,
    avg_cost REAL,
    last_price REAL,
    market_value REAL,
    currency TEXT,
    PRIMARY KEY (market, as_of, symbol)
);
CREATE TABLE IF NOT EXISTS position_snapshots (
    market TEXT NOT NULL,
    as_of TEXT NOT NULL,
    PRIMARY KEY (market, as_of)
);
"""


def utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _dumps(obj: Any) -> str | None:
    return None if obj is None else json.dumps(obj, default=str, sort_keys=True)


def run_key(kind: str, market: str | None, session_date: date | None, mode: str) -> str:
    return f"{kind}:{market or '-'}:{session_date.isoformat() if session_date else '-'}:{mode}"


@dataclass(frozen=True)
class LockResult:
    acquired: bool
    reason: str
    existing_run_id: str | None = None
    takeover_of: str | None = None


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    run_key: str
    kind: str
    market: str | None
    session_date: str | None
    mode: str
    status: str
    started_at: datetime
    heartbeat_at: datetime
    finished_at: datetime | None
    host: str | None
    pid: int | None
    forced: bool
    error: str | None
    summary: dict[str, Any]
    orders_submitted: bool = False

    @property
    def duration_seconds(self) -> float | None:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()


@dataclass(frozen=True)
class EventRecord:
    id: int
    ts: datetime
    category: str
    severity: str
    market: str | None
    run_id: str | None
    message: str
    details: dict[str, Any]


class StateStore:
    def __init__(self, path: Path | str, *, clock: Any = utcnow, read_only: bool = False) -> None:
        self.path = Path(path)
        self._clock = clock
        self.read_only = read_only
        if read_only:
            if not self.path.exists():
                raise FileNotFoundError(f"state database not found: {self.path}")
            return
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            # Writes take the write lock up front (BEGIN IMMEDIATE waits on busy_timeout). An autocommit
            # statement that reads and then writes can instead fail at once with "database is locked"
            # when another process (tick, CLI) is committing: SQLite skips the busy handler there.
            conn.execute("BEGIN IMMEDIATE")
            try:
                columns = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
                if "orders_submitted" not in columns:  # pre-release databases
                    conn.execute("ALTER TABLE runs ADD COLUMN orders_submitted INTEGER NOT NULL DEFAULT 0")
                conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                             (str(SCHEMA_VERSION),))
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            conn = sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True, timeout=30)
        else:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    # ------------------------------------------------------------------ runs / locks

    def acquire_run(
        self,
        *,
        run_id: str,
        kind: str,
        market: str | None,
        session_date: date | None,
        mode: str,
        stale_after: timedelta,
        force: bool = False,
    ) -> LockResult:
        """Acquire the run lock for a run key.

        Refused when a fresh run holds it (even with ``force``), when the key already
        succeeded, or when any earlier attempt already submitted orders (a retry could
        double-trade); the latter two can be overridden with ``force``.
        """
        key = run_key(kind, market, session_date, mode)
        now = self._clock()
        takeover: str | None = None
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT run_id, status, heartbeat_at, orders_submitted FROM runs WHERE run_key = ? "
                "AND (status IN (?, ?) OR orders_submitted = 1) ORDER BY started_at DESC",
                (key, RUNNING, SUCCEEDED),
            ).fetchall()
            for row in rows:
                if row["status"] == RUNNING and now - _parse(row["heartbeat_at"]) < stale_after:
                    return LockResult(False, "in_progress", row["run_id"])
            refusal: LockResult | None = None
            for row in rows:
                if row["status"] == RUNNING:
                    conn.execute(
                        "UPDATE runs SET status = ?, finished_at = ?, error = ? WHERE run_id = ?",
                        (ABANDONED, _iso(now), "stale heartbeat; lock taken over", row["run_id"]),
                    )
                    takeover = row["run_id"]
                if force or refusal is not None:
                    continue
                if row["status"] == SUCCEEDED:
                    refusal = LockResult(False, "already_succeeded", row["run_id"], takeover)
                elif row["orders_submitted"]:
                    refusal = LockResult(False, "orders_already_submitted", row["run_id"], takeover)
            if refusal is not None:
                return refusal
            conn.execute(
                "INSERT INTO runs(run_id, run_key, kind, market, session_date, mode, status, started_at, "
                "heartbeat_at, host, pid, forced) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, key, kind, market, session_date.isoformat() if session_date else None, mode, RUNNING,
                 _iso(now), _iso(now), socket.gethostname(), os.getpid(), int(force)),
            )
        return LockResult(True, "acquired", run_id, takeover)

    def reap_stale(self, *, kind: str, market: str | None, session_date: date | None, mode: str,
                   stale_after: timedelta) -> list[RunRecord]:
        """Mark ``running`` rows for this key whose heartbeat is stale as abandoned; return them."""
        key = run_key(kind, market, session_date, mode)
        now = self._clock()
        with self._tx() as conn:
            rows = [r for r in conn.execute("SELECT * FROM runs WHERE run_key = ? AND status = ?",
                                            (key, RUNNING)).fetchall()
                    if now - _parse(r["heartbeat_at"]) >= stale_after]
            for r in rows:
                conn.execute("UPDATE runs SET status = ?, finished_at = ?, error = ? WHERE run_id = ?",
                             (ABANDONED, _iso(now), "stale heartbeat; reaped", r["run_id"]))
        return [self._run(r) for r in rows]

    def heartbeat(self, run_id: str) -> bool:
        """Refresh the lock; False means this run no longer owns it (taken over/finished)."""
        with self._tx() as conn:
            cur = conn.execute("UPDATE runs SET heartbeat_at = ? WHERE run_id = ? AND status = ?",
                               (_iso(self._clock()), run_id, RUNNING))
            return cur.rowcount == 1

    def mark_orders_submitted(self, run_id: str) -> bool:
        """Durably flag that this run is about to send orders. False if the lock was lost."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE runs SET orders_submitted = 1, heartbeat_at = ? WHERE run_id = ? AND status = ?",
                (_iso(self._clock()), run_id, RUNNING))
            return cur.rowcount == 1

    def finish_run(self, run_id: str, status: str, *, error: str | None = None,
                   summary: dict[str, Any] | None = None) -> bool:
        """Finalise a running run. Returns False (no change) if it was already finalised/abandoned."""
        if status not in FINAL_STATUSES:
            raise ValueError(f"invalid final status {status!r}")
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE runs SET status = ?, finished_at = ?, error = ?, summary = ? WHERE run_id = ? AND status = ?",
                (status, _iso(self._clock()), error, _dumps(summary or {}), run_id, RUNNING),
            )
            return cur.rowcount == 1

    def record_skip(self, *, run_id: str, kind: str, market: str | None, session_date: date | None,
                    mode: str, reason: str) -> None:
        now = _iso(self._clock())
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO runs(run_id, run_key, kind, market, session_date, mode, status, started_at, "
                "heartbeat_at, finished_at, host, pid, error, summary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, run_key(kind, market, session_date, mode), kind, market,
                 session_date.isoformat() if session_date else None, mode, SKIPPED, now, now, now,
                 socket.gethostname(), os.getpid(), None, _dumps({"reason": reason})),
            )

    def record_step(self, run_id: str, seq: int, name: str, status: str, started_at: datetime,
                    finished_at: datetime | None, *, error: str | None = None, output: Any = None) -> None:
        duration = int((finished_at - started_at).total_seconds() * 1000) if finished_at else None
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO steps(run_id, seq, name, status, started_at, finished_at, duration_ms, "
                "error, output) VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, seq, name, status, _iso(started_at), _iso(finished_at) if finished_at else None,
                 duration, error, _dumps(output)),
            )

    def _run(self, row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"], run_key=row["run_key"], kind=row["kind"], market=row["market"],
            session_date=row["session_date"], mode=row["mode"], status=row["status"],
            started_at=_parse(row["started_at"]), heartbeat_at=_parse(row["heartbeat_at"]),
            finished_at=_parse(row["finished_at"]) if row["finished_at"] else None,
            host=row["host"], pid=row["pid"], forced=bool(row["forced"]), error=row["error"],
            summary=json.loads(row["summary"]) if row["summary"] else {},
            orders_submitted=bool(row["orders_submitted"]),
        )

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def recent_runs(self, limit: int = 50, *, market: str | None = None, kind: str | None = None,
                    include_skipped: bool = True) -> list[RunRecord]:
        sql, args = "SELECT * FROM runs WHERE 1=1", list[Any]()
        if market:
            sql += " AND market = ?"
            args.append(market)
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        if not include_skipped:
            sql += " AND status != ?"
            args.append(SKIPPED)
        sql += " ORDER BY started_at DESC, rowid DESC LIMIT ?"
        args.append(limit)
        with self._connect() as conn:
            return [self._run(r) for r in conn.execute(sql, args).fetchall()]

    def running_runs(self) -> list[RunRecord]:
        """Runs currently holding their lock (status ``running``), oldest first."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs WHERE status = ? ORDER BY started_at, rowid",
                                (RUNNING,)).fetchall()
        return [self._run(r) for r in rows]

    def last_successful(self, kind: str, market: str, mode: str) -> RunRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE kind = ? AND market = ? AND mode = ? AND status = ? "
                "ORDER BY session_date DESC, started_at DESC LIMIT 1", (kind, market, mode, SUCCEEDED),
            ).fetchone()
        return self._run(row) if row else None

    def succeeded_runs(self, kind: str, market: str, mode: str, *, before: date | None = None,
                       limit: int | None = None) -> list[RunRecord]:
        """Succeeded runs for ``(kind, market, mode)`` ordered by ``session_date DESC, started_at DESC``."""
        sql = ("SELECT * FROM runs WHERE kind = ? AND market = ? AND mode = ? AND status = ? "
               "AND session_date IS NOT NULL")
        args: list[Any] = [kind, market, mode, SUCCEEDED]
        if before is not None:
            sql += " AND session_date < ?"
            args.append(before.isoformat())
        sql += " ORDER BY session_date DESC, started_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        with self._connect() as conn:
            return [self._run(r) for r in conn.execute(sql, args).fetchall()]

    def has_succeeded(self, kind: str, market: str, session_date: date, mode: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM runs WHERE run_key = ? AND status = ? LIMIT 1",
                               (run_key(kind, market, session_date, mode), SUCCEEDED)).fetchone()
        return row is not None

    def session_settled(self, kind: str, market: str, session_date: date, mode: str) -> str | None:
        """Why a session must not be retried automatically ('succeeded' / 'orders_submitted'), else None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(status = ?) AS ok, MAX(orders_submitted) AS sub FROM runs WHERE run_key = ?",
                (SUCCEEDED, run_key(kind, market, session_date, mode))).fetchone()
        if row and row["ok"]:
            return "succeeded"
        if row and row["sub"]:
            return "orders_submitted"
        return None

    def session_attempts(self, kind: str, market: str, session_date: date, mode: str) -> list[RunRecord]:
        """Every recorded run (any status) for this session key, oldest first."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs WHERE run_key = ? ORDER BY started_at, rowid",
                                (run_key(kind, market, session_date, mode),)).fetchall()
        return [self._run(r) for r in rows]

    def steps(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM steps WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ events

    def record_event(self, category: str, severity: str, message: str, *, market: str | None = None,
                     run_id: str | None = None, details: dict[str, Any] | None = None) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO events(ts, category, severity, market, run_id, message, details) VALUES (?,?,?,?,?,?,?)",
                (_iso(self._clock()), category, severity.upper(), market, run_id, message, _dumps(details)),
            )
            return int(cur.lastrowid or 0)

    def events(self, *, category: str | Sequence[str] | None = None, market: str | None = None,
               limit: int = 100) -> list[EventRecord]:
        sql, args = "SELECT * FROM events WHERE 1=1", list[Any]()
        if category:
            cats = [category] if isinstance(category, str) else list(category)
            sql += f" AND category IN ({','.join('?' * len(cats))})"
            args.extend(cats)
        if market:
            sql += " AND market = ?"
            args.append(market)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [EventRecord(r["id"], _parse(r["ts"]), r["category"], r["severity"], r["market"], r["run_id"],
                            r["message"], json.loads(r["details"]) if r["details"] else {}) for r in rows]

    # ------------------------------------------------------------------ equity / positions

    def record_equity(self, market: str, series: str, as_of: date, value: float) -> None:
        with self._tx() as conn:
            conn.execute("INSERT OR REPLACE INTO equity(market, series, as_of, value) VALUES (?,?,?,?)",
                         (market, series, as_of.isoformat(), float(value)))

    def equity_series(self, market: str) -> dict[str, list[tuple[date, float]]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT series, as_of, value FROM equity WHERE market = ? ORDER BY as_of",
                                (market,)).fetchall()
        out: dict[str, list[tuple[date, float]]] = {}
        for r in rows:
            out.setdefault(r["series"], []).append((date.fromisoformat(r["as_of"]), float(r["value"])))
        return out

    def record_positions(self, market: str, as_of: date, rows: Iterable[dict[str, Any]]) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM positions WHERE market = ? AND as_of = ?", (market, as_of.isoformat()))
            # Marks the day as snapshotted even when flat, so a closed-out book is not shadowed by older rows.
            conn.execute("INSERT OR IGNORE INTO position_snapshots(market, as_of) VALUES (?,?)",
                         (market, as_of.isoformat()))
            for r in rows:
                conn.execute(
                    "INSERT INTO positions(market, as_of, symbol, quantity, avg_cost, last_price, market_value, "
                    "currency) VALUES (?,?,?,?,?,?,?,?)",
                    (market, as_of.isoformat(), r["symbol"], float(r["quantity"]),
                     _opt_float(r.get("avg_cost")), _opt_float(r.get("last_price")),
                     _opt_float(r.get("market_value")), r.get("currency")),
                )

    def latest_positions(self, market: str) -> tuple[date | None, list[dict[str, Any]]]:
        with self._connect() as conn:
            has_snapshots = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'position_snapshots'").fetchone()
            if has_snapshots:
                row = conn.execute(
                    "SELECT MAX(d) AS d FROM (SELECT MAX(as_of) AS d FROM positions WHERE market = ? "
                    "UNION ALL SELECT MAX(as_of) FROM position_snapshots WHERE market = ?)",
                    (market, market)).fetchone()
            else:  # read-only database predating position_snapshots
                row = conn.execute("SELECT MAX(as_of) AS d FROM positions WHERE market = ?", (market,)).fetchone()
            if not row or not row["d"]:
                return None, []
            rows = conn.execute("SELECT * FROM positions WHERE market = ? AND as_of = ? ORDER BY symbol",
                                (market, row["d"])).fetchall()
        return date.fromisoformat(row["d"]), [dict(r) for r in rows]

    def backup_to(self, dest: Path) -> Path:
        """Consistent online copy using the SQLite backup API."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(self.path)
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return dest


def _opt_float(v: Any) -> float | None:
    return None if v is None else float(v)
