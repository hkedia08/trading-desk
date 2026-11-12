"""In-process caches for the read-only dashboard (memory only; nothing is ever written to disk).

A cached value is reused while the *fingerprint* of its inputs (``os.stat`` mtime/size of the files it reads)
is unchanged and it is younger than ``ttl``. Values computed while a database was busy (locked) are never
cached, and the data problems recorded while computing are replayed to every request served from the cache.
Cached values are shared between requests: callers must treat them as immutable.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from .readonly import Issues

T = TypeVar("T")
Fingerprint = tuple[Any, ...]


def stat_key(path: Path) -> tuple[str, int | None, int | None]:
    try:
        st = path.stat()
    except OSError:
        return (str(path), None, None)
    return (str(path), st.st_mtime_ns, st.st_size)


def dir_key(folder: Path, suffix: str = "") -> tuple[Any, ...]:
    """Names, mtimes and sizes of the files directly in ``folder`` (not recursive)."""
    try:
        with os.scandir(folder) as it:
            entries = []
            for e in it:
                if e.is_file() and e.name.endswith(suffix):
                    st = e.stat()
                    entries.append((e.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return (str(folder), None)
    return (str(folder), tuple(sorted(entries)))


def fingerprint(paths: Iterable[Path] = (), dirs: Iterable[Path] = ()) -> Fingerprint:
    return tuple(stat_key(p) for p in paths) + tuple(dir_key(d) for d in dirs)


@dataclass
class _Entry:
    fp: Fingerprint
    at: float
    value: Any
    issues: list[dict[str, str]]


class SnapshotCache:
    """Fingerprint + TTL memo with one lock per key (concurrent requests compute a key once).

    At most ``max_entries`` values are kept; the least recently stored is dropped first.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic, max_entries: int = 64) -> None:
        self._clock = clock
        self.max_entries = max_entries
        self._entries: dict[Any, _Entry] = {}
        self._locks: dict[Any, threading.Lock] = {}
        self._guard = threading.Lock()
        self.hits = 0
        self.misses = 0

    def _lock(self, key: Any) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = threading.Lock()
            return lock

    def get(self, key: Any, fp: Fingerprint, compute: Callable[[Issues], T], issues: Issues | None,
            ttl: float) -> T:
        with self._lock(key):
            entry = self._entries.get(key)
            if entry is not None and entry.fp == fp and self._clock() - entry.at < ttl:
                self.hits += 1
                if issues is not None:
                    for i in entry.issues:
                        issues.add(i["source"], i["message"], i.get("level", "warning"))
                value: T = entry.value
                return value
            self.misses += 1
            local = Issues()
            value = compute(local)
            if not local.busy:
                self._store(key, _Entry(fp, self._clock(), value, list(local.items)))
            else:
                with self._guard:
                    self._entries.pop(key, None)
            if issues is not None:
                for i in local.items:
                    issues.add(i["source"], i["message"], i.get("level", "warning"))
                issues.busy |= local.busy
            return value

    def _store(self, key: Any, entry: _Entry) -> None:
        with self._guard:
            self._entries.pop(key, None)
            self._entries[key] = entry  # dicts keep insertion order: the first key is the oldest
            while len(self._entries) > self.max_entries:
                del self._entries[next(iter(self._entries))]
            for k in [k for k, lock in self._locks.items() if k not in self._entries and not lock.locked()]:
                del self._locks[k]

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        with self._guard:
            self._entries.clear()
