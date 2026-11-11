"""Backups of ledgers/state with retention, verification and restore.

SQLite files are copied with the online backup API (consistent even while a
run is writing). Archives are zip files with a ``MANIFEST.json`` containing
SHA-256 checksums, verified after creation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from trading_system.core.fsutil import replace_with_retry

log = logging.getLogger("trading_system.ops.backup")

SQLITE_SUFFIXES = {".sqlite", ".sqlite3", ".db"}
SKIP_SUFFIXES = {".sqlite-journal", ".sqlite-wal", ".sqlite-shm", ".tmp", ".lock"}
CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "cache", ".cache"}
PREFIX = "trading-backup"
STALE_TMP_AGE = timedelta(days=1)
SQLITE_SIDE_FILES = ("-wal", "-shm", "-journal")
RESTORE_ACTIVE_WITHIN = timedelta(hours=2)


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupResult:
    archive: Path
    files: int
    bytes: int
    pruned: tuple[Path, ...]
    secondary: Path | None = None
    secondary_pruned: tuple[Path, ...] = ()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_cache(path: Path, root: Path) -> bool:
    """Re-creatable caches are never backed up (``__pycache__``, ``.pytest_cache``, ``*-cache`` dirs, ...)."""
    try:
        parts = path.relative_to(root).parts[:-1]
    except ValueError:
        parts = ()
    if path.suffix in {".pyc", ".pyo"}:
        return True
    return any(p.lower() in CACHE_DIRS or p.lower().endswith(("-cache", "_cache", ".cache")) for p in parts)


def _iter_files(source: Path, exclude: Sequence[Path]) -> Iterable[Path]:
    if source.is_file():
        yield source
        return
    excluded = [x.resolve() for x in exclude]
    for p in sorted(source.rglob("*")):
        if not p.is_file() or p.suffix in SKIP_SUFFIXES or p.name.startswith(".") or _is_cache(p, source):
            continue
        if any(p.resolve().is_relative_to(x) for x in excluded):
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


def _has_sqlite_header(path: Path) -> bool:
    with path.open("rb") as fh:
        return fh.read(16) == b"SQLite format 3\x00"


def _is_sqlite(path: Path) -> bool:
    return path.suffix in SQLITE_SUFFIXES and _has_sqlite_header(path)


def _arcname(f: Path, source: Path, home: Path | None) -> str:
    """Path inside the archive: relative to ``home`` when possible, else rooted at the source name."""
    resolved = f.resolve()
    if home is not None and resolved.is_relative_to(home.resolve()):
        return resolved.relative_to(home.resolve()).as_posix()
    if source.is_file():
        return f.name
    return PurePosixPath(source.name, *resolved.relative_to(source.resolve()).parts).as_posix()


def create_backup(sources: Sequence[Path], dest_dir: Path, *, home: Path | None = None,
                  now: datetime | None = None, label: str = "", exclude: Sequence[Path] = ()) -> Path:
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
    prune_stale_tmp(dest_dir)
    try:
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(tmp_archive, "w", zipfile.ZIP_DEFLATED) as zf:
            for source in existing:
                for f in _iter_files(source, [dest_dir, *exclude]):
                    arcname = _arcname(f, source, home)
                    if arcname in files:
                        continue
                    # Snapshot first, then hash and archive exactly the snapshot's bytes: a live file
                    # (log, JSONL ledger) appended to meanwhile cannot break the checksum.
                    payload = Path(tmp) / f"{len(files)}.snapshot"
                    if _is_sqlite(f):
                        _sqlite_copy(f, payload)
                    else:
                        shutil.copyfile(f, payload)
                    files[arcname] = _sha256(payload)
                    zf.write(payload, arcname)
                    payload.unlink()
            manifest["files"] = files
            manifest["missing_sources"] = missing
            zf.writestr("MANIFEST.json", json.dumps(manifest, indent=2, sort_keys=True))
        verify_backup(tmp_archive)  # only a verified archive ever gets the .zip name
        replace_with_retry(tmp_archive, archive)
    except BaseException:
        tmp_archive.unlink(missing_ok=True)  # never leave a partial/bad archive behind (e.g. disk full)
        raise
    log.info("backup created", extra={"archive": str(archive), "files": len(files)})
    return archive


def prune_stale_tmp(dest_dir: Path, *, older_than: timedelta = STALE_TMP_AGE) -> list[Path]:
    """Delete ``*.zip.tmp`` leftovers of interrupted backups/copies (process killed, power loss)."""
    cutoff = time.time() - older_than.total_seconds()
    removed = []
    for p in dest_dir.glob(f"{PREFIX}-*.zip.tmp"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed.append(p)
        except OSError:
            log.warning("could not remove stale temporary archive %s", p)
    return removed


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


def prune_backups(dest_dir: Path, *, keep_last: int, max_age_days: int, now: datetime | None = None,
                  max_archives: int | None = None) -> list[Path]:
    """Delete archives beyond ``keep_last`` that are also older than ``max_age_days``, then every archive
    beyond the newest ``max_archives`` regardless of age (a hard cap that wins over ``keep_last``).
    """
    if keep_last < 1:
        raise ValueError("keep_last must be >= 1")
    if max_archives is not None and max_archives < 1:
        raise ValueError("max_archives must be >= 1")
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=max_age_days)
    removed = []
    for i, p in enumerate(list_backups(dest_dir)):
        over_cap = max_archives is not None and i >= max_archives
        if over_cap or (i >= keep_last and datetime.fromtimestamp(p.stat().st_mtime, UTC) < cutoff):
            p.unlink()
            removed.append(p)
    return removed


def _integrity_check(path: Path) -> None:
    uri = f"file:{quote(path.resolve().as_posix(), safe='/:')}?mode=ro&immutable=1"  # no side files
    try:
        con = sqlite3.connect(uri, uri=True)
        try:
            rows = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise BackupError(f"restored database {path.name} is unreadable: {exc}") from exc
    if rows != ["ok"]:
        raise BackupError(f"restored database {path.name} failed PRAGMA integrity_check: {'; '.join(rows[:5])}")


def _runs_in_progress(db: Path, now: datetime, active_within: timedelta) -> list[str]:
    """Runs marked ``running`` with a recent heartbeat in an existing state database (``[]`` if not one)."""
    try:
        if not db.is_file() or not _has_sqlite_header(db):
            return []
        con = sqlite3.connect(f"file:{quote(db.resolve().as_posix(), safe='/:')}?mode=ro", uri=True, timeout=5)
        try:
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone() is None:
                return []
            rows = con.execute("SELECT run_id, heartbeat_at FROM runs WHERE status = 'running'").fetchall()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        log.warning("could not check %s for runs in progress", db, exc_info=True)
        return []
    active = []
    for run_id, heartbeat_at in rows:
        try:
            if now - datetime.fromisoformat(str(heartbeat_at)) < active_within:
                active.append(str(run_id))
        except (TypeError, ValueError):
            active.append(str(run_id))
    return active


def _install_restored(tmp: Path, dest: Path, *, sqlite: bool) -> None:
    """``tmp`` -> ``dest``; for SQLite the target's stale -wal/-shm/-journal are removed so they cannot be
    replayed onto the restored database (moved aside first and put back if the replace fails)."""
    aside: list[tuple[Path, Path]] = []
    try:
        if sqlite:
            for suffix in SQLITE_SIDE_FILES:
                side = Path(f"{dest}{suffix}")
                if side.exists():
                    moved = side.with_name(f"{side.name}.pre-restore")
                    replace_with_retry(side, moved)
                    aside.append((side, moved))
        replace_with_retry(tmp, dest)
    except PermissionError as exc:
        _put_back(aside)
        raise BackupError(f"cannot replace {dest} ({exc}); another process has it open - stop the Tick and "
                          "Dashboard scheduled tasks (and any open dashboard/CLI) and retry") from exc
    except BaseException:
        _put_back(aside)
        raise
    for _, moved in aside:
        try:
            moved.unlink()
        except OSError:
            log.warning("could not delete %s after restore; delete it by hand", moved)


def _put_back(aside: list[tuple[Path, Path]]) -> None:
    for side, moved in aside:
        try:
            moved.replace(side)
        except OSError:
            log.error("could not move %s back to %s", moved, side)


def restore_backup(archive: Path, target: Path, *, overwrite: bool = False, now: datetime | None = None,
                   active_within: timedelta = RESTORE_ACTIVE_WITHIN) -> list[Path]:
    """Extract a verified archive into ``target`` (refuses to overwrite unless asked).

    Every file is written to a temporary name and then atomically moved into place; restored SQLite
    databases must pass ``PRAGMA integrity_check`` and the target's stale ``-wal``/``-shm``/``-journal``
    files are removed. Overwriting a state database that has a run in progress (``running`` with a
    heartbeat younger than ``active_within``) is refused: stop the scheduled tasks first.
    """
    manifest = verify_backup(archive)
    target.mkdir(parents=True, exist_ok=True)
    plan: list[tuple[str, Path]] = []
    for arcname in dict(manifest["files"]):  # type: ignore[call-overload]
        dest = (target / arcname).resolve()
        if not dest.is_relative_to(target.resolve()):
            raise BackupError(f"unsafe path in archive: {arcname}")
        if dest.exists() and not overwrite:
            raise BackupError(f"{dest} exists; pass overwrite=True (--overwrite) to replace")
        plan.append((arcname, dest))
    now = now or datetime.now(UTC)
    for _, dest in plan:
        active = _runs_in_progress(dest, now, active_within)
        if active:
            raise BackupError(f"{dest} has run(s) in progress ({', '.join(active)}); stop/disable the Tick and "
                              "Dashboard scheduled tasks, wait for the run to finish, then restore")
    written = []
    with zipfile.ZipFile(archive) as zf:
        for arcname, dest in plan:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f".{dest.name}.restore.tmp")
            try:
                with zf.open(arcname) as src, tmp.open("wb") as out:
                    shutil.copyfileobj(src, out)
                    out.flush()
                    os.fsync(out.fileno())
                sqlite = _has_sqlite_header(tmp)
                if sqlite:
                    _integrity_check(tmp)
                _install_restored(tmp, dest, sqlite=sqlite)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            written.append(dest)
    return written


def run_backup(sources: Sequence[Path], dest_dir: Path, *, keep_last: int, max_age_days: int,
               home: Path | None = None, label: str = "", now: datetime | None = None,
               exclude: Sequence[Path] = (), max_archives: int | None = None) -> BackupResult:
    archive = create_backup(sources, dest_dir, home=home, now=now, label=label, exclude=exclude)
    manifest = verify_backup(archive)
    pruned = prune_backups(dest_dir, keep_last=keep_last, max_age_days=max_age_days, now=now,
                           max_archives=max_archives)
    return BackupResult(archive, len(dict(manifest["files"])), archive.stat().st_size,  # type: ignore[call-overload]
                        tuple(pruned))


def backup_sources(settings: Any) -> list[Path]:
    """What a configured backup contains: state, logs, ``paths.backup_extra`` (default: the research forward
    ledgers), the alert log and, only if ``[backup] include_env_file = true``, ``<home>/.env``."""
    sources = [settings.paths.state_dir, settings.paths.log_dir, *settings.paths.backup_extra]
    if settings.notifications.file_path.exists():
        sources.append(settings.notifications.file_path)
    env_file = settings.paths.home / ".env"
    if getattr(settings, "backup_include_env_file", False) and env_file.is_file():
        sources.append(env_file)
    return sources


def copy_to_secondary(archive: Path, dest_dir: Path, *, keep_last: int, max_age_days: int,
                      now: datetime | None = None, max_archives: int | None = None) -> tuple[Path, tuple[Path, ...]]:
    """Copy a verified archive to a second location, verify the copy, apply retention there."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    prune_stale_tmp(dest_dir)
    target = dest_dir / archive.name
    tmp = target.with_suffix(".zip.tmp")
    try:
        shutil.copy2(archive, tmp)
        verify_backup(tmp)
        replace_with_retry(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)  # never leave a partial/bad copy behind (e.g. disk full)
        raise
    pruned = prune_backups(dest_dir, keep_last=keep_last, max_age_days=max_age_days, now=now,
                           max_archives=max_archives)
    log.info("backup copied to secondary location", extra={"archive": str(target)})
    return target, tuple(pruned)


def installation_id(home: Path) -> str:
    """``<home folder name>-<8 hex of the resolved home path>``: separates checkouts sharing one secondary dir."""
    resolved = str(Path(home).resolve()).lower()
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(home).resolve().name or "home")[:40]
    return f"{name}-{hashlib.sha256(resolved.encode()).hexdigest()[:8]}"


def secondary_dir(settings: Any) -> Path | None:
    """``<secondary_dir>/<environment>/<installation id>``: retention/restore never mix installations."""
    base = getattr(settings, "backup_secondary_dir", None)
    if base is None:
        return None
    return Path(base) / settings.environment / installation_id(settings.paths.home)


def _pending_secondary(primary_dir: Path, second: Path, label: str, now: datetime,
                       max_age: timedelta) -> Path | None:
    """Newest primary archive (this label) younger than ``max_age`` whose copy is missing in ``second``."""
    for archive in list_backups(primary_dir):
        if not archive.name.startswith(f"{PREFIX}-{label}-"):
            continue
        if now - datetime.fromtimestamp(archive.stat().st_mtime, UTC) > max_age:
            return None
        return None if (second / archive.name).exists() else archive
    return None


def backup_settings(settings: Any, *, dest: Path | None = None, keep_last: int | None = None,
                    max_age_days: int | None = None, label: str = "", now: datetime | None = None,
                    secondary: bool = True, reuse_within: timedelta | None = None) -> BackupResult:
    """Back up per configuration (``[paths]``/``[backup]``) with retention; used by CLI and the backup job.

    The verified archive is also copied to :func:`secondary_dir` (verified again, same retention). If that
    copy fails, :class:`BackupError` is raised *after* the primary archive is complete.

    ``reuse_within`` (the daily job): if the newest primary archive is younger than this and only its
    secondary copy is missing (an earlier copy failed: drive unplugged), retry the copy of *that* archive
    instead of creating another primary archive on every scheduler tick.
    """
    keep = keep_last or settings.backup_keep_last
    age = max_age_days or settings.backup_max_age_days
    cap = getattr(settings, "backup_max_archives", None)
    second = secondary_dir(settings) if secondary else None
    primary_dir = dest or settings.paths.backup_dir
    label = label or settings.environment
    pending = None
    if second is not None and reuse_within is not None:
        pending = _pending_secondary(primary_dir, second, label, now or datetime.now(UTC), reuse_within)
    manifest: dict[str, object] | None = None
    if pending is not None:
        try:
            manifest = verify_backup(pending)
        except Exception:
            log.warning("archive %s awaiting its secondary copy failed verification; creating a new one", pending,
                        exc_info=True)
    if pending is not None and manifest is not None:
        result = BackupResult(pending, len(dict(manifest["files"])), pending.stat().st_size, ())  # type: ignore[call-overload]
    else:
        result = run_backup(backup_sources(settings), primary_dir, keep_last=keep, max_age_days=age,
                            home=settings.paths.home, label=label, now=now,
                            exclude=[second] if second is not None else (), max_archives=cap)
    if second is None:
        return result
    try:
        copied, pruned = copy_to_secondary(result.archive, second, keep_last=keep, max_age_days=age, now=now,
                                           max_archives=cap)
    except Exception as exc:
        raise BackupError(f"primary backup {result.archive} OK, but the copy to the secondary location {second} "
                          f"failed: {type(exc).__name__}: {exc}") from exc
    return replace(result, secondary=copied, secondary_pruned=pruned)
