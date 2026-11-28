"""Automatic, validated synchronisation of exchange calendars - no manual edits.

Official sources (no credentials, polite ``HttpClient``):

* **NSE holiday list** - ``/api/holiday-master?type=trading`` (cash-market ``CM`` rows). The API is
  requested after one ordinary GET of the public homepage in the same HTTP session (standard cookies,
  as any browser receives). HTTP 401/403/429 trips the client's circuit breaker: the sync reports
  "source refused", alerts, and keeps the last good snapshot. Nothing is bypassed.
* **NSE ground truth for past dates** - the bhavcopy archive. A session took place iff an archive
  file embeds that date in ``DATE1``. :func:`verify_nse_sessions` checks the last ~30 days and records
  discovered special sessions (Muhurat, weekend Budget sessions, which are announced only in
  circulars) and unannounced holidays, with provenance, alerting on every disagreement.
* **NYSE** - https://www.nyse.com/trade/hours-calendars (holiday table + early-close footnotes). It is
  compared with the rule-based :class:`USCalendar`; officially published extra closures and early
  closes are recorded, disagreements alerted, nothing invented.

Snapshots are JSON envelopes (content + sha256 + provenance: source URL, fetched_at UTC, raw payload
sha256, parser version, years covered) written atomically to ``<state_dir>/calendars/{nse,nyse}.json``
with the last :data:`HISTORY_KEEP` versions under ``history/`` and raw payloads under ``raw/``. A payload
is validated before it is accepted; an invalid payload is rejected (alert) and the previous snapshot kept.

:func:`load_calendars` overlays the bundled calendars with the latest valid snapshot, so a newly published
year becomes usable as soon as it is synced. Unknown years still raise ``CalendarCoverageError``: the
system fails closed for unknown dates and never guesses. :func:`coverage_alerts` warns from 1 December
when next year's list is missing and is critical when the current year is not covered.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from trading_system.core.models import Market

from .common import (
    BUNDLED_NSE_VERIFIED_THROUGH,
    DAILY_INTERVAL,
    DISCOVERED_SESSION_HOURS,
    HISTORY_KEEP,
    NSE,
    NSE_HOLIDAY_COUNT,
    NSE_HOME_URL,
    NYSE,
    NYSE_CALENDAR_URL,
    NYSE_HOLIDAY_COUNT,
    NYSE_MAX_RULE_DISAGREEMENTS,
    PARSER_VERSION,
    REFUSED_BACKOFF,
    ROLLOVER_GRACE_DAYS,
    ROLLOVER_LEAD_DAYS,
    SNAPSHOT_SCHEMA,
    SYNC_INTERVAL,
    VERIFY_DAYS,
    CalendarAlert,
    CalendarValidationError,
    HttpFactory,
    SyncReport,
    _utc_iso,
    log,
)
from .nse import (
    NseHolidayList,
    fetch_nse_holiday_master_response,
    parse_nse_holiday_rows,
    parse_session_window,
    sync_nse_holidays,
    validate_nse_list,
)
from .nyse import (
    NyseCalendarPage,
    compare_nyse_with_rules,
    parse_nyse_hours_calendar,
    sync_nyse_calendar,
    validate_nyse_page,
)
from .store import (
    CalendarStore,
    coverage_alerts,
    covers_year,
    load_calendars,
    nse_calendar_from_snapshot,
    sync_due,
    us_calendar_from_snapshot,
)
from .verify import bhavcopy_dates, verify_nse_sessions

_SYNCS: dict[str, Callable[..., SyncReport]] = {NSE: sync_nse_holidays, NYSE: sync_nyse_calendar}

__all__ = [
    "BUNDLED_NSE_VERIFIED_THROUGH", "DAILY_INTERVAL", "DISCOVERED_SESSION_HOURS", "HISTORY_KEEP", "NSE",
    "NSE_HOLIDAY_COUNT", "NSE_HOME_URL", "NYSE", "NYSE_CALENDAR_URL", "NYSE_HOLIDAY_COUNT",
    "NYSE_MAX_RULE_DISAGREEMENTS", "PARSER_VERSION", "REFUSED_BACKOFF", "ROLLOVER_GRACE_DAYS",
    "ROLLOVER_LEAD_DAYS", "SNAPSHOT_SCHEMA", "SYNC_INTERVAL", "VERIFY_DAYS",
    "CalendarAlert", "CalendarStore", "CalendarValidationError", "HttpFactory", "NseHolidayList",
    "NyseCalendarPage", "SyncReport", "bhavcopy_dates", "compare_nyse_with_rules", "coverage_alerts",
    "covers_year", "fetch_nse_holiday_master_response", "load_calendars", "nse_calendar_from_snapshot",
    "parse_nse_holiday_rows", "parse_nyse_hours_calendar", "parse_session_window", "run_calendar_sync",
    "run_calendar_verify", "sync_due", "sync_nse_holidays", "sync_nyse_calendar", "us_calendar_from_snapshot",
    "validate_nse_list", "validate_nyse_page", "verify_nse_sessions",
]


def run_calendar_sync(state_dir: str | Path, *, now: datetime, http_factory: HttpFactory,
                      force: bool = False) -> tuple[dict[str, Any], list[CalendarAlert]]:
    """One scheduler tick: sync each source when due (weekly; daily in the rollover window), then coverage."""
    store = CalendarStore(state_dir)
    state = store.load_state()
    calendars = load_calendars(state_dir)
    summary: dict[str, Any] = {}
    alerts: list[CalendarAlert] = []
    syncs = {NSE: sync_nse_holidays, NYSE: sync_nyse_calendar}
    for name, sync in syncs.items():
        due, reason = (True, "forced") if force else sync_due(name, state, calendars, now)
        if not due:
            summary[name] = {"status": "skipped", "reason": reason}
            continue
        market = Market.IN.value if name == NSE else Market.US.value
        try:
            report = sync(state_dir, http_factory(name), now=now, store=store)
        except Exception as exc:  # keep the other market's sync and the coverage check running
            log.exception("calendar sync %s failed", name)
            report = SyncReport(name, market, "error")
            report.alert("ERROR", f"{name.upper()} calendar sync failed", f"{type(exc).__name__}: {exc}")
        previous = dict(state.get(name) or {})
        state[name] = {"last_attempt": _utc_iso(now), "last_status": report.status,
                       "last_success": _utc_iso(now) if report.ok else previous.get("last_success")}
        summary[name] = {"reason": reason, **report.summary()}
        alerts.extend(report.alerts)
    store.save_state(state)
    coverage = coverage_alerts(load_calendars(state_dir), now)
    alerts.extend(coverage)
    summary["coverage"] = [f"{a.level}: {a.title}" for a in coverage]
    return summary, alerts


def run_calendar_verify(state_dir: str | Path, *, now: datetime, http_factory: HttpFactory,
                        documents: Any = None, days: int = VERIFY_DAYS) -> tuple[dict[str, Any], list[CalendarAlert]]:
    """Weekly NSE verification of the last ``days`` days against the bhavcopy archive."""
    store = CalendarStore(state_dir)
    report = verify_nse_sessions(state_dir, http_factory(NSE), now=now, days=days, documents=documents, store=store)
    state = store.load_state()
    state["nse_verify"] = {"last_attempt": _utc_iso(now), "last_status": report.status,
                           "window": report.details.get("window")}
    store.save_state(state)
    return report.summary(), list(report.alerts)
