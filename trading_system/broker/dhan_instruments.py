"""Dhan security-id mapping from Dhan's official instrument list, cached with provenance.

Source (DhanHQ v2 docs, "Instrument List" > "Segmentwise List"): ``GET https://api.dhan.co/v2/instrument/<SEG>``
returns the *detailed* CSV for one exchange segment (``NSE_EQ`` ~1.6 MB, no authentication). Columns used:
``EXCH_ID, SEGMENT, SECURITY_ID, ISIN, INSTRUMENT, UNDERLYING_SYMBOL, DISPLAY_NAME, INSTRUMENT_TYPE, SERIES,
LOT_SIZE``. ``UNDERLYING_SYMBOL`` carries the exchange trading symbol (``RELIANCE``, ``NIFTYBEES``).

Only cash-equity rows tradable as delivery are kept: ``INSTRUMENT == EQUITY`` with ``INSTRUMENT_TYPE`` in
``ES`` (equity shares) or ``ETF``. A symbol with several such rows resolves to series ``EQ`` first, then
``BE``; anything still ambiguous is refused rather than guessed. When the order's instrument carries an ISIN
it must match the master's ISIN.

The filtered map is cached as JSON (``dhan_<SEG>.json``) with provenance: source URL, fetch time, SHA-256 of
the raw CSV, row counts and the columns seen. A cache younger than ``max_age`` is used as is; an older one is
refreshed, and if the refresh fails the stale cache is used (provenance ``stale: true`` records it). With no
cache and no network the master is unavailable (a transient error: the OMS retries later).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from .errors import OrderRejectedError, TransientBrokerError

INSTRUMENT_LIST_URL: Final = "https://api.dhan.co/v2/instrument/{segment}"
SEGMENTS: Final = {"NSE": "NSE_EQ", "BSE": "BSE_EQ"}
REQUIRED_COLUMNS: Final = ("EXCH_ID", "SEGMENT", "SECURITY_ID", "ISIN", "INSTRUMENT", "UNDERLYING_SYMBOL",
                           "INSTRUMENT_TYPE", "SERIES", "LOT_SIZE")
KEPT_TYPES: Final = frozenset({"ES", "ETF"})
SERIES_PREFERENCE: Final = ("EQ", "BE")
MIN_ROWS: Final = {"NSE_EQ": 1000, "BSE_EQ": 1000}
DEFAULT_MAX_AGE: Final = timedelta(days=1)

Fetcher = Callable[[str], bytes]


@dataclass(frozen=True)
class DhanSecurity:
    security_id: str
    symbol: str
    exchange: str
    segment: str
    isin: str | None
    series: str
    instrument_type: str
    lot_size: int
    name: str


def _utcnow() -> datetime:
    return datetime.now(UTC)


def default_fetcher(url: str, *, timeout: float = 60.0) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "text/csv"}, method="GET")  # noqa: S310 - fixed https host
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 - fixed https host
            return bytes(resp.read())
    except OSError as exc:  # URLError, timeouts, connection errors
        raise TransientBrokerError(f"Dhan instrument list download failed ({url}): {exc}") from exc


def parse_instrument_csv(raw: bytes, segment: str) -> tuple[dict[str, DhanSecurity], dict[str, Any]]:
    """Parse one segment CSV into ``{SYMBOL: DhanSecurity}`` plus parse statistics. Ambiguities are dropped."""
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    columns = [c for c in (reader.fieldnames or []) if c]
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise ValueError(f"Dhan instrument list {segment}: missing columns {missing}")
    candidates: dict[str, list[DhanSecurity]] = {}
    rows = 0
    for row in reader:
        rows += 1
        if (row.get("INSTRUMENT") or "").strip().upper() != "EQUITY":
            continue
        kind = (row.get("INSTRUMENT_TYPE") or "").strip().upper()
        symbol = (row.get("UNDERLYING_SYMBOL") or "").strip().upper()
        security_id = (row.get("SECURITY_ID") or "").strip()
        if kind not in KEPT_TYPES or not symbol or not security_id:
            continue
        try:
            lot = int(float(row.get("LOT_SIZE") or "1"))
        except ValueError:
            continue
        candidates.setdefault(symbol, []).append(DhanSecurity(
            security_id=security_id, symbol=symbol, exchange=(row.get("EXCH_ID") or "").strip().upper(),
            segment=segment, isin=(row.get("ISIN") or "").strip().upper() or None,
            series=(row.get("SERIES") or "").strip().upper(), instrument_type=kind, lot_size=max(lot, 1),
            name=(row.get("DISPLAY_NAME") or row.get("SYMBOL_NAME") or "").strip()))
    securities: dict[str, DhanSecurity] = {}
    ambiguous: list[str] = []
    for symbol, options in candidates.items():
        chosen = _choose(options)
        if chosen is None:
            ambiguous.append(symbol)
        else:
            securities[symbol] = chosen
    stats = {"rows": rows, "kept": len(securities), "ambiguous": sorted(ambiguous), "columns": columns}
    return securities, stats


def _choose(options: list[DhanSecurity]) -> DhanSecurity | None:
    if len(options) == 1:
        return options[0]
    for series in SERIES_PREFERENCE:
        matches = [o for o in options if o.series == series]
        if len(matches) == 1:
            return matches[0]
        if matches:
            return None
    return None


class DhanInstrumentMaster:
    """Symbol -> Dhan ``securityId`` for NSE/BSE cash equity, from the official list (cached)."""

    def __init__(self, cache_dir: str | Path | None = None, *, fetcher: Fetcher | None = None,
                 max_age: timedelta = DEFAULT_MAX_AGE, clock: Callable[[], datetime] = _utcnow,
                 url_template: str = INSTRUMENT_LIST_URL) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._fetch = fetcher if fetcher is not None else default_fetcher
        self.max_age = max_age
        self._clock = clock
        self.url_template = url_template
        self._loaded: dict[str, dict[str, DhanSecurity]] = {}
        self.provenance: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_securities(cls, securities: Iterable[DhanSecurity]) -> DhanInstrumentMaster:
        """Static master (tests / offline use): never fetches."""
        def refuse(url: str) -> bytes:
            raise TransientBrokerError(f"static Dhan instrument master cannot fetch {url}")

        master = cls(fetcher=refuse)
        for sec in securities:
            master._loaded.setdefault(sec.segment, {})[sec.symbol] = sec
            master.provenance.setdefault(sec.segment, {"source": "static", "stale": False})
        return master

    def _cache_path(self, segment: str) -> Path | None:
        return None if self.cache_dir is None else self.cache_dir / f"dhan_{segment}.json"

    def _read_cache(self, segment: str) -> tuple[dict[str, DhanSecurity], dict[str, Any]] | None:
        path = self._cache_path(segment)
        if path is None or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            securities = {sym: DhanSecurity(**item) for sym, item in data["securities"].items()}
            provenance = dict(data["provenance"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return securities, provenance

    def _write_cache(self, segment: str, securities: Mapping[str, DhanSecurity], provenance: dict[str, Any]) -> None:
        path = self._cache_path(segment)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"provenance": provenance,
                                   "securities": {s: asdict(v) for s, v in sorted(securities.items())}},
                                  indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def _download(self, segment: str) -> tuple[dict[str, DhanSecurity], dict[str, Any]]:
        url = self.url_template.format(segment=segment)
        raw = self._fetch(url)
        try:
            securities, stats = parse_instrument_csv(raw, segment)
        except (ValueError, UnicodeDecodeError) as exc:
            raise TransientBrokerError(f"Dhan instrument list {segment} unusable: {exc}") from exc
        if stats["rows"] < MIN_ROWS.get(segment, 1):
            raise TransientBrokerError(f"Dhan instrument list {segment} has only {stats['rows']} rows; refusing it")
        provenance = {"source": url, "fetched_at": self._clock().isoformat(),
                      "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "stale": False,
                      "rows": stats["rows"], "kept": stats["kept"], "ambiguous": stats["ambiguous"],
                      "columns": stats["columns"]}
        return securities, provenance

    def load(self, segment: str, *, refresh: bool = False) -> dict[str, DhanSecurity]:
        if segment in self._loaded and not refresh:
            return self._loaded[segment]
        cached = self._read_cache(segment)
        if cached is not None and not refresh:
            securities, provenance = cached
            try:
                fetched = datetime.fromisoformat(str(provenance.get("fetched_at")))
            except ValueError:
                fetched = datetime.min.replace(tzinfo=UTC)
            if self._clock() - fetched <= self.max_age:
                self._loaded[segment], self.provenance[segment] = securities, provenance
                return securities
        try:
            securities, provenance = self._download(segment)
        except TransientBrokerError as exc:
            if cached is None:
                raise
            securities, provenance = cached
            provenance = {**provenance, "stale": True, "refresh_error": str(exc)[:300]}
        else:
            self._write_cache(segment, securities, provenance)
        self._loaded[segment], self.provenance[segment] = securities, provenance
        return securities

    def security(self, symbol: str, exchange: str, *, isin: str | None = None) -> DhanSecurity:
        """Resolve ``symbol`` on ``exchange`` (NSE/BSE); OrderRejectedError if unknown/ambiguous/ISIN mismatch."""
        segment = SEGMENTS.get(exchange.strip().upper())
        if segment is None:
            raise OrderRejectedError(f"Dhan: unsupported exchange {exchange!r} (NSE or BSE cash equity only)")
        sec = self.load(segment).get(symbol.strip().upper())
        if sec is None:
            raise OrderRejectedError(f"Dhan: {symbol} not found as an equity/ETF in the {segment} instrument list")
        if isin and sec.isin and isin.strip().upper() != sec.isin:
            raise OrderRejectedError(f"Dhan: ISIN mismatch for {symbol}: order {isin}, instrument list {sec.isin}")
        return sec


__all__ = ["DhanInstrumentMaster", "DhanSecurity", "INSTRUMENT_LIST_URL", "SEGMENTS", "default_fetcher",
           "parse_instrument_csv"]
