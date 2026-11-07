"""Cached reference files with provenance (shared by the free reference-data feeds).

Every feed stores the raw bytes exactly as downloaded plus a JSON envelope
``{url, fetched_at, sha256, bytes, summary}``. A new download is validated by the caller's parser
*before* it replaces the cached copy, so a schema change or a login page never overwrites good data;
the previous copy is kept as ``<name>.prev``. Staleness drives the refresh cadence.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .symbol_changes import atomic_write_json, read_json


def utc_now() -> datetime:
    return datetime.now(UTC)


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class CachedFile:
    """``<directory>/<name>`` + ``<name>.meta.json``; validated replace, previous copy kept."""

    def __init__(self, directory: Path, name: str, *, max_age: timedelta,
                 clock: Callable[[], datetime] = utc_now) -> None:
        self.directory = Path(directory)
        self.name = name
        self.max_age = max_age
        self.clock = clock

    @property
    def path(self) -> Path:
        return self.directory / self.name

    @property
    def meta_path(self) -> Path:
        return self.directory / f"{self.name}.meta.json"

    def meta(self) -> dict[str, Any]:
        data = read_json(self.meta_path, {})
        return dict(data) if isinstance(data, dict) else {}

    def fetched_at(self) -> datetime | None:
        value = self.meta().get("fetched_at")
        try:
            return datetime.fromisoformat(str(value)) if value else None
        except ValueError:
            return None

    def is_stale(self) -> bool:
        fetched = self.fetched_at()
        return fetched is None or not self.path.exists() or self.clock() - fetched >= self.max_age

    def read(self) -> bytes | None:
        """Cached bytes, or ``None`` if absent or failing the recorded sha256."""
        try:
            content = self.path.read_bytes()
        except OSError:
            return None
        expected = self.meta().get("sha256")
        if expected and hashlib.sha256(content).hexdigest() != expected:
            return None
        return content

    def store(self, content: bytes, *, url: str, fetched_at: datetime,
              summary: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Persist already-validated ``content`` (caller parses first)."""
        if self.path.exists():
            atomic_write_bytes(self.directory / f"{self.name}.prev", self.path.read_bytes())
        atomic_write_bytes(self.path, content)
        meta = {"url": url, "fetched_at": fetched_at.isoformat(), "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content), "summary": dict(summary or {})}
        atomic_write_json(self.meta_path, meta)
        return meta
