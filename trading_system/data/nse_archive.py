"""India survivorship: official NSE delisted list, historical bhavcopy archives, point-in-time universes.

Sources (public, no account, verified 2026-11-08):

* ``delisted.xlsx`` (``nsearchives.nseindia.com`` / ``archives.nseindia.com`` ``/content/equities/``):
  sheets ``delisted`` (Symbol, Company Name, Board, Delisted Date, Type of Delisting; ~416 rows),
  ``Add Data-Comp. Delisted`` (compulsory delistings with exit price), ``Exit Provided``. Dates are
  Excel serials. Parsed with the stdlib XLSX reader (:mod:`.xlsx`).
* Legacy CM bhavcopy ``/content/historical/EQUITIES/YYYY/MON/cmDDMONYYYYbhav.csv.zip`` (until
  2024-07-05; columns ``SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP``
  plus ``TOTALTRADES,ISIN`` from ~2011). NSE answers 404 on holidays.
* UDiFF CM bhavcopy ``/content/cm/BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip`` (from 2024-01-01;
  the only format from 2024-07-08). Columns ``TradDt, Sgmt, FinInstrmTp, ISIN, TckrSymb, SctySrs,
  OpnPric, HghPric, LwPric, ClsPric, LastPric, PrvsClsgPric, TtlTradgVol, TtlTrfVal, TtlNbOfTxsExctd``.

Both bhavcopy formats carry **every** security that traded that day, including companies that later
delisted, so a universe built from them on each date is survivorship-free. Prices are raw: neither
format adjusts ``PREVCLOSE`` for splits/bonuses (verified: TATASTEEL 2022-07-28 legacy, RELIANCE
2024-10-28 UDiFF), so adjustments come from corporate actions (:mod:`.bse`) and are applied only
when the observed price jump confirms the announced ratio.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from trading_system.core.models import Market

from .calendars import CalendarRegistry, default_calendars
from .corporate_actions import DIVIDEND, SPLIT, CorporateAction
from .errors import AccessDeniedError, DataUnavailableError, SchemaError
from .http import HttpClient
from .providers.nse import NSE_ARCHIVES, nse_http
from .reference import CachedFile
from .store import DocumentCache, MemoryDocumentCache
from .symbol_changes import SymbolChange
from .xlsx import excel_serial_to_date, read_xlsx

log = logging.getLogger("trading_system.data.nse_archive")

NSE_DELISTED_URLS = (NSE_ARCHIVES + "/content/equities/delisted.xlsx",
                     "https://archives.nseindia.com/content/equities/delisted.xlsx")
LEGACY_BHAVCOPY_URL = NSE_ARCHIVES + "/content/historical/EQUITIES/{year}/{mon}/cm{day}{mon}{year}bhav.csv.zip"
UDIFF_BHAVCOPY_URL = NSE_ARCHIVES + "/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
UDIFF_HISTORY_START = date(2024, 1, 1)   # first UDiFF archive file
UDIFF_ONLY_FROM = date(2024, 7, 8)       # legacy archive discontinued after 2024-07-05
MAX_CSV_BYTES = 100 * 1024 * 1024
ARCHIVE_COLUMNS = ["symbol", "series", "isin", "open", "high", "low", "close", "last", "prev_close",
                   "volume", "traded_value", "trades"]
EQUITY_SERIES: tuple[str, ...] = ("EQ", "BE")
_PANEL_FIELDS = ("open", "high", "low", "close", "volume", "traded_value")


def utc_now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- delisted list


@dataclass(frozen=True)
class DelistedSecurity:
    symbol: str
    name: str
    delisted_on: date | None
    reason: str
    board: str = ""
    sheet: str = ""
    exit_price: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"symbol": self.symbol, "name": self.name, "delisted_on": self.delisted_on.isoformat()
                if self.delisted_on else None, "reason": self.reason, "board": self.board, "sheet": self.sheet,
                "exit_price": self.exit_price}


_TEXT_DATE_FORMATS = ("%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%b-%y", "%d.%m.%Y")


def _cell_date(value: str) -> date | None:
    text = value.strip()
    if not text or text in {"-", "NA", "N.A."}:
        return None
    try:
        return excel_serial_to_date(text)
    except ValueError:
        pass
    for fmt in _TEXT_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    return None


def _cell_float(value: str) -> float | None:
    try:
        number = float(value.replace(",", ""))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def parse_nse_delisted(content: bytes) -> list[DelistedSecurity]:
    """Parse NSE ``delisted.xlsx``. Raises :class:`SchemaError` if the main sheet's columns change."""
    workbook = read_xlsx(content)
    out: dict[tuple[str, date | None, str], DelistedSecurity] = {}
    parsed_main = False
    rows_seen = malformed = 0
    for sheet, rows in workbook.items():
        header_at = next((i for i, row in enumerate(rows[:5]) if any(c.strip().lower() == "symbol" for c in row)),
                         None)
        if header_at is None:
            continue
        header = [c.strip().lower() for c in rows[header_at]]
        if "delisted date" not in header:
            continue  # e.g. the promoter list: no dates, not a delisting record
        col = {name: header.index(name) for name in header if name}
        name_col = col.get("company name", col.get("company", col.get("name of the company")))
        reason_col = col.get("type of delisting")
        exit_col = col.get("exit price (fair value)", col.get("exit price"))
        if sheet.strip().lower() == "delisted":
            if name_col is None or reason_col is None:
                raise SchemaError(f"NSE delisted.xlsx main sheet columns changed: {rows[header_at]}")
            parsed_main = True
        for row in rows[header_at + 1:]:
            cells = row + [""] * (len(header) - len(row))
            symbol = cells[col["symbol"]].strip().upper()
            if not symbol:
                continue
            rows_seen += 1
            delisted_on = _cell_date(cells[col["delisted date"]])
            if delisted_on is None:
                malformed += 1
            item = DelistedSecurity(
                symbol, cells[name_col].replace("\xa0", " ").strip() if name_col is not None else "",
                delisted_on, cells[reason_col].strip() if reason_col is not None else "",
                cells[col["board"]].strip() if "board" in col else "", sheet,
                _cell_float(cells[exit_col]) if exit_col is not None else None)
            key = (symbol, delisted_on, sheet)
            out.setdefault(key, item)
    if not parsed_main:
        raise SchemaError(f"NSE delisted.xlsx has no 'delisted' sheet with a Delisted Date column: {list(workbook)}")
    if rows_seen < 50:
        raise SchemaError(f"NSE delisted.xlsx has only {rows_seen} rows; expected hundreds")
    if malformed > max(5, 0.05 * rows_seen):
        raise SchemaError(f"{malformed} of {rows_seen} NSE delisted rows have no parseable date; schema changed?")
    return sorted(out.values(), key=lambda d: (d.delisted_on or date.min, d.symbol, d.sheet))


class NseDelistedFeed:
    """Cached ``delisted.xlsx`` (``<directory>/delisted.xlsx`` + meta); validated before replacing."""

    NAME = "delisted.xlsx"

    def __init__(self, directory: Path, http_factory: Callable[[], Any] | None = None, *,
                 max_age: timedelta = timedelta(days=30), clock: Callable[[], datetime] = utc_now) -> None:
        self.file = CachedFile(Path(directory), self.NAME, max_age=max_age, clock=clock)
        self.http_factory = http_factory
        self.status: dict[str, Any] = {}

    def refresh(self, *, force: bool = False) -> dict[str, Any]:
        if self.http_factory is None:
            self.status = {"refreshed": False, "reason": "no HTTP client configured"}
            return self.status
        if not force and not self.file.is_stale():
            self.status = {"refreshed": False, "reason": "cache fresh",
                           "fetched_at": self.file.meta().get("fetched_at")}
            return self.status
        http = self.http_factory()
        errors: list[str] = []
        for url in NSE_DELISTED_URLS:
            try:
                response = http.get(url)
                items = parse_nse_delisted(response.content)
            except AccessDeniedError:
                raise
            except Exception as exc:
                errors.append(f"{url}: {type(exc).__name__}: {exc}")
                continue
            latest = max((i.delisted_on for i in items if i.delisted_on), default=None)
            meta = self.file.store(response.content, url=url, fetched_at=response.fetched_at,
                                   summary={"rows": len(items), "latest_delisting": latest.isoformat() if latest
                                            else None})
            self.status = {"refreshed": True, "rows": len(items), "fetched_at": meta["fetched_at"], "url": url}
            return self.status
        self.status = {"refreshed": False, "errors": errors, "cached_from": self.file.meta().get("fetched_at")}
        return self.status

    def securities(self) -> list[DelistedSecurity]:
        content = self.file.read()
        if content is None:
            return []
        try:
            return parse_nse_delisted(content)
        except SchemaError as exc:
            log.warning("cached NSE delisted list unreadable: %s", exc)
            return []


# --------------------------------------------------------------------------- bhavcopy archive


def legacy_bhavcopy_url(d: date) -> str:
    mon = d.strftime("%b").upper()
    return LEGACY_BHAVCOPY_URL.format(year=d.year, mon=mon, day=f"{d.day:02d}")


def udiff_bhavcopy_url(d: date) -> str:
    return UDIFF_BHAVCOPY_URL.format(ymd=d.strftime("%Y%m%d"))


def _unzip_single_csv(content: bytes, expected: date) -> str:
    if not content.startswith(b"PK\x03\x04"):
        kind = "HTML" if b"<html" in content[:400].lower() or b"<!doctype" in content[:400].lower() else "non-ZIP"
        raise SchemaError(f"NSE bhavcopy for {expected} is {kind}, not a ZIP")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = [i for i in archive.infolist() if i.filename.lower().endswith(".csv")]
            if len(members) != 1:
                raise SchemaError(f"NSE bhavcopy ZIP for {expected} has {len(members)} CSV members")
            if members[0].file_size > MAX_CSV_BYTES:
                raise SchemaError(f"NSE bhavcopy for {expected} is {members[0].file_size} bytes uncompressed")
            return archive.read(members[0]).decode("utf-8-sig", errors="replace")
    except zipfile.BadZipFile as exc:
        raise SchemaError(f"corrupt NSE bhavcopy ZIP for {expected}: {exc}") from exc


def _frame(rows: list[dict[str, Any]], expected: date) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=ARCHIVE_COLUMNS)
    for column in ("open", "high", "low", "close", "last", "prev_close", "volume", "traded_value", "trades"):
        frame[column] = pd.to_numeric(frame[column].replace({"": None, "-": None}), errors="coerce")
    frame["symbol"] = frame["symbol"].str.strip().str.upper()
    frame["series"] = frame["series"].str.strip().str.upper()
    frame["isin"] = frame["isin"].fillna("").str.strip().str.upper()
    frame["date"] = pd.Timestamp(expected)
    return frame


def parse_legacy_bhavcopy(content: bytes, expected: date) -> pd.DataFrame:
    """Legacy ``cmDDMONYYYYbhav.csv.zip`` -> normalized frame (:data:`ARCHIVE_COLUMNS` + ``date``)."""
    text = _unzip_single_csv(content, expected)
    reader = csv.DictReader(io.StringIO(text))
    required = {"SYMBOL", "SERIES", "OPEN", "HIGH", "LOW", "CLOSE", "PREVCLOSE", "TOTTRDQTY", "TOTTRDVAL", "TIMESTAMP"}
    fields = {(f or "").strip().upper() for f in reader.fieldnames or []}
    if not required <= fields:
        raise SchemaError(f"legacy bhavcopy {expected}: missing columns {sorted(required - fields)}")
    rows: list[dict[str, Any]] = []
    stamps: set[str] = set()
    for raw in reader:
        row = {(k or "").strip().upper(): (v or "").strip() for k, v in raw.items() if k}
        if not row.get("SYMBOL"):
            continue
        stamps.add(row["TIMESTAMP"].upper())
        rows.append({"symbol": row["SYMBOL"], "series": row["SERIES"], "isin": row.get("ISIN", ""),
                     "open": row["OPEN"], "high": row["HIGH"], "low": row["LOW"], "close": row["CLOSE"],
                     "last": row.get("LAST", ""), "prev_close": row["PREVCLOSE"], "volume": row["TOTTRDQTY"],
                     "traded_value": row["TOTTRDVAL"], "trades": row.get("TOTALTRADES", "")})
    if not rows:
        raise SchemaError(f"legacy bhavcopy {expected} has no rows")
    try:
        dates = {datetime.strptime(s, "%d-%b-%Y").replace(tzinfo=UTC).date() for s in stamps}
    except ValueError as exc:
        raise SchemaError(f"legacy bhavcopy {expected}: unparseable TIMESTAMP {sorted(stamps)[:3]}") from exc
    if dates != {expected}:
        raise DataUnavailableError(f"legacy bhavcopy requested for {expected} embeds {sorted(dates)}")
    return _frame(rows, expected)


def parse_udiff_bhavcopy(content: bytes, expected: date) -> pd.DataFrame:
    """UDiFF ``BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip`` -> normalized frame (cash-market stocks)."""
    text = _unzip_single_csv(content, expected)
    reader = csv.DictReader(io.StringIO(text))
    required = {"TradDt", "Sgmt", "FinInstrmTp", "ISIN", "TckrSymb", "SctySrs", "OpnPric", "HghPric", "LwPric",
                "ClsPric", "PrvsClsgPric", "TtlTradgVol", "TtlTrfVal"}
    fields = {(f or "").strip() for f in reader.fieldnames or []}
    if not required <= fields:
        raise SchemaError(f"UDiFF bhavcopy {expected}: missing columns {sorted(required - fields)}")
    rows: list[dict[str, Any]] = []
    stamps: set[str] = set()
    for raw in reader:
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items() if k}
        if row.get("Sgmt") != "CM" or row.get("FinInstrmTp") != "STK" or not row.get("TckrSymb"):
            continue
        stamps.add(row["TradDt"])
        rows.append({"symbol": row["TckrSymb"], "series": row["SctySrs"], "isin": row["ISIN"],
                     "open": row["OpnPric"], "high": row["HghPric"], "low": row["LwPric"], "close": row["ClsPric"],
                     "last": row.get("LastPric", ""), "prev_close": row["PrvsClsgPric"],
                     "volume": row["TtlTradgVol"], "traded_value": row["TtlTrfVal"],
                     "trades": row.get("TtlNbOfTxsExctd", "")})
    if not rows:
        raise SchemaError(f"UDiFF bhavcopy {expected} has no CM/STK rows")
    try:
        dates = {date.fromisoformat(s) for s in stamps}
    except ValueError as exc:
        raise SchemaError(f"UDiFF bhavcopy {expected}: unparseable TradDt {sorted(stamps)[:3]}") from exc
    if dates != {expected}:
        raise DataUnavailableError(f"UDiFF bhavcopy requested for {expected} embeds {sorted(dates)}")
    return _frame(rows, expected)


_PARSERS: dict[str, tuple[Callable[[date], str], Callable[[bytes, date], pd.DataFrame]]] = {
    "legacy": (legacy_bhavcopy_url, parse_legacy_bhavcopy),
    "udiff": (udiff_bhavcopy_url, parse_udiff_bhavcopy),
}


def archive_formats(d: date) -> tuple[str, ...]:
    """Formats to try for ``d`` in order of preference."""
    if d >= UDIFF_ONLY_FROM:
        return ("udiff",)
    if d >= UDIFF_HISTORY_START:
        return ("legacy", "udiff")
    return ("legacy",)


class NseBhavcopyArchive:
    """Whole-market historical bhavcopies (legacy + UDiFF), validated and cached as raw ZIPs.

    ``session(d)`` returns every cash-market security that traded on ``d`` (all series). Raw files are
    cached in a :class:`DocumentCache` (``BarStore`` in production/research) keyed by format and date;
    a cached file is re-validated on read. Requests go through the polite NSE client (0.5 s spacing,
    403/429 stop everything).
    """

    name = "nse_cm_bhavcopy_archive"

    def __init__(self, http: HttpClient | None = None, *, documents: DocumentCache | None = None,
                 calendars: CalendarRegistry | None = None, now_fn: Callable[[], datetime] = utc_now) -> None:
        self.http = http or nse_http()
        self.documents: DocumentCache = documents if documents is not None else MemoryDocumentCache()
        self.calendars = calendars or default_calendars()
        self.now_fn = now_fn
        self.unavailable: dict[date, str] = {}
        self.sources: dict[date, dict[str, Any]] = {}

    def session(self, d: date) -> pd.DataFrame:
        if d in self.unavailable:
            raise DataUnavailableError(self.unavailable[d])
        calendar = self.calendars[Market.IN]
        if not calendar.is_session_complete(d, self.now_fn()):
            raise DataUnavailableError(f"{d} is not a completed NSE session")
        errors: list[str] = []
        for fmt in archive_formats(d):
            url_for, parse = _PARSERS[fmt]
            key = f"{fmt}/{d.isoformat()}"
            cached = self.documents.get_document(self.name, key)
            if cached is not None:
                try:
                    frame = parse(cached.content, d)
                except (SchemaError, DataUnavailableError) as exc:
                    errors.append(f"cached {key}: {exc}")
                else:
                    self.sources[d] = {"format": fmt, "url": cached.url, "sha256": cached.sha256,
                                       "fetched_at": cached.fetched_at.isoformat(), "cached": True}
                    return frame
            url = url_for(d)
            try:
                response = self.http.get(url)
                frame = parse(response.content, d)
            except AccessDeniedError:
                raise
            except (DataUnavailableError, SchemaError) as exc:
                errors.append(f"{url}: {exc}")
                continue
            doc = self.documents.put_document(self.name, key, url, response.content, response.fetched_at)
            self.sources[d] = {"format": fmt, "url": url, "sha256": doc.sha256,
                               "fetched_at": response.fetched_at.isoformat(), "cached": False}
            return frame
        message = f"No NSE archive bhavcopy for {d}: " + " | ".join(errors)
        if self.now_fn() - calendar.session_close(d) > timedelta(days=2):
            self.unavailable[d] = message
        raise DataUnavailableError(message)

    def sessions(self, start: date, end: date, *,
                 progress: Callable[[int, int, date], None] | None = None) -> dict[date, pd.DataFrame]:
        """All available completed sessions in ``[start, end]``; failures recorded in :attr:`unavailable`."""
        days = self.calendars[Market.IN].sessions(start, end)
        out: dict[date, pd.DataFrame] = {}
        for count, day in enumerate(days, start=1):
            try:
                out[day] = self.session(day)
            except DataUnavailableError as exc:
                self.unavailable.setdefault(day, str(exc))
            if progress is not None:
                progress(count, len(days), day)
        return out


# --------------------------------------------------------------------------- point-in-time panel


def canonical_symbol(symbol: str, on: date, changes: Iterable[SymbolChange]) -> str:
    """Latest symbol of the security trading as ``symbol`` on ``on`` (follows later renames)."""
    return _RenameIndex(changes).canonical(symbol, on)


class _RenameIndex:
    def __init__(self, changes: Iterable[SymbolChange]) -> None:
        self.by_old: dict[str, list[SymbolChange]] = {}
        for change in sorted(changes, key=lambda c: (c.effective, c.old, c.new)):
            self.by_old.setdefault(change.old, []).append(change)

    def canonical(self, symbol: str, on: date) -> str:
        current, when = symbol.upper(), on
        for _ in range(10):  # bounded: protects against cyclic data
            nxt = next((c for c in self.by_old.get(current, ()) if c.effective > when), None)
            if nxt is None:
                return current
            current, when = nxt.new, nxt.effective
        return current


@dataclass
class NsePanel:
    """Date x symbol matrices built from archive bhavcopies (raw, unadjusted prices)."""

    fields: dict[str, pd.DataFrame]
    isins: dict[str, set[str]]
    renamed: dict[str, list[str]] = field(default_factory=dict)
    duplicates: list[dict[str, Any]] = field(default_factory=list)

    @property
    def close(self) -> pd.DataFrame:
        return self.fields["close"]

    @property
    def calendar(self) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(self.fields["close"].index)

    def first_seen(self) -> pd.Series:
        return self.close.notna().idxmax()

    def last_seen(self) -> pd.Series:
        return self.close.notna().iloc[::-1].idxmax()


def build_nse_panel(tables: Mapping[date, pd.DataFrame], *, series: Iterable[str] = EQUITY_SERIES,
                    isin_prefix: str | None = "INE", symbol_changes: Iterable[SymbolChange] = ()) -> NsePanel:
    """Stack session tables into matrices keyed by the security's latest NSE symbol.

    ``isin_prefix="INE"`` keeps company shares (ETFs/mutual-fund units have ``INF`` ISINs). Renames from
    the official NSE symbol-change list are merged so a renamed company is one continuous series.
    """
    allowed = tuple(series)
    renames = _RenameIndex(symbol_changes)
    frames: list[pd.DataFrame] = []
    renamed: dict[str, set[str]] = {}
    duplicates: list[dict[str, Any]] = []
    for day in sorted(tables):
        table = tables[day]
        rows = table.loc[table["series"].isin(allowed)]
        if isin_prefix:
            rows = rows.loc[rows["isin"].eq("") | rows["isin"].str.startswith(isin_prefix)]
        rows = rows.assign(_rank=rows["series"].map({s: i for i, s in enumerate(allowed)}))
        rows = rows.sort_values(["symbol", "_rank"], kind="stable")
        if renames.by_old:
            mapped = [renames.canonical(s, day) if s in renames.by_old else s for s in rows["symbol"]]
            for original, new in zip(rows["symbol"], mapped, strict=True):
                if original != new:
                    renamed.setdefault(new, set()).add(original)
            rows = rows.assign(symbol=mapped)
        dup = rows["symbol"].duplicated(keep="first")
        if dup.any():
            duplicates.extend({"date": day.isoformat(), "symbol": s} for s in rows.loc[dup, "symbol"])
            rows = rows.loc[~dup]
        frames.append(rows[["date", "symbol", "isin", *_PANEL_FIELDS]])
    if not frames:
        raise DataUnavailableError("no bhavcopy sessions to build a panel from")
    stacked = pd.concat(frames, ignore_index=True)
    fields = {name: stacked.pivot(index="date", columns="symbol", values=name).sort_index().astype("float64")
              for name in _PANEL_FIELDS}
    calendar = pd.DatetimeIndex(sorted(pd.Timestamp(d) for d in tables), name="date")
    fields = {name: frame.reindex(calendar) for name, frame in fields.items()}
    isins: dict[str, set[str]] = {}
    for symbol, isin in stacked.loc[stacked["isin"].ne(""), ["symbol", "isin"]].drop_duplicates().itertuples(
            index=False):
        isins.setdefault(str(symbol), set()).add(str(isin))
    return NsePanel(fields, isins, {k: sorted(v) for k, v in renamed.items()}, duplicates)


class PointInTimeNseUniverse:
    """Who was listed and trading on each date - including companies that later delisted.

    Membership on ``d`` = EQ/BE company shares (``INE`` ISIN) with a bar in that day's official bhavcopy.
    The official delisted list annotates names that later left (reason, date).
    """

    def __init__(self, panel: NsePanel, delisted: Iterable[DelistedSecurity] = ()) -> None:
        self.panel = panel
        self.delisted: dict[str, DelistedSecurity] = {}
        for item in delisted:
            if item.sheet.lower() == "delisted" or item.symbol not in self.delisted:
                self.delisted[item.symbol] = item
        self._last_seen = panel.last_seen()
        self._end = panel.calendar[-1]

    def members(self, d: date | pd.Timestamp) -> list[str]:
        stamp = pd.Timestamp(d)
        if stamp not in self.panel.close.index:
            raise DataUnavailableError(f"{stamp.date()} is not a session in the archive panel")
        row = self.panel.close.loc[stamp]
        return sorted(row.index[row.notna()])

    def survivors(self) -> list[str]:
        """Symbols trading on the panel's last session (what a current-listings universe would contain)."""
        return self.members(self._end)

    def later_gone(self, d: date | pd.Timestamp) -> list[str]:
        """Members on ``d`` that no longer trade at the panel end (delisted, merged, suspended)."""
        return [s for s in self.members(d) if self._last_seen[s] < self._end]

    def departure(self, symbol: str) -> dict[str, Any]:
        last = self._last_seen[symbol]
        info = self.delisted.get(symbol)
        return {"symbol": symbol, "last_traded": str(pd.Timestamp(last).date()),
                "still_trading": bool(last == self._end),
                "official_delisting": info.to_dict() if info else None}

    def summary(self) -> dict[str, Any]:
        gone = [s for s in self.panel.close.columns if self._last_seen[s] < self._end]
        explained = [s for s in gone if s in self.delisted]
        return {"sessions": len(self.panel.calendar), "first_session": str(self.panel.calendar[0].date()),
                "last_session": str(self._end.date()), "securities_seen": int(self.panel.close.shape[1]),
                "survivors": len(self.survivors()), "no_longer_trading": len(gone),
                "officially_delisted": len(explained), "renamed_series_merged": len(self.panel.renamed)}


# --------------------------------------------------------------------------- adjustments


@dataclass
class AdjustmentResult:
    factor: pd.DataFrame          # multiply raw prices by this to get back-adjusted prices
    applied: list[dict[str, Any]]
    rejected: list[dict[str, Any]]


def _verified(observed: float, expected_multiplier: float) -> bool:
    """A split/bonus is confirmed when the ex-date price ratio is closer to the announced ratio than to 1."""
    if not (math.isfinite(observed) and observed > 0 and expected_multiplier > 0):
        return False
    distance = abs(math.log(observed) - math.log(expected_multiplier))
    return distance < abs(math.log(observed)) and distance <= math.log(1.3)


def adjustment_factors(close: pd.DataFrame, open_: pd.DataFrame, actions: Iterable[CorporateAction], *,
                       include_dividends: bool = True) -> AdjustmentResult:
    """CRSP-style back-adjustment factors for a raw price panel from (mapped) corporate actions.

    Splits/bonuses (``value`` = shares after/before) are applied only when ``prev close / ex-date open``
    confirms the ratio; otherwise they are reported in ``rejected`` (the raw jump stays and is left to
    the jump filters). Dividends multiply earlier prices by ``1 - amount / previous close`` (skipped when
    implausible, i.e. >= 50% of the price).
    """
    step = pd.DataFrame(1.0, index=close.index, columns=close.columns)
    applied: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    index = close.index
    for action in sorted(actions, key=lambda a: (a.ex_date, a.symbol, a.kind)):
        if action.symbol not in close.columns:
            continue
        stamp = pd.Timestamp(action.ex_date)
        position = int(index.searchsorted(stamp))
        if position >= len(index) or position == 0:
            continue
        column = close[action.symbol]
        previous = column.iloc[:position].last_valid_index()
        if previous is None:
            continue
        prev_close = float(column.loc[previous])
        ex_row = index[position]
        record = {"symbol": action.symbol, "ex_date": action.ex_date.isoformat(), "kind": action.kind,
                  "value": action.value, "source": action.source, "trading_day": str(ex_row.date())}
        if action.kind == SPLIT:
            ex_open = float(open_.at[ex_row, action.symbol]) if pd.notna(open_.at[ex_row, action.symbol]) \
                else float(column.at[ex_row]) if pd.notna(column.at[ex_row]) else math.nan
            observed = prev_close / ex_open if ex_open and math.isfinite(ex_open) else math.nan
            record["observed_ratio"] = observed
            if _verified(observed, action.value):
                step.at[previous, action.symbol] *= 1.0 / action.value
                applied.append(record)
            else:
                rejected.append({**record, "reason": "ex-date price ratio does not confirm the announced ratio"})
        elif action.kind == DIVIDEND and include_dividends:
            if 0 < action.value < 0.5 * prev_close:
                step.at[previous, action.symbol] *= 1 - action.value / prev_close
                applied.append(record)
            else:
                rejected.append({**record, "reason": "implausible dividend relative to price"})
    # step on the last trading day before the ex-date applies to that day and every earlier day.
    factor = step.iloc[::-1].cumprod().iloc[::-1]
    return AdjustmentResult(factor.astype("float64"), applied, rejected)


def unexplained_jumps(close: pd.DataFrame, *, up: float = 0.5, down: float = -0.45) -> list[dict[str, Any]]:
    """Daily moves beyond the quality engine's thresholds (after adjustment): candidates for exclusion."""
    returns = close.pct_change(fill_method=None)
    hits = np.argwhere(((returns > up) | (returns < down)).to_numpy())
    return [{"date": str(close.index[i].date()), "symbol": str(close.columns[j]),
             "return": float(returns.iat[i, j])} for i, j in hits]

