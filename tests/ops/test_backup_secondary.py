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
    for ledger in ("india-forward", "us-forward"):
        d = home / "honest-test" / ledger
        (d / "reports").mkdir(parents=True)
        (d / "ledger.csv").write_text("date,equity\n2026-11-06,1000000\n", encoding="utf-8")
        (d / "reports" / "summary.md").write_text("# ok\n", encoding="utf-8")
        (d / "__pycache__").mkdir()
        (d / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0")
    (home / "honest-test" / ".us-forward-cache").mkdir()
    (home / "honest-test" / ".us-forward-cache" / "bars.parquet").write_bytes(b"cache")
    (home / ".env").write_text("TS_SEC_CONTACT=Jane Doe jane@example.com\n", encoding="utf-8")
    return home


def _settings(home: Path, secondary: Path | str, **extra: str):  # type: ignore[no-untyped-def]
    return load_settings("paper", environ=base_env(home, TS__BACKUP__SECONDARY_DIR=str(secondary), **extra))


def test_backup_is_copied_verified_to_the_secondary_location_and_restores(tmp_path: Path) -> None:
    home = _home(tmp_path)
    second = tmp_path / "other-drive" / "TradingSystemBackups"
    settings = _settings(home, second)
    assert settings.backup_secondary_dir == second
    assert secondary_dir(settings) == second / "paper"

    res = backup_settings(settings, now=NOW)
    assert res.secondary == second / "paper" / res.archive.name
    assert res.secondary.read_bytes() == res.archive.read_bytes()
    manifest = verify_backup(res.secondary)
    files = set(manifest["files"])  # type: ignore[arg-type]
    assert {"var/paper/state/markets/IN/oms.sqlite", "var/paper/state/markets/IN/oms_audit.jsonl",
            "var/paper/logs/trading-system.jsonl", "honest-test/india-forward/ledger.csv",
            "honest-test/us-forward/reports/summary.md", ".env"} <= files
    assert not [f for f in files if "cache" in f.lower() or f.endswith(".pyc")], files

    target = tmp_path / "restore"
    written = restore_backup(res.secondary, target)
    assert len(written) == len(files)
    restored = sqlite3.connect(target / "var/paper/state/markets/IN/oms.sqlite")
    assert restored.execute("SELECT id FROM runs").fetchall() == [("daily-IN-1",)]
    restored.close()
    for rel in ("honest-test/us-forward/ledger.csv", ".env", "var/paper/state/markets/IN/oms_audit.jsonl"):
        assert hashlib.sha256((target / rel).read_bytes()).digest() == \
            hashlib.sha256((home / rel).read_bytes()).digest()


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
    assert len(list_backups(second / "paper")) == 2  # keep_last=2, older than 1 day pruned
    assert len(list_backups(settings.paths.backup_dir)) == 2

    off = _settings(home, "")
    assert off.backup_secondary_dir is None and secondary_dir(off) is None
    assert backup_settings(off, now=datetime.now(UTC) + timedelta(minutes=1)).secondary is None


def test_env_file_can_be_excluded_and_is_optional(tmp_path: Path) -> None:
    home = _home(tmp_path)
    settings = _settings(home, tmp_path / "s", TS__BACKUP__INCLUDE_ENV_FILE="false")
    assert home / ".env" not in backup_sources(settings)
    (home / ".env").unlink()
    assert home / ".env" not in backup_sources(_settings(home, tmp_path / "s"))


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
    assert list((tmp_path / "second" / "paper").glob("*")) == []  # no partial/bad copy left behind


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
    assert data["secondary"] and Path(data["secondary"]).parent == second / "paper"
    buf = io.StringIO()
    assert main(["backup", "--label", "nosec", "--no-secondary"], stdout=buf, environ=env) == 0
    assert json.loads(buf.getvalue().strip().splitlines()[-1])["secondary"] is None


def test_default_secondary_is_in_the_user_profile_outside_the_repo(tmp_path: Path) -> None:
    settings = load_settings("paper", environ=base_env(tmp_path))
    assert settings.backup_secondary_dir == Path.home() / "TradingSystemBackups"
    assert not settings.backup_secondary_dir.is_relative_to(tmp_path)
    assert [p.as_posix().split("/")[-2:] for p in settings.paths.backup_extra] == [
        ["honest-test", "india-forward"], ["honest-test", "us-forward"]]


def test_missing_home_directory_disables_the_copy_instead_of_failing(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(var, raising=False)
    settings = load_settings("paper", environ=base_env(tmp_path))  # e.g. a bare service shell
    assert settings.backup_secondary_dir is None
