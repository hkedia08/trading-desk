"""Calendar snapshot persistence, overlay construction and coverage/rollover checks."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.fsutil import atomic_write_bytes
from trading_system.core.layout import StateLayout
from trading_system.core.models import Market

from ..calendars import (
    NSE_HOLIDAY_MASTER_URL,
    ExchangeCalendar,
    NSECalendar,
    SessionHours,
    SpecialSession,
    USCalendar,
)
from ..errors import CalendarCoverageError, SchemaError
from .common import (
    DAILY_INTERVAL,
    HISTORY_KEEP,
    NSE,
    NYSE,
    PARSER_VERSION,
    REFUSED_BACKOFF,
    ROLLOVER_GRACE_DAYS,
    ROLLOVER_LEAD_DAYS,
    SNAPSHOT_SCHEMA,
    SYNC_INTERVAL,
    CalendarAlert,
    _canonical,
    _parse_dt,
    _sha256,
    _utc_iso,
    log,
)


class CalendarStore:
    """Snapshots, history, raw payloads and job state under ``<state_dir>/calendars/``."""

    def __init__(self, state_dir: str | Path, *, keep: int = HISTORY_KEEP) -> None:
        self.root = StateLayout(Path(state_dir)).calendars_dir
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
        atomic_write_bytes(self.root / "history" / f"{name}-{stamp}-{digest[:12]}.json", data)
        atomic_write_bytes(self.path(name), data)
        self._prune(self.root / "history", f"{name}-")
        return self.path(name)

    def save_raw(self, name: str, raw: bytes, *, now: datetime, ext: str) -> Path:
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        path = self.root / "raw" / f"{name}-{stamp}-{_sha256(raw)[:12]}.{ext}"
        atomic_write_bytes(path, raw)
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
        atomic_write_bytes(self.root / "job_state.json",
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
