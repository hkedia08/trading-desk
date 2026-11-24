"""Regression tests for issues found during review of the data layer."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest
from data_testkit import FIXTURES, make_bars, utc

from trading_system.core.models import Instrument, Market
from trading_system.data.calendars import NSECalendar, USCalendar
from trading_system.data.errors import DataQualityError, DataUnavailableError
from trading_system.data.frames import BASIS_UNADJUSTED
from trading_system.data.providers import BaseProvider, FallbackProvider, FetchResult, StoreBackedProvider
from trading_system.data.quality import QualityGatedProvider, QualityPolicy, Severity, check_bars, reconcile_closes
from trading_system.data.store import BarStore

NSE = NSECalendar.bundled()
CALENDARS = {Market.IN: NSE, Market.US: USCalendar()}
NOW = utc(2026, 11, 7, 10)
RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")


class Unadjusted(BaseProvider):
    name = "raw"

    def __init__(self, truth: pd.DataFrame, now=NOW) -> None:
        super().__init__(calendars=CALENDARS, now_fn=lambda: now)
        self.truth = truth
        self.calls: list[tuple[date, date]] = []

    def _fetch(self, instrument, start, end):
        self.calls.append((start, end))
        frame = self.truth.loc[(self.truth.index >= pd.Timestamp(start)) & (self.truth.index <= pd.Timestamp(end))]
        return FetchResult(frame.copy(), "https://fake/raw", NOW, BASIS_UNADJUSTED, actions=None)


def sessions(n: int) -> list[date]:
    return NSE.sessions(date(2026, 1, 1), date(2026, 11, 6))[-n:]


def test_default_policy_catches_unadjusted_two_for_one_split():
    days = sessions(10)
    closes = [200.0] * 5 + [100.0] * 5
    report = check_bars(make_bars(days, closes), market=Market.IN, symbol="X", calendar=NSE, now=NOW)
    assert report.check("unexplained_jumps").severity is Severity.FAIL


def test_store_backed_keeps_no_feed_as_none(tmp_path):
    truth = make_bars(sessions(30), [100.0 + i for i in range(30)])
    provider = StoreBackedProvider(Unadjusted(truth), BarStore(":memory:"))
    frame = provider.get_daily_bars(RELIANCE, sessions(30)[0], date(2026, 11, 6))
    assert frame.attrs["corporate_actions"] is None
    assert frame.attrs["provenance"]["basis"] == BASIS_UNADJUSTED


def test_nan_in_overlap_does_not_force_full_refetch():
    days = NSE.sessions(date(2026, 9, 1), date(2026, 11, 12))
    closes = [100.0 + i for i in range(len(days))]
    truth = make_bars(days, closes)
    truth.loc[pd.Timestamp("2026-11-05"), "volume"] = np.nan
    truth.loc[pd.Timestamp("2026-11-04"), ["close", "adj_close"]] = np.nan
    upstream = Unadjusted(truth)
    cached = StoreBackedProvider(upstream, BarStore(":memory:"))
    cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 6))
    upstream.now_fn = lambda: utc(2026, 11, 12, 12)
    cached.now_fn = upstream.now_fn
    log = cached.update(RELIANCE, date(2026, 9, 1), date(2026, 11, 12))
    assert any(entry.startswith("incremental") for entry in log), log
    assert upstream.calls[-1][0] > date(2026, 10, 1)


def test_block_on_warn_error_message_names_warnings():
    days = sessions(30)
    frame = make_bars(days, [100.0] * 30)
    frame.iloc[-7:-1, frame.columns.get_loc("volume")] = 0.0  # flat zero-volume run, not trailing -> WARN
    report = check_bars(frame, market=Market.IN, symbol="X", calendar=NSE, now=NOW,
                        policy=QualityPolicy(block_on_warn=True))
    assert report.passed and not report.tradeable
    with pytest.raises(DataQualityError, match=r"blocked on warnings for IN:X .*stale_prices"):
        report.raise_if_untradeable()


def test_gate_reports_calendar_gaps_instead_of_crashing():
    old = pd.bdate_range("2019-06-03", "2019-06-28")
    frame = make_bars(old, [100.0] * len(old))

    class Fixed:
        calendars = CALENDARS
        now_fn = staticmethod(lambda: NOW)
        name = "fixed"

        def get_daily_bars(self, instrument, start, end):
            return frame.copy()

    gate = QualityGatedProvider(Fixed(), reference=Fixed())
    _, report = gate.evaluate(RELIANCE, date(2019, 6, 3), date(2019, 6, 28))
    assert not report.passed and report.check("calendar").severity is Severity.FAIL
    with pytest.raises(DataQualityError):
        gate.get_daily_bars(RELIANCE, date(2019, 6, 3), date(2019, 6, 28))


def weekday_bars(start: date, end: date) -> pd.DataFrame:
    days = [d for d in NSE.sessions(start, end) if d.weekday() < 5]
    return make_bars(days, [100.0 + 0.1 * i for i in range(len(days))])


@pytest.mark.parametrize("now", [utc(2026, 11, 8, 11, 30), utc(2026, 11, 9, 11, 30), utc(2026, 12, 4, 11, 30)])
def test_feed_without_sunday_muhurat_bar_stays_tradeable(now):
    """Review finding: Yahoo never publishes the Sunday 2026-11-08 Muhurat bar."""
    end = NSE.last_completed_session(now)
    report = check_bars(weekday_bars(date(2026, 6, 1), end), market=Market.IN, symbol="X", calendar=NSE, now=now)
    assert report.tradeable, report.to_json()
    missing = report.check("missing_sessions")
    stale = report.check("staleness")
    flagged = missing.details.get("missing_special_sessions", []) + stale.details.get(
        "special_sessions_after_last_bar", [])
    assert "2026-11-08" in flagged and Severity.WARN in (missing.severity, stale.severity)


def test_regular_session_gap_after_muhurat_still_fails():
    now = utc(2026, 11, 11, 11, 30)  # Wednesday 17:00 IST
    frame = weekday_bars(date(2026, 6, 1), date(2026, 11, 9))
    report = check_bars(frame, market=Market.IN, symbol="X", calendar=NSE, now=now)
    assert report.check("staleness").severity is Severity.FAIL


def test_latest_bar_missing_from_reference_is_not_silently_ok():
    days = sessions(10)
    primary = make_bars(days, [100.0 + i for i in range(10)])
    reference = primary.iloc[:-1]
    result = reconcile_closes(primary, reference, tolerance=0.01)
    assert result.severity is Severity.WARN and result.details["latest_bar_reconciled"] is False
    assert result.details["dates_missing_from_reference"] == [str(days[-1])]
    strict = reconcile_closes(primary, reference, tolerance=0.01, require_latest=True)
    assert strict.severity is Severity.FAIL


def test_nse_todays_missing_bhavcopy_is_retried_later():
    from data_testkit import FakeResponse, FakeSession, fake_http

    from trading_system.data.providers import NseBhavcopyProvider
    session = FakeSession()
    clock = {"now": utc(2026, 11, 6, 11)}  # 16:30 IST: session complete, file not yet published
    provider = NseBhavcopyProvider(fake_http(session), calendars=CALENDARS, now_fn=lambda: clock["now"])
    with pytest.raises(DataUnavailableError):
        provider.session_table(date(2026, 11, 6))
    calls = len(session.calls)
    text = (FIXTURES / "bhav" / "sec_bhavdata_full_25102024.csv").read_text().replace("25-Oct-2024", "06-Nov-2026")
    session.add("sec_bhavdata_full_06112026", FakeResponse(200, text.encode()))
    clock["now"] = utc(2026, 11, 6, 14)
    assert len(provider.session_table(date(2026, 11, 6))) > 0 and len(session.calls) > calls


def test_store_backed_refuses_stale_cache_so_fallback_runs():
    days = NSE.sessions(date(2026, 9, 1), date(2026, 11, 12))
    truth = make_bars(days, [100.0 + i for i in range(len(days))])
    upstream = Unadjusted(truth.loc[: pd.Timestamp("2026-11-06")])
    cached = StoreBackedProvider(upstream, BarStore(":memory:"))
    cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 6))
    later = utc(2026, 11, 12, 12)
    upstream.now_fn = cached.now_fn = lambda: later
    upstream.truth = truth.iloc[0:0]  # upstream now returns nothing new
    with pytest.raises(DataUnavailableError, match="stale"):
        cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 12))
    backup = Unadjusted(truth, now=later)
    backup.name = "backup"
    frame = FallbackProvider([cached, backup], calendars=CALENDARS, now_fn=lambda: later).get_daily_bars(
        RELIANCE, date(2026, 9, 1), date(2026, 11, 12))
    assert frame.attrs["provenance"]["source"] == "backup"
    assert [a["source"] for a in frame.attrs["fallback_attempts"]] == ["raw", "backup"]


def test_reconcile_closes_treats_nan_reference_close_as_missing_not_mismatch():
    days = sessions(10)
    primary = make_bars(days, [100.0 + i for i in range(10)])

    # Partial Yahoo row on the latest session (open present, close/adj_close NaN): WARN by default, FAIL if required.
    ref_partial = primary.copy()
    ref_partial.loc[pd.Timestamp(days[-1]), ["close", "adj_close"]] = np.nan
    warn_res = reconcile_closes(primary, ref_partial, tolerance=0.01)
    assert warn_res.severity is Severity.WARN
    assert warn_res.details["mismatches"] == []
    assert warn_res.details["common_dates"] == len(days) - 1
    assert warn_res.details["latest_bar_reconciled"] is False
    assert warn_res.details["dates_missing_from_reference"] == [str(days[-1])]
    strict_res = reconcile_closes(primary, ref_partial, tolerance=0.01, require_latest=True)
    assert strict_res.severity is Severity.FAIL and strict_res.details["latest_bar_reconciled"] is False

    # Non-finite reference close on an interior bar is also excluded as missing rather than a price mismatch.
    ref_interior = primary.copy()
    ref_interior.loc[pd.Timestamp(days[3]), "close"] = np.inf
    interior_res = reconcile_closes(primary, ref_interior, tolerance=0.01)
    assert interior_res.severity is Severity.WARN
    assert interior_res.details["mismatches"] == []
    assert interior_res.details["latest_bar_reconciled"] is True
    assert interior_res.details["dates_missing_from_reference"] == [str(days[3])]

    # Reference containing only NaN closes yields no common dates (WARN by default, FAIL when required).
    ref_all_nan = primary.copy()
    ref_all_nan["close"] = np.nan
    assert reconcile_closes(primary, ref_all_nan, tolerance=0.01).severity is Severity.WARN
    assert reconcile_closes(primary, ref_all_nan, tolerance=0.01, require_latest=True).severity is Severity.FAIL

    # Non-positive reference close and non-finite primary close must still fail as mismatches.
    for bad_ref_close in (0.0, -5.0):
        ref_nonpos = primary.copy()
        ref_nonpos.loc[pd.Timestamp(days[-1]), "close"] = bad_ref_close
        res = reconcile_closes(primary, ref_nonpos, tolerance=0.01)
        assert res.severity is Severity.FAIL and len(res.details["mismatches"]) == 1

    bad_primary = primary.copy()
    bad_primary.loc[pd.Timestamp(days[-1]), "close"] = np.nan
    res = reconcile_closes(bad_primary, primary.copy(), tolerance=0.01)
    assert res.severity is Severity.FAIL and len(res.details["mismatches"]) == 1


def test_store_backed_does_not_advance_coverage_past_partial_bar():
    days = NSE.sessions(date(2026, 9, 1), date(2026, 11, 12))
    full_truth = make_bars(days, [100.0 + i for i in range(len(days))])

    # Initial fetch where the latest bar has close=NaN: cov_end stops at the last finite close, so
    # a subsequent run re-fetches and fills in the close once upstream publishes it.
    partial_init = full_truth.loc[: pd.Timestamp("2026-11-06")].copy()
    partial_init.loc[pd.Timestamp("2026-11-06"), ["close", "adj_close"]] = np.nan
    store = BarStore(":memory:")
    upstream = Unadjusted(partial_init, now=NOW)
    cached = StoreBackedProvider(upstream, store)
    first = cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 6))
    assert np.isnan(first.loc[pd.Timestamp("2026-11-06"), "close"])
    cov = store.coverage(Market.IN, "RELIANCE", "raw")
    assert cov is not None and cov.end == date(2026, 11, 5)

    # Upstream now publishes the real close for 2026-11-06; next call must re-fetch incrementally and fill it in.
    upstream.truth = full_truth.loc[: pd.Timestamp("2026-11-06")].copy()
    second = cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 6))
    assert np.isfinite(second.loc[pd.Timestamp("2026-11-06"), "close"])
    assert len(upstream.calls) == 2 and upstream.calls[-1][0] > date(2026, 10, 1)
    cov = store.coverage(Market.IN, "RELIANCE", "raw")
    assert cov is not None and cov.end == date(2026, 11, 6)
    # Once complete, a repeat call hits the cache without calling upstream.
    cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 6))
    assert len(upstream.calls) == 2

    # Incremental fetch with a trailing partial bar (2026-11-12 close=NaN) must not advance cov_end to 11-12.
    later = utc(2026, 11, 12, 12)
    upstream.now_fn = cached.now_fn = lambda: later
    partial_inc = full_truth.copy()
    partial_inc.loc[pd.Timestamp("2026-11-12"), ["close", "adj_close"]] = np.nan
    upstream.truth = partial_inc
    cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 12))
    cov = store.coverage(Market.IN, "RELIANCE", "raw")
    assert cov is not None and cov.end == date(2026, 11, 11)
    upstream.truth = full_truth.copy()
    filled = cached.get_daily_bars(RELIANCE, date(2026, 9, 1), date(2026, 11, 12))
    assert filled.loc[pd.Timestamp("2026-11-12"), "close"] == full_truth.loc[pd.Timestamp("2026-11-12"), "close"]
    cov = store.coverage(Market.IN, "RELIANCE", "raw")
    assert cov is not None and cov.end == date(2026, 11, 12)

    # All-NaN initial fetch leaves coverage unset so the next call retries.
    all_nan = full_truth.loc[[pd.Timestamp("2026-11-06")]].copy()
    all_nan[["close", "adj_close"]] = np.nan
    store2 = BarStore(":memory:")
    up2 = Unadjusted(all_nan, now=NOW)
    c2 = StoreBackedProvider(up2, store2)
    c2.get_daily_bars(RELIANCE, date(2026, 11, 6), date(2026, 11, 6))
    assert store2.coverage(Market.IN, "RELIANCE", "raw") is None
    up2.truth = full_truth.loc[[pd.Timestamp("2026-11-06")]].copy()
    repaired = c2.get_daily_bars(RELIANCE, date(2026, 11, 6), date(2026, 11, 6))
    assert np.isfinite(repaired.loc[pd.Timestamp("2026-11-06"), "close"])
    assert store2.coverage(Market.IN, "RELIANCE", "raw") is not None
