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

import csv
import hashlib
import html
import io
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from trading_system.core.models import Market

from .calendars import (
    IST,
    NSE_HOLIDAY_MASTER_URL,
    US_SPECIAL_CLOSURES,
    ExchangeCalendar,
    NSECalendar,
    SessionHours,
    SpecialSession,
    USCalendar,
    us_early_closes,
    us_holidays,
)
from .errors import (
    AccessDeniedError,
    CalendarCoverageError,
    DataUnavailableError,
    SchemaError,
    TransientSourceError,
)
from .providers.nse import BHAVCOPY_URL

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


class CalendarValidationError(SchemaError):
    """A calendar payload failed validation; it is rejected and the previous snapshot kept."""


# --------------------------------------------------------------------------- reports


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


# --------------------------------------------------------------------------- storage


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


class CalendarStore:
    """Snapshots, history, raw payloads and job state under ``<state_dir>/calendars/``."""

    def __init__(self, state_dir: str | Path, *, keep: int = HISTORY_KEEP) -> None:
        self.root = Path(state_dir) / "calendars"
        self.keep = max(1, keep)

    def path(self, name: str) -> Path:
        return self.root / f"{name}.json"

    def history(self, name: str) -> list[Path]:
        folder = self.root / "history"
        return sorted(folder.glob(f"{name}-*.json"), reverse=True) if folder.is_dir() else []

    def load(self, name: str) -> dict[str, Any]:
        """Latest valid snapshot content (``{}`` when none). A corrupt file falls back to history."""
        for candidate in [self.path(name), *self.history(name)]:
            content = self._read(candidate, name)
            if content is not None:
                if candidate != self.path(name):
                    log.warning("calendar snapshot %s invalid; using history file %s", self.path(name), candidate)
                return content
        return {}

    def _read(self, path: Path, name: str) -> dict[str, Any] | None:
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(envelope, dict) or envelope.get("schema") != SNAPSHOT_SCHEMA
                or envelope.get("name") != name or not isinstance(envelope.get("content"), dict)):
            log.warning("calendar snapshot %s has an unexpected envelope", path)
            return None
        content: dict[str, Any] = envelope["content"]
        if _sha256(_canonical(content)) != envelope.get("content_sha256"):
            log.warning("calendar snapshot %s failed its checksum", path)
            return None
        try:
            _BUILDERS[name](content)
        except SchemaError as exc:
            log.warning("calendar snapshot %s is invalid: %s", path, exc)
            return None
        return content

    def save(self, name: str, content: Mapping[str, Any], *, now: datetime) -> Path:
        _BUILDERS[name](content)  # never persist something load() would reject
        digest = _sha256(_canonical(content))
        envelope = {"schema": SNAPSHOT_SCHEMA, "name": name, "parser_version": PARSER_VERSION,
                    "written_at": _utc_iso(now), "content_sha256": digest, "content": content}
        data = json.dumps(envelope, indent=2, sort_keys=True, ensure_ascii=False, default=str).encode()
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        _atomic_write(self.root / "history" / f"{name}-{stamp}-{digest[:12]}.json", data)
        _atomic_write(self.path(name), data)
        self._prune(self.root / "history", f"{name}-")
        return self.path(name)

    def save_raw(self, name: str, raw: bytes, *, now: datetime, ext: str) -> Path:
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        path = self.root / "raw" / f"{name}-{stamp}-{_sha256(raw)[:12]}.{ext}"
        _atomic_write(path, raw)
        self._prune(self.root / "raw", f"{name}-")
        return path

    def _prune(self, folder: Path, prefix: str) -> None:
        files = sorted(p for p in folder.glob(f"{prefix}*") if p.name[len(prefix):len(prefix) + 1].isdigit())
        for old in files[:-self.keep]:
            old.unlink(missing_ok=True)

    def load_state(self) -> dict[str, Any]:
        try:
            data = json.loads((self.root / "job_state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return dict(data) if isinstance(data, dict) else {}

    def save_state(self, state: Mapping[str, Any]) -> None:
        _atomic_write(self.root / "job_state.json",
                      json.dumps(dict(state), indent=2, sort_keys=True, default=str).encode())


# --------------------------------------------------------------------------- snapshot -> calendar


def _special(day: date, entry: Mapping[str, Any], default_source: str) -> SpecialSession:
    open_, close = time.fromisoformat(str(entry["open"])), time.fromisoformat(str(entry["close"]))
    if not open_ < close:
        raise ValueError(f"special session {day} opens at/after its close")
    return SpecialSession(day, SessionHours(open_, close, "special", str(entry.get("description", ""))),
                          str(entry.get("source", default_source)))


def nse_calendar_from_snapshot(content: Mapping[str, Any], base: NSECalendar | None = None) -> NSECalendar:
    """Bundled NSE calendar overlaid with a synced snapshot (synced years replace bundled ones)."""
    base = base or NSECalendar.bundled()
    try:
        holidays = dict(base.holidays)
        years = set(base.covered_years)
        synced: dict[int, Any] = {}
        for year_text, entry in dict(content.get("years", {})).items():
            year = int(year_text)
            parsed = {date.fromisoformat(iso): str(name) for iso, name in dict(entry["holidays"]).items()}
            if any(d.year != year for d in parsed):
                raise ValueError(f"holiday outside its year {year}")
            holidays = {d: n for d, n in holidays.items() if d.year != year}
            holidays.update(parsed)
            years.add(year)
            synced[year] = {k: v for k, v in dict(entry).items() if k != "holidays"}
        discovered_holidays = {date.fromisoformat(iso): dict(entry)
                               for iso, entry in dict(content.get("discovered_holidays", {})).items()}
        for day, entry in discovered_holidays.items():
            holidays.setdefault(day, str(entry.get("description", "Unannounced closure")))
        specials: dict[date, SpecialSession] = {}
        for iso, entry in dict(content.get("discovered_sessions", {})).items():
            day = date.fromisoformat(iso)
            specials[day] = _special(day, entry, "NSE bhavcopy archive")
        specials.update(base.special_sessions)
        for iso, entry in dict(content.get("special_sessions", {})).items():
            day = date.fromisoformat(iso)
            specials[day] = _special(day, entry, NSE_HOLIDAY_MASTER_URL)
        for day in discovered_holidays:
            specials.pop(day, None)
        for iso, entry in dict(content.get("verified", {})).items():
            date.fromisoformat(iso)
            bool(entry["session"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise SchemaError(f"Invalid NSE calendar snapshot: {exc}") from exc
    provenance = dict(base.provenance)
    provenance["synced"] = synced
    provenance["last_fetch"] = content.get("last_fetch")
    return NSECalendar(holidays, frozenset(years), specials, base.regular, base.completion_buffer, provenance)


def us_calendar_from_snapshot(content: Mapping[str, Any], base: USCalendar | None = None) -> USCalendar:
    """Rule-based US calendar plus officially published extra closures / early closes."""
    base = base or USCalendar()
    try:
        closures = dict(base.extra_closures)
        for iso, entry in dict(content.get("extra_closures", {})).items():
            closures[date.fromisoformat(iso)] = str(dict(entry)["description"])
        early = dict(base.extra_early_closes)
        for iso, entry in dict(content.get("early_closes", {})).items():
            close = time.fromisoformat(str(dict(entry)["close"]))
            if not time(9, 30) < close <= time(16, 0):
                raise ValueError(f"implausible close {close} on {iso}")
            early[date.fromisoformat(iso)] = (close, str(entry.get("description", "")))
        published = set(base.published_years) | {int(y) for y in dict(content.get("published_years", {}))}
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise SchemaError(f"Invalid NYSE calendar snapshot: {exc}") from exc
    provenance = dict(base.provenance)
    provenance["published"] = {y: {k: v for k, v in dict(e).items() if k not in ("holidays", "early_closes")}
                               for y, e in dict(content.get("published_years", {})).items()}
    return USCalendar(base.first_year, base.last_year, base.completion_buffer, closures, early,
                      frozenset(published), provenance)


_BUILDERS: dict[str, Callable[[Mapping[str, Any]], ExchangeCalendar]] = {
    NSE: nse_calendar_from_snapshot, NYSE: us_calendar_from_snapshot}


def load_calendars(state_dir: str | Path | None) -> dict[Market, ExchangeCalendar]:
    """Bundled calendars overlaid with the latest valid synced snapshots under ``<state_dir>/calendars``.

    Years nobody has verified still raise ``CalendarCoverageError`` (fail closed; never guessed).
    """
    if state_dir is None:
        return {Market.IN: NSECalendar.bundled(), Market.US: USCalendar()}
    store = CalendarStore(state_dir)
    return {Market.IN: nse_calendar_from_snapshot(store.load(NSE)),
            Market.US: us_calendar_from_snapshot(store.load(NYSE))}


# --------------------------------------------------------------------------- coverage alerts


def covers_year(calendar: ExchangeCalendar, year: int) -> bool:
    """Whether the calendar has verified data (NSE) or validated rules (US) for ``year``."""
    covered = getattr(calendar, "covered_years", None)
    if covered is not None:
        return year in covered
    try:
        calendar.is_session(date(year, 1, 2))
        calendar.is_session(date(year, 12, 30))
    except CalendarCoverageError:
        return False
    return True


def _in_rollover(today: date, lead_days: int) -> int | None:
    """Days left until next year's 1 January when inside the lead window, else ``None``."""
    left = (date(today.year + 1, 1, 1) - today).days
    return left if left <= lead_days else None


def coverage_alerts(calendars: Mapping[Market, ExchangeCalendar], now: datetime, *,
                    lead_days: int = ROLLOVER_LEAD_DAYS) -> list[CalendarAlert]:
    """Calendar-coverage alerts: next year missing from 1 Dec (lead window); current year missing (critical)."""
    if now.tzinfo is None:
        raise ValueError("coverage_alerts needs a timezone-aware 'now'.")
    out: list[CalendarAlert] = []
    for market, calendar in calendars.items():
        today = now.astimezone(calendar.tz).date()
        name = "NSE" if market is Market.IN else "NYSE"
        if not covers_year(calendar, today.year):
            out.append(CalendarAlert(
                "CRITICAL", f"{name} {today.year} trading calendar missing",
                f"No verified {name} calendar for {today.year}: every {market.value} trading day is refused "
                f"(fail closed) until the official list is synced.", market.value,
                {"year": today.year, "covered": False}))
            continue
        left = _in_rollover(today, lead_days)
        if left is None:
            continue
        nxt = today.year + 1
        if not covers_year(calendar, nxt):
            level = "ERROR" if left <= 7 else "WARNING"
            out.append(CalendarAlert(
                level, f"{name} {nxt} holiday list not yet available",
                f"The official {name} {nxt} trading-holiday list has not been synced ({left} day(s) left). "
                f"The sync retries daily; from 1 Jan {nxt} {market.value} trading is refused until it is "
                "published - no dates are guessed.", market.value, {"year": nxt, "days_left": left}))
        elif isinstance(calendar, USCalendar) and nxt not in calendar.published_years:
            out.append(CalendarAlert(
                "WARNING", f"NYSE {nxt} published calendar not yet synced",
                f"NYSE rules cover {nxt}, but the official NYSE {nxt} holiday table has not been synced "
                f"({left} day(s) left), so ad-hoc closures/early closes may be missing.", market.value,
                {"year": nxt, "days_left": left}))
    return out


def sync_due(name: str, job_state: Mapping[str, Any], calendars: Mapping[Market, ExchangeCalendar],
             now: datetime, *, interval: timedelta = SYNC_INTERVAL,
             lead_days: int = ROLLOVER_LEAD_DAYS, grace_days: int = ROLLOVER_GRACE_DAYS) -> tuple[bool, str]:
    """Weekly normally; daily inside the Dec 1 - Jan 15 rollover window while the needed year is missing."""
    entry = job_state.get(name) or {}
    last = _parse_dt(entry.get("last_attempt"))
    if last is None:
        return True, "never synced"
    elapsed = now - last
    if entry.get("last_status") == "refused" and elapsed < REFUSED_BACKOFF:
        return False, "source refused recently; backing off"
    calendar = calendars.get(Market.IN if name == NSE else Market.US)
    if calendar is not None:
        today = now.astimezone(calendar.tz).date()
        needed: int | None = None
        if not covers_year(calendar, today.year) or (
                today.month == 1 and today.day <= grace_days and _missing_published(calendar, today.year)):
            needed = today.year
        elif _in_rollover(today, lead_days) is not None and _missing_published(calendar, today.year + 1):
            needed = today.year + 1
        if needed is not None:
            return (elapsed >= DAILY_INTERVAL,
                    f"rollover: {needed} not yet synced (daily)" if elapsed >= DAILY_INTERVAL else "synced today")
    if elapsed >= interval:
        return True, "weekly"
    return False, f"next weekly sync after {_utc_iso(last + interval)}"


def _missing_published(calendar: ExchangeCalendar, year: int) -> bool:
    if isinstance(calendar, USCalendar):
        return year not in calendar.published_years
    return not covers_year(calendar, year)


# --------------------------------------------------------------------------- NSE holiday list


@dataclass(frozen=True)
class NseHolidayList:
    holidays: dict[int, dict[date, str]]
    special_sessions: dict[date, SpecialSession]
    unparsed_sessions: dict[date, str]
    rows: int


_SESSION_RE = re.compile(
    r"(\d{1,2})[:.](\d{2})\s*([ap]\.?\s*m\.?)?\s*(?:-|\u2013|to)\s*(\d{1,2})[:.](\d{2})\s*([ap]\.?\s*m\.?)?", re.I)


def _clock(hour: int, minute: int, meridiem: str | None) -> time:
    if meridiem:
        pm = meridiem.strip().lower().startswith("p")
        if pm and hour < 12:
            hour += 12
        elif not pm and hour == 12:
            hour = 0
    return time(hour, minute)


def parse_session_window(text: str) -> tuple[time, time] | None:
    """``"18:15-19:15"`` / ``"6:15 PM - 7:15 PM"`` -> (open, close); ``None`` if not unambiguous."""
    match = _SESSION_RE.search(text)
    if not match:
        return None
    try:
        open_ = _clock(int(match[1]), int(match[2]), match[3] or match[6])
        close = _clock(int(match[4]), int(match[5]), match[6] or match[3])
    except ValueError:
        return None
    return (open_, close) if open_ < close else None


def parse_nse_holiday_rows(payload: Any, *, segment: str = "CM") -> NseHolidayList:
    """Strict parse of the holiday-master payload (schema, duplicates, weekday labels, session windows)."""
    if not isinstance(payload, Mapping):
        raise CalendarValidationError("NSE holiday-master payload is not a JSON object.")
    rows = payload.get(segment)
    if not isinstance(rows, list) or not rows:
        raise CalendarValidationError(f"NSE holiday-master payload has no '{segment}' rows.")
    holidays: dict[int, dict[date, str]] = {}
    specials: dict[date, SpecialSession] = {}
    unparsed: dict[date, str] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping) or not isinstance(row.get("tradingDate"), str):
            raise CalendarValidationError(f"NSE holiday row {index} has no tradingDate.")
        try:
            day = datetime.strptime(row["tradingDate"].strip(), "%d-%b-%Y").replace(tzinfo=UTC).date()
        except ValueError as exc:
            raise CalendarValidationError(f"NSE holiday row {index}: bad tradingDate {row['tradingDate']!r}") from exc
        if any(day in days for days in holidays.values()):
            raise CalendarValidationError(f"Duplicate NSE holiday date {day}.")
        label = row.get("weekDay")
        if isinstance(label, str) and label.strip() and label.strip().lower() != day.strftime("%A").lower():
            raise CalendarValidationError(f"NSE holiday {day} is a {day:%A}, payload says {label!r}.")
        description = row.get("description")
        if not isinstance(description, str):
            raise CalendarValidationError(f"NSE holiday {day} has no description.")
        holidays.setdefault(day.year, {})[day] = description.strip()
        windows = [str(row[key]).strip() for key in ("morning_session", "evening_session")
                   if row.get(key) not in (None, "", "-")]
        if windows:
            parsed = [parse_session_window(w) for w in windows]
            if all(p is not None for p in parsed):
                opens = [p[0] for p in parsed if p is not None]
                closes = [p[1] for p in parsed if p is not None]
                specials[day] = SpecialSession(
                    day, SessionHours(min(opens), max(closes), "special", f"{description.strip()} (special session)"),
                    NSE_HOLIDAY_MASTER_URL)
            else:
                unparsed[day] = "; ".join(windows)
    return NseHolidayList(holidays, specials, unparsed, len(rows))


def _verified_status(day: date, verified: Mapping[str, Any]) -> bool | None:
    entry = verified.get(day.isoformat())
    if isinstance(entry, Mapping) and "session" in entry:
        return bool(entry["session"])
    bundled = NSECalendar.bundled()
    if day <= BUNDLED_NSE_VERIFIED_THROUGH and day.year in bundled.covered_years:
        return bundled.is_session(day)
    return None


def validate_nse_list(parsed: NseHolidayList, *, now: datetime, current: NSECalendar,
                      verified: Mapping[str, Any], discovered: Mapping[str, Any] | None = None,
                      ) -> dict[int, dict[str, list[str]]]:
    """Reject implausible lists; return per-year ``{"added": [...], "removed": [...]}`` vs ``current``.

    ``discovered`` holidays (bhavcopy-proven closures) stay in force whatever the official list says, so
    they are excluded from the comparison.
    """
    today = now.astimezone(IST).date()
    bad_years = [y for y in parsed.holidays if not today.year - 1 <= y <= today.year + 1]
    if bad_years:
        raise CalendarValidationError(f"Implausible NSE holiday year(s) {sorted(bad_years)} fetched on {today}.")
    lo, hi = NSE_HOLIDAY_COUNT
    proven_closed = {date.fromisoformat(iso) for iso in (discovered or {})}
    changes: dict[int, dict[str, list[str]]] = {}
    for year, days in sorted(parsed.holidays.items()):
        if not lo <= len(days) <= hi:
            raise CalendarValidationError(f"NSE {year} list has {len(days)} holidays (expected {lo}-{hi}).")
        old = ({d for d in current.holidays if d.year == year} - proven_closed
               if year in current.covered_years else set())
        added, removed = sorted(set(days) - old), sorted(old - set(days))
        for day in sorted(set(added) | set(removed)):
            if day >= today or day.weekday() >= 5 or day in current.special_sessions or day in proven_closed:
                continue
            known = _verified_status(day, verified)
            becomes_session = day not in days
            if known is not None and known != becomes_session:
                state = "session" if known else "holiday"
                raise CalendarValidationError(
                    f"NSE list would change verified past {state} {day}; rejected (bhavcopy archive is ground truth).")
        if added or removed or year not in current.covered_years:
            changes[year] = {"added": [d.isoformat() for d in added], "removed": [d.isoformat() for d in removed]}
    return changes


def fetch_nse_holiday_master_response(http: Any) -> Any:
    """GET the public homepage (ordinary cookies), then the holiday-master API. Denials propagate."""
    try:
        http.get(NSE_HOME_URL, headers={"Accept": "text/html,application/xhtml+xml"})
    except (DataUnavailableError, TransientSourceError) as exc:
        log.info("NSE homepage unavailable (%s); requesting the holiday list directly", exc)
    return http.get(NSE_HOLIDAY_MASTER_URL)


def sync_nse_holidays(state_dir: str | Path, http: Any, *, now: datetime,
                      store: CalendarStore | None = None) -> SyncReport:
    """Fetch, validate and persist the official NSE trading-holiday list (keeps last good on any failure)."""
    store = store or CalendarStore(state_dir)
    report = SyncReport("nse_holiday_master", Market.IN.value)
    content = store.load(NSE)
    current = nse_calendar_from_snapshot(content)
    try:
        response = fetch_nse_holiday_master_response(http)
    except AccessDeniedError as exc:
        report.status = "refused"
        report.alert("WARNING", "NSE holiday list: source refused",
                     f"{exc} The last good calendar is kept; no bypass is attempted. The next scheduled sync retries.",
                     source=NSE_HOLIDAY_MASTER_URL)
        return report
    except (TransientSourceError, DataUnavailableError) as exc:
        report.status = "unavailable"
        report.alert("WARNING", "NSE holiday list unavailable", f"{exc} The last good calendar is kept.",
                     source=NSE_HOLIDAY_MASTER_URL)
        return report
    fetched_at = _utc_iso(getattr(response, "fetched_at", now))
    report.details.update(payload_sha256=response.sha256, fetched_at=fetched_at)
    try:
        parsed = parse_nse_holiday_rows(response.json())
        changes = validate_nse_list(parsed, now=now, current=current, verified=dict(content.get("verified", {})),
                                    discovered=dict(content.get("discovered_holidays", {})))
    except (ValueError, SchemaError) as exc:
        report.status = "rejected"
        store.save_raw("nse-holiday-master-rejected", response.content, now=now, ext="json")
        report.alert("ERROR", "NSE holiday list rejected",
                     f"{exc} The previous calendar is kept.", payload_sha256=response.sha256)
        return report
    report.details["years"] = sorted(parsed.holidays)
    provenance = {"source": NSE_HOLIDAY_MASTER_URL, "fetched_at": fetched_at, "payload_sha256": response.sha256,
                  "parser_version": PARSER_VERSION, "years": sorted(parsed.holidays)}
    new = json.loads(json.dumps(content))
    years = new.setdefault("years", {})
    for year, days in parsed.holidays.items():
        years[str(year)] = {"holidays": {d.isoformat(): n for d, n in sorted(days.items())},
                            **{k: v for k, v in provenance.items() if k != "years"}, "rows": len(days)}
    specials = new.setdefault("special_sessions", {})
    new_specials = []
    for day, special in parsed.special_sessions.items():
        entry = {"open": special.hours.open.isoformat("minutes"), "close": special.hours.close.isoformat("minutes"),
                 "description": special.hours.description, "source": NSE_HOLIDAY_MASTER_URL,
                 "recorded_at": fetched_at}
        old_entry = specials.get(day.isoformat(), {})
        if (old_entry.get("open"), old_entry.get("close")) != (entry["open"], entry["close"]):
            new_specials.append(day.isoformat())
            specials[day.isoformat()] = entry
    changed = _strip_volatile(new) != _strip_volatile(content)
    new["last_fetch"] = provenance
    store.save_raw("nse-holiday-master", response.content, now=now, ext="json")
    if not changed:
        report.status = "unchanged"
        return report
    store.save(NSE, new, now=now)
    report.status = "updated"
    for year, diff in sorted(changes.items()):
        if year not in current.covered_years:
            report.alert("INFO", f"NSE {year} holiday list synced",
                         f"{len(parsed.holidays[year])} official holidays for {year} recorded; {year} sessions are "
                         "now resolvable.", year=year, payload_sha256=response.sha256)
        else:
            report.alert("WARNING", f"NSE {year} holiday list changed",
                         f"Added {diff['added'] or 'none'}; removed {diff['removed'] or 'none'} (official list).",
                         year=year, **diff)
    if new_specials:
        report.alert("INFO", "NSE special sessions recorded", f"From the holiday-master payload: {new_specials}",
                     dates=new_specials)
    if parsed.unparsed_sessions:
        report.alert("WARNING", "NSE special-session timings not understood",
                     f"Ignored (not guessed): { {d.isoformat(): t for d, t in parsed.unparsed_sessions.items()} }")
    report.details["changes"] = {str(y): c for y, c in changes.items()}
    return report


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


# --------------------------------------------------------------------------- NSE bhavcopy verification


def bhavcopy_dates(text: str) -> set[date]:
    """Distinct ``DATE1`` values embedded in a bhavcopy CSV (raises ``SchemaError`` for non-CSV files)."""
    if text.startswith("PK\x03\x04") or "<html" in text[:300].lower():
        raise SchemaError("Archive file is not a CSV bhavcopy.")
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    header = [cell.strip() for cell in next(reader, [])]
    if "DATE1" not in header:
        raise SchemaError("Bhavcopy has no DATE1 column.")
    column = header.index("DATE1")
    values = {row[column].strip() for row in reader if len(row) > column and row[column].strip()}
    if not values:
        raise SchemaError("Bhavcopy has no rows.")
    try:
        return {datetime.strptime(v, "%d-%b-%Y").replace(tzinfo=UTC).date() for v in values}
    except ValueError as exc:
        raise SchemaError(f"Unparseable DATE1 values {sorted(values)[:3]}") from exc


def verify_nse_sessions(state_dir: str | Path, http: Any, *, now: datetime, days: int = VERIFY_DAYS,
                        documents: Any = None, store: CalendarStore | None = None) -> SyncReport:
    """Check the last ``days`` calendar days against the bhavcopy archive (ground truth for past dates).

    A date is a session iff an archive file embeds it in ``DATE1`` (files under the date's own name or
    the next day's - the archive's Muhurat quirk). A date is concluded closed only when the archive
    served its holiday behaviour (HTTP 200 with an earlier session's file) and a later session exists;
    404s and unparseable files are inconclusive and alerted, never turned into holidays.
    """
    store = store or CalendarStore(state_dir)
    report = SyncReport("nse_bhavcopy_verify", Market.IN.value, "unchanged")
    content = store.load(NSE)
    calendar = nse_calendar_from_snapshot(content)
    today = now.astimezone(IST).date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=max(1, days) - 1)
    report.details["window"] = [start.isoformat(), end.isoformat()]
    file_dates: dict[date, set[date]] = {}
    outcome: dict[date, str] = {}
    evidence: dict[date, str] = {}
    day = start
    while day <= today:
        url = BHAVCOPY_URL.format(d=day)
        cached = documents.get_document("nse_bhavcopy", f"sec_bhavdata_full/{day.isoformat()}") \
            if documents is not None else None
        try:
            if cached is not None:
                text, digest, url = cached.text, cached.sha256, cached.url
            else:
                response = http.get(url)
                text, digest = response.text, response.sha256
            file_dates[day] = bhavcopy_dates(text)
            outcome[day] = "file"
            for embedded in file_dates[day]:
                evidence.setdefault(embedded, f"{url} sha256={digest[:16]} DATE1={embedded.isoformat()}")
        except AccessDeniedError as exc:
            report.status = "refused"
            report.alert("WARNING", "NSE bhavcopy verification: source refused",
                         f"{exc} Calendar verification skipped; nothing changed.")
            return report
        except DataUnavailableError:
            outcome[day] = "missing"
        except (SchemaError, TransientSourceError) as exc:
            outcome[day] = "error"
            evidence[day] = f"{url}: {exc}"
        day += timedelta(days=1)

    observed = set().union(*file_dates.values()) if file_dates else set()
    latest = max(observed, default=None)
    new = json.loads(json.dumps(content))
    verified = new.setdefault("verified", {})
    found_sessions = new.setdefault("discovered_sessions", {})
    found_holidays = new.setdefault("discovered_holidays", {})
    stamp = _utc_iso(now)
    sessions_found: list[str] = []
    holidays_found: list[str] = []
    inconclusive: list[str] = []
    checked = 0
    day = start
    while day <= end:
        iso = day.isoformat()
        try:
            expected: bool | None = calendar.is_session(day)
        except CalendarCoverageError:
            expected = None
        if day in observed:
            checked += 1
            verified[iso] = {"session": True, "evidence": evidence.get(day, ""), "verified_at": stamp}
            # In a year without an official list only weekend sessions are recorded as special; weekday
            # evidence is kept in ``verified`` and the year still fails closed until the list is synced.
            if expected is False or (expected is None and day.weekday() >= 5):
                sessions_found.append(iso)
                found_holidays.pop(iso, None)
                open_, close = DISCOVERED_SESSION_HOURS
                found_sessions[iso] = {
                    "open": open_.isoformat("minutes"), "close": close.isoformat("minutes"),
                    "description": "Session found in the NSE bhavcopy archive (DATE1); hours not published there",
                    "source": evidence.get(day, BHAVCOPY_URL), "recorded_at": stamp}
        else:
            own_file = outcome.get(day) == "file"
            next_ok = outcome.get(day + timedelta(days=1)) != "error"
            definitive = own_file and next_ok and latest is not None and latest > day
            if not definitive:
                if expected and latest is not None and latest > day:
                    inconclusive.append(iso)
                day += timedelta(days=1)
                continue
            checked += 1
            served = sorted(file_dates.get(day, set()))
            proof = (f"{BHAVCOPY_URL.format(d=day)} served DATE1={[d.isoformat() for d in served]}; "
                     f"later session {latest.isoformat() if latest else '?'} exists")
            if day.weekday() < 5 or expected:
                verified[iso] = {"session": False, "evidence": proof, "verified_at": stamp}
            if expected:
                holidays_found.append(iso)
                found_sessions.pop(iso, None)
                found_holidays[iso] = {"description": "Unannounced closure (no NSE bhavcopy for this date)",
                                       "source": proof, "recorded_at": stamp}
        day += timedelta(days=1)
    new["verified_through"] = end.isoformat()
    report.details.update(checked=checked, discovered_sessions=sessions_found, discovered_holidays=holidays_found,
                          inconclusive=inconclusive)
    if sessions_found:
        report.alert("WARNING", "NSE sessions found that the calendar did not know",
                     f"Bhavcopy archive shows trading on {sessions_found} (special/weekend sessions). Recorded as "
                     "special sessions.", dates=sessions_found)
    if holidays_found:
        report.alert("WARNING", "NSE unannounced holidays found",
                     f"No bhavcopy exists for expected sessions {holidays_found}. Recorded as closures.",
                     dates=holidays_found)
    if inconclusive:
        report.alert("WARNING", "NSE calendar verification inconclusive",
                     f"Expected sessions {inconclusive} have no readable archive file although later sessions "
                     "exist (404/unreadable). Not changed; check manually if it persists.", dates=inconclusive)
    if new != content:
        store.save(NSE, new, now=now)
        report.status = "updated"
    return report


# --------------------------------------------------------------------------- NYSE


_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
_MONTH_RE = "|".join(_MONTHS)
_WEEKDAY_RE = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
_CELL_DATE = re.compile(rf"(?:\b({_WEEKDAY_RE}),?\s+)?\b({_MONTH_RE})\s+(\d{{1,2}})(?!\d)", re.I)
_FULL_DATE = re.compile(rf"(?:\b({_WEEKDAY_RE}),?\s+)?\b({_MONTH_RE})\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I)
_EARLY_RE = re.compile(r"close[sd]?\s+early\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\b\.?", re.I)


class _TableRows(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[int, list[str]]] = []
        self.table = -1
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "table":
            self.table += 1
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append((self.table, self._row))
            self._row = None


@dataclass(frozen=True)
class NyseCalendarPage:
    years: tuple[int, ...]
    holidays: dict[int, dict[date, str]]
    early_closes: dict[date, tuple[time, str]]


def _make_date(year: int, month: str, day: str, weekday: str | None) -> date:
    try:
        value = date(year, [m.lower() for m in _MONTHS].index(month.lower()) + 1, int(day))
    except ValueError as exc:
        raise CalendarValidationError(f"Invalid NYSE date {month} {day} {year}.") from exc
    if weekday and weekday.lower() != value.strftime("%A").lower():
        raise CalendarValidationError(f"NYSE page says {month} {day}, {year} is a {weekday}; it is a {value:%A}.")
    return value


def parse_nyse_hours_calendar(page_html: str) -> NyseCalendarPage:
    """Parse NYSE's holiday table (``Holiday | 2026 | 2027 | ...``) and its early-close footnotes."""
    parser = _TableRows()
    parser.feed(page_html)
    parser.close()
    years: list[int] = []
    table = -2
    holidays: dict[int, dict[date, str]] = {}
    for index, row in parser.rows:
        if row and re.fullmatch(r"holidays?", row[0].strip(), re.I) and len(row) > 1 \
                and all(re.fullmatch(r"\d{4}", c.strip()) for c in row[1:]):
            years, table = [int(c) for c in row[1:]], index
            for year in years:
                holidays.setdefault(year, {})
            continue
        if not years or index != table or len(row) != len(years) + 1:
            continue
        name = row[0].replace("\ufffd", "'").strip()
        for year, cell in zip(years, row[1:], strict=True):
            match = _CELL_DATE.search(cell)
            if not match:
                continue
            day = _make_date(year, match[2], match[3], match[1])
            if day in holidays[year]:
                raise CalendarValidationError(f"Duplicate NYSE holiday {day}.")
            holidays[year][day] = name
    if not holidays or not any(holidays.values()):
        raise CalendarValidationError("NYSE holiday table not found on the hours-calendars page.")
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_html)).split())
    early: dict[date, tuple[time, str]] = {}
    matches = list(_EARLY_RE.finditer(text))
    for i, match in enumerate(matches):
        stop = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        segment = text[match.end():min(stop, match.end() + 600)]
        segment = segment.split("All times")[0].split("*")[0]
        hour, minute = int(match[1]), int(match[2] or 0)
        try:
            close = _clock(hour, minute, match[3] + "m")
        except ValueError as exc:
            raise CalendarValidationError(f"Invalid NYSE early-close time {match[0]!r}.") from exc
        for found in _FULL_DATE.finditer(segment):
            day = _make_date(int(found[4]), found[2], found[3], found[1])
            early[day] = (close, "Early close (NYSE published)")
    return NyseCalendarPage(tuple(sorted(holidays)), holidays, early)


def validate_nyse_page(page: NyseCalendarPage, *, now: datetime) -> NyseCalendarPage:
    """Plausibility checks; returns the page restricted to early closes inside its published years."""
    today = now.astimezone(USCalendar.tz).date()
    bad = [y for y in page.years if not today.year - 1 <= y <= today.year + 5]
    if bad or not any(y >= today.year for y in page.years):
        raise CalendarValidationError(f"Implausible NYSE calendar years {list(page.years)} on {today}.")
    lo, hi = NYSE_HOLIDAY_COUNT
    for year, days in page.holidays.items():
        if not lo <= len(days) <= hi:
            raise CalendarValidationError(f"NYSE {year} table has {len(days)} holidays (expected {lo}-{hi}).")
        weekend = [d.isoformat() for d in days if d.weekday() >= 5]
        if weekend:
            raise CalendarValidationError(f"NYSE {year} holidays fall on weekends: {weekend}.")
    early: dict[date, tuple[time, str]] = {}
    for day, (close, description) in page.early_closes.items():
        if day.year not in page.holidays:
            continue
        if day.weekday() >= 5 or day in page.holidays[day.year]:
            raise CalendarValidationError(f"NYSE early close {day} is not a weekday session.")
        if not time(10, 0) <= close < time(16, 0):
            raise CalendarValidationError(f"Implausible NYSE early close {close} on {day}.")
        early[day] = (close, description)
    return NyseCalendarPage(page.years, page.holidays, early)


def compare_nyse_with_rules(page: NyseCalendarPage) -> dict[int, dict[str, list[str]]]:
    """Per year: page-only holidays/early closes and rule-only ones (ad-hoc historic closures excluded)."""
    out: dict[int, dict[str, list[str]]] = {}
    for year in page.years:
        rule_h = {d for d in us_holidays(year) if d not in US_SPECIAL_CLOSURES}
        page_h = set(page.holidays[year])
        rule_e = {d: time(13, 0) for d in us_early_closes(year)}
        page_e = {d: c for d, (c, _) in page.early_closes.items() if d.year == year}
        out[year] = {
            "extra_closures": sorted(d.isoformat() for d in page_h - rule_h),
            "rule_only_holidays": sorted(d.isoformat() for d in rule_h - page_h),
            "extra_early_closes": sorted(d.isoformat() for d, c in page_e.items() if rule_e.get(d) != c),
            "rule_only_early_closes": sorted(d.isoformat() for d in set(rule_e) - set(page_e)),
        }
    return out


def sync_nyse_calendar(state_dir: str | Path, http: Any, *, now: datetime,
                       store: CalendarStore | None = None) -> SyncReport:
    """Fetch NYSE's published calendar, validate it against the rules and persist officially published changes."""
    store = store or CalendarStore(state_dir)
    report = SyncReport("nyse_hours_calendar", Market.US.value)
    content = store.load(NYSE)
    try:
        response = http.get(NYSE_CALENDAR_URL)
    except AccessDeniedError as exc:
        report.status = "refused"
        report.alert("WARNING", "NYSE calendar: source refused",
                     f"{exc} Rule-based calendar and last good snapshot kept; no bypass attempted.")
        return report
    except (TransientSourceError, DataUnavailableError) as exc:
        report.status = "unavailable"
        report.alert("WARNING", "NYSE calendar page unavailable", f"{exc} Last good calendar kept.")
        return report
    fetched_at = _utc_iso(getattr(response, "fetched_at", now))
    report.details.update(payload_sha256=response.sha256, fetched_at=fetched_at)
    try:
        page = validate_nyse_page(parse_nyse_hours_calendar(response.text), now=now)
        diff = compare_nyse_with_rules(page)
        for year, d in diff.items():
            disagreements = len(d["extra_closures"]) + len(d["rule_only_holidays"])
            if disagreements > NYSE_MAX_RULE_DISAGREEMENTS:
                raise CalendarValidationError(
                    f"NYSE {year} table disagrees with the holiday rules on {disagreements} dates "
                    f"({d['extra_closures'] + d['rule_only_holidays']}); likely a misparse.")
    except SchemaError as exc:
        report.status = "rejected"
        store.save_raw("nyse-hours-calendars-rejected", response.content, now=now, ext="html")
        report.alert("ERROR", "NYSE calendar page rejected", f"{exc} The previous calendar is kept.",
                     payload_sha256=response.sha256)
        return report
    report.details["years"] = list(page.years)
    footnotes_found = bool(page.early_closes)
    new = json.loads(json.dumps(content))
    published = new.setdefault("published_years", {})
    closures = new.setdefault("extra_closures", {})
    early = new.setdefault("early_closes", {})
    for year in page.years:
        published[str(year)] = {
            "holidays": {d.isoformat(): n for d, n in sorted(page.holidays[year].items())},
            "early_closes": {d.isoformat(): c.isoformat("minutes")
                             for d, (c, _) in sorted(page.early_closes.items()) if d.year == year},
            "source": NYSE_CALENDAR_URL, "fetched_at": fetched_at, "payload_sha256": response.sha256,
            "parser_version": PARSER_VERSION}
        for iso in [k for k in closures if k.startswith(f"{year}-")]:
            del closures[iso]
        for iso in diff[year]["extra_closures"]:
            closures[iso] = {"description": page.holidays[year][date.fromisoformat(iso)], "source": NYSE_CALENDAR_URL,
                             "recorded_at": fetched_at}
        if not footnotes_found:
            continue
        for iso in [k for k in early if k.startswith(f"{year}-")]:
            del early[iso]
        for iso in diff[year]["extra_early_closes"]:
            close, description = page.early_closes[date.fromisoformat(iso)]
            early[iso] = {"close": close.isoformat("minutes"), "description": description,
                          "source": NYSE_CALENDAR_URL, "recorded_at": fetched_at}
        for iso in diff[year]["rule_only_early_closes"]:
            if iso not in closures:
                early[iso] = {"close": "16:00", "description": "Regular close: no early close published by NYSE",
                              "source": NYSE_CALENDAR_URL, "recorded_at": fetched_at}
    new["last_fetch"] = {"source": NYSE_CALENDAR_URL, "fetched_at": fetched_at, "payload_sha256": response.sha256,
                         "parser_version": PARSER_VERSION, "years": list(page.years)}
    store.save_raw("nyse-hours-calendars", response.content, now=now, ext="html")
    previous_years = {int(y) for y in content.get("published_years", {})}
    for year, d in sorted(diff.items()):
        if d["extra_closures"]:
            report.alert("WARNING", f"NYSE {year}: closures beyond the holiday rules",
                         f"NYSE publishes closures on {d['extra_closures']}; recorded (market closed).", year=year,
                         dates=d["extra_closures"])
        if d["rule_only_holidays"]:
            report.alert("WARNING", f"NYSE {year}: rule holidays not in the published table",
                         f"Rules close the market on {d['rule_only_holidays']} but NYSE does not list them; kept "
                         "closed (conservative) until resolved.", year=year, dates=d["rule_only_holidays"])
        if footnotes_found and (d["extra_early_closes"] or d["rule_only_early_closes"]):
            report.alert("WARNING", f"NYSE {year}: early closes differ from the rules",
                         f"Published-only {d['extra_early_closes']}, rule-only {d['rule_only_early_closes']}; "
                         "the published schedule is used.", year=year, **{k: d[k] for k in
                                                                          ("extra_early_closes",
                                                                           "rule_only_early_closes")})
    if not footnotes_found:
        report.alert("WARNING", "NYSE early-close footnotes not found",
                     "The page's early-close notes could not be read; rule-based early closes are kept.")
    new_years = sorted(set(page.years) - previous_years)
    if _strip_volatile(new) == _strip_volatile(content):
        report.status = "unchanged"
        return report
    store.save(NYSE, new, now=now)
    report.status = "updated"
    if new_years:
        report.alert("INFO", "NYSE published calendar synced", f"Official NYSE holiday tables for {new_years} "
                     "recorded and checked against the rules.", years=new_years)
    report.details["comparison"] = {str(y): d for y, d in diff.items()}
    return report


# --------------------------------------------------------------------------- orchestration (maintenance jobs)


HttpFactory = Callable[[str], Any]
_SYNCS: dict[str, Callable[..., SyncReport]] = {NSE: sync_nse_holidays, NYSE: sync_nyse_calendar}


def run_calendar_sync(state_dir: str | Path, *, now: datetime, http_factory: HttpFactory,
                      force: bool = False) -> tuple[dict[str, Any], list[CalendarAlert]]:
    """One scheduler tick: sync each source when due (weekly; daily in the rollover window), then coverage."""
    store = CalendarStore(state_dir)
    state = store.load_state()
    calendars = load_calendars(state_dir)
    summary: dict[str, Any] = {}
    alerts: list[CalendarAlert] = []
    for name, sync in _SYNCS.items():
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
