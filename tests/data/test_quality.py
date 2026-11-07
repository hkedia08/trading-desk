"""Offline tests for the data-quality engine (``trading_system.data.quality``)."""

from __future__ import annotations

import json
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest
from data_testkit import fixed_now, make_bars, utc

from trading_system.core.models import Instrument, Market
from trading_system.data.calendars import NSECalendar, USCalendar
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import DataQualityError, DataUnavailableError
from trading_system.data.quality import (
    QualityGatedProvider,
    QualityPolicy,
    QualityReport,
    Severity,
    check_bars,
)

NSE = NSECalendar.bundled()
US = USCalendar()
CALENDARS = {Market.IN: NSE, Market.US: US}
NOW = utc(2026, 11, 7, 10)  # Saturday; last completed NSE and US session is Friday 2026-11-06
LAST = date(2026, 11, 6)
RELIANCE = Instrument("RELIANCE", Market.IN, "NSE", "INR")
SPY = Instrument("SPY", Market.US, "NYSE", "USD")


def closes_for(n: int, base: float = 100.0, step: float = 0.1) -> list[float]:
    return [base + step * i for i in range(n)]


def nse_frame(start: date = date(2026, 8, 3), end: date = LAST, **kwargs) -> pd.DataFrame:
    dates = NSE.sessions(start, end)
    return make_bars(dates, closes_for(len(dates)), **kwargs)


def us_frame(start: date = date(2026, 8, 3), end: date = LAST) -> pd.DataFrame:
    dates = US.sessions(start, end)
    return make_bars(dates, closes_for(len(dates)))


def run(frame: pd.DataFrame, *, market: Market = Market.IN, now: datetime = NOW, **kwargs) -> QualityReport:
    calendar = CALENDARS[market]
    return check_bars(frame, market=market, symbol="TEST", calendar=calendar, now=now, **kwargs)


def sev(report: QualityReport, name: str) -> Severity:
    return report.check(name).severity


# ----------------------------------------------------------------- baseline


def test_clean_frame_passes_every_check():
    report = run(nse_frame())
    names = [check.name for check in report.checks]
    assert names == ["schema", "min_bars", "nonpositive_prices", "missing_values", "ohlc_consistency",
                     "unfinished_session", "non_session_bars", "missing_sessions", "staleness",
                     "stale_prices", "unexplained_jumps", "adjustment_consistency"]
    assert all(check.severity is Severity.PASS for check in report.checks)
    assert report.status is Severity.PASS and report.passed and report.tradeable
    assert report.failures == () and report.warnings == ()
    assert report.first_date == date(2026, 8, 3) and report.last_date == LAST
    assert report.check("unfinished_session").details["last_completed_session"] == "2026-11-06"


def test_clean_us_frame_passes():
    report = run(us_frame(), market=Market.US)
    assert report.status is Severity.PASS
    assert report.market == "US"


def test_check_unknown_name_raises_keyerror():
    with pytest.raises(KeyError):
        run(nse_frame()).check("nope")


def test_naive_now_rejected():
    with pytest.raises(ValueError):
        check_bars(nse_frame(), market=Market.IN, symbol="X", calendar=NSE, now=datetime(2026, 11, 7, 10))


def test_source_taken_from_provenance_attrs():
    frame = nse_frame()
    frame.attrs["provenance"] = {"source": "yahoo"}
    assert run(frame).source == "yahoo"
    assert run(nse_frame()).source == "unknown"
    assert run(frame, source="override").source == "override"


# ------------------------------------------------------------------- schema


def _schema_breakers():
    base = nse_frame(start=date(2026, 10, 1))
    no_dt = base.reset_index(drop=True)
    missing = base.drop(columns=["adj_close"])
    tz = base.copy()
    tz.index = tz.index.tz_localize("Asia/Kolkata")
    dup = pd.concat([base, base.iloc[[-1]]])
    unsorted = base.iloc[::-1]
    intraday = base.copy()
    intraday.index = intraday.index + pd.Timedelta(hours=15, minutes=30)
    return [("non_datetime", no_dt, "DatetimeIndex"), ("missing_column", missing, "missing columns"),
            ("tz_aware", tz, "timezone-aware"), ("duplicates", dup, "duplicate"),
            ("unsorted", unsorted, "not sorted"), ("intraday", intraday, "intraday")]


@pytest.mark.parametrize("label,frame,needle", _schema_breakers(), ids=[b[0] for b in _schema_breakers()])
def test_schema_failures_short_circuit(label, frame, needle):
    report = run(frame)
    assert sev(report, "schema") is Severity.FAIL
    assert needle in report.check("schema").message
    assert len(report.checks) == 1  # every other check skipped
    assert not report.passed and not report.tradeable
    assert report.first_date is None and report.last_date is None


# ------------------------------------------------------------------ min_bars


def test_min_bars_policy_fails_short_history():
    report = run(nse_frame(start=date(2026, 11, 2)), policy=QualityPolicy(min_bars=10))
    assert sev(report, "min_bars") is Severity.FAIL
    assert [c.name for c in report.checks] == ["schema", "min_bars"]


def test_empty_frame_fails_min_bars():
    report = run(make_bars([], []))
    assert sev(report, "schema") is Severity.PASS
    assert sev(report, "min_bars") is Severity.FAIL
    assert report.bars == 0 and report.first_date is None


# -------------------------------------------------------------------- values


def test_zero_close_fails_nonpositive_prices():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "close"] = 0.0
    report = run(frame)
    assert sev(report, "nonpositive_prices") is Severity.FAIL
    assert report.check("nonpositive_prices").details["dates"] == ["2026-10-15"]


def test_negative_volume_fails_nonpositive_prices():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "volume"] = -5.0
    report = run(frame)
    assert sev(report, "nonpositive_prices") is Severity.FAIL
    assert "negative volume" in report.check("nonpositive_prices").message


def test_nan_close_fails_missing_values():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "close"] = np.nan
    assert sev(run(frame), "missing_values") is Severity.FAIL


def test_nan_volume_warns_missing_values():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "volume"] = np.nan
    report = run(frame)
    assert sev(report, "missing_values") is Severity.WARN
    assert report.check("missing_values").details["dates"] == ["2026-10-15"]
    assert report.passed and report.tradeable


def test_ohlc_breach_beyond_tolerance_fails():
    frame = nse_frame()
    stamp = pd.Timestamp("2026-10-15")
    frame.loc[stamp, "high"] = frame.loc[stamp, "close"] * 0.99
    report = run(frame)
    assert sev(report, "ohlc_consistency") is Severity.FAIL
    assert report.check("ohlc_consistency").details["dates"] == ["2026-10-15"]


def test_ohlc_marginal_breach_warns():
    frame = nse_frame()
    stamp = pd.Timestamp("2026-10-15")
    frame.loc[stamp, "high"] = frame.loc[stamp, "close"] / 1.001
    assert sev(run(frame), "ohlc_consistency") is Severity.WARN


def test_ohlc_inverted_high_low_fails():
    frame = nse_frame()
    stamp = pd.Timestamp("2026-10-15")
    frame.loc[stamp, ["high", "low"]] = [frame.loc[stamp, "low"], frame.loc[stamp, "high"]]
    assert sev(run(frame), "ohlc_consistency") is Severity.FAIL


# ----------------------------------------------------------- unfinished session


@pytest.mark.parametrize("now,expected", [
    (utc(2026, 11, 6, 10, 29), Severity.FAIL),   # 15:59 IST: close 15:30 + 30 min buffer not reached
    (utc(2026, 11, 6, 10, 30), Severity.PASS),   # 16:00 IST
])
def test_nse_unfinished_session_boundary(now, expected):
    report = run(nse_frame(), now=now)
    assert sev(report, "unfinished_session") is expected
    if expected is Severity.FAIL:
        details = report.check("unfinished_session").details
        assert details == {"dates": ["2026-11-06"], "last_completed_session": "2026-11-05"}
    assert NSE.is_session_complete(LAST, now) is (expected is Severity.PASS)


@pytest.mark.parametrize("now,expected", [
    (utc(2026, 11, 6, 21, 14), Severity.FAIL),   # 16:14 EST
    (utc(2026, 11, 6, 21, 15), Severity.PASS),   # 16:15 EST = close + 15 min buffer
])
def test_us_unfinished_session_boundary_standard_time(now, expected):
    assert sev(run(us_frame(), market=Market.US, now=now), "unfinished_session") is expected


@pytest.mark.parametrize("now,expected", [
    (utc(2026, 7, 2, 20, 14), Severity.FAIL),    # 16:14 EDT
    (utc(2026, 7, 2, 20, 15), Severity.PASS),    # 16:15 EDT
])
def test_us_unfinished_session_boundary_daylight_time(now, expected):
    frame = us_frame(start=date(2026, 5, 1), end=date(2026, 7, 2))
    assert sev(run(frame, market=Market.US, now=now), "unfinished_session") is expected


@pytest.mark.parametrize("now,expected", [
    (utc(2025, 11, 28, 18, 14), Severity.FAIL),  # 13:14 EST on the day after Thanksgiving
    (utc(2025, 11, 28, 18, 15), Severity.PASS),  # 13:00 early close + 15 min
])
def test_us_early_close_boundary(now, expected):
    frame = us_frame(start=date(2025, 9, 2), end=date(2025, 11, 28))
    report = run(frame, market=Market.US, now=now)
    assert sev(report, "unfinished_session") is expected
    assert date(2025, 11, 27) not in US.sessions(date(2025, 11, 26), date(2025, 11, 28))


@pytest.mark.parametrize("now,expected", [
    (utc(2026, 11, 8, 11, 14), Severity.FAIL),   # 16:44 IST on the Sunday Muhurat session
    (utc(2026, 11, 8, 11, 15), Severity.PASS),   # 16:15 close + 30 min
])
def test_nse_muhurat_sunday_session(now, expected):
    frame = nse_frame(end=date(2026, 11, 8))
    assert frame.index[-1] == pd.Timestamp("2026-11-08")
    report = run(frame, now=now)
    assert sev(report, "unfinished_session") is expected
    if expected is Severity.PASS:
        assert report.status is Severity.PASS


def test_future_bar_fails_unfinished_session():
    frame = nse_frame()
    extra = make_bars([date(2026, 11, 9)], [200.0])
    report = run(pd.concat([frame, extra]))
    assert sev(report, "unfinished_session") is Severity.FAIL


# --------------------------------------------------------------- non-session


@pytest.mark.parametrize("bad_day", [date(2026, 10, 31), date(2026, 10, 20)], ids=["saturday", "dussehra"])
def test_non_session_bar_fails(bad_day):
    frame = pd.concat([nse_frame(), make_bars([bad_day], [105.0])]).sort_index()
    report = run(frame)
    assert sev(report, "non_session_bars") is Severity.FAIL
    assert report.check("non_session_bars").details["dates"] == [str(bad_day)]


def test_special_weekend_sessions_are_valid():
    frame = nse_frame(start=date(2026, 1, 20), end=date(2026, 2, 10))
    assert pd.Timestamp("2026-02-01") in frame.index  # Sunday budget session
    report = run(frame)
    assert sev(report, "non_session_bars") is Severity.PASS
    assert sev(report, "missing_sessions") is Severity.PASS
    dates24 = NSE.sessions(date(2024, 1, 15), date(2024, 1, 25))
    frame24 = make_bars(dates24, closes_for(len(dates24)))
    assert pd.Timestamp("2024-01-20") in frame24.index  # Saturday session
    assert sev(run(frame24), "non_session_bars") is Severity.PASS


# ---------------------------------------------------------- missing sessions


def test_recent_missing_session_fails():
    frame = nse_frame()
    frame = frame.drop(frame.index[-3])
    report = run(frame)
    assert sev(report, "missing_sessions") is Severity.FAIL
    assert report.check("missing_sessions").details["recent_missing_dates"] == ["2026-11-04"]


def test_single_old_gap_in_long_series_warns():
    frame = nse_frame(start=date(2025, 11, 3))
    assert len(frame) > 200
    frame = frame.drop(frame.index[10])
    report = run(frame)
    check = report.check("missing_sessions")
    assert check.severity is Severity.WARN
    assert check.details["missing"] == 1 and check.details["missing_ratio"] < 0.01
    assert check.details["recent_missing_dates"] == []
    assert report.passed


def test_many_old_gaps_fail_ratio():
    frame = nse_frame(start=date(2025, 11, 3))
    frame = frame.drop(frame.index[[10, 20, 30, 40, 50]])
    check = run(frame).check("missing_sessions")
    assert check.severity is Severity.FAIL
    assert check.details["missing_ratio"] > 0.01


def test_policy_tolerates_recent_missing():
    frame = nse_frame(start=date(2025, 11, 3))
    frame = frame.drop(frame.index[-3])
    report = run(frame, policy=QualityPolicy(max_recent_missing=1))
    assert sev(report, "missing_sessions") is Severity.WARN


# ---------------------------------------------------------------- staleness


def test_stale_last_bar_fails():
    report = run(nse_frame(end=date(2026, 11, 4)))
    check = report.check("staleness")
    assert check.severity is Severity.FAIL
    assert check.details["lag_sessions"] == 2


def test_lag_of_one_fails_by_default_warns_with_policy():
    frame = nse_frame(end=date(2026, 11, 5))
    assert sev(run(frame), "staleness") is Severity.FAIL
    check = run(frame, policy=QualityPolicy(max_stale_sessions=2)).check("staleness")
    assert check.severity is Severity.WARN and check.details["lag_sessions"] == 1


def test_staleness_counts_sessions_not_calendar_days():
    # Monday 08:30 IST: Friday is one regular session after Thursday; the Sunday Muhurat session is
    # listed separately because feeds such as Yahoo do not publish weekend special sessions.
    frame = nse_frame(end=date(2026, 11, 5))
    check = run(frame, now=utc(2026, 11, 9, 3), policy=QualityPolicy(max_stale_sessions=5)).check("staleness")
    assert check.details["last_completed_session"] == "2026-11-08"  # Sunday Muhurat session completed
    assert check.details["lag_sessions"] == 1
    assert check.details["special_sessions_after_last_bar"] == ["2026-11-08"]


# ------------------------------------------------------------- stale prices


def test_trailing_zero_volume_fails():
    frame = nse_frame()
    frame.iloc[-5:, frame.columns.get_loc("volume")] = 0.0
    check = run(frame).check("stale_prices")
    assert check.severity is Severity.FAIL
    assert check.details["trailing_zero_volume"] == 5


def test_four_trailing_zero_volume_bars_pass():
    frame = nse_frame()
    frame.iloc[-4:, frame.columns.get_loc("volume")] = 0.0
    assert sev(run(frame), "stale_prices") is Severity.PASS


def test_flat_zero_volume_run_not_trailing_warns():
    dates = NSE.sessions(date(2026, 8, 3), LAST)
    closes = closes_for(len(dates))
    volume = [1000.0] * len(dates)
    for i in range(20, 26):
        closes[i] = closes[20]
    for i in range(21, 26):
        volume[i] = 0.0
    report = run(make_bars(dates, closes, volume=volume))
    check = report.check("stale_prices")
    assert check.severity is Severity.WARN
    assert check.details == {"trailing_zero_volume": 0, "longest_flat_run": 5}


# ---------------------------------------------------------------- jumps


def _jump_frame(after: float, *, at: int = 30, before: float = 100.0, adj_only: bool = False) -> pd.DataFrame:
    dates = NSE.sessions(date(2026, 8, 3), LAST)
    closes = [before] * at + [after] * (len(dates) - at)
    if adj_only:
        return make_bars(dates, [after] * len(dates), adj=closes)
    return make_bars(dates, closes)


def test_unexplained_up_jump_fails_both_columns():
    frame = _jump_frame(160.0)
    check = run(frame).check("unexplained_jumps")
    assert check.severity is Severity.FAIL
    assert {item["column"] for item in check.details["unexplained"]} == {"close", "adj_close"}
    assert check.details["unexplained"][0]["return"] == pytest.approx(0.6)


def test_jump_in_adj_close_only_is_detected():
    frame = _jump_frame(100.0, before=60.0, adj_only=True)
    check = run(frame).check("unexplained_jumps")
    assert check.severity is Severity.FAIL
    assert [item["column"] for item in check.details["unexplained"]] == ["adj_close"]


def test_split_explained_jump_warns():
    frame = _jump_frame(100.0, before=200.0)
    ex_date = frame.index[30].date()
    split = CorporateAction("TEST", ex_date, SPLIT, 2.0, "test")
    policy = QualityPolicy(jump_down=-0.45)
    check = run(frame, policy=policy, corporate_actions=[split]).check("unexplained_jumps")
    assert check.severity is Severity.WARN
    assert "explained" in check.message
    assert {item["column"] for item in check.details["explained"]} == {"close", "adj_close"}
    assert check.details["explained"][0]["split_ex_date"] == str(ex_date)
    assert sev(run(frame, policy=policy, corporate_actions=[]), "unexplained_jumps") is Severity.FAIL


def test_three_for_one_split_explained_under_default_policy():
    frame = _jump_frame(100.0, before=300.0)
    split = CorporateAction("TEST", frame.index[30].date(), SPLIT, 3.0, "test")
    assert sev(run(frame, corporate_actions=[split]), "unexplained_jumps") is Severity.WARN
    assert sev(run(frame), "unexplained_jumps") is Severity.FAIL


def test_split_on_far_date_or_wrong_ratio_does_not_explain():
    frame = _jump_frame(100.0, before=300.0)
    far = CorporateAction("TEST", frame.index[30].date() - pd.Timedelta(days=10), SPLIT, 3.0, "test")
    wrong = CorporateAction("TEST", frame.index[30].date(), SPLIT, 10.0, "test")
    assert sev(run(frame, corporate_actions=[far]), "unexplained_jumps") is Severity.FAIL
    assert sev(run(frame, corporate_actions=[wrong]), "unexplained_jumps") is Severity.FAIL


# ------------------------------------------------------------ adjustment


def _adj_frame(factors: list[float], closes: list[float] | None = None) -> pd.DataFrame:
    dates = NSE.sessions(date(2026, 10, 1), LAST)
    assert len(factors) == len(dates), len(dates)
    closes = closes or [100.0] * len(dates)
    return make_bars(dates, closes, adj=[c * f for c, f in zip(closes, factors, strict=True)])


N_ADJ = len(NSE.sessions(date(2026, 10, 1), LAST))


def test_adj_above_close_fails():
    factors = [1.0] * N_ADJ
    factors[5] = 1.01
    check = run(_adj_frame(factors)).check("adjustment_consistency")
    assert check.severity is Severity.FAIL
    assert check.details["above_one"] == [str(NSE.sessions(date(2026, 10, 1), LAST)[5])]


def test_decreasing_factor_fails():
    factors = [0.9] * 5 + [0.8] * 5 + [1.0] * (N_ADJ - 10)
    check = run(_adj_frame(factors), corporate_actions=None).check("adjustment_consistency")
    assert check.severity is Severity.FAIL
    assert "decreases" in check.message


def test_final_factor_not_one_warns():
    check = run(_adj_frame([0.99] * N_ADJ)).check("adjustment_consistency")
    assert check.severity is Severity.WARN
    assert check.details["last_factor"] == pytest.approx(0.99)


def _dividend_frame(fraction: float, *, at: int = 10):
    dates = NSE.sessions(date(2026, 10, 1), LAST)
    closes = [100.0] * at + [100.0 * (1 - fraction)] * (len(dates) - at)
    factors = [1 - fraction] * at + [1.0] * (len(dates) - at)
    return make_bars(dates, closes, adj=[c * f for c, f in zip(closes, factors, strict=True)]), dates[at]


def test_dividend_step_on_ex_date_matching_amount_passes():
    frame, ex_date = _dividend_frame(0.02)
    dividend = CorporateAction("TEST", ex_date, DIVIDEND, 2.0, "test")
    report = run(frame, corporate_actions=[dividend])
    assert sev(report, "adjustment_consistency") is Severity.PASS
    assert report.status is Severity.PASS


def test_small_unexplained_step_warns_large_fails():
    small, _ = _dividend_frame(0.02)
    check = run(small, corporate_actions=[]).check("adjustment_consistency")
    assert check.severity is Severity.WARN
    assert check.details["unexplained_steps"][0]["implied_fraction"] == pytest.approx(0.02)
    large, _ = _dividend_frame(0.15)
    assert sev(run(large, corporate_actions=[]), "adjustment_consistency") is Severity.FAIL


def test_actions_unavailable_skips_attribution_with_note():
    frame, _ = _dividend_frame(0.15)
    check = run(frame, corporate_actions=None).check("adjustment_consistency")
    assert check.severity is Severity.PASS
    assert "attribution skipped" in check.details["note"]


def test_inconsistent_dividend_amount_warns():
    frame, ex_date = _dividend_frame(0.02)
    dividend = CorporateAction("TEST", ex_date, DIVIDEND, 5.0, "test")
    check = run(frame, corporate_actions=[dividend]).check("adjustment_consistency")
    assert check.severity is Severity.WARN
    assert check.details["mismatched_dividends"][0]["dividend_fraction"] == pytest.approx(0.05)


def test_step_on_split_date_is_attributed():
    frame, ex_date = _dividend_frame(0.02)
    split = CorporateAction("TEST", ex_date, SPLIT, 2.0, "test")
    assert sev(run(frame, corporate_actions=[split]), "adjustment_consistency") is Severity.PASS


# ---------------------------------------------------------- reconciliation


def test_identical_reference_passes():
    frame = nse_frame()
    report = run(frame, reference=frame.copy(), reference_source="nse_bhavcopy")
    check = report.check("reconciliation")
    assert check.severity is Severity.PASS
    assert check.details["reference_source"] == "nse_bhavcopy"
    assert check.details["common_dates"] == len(frame)


def test_two_percent_difference_fails():
    frame = nse_frame()
    reference = frame.copy()
    reference.loc[reference.index[-1], "close"] *= 1.02
    check = run(frame, reference=reference, policy=QualityPolicy(reconcile_tolerance=0.01)).check("reconciliation")
    assert check.severity is Severity.FAIL
    assert check.details["mismatches"][0]["date"] == str(LAST)
    assert check.details["mismatches"][0]["rel_diff"] == pytest.approx(1 / 1.02 - 1)


def test_mismatch_within_allowed_ratio_warns():
    frame = nse_frame()
    reference = frame.copy()
    reference.loc[reference.index[-1], "close"] *= 1.02
    policy = QualityPolicy(reconcile_max_mismatch_ratio=0.1)
    assert sev(run(frame, reference=reference, policy=policy), "reconciliation") is Severity.WARN


def test_split_basis_difference_accepted():
    dates = NSE.sessions(date(2026, 8, 3), LAST)
    at = 30
    raw = [200.0] * at + [100.0] * (len(dates) - at)
    primary = make_bars(dates, [100.0] * len(dates))      # split-adjusted history
    reference = make_bars(dates, raw)                      # raw exchange closes
    split = CorporateAction("TEST", dates[at], SPLIT, 2.0, "test")
    check = run(primary, reference=reference, corporate_actions=[split]).check("reconciliation")
    assert check.severity is Severity.PASS
    assert check.details["split_basis_differences"] == at
    without = run(primary, reference=reference, corporate_actions=[]).check("reconciliation")
    assert without.severity is Severity.FAIL


def test_dates_missing_from_primary_warn():
    frame = nse_frame()
    primary = frame.drop(frame.index[20])
    check = run(primary, reference=frame).check("reconciliation")
    assert check.severity is Severity.WARN
    assert check.details["dates_missing_from_primary"] == [str(frame.index[20].date())]


def test_no_common_dates_warns():
    frame = nse_frame(start=date(2026, 10, 1))
    reference = nse_frame(start=date(2026, 8, 3), end=date(2026, 9, 30))
    assert sev(run(frame, reference=reference), "reconciliation") is Severity.WARN


def test_require_reference_without_reference_fails():
    report = run(nse_frame(), policy=QualityPolicy(require_reference=True))
    assert sev(report, "reconciliation") is Severity.FAIL
    assert not report.passed
    assert "reconciliation" not in [c.name for c in run(nse_frame()).checks]


# --------------------------------------------------------------- calendar


def test_uncovered_calendar_year_fails_closed():
    dates = pd.bdate_range("2019-06-03", "2019-06-28")
    report = run(make_bars(dates, closes_for(len(dates))))
    assert sev(report, "calendar") is Severity.FAIL
    assert "2019" in report.check("calendar").message


# ------------------------------------------------------------------ report


def test_report_serialization_round_trip():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "volume"] = np.nan
    report = run(frame)
    payload = json.loads(report.to_json())
    assert payload == json.loads(json.dumps(report.to_dict(), default=str))
    assert payload["status"] == "WARN" and payload["tradeable"] is True
    assert payload["first_date"] == "2026-08-03" and payload["last_date"] == "2026-11-06"
    assert payload["as_of"] == NOW.isoformat()
    assert {c["name"]: c["severity"] for c in payload["checks"]}["missing_values"] == "WARN"


def test_failures_and_warnings_and_raise():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "close"] = np.nan
    frame.loc[pd.Timestamp("2026-10-16"), "high"] = frame.loc[pd.Timestamp("2026-10-16"), "close"] / 1.001
    report = run(frame)
    assert report.status is Severity.FAIL and not report.passed and not report.tradeable
    assert "missing_values" in [c.name for c in report.failures]
    assert [c.name for c in report.warnings] == ["ohlc_consistency"]
    with pytest.raises(DataQualityError) as info:
        report.raise_if_untradeable()
    assert info.value.report is report
    assert "missing_values" in str(info.value) and "IN:TEST" in str(info.value)


def test_block_on_warn_makes_warnings_untradeable():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "volume"] = np.nan
    lenient = run(frame)
    lenient.raise_if_untradeable()
    strict = run(frame, policy=QualityPolicy(block_on_warn=True))
    assert strict.passed and not strict.tradeable and strict.status is Severity.WARN
    with pytest.raises(DataQualityError) as info:
        strict.raise_if_untradeable()
    assert info.value.report is strict
    assert json.loads(strict.to_json())["tradeable"] is False


# ------------------------------------------------------------------- gate


class FakeProvider:
    name = "fake"

    def __init__(self, result, *, now=NOW, source: str | None = None) -> None:
        self.result = result
        self.calendars = dict(CALENDARS)
        self.now_fn = fixed_now(now)
        self.source = source
        self.calls: list[tuple[str, date, date]] = []

    def get_daily_bars(self, instrument, start, end):
        self.calls.append((instrument.symbol, start, end))
        if isinstance(self.result, Exception):
            raise self.result
        frame = self.result.copy()
        if self.source:
            frame.attrs["provenance"] = {"source": self.source}
        return frame


def test_gate_passes_good_data_and_records_report():
    seen: list[QualityReport] = []
    gate = QualityGatedProvider(FakeProvider(nse_frame(), source="yahoo"), on_report=seen.append)
    frame = gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)
    assert frame.attrs["quality_report"]["status"] == "PASS"
    assert frame.attrs["quality_report"]["source"] == "yahoo"
    report = gate.last_reports[("IN", "RELIANCE")]
    assert report.tradeable and report.symbol == "RELIANCE"
    assert seen == [report]


def test_gate_refuses_bad_data():
    bad = nse_frame()
    bad.loc[pd.Timestamp("2026-10-15"), "close"] = np.nan
    seen: list[QualityReport] = []
    gate = QualityGatedProvider(FakeProvider(bad), on_report=seen.append)
    with pytest.raises(DataQualityError) as info:
        gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)
    assert "missing_values" in [c.name for c in info.value.report.failures]
    assert gate.last_reports[("IN", "RELIANCE")] is info.value.report
    assert seen == [info.value.report]
    frame, report = gate.evaluate(RELIANCE, date(2026, 8, 3), LAST)  # evaluate never raises
    assert not report.passed and frame.attrs["quality_report"]["status"] == "FAIL"


def test_gate_refuses_unfinished_session_using_provider_clock():
    gate = QualityGatedProvider(FakeProvider(nse_frame(), now=utc(2026, 11, 6, 10, 29)))
    with pytest.raises(DataQualityError) as info:
        gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)
    assert [c.name for c in info.value.report.failures] == ["unfinished_session"]
    late = QualityGatedProvider(FakeProvider(nse_frame()), now_fn=fixed_now(utc(2026, 11, 6, 10, 30)))
    assert late.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST).attrs["quality_report"]["status"] == "PASS"


def test_gate_reference_unavailable_warns_by_default():
    reference = FakeProvider(DataUnavailableError("bhavcopy missing"))
    reference.name = "nse_bhavcopy"
    gate = QualityGatedProvider(FakeProvider(nse_frame()), reference=reference)
    frame = gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)
    report = gate.last_reports[("IN", "RELIANCE")]
    check = report.check("reconciliation")
    assert check.severity is Severity.WARN
    assert "nse_bhavcopy unavailable" in check.message
    assert frame.attrs["quality_report"]["status"] == "WARN"


def test_gate_reference_unavailable_fails_when_required():
    reference = FakeProvider(DataUnavailableError("bhavcopy missing"))
    gate = QualityGatedProvider(FakeProvider(nse_frame()), reference=reference,
                                policy=QualityPolicy(require_reference=True))
    with pytest.raises(DataQualityError) as info:
        gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)
    recon = [c for c in info.value.report.checks if c.name == "reconciliation"]
    assert len(recon) == 1 and recon[0].severity is Severity.FAIL


def test_gate_reference_disagreement_refuses():
    frame = nse_frame()
    reference_frame = frame.copy()
    reference_frame["close"] *= 1.05
    gate = QualityGatedProvider(FakeProvider(frame),
                                reference=FakeProvider(reference_frame, source="nse_bhavcopy"))
    with pytest.raises(DataQualityError) as info:
        gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)
    check = info.value.report.check("reconciliation")
    assert check.severity is Severity.FAIL
    assert check.details["reference_source"] == "nse_bhavcopy"


def test_gate_reference_window_and_agreement():
    frame = nse_frame(start=date(2026, 3, 2))
    reference = FakeProvider(frame)
    gate = QualityGatedProvider(FakeProvider(frame), reference=reference, reference_window_sessions=60)
    gate.get_daily_bars(RELIANCE, date(2026, 3, 2), LAST)
    sessions = NSE.sessions(date(2026, 3, 2), LAST)
    assert reference.calls == [("RELIANCE", sessions[-60], LAST)]
    assert gate.last_reports[("IN", "RELIANCE")].check("reconciliation").severity is Severity.PASS


def test_gate_uses_frame_corporate_actions():
    frame, ex_date = _dividend_frame(0.15)
    frame.attrs["corporate_actions"] = []
    gate = QualityGatedProvider(FakeProvider(frame))
    with pytest.raises(DataQualityError):
        gate.get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)
    frame.attrs["corporate_actions"] = [CorporateAction("RELIANCE", ex_date, DIVIDEND, 15.0, "test")]
    assert QualityGatedProvider(FakeProvider(frame)).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST) is not None
    del frame.attrs["corporate_actions"]  # no feed -> attribution skipped
    QualityGatedProvider(FakeProvider(frame)).get_daily_bars(RELIANCE, date(2026, 10, 1), LAST)


def test_gate_block_on_warn_policy():
    frame = nse_frame()
    frame.loc[pd.Timestamp("2026-10-15"), "volume"] = np.nan
    gate = QualityGatedProvider(FakeProvider(frame), policy=QualityPolicy(block_on_warn=True))
    with pytest.raises(DataQualityError):
        gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST)


def test_gate_us_market_and_calendar_protocol():
    gate = QualityGatedProvider(FakeProvider(us_frame()))
    frame = gate.get_daily_bars(SPY, date(2026, 8, 3), LAST)
    assert gate.last_reports[("US", "SPY")].market == "US"
    assert frame.attrs["quality_report"]["tradeable"] is True
    assert gate.is_session_complete(Market.IN, LAST) is True
    assert gate.is_session_complete(Market.US, LAST) is True
    assert gate.is_session_complete(Market.IN, date(2026, 11, 9)) is False
    assert gate.trading_calendar(Market.IN, date(2026, 11, 2), date(2026, 11, 12)) == [
        date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6),
        date(2026, 11, 8), date(2026, 11, 9), date(2026, 11, 11), date(2026, 11, 12)]
    assert gate.trading_calendar(Market.US, date(2026, 11, 23), date(2026, 11, 27)) == [
        date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27)]


def test_gate_explicit_calendars_and_clock_override_provider():
    provider = FakeProvider(nse_frame(), now=utc(2026, 11, 6, 10, 29))
    gate = QualityGatedProvider(provider, calendars={Market.IN: NSE}, now_fn=fixed_now(NOW))
    assert gate.get_daily_bars(RELIANCE, date(2026, 8, 3), LAST) is not None
    assert gate.calendar(Market.IN) is NSE
