"""Shared constants, report models and serialization helpers for calendar synchronisation."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from ..errors import SchemaError

log = logging.getLogger("trading_system.data.calendar_sync")

PARSER_VERSION = "calendar_sync/1"
SNAPSHOT_SCHEMA = 1
NSE_HOME_URL = "https://www.nseindia.com/"
NYSE_CALENDAR_URL = "https://www.nyse.com/trade/hours-calendars"
# The bundled NSE calendar was verified against every bhavcopy archive file up to this date.
BUNDLED_NSE_VERIFIED_THROUGH = date(2026, 11, 6)
NSE_HOLIDAY_COUNT = (5, 25)        # rows per year in the official CM list (weekend holidays included)
NYSE_HOLIDAY_COUNT = (8, 12)       # full-day holidays per year in the NYSE table
NYSE_MAX_RULE_DISAGREEMENTS = 2    # more differences than this per year => likely misparse => reject
HISTORY_KEEP = 20
SYNC_INTERVAL = timedelta(days=7)
DAILY_INTERVAL = timedelta(hours=20)   # "daily" with scheduler jitter tolerance
REFUSED_BACKOFF = timedelta(days=3)
ROLLOVER_LEAD_DAYS = 31            # 1 December
ROLLOVER_GRACE_DAYS = 15           # keep syncing daily until 15 January
VERIFY_DAYS = 30
DISCOVERED_SESSION_HOURS = (time(9, 15), time(15, 30))

NSE = "nse"
NYSE = "nyse"

HttpFactory = Callable[[str], Any]


class CalendarValidationError(SchemaError):
    """A calendar payload failed validation; it is rejected and the previous snapshot kept."""


@dataclass(frozen=True)
class CalendarAlert:
    level: str            # INFO | WARNING | ERROR | CRITICAL
    title: str
    body: str = ""
    market: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"level": self.level, "title": self.title, "body": self.body, "market": self.market,
                "details": dict(self.details)}


@dataclass
class SyncReport:
    source: str
    market: str
    status: str = "error"   # updated | unchanged | rejected | refused | unavailable | error
    alerts: list[CalendarAlert] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in ("updated", "unchanged")

    def alert(self, level: str, title: str, body: str = "", **details: Any) -> None:
        self.alerts.append(CalendarAlert(level, title, body, self.market, details))

    def summary(self) -> dict[str, Any]:
        return {"source": self.source, "status": self.status, "alerts": [a.title for a in self.alerts],
                **self.details}


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _clock(hour: int, minute: int, meridiem: str | None) -> time:
    if meridiem:
        pm = meridiem.strip().lower().startswith("p")
        if pm and hour < 12:
            hour += 12
        elif not pm and hour == 12:
            hour = 0
    return time(hour, minute)


def _strip_volatile(content: Mapping[str, Any]) -> Any:
    """Content without fetch timestamps/hashes, to decide whether anything substantive changed."""
    volatile = {"fetched_at", "payload_sha256", "recorded_at", "verified_at", "last_fetch", "rows",
                "parser_version"}

    def strip(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {k: strip(v) for k, v in value.items() if k not in volatile}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value

    return strip(content)
