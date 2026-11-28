"""Second local backup location: verified copy, retention, contents (ledgers, .env, no caches) and restore."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trading_system.app.jobs import health
from trading_system.ops.backup import (
    BackupError,
    backup_settings,
    backup_sources,
    installation_id,
    list_backups,
    restore_backup,
    secondary_dir,
    verify_backup,
)
from trading_system.ops.cli import main
from trading_system.ops.config import load_settings
from trading_system.ops.maintenance import JobContext
from trading_system.ops.notify import AlertManager, MemoryNotifier

from .conftest import base_env

NOW = datetime(2026, 11, 9, 7, 0, tzinfo=UTC)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "repo"
    state = home / "var" / "paper" / "state"
    (state / "markets" / "IN").mkdir(parents=True)
    con = sqlite3.connect(state / "markets" / "IN" / "oms.sqlite")
    con.execute("CREATE TABLE runs (id TEXT)")
    con.execute("INSERT INTO runs VALUES ('daily-IN-1')")
    con.commit()
    con.close()
    (state / "markets" / "IN" / "oms_audit.jsonl").write_text('{"event": "x"}\n', encoding="utf-8")
    (state / "reference" / "http_cache").mkdir(parents=True)
    (state / "reference" / "http_cache" / "page.html").write_text("cached", encoding="utf-8")
    (home / "var" / "paper" / "logs").mkdir(parents=True)
    (home / "var" / "paper" / "logs" / "trading-system.jsonl").write_text("{}\n", encoding="utf-8")
    research = tmp_path / "trading-research" / "honest-test"  # the research repo next to the checkout
    for ledger in ("india-forward", "india-forward-lv", "us-forward"):
        d = research / ledger
        (d / "reports").mkdir(parents=True)
        (d / "ledger.csv").write_text("date,equity\n2026-11-06,1000000\n", encoding="utf-8")
        (d / "reports" / "summary.md").write_text("# ok\n", encoding="utf-8")
        (d / "__pycache__").mkdir()
        (d / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0")
    (research / "india-forward-lv" / "daily.lock").write_text("pid 1\n", encoding="utf-8")  # runner lock
    (research / ".us-forward-cache").mkdir()
    (research / ".us-forward-cache" / "bars.parquet").write_bytes(b"cache")
    (home / ".env").write_text("TS_SEC_CONTACT=Jane Doe jane@example.com\n", encoding="utf-8")
    return home


def _settings(home: Path, secondary: Path | str, **extra: str):  # type: ignore[no-untyped-def]
    return load_settings("paper", environ=base_env(home, TS__BACKUP__SECONDARY_DIR=str(secondary), **extra))


def test_backup_is_copied_verified_to_the_secondary_location_and_restores(tmp_path: Path) -> None:
    home = _home(tmp_path)
    second = tmp_path / "other-drive" / "TradingSystemBackups"
    settings = _settings(home, second)
    assert settings.backup_secondary_dir == second
    assert secondary_dir(settings) == second / "paper" / installation_id(home)
    assert installation_id(home).startswith("repo-")

    res = backup_settings(settings, now=NOW)
    assert res.secondary == second / "paper" / installation_id(home) / res.archive.name
    assert res.secondary.read_bytes() == res.archive.read_bytes()
    manifest = verify_backup(res.secondary)
    files = set(manifest["files"])  # type: ignore[arg-type]
    assert {"var/paper/state/markets/IN/oms.sqlite", "var/paper/state/markets/IN/oms_audit.jsonl",
            "var/paper/logs/trading-system.jsonl", "india-forward/ledger.csv",
            "us-forward/reports/summary.md", "india-forward-lv/ledger.csv",
            "india-forward-lv/reports/summary.md"} <= files  # research ledgers outside home: rooted at the folder name
    assert not [f for f in files if f.endswith(".lock")], files
    assert ".env" not in files  # secrets are never archived by default
    assert not [f for f in files if "cache" in f.lower() or f.endswith(".pyc")], files

    target = tmp_path / "restore"
    written = restore_backup(res.secondary, target)
    assert len(written) == len(files)
    restored = sqlite3.connect(target / "var/paper/state/markets/IN/oms.sqlite")
    assert restored.execute("SELECT id FROM runs").fetchall() == [("daily-IN-1",)]
    restored.close()
    research = tmp_path / "trading-research" / "honest-test"
    audit = "var/paper/state/markets/IN/oms_audit.jsonl"
    for rel, original in (("us-forward/ledger.csv", research / "us-forward" / "ledger.csv"), (audit, home / audit)):
        assert hashlib.sha256((target / rel).read_bytes()).digest() == hashlib.sha256(original.read_bytes()).digest()


def test_secondary_retention_and_disable(tmp_path: Path) -> None:
    home = _home(tmp_path)
    second = tmp_path / "second"
    settings = _settings(home, second, TS__BACKUP__KEEP_LAST="2", TS__BACKUP__MAX_AGE_DAYS="1")
    base = datetime.now(UTC) - timedelta(days=3)
    for day in range(4):
        when = base + timedelta(days=day)
        res = backup_settings(settings, now=when)
        ts = when.timestamp()
        os.utime(res.archive, (ts, ts))
        os.utime(res.secondary, (ts, ts))  # type: ignore[arg-type]
    assert len(list_backups(secondary_dir(settings))) == 2  # type: ignore[arg-type]  # keep_last=2, >1 day pruned
    assert len(list_backups(settings.paths.backup_dir)) == 2

    off = _settings(home, "")
    assert off.backup_secondary_dir is None and secondary_dir(off) is None
    assert backup_settings(off, now=datetime.now(UTC) + timedelta(minutes=1)).secondary is None


def test_archive_count_is_hard_capped_in_both_locations(tmp_path: Path) -> None:
    home = _home(tmp_path)
    settings = _settings(home, tmp_path / "second", TS__BACKUP__MAX_ARCHIVES="3")
    assert settings.backup_max_archives == 3 and settings.backup_keep_last == 14
    base = datetime.now(UTC) - timedelta(hours=5)
    for i in range(5):  # all young and within keep_last: only the cap prunes them
        when = base + timedelta(hours=i)
        res = backup_settings(settings, now=when)
        ts = when.timestamp()
        os.utime(res.archive, (ts, ts))
        os.utime(res.secondary, (ts, ts))  # type: ignore[arg-type]
    for where in (settings.paths.backup_dir, secondary_dir(settings)):
        kept = list_backups(where)  # type: ignore[arg-type]
        assert len(kept) == 3 and kept[0].name == res.archive.name
    assert load_settings("paper", environ=base_env(home)).backup_max_archives == 30


def test_env_file_is_excluded_by_default_and_optional(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert home / ".env" not in backup_sources(_settings(home, tmp_path / "s"))
    assert home / ".env" in backup_sources(_settings(home, tmp_path / "s", TS__BACKUP__INCLUDE_ENV_FILE="true"))
    (home / ".env").unlink()
    assert home / ".env" not in backup_sources(_settings(home, tmp_path / "s", TS__BACKUP__INCLUDE_ENV_FILE="true"))


def test_secondary_inside_a_backed_up_folder_is_not_backed_up_recursively(tmp_path: Path) -> None:
    home = _home(tmp_path)
    settings = _settings(home, home / "var" / "paper" / "state" / "second")
    first = backup_settings(settings, now=NOW)
    second = backup_settings(settings, now=NOW + timedelta(hours=1))
    assert not [f for f in verify_backup(second.archive)["files"] if f.endswith(".zip")]  # type: ignore[attr-defined]
    assert first.secondary is not None and second.secondary is not None


def test_secondary_failure_raises_after_primary_completed(tmp_path: Path) -> None:
    home = _home(tmp_path)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way", encoding="utf-8")
    settings = _settings(home, blocker)
    with pytest.raises(BackupError, match=r"primary backup .* OK, but the copy to the secondary"):
        backup_settings(settings, now=NOW)
    assert len(list_backups(settings.paths.backup_dir)) == 1  # primary archive is complete and verified


def test_corrupt_copy_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path)
    settings = _settings(home, tmp_path / "second")
    import trading_system.ops.backup as bk

    def broken_copy(src: Path, dst: Path) -> None:
        with zipfile.ZipFile(dst, "w") as zf:
            zf.writestr("MANIFEST.json", json.dumps({"files": {"a": "0" * 64}}))
            zf.writestr("a", b"tampered")

    monkeypatch.setattr(bk.shutil, "copy2", broken_copy)
    with pytest.raises(BackupError, match="checksum mismatch"):
        backup_settings(settings, now=NOW)
    assert list(secondary_dir(settings).glob("*")) == []  # type: ignore[union-attr]  # no partial/bad copy


def test_backup_job_and_cli_report_the_secondary_copy(tmp_path: Path) -> None:
    home = _home(tmp_path)
    second = tmp_path / "second"
    env = base_env(home, TS__BACKUP__SECONDARY_DIR=str(second))
    settings = load_settings("paper", environ=env)
    alerts = AlertManager(MemoryNotifier(), environment="paper")
    out = health.run_backup_job(JobContext(settings, alerts, NOW, settings.paths.state_dir))
    assert out["secondary"] and Path(str(out["secondary"])).is_file()

    buf = io.StringIO()
    assert main(["backup", "--label", "manual"], stdout=buf, environ=env) == 0
    data = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert data["secondary"] and Path(data["secondary"]).parent == second / "paper" / installation_id(home)
    buf = io.StringIO()
    assert main(["backup", "--label", "nosec", "--no-secondary"], stdout=buf, environ=env) == 0
    assert json.loads(buf.getvalue().strip().splitlines()[-1])["secondary"] is None


def test_default_secondary_is_in_the_user_profile_outside_the_repo(tmp_path: Path) -> None:
    settings = load_settings("paper", environ=base_env(tmp_path))
    assert settings.backup_secondary_dir == Path.home() / "TradingSystemBackups"
    assert not settings.backup_secondary_dir.is_relative_to(tmp_path)
    research = (tmp_path / ".." / "trading-research" / "honest-test").resolve()  # sibling research repository
    assert settings.paths.research_dir.resolve() == research
    assert [p.resolve() for p in settings.paths.backup_extra] == [
        research / "india-forward", research / "india-forward-v4", research / "india-forward-lv",
        research / "us-forward"]


def test_research_dir_is_configurable_and_used_by_the_dashboard(tmp_path: Path) -> None:
    from trading_system.ui.production import UiConfig

    elsewhere = tmp_path / "research" / "honest-test"
    settings = load_settings("paper", environ=base_env(tmp_path, TS__PATHS__RESEARCH_DIR=str(elsewhere)))
    assert settings.paths.research_dir == elsewhere
    assert UiConfig.from_settings(settings).research_dir == elsewhere.resolve()
    assert UiConfig.from_settings(settings, research_dir=tmp_path / "cli").research_dir == (tmp_path / "cli").resolve()


def test_missing_home_directory_disables_the_copy_instead_of_failing(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(var, raising=False)
    # Path.expanduser() is used in _rel() to expand ~ in the backup path;
    # on Linux CI it falls back to /etc/passwd instead of throwing.
    # Patch expanduser to only throw when the path contains "~" (i.e., the backup path),
    # not when expanding the main TS_HOME which is a real path.
    orig_expanduser = Path.expanduser
    def patched_expanduser(self):
        if "~" in str(self):
            raise RuntimeError("no home")
        return orig_expanduser(self)
    monkeypatch.setattr(Path, "expanduser", patched_expanduser)
    settings = load_settings("paper", environ=base_env(tmp_path))  # e.g. a bare service shell
    assert settings.backup_secondary_dir is None


def test_failed_copy_is_retried_with_the_same_archive_not_a_new_one_every_tick(tmp_path: Path) -> None:
    """Review finding: an unplugged second drive must not add a full primary archive every 15 minutes."""
    from trading_system.ops.maintenance import MaintenanceJob, run_due_jobs

    home = _home(tmp_path)
    drive = tmp_path / "usb"
    drive.write_text("not mounted", encoding="utf-8")  # the configured folder is unusable
    settings = _settings(home, drive / "TradingSystemBackups")
    alerts = AlertManager(MemoryNotifier(), environment="paper")
    jobs = {"backup": MaintenanceJob("backup", timedelta(days=1), health.run_backup_job)}
    start = datetime.now(UTC)
    for tick in range(4):  # four scheduler ticks, 15 minutes apart, drive still missing
        ctx = JobContext(settings, alerts, start + timedelta(minutes=15 * tick), settings.paths.state_dir)
        assert run_due_jobs(ctx, jobs)["backup"]["ok"] is False
    assert len(list_backups(settings.paths.backup_dir)) == 1
    drive.unlink()  # drive plugged in again
    ctx = JobContext(settings, alerts, start + timedelta(hours=1, minutes=1), settings.paths.state_dir)
    out = run_due_jobs(ctx, jobs)["backup"]
    assert out["ok"] is True and Path(str(out["secondary"])).is_file()
    assert len(list_backups(settings.paths.backup_dir)) == 1  # the pending archive was copied, not a new one
    assert list(Path(str(out["secondary"])).parent.glob("*.tmp")) == []


def test_partial_copy_is_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path)
    settings = _settings(home, tmp_path / "second")
    import trading_system.ops.backup as bk

    def disk_full(src: Path, dst: Path) -> None:
        Path(dst).write_bytes(b"PK partial")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bk.shutil, "copy2", disk_full)
    with pytest.raises(BackupError, match="No space left"):
        backup_settings(settings, now=NOW)
    assert list(secondary_dir(settings).glob("*")) == []  # type: ignore[union-attr]


def test_installations_sharing_a_secondary_folder_are_kept_apart(tmp_path: Path) -> None:
    """Review finding: a dev checkout must not mix with (or prune) production archives."""
    shared = tmp_path / "TradingSystemBackups"
    prod = _home(tmp_path / "prod")
    dev = _home(tmp_path / "dev")
    p = backup_settings(_settings(prod, shared, TS__BACKUP__KEEP_LAST="1", TS__BACKUP__MAX_AGE_DAYS="1"), now=NOW)
    for i in range(3):
        backup_settings(_settings(dev, shared, TS__BACKUP__KEEP_LAST="1", TS__BACKUP__MAX_AGE_DAYS="1"),
                        now=NOW + timedelta(minutes=i + 1))
    assert p.secondary is not None and p.secondary.exists()  # untouched by the dev checkout's retention
    assert p.secondary.parent != secondary_dir(_settings(dev, shared))
    assert installation_id(prod) != installation_id(dev)

# --------------------------------------------------------------------------- production-readiness fixes


def _simple_tree(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    con = sqlite3.connect(src / "ops.sqlite")
    con.execute("CREATE TABLE runs (run_id TEXT, status TEXT, heartbeat_at TEXT)")
    con.execute("INSERT INTO runs VALUES ('r-old', 'succeeded', ?)", (NOW.isoformat(),))
    con.commit()
    con.close()
    (src / "log.jsonl").write_bytes(b'{"n": 1}\n')
    return src


def test_failed_backup_leaves_no_tmp_archive_and_stale_tmp_is_pruned(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_system.ops import backup as backup_mod

    src, dest = _simple_tree(tmp_path), tmp_path / "backups"
    dest.mkdir()
    stale = dest / "trading-backup-paper-20200101T000000Z.zip.tmp"
    stale.write_bytes(b"partial")
    os.utime(stale, (0, 0))
    fresh = dest / "trading-backup-paper-20990101T000000Z.zip.tmp"  # e.g. a concurrent copy in progress
    fresh.write_bytes(b"partial")

    def boom(_: Path) -> dict[str, object]:
        raise BackupError("disk full")

    monkeypatch.setattr(backup_mod, "verify_backup", boom)
    for _ in range(2):
        with pytest.raises(BackupError):
            backup_mod.create_backup([src], dest, label="paper", now=NOW)
    assert sorted(p.name for p in dest.iterdir()) == [fresh.name]  # stale pruned, failed attempts removed
    assert list_backups(dest) == []


def test_live_appended_file_does_not_break_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bytes hashed are the bytes archived even if the file grows while being backed up."""
    import shutil

    from trading_system.ops import backup as backup_mod

    src, dest = _simple_tree(tmp_path), tmp_path / "backups"
    log_file = src / "log.jsonl"
    real_copyfile = shutil.copyfile

    def copy_then_append(a: Path, b: Path) -> object:
        out = real_copyfile(a, b)
        if Path(a) == log_file:
            with log_file.open("ab") as fh:
                fh.write(b'{"n": 2}\n')
        return out

    monkeypatch.setattr(backup_mod.shutil, "copyfile", copy_then_append)
    archive = backup_mod.create_backup([src], dest, label="paper", now=NOW)
    assert verify_backup(archive)["files"]
    with zipfile.ZipFile(archive) as zf:
        assert zf.read("src/log.jsonl") == b'{"n": 1}\n'


def test_restore_replaces_stale_wal_and_checks_integrity(tmp_path: Path) -> None:
    from trading_system.ops.backup import create_backup

    src = _simple_tree(tmp_path)
    archive = create_backup([src], tmp_path / "backups", label="paper", now=NOW)
    target = tmp_path / "live"
    (target / "src").mkdir(parents=True)
    db = target / "src" / "ops.sqlite"
    db.write_bytes((src / "ops.sqlite").read_bytes())
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{db}{suffix}").write_bytes(b"stale side file")
    written = restore_backup(archive, target, overwrite=True, now=NOW)
    assert db in written
    assert not any(Path(f"{db}{s}").exists() for s in ("-wal", "-shm", "-journal"))
    assert not list(target.rglob("*.pre-restore")) and not list(target.rglob("*.restore.tmp"))
    con = sqlite3.connect(db)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    con.close()


def test_restore_rejects_corrupt_database_and_keeps_target(tmp_path: Path) -> None:
    from trading_system.ops.backup import create_backup

    src = _simple_tree(tmp_path)
    (src / "ops.sqlite").write_bytes(b"SQLite format 3\x00" + b"\xff" * 2000)  # header ok, pages garbage
    (src / "ops.sqlite").rename(src / "ops.bin")  # not snapshotted via the SQLite API, archived as-is
    archive = create_backup([src], tmp_path / "backups", label="paper", now=NOW)
    target = tmp_path / "live"
    (target / "src").mkdir(parents=True)
    (target / "src" / "ops.bin").write_bytes(b"current")
    with pytest.raises(BackupError, match=r"ops\.bin"):
        restore_backup(archive, target, overwrite=True, now=NOW)
    assert (target / "src" / "ops.bin").read_bytes() == b"current"
    assert not list(target.rglob("*.restore.tmp"))


def test_restore_refuses_to_overwrite_state_with_a_run_in_progress(tmp_path: Path) -> None:
    from trading_system.ops.backup import create_backup

    src = _simple_tree(tmp_path)
    archive = create_backup([src], tmp_path / "backups", label="paper", now=NOW)
    target = tmp_path / "live"
    (target / "src").mkdir(parents=True)
    db = target / "src" / "ops.sqlite"
    db.write_bytes((src / "ops.sqlite").read_bytes())
    con = sqlite3.connect(db)
    con.execute("INSERT INTO runs VALUES ('r-live', 'running', ?)", ((NOW - timedelta(minutes=5)).isoformat(),))
    con.commit()
    con.close()
    with pytest.raises(BackupError, match=r"r-live.*stop/disable the Tick"):
        restore_backup(archive, target, overwrite=True, now=NOW)
    # a dead run (heartbeat long stale) does not block the restore
    assert restore_backup(archive, target, overwrite=True, now=NOW + timedelta(hours=3))


def test_corrupt_pending_archive_does_not_block_the_secondary_copy(tmp_path: Path) -> None:
    home = _home(tmp_path)
    settings = _settings(home, tmp_path / "second")
    primary = settings.paths.backup_dir
    primary.mkdir(parents=True)
    bad = primary / f"trading-backup-paper-{NOW - timedelta(hours=1):%Y%m%dT%H%M%SZ}.zip"
    bad.write_bytes(b"PK not a zip")
    result = backup_settings(settings, now=NOW, reuse_within=timedelta(hours=24))
    assert result.archive != bad and result.secondary is not None and result.secondary.is_file()
