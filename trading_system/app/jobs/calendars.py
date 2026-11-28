"""Calendar maintenance jobs: official holiday-list sync and bhavcopy verification (no manual edits).

* ``calendar_sync`` - ticks daily; fetches the NSE holiday-master list and the NYSE hours-calendars
  page weekly, and daily inside the 1 Dec - 15 Jan rollover window while next (or the current) year's
  list is still missing. Coverage alerts are evaluated on every tick (from 1 Dec if next year is
  missing; CRITICAL if the current year is not covered).
* ``calendar_verify`` - weekly; checks the last 30 days of NSE sessions against the bhavcopy archive
  (ground truth for past dates) and records discovered special sessions / unannounced holidays.

Snapshots, history and job state live under ``<state_dir>/calendars/``; production code reads them via
``trading_system.data.calendar_sync.load_calendars`` (see ``app.data.build_data_stack``).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from trading_system.core.layout import MARKET_DATA_DB_NAME, StateLayout
from trading_system.data.calendar_sync import (
    NSE,
    NYSE,
    CalendarAlert,
    run_calendar_sync,
    run_calendar_verify,
)
from trading_system.data.http import REFUSED_STATUSES, HttpClient, RetryPolicy
from trading_system.ops.maintenance import JobContext, MaintenanceJob, register

log = logging.getLogger("trading_system.app.jobs.calendars")

STORE_FILENAME = MARKET_DATA_DB_NAME


def make_http(source: str) -> HttpClient:
    """Polite clients; 401/403/429 trip the circuit breaker (reported as "source refused", never bypassed)."""
    if source == NSE:
        from trading_system.data.providers.nse import nse_http

        return nse_http(retry=RetryPolicy(max_attempts=3, retry_statuses=frozenset({408, 425, 500, 502, 503, 504}),
                                          deny_statuses=REFUSED_STATUSES))
    if source == NYSE:
        return HttpClient(name="nyse", min_interval=1.0, timeout=25.0,
                          retry=RetryPolicy(max_attempts=3, deny_statuses=frozenset({401, 403})))
    raise ValueError(f"unknown calendar source {source!r}")


def _emit(ctx: JobContext, alerts: Iterable[CalendarAlert]) -> None:
    for alert in alerts:
        ctx.alerts.maintenance(alert.level, alert.title, alert.body, market=alert.market, details=dict(alert.details))


def calendar_sync(ctx: JobContext) -> dict[str, Any]:
    summary, alerts = run_calendar_sync(ctx.state_dir, now=ctx.now, http_factory=lambda name: make_http(name))
    _emit(ctx, alerts)
    return summary


def calendar_verify(ctx: JobContext) -> dict[str, Any]:
    documents = None
    store_path = StateLayout(ctx.state_dir).market_data_db
    if store_path.exists():
        from trading_system.data.store import BarStore

        documents = BarStore(store_path)
    try:
        summary, alerts = run_calendar_verify(ctx.state_dir, now=ctx.now, http_factory=lambda name: make_http(name),
                                              documents=documents)
    finally:
        if documents is not None:
            documents.close()
    _emit(ctx, alerts)
    return summary


register(MaintenanceJob(
    "calendar_sync", timedelta(days=1), calendar_sync,
    "Sync official NSE/NYSE holiday calendars (weekly; daily during the Dec-Jan rollover) + coverage alerts"))
register(MaintenanceJob(
    "calendar_verify", timedelta(days=7), calendar_verify,
    "Verify the last 30 days of NSE sessions against the bhavcopy archive"))
