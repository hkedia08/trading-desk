"""Strictly read-only access to state files.

* SQLite: ``file:<path>?mode=ro`` URI, ``PRAGMA query_only = ON``, short busy timeout. A missing file is
  reported as missing (never created); a locked or corrupt database is reported, never retried in a loop.
* JSON / JSONL / CSV / text: plain reads with size caps (oversized JSONL keeps its newest rows).

Every problem is recorded on an :class:`Issues` collector so pages can render partial data plus a
clear banner instead of failing.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

BUSY_TIMEOUT_S = 2.0
MAX_TEXT_BYTES = 8 * 1024 * 1024


def ro_uri(path: Path) -> str:
    """SQLite URI that opens ``path`` read-only (never creates it).

    A WAL-mode database whose ``-wal``/``-shm`` files are absent (no writer has it open) is opened with
    ``immutable=1``: a plain ``mode=ro`` reader would otherwise *create* both side files. When they exist a
    writer may be active, so the normal read-only WAL protocol (``mode=ro``) is used to see its commits.
    """
    posix = quote(path.resolve().as_posix(), safe="/:")
    if _is_wal(path) and not (Path(f"{path}-wal").exists() and Path(f"{path}-shm").exists()):
        return f"file:{posix}?mode=ro&immutable=1"
    return f"file:{posix}?mode=ro"


def _is_wal(path: Path) -> bool:
    """WAL databases have file-format read/write version 2 at header bytes 18-19."""
    try:
        with path.open("rb") as fh:
            header = fh.read(20)
    except OSError:
        return False
    return len(header) == 20 and header[:16] == b"SQLite format 3\x00" and header[18] == 2


@dataclass
class Issues:
    """Non-fatal data problems collected while building a page."""

    items: list[dict[str, str]] = field(default_factory=list)
    # Databases found locked during this request: skipped for the rest of it (no repeated busy waits).
    busy: set[str] = field(default_factory=set)

    def add(self, source: str, message: str, level: str = "warning") -> None:
        entry = {"source": source, "message": message, "level": level}
        if entry not in self.items:
            self.items.append(entry)

    def __bool__(self) -> bool:
        return bool(self.items)


@contextmanager
def connect_ro(path: Path) -> Iterator[sqlite3.Connection]:
    """Read-only connection; raises ``FileNotFoundError`` if the database does not exist."""
    if not path.is_file():
        raise FileNotFoundError(str(path))
    conn = sqlite3.connect(ro_uri(path), uri=True, timeout=BUSY_TIMEOUT_S, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_S * 1000)}")
        conn.execute("PRAGMA query_only = ON")
        yield conn
    finally:
        conn.close()


def query(path: Path, sql: str, params: tuple[Any, ...] = (), *, issues: Issues | None = None,
          source: str | None = None) -> list[dict[str, Any]]:
    """Run one SELECT and return dict rows; ``[]`` (plus an issue) when the database is unavailable."""
    label = source or path.name
    key = str(path)
    if issues is not None and key in issues.busy:
        return []
    try:
        with connect_ro(path) as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except FileNotFoundError:
        return []
    except sqlite3.OperationalError as exc:
        msg = str(exc)
        if "no such table" in msg or "no such column" in msg:
            if issues is not None:
                issues.add(label, f"schema mismatch: {msg}")
            return []
        busy = "locked" in msg or "busy" in msg
        if issues is not None:
            if busy:
                issues.busy.add(key)
            issues.add(label, f"{msg} (database busy; will retry on next refresh)" if busy else msg)
        return []
    except sqlite3.DatabaseError as exc:
        if issues is not None:
            issues.add(label, f"unreadable database: {exc}", "error")
        return []


def tables(path: Path, *, issues: Issues | None = None) -> set[str]:
    rows = query(path, "SELECT name FROM sqlite_master WHERE type='table'", issues=issues)
    return {r["name"] for r in rows}


def read_text(path: Path, *, issues: Issues | None = None, limit: int = MAX_TEXT_BYTES) -> str | None:
    try:
        with path.open("rb") as fh:
            raw = fh.read(limit + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if issues is not None:
            issues.add(path.name, f"cannot read: {exc}")
        return None
    if len(raw) > limit:
        if issues is not None:
            issues.add(path.name, f"file larger than {limit // 1024} KiB; truncated")
        raw = raw[:limit]
    return raw.decode("utf-8", errors="replace")


def read_json(path: Path, *, issues: Issues | None = None) -> Any:
    text = read_text(path, issues=issues)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        if issues is not None:
            issues.add(path.name, f"invalid JSON: {exc}")
        return None


def _read_tail(path: Path, *, issues: Issues | None, limit: int) -> str | None:
    """The last ``limit`` bytes (whole lines only): append-only logs keep their newest rows."""
    try:
        with path.open("rb") as fh:
            size = fh.seek(0, 2)
            if size <= limit:
                fh.seek(0)
                return fh.read().decode("utf-8", errors="replace")
            fh.seek(size - limit - 1)
            raw = fh.read(limit + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if issues is not None:
            issues.add(path.name, f"cannot read: {exc}")
        return None
    cut = raw.find(b"\n")
    raw = raw[cut + 1:] if cut >= 0 else b""  # the byte before the window tells whether line 1 is whole
    if issues is not None:
        issues.add(path.name, f"file larger than {limit // 1024} KiB; showing the newest rows only")
    return raw.decode("utf-8", errors="replace")


def read_jsonl(path: Path, *, issues: Issues | None = None, limit: int = MAX_TEXT_BYTES) -> list[dict[str, Any]]:
    text = _read_tail(path, issues=issues, limit=limit)
    if not text:
        return []
    out: list[dict[str, Any]] = []
    bad = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
    if bad and issues is not None:
        issues.add(path.name, f"{bad} unparsable line(s) skipped")
    return out


def read_csv(path: Path, *, issues: Issues | None = None) -> list[dict[str, str]]:
    try:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
                return list(csv.DictReader(fh))
        text = read_text(path, issues=issues, limit=64 * 1024 * 1024)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if issues is not None:
            issues.add(path.name, f"cannot read: {exc}")
        return []
    if text is None:
        return []
    return list(csv.DictReader(io.StringIO(text)))


def loads(value: Any, default: Any = None) -> Any:
    """Parse a JSON column, tolerating NULL and junk."""
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def num(value: Any, default: float | None = None) -> float | None:
    """Float from Decimal strings / numbers; ``default`` for blanks and junk."""
    if value is None or value == "":
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out:  # NaN
        return default
    return out
