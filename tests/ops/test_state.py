from __future__ import annotations

import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from trading_system.ops.state import (
    ABANDONED,
    BLOCKED,
    FAILED,
    RUNNING,
    SUCCEEDED,
    StateStore,
    run_key,
)

from .conftest import Clock

D = date(2026, 11, 6)


def acquire(store: StateStore, run_id: str, *, force: bool = False, stale: int = 60):
    return store.acquire_run(run_id=run_id, kind="daily", market="IN", session_date=D, mode="PAPER",
                             stale_after=timedelta(minutes=stale), force=force)


def test_lock_lifecycle(tmp_path: Path) -> None:
    clock = Clock(datetime(2026, 11, 6, 11, 0, tzinfo=UTC))
    store = StateStore(tmp_path / "s.sqlite", clock=clock)
    first = acquire(store, "r1")
    assert first.acquired and first.reason == "acquired"
    dup = acquire(store, "r2")
    assert not dup.acquired and dup.reason == "in_progress" and dup.existing_run_id == "r1"
    store.finish_run("r1", SUCCEEDED, summary={"orders": 3})
    again = acquire(store, "r3")
    assert not again.acquired and again.reason == "already_succeeded"
    forced = acquire(store, "r4", force=True)
    assert forced.acquired
    # Even forced runs never run concurrently with a live one.
    assert not acquire(store, "r5", force=True).acquired
    rec = store.get_run("r1")
    assert rec is not None and rec.status == SUCCEEDED and rec.summary == {"orders": 3}
    assert rec.run_key == run_key("daily", "IN", D, "PAPER") == "daily:IN:2026-11-06:PAPER"
    assert store.has_succeeded("daily", "IN", D, "PAPER")


def test_failed_runs_can_retry_and_stale_runs_are_taken_over(tmp_path: Path) -> None:
    clock = Clock(datetime(2026, 11, 6, 11, 0, tzinfo=UTC))
    store = StateStore(tmp_path / "s.sqlite", clock=clock)
    acquire(store, "r1")
    store.finish_run("r1", FAILED, error="boom")
    assert acquire(store, "r2").acquired
    clock.advance(minutes=30)
    store.heartbeat("r2")
    clock.advance(minutes=59)
    assert not acquire(store, "r3").acquired
    clock.advance(minutes=2)
    res = acquire(store, "r4")
    assert res.acquired and res.takeover_of == "r2"
    r2 = store.get_run("r2")
    assert r2 is not None and r2.status == ABANDONED and "stale" in (r2.error or "")


def test_concurrent_acquisition_only_one_wins(tmp_path: Path) -> None:
    path = tmp_path / "s.sqlite"
    StateStore(path)
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def worker(i: int) -> None:
        store = StateStore(path)
        barrier.wait()
        results.append(acquire(store, f"r{i}").acquired)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 7 + [True]


def test_finish_requires_final_status_and_timestamps_must_be_aware(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "s.sqlite")
    acquire(store, "r1")
    with pytest.raises(ValueError, match="invalid final status"):
        store.finish_run("r1", RUNNING)
    with pytest.raises(ValueError, match="timezone-aware"):
        store.record_step("r1", 0, "x", "succeeded", datetime(2026, 1, 1), None)


def test_queries_steps_events_equity_positions(tmp_path: Path) -> None:
    clock = Clock(datetime(2026, 11, 6, 11, 0, tzinfo=UTC))
    store = StateStore(tmp_path / "s.sqlite", clock=clock)
    acquire(store, "r1")
    store.record_step("r1", 0, "data_refresh", "succeeded", clock(), clock() + timedelta(seconds=2),
                      output={"rows": 5})
    store.finish_run("r1", SUCCEEDED)
    store.record_skip(run_id="s1", kind="daily", market="US", session_date=D, mode="PAPER", reason="holiday")
    assert [s["name"] for s in store.steps("r1")] == ["data_refresh"]
    assert store.steps("r1")[0]["duration_ms"] == 2000
    assert {r.run_id for r in store.recent_runs()} == {"r1", "s1"}
    assert [r.run_id for r in store.recent_runs(include_skipped=False)] == ["r1"]
    assert [r.run_id for r in store.recent_runs(market="US")] == ["s1"]
    assert store.last_successful("daily", "IN", "PAPER").run_id == "r1"  # type: ignore[union-attr]
    assert store.last_successful("daily", "US", "PAPER") is None

    store.record_event("risk", "warning", "breach", market="IN", run_id="r1", details={"x": 1})
    store.record_event("data_quality", "INFO", "ok", market="US")
    assert [e.category for e in store.events()] == ["data_quality", "risk"]
    risk = store.events(category="risk")[0]
    assert risk.severity == "WARNING" and risk.details == {"x": 1}
    assert store.events(category=("risk", "data_quality"), market="US")[0].message == "ok"

    store.record_equity("IN", "portfolio:paper", date(2026, 11, 5), 100.0)
    store.record_equity("IN", "portfolio:paper", D, 101.0)
    store.record_equity("IN", "portfolio:paper", D, 102.0)  # idempotent upsert
    store.record_equity("IN", "benchmark:NIFTYBEES", D, 280.0)
    series = store.equity_series("IN")
    assert series["portfolio:paper"] == [(date(2026, 11, 5), 100.0), (D, 102.0)]
    assert store.equity_series("US") == {}

    assert store.latest_positions("IN") == (None, [])
    store.record_positions("IN", date(2026, 11, 5), [{"symbol": "OLD", "quantity": 1}])
    store.record_positions("IN", D, [{"symbol": "B", "quantity": 2, "avg_cost": 10, "last_price": 11,
                                      "market_value": 22, "currency": "INR"}, {"symbol": "A", "quantity": 1}])
    as_of, rows = store.latest_positions("IN")
    assert as_of == D and [r["symbol"] for r in rows] == ["A", "B"] and rows[1]["market_value"] == 22.0

    flat_day = date(2026, 11, 9)
    store.record_positions("IN", flat_day, [])
    assert store.latest_positions("IN") == (flat_day, [])
    assert StateStore(store.path, read_only=True).latest_positions("IN") == (flat_day, [])

    copy = store.backup_to(tmp_path / "bk" / "copy.sqlite")
    assert StateStore(copy).get_run("r1") is not None


def test_read_only_store(tmp_path: Path) -> None:
    import sqlite3

    with pytest.raises(FileNotFoundError):
        StateStore(tmp_path / "missing.sqlite", read_only=True)
    rw = StateStore(tmp_path / "s.sqlite")
    rw.record_event("info", "INFO", "x")
    ro = StateStore(tmp_path / "s.sqlite", read_only=True)
    assert ro.events()[0].message == "x"
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        ro.record_event("info", "INFO", "y")


def test_latest_positions_reads_old_schema_read_only(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE positions (market TEXT NOT NULL, as_of TEXT NOT NULL, symbol TEXT NOT NULL, "
                     "quantity REAL NOT NULL, avg_cost REAL, last_price REAL, market_value REAL, currency TEXT, "
                     "PRIMARY KEY (market, as_of, symbol))")
        conn.executemany("INSERT INTO positions(market, as_of, symbol, quantity) VALUES (?, ?, ?, ?)",
                         [("IN", "2026-11-05", "OLD", 1), ("IN", "2026-11-06", "B", 2), ("IN", "2026-11-06", "A", 1)])
    conn.close()

    as_of, rows = StateStore(path, read_only=True).latest_positions("IN")
    assert as_of == D and [r["symbol"] for r in rows] == ["A", "B"]


def test_latest_positions_does_not_swallow_operational_errors(tmp_path: Path, monkeypatch) -> None:
    import sqlite3
    from contextlib import contextmanager

    store = StateStore(tmp_path / "s.sqlite")
    store.record_positions("IN", D, [{"symbol": "A", "quantity": 1}])
    real_connect = store._connect

    class LockedConn:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def execute(self, sql: str, *args):
            if "position_snapshots WHERE market" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self._conn.execute(sql, *args)

    @contextmanager
    def locked_connect():
        with real_connect() as conn:
            yield LockedConn(conn)

    monkeypatch.setattr(store, "_connect", locked_connect)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        store.latest_positions("IN")


def test_streamlit_app_imports_without_streamlit() -> None:
    import importlib

    mod = importlib.import_module("trading_system.ops.streamlit_app")
    assert callable(mod.render)


def test_succeeded_runs_filters_status_and_orders_by_session_date(tmp_path: Path) -> None:
    clock = Clock(datetime(2026, 11, 30, 14, 0, tzinfo=UTC))
    store = StateStore(tmp_path / "s.sqlite", clock=clock)

    # Succeeded changeover rebalance on 2026-11-30.
    assert store.acquire_run(
        run_id="ok-nov30", kind="daily", market="IN", session_date=date(2026, 11, 30), mode="PAPER",
        stale_after=timedelta(minutes=60)).acquired
    store.finish_run("ok-nov30", SUCCEEDED, summary={"sleeve_targets": {"in_low_vol": ["ITC"]}})

    # >200 blocked/failed retries must not evict succeeded runs.
    for i in range(250):
        clock.advance(minutes=30)
        rid = f"blk-{i}"
        assert store.acquire_run(
            run_id=rid, kind="daily", market="IN", session_date=date(2026, 12, 1), mode="PAPER",
            stale_after=timedelta(minutes=60)).acquired
        store.finish_run(rid, BLOCKED if i % 2 == 0 else FAILED, error="data_pending")

    # A later wall-clock --force replay of an older session (2026-11-23) must NOT shadow 2026-11-30.
    clock.advance(minutes=30)
    assert store.acquire_run(
        run_id="ok-nov23-replay", kind="daily", market="IN", session_date=date(2026, 11, 23), mode="PAPER",
        stale_after=timedelta(minutes=60), force=True).acquired
    store.finish_run("ok-nov23-replay", SUCCEEDED, summary={"sleeve_targets": {"in_momentum": ["RELIANCE"]}})

    runs = store.succeeded_runs("daily", "IN", "PAPER")
    assert [r.run_id for r in runs] == ["ok-nov30", "ok-nov23-replay"]
    assert [r.run_id for r in store.succeeded_runs("daily", "IN", "PAPER", before=date(2026, 11, 30))] == [
        "ok-nov23-replay"]
    assert [r.run_id for r in store.succeeded_runs("daily", "IN", "PAPER", limit=1)] == ["ok-nov30"]
