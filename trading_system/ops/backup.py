"""Backups of ledgers/state with retention, verification and restore.

SQLite files are copied with the online backup API (consistent even while a
run is writing). Archives are zip files with a ``MANIFEST.json`` containing
SHA-256 checksums, verified after creation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

log = logging.getLogger("trading_system.ops.backup")

SQLITE_SUFFIXES = {".sqlite", ".sqlite3", ".db"}
SKIP_SUFFIXES = {".sqlite-journal", ".sqlite-wal", ".sqlite-shm", ".tmp", ".lock"}
PREFIX = "trading-backup"


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupResult:
    archive: Path
    files: int
    bytes: int
    pruned: tuple[Path, ...]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_files(source: Path, exclude: Sequence[Path]) -> Iterable[Path]:
    if source.is_file():
        yield source
        return
    for p in sorted(source.rglob("*")):
        if not p.is_file() or p.suffix in SKIP_SUFFIXES or p.name.startswith("."):
            continue
        if any(p.resolve().is_relative_to(x.resolve()) for x in exclude):
            continue
        yield p


def _sqlite_copy(src: Path, dest: Path) -> None:
    con = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            con.backup(out)
        finally:
            out.close()
    finally:
        con.close()


def _is_sqlite(path: Path) -> bool:
    if path.suffix not in SQLITE_SUFFIXES:
        return False
    with path.open("rb") as fh:
        return fh.read(16) == b"SQLite format 3\x00"


def _arcname(f: Path, source: Path, home: Path | None) -> str:
    """Path inside the archive: relative to ``home`` when possible, else rooted at the source name."""
    resolved = f.resolve()
    if home is not None and resolved.is_relative_to(home.resolve()):
        return resolved.relative_to(home.resolve()).as_posix()
    if source.is_file():
        return f.name
    return PurePosixPath(source.name, *resolved.relative_to(source.resolve()).parts).as_posix()


def create_backup(sources: Sequence[Path], dest_dir: Path, *, home: Path | None = None,
                  now: datetime | None = None, label: str = "") -> Path:
    """Create a verified zip archive of ``sources`` in ``dest_dir``."""
    now = now or datetime.now(UTC)
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{PREFIX}-{label + '-' if label else ''}{now:%Y%m%dT%H%M%SZ}.zip"
    archive = dest_dir / name
    if archive.exists():
        raise BackupError(f"archive already exists: {archive}")
    manifest: dict[str, object] = {"created_at": now.isoformat(), "files": {}}
    files: dict[str, str] = {}
    existing = [s for s in sources if s.exists()]
    missing = [str(s) for s in sources if not s.exists()]
    if not existing:
        raise BackupError(f"nothing to back up; missing sources: {missing}")
    tmp_archive = archive.with_suffix(".zip.tmp")
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(tmp_archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for source in existing:
            for f in _iter_files(source, [dest_dir]):
                arcname = _arcname(f, source, home)
                if arcname in files:
                    continue
                payload = f
                if _is_sqlite(f):
                    payload = Path(tmp) / f"{len(files)}.sqlite"
                    _sqlite_copy(f, payload)
                files[arcname] = _sha256(payload)
                zf.write(payload, arcname)
        manifest["files"] = files
        manifest["missing_sources"] = missing
        zf.writestr("MANIFEST.json", json.dumps(manifest, indent=2, sort_keys=True))
    tmp_archive.replace(archive)
    verify_backup(archive)
    log.info("backup created", extra={"archive": str(archive), "files": len(files)})
    return archive


def verify_backup(archive: Path) -> dict[str, object]:
    with zipfile.ZipFile(archive) as zf:
        bad = zf.testzip()
        if bad:
            raise BackupError(f"corrupt member {bad} in {archive}")
        manifest = json.loads(zf.read("MANIFEST.json"))
        for arcname, digest in dict(manifest["files"]).items():
            if hashlib.sha256(zf.read(arcname)).hexdigest() != digest:
                raise BackupError(f"checksum mismatch for {arcname} in {archive}")
    return dict(manifest)


def list_backups(dest_dir: Path) -> list[Path]:
    if not dest_dir.exists():
        return []
    return sorted(dest_dir.glob(f"{PREFIX}-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)


def prune_backups(dest_dir: Path, *, keep_last: int, max_age_days: int, now: datetime | None = None) -> list[Path]:
    """Delete archives beyond ``keep_last`` that are also older than ``max_age_days``.

    The newest ``keep_last`` archives are always kept regardless of age.
    """
    if keep_last < 1:
        raise ValueError("keep_last must be >= 1")
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=max_age_days)
    removed = []
    for p in list_backups(dest_dir)[keep_last:]:
        if datetime.fromtimestamp(p.stat().st_mtime, UTC) < cutoff:
            p.unlink()
            removed.append(p)
    return removed


def restore_backup(archive: Path, target: Path, *, overwrite: bool = False) -> list[Path]:
    """Extract a verified archive into ``target`` (refuses to overwrite unless asked)."""
    manifest = verify_backup(archive)
    target.mkdir(parents=True, exist_ok=True)
    written = []
    with zipfile.ZipFile(archive) as zf:
        for arcname in dict(manifest["files"]):  # type: ignore[call-overload]
            dest = (target / arcname).resolve()
            if not dest.is_relative_to(target.resolve()):
                raise BackupError(f"unsafe path in archive: {arcname}")
            if dest.exists() and not overwrite:
                raise BackupError(f"{dest} exists; pass overwrite=True (--overwrite) to replace")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(arcname) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            written.append(dest)
    return written


def run_backup(sources: Sequence[Path], dest_dir: Path, *, keep_last: int, max_age_days: int,
               home: Path | None = None, label: str = "", now: datetime | None = None) -> BackupResult:
    archive = create_backup(sources, dest_dir, home=home, now=now, label=label)
    manifest = verify_backup(archive)
    pruned = prune_backups(dest_dir, keep_last=keep_last, max_age_days=max_age_days, now=now)
    return BackupResult(archive, len(dict(manifest["files"])), archive.stat().st_size,  # type: ignore[call-overload]
                        tuple(pruned))


def backup_sources(settings: Any) -> list[Path]:
    """What a configured backup contains: state, logs, ``paths.backup_extra`` and the alert log."""
    sources = [settings.paths.state_dir, settings.paths.log_dir, *settings.paths.backup_extra]
    if settings.notifications.file_path.exists():
        sources.append(settings.notifications.file_path)
    return sources


def backup_settings(settings: Any, *, dest: Path | None = None, keep_last: int | None = None,
                    max_age_days: int | None = None, label: str = "", now: datetime | None = None
                    ) -> BackupResult:
    """Back up per configuration (``[paths]``/``[backup]``) with retention; used by CLI and the backup job."""
    return run_backup(backup_sources(settings), dest or settings.paths.backup_dir,
                      keep_last=keep_last or settings.backup_keep_last,
                      max_age_days=max_age_days or settings.backup_max_age_days,
                      home=settings.paths.home, label=label or settings.environment, now=now)
