"""Dated registry of hand-maintained cost, tax and regulatory rates.

Brokerage schedules, statutory levies and tax rates cannot be fetched reliably from an API, so
they live in ONE packaged file, ``rates.toml``, with units, effective dates, the date a human last
verified them and their source URLs. Code reads defaults from here (single source of truth);
nothing ever rewrites the file automatically. The monthly ``rate_staleness`` maintenance job
(``trading_system/app/jobs/rates.py``) only alerts when an entry is overdue for re-verification
or a source page changed. See ``docs/reference-rates.md``.
"""

from __future__ import annotations

import calendar
import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "CATEGORIES",
    "RateEntry",
    "RateRegistry",
    "RateRegistryError",
    "add_months",
    "load_rates",
    "parse_rates",
]

SCHEMA_VERSION = 1
CATEGORIES = frozenset({"cost", "assumption", "tax", "regulatory"})
DEFAULT_MAX_AGE_MONTHS = 6
STATUTORY_MAX_AGE_MONTHS = 12          # tax / regulatory default
SINGLE_VALUE_KEY = "value"
_ID_RE = re.compile(r"^[a-z0-9_]+(\.[A-Za-z0-9_]+)*$")
_REQUIRED = frozenset({"id", "category", "unit", "effective_from", "verified_on", "source_urls", "notes"})
_OPTIONAL = frozenset({"value", "values", "max_age_months", "reference_urls", "informational", "verified"})


class RateRegistryError(ValueError):
    """The rate registry file is malformed (fail closed: nothing should run on bad rates)."""


def add_months(day: date, months: int) -> date:
    """``day`` plus ``months`` calendar months, clamped to the end of the target month."""
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class RateEntry:
    id: str
    category: str
    values: Mapping[str, Decimal]
    unit: str
    effective_from: date | None          # None = "unknown"
    verified_on: date
    max_age_months: int
    source_urls: tuple[str, ...] = ()    # fetched and hash-compared by the monthly job
    reference_urls: tuple[str, ...] = ()  # documented only, never fetched
    notes: str = ""
    informational: bool = False
    verified: bool = True

    @property
    def value(self) -> Decimal:
        if set(self.values) != {SINGLE_VALUE_KEY}:
            raise KeyError(f"rate {self.id!r} has named values {sorted(self.values)}; use get(name)")
        return self.values[SINGLE_VALUE_KEY]

    def get(self, name: str | None = None) -> Decimal:
        if name is None:
            return self.value
        try:
            return self.values[name]
        except KeyError:
            raise KeyError(f"rate {self.id!r} has no value {name!r} (has {sorted(self.values)})") from None

    @property
    def review_due(self) -> date:
        return add_months(self.verified_on, self.max_age_months)

    def is_stale(self, today: date) -> bool:
        return today > self.review_due

    @property
    def urls(self) -> tuple[str, ...]:
        return self.source_urls + self.reference_urls


@dataclass(frozen=True)
class RateRegistry:
    entries: Mapping[str, RateEntry]
    schema_version: int = SCHEMA_VERSION
    origin: str = "<memory>"
    _order: tuple[str, ...] = field(default=(), repr=False)

    def __getitem__(self, rate_id: str) -> RateEntry:
        try:
            return self.entries[rate_id]
        except KeyError:
            raise KeyError(f"unknown rate id {rate_id!r} in {self.origin}") from None

    def __contains__(self, rate_id: object) -> bool:
        return rate_id in self.entries

    def __iter__(self) -> Iterator[RateEntry]:
        return (self.entries[i] for i in (self._order or tuple(self.entries)))

    def __len__(self) -> int:
        return len(self.entries)

    def value(self, rate_id: str, name: str | None = None) -> Decimal:
        return self[rate_id].get(name)

    def stale(self, today: date) -> list[RateEntry]:
        return [e for e in self if e.is_stale(today)]

    def unverified(self) -> list[RateEntry]:
        return [e for e in self if not e.verified]

    def watched_sources(self) -> dict[str, tuple[str, ...]]:
        """Distinct fetchable source URL -> ids of the entries that cite it (registry order)."""
        out: dict[str, list[str]] = {}
        for entry in self:
            for url in entry.source_urls:
                ids = out.setdefault(url, [])
                if entry.id not in ids:
                    ids.append(entry.id)
        return {url: tuple(ids) for url, ids in out.items()}


def _fail(where: str, message: str) -> RateRegistryError:
    return RateRegistryError(f"{where}: {message}")


def _to_decimal(raw: Any, where: str) -> Decimal:
    # Floats are rejected: binary rounding would silently change statutory rates.
    if isinstance(raw, bool) or not isinstance(raw, str | int):
        raise _fail(where, f"value must be a decimal string or integer, got {type(raw).__name__} {raw!r}")
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        raise _fail(where, f"value {raw!r} is not numeric") from None
    if not value.is_finite():
        raise _fail(where, f"value {raw!r} is not finite")
    return value


def _to_date(raw: Any, where: str, *, allow_unknown: bool = False) -> date | None:
    if allow_unknown and raw == "unknown":
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    hint = ' or "unknown"' if allow_unknown else ""
    raise _fail(where, f"expected a YYYY-MM-DD date{hint}, got {raw!r}")


def _to_urls(raw: Any, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise _fail(where, "must be a list of https URLs")
    urls: list[str] = []
    for url in raw:
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme != "https" or not parts.netloc or any(c.isspace() for c in url):
            raise _fail(where, f"{url!r} is not an https URL")
        if url not in urls:
            urls.append(url)
    return tuple(urls)


def _to_bool(raw: Any, where: str) -> bool:
    if not isinstance(raw, bool):
        raise _fail(where, f"must be true/false, got {raw!r}")
    return raw


def _parse_entry(raw: Any, index: int) -> RateEntry:
    where = f"rates[{index}]"
    if not isinstance(raw, dict):
        raise _fail(where, "must be a table")
    rate_id = raw.get("id")
    if not isinstance(rate_id, str) or not _ID_RE.match(rate_id):
        raise _fail(where, f"id {rate_id!r} must be a dotted lowercase identifier")
    where = f"rate {rate_id!r}"
    missing = sorted(_REQUIRED - raw.keys())
    if missing:
        raise _fail(where, f"missing keys {missing}")
    unknown = sorted(raw.keys() - _REQUIRED - _OPTIONAL)
    if unknown:
        raise _fail(where, f"unknown keys {unknown}")
    category = raw["category"]
    if category not in CATEGORIES:
        raise _fail(where, f"category {category!r} not in {sorted(CATEGORIES)}")

    if ("value" in raw) == ("values" in raw):
        raise _fail(where, "needs exactly one of 'value' or 'values'")
    if "value" in raw:
        values = {SINGLE_VALUE_KEY: _to_decimal(raw["value"], f"{where}.value")}
    else:
        named = raw["values"]
        if not isinstance(named, dict) or not named:
            raise _fail(where, "'values' must be a non-empty table of name = decimal")
        values = {str(k): _to_decimal(v, f"{where}.values.{k}") for k, v in named.items()}

    for key in ("unit", "notes"):
        if not isinstance(raw[key], str) or not raw[key].strip():
            raise _fail(where, f"{key} must be a non-empty string")

    default_age = STATUTORY_MAX_AGE_MONTHS if category in ("tax", "regulatory") else DEFAULT_MAX_AGE_MONTHS
    max_age = raw.get("max_age_months", default_age)
    if isinstance(max_age, bool) or not isinstance(max_age, int) or not 1 <= max_age <= 60:
        raise _fail(where, f"max_age_months must be an integer 1..60, got {max_age!r}")

    source_urls = _to_urls(raw["source_urls"], f"{where}.source_urls")
    reference_urls = _to_urls(raw.get("reference_urls", []), f"{where}.reference_urls")
    if category != "assumption" and not (source_urls or reference_urls):
        raise _fail(where, "a published rate needs at least one source or reference URL")

    verified_on = _to_date(raw["verified_on"], f"{where}.verified_on")
    if verified_on is None:  # unreachable: allow_unknown is False
        raise _fail(where, "verified_on is required")
    return RateEntry(
        id=rate_id,
        category=category,
        values=MappingProxyType(values),
        unit=raw["unit"].strip(),
        effective_from=_to_date(raw["effective_from"], f"{where}.effective_from", allow_unknown=True),
        verified_on=verified_on,
        max_age_months=max_age,
        source_urls=source_urls,
        reference_urls=reference_urls,
        notes=raw["notes"].strip(),
        informational=_to_bool(raw.get("informational", False), f"{where}.informational"),
        verified=_to_bool(raw.get("verified", True), f"{where}.verified"),
    )


def parse_rates(data: Mapping[str, Any], origin: str = "<memory>") -> RateRegistry:
    """Validate a decoded registry document. Raises :class:`RateRegistryError` on any problem."""
    version = data.get("schema_version")
    if version != SCHEMA_VERSION:
        raise _fail(origin, f"schema_version must be {SCHEMA_VERSION}, got {version!r}")
    unknown = sorted(set(data) - {"schema_version", "rates"})
    if unknown:
        raise _fail(origin, f"unknown top-level keys {unknown}")
    raw_entries = data.get("rates")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise _fail(origin, "needs a non-empty [[rates]] array")
    entries: dict[str, RateEntry] = {}
    for index, raw in enumerate(raw_entries):
        try:
            entry = _parse_entry(raw, index)
        except RateRegistryError as exc:
            raise RateRegistryError(f"{origin}: {exc}") from None
        if entry.id in entries:
            raise _fail(origin, f"duplicate rate id {entry.id!r}")
        entries[entry.id] = entry
    return RateRegistry(MappingProxyType(entries), version, origin, tuple(entries))


def _decode(text: str, origin: str) -> RateRegistry:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RateRegistryError(f"{origin}: invalid TOML: {exc}") from None
    return parse_rates(data, origin)


@lru_cache(maxsize=1)
def _packaged() -> RateRegistry:
    resource = resources.files(__name__).joinpath("rates.toml")
    return _decode(resource.read_text(encoding="utf-8"), "trading_system/reference/rates.toml")


def load_rates(path: Path | str | None = None) -> RateRegistry:
    """Load the packaged registry (cached) or, for tests/tools, an explicit file."""
    if path is None:
        return _packaged()
    p = Path(path)
    return _decode(p.read_text(encoding="utf-8"), str(p))
