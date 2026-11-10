"""SQLite market-data store: bars keyed by (market, symbol, source, date) with provenance.

Why SQLite rather than Parquet: it is in the standard library (no pyarrow wheel
issues on Windows ARM64), supports transactional idempotent upserts, and keeps
bars, fetch provenance, coverage, revision summaries, corporate actions and raw
source documents in one auditable file.

Idempotency: writing the same bars twice changes nothing (``inserted`` and
``updated`` are zero). Changed values are updated in place and summarized per
field in ``revisions`` so provider back-adjustments remain visible.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from trading_system.core.models import Market

from .corporate_actions import CorporateAction
from .frames import BAR_COLUMNS, Provenance, attach_provenance, empty_bars, frame_sha256, normalize_bars

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bars (
    market TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL, date TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL, adj_close REAL, volume REAL,
    fetch_id INTEGER NOT NULL,
    PRIMARY KEY (market, symbol, source, date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fetches (
    fetch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    market TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL,
    url TEXT NOT NULL, fetched_at TEXT NOT NULL, written_at TEXT NOT NULL,
    start TEXT, end TEXT, rows INTEGER NOT NULL, sha256 TEXT NOT NULL,
    basis TEXT NOT NULL, inserted INTEGER NOT NULL, updated INTEGER NOT NULL, meta_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fetches_key ON fetches (market, symbol, source, fetch_id);
CREATE TABLE IF NOT EXISTS coverage (
    market TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL,
    start TEXT NOT NULL, end TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (market, symbol, source)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS revisions (
    fetch_id INTEGER NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL,
    field TEXT NOT NULL, rows INTEGER NOT NULL, first_date TEXT NOT NULL, last_date TEXT NOT NULL,
    max_rel_change REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS corporate_actions (
    market TEXT NOT NULL, symbol TEXT NOT NULL, ex_date TEXT NOT NULL, kind TEXT NOT NULL,
    value REAL NOT NULL, source TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY (market, symbol, ex_date, kind, source)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS documents (
    source TEXT NOT NULL, key TEXT NOT NULL, url TEXT NOT NULL, fetched_at TEXT NOT NULL,
    sha256 TEXT NOT NULL, content BLOB NOT NULL,
    PRIMARY KEY (source, key)
) WITHOUT ROWID;
"""


@dataclass(frozen=True)
class StoredDocument:
    source: str
    key: str
    url: str
    fetched_at: datetime
    sha256: str
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8-sig", errors="replace")


class DocumentCache(Protocol):
    def get_document(self, source: str, key: str) -> StoredDocument | None: ...

    def put_document(self, source: str, key: str, url: str, content: bytes,
                     fetched_at: datetime) -> StoredDocument: ...


class MemoryDocumentCache:
    """Process-local document cache (tests, one-off runs)."""

    def __init__(self) -> None:
        self._docs: dict[tuple[str, str], StoredDocument] = {}
        self._lock = threading.Lock()

    def get_document(self, source: str, key: str) -> StoredDocument | None:
        with self._lock:
            return self._docs.get((source, key))

    def put_document(self, source: str, key: str, url: str, content: bytes,
                     fetched_at: datetime) -> StoredDocument:
        doc = StoredDocument(source, key, url, fetched_at, hashlib.sha256(content).hexdigest(), content)
        with self._lock:
            self._docs[(source, key)] = doc
        return doc


@dataclass(frozen=True)
class Coverage:
    start: date
    end: date


@dataclass(frozen=True)
class WriteResult:
    fetch_id: int
    sha256: str
    inserted: int
    updated: int
    unchanged: int
    revisions: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return bool(self.inserted or self.updated)


def _iso(d: date | pd.Timestamp) -> str:
    return (d.date() if isinstance(d, pd.Timestamp) else d).isoformat()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _value(x: Any) -> float | None:
    if x is None:
        return None
    value = float(x)
    return None if math.isnan(value) else value


def _same(a: float | None, b: float | None, rel_tol: float) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(a, b, rel_tol=rel_tol, abs_tol=1e-12)


class BarStore:
    """Thread-safe SQLite store. Use ``":memory:"`` for tests."""

    def __init__(self, path: str | Path, *, rel_tol: float = 1e-9) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.rel_tol = rel_tol
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.executescript(_SCHEMA)
            self._conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> BarStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------ bars

    def write_bars(self, market: Market, symbol: str, source: str, frame: pd.DataFrame, *,
                   url: str, fetched_at: datetime, basis: str,
                   meta: dict[str, Any] | None = None) -> WriteResult:
        frame = normalize_bars(frame)
        digest = frame_sha256(frame)
        key = (market.value, symbol, source)
        start = _iso(frame.index[0]) if len(frame) else None
        end = _iso(frame.index[-1]) if len(frame) else None
        with self._tx() as conn:
            existing = {
                row["date"]: row for row in conn.execute(
                    "SELECT * FROM bars WHERE market=? AND symbol=? AND source=? AND date BETWEEN ? AND ?",
                    (*key, start or "", end or ""),
                )
            }
            cursor = conn.execute(
                "INSERT INTO fetches (market, symbol, source, url, fetched_at, written_at, start, end, rows,"
                " sha256, basis, inserted, updated, meta_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,0,?)",
                (*key, url, fetched_at.isoformat(), _now(), start, end, len(frame), digest, basis,
                 json.dumps(meta or {}, sort_keys=True, default=str)),
            )
            fetch_id = int(cursor.lastrowid or 0)
            inserted = updated = unchanged = 0
            revisions: dict[str, dict[str, Any]] = {}
            for stamp, row in frame.iterrows():
                iso = _iso(stamp)
                values = [_value(row[column]) for column in BAR_COLUMNS]
                old = existing.get(iso)
                if old is None:
                    conn.execute("INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", (*key, iso, *values, fetch_id))
                    inserted += 1
                    continue
                diffs = [column for column, value in zip(BAR_COLUMNS, values, strict=True)
                         if not _same(old[column], value, self.rel_tol)]
                if not diffs:
                    unchanged += 1
                    continue
                for column, value in zip(BAR_COLUMNS, values, strict=True):
                    if column not in diffs:
                        continue
                    before = old[column]
                    rel = abs(value / before - 1) if before not in (None, 0) and value is not None else math.inf
                    summary = revisions.setdefault(column, {"rows": 0, "first_date": iso, "last_date": iso,
                                                            "max_rel_change": 0.0})
                    summary["rows"] += 1
                    summary["last_date"] = iso
                    summary["max_rel_change"] = max(summary["max_rel_change"], rel)
                conn.execute(
                    "UPDATE bars SET open=?, high=?, low=?, close=?, adj_close=?, volume=?, fetch_id=?"
                    " WHERE market=? AND symbol=? AND source=? AND date=?", (*values, fetch_id, *key, iso),
                )
                updated += 1
            for column, summary in revisions.items():
                conn.execute("INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?)",
                             (fetch_id, *key, column, summary["rows"], summary["first_date"],
                              summary["last_date"], min(summary["max_rel_change"], 1e308)))
            conn.execute("UPDATE fetches SET inserted=?, updated=? WHERE fetch_id=?", (inserted, updated, fetch_id))
        return WriteResult(fetch_id, digest, inserted, updated, unchanged, revisions)

    def read_bars(self, market: Market, symbol: str, source: str,
                  start: date | None = None, end: date | None = None) -> pd.DataFrame:
        query = ("SELECT date, open, high, low, close, adj_close, volume FROM bars"
                 " WHERE market=? AND symbol=? AND source=?")
        params: list[Any] = [market.value, symbol, source]
        if start is not None:
            query += " AND date >= ?"
            params.append(start.isoformat())
        if end is not None:
            query += " AND date <= ?"
            params.append(end.isoformat())
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY date", params).fetchall()
            latest = self._conn.execute(
                "SELECT * FROM fetches WHERE market=? AND symbol=? AND source=? ORDER BY fetch_id DESC LIMIT 1",
                (market.value, symbol, source),
            ).fetchone()
        if not rows:
            frame = empty_bars()
        else:
            frame = pd.DataFrame([dict(row) for row in rows])
            frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("date")), name="date")
            frame = normalize_bars(frame.astype("float64"))
        if latest is not None:
            attach_provenance(frame, Provenance(
                source=source, fetched_at=datetime.fromisoformat(latest["fetched_at"]),
                sha256=frame_sha256(frame), url=latest["url"], basis=latest["basis"],
                extra={"store": self.path, "latest_fetch_id": latest["fetch_id"]},
            ), symbol=symbol, market=market.value)
        return frame

    def last_date(self, market: Market, symbol: str, source: str) -> date | None:
        with self._lock:
            row = self._conn.execute("SELECT MAX(date) AS d FROM bars WHERE market=? AND symbol=? AND source=?",
                                     (market.value, symbol, source)).fetchone()
        return date.fromisoformat(row["d"]) if row and row["d"] else None

    def symbols(self, market: Market, source: str | None = None) -> list[str]:
        query, params = "SELECT DISTINCT symbol FROM bars WHERE market=?", [market.value]
        if source:
            query += " AND source=?"
            params.append(source)
        with self._lock:
            return [row["symbol"] for row in self._conn.execute(query + " ORDER BY symbol", params)]

    def sources(self, market: Market, symbol: str) -> list[str]:
        with self._lock:
            return [row["source"] for row in self._conn.execute(
                "SELECT DISTINCT source FROM bars WHERE market=? AND symbol=? ORDER BY source",
                (market.value, symbol))]

    def fetch_log(self, market: Market, symbol: str, source: str | None = None) -> list[dict[str, Any]]:
        query, params = "SELECT * FROM fetches WHERE market=? AND symbol=?", [market.value, symbol]
        if source:
            query += " AND source=?"
            params.append(source)
        with self._lock:
            return [dict(row) for row in self._conn.execute(query + " ORDER BY fetch_id", params)]

    def revisions(self, market: Market, symbol: str, source: str | None = None) -> list[dict[str, Any]]:
        query, params = "SELECT * FROM revisions WHERE market=? AND symbol=?", [market.value, symbol]
        if source:
            query += " AND source=?"
            params.append(source)
        with self._lock:
            return [dict(row) for row in self._conn.execute(query + " ORDER BY fetch_id", params)]

    # -------------------------------------------------------------- coverage

    def coverage(self, market: Market, symbol: str, source: str) -> Coverage | None:
        with self._lock:
            row = self._conn.execute("SELECT start, end FROM coverage WHERE market=? AND symbol=? AND source=?",
                                     (market.value, symbol, source)).fetchone()
        return Coverage(date.fromisoformat(row["start"]), date.fromisoformat(row["end"])) if row else None

    def set_coverage(self, market: Market, symbol: str, source: str, start: date, end: date) -> None:
        with self._tx() as conn:
            conn.execute("INSERT INTO coverage VALUES (?,?,?,?,?,?) ON CONFLICT(market, symbol, source) DO UPDATE"
                         " SET start=excluded.start, end=excluded.end, updated_at=excluded.updated_at",
                         (market.value, symbol, source, start.isoformat(), end.isoformat(), _now()))

    # ------------------------------------------------------ corporate actions

    def write_corporate_actions(self, market: Market, actions: Iterable[CorporateAction]) -> int:
        count = 0
        with self._tx() as conn:
            for action in actions:
                cursor = conn.execute(
                    "INSERT INTO corporate_actions VALUES (?,?,?,?,?,?,?) ON CONFLICT DO UPDATE"
                    " SET value=excluded.value WHERE corporate_actions.value != excluded.value",
                    (market.value, action.symbol, action.ex_date.isoformat(), action.kind, action.value,
                     action.source, _now()),
                )
                count += cursor.rowcount
        return count

    def read_corporate_actions(self, market: Market, symbol: str, start: date | None = None,
                               end: date | None = None, *, source: str | None = None) -> list[CorporateAction]:
        sql = "SELECT * FROM corporate_actions WHERE market=? AND symbol=? AND ex_date BETWEEN ? AND ?"
        params: list[Any] = [market.value, symbol, (start or date.min).isoformat(), (end or date.max).isoformat()]
        if source is not None:
            sql += " AND source=?"
            params.append(source)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY ex_date, kind", params).fetchall()
        return [CorporateAction(row["symbol"], date.fromisoformat(row["ex_date"]), row["kind"], row["value"],
                                row["source"]) for row in rows]

    # -------------------------------------------------------------- documents

    def get_document(self, source: str, key: str) -> StoredDocument | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM documents WHERE source=? AND key=?", (source, key)).fetchone()
        if row is None:
            return None
        content = zlib.decompress(row["content"])
        if hashlib.sha256(content).hexdigest() != row["sha256"]:
            raise ValueError(f"Stored document {source}/{key} failed its sha256 check.")
        return StoredDocument(source, key, row["url"], datetime.fromisoformat(row["fetched_at"]), row["sha256"],
                              content)

    def put_document(self, source: str, key: str, url: str, content: bytes,
                     fetched_at: datetime) -> StoredDocument:
        digest = hashlib.sha256(content).hexdigest()
        with self._tx() as conn:
            conn.execute("INSERT OR REPLACE INTO documents VALUES (?,?,?,?,?,?)",
                         (source, key, url, fetched_at.isoformat(), digest, zlib.compress(content, 6)))
        return StoredDocument(source, key, url, fetched_at, digest, content)
