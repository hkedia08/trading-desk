"""Data-quality engine: structured, blocking checks over daily bars.

``check_bars`` returns a ``QualityReport``; any FAIL means the bars must not be
used to trade. ``QualityGatedProvider`` wraps any provider so a failing report
raises ``DataQualityError`` - a strategy that lets that propagate (or catches it
and emits no target) refuses to trade on bad data by construction.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from enum import Enum
from typing import Any

import numpy as np
import pandas as pd

from trading_system.core.models import Instrument, Market

from .calendars import CalendarMixin, CalendarRegistry, ExchangeCalendar
from .corporate_actions import DIVIDEND, SPLIT, CorporateAction
from .errors import DataError, DataQualityError
from .frames import BAR_COLUMNS, PRICE_COLUMNS, to_timestamp


class Severity(Enum):
    PASS = 0
    WARN = 1
    FAIL = 2


@dataclass(frozen=True)
class CheckResult:
    name: str
    severity: Severity
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "severity": self.severity.name, "message": self.message,
                "details": self.details}


@dataclass(frozen=True)
class QualityPolicy:
    """Thresholds. Defaults are strict: trading systems should fail closed."""

    min_bars: int = 1
    recent_window: int = 20             # sessions treated as "recent" for missing/flat checks
    max_recent_missing: int = 0         # missing sessions tolerated inside the recent window
    max_missing_ratio: float = 0.01     # older missing sessions tolerated over the whole span (ratio)
    max_stale_sessions: int = 0         # last bar may lag the last completed session by this many
    flat_run_sessions: int = 5          # identical close + zero volume run length that warns
    zero_volume_fail_sessions: int = 5  # trailing zero-volume bars that fail (suspended / illiquid)
    jump_up: float = 0.5                # unexplained daily moves (research used +50%/-60%;
    jump_down: float = -0.45            # -45% so an unadjusted 2:1 split is always caught)
    ohlc_tolerance: float = 0.005
    adjustment_tolerance: float = 0.002
    unexplained_adjustment_fail: float = 0.10
    reconcile_tolerance: float = 0.01
    reconcile_max_mismatch_ratio: float = 0.0
    require_reference: bool = False
    block_on_warn: bool = False


@dataclass(frozen=True)
class QualityReport:
    market: str
    symbol: str
    source: str
    generated_at: datetime
    as_of: datetime
    first_date: date | None
    last_date: date | None
    bars: int
    checks: tuple[CheckResult, ...]
    block_on_warn: bool = False

    @property
    def status(self) -> Severity:
        return max((check.severity for check in self.checks), key=lambda s: s.value, default=Severity.PASS)

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        return tuple(check for check in self.checks if check.severity is Severity.FAIL)

    @property
    def warnings(self) -> tuple[CheckResult, ...]:
        return tuple(check for check in self.checks if check.severity is Severity.WARN)

    @property
    def passed(self) -> bool:
        return not self.failures

    @property
    def tradeable(self) -> bool:
        return self.passed and not (self.block_on_warn and self.warnings)

    def check(self, name: str) -> CheckResult:
        for result in self.checks:
            if result.name == name:
                return result
        raise KeyError(name)

    def raise_if_untradeable(self) -> None:
        if not self.tradeable:
            raise DataQualityError(self)

    def to_dict(self) -> dict[str, Any]:
        return {"market": self.market, "symbol": self.symbol, "source": self.source,
                "generated_at": self.generated_at.isoformat(), "as_of": self.as_of.isoformat(),
                "first_date": str(self.first_date) if self.first_date else None,
                "last_date": str(self.last_date) if self.last_date else None, "bars": self.bars,
                "status": self.status.name, "tradeable": self.tradeable,
                "checks": [check.to_dict() for check in self.checks]}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True, default=str)


def _iso(index: Iterable[pd.Timestamp], limit: int = 20) -> list[str]:
    return [str(ts.date()) for ts in list(index)[:limit]]


def _ok(name: str, message: str = "ok", **details: Any) -> CheckResult:
    return CheckResult(name, Severity.PASS, message, details)


# ------------------------------------------------------------------ checks


def check_schema(frame: pd.DataFrame) -> CheckResult:
    problems = []
    if not isinstance(frame.index, pd.DatetimeIndex):
        problems.append("index is not a DatetimeIndex")
    else:
        if frame.index.tz is not None:
            problems.append("index is timezone-aware")
        if not frame.index.is_monotonic_increasing:
            problems.append("index not sorted")
        if frame.index.has_duplicates:
            problems.append(f"{int(frame.index.duplicated().sum())} duplicate dates")
        if len(frame.index) and not (frame.index == frame.index.normalize()).all():
            problems.append("index has intraday times")
    missing = [column for column in BAR_COLUMNS if column not in frame.columns]
    if missing:
        problems.append(f"missing columns {missing}")
    if problems:
        return CheckResult("schema", Severity.FAIL, "; ".join(problems))
    return _ok("schema")


def check_values(frame: pd.DataFrame) -> list[CheckResult]:
    results = []
    prices = frame.loc[:, list(PRICE_COLUMNS)]
    nonpositive = prices.le(0)
    if nonpositive.to_numpy().any():
        rows = frame.index[nonpositive.any(axis=1)]
        results.append(CheckResult("nonpositive_prices", Severity.FAIL,
                                   f"{len(rows)} bar(s) with zero/negative prices", {"dates": _iso(rows)}))
    elif (frame["volume"] < 0).any():
        rows = frame.index[frame["volume"] < 0]
        results.append(CheckResult("nonpositive_prices", Severity.FAIL, "negative volume", {"dates": _iso(rows)}))
    else:
        results.append(_ok("nonpositive_prices"))
    nan_core = frame[["open", "close", "adj_close"]].isna().any(axis=1)
    nan_other = frame[["high", "low", "volume"]].isna().any(axis=1) & ~nan_core
    if nan_core.any():
        results.append(CheckResult("missing_values", Severity.FAIL,
                                   f"{int(nan_core.sum())} bar(s) missing open/close/adj_close",
                                   {"dates": _iso(frame.index[nan_core])}))
    elif nan_other.any():
        results.append(CheckResult("missing_values", Severity.WARN,
                                   f"{int(nan_other.sum())} bar(s) missing high/low/volume",
                                   {"dates": _iso(frame.index[nan_other])}))
    else:
        results.append(_ok("missing_values"))
    return results


def check_ohlc(frame: pd.DataFrame, tolerance: float) -> CheckResult:
    body_high = frame[["open", "close"]].max(axis=1)
    body_low = frame[["open", "close"]].min(axis=1)
    over = (body_high / frame["high"] - 1).fillna(0)
    under = (1 - body_low / frame["low"]).fillna(0)
    inverted = (frame["low"] > frame["high"]).fillna(False)
    breach = np.maximum(over, under)
    bad = (breach > tolerance) | inverted
    minor = (breach > 1e-9) & ~bad
    if bad.any():
        return CheckResult("ohlc_consistency", Severity.FAIL,
                           f"{int(bad.sum())} bar(s) with open/close outside high/low beyond {tolerance:.2%}",
                           {"dates": _iso(frame.index[bad]), "max_breach": float(breach.max())})
    if minor.any():
        return CheckResult("ohlc_consistency", Severity.WARN,
                           f"{int(minor.sum())} bar(s) marginally outside high/low",
                           {"dates": _iso(frame.index[minor])})
    return _ok("ohlc_consistency")


def check_sessions(frame: pd.DataFrame, calendar: ExchangeCalendar, now: datetime,
                   policy: QualityPolicy) -> list[CheckResult]:
    results = []
    first, last = frame.index[0].date(), frame.index[-1].date()
    last_complete = calendar.last_completed_session(now)
    future = frame.index[frame.index > to_timestamp(last_complete)]
    if len(future):
        results.append(CheckResult("unfinished_session", Severity.FAIL,
                                   f"{len(future)} bar(s) dated after the last completed session {last_complete}",
                                   {"dates": _iso(future), "last_completed_session": str(last_complete)}))
    else:
        results.append(_ok("unfinished_session", last_completed_session=str(last_complete)))
    expected = pd.DatetimeIndex([pd.Timestamp(d) for d in calendar.sessions(first, min(last, last_complete))])
    extra = frame.index[~frame.index.isin(expected) & (frame.index <= to_timestamp(last_complete))]
    if len(extra):
        results.append(CheckResult("non_session_bars", Severity.FAIL,
                                   f"{len(extra)} bar(s) on non-session dates", {"dates": _iso(extra)}))
    else:
        results.append(_ok("non_session_bars"))
    missing_all = expected[~expected.isin(frame.index)]
    # Special sessions (Muhurat, weekend budget/DR sessions) are often not published by
    # third-party feeds (Yahoo has no bar for the Sunday 2026-02-01 session): WARN, never FAIL.
    special = pd.DatetimeIndex([d for d in missing_all if _is_special(calendar, d.date())])
    missing = missing_all[~missing_all.isin(special)]
    regular_expected = expected[~expected.isin(special)]
    recent = regular_expected[-policy.recent_window:]
    recent_missing = missing[missing.isin(recent)]
    ratio = len(missing) / len(regular_expected) if len(regular_expected) else 0.0
    details = {"expected_sessions": len(expected), "missing": len(missing), "missing_ratio": ratio,
               "missing_dates": _iso(missing, 50), "recent_missing_dates": _iso(recent_missing),
               "missing_special_sessions": _iso(special)}
    if len(recent_missing) > policy.max_recent_missing or ratio > policy.max_missing_ratio:
        results.append(CheckResult("missing_sessions", Severity.FAIL,
                                   f"{len(missing)} missing session(s) ({len(recent_missing)} recent)", details))
    elif len(missing) or len(special):
        results.append(CheckResult("missing_sessions", Severity.WARN,
                                   f"{len(missing)} missing regular session(s) within tolerance; "
                                   f"{len(special)} special session(s) not published", details))
    else:
        results.append(_ok("missing_sessions", expected_sessions=len(expected)))
    if last >= last_complete:
        results.append(_ok("staleness", last_bar=str(last), last_completed_session=str(last_complete)))
    else:
        after = [d for d in calendar.sessions(last, last_complete) if d > last]
        lag = sum(not _is_special(calendar, d) for d in after)
        details = {"last_bar": str(last), "last_completed_session": str(last_complete), "lag_sessions": lag,
                   "special_sessions_after_last_bar": [str(d) for d in after if _is_special(calendar, d)]}
        severity = Severity.FAIL if lag > policy.max_stale_sessions else Severity.WARN
        results.append(CheckResult("staleness", severity,
                                   f"last bar {last} lags last completed session {last_complete} by {lag} regular"
                                   f" session(s)", details))
    return results


def _is_special(calendar: ExchangeCalendar, d: date) -> bool:
    hours = calendar.session_hours(d)
    return hours is not None and hours.kind == "special"


def check_flat(frame: pd.DataFrame, policy: QualityPolicy) -> CheckResult:
    """Stale prices: unchanged close with zero volume (suspension, dead feed)."""
    flat = (frame["close"].diff() == 0) & (frame["volume"].fillna(0) <= 0)
    zero_volume = frame["volume"].fillna(0) <= 0
    trailing_zero = 0
    for value in reversed(zero_volume.to_list()):
        if not value:
            break
        trailing_zero += 1
    run = longest = 0
    for value in flat.to_list():
        run = run + 1 if value else 0
        longest = max(longest, run)
    details = {"trailing_zero_volume": trailing_zero, "longest_flat_run": longest}
    if trailing_zero >= policy.zero_volume_fail_sessions:
        return CheckResult("stale_prices", Severity.FAIL,
                           f"last {trailing_zero} bar(s) have zero volume (suspended or dead feed)", details)
    if longest >= policy.flat_run_sessions:
        return CheckResult("stale_prices", Severity.WARN,
                           f"{longest} consecutive unchanged zero-volume closes", details)
    return CheckResult("stale_prices", Severity.PASS, "ok", dict(details))


def _split_near(actions: Sequence[CorporateAction], stamp: pd.Timestamp, ratio: float) -> CorporateAction | None:
    for action in actions:
        if action.kind != SPLIT:
            continue
        if abs((pd.Timestamp(action.ex_date) - stamp).days) <= 3 and 0.7 <= ratio / action.price_factor <= 1.3:
            return action
    return None


def check_jumps(frame: pd.DataFrame, actions: Sequence[CorporateAction] | None,
                policy: QualityPolicy) -> CheckResult:
    actions = list(actions or [])
    unexplained: list[dict[str, Any]] = []
    explained: list[dict[str, Any]] = []
    for column in ("close", "adj_close"):
        series = frame[column].dropna()
        ratio = series / series.shift(1)
        moves = ratio - 1
        flagged = moves[(moves > policy.jump_up) | (moves < policy.jump_down)]
        for stamp, move in flagged.items():
            item = {"date": str(stamp.date()), "column": column, "return": float(move)}
            action = _split_near(actions, stamp, float(ratio.loc[stamp]))
            if action is not None:
                explained.append({**item, "split_ex_date": str(action.ex_date), "split_ratio": action.value})
            else:
                unexplained.append(item)
    if unexplained:
        return CheckResult("unexplained_jumps", Severity.FAIL,
                           f"{len(unexplained)} daily move(s) beyond [{policy.jump_down:.0%}, +{policy.jump_up:.0%}]"
                           " with no matching split", {"unexplained": unexplained[:20], "explained": explained[:20]})
    if explained:
        return CheckResult("unexplained_jumps", Severity.WARN,
                           f"{len(explained)} jump(s) explained by splits (unadjusted series)",
                           {"explained": explained[:20]})
    return _ok("unexplained_jumps")


def check_adjustment(frame: pd.DataFrame, actions: Sequence[CorporateAction] | None,
                     policy: QualityPolicy) -> CheckResult:
    """adj_close / close must be <= 1, non-decreasing, ~1 at the end, and step only on ex-dates."""
    tol = policy.adjustment_tolerance
    valid = frame[["close", "adj_close"]].dropna()
    valid = valid.loc[(valid > 0).all(axis=1)]
    if valid.empty:
        return _ok("adjustment_consistency", "no valid rows")
    factor = valid["adj_close"] / valid["close"]
    problems: list[str] = []
    severity = Severity.PASS
    details: dict[str, Any] = {"last_factor": float(factor.iloc[-1]), "min_factor": float(factor.min())}
    above = factor[factor > 1 + tol]
    if len(above):
        problems.append(f"adj_close exceeds close on {len(above)} bar(s)")
        details["above_one"] = _iso(above.index)
        severity = Severity.FAIL
    step = factor / factor.shift(1)
    decreasing = step[step < 1 - tol]
    if len(decreasing):
        problems.append(f"adjustment factor decreases on {len(decreasing)} bar(s)")
        details["decreasing"] = _iso(decreasing.index)
        severity = Severity.FAIL
    if abs(factor.iloc[-1] - 1) > tol:
        problems.append(f"latest adjustment factor {factor.iloc[-1]:.4f} != 1")
        severity = max(severity, Severity.WARN, key=lambda s: s.value)
    increases = step[step > 1 + tol]
    if actions is not None and len(increases):
        by_date: dict[pd.Timestamp, list[CorporateAction]] = {}
        for action in actions:
            by_date.setdefault(pd.Timestamp(action.ex_date), []).append(action)
        unexplained: list[dict[str, Any]] = []
        mismatched: list[dict[str, Any]] = []
        for stamp, value in increases.items():
            events = by_date.get(stamp, [])
            implied = 1 - 1 / float(value)  # fraction of prior price removed by the event
            if not events:
                unexplained.append({"date": str(stamp.date()), "implied_fraction": implied})
                continue
            dividends = [e for e in events if e.kind == DIVIDEND]
            if dividends and not any(e.kind == SPLIT for e in events):
                position = valid.index.get_loc(stamp)
                previous_close = float(valid["close"].iloc[position - 1])
                expected = sum(e.value for e in dividends) / previous_close
                if expected > 0 and not 0.75 <= implied / expected <= 1.25:
                    mismatched.append({"date": str(stamp.date()), "implied_fraction": implied,
                                       "dividend_fraction": expected})
        if unexplained:
            worst = max(item["implied_fraction"] for item in unexplained)
            problems.append(f"{len(unexplained)} adjustment step(s) without a corporate action")
            details["unexplained_steps"] = unexplained[:20]
            step_severity = Severity.FAIL if worst > policy.unexplained_adjustment_fail else Severity.WARN
            severity = max(severity, step_severity, key=lambda s: s.value)
        if mismatched:
            problems.append(f"{len(mismatched)} dividend step(s) inconsistent with dividend amount")
            details["mismatched_dividends"] = mismatched[:20]
            severity = max(severity, Severity.WARN, key=lambda s: s.value)
    elif actions is None and len(increases):
        details["note"] = "corporate actions unavailable; ex-date attribution skipped"
    if problems:
        return CheckResult("adjustment_consistency", severity, "; ".join(problems), details)
    return _ok("adjustment_consistency", **details)


def reconcile_closes(primary: pd.DataFrame, reference: pd.DataFrame, *, tolerance: float,
                     max_mismatch_ratio: float = 0.0, actions: Sequence[CorporateAction] | None = None,
                     reference_source: str = "reference", require_latest: bool = False) -> CheckResult:
    """Compare raw closes on common dates. A split-basis difference (one source
    back-adjusted, the other not) is accepted when it equals the cumulative split
    multiplier after that date."""
    if "close" in reference.columns and len(reference):
        ref_close = pd.to_numeric(reference["close"], errors="coerce")
        reference = reference.loc[np.isfinite(ref_close.to_numpy(dtype=float, na_value=np.nan))]
    common = primary.index.intersection(reference.index)
    if common.empty:
        severity = Severity.FAIL if require_latest else Severity.WARN
        return CheckResult("reconciliation", severity, f"no dates in common with {reference_source}")
    splits = [a for a in (actions or []) if a.kind == SPLIT]
    last = common[-1]
    mismatches: list[dict[str, Any]] = []
    basis_adjusted = 0
    for stamp in common:
        p, r = float(primary.at[stamp, "close"]), float(reference.at[stamp, "close"])
        if not (np.isfinite(p) and np.isfinite(r)) or r <= 0:
            mismatches.append({"date": str(stamp.date()), "primary": p, "reference": r})
            continue
        ratio = p / r
        if abs(ratio - 1) <= tolerance:
            continue
        multiplier = 1.0
        for split in splits:
            if stamp < pd.Timestamp(split.ex_date) <= last:
                multiplier *= split.value
        if multiplier != 1.0 and (abs(ratio * multiplier - 1) <= tolerance or abs(ratio / multiplier - 1) <= tolerance):
            basis_adjusted += 1
            continue
        mismatches.append({"date": str(stamp.date()), "primary": p, "reference": r, "rel_diff": ratio - 1})
    window = (max(primary.index[0], reference.index[0]), min(primary.index[-1], reference.index[-1]))
    only_reference = reference.index[(reference.index >= window[0]) & (reference.index <= window[1])
                                     & ~reference.index.isin(primary.index)]
    only_primary = primary.index[(primary.index >= reference.index[0]) & ~primary.index.isin(reference.index)]
    latest_unreconciled = primary.index[-1] not in reference.index
    ratio = len(mismatches) / len(common)
    details = {"reference_source": reference_source, "common_dates": len(common), "mismatches": mismatches[:20],
               "mismatch_ratio": ratio, "split_basis_differences": basis_adjusted,
               "dates_missing_from_primary": _iso(only_reference),
               "dates_missing_from_reference": _iso(only_primary),
               "latest_bar_reconciled": not latest_unreconciled}
    if ratio > max_mismatch_ratio:
        return CheckResult("reconciliation", Severity.FAIL,
                           f"{len(mismatches)}/{len(common)} close(s) differ from {reference_source} "
                           f"by >{tolerance:.2%}",
                           details)
    if latest_unreconciled and require_latest:
        return CheckResult("reconciliation", Severity.FAIL,
                           f"latest bar {primary.index[-1].date()} not available from {reference_source}", details)
    if mismatches or len(only_reference) or len(only_primary):
        return CheckResult("reconciliation", Severity.WARN,
                           f"{len(mismatches)} mismatch(es) within tolerance; {len(only_reference)} date(s) only in"
                           f" {reference_source}; {len(only_primary)} unreconciled primary date(s)"
                           + (" incl. the latest bar" if latest_unreconciled else ""), details)
    return _ok("reconciliation", f"{len(common)} closes agree with {reference_source}", **details)


def check_bars(frame: pd.DataFrame, *, market: Market, symbol: str, calendar: ExchangeCalendar,
               now: datetime | None = None, policy: QualityPolicy | None = None,
               corporate_actions: Sequence[CorporateAction] | None = None,
               reference: pd.DataFrame | None = None, reference_source: str = "reference",
               source: str | None = None) -> QualityReport:
    """Run every check and return a structured report (never raises for bad data)."""
    policy = policy or QualityPolicy()
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    source = source or str(frame.attrs.get("provenance", {}).get("source", "unknown"))
    checks: list[CheckResult] = [check_schema(frame)]

    def report() -> QualityReport:
        valid = checks[0].severity is not Severity.FAIL and len(frame)
        return QualityReport(market.value, symbol, source, datetime.now(UTC), now,
                             frame.index[0].date() if valid else None, frame.index[-1].date() if valid else None,
                             len(frame), tuple(checks), policy.block_on_warn)

    if checks[0].severity is Severity.FAIL:
        return report()
    if len(frame) < max(policy.min_bars, 1):
        checks.append(CheckResult("min_bars", Severity.FAIL, f"{len(frame)} bar(s) < {max(policy.min_bars, 1)}"))
        return report()
    checks.append(_ok("min_bars", bars=len(frame)))
    checks.extend(check_values(frame))
    checks.append(check_ohlc(frame, policy.ohlc_tolerance))
    try:
        checks.extend(check_sessions(frame, calendar, now, policy))
    except DataError as exc:
        checks.append(CheckResult("calendar", Severity.FAIL, str(exc)))
    checks.append(check_flat(frame, policy))
    checks.append(check_jumps(frame, corporate_actions, policy))
    checks.append(check_adjustment(frame, corporate_actions, policy))
    if reference is not None and len(reference):
        checks.append(reconcile_closes(frame, reference, tolerance=policy.reconcile_tolerance,
                                       max_mismatch_ratio=policy.reconcile_max_mismatch_ratio,
                                       actions=corporate_actions, reference_source=reference_source,
                                       require_latest=policy.require_reference))
    elif policy.require_reference:
        checks.append(CheckResult("reconciliation", Severity.FAIL, "reference source required but unavailable"))
    return report()


# -------------------------------------------------------------------- gate


class QualityGatedProvider(CalendarMixin):
    """``MarketDataProvider`` that refuses (raises ``DataQualityError``) on failed checks.

    ``reference`` (optional) is a second provider used for cross-source close
    reconciliation, e.g. NSE bhavcopy behind Yahoo ``.NS``. Reports are kept in
    ``last_reports`` and attached as ``frame.attrs["quality_report"]``.
    """

    def __init__(self, provider: Any, *, reference: Any | None = None, policy: QualityPolicy | None = None,
                 calendars: CalendarRegistry | None = None, now_fn: Callable[[], datetime] | None = None,
                 reference_window_sessions: int = 60,
                 on_report: Callable[[QualityReport], None] | None = None,
                 cross_checks: Sequence[Any] = ()) -> None:
        self.provider = provider
        self.reference = reference
        self.policy = policy or QualityPolicy()
        self.calendars = calendars if calendars is not None else provider.calendars
        provider_now: Callable[[], datetime] = getattr(provider, "now_fn", lambda: datetime.now(UTC))
        self.now_fn = now_fn or provider_now
        self.reference_window_sessions = reference_window_sessions
        self.on_report = on_report
        self.cross_checks = list(cross_checks)
        self.last_reports: dict[tuple[str, str], QualityReport] = {}

    @staticmethod
    def _corporate_actions(frame: pd.DataFrame) -> list[CorporateAction] | None:
        """Actions the provider attached (``None`` = source has no corporate-action feed)."""
        actions = frame.attrs.get("corporate_actions")
        return None if actions is None else list(actions)

    def _secondary(self, check: Any, instrument: Instrument, frame: pd.DataFrame, ref_start: date,
                   primary_source: str) -> CheckResult | None:
        """Optional extra cross-check (e.g. Tiingo/Alpaca): reported, never blocking (at most WARN)."""
        name = str(getattr(check, "name", "secondary"))
        if name == primary_source or not check.supports(instrument.market):
            return None
        label = f"cross_check:{name}"
        try:
            other = check.get_daily_bars(instrument, ref_start, frame.index[-1].date())
        except DataError as exc:
            return CheckResult(label, Severity.PASS, f"{name} unavailable: {type(exc).__name__}: {exc}",
                               {"source": name, "skipped": True})
        result = reconcile_closes(frame.loc[frame.index >= pd.Timestamp(ref_start)], other,
                                  tolerance=self.policy.reconcile_tolerance, max_mismatch_ratio=0.0,
                                  actions=self._corporate_actions(frame), reference_source=name)
        severity = Severity.WARN if result.severity is not Severity.PASS else Severity.PASS
        return CheckResult(label, severity, result.message, {"source": name, **result.details})

    def evaluate(self, instrument: Instrument, start: date, end: date) -> tuple[pd.DataFrame, QualityReport]:
        frame = self.provider.get_daily_bars(instrument, start, end)
        calendar = self.calendar(instrument.market)
        now = self.now_fn()
        reference_frame, reference_name = None, "reference"
        notes: list[CheckResult] = []
        primary_source = str(frame.attrs.get("provenance", {}).get("source", ""))
        ref_start = frame.index[0].date() if len(frame) else start
        if len(frame):
            try:
                sessions = calendar.sessions(frame.index[0].date(), frame.index[-1].date())
            except DataError:
                sessions = []
            if len(sessions) >= self.reference_window_sessions:
                ref_start = sessions[-self.reference_window_sessions]
        reference = self.reference
        pick = getattr(reference, "reference_for", None)
        if reference is not None and callable(pick):
            try:
                reference = pick(instrument, primary_source)
            except DataError:
                reference = None
        if reference is not None and len(frame):
            reference_name = getattr(reference, "name", "reference")
            try:
                reference_frame = reference.get_daily_bars(instrument, ref_start, frame.index[-1].date())
                reference_name = str(reference_frame.attrs.get("provenance", {}).get("source", reference_name))
            except DataError as exc:
                severity = Severity.FAIL if self.policy.require_reference else Severity.WARN
                notes.append(CheckResult("reconciliation", severity, f"{reference_name} unavailable: {exc}"))
        report = check_bars(
            frame, market=instrument.market, symbol=instrument.symbol, calendar=calendar, now=now,
            policy=replace(self.policy, require_reference=self.policy.require_reference and not notes),
            corporate_actions=self._corporate_actions(frame),
            reference=reference_frame, reference_source=reference_name,
        )
        if len(frame):
            for check in self.cross_checks:
                result = self._secondary(check, instrument, frame, ref_start, primary_source)
                if result is not None:
                    notes.append(result)
        if notes:
            report = replace(report, checks=report.checks + tuple(notes))
        frame.attrs["quality_report"] = report.to_dict()
        self.last_reports[(instrument.market.value, instrument.symbol)] = report
        if self.on_report is not None:
            self.on_report(report)
        return frame, report

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        frame, report = self.evaluate(instrument, start, end)
        report.raise_if_untradeable()
        return frame
