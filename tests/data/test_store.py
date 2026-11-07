"""Offline tests for the SQLite ``BarStore``."""

from __future__ import annotations

import threading
import zlib
from datetime import date

import numpy as np
import pandas as pd
import pytest

from data_testkit import make_bars, utc
from trading_system.core.models import Market
from trading_system.data.calendars import NSECalendar, USCalendar
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.frames import BAR_COLUMNS, BASIS_TOTAL_RETURN, frame_sha256
from trading_system.data.store import BarStore, Coverage, MemoryDocumentCache

NSE = NSECalendar.bundled()
FETCHED = utc(2026, 11, 7, 10)
URL = "https://example.test/RELIANCE"


def bars(start: date = date(2026, 10, 1), end: date = date(2026, 11, 6)) -> pd.DataFrame:
    dates = NSE.sessions(start, end)
    return make_bars(dates, [100.0 + i for i in range(len(dates))], volume=[1000.0 + i for i in range(len(dates))])


def write(store: BarStore, frame: pd.DataFrame, *, symbol: str = "RELIANCE", source: str = "yahoo",
          market: Market = Market.IN, **kwargs):
    kwargs.setdefault("url", URL)
    kwargs.setdefault("fetched_at", FETCHED)
    kwargs.setdefault("basis", BASIS_TOTAL_RETURN)
    return store.write_bars(market, symbol, source, frame, **kwargs)


@pytest.fixture(params=["memory", "file"])
def store(request, tmp_path):
    path = ":memory:" if request.param == "memory" else tmp_path / "sub" / "bars.sqlite"
    s = BarStore(path)
    yield s
    s.close()


# ------------------------------------------------------------------- bars


def test_write_then_read_round_trip(store):
    frame = bars()
    result = write(store, frame)
    assert (result.inserted, result.updated, result.unchanged) == (len(frame), 0, 0)
    assert result.changed and result.fetch_id >= 1 and result.sha256 == frame_sha256(frame)
    out = store.read_bars(Market.IN, "RELIANCE", "yahoo")
    pd.testing.assert_frame_equal(out, frame, check_freq=False, check_index_type=False)
    assert list(out.columns) == list(BAR_COLUMNS) and out.index.name == "date"


def test_rewrite_identical_frame_is_idempotent(store):
    frame = bars()
    write(store, frame)
    again = write(store, frame.copy())
    assert (again.inserted, again.updated, again.unchanged) == (0, 0, len(frame))
    assert not again.changed and again.revisions == {}
    pd.testing.assert_frame_equal(store.read_bars(Market.IN, "RELIANCE", "yahoo"), frame, check_freq=False,
                                  check_index_type=False)
    assert store.revisions(Market.IN, "RELIANCE") == []


def test_changed_close_updates_and_records_revision(store):
    frame = bars()
    write(store, frame)
    changed = frame.copy()
    stamp = pd.Timestamp("2026-10-15")
    changed.loc[stamp, "close"] = changed.loc[stamp, "close"] * 1.01
    result = write(store, changed)
    assert (result.inserted, result.updated, result.unchanged) == (0, 1, len(frame) - 1)
    assert result.revisions["close"]["rows"] == 1
    rows = store.revisions(Market.IN, "RELIANCE", "yahoo")
    assert len(rows) == 1
    row = rows[0]
    assert row["field"] == "close" and row["rows"] == 1 and row["fetch_id"] == result.fetch_id
    assert row["first_date"] == row["last_date"] == "2026-10-15"
    assert row["max_rel_change"] == pytest.approx(0.01)
    assert store.read_bars(Market.IN, "RELIANCE", "yahoo").loc[stamp, "close"] == pytest.approx(
        frame.loc[stamp, "close"] * 1.01)


def test_revision_summary_spans_many_rows(store):
    frame = bars()
    write(store, frame)
    revised = frame.copy()
    revised["adj_close"] *= 0.98
    result = write(store, revised)
    assert result.updated == len(frame)
    summary = {row["field"]: row for row in store.revisions(Market.IN, "RELIANCE")}
    assert set(summary) == {"adj_close"}
    assert summary["adj_close"]["rows"] == len(frame)
    assert summary["adj_close"]["first_date"] == "2026-10-01"
    assert summary["adj_close"]["last_date"] == "2026-11-06"
    assert summary["adj_close"]["max_rel_change"] == pytest.approx(0.02)


def test_partial_overlap_inserts_only_new_rows(store):
    write(store, bars(end=date(2026, 10, 30)))
    result = write(store, bars())
    new = len(NSE.sessions(date(2026, 10, 31), date(2026, 11, 6)))
    assert (result.inserted, result.updated) == (new, 0)
    assert result.unchanged == len(bars()) - new


def test_nan_stored_as_null_and_read_back_as_nan(store):
    frame = bars()
    stamp = pd.Timestamp("2026-10-15")
    frame.loc[stamp, "volume"] = np.nan
    write(store, frame)
    raw = store._conn.execute("SELECT volume FROM bars WHERE date='2026-10-15'").fetchone()
    assert raw["volume"] is None
    out = store.read_bars(Market.IN, "RELIANCE", "yahoo")
    assert np.isnan(out.loc[stamp, "volume"])
    again = write(store, frame)
    assert (again.inserted, again.updated) == (0, 0)  # NULL == NaN for idempotency


def test_nan_to_value_counts_as_update(store):
    frame = bars()
    stamp = pd.Timestamp("2026-10-15")
    holed = frame.copy()
    holed.loc[stamp, "volume"] = np.nan
    write(store, holed)
    result = write(store, frame)
    assert result.updated == 1
    assert result.revisions["volume"]["rows"] == 1


def test_read_bars_date_filtering(store):
    write(store, bars())
    out = store.read_bars(Market.IN, "RELIANCE", "yahoo", date(2026, 10, 10), date(2026, 10, 20))
    assert out.index[0] == pd.Timestamp("2026-10-12") and out.index[-1] == pd.Timestamp("2026-10-19")
    assert pd.Timestamp("2026-10-20") not in out.index  # Dussehra holiday
    only_start = store.read_bars(Market.IN, "RELIANCE", "yahoo", start=date(2026, 11, 5))
    assert list(only_start.index.strftime("%Y-%m-%d")) == ["2026-11-05", "2026-11-06"]
    only_end = store.read_bars(Market.IN, "RELIANCE", "yahoo", end=date(2026, 10, 1))
    assert len(only_end) == 1


def test_empty_read_has_contract_columns(store):
    out = store.read_bars(Market.IN, "NOPE", "yahoo")
    assert out.empty and list(out.columns) == list(BAR_COLUMNS)
    assert isinstance(out.index, pd.DatetimeIndex) and out.index.name == "date"
    assert "provenance" not in out.attrs
    write(store, bars())
    window = store.read_bars(Market.IN, "RELIANCE", "yahoo", date(2027, 1, 1), date(2027, 2, 1))
    assert window.empty and list(window.columns) == list(BAR_COLUMNS)


def test_read_provenance_attrs(store):
    write(store, bars(), url="https://first")
    write(store, bars(), url="https://second", fetched_at=utc(2026, 11, 8, 1))
    out = store.read_bars(Market.IN, "RELIANCE", "yahoo", date(2026, 10, 5), date(2026, 10, 9))
    prov = out.attrs["provenance"]
    assert prov["source"] == "yahoo"
    assert prov["url"] == "https://second"
    assert prov["basis"] == BASIS_TOTAL_RETURN
    assert prov["fetched_at"] == utc(2026, 11, 8, 1).isoformat()
    assert prov["sha256"] == frame_sha256(out)
    assert prov["extra"]["latest_fetch_id"] == store.fetch_log(Market.IN, "RELIANCE")[-1]["fetch_id"]
    assert out.attrs["symbol"] == "RELIANCE" and out.attrs["market"] == "IN"


def test_fetch_log_rows(store):
    frame = bars()
    write(store, frame, meta={"reason": "initial"})
    write(store, frame)
    log = store.fetch_log(Market.IN, "RELIANCE", "yahoo")
    assert len(log) == 2
    first, second = log
    assert first["rows"] == len(frame) and first["inserted"] == len(frame) and first["updated"] == 0
    assert second["inserted"] == 0 and second["updated"] == 0
    assert first["start"] == "2026-10-01" and first["end"] == "2026-11-06"
    assert first["sha256"] == frame_sha256(frame) and first["url"] == URL
    assert first["fetched_at"] == FETCHED.isoformat()
    assert '"reason": "initial"' in first["meta_json"]
    assert store.fetch_log(Market.IN, "RELIANCE", "nasdaq") == []


def test_write_empty_frame_logs_fetch(store):
    result = write(store, make_bars([], []))
    assert (result.inserted, result.updated, result.unchanged) == (0, 0, 0)
    assert store.fetch_log(Market.IN, "RELIANCE")[0]["rows"] == 0


def test_keys_are_isolated_by_market_symbol_source(store):
    write(store, bars())
    write(store, bars(), source="nse_bhavcopy")
    write(store, bars(), symbol="TCS")
    us_dates = USCalendar().sessions(date(2026, 10, 1), date(2026, 10, 9))
    write(store, make_bars(us_dates, [50.0] * len(us_dates)), market=Market.US, symbol="SPY", source="nasdaq")
    assert store.symbols(Market.IN) == ["RELIANCE", "TCS"]
    assert store.symbols(Market.IN, "nse_bhavcopy") == ["RELIANCE"]
    assert store.symbols(Market.US) == ["SPY"]
    assert store.sources(Market.IN, "RELIANCE") == ["nse_bhavcopy", "yahoo"]
    assert store.last_date(Market.IN, "RELIANCE", "yahoo") == date(2026, 11, 6)
    assert store.last_date(Market.US, "SPY", "nasdaq") == date(2026, 10, 9)
    assert store.last_date(Market.US, "RELIANCE", "yahoo") is None
    assert store.read_bars(Market.US, "SPY", "nasdaq")["close"].eq(50.0).all()


# --------------------------------------------------------------- coverage


def test_coverage_get_set_upsert(store):
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") is None
    store.set_coverage(Market.IN, "RELIANCE", "yahoo", date(2026, 1, 1), date(2026, 6, 30))
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 1, 1), date(2026, 6, 30))
    store.set_coverage(Market.IN, "RELIANCE", "yahoo", date(2025, 1, 1), date(2026, 11, 6))
    assert store.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2025, 1, 1), date(2026, 11, 6))
    assert store.coverage(Market.IN, "RELIANCE", "nse_bhavcopy") is None
    count = store._conn.execute("SELECT COUNT(*) FROM coverage").fetchone()[0]
    assert count == 1


# ------------------------------------------------------- corporate actions


ACTIONS = [
    CorporateAction("RELIANCE", date(2024, 10, 28), SPLIT, 2.0, "yahoo"),
    CorporateAction("RELIANCE", date(2025, 8, 14), DIVIDEND, 5.5, "yahoo"),
    CorporateAction("RELIANCE", date(2026, 8, 13), DIVIDEND, 6.0, "yahoo"),
]


def test_corporate_actions_idempotent(store):
    assert store.write_corporate_actions(Market.IN, ACTIONS) == 3
    assert store.write_corporate_actions(Market.IN, ACTIONS) == 0
    assert store.read_corporate_actions(Market.IN, "RELIANCE") == ACTIONS


def test_corporate_action_value_correction_counts(store):
    store.write_corporate_actions(Market.IN, ACTIONS)
    corrected = CorporateAction("RELIANCE", date(2026, 8, 13), DIVIDEND, 6.5, "yahoo")
    assert store.write_corporate_actions(Market.IN, [corrected]) == 1
    assert store.read_corporate_actions(Market.IN, "RELIANCE")[-1].value == 6.5
    assert len(store.read_corporate_actions(Market.IN, "RELIANCE")) == 3


def test_corporate_actions_date_filter_and_isolation(store):
    store.write_corporate_actions(Market.IN, ACTIONS)
    other_source = CorporateAction("RELIANCE", date(2026, 8, 13), DIVIDEND, 6.0, "nse")
    assert store.write_corporate_actions(Market.IN, [other_source]) == 1
    in_2025 = store.read_corporate_actions(Market.IN, "RELIANCE", date(2025, 1, 1), date(2025, 12, 31))
    assert in_2025 == [ACTIONS[1]]
    since = store.read_corporate_actions(Market.IN, "RELIANCE", start=date(2026, 8, 13))
    assert {a.source for a in since} == {"nse", "yahoo"} and len(since) == 2
    until = store.read_corporate_actions(Market.IN, "RELIANCE", end=date(2024, 10, 28))
    assert until == [ACTIONS[0]]
    assert store.read_corporate_actions(Market.US, "RELIANCE") == []
    assert store.read_corporate_actions(Market.IN, "TCS") == []


# --------------------------------------------------------------- documents


def test_document_round_trip(store):
    content = "SYMBOL,SERIES,CLOSE\nRELIANCE,EQ,1450.5\n".encode()
    put = store.put_document("nse", "bhav/2026-11-06", "https://nse/bhav.csv", content, FETCHED)
    got = store.get_document("nse", "bhav/2026-11-06")
    assert got == put
    assert got.content == content and got.text.startswith("SYMBOL")
    assert got.fetched_at == FETCHED and len(got.sha256) == 64
    assert store.get_document("nse", "missing") is None
    store.put_document("nse", "bhav/2026-11-06", "https://nse/v2", b"new", FETCHED)
    assert store.get_document("nse", "bhav/2026-11-06").content == b"new"


def test_document_tamper_detected(store):
    store.put_document("nse", "k", "https://nse/x", b"original bytes", FETCHED)
    with store._lock:
        store._conn.execute("UPDATE documents SET content=? WHERE source='nse' AND key='k'", (zlib.compress(b"x"),))
        store._conn.commit()
    with pytest.raises(ValueError, match="sha256"):
        store.get_document("nse", "k")


def test_memory_document_cache_matches_protocol():
    cache = MemoryDocumentCache()
    assert cache.get_document("nse", "k") is None
    doc = cache.put_document("nse", "k", "u", b"\xef\xbb\xbfhello", FETCHED)
    assert cache.get_document("nse", "k") is doc and doc.text == "hello"


# ------------------------------------------------------------- persistence


def test_file_store_persists_across_reopen(tmp_path):
    path = tmp_path / "nested" / "store.sqlite"
    frame = bars()
    with BarStore(path) as first:
        write(first, frame)
        first.set_coverage(Market.IN, "RELIANCE", "yahoo", date(2026, 10, 1), date(2026, 11, 6))
        first.write_corporate_actions(Market.IN, ACTIONS)
        first.put_document("nse", "k", "u", b"doc", FETCHED)
    assert path.exists()
    with BarStore(path) as second:
        pd.testing.assert_frame_equal(second.read_bars(Market.IN, "RELIANCE", "yahoo"), frame,
                                      check_freq=False, check_index_type=False)
        assert second.coverage(Market.IN, "RELIANCE", "yahoo") == Coverage(date(2026, 10, 1), date(2026, 11, 6))
        assert second.read_corporate_actions(Market.IN, "RELIANCE") == ACTIONS
        assert second.get_document("nse", "k").content == b"doc"
        assert write(second, frame).inserted == 0
        assert len(second.fetch_log(Market.IN, "RELIANCE")) == 2
        version = second._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        assert version == "1"


def test_failed_write_rolls_back(store):
    frame = bars()
    write(store, frame)
    bad = frame.copy()
    bad.loc[pd.Timestamp("2026-10-15"), "close"] = 999.0

    class Boom(Exception):
        pass

    original = store._conn

    class Proxy:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql.startswith("UPDATE bars"):
                raise Boom()
            return self.conn.execute(sql, *args)

    store._conn = Proxy(original)
    try:
        with pytest.raises(Boom):
            write(store, bad)
    finally:
        store._conn = original
    assert len(store.fetch_log(Market.IN, "RELIANCE")) == 1
    assert store.read_bars(Market.IN, "RELIANCE", "yahoo").loc[pd.Timestamp("2026-10-15"), "close"] != 999.0


# --------------------------------------------------------------- threading


def test_concurrent_writes_are_serialized(store):
    frame = bars(start=date(2026, 6, 1))
    errors: list[BaseException] = []
    results: list = []
    barrier = threading.Barrier(8)

    def worker(i: int) -> None:
        try:
            barrier.wait()
            results.append(write(store, frame, symbol="SHARED"))
            write(store, frame, symbol=f"SYM{i}")
            store.read_bars(Market.IN, "SHARED", "yahoo")
            store.write_corporate_actions(Market.IN, ACTIONS)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert sum(r.inserted for r in results) == len(frame)  # exactly one writer inserted each row
    assert sum(r.unchanged for r in results) == 7 * len(frame)
    assert store.symbols(Market.IN) == ["SHARED"] + [f"SYM{i}" for i in range(8)]
    for i in range(8):
        assert len(store.read_bars(Market.IN, f"SYM{i}", "yahoo")) == len(frame)
    assert len(store.fetch_log(Market.IN, "SHARED")) == 8
    assert len(store.read_corporate_actions(Market.IN, "RELIANCE")) == 3
