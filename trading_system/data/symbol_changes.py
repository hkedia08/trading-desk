"""Official symbol changes (NSE) and listing snapshots used to keep holdings in sync automatically.

* NSE publishes every symbol change at ``symbolchange.csv`` (verified 2026-11: header
  ``NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE``, dates like ``30-OCT-2019``; ~1,080
  rows since 2003). The legacy ``SM_KEY_SYMBOL,SM_NEW_SYMBOL,SM_APPLICABLE_FROM`` schema is accepted
  too. Anything else raises :class:`SchemaError` (never guessed).
* The U.S. has no free official rename feed: held U.S. symbols that disappear from the Nasdaq Trader
  symbol directories are reported (and frozen), never migrated automatically.

:class:`SymbolChangeFeed` caches the file with provenance under a directory (``<state_dir>/universe/IN``)
and refreshes it when older than ``max_age``; a failed refresh keeps the cached copy (reported, not
fatal). :class:`ListingStore` keeps dated listing snapshots and the persisted set of symbols that were
removed from the official listings (``removed.json``) for the holdings guard.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from trading_system.core.fsutil import replace_with_retry
from trading_system.core.models import Market

from .errors import SchemaError

log = logging.getLogger("trading_system.data.symbol_changes")

NSE_SYMBOL_CHANGE_URL = "https://nsearchives.nseindia.com/content/equities/symbolchange.csv"

# (old, new, effective, name) column names per known schema.
_SCHEMAS: tuple[tuple[str, str, str, str], ...] = (
    ("OLD SYMBOL", "NEW SYMBOL", "EFFECTIVE DATE", "NAME OF THE COMPANY"),
    ("SM_KEY_SYMBOL", "SM_NEW_SYMBOL", "SM_APPLICABLE_FROM", "SM_NAME"),
)
_DATE_FORMATS = ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d %b %Y", "%d-%b-%y")
MAX_MALFORMED_FRACTION = 0.05


@dataclass(frozen=True)
class SymbolChange:
    old: str
    new: str
    effective: date
    name: str = ""
    market: Market = Market.IN
    source: str = "nse"

    @property
    def key(self) -> str:
        return f"{self.market.value}:rename:{self.old}:{self.new}:{self.effective.isoformat()}"

    def to_dict(self) -> dict[str, str]:
        return {"old": self.old, "new": self.new, "effective": self.effective.isoformat(), "name": self.name,
                "market": self.market.value, "source": self.source}


def _parse_date(text: str) -> date | None:
    value = text.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    return None


def parse_nse_symbol_changes(text: str) -> list[SymbolChange]:
    """Parse NSE ``symbolchange.csv``. Raises :class:`SchemaError` on an unknown/garbled file."""
    body = text.lstrip("\ufeff")
    head = body[:300].lstrip().lower()
    if not body.strip():
        raise SchemaError("empty NSE symbol-change file")
    if head.startswith("<") or "<html" in head:
        raise SchemaError("NSE served HTML instead of symbolchange.csv")
    reader = csv.DictReader(io.StringIO(body))
    fields = {(f or "").strip().upper() for f in (reader.fieldnames or [])}
    schema = next((s for s in _SCHEMAS if set(s[:3]) <= fields), None)
    if schema is None:
        raise SchemaError(f"unknown NSE symbol-change schema {sorted(fields)}; expected one of "
                          f"{[list(s[:3]) for s in _SCHEMAS]}")
    old_col, new_col, date_col, name_col = schema
    out: list[SymbolChange] = []
    rows = malformed = 0
    for raw in reader:
        row = {(k or "").strip().upper(): (v or "").strip() for k, v in raw.items() if k is not None}
        if not any(row.values()):
            continue
        rows += 1
        old, new = row.get(old_col, "").upper(), row.get(new_col, "").upper()
        effective = _parse_date(row.get(date_col, ""))
        if not old or not new or effective is None:
            malformed += 1
            continue
        if old == new:
            continue
        out.append(SymbolChange(old, new, effective, row.get(name_col, "")))
    if rows == 0:
        raise SchemaError("NSE symbol-change file has a header but no rows")
    if malformed > max(2, MAX_MALFORMED_FRACTION * rows):
        raise SchemaError(f"{malformed} of {rows} NSE symbol-change rows are malformed; schema changed?")
    out.sort(key=lambda c: (c.effective, c.old, c.new))
    return out


def rename_chain(changes: Iterable[SymbolChange], symbol: str, *, after: date | None,
                 upto: date) -> list[SymbolChange]:
    """Changes that apply to a position held as ``symbol`` since ``after`` (exclusive) up to ``upto``.

    Follows chains (A->B, later B->C). ``after`` protects against symbol re-use: a change that took
    effect before the position was opened belongs to a different security.
    """
    ordered = sorted(changes, key=lambda c: (c.effective, c.old, c.new))
    chain: list[SymbolChange] = []
    current, lower = symbol.upper(), after
    for _ in range(10):  # bounded: chains are short; protects against cyclic data
        nxt = next((c for c in ordered if c.old == current and (lower is None or c.effective > lower)
                    and c.effective <= upto), None)
        if nxt is None:
            break
        chain.append(nxt)
        current, lower = nxt.new, nxt.effective
    return chain


# --------------------------------------------------------------------------- persistence helpers


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace_with_retry(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True, default=str))


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# --------------------------------------------------------------------------- feeds


class SymbolChangeFeed:
    """Cached NSE symbol-change list with provenance (``symbolchange.csv`` + ``symbolchange.json``).

    ``changes()`` refreshes the cache when it is older than ``max_age`` and an HTTP client factory is
    configured; a failed refresh keeps the last good copy and is reported in :attr:`status`.
    """

    CSV = "symbolchange.csv"
    META = "symbolchange.json"

    def __init__(self, directory: Path, http_factory: Callable[[], Any] | None = None, *,
                 max_age: timedelta = timedelta(hours=20),
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.directory = Path(directory)
        self.http_factory = http_factory
        self.max_age = max_age
        self.clock = clock
        self.status: dict[str, Any] = {}
        self._cache: list[SymbolChange] | None = None

    @property
    def meta(self) -> dict[str, Any]:
        data = read_json(self.directory / self.META, {})
        return dict(data) if isinstance(data, dict) else {}

    def fetched_at(self) -> datetime | None:
        value = self.meta.get("fetched_at")
        try:
            return datetime.fromisoformat(str(value)) if value else None
        except ValueError:
            return None

    def is_stale(self) -> bool:
        fetched = self.fetched_at()
        return fetched is None or self.clock() - fetched >= self.max_age

    def store(self, text: str, *, url: str, fetched_at: datetime) -> list[SymbolChange]:
        """Validate and persist a downloaded file (raises :class:`SchemaError`, keeping the old copy)."""
        changes = parse_nse_symbol_changes(text)
        atomic_write_text(self.directory / self.CSV, text)
        atomic_write_json(self.directory / self.META, {
            "url": url, "fetched_at": fetched_at.isoformat(), "rows": len(changes),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "latest_effective": max((c.effective for c in changes), default=None)})
        self._cache = changes
        return changes

    def refresh(self, *, force: bool = False) -> dict[str, Any]:
        if self.http_factory is None:
            self.status = {"refreshed": False, "reason": "no HTTP client configured"}
            return self.status
        if not force and not self.is_stale():
            self.status = {"refreshed": False, "reason": "cache fresh", "fetched_at": self.meta.get("fetched_at")}
            return self.status
        try:
            response = self.http_factory().get(NSE_SYMBOL_CHANGE_URL)
            changes = self.store(response.text, url=NSE_SYMBOL_CHANGE_URL,
                                 fetched_at=getattr(response, "fetched_at", None) or self.clock())
            self.status = {"refreshed": True, "rows": len(changes), "fetched_at": self.meta.get("fetched_at")}
        except Exception as exc:  # a refresh failure must never stop a run; the cached copy is used
            log.warning("NSE symbol-change refresh failed (keeping cached copy): %s", exc)
            self.status = {"refreshed": False, "error": f"{type(exc).__name__}: {exc}",
                           "cached_from": self.meta.get("fetched_at")}
        return self.status

    def cached(self) -> list[SymbolChange]:
        if self._cache is None:
            path = self.directory / self.CSV
            try:
                self._cache = parse_nse_symbol_changes(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                self._cache = []
            except (OSError, SchemaError) as exc:
                log.warning("cached NSE symbol-change list unreadable: %s", exc)
                self._cache = []
        return list(self._cache)

    def changes(self, market: Market = Market.IN) -> list[SymbolChange]:
        if market is not Market.IN:
            return []
        if self.is_stale():
            self.refresh()
        return self.cached()


class StaticSymbolChanges:
    """Fixed list (tests / manual overrides)."""

    def __init__(self, changes: Iterable[SymbolChange] = ()) -> None:
        self._changes = list(changes)
        self.status: dict[str, Any] = {"static": True}

    def changes(self, market: Market = Market.IN) -> list[SymbolChange]:
        return [c for c in self._changes if c.market is market]


# --------------------------------------------------------------------------- listing snapshots


@dataclass(frozen=True)
class ListingSnapshot:
    market: Market
    fetched_at: datetime
    symbols: frozenset[str]
    sources: tuple[dict[str, Any], ...] = ()
    counts: Mapping[str, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"market": self.market.value, "fetched_at": self.fetched_at.isoformat(),
                "symbols": sorted(self.symbols), "sources": list(self.sources), "counts": dict(self.counts or {})}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ListingSnapshot:
        return cls(Market(str(data["market"])), datetime.fromisoformat(str(data["fetched_at"])),
                   frozenset(str(s) for s in data.get("symbols", [])), tuple(data.get("sources", [])),
                   {str(k): int(v) for k, v in dict(data.get("counts") or {}).items()})


class ListingStore:
    """``<state_dir>/universe/<M>/``: ``latest.json``, dated ``listings-YYYY-MM-DD.json`` and ``removed.json``.

    ``removed.json`` maps symbol -> ``{"removed_on", "last_seen_snapshot", "renamed_to"?}`` for symbols
    that were in an earlier official listing and are absent from the latest one. A symbol that
    re-appears is dropped from it.
    """

    KEEP = 24

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def latest(self) -> ListingSnapshot | None:
        data = read_json(self.directory / "latest.json", None)
        if not isinstance(data, dict):
            return None
        try:
            return ListingSnapshot.from_dict(data)
        except (KeyError, ValueError):
            return None

    def removed(self) -> dict[str, dict[str, Any]]:
        data = read_json(self.directory / "removed.json", {})
        return {str(k): dict(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def save(self, snapshot: ListingSnapshot, *, renamed: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Persist ``snapshot`` and return the diff against the previous one."""
        previous = self.latest()
        before = previous.symbols if previous is not None else frozenset()
        added = sorted(snapshot.symbols - before) if previous is not None else []
        gone = sorted(before - snapshot.symbols)
        renamed = dict(renamed or {})
        removed = self.removed()
        day = snapshot.fetched_at.date().isoformat()
        for symbol in gone:
            entry = removed.get(symbol) or {"removed_on": day,
                                            "last_seen_snapshot": previous.fetched_at.isoformat() if previous else None}
            if symbol in renamed:
                entry["renamed_to"] = renamed[symbol]
            removed[symbol] = entry
        for symbol in list(removed):
            if symbol in snapshot.symbols:
                removed.pop(symbol)
            elif symbol in renamed and "renamed_to" not in removed[symbol]:
                removed[symbol]["renamed_to"] = renamed[symbol]
        payload = snapshot.to_dict()
        atomic_write_json(self.directory / f"listings-{day}.json", payload)
        atomic_write_json(self.directory / "latest.json", payload)
        atomic_write_json(self.directory / "removed.json", removed)
        for old in sorted(self.directory.glob("listings-*.json"))[:-self.KEEP]:
            old.unlink(missing_ok=True)
        return {"previous": previous.fetched_at.isoformat() if previous else None, "listed": len(snapshot.symbols),
                "added": added, "removed": gone, "renamed": {s: renamed[s] for s in gone if s in renamed}}
