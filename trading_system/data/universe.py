"""Tradable-universe construction for NSE (India) and US common equities.

Ported from the research scans in ``honest-test`` with the same filtering rules:

* NSE: ``EQUITY_L.csv`` rows in series EQ/BE with an ``INE`` ISIN, minus every
  symbol or ISIN on the official ETF list and names that look like ETFs, REITs,
  InvITs, funds, debt, preference shares, rights or warrants.
* US: Nasdaq ``nasdaqlisted.txt`` plus NYSE / NYSE American rows of
  ``otherlisted.txt``; test issues, ETFs, NextShares, ``$`` tickers and
  non-common security names are dropped.

An unexpected source schema raises :class:`SchemaError`; an unfiltered universe
is never returned.

Survivorship bias: every builder here uses CURRENT exchange listings only.
Delisted, merged or suspended names are absent, so a backtest run over these
universes overstates historical returns. Treat results accordingly.
"""

from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

import pandas as pd

from trading_system.core.models import Instrument, Market

from .errors import DataError, DataUnavailableError, SchemaError
from .http import HttpClient

NSE_ARCHIVES = "https://nsearchives.nseindia.com"
NSE_EQUITY_LIST_URL = f"{NSE_ARCHIVES}/content/equities/EQUITY_L.csv"
NSE_ETF_LIST_URL = f"{NSE_ARCHIVES}/content/equities/eq_etfseclist.csv"
NSE_NIFTY500_URL = f"{NSE_ARCHIVES}/content/indices/ind_nifty500list.csv"
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt"

US_DEFAULT_MIN_PRICE = 5.0
US_DEFAULT_MIN_DOLLAR_VOLUME = 1_000_000.0
IN_DEFAULT_MIN_PRICE = 50.0
IN_DEFAULT_MIN_TRADED_VALUE = 50_000_000.0

NSE_SERIES = ("EQ", "BE")
NSE_EXCLUDED_NAME = re.compile(
    r"\b(?:ETF|REIT|INVIT|investment trust|infrastructure trust|mutual fund|"
    r"debenture|bond|preference|preferred|rights|warrant)\b", re.I
)
US_EXCLUDED_SECURITY_NAME = re.compile(
    r"\b(?:warrants?|rights?|units?|preferred|preference|notes?|debentures?|"
    r"bonds?|ETNs?|ETCs?|Pfd|Perp|funds?|trusts?|subscription receipts?|"
    r"when[- ]issued|depositary receipts?)\b",
    re.IGNORECASE,
)
US_EXCLUDED_TICKER = re.compile(r"[$]")
US_OTHER_EXCHANGES: dict[str, str] = {"N": "NYSE", "A": "NYSE American"}

_NSE_EQUITY_COLUMNS = frozenset({"SYMBOL", "NAME OF COMPANY", "SERIES", "ISIN NUMBER"})
_NSE_ETF_COLUMNS = frozenset({"Symbol", "ISINNumber"})
_NSE_INDUSTRY_COLUMNS = frozenset({"Symbol", "Industry"})
_NASDAQ_COLUMNS = frozenset({"Symbol", "Security Name", "Test Issue", "ETF"})
_OTHER_COLUMNS = frozenset({"ACT Symbol", "Security Name", "Exchange", "Test Issue", "ETF"})
_SESSION_COLUMNS = frozenset({"series", "close", "volume", "traded_value"})


@dataclass(frozen=True)
class UniverseMember:
    """One listed security that survived the universe filters."""

    symbol: str
    name: str
    market: Market
    exchange: str
    isin: str | None = None
    series: str | None = None
    industry: str | None = None

    def to_instrument(self) -> Instrument:
        """Return the core ``Instrument`` (INR/NSE for India, USD for US)."""
        if self.market is Market.IN:
            return Instrument(self.symbol, Market.IN, "NSE", "INR", isin=self.isin)
        return Instrument(self.symbol, Market.US, self.exchange, "USD", isin=self.isin)


@dataclass(frozen=True)
class SourceDocument:
    """Provenance of one downloaded listing file."""

    name: str
    url: str
    sha256: str
    fetched_at: datetime | None


@dataclass(frozen=True)
class Universe:
    """Filtered current listings (survivorship-biased) with filter counts and sources."""

    market: Market
    members: tuple[UniverseMember, ...]
    counts: dict[str, int]
    sources: tuple[SourceDocument, ...] = ()

    def symbols(self) -> list[str]:
        return [member.symbol for member in self.members]

    def instruments(self) -> list[Instrument]:
        return [member.to_instrument() for member in self.members]


@dataclass(frozen=True)
class LiquidityResult:
    """Members passing a liquidity screen, plus reasons and metrics for every member."""

    passed: tuple[UniverseMember, ...]
    rejected: dict[str, str]
    metrics: dict[str, dict[str, float]]


# --------------------------------------------------------------------------- parsing


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("\ufeff") else text


def _clean_row(row: Mapping[str | None, object]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in row.items():
        if key is None:  # surplus fields on a malformed line
            continue
        cleaned[key.strip()] = value.strip() if isinstance(value, str) else ""
    return cleaned


def parse_csv_table(text: str) -> list[dict[str, str]]:
    """Parse CSV text into rows with stripped keys and values (BOM tolerant)."""
    return [_clean_row(row) for row in csv.DictReader(io.StringIO(_strip_bom(text)))]


def parse_pipe_table(text: str) -> list[dict[str, str]]:
    """Parse a Nasdaq Trader pipe file, skipping the ``File Creation Time`` footer."""
    rows: list[dict[str, str]] = []
    for row in csv.DictReader(io.StringIO(_strip_bom(text)), delimiter="|"):
        if not row:
            continue
        if any(isinstance(value, str) and value.strip().startswith("File Creation Time:")
               for value in row.values()):
            continue
        rows.append(_clean_row(row))
    return rows


def _require(rows: list[dict[str, str]], columns: frozenset[str], what: str) -> None:
    if not rows:
        raise SchemaError(f"Empty {what}; refusing an unfiltered universe.")
    missing = columns - rows[0].keys()
    if missing:
        raise SchemaError(f"Invalid {what} schema (missing {sorted(missing)}); refusing an unfiltered universe.")


def _industry_map(industry_text: str) -> dict[str, str]:
    if not industry_text.strip():
        return {}
    rows = parse_csv_table(industry_text)
    _require(rows, _NSE_INDUSTRY_COLUMNS, "NSE industry list")
    return {row["Symbol"]: row["Industry"] for row in rows if row["Symbol"] and row["Industry"]}


# --------------------------------------------------------------------------- builders


def build_nse_universe(equity_text: str, etf_text: str, industry_text: str = "") -> Universe:
    """Build the NSE common-equity universe from official archive files."""
    equities, etfs = parse_csv_table(equity_text), parse_csv_table(etf_text)
    _require(equities, _NSE_EQUITY_COLUMNS, "official NSE equity-list")
    _require(etfs, _NSE_ETF_COLUMNS, "official NSE ETF-list")
    etf_symbols = {row["Symbol"] for row in etfs if row["Symbol"]}
    etf_isins = {row["ISINNumber"] for row in etfs if row["ISINNumber"]}
    industry = _industry_map(industry_text)
    counts = {"official_equity_rows": len(equities), "series_excluded": 0,
              "non_common_or_etf_excluded": 0, "duplicate_symbols": 0}
    unique: dict[str, UniverseMember] = {}
    for row in equities:
        symbol, isin, series, name = row["SYMBOL"], row["ISIN NUMBER"], row["SERIES"], row["NAME OF COMPANY"]
        if series not in NSE_SERIES:
            counts["series_excluded"] += 1
            continue
        if (not symbol or not isin.startswith("INE") or symbol in etf_symbols or isin in etf_isins
                or NSE_EXCLUDED_NAME.search(name)):
            counts["non_common_or_etf_excluded"] += 1
            continue
        if symbol in unique:
            counts["duplicate_symbols"] += 1
            continue
        unique[symbol] = UniverseMember(symbol, name, Market.IN, "NSE", isin=isin, series=series,
                                        industry=industry.get(symbol))
    counts["common_equity_candidates"] = len(unique)
    counts["official_industry_covered"] = sum(m.industry is not None for m in unique.values())
    return Universe(Market.IN, tuple(unique.values()), counts)


def build_nse_etf_universe(etf_text: str) -> Universe:
    """Build a universe of NSE-listed ETFs from ``eq_etfseclist.csv``."""
    rows = parse_csv_table(etf_text)
    _require(rows, _NSE_ETF_COLUMNS, "official NSE ETF-list")
    counts = {"official_etf_rows": len(rows), "missing_symbol_excluded": 0, "duplicate_symbols": 0}
    unique: dict[str, UniverseMember] = {}
    for row in rows:
        symbol = row["Symbol"]
        if not symbol:
            counts["missing_symbol_excluded"] += 1
            continue
        if symbol in unique:
            counts["duplicate_symbols"] += 1
            continue
        name = row.get("SecurityName") or row.get("Underlying") or symbol
        unique[symbol] = UniverseMember(symbol, name, Market.IN, "NSE", isin=row["ISINNumber"] or None,
                                        industry=row.get("Underlying") or None)
    counts["etf_candidates"] = len(unique)
    return Universe(Market.IN, tuple(unique.values()), counts)


def build_us_universe(nasdaq_text: str, other_text: str) -> Universe:
    """Build the Nasdaq / NYSE / NYSE American common-stock universe."""
    nasdaq_rows, other_rows = parse_pipe_table(nasdaq_text), parse_pipe_table(other_text)
    _require(nasdaq_rows, _NASDAQ_COLUMNS, "nasdaqlisted.txt")
    _require(other_rows, _OTHER_COLUMNS, "otherlisted.txt")

    exchange_rows = {"Nasdaq": 0, "NYSE": 0, "NYSE American": 0}
    # (symbol, name, exchange, test_issue, etf, nextshares)
    candidates: list[tuple[str, str, str, str, str, str]] = []
    for row in nasdaq_rows:
        symbol = row["Symbol"]
        if not symbol:
            continue
        exchange_rows["Nasdaq"] += 1
        candidates.append((symbol, row["Security Name"], "Nasdaq", row["Test Issue"], row["ETF"],
                           row.get("NextShares", "")))
    for row in other_rows:
        symbol = row["ACT Symbol"]
        exchange = US_OTHER_EXCHANGES.get(row["Exchange"])
        if not symbol or not exchange:
            continue
        exchange_rows[exchange] += 1
        candidates.append((symbol, row["Security Name"], exchange, row["Test Issue"], row["ETF"], ""))

    excluded_test = excluded_fund = excluded_type = excluded_ticker = duplicates = 0
    unique: dict[str, UniverseMember] = {}
    for symbol, name, exchange, test_issue, etf, nextshares in candidates:
        if test_issue != "N":
            excluded_test += 1
            continue
        if etf != "N" or nextshares not in ("", "N"):
            excluded_fund += 1
            continue
        if US_EXCLUDED_TICKER.search(symbol):
            excluded_ticker += 1
            continue
        if US_EXCLUDED_SECURITY_NAME.search(name):
            excluded_type += 1
            continue
        key = symbol.upper()
        if key in unique:
            duplicates += 1
            continue
        unique[key] = UniverseMember(symbol, name, Market.US, exchange)

    counts = {
        "nasdaq_listed_rows": exchange_rows["Nasdaq"],
        "nyse_listed_rows": exchange_rows["NYSE"],
        "nyse_american_listed_rows": exchange_rows["NYSE American"],
        "exchange_listed_rows": len(candidates),
        "test_issues_excluded": excluded_test,
        "etfs_and_nextshares_excluded": excluded_fund,
        "non_common_symbol_formats_excluded": excluded_ticker,
        "non_common_security_names_excluded": excluded_type,
        "duplicate_symbols_excluded": duplicates,
        "common_stock_candidates": len(unique),
    }
    return Universe(Market.US, tuple(unique.values()), counts)


# --------------------------------------------------------------------------- fetching


def listed_nse_symbols(equity_text: str, etf_text: str) -> set[str]:
    """Every symbol currently on the official NSE equity list (any series) or ETF list (unfiltered).

    Used to detect delisted holdings, so ETFs and non-EQ series count as listed.
    """
    equities, etfs = parse_csv_table(equity_text), parse_csv_table(etf_text)
    _require(equities, _NSE_EQUITY_COLUMNS, "official NSE equity-list")
    _require(etfs, _NSE_ETF_COLUMNS, "official NSE ETF-list")
    return {row["SYMBOL"].upper() for row in equities if row["SYMBOL"]} | {
        row["Symbol"].upper() for row in etfs if row["Symbol"]}


def listed_us_symbols(nasdaq_text: str, other_text: str) -> set[str]:
    """Every non-test symbol in the Nasdaq Trader directories (stocks, ETFs and funds alike)."""
    nasdaq_rows, other_rows = parse_pipe_table(nasdaq_text), parse_pipe_table(other_text)
    _require(nasdaq_rows, _NASDAQ_COLUMNS, "nasdaqlisted.txt")
    _require(other_rows, _OTHER_COLUMNS, "otherlisted.txt")
    out = {row["Symbol"].upper() for row in nasdaq_rows if row["Symbol"] and row["Test Issue"] == "N"}
    out |= {row["ACT Symbol"].upper() for row in other_rows if row["ACT Symbol"] and row["Test Issue"] == "N"}
    return out


def fetch_listing_documents(http: HttpClient, market: Market) -> tuple[dict[str, str], tuple[SourceDocument, ...]]:
    """Raw official listing files for ``market`` (NSE: equity + ETF list; US: Nasdaq Trader directories)."""
    wanted = ((("EQUITY_L.csv", NSE_EQUITY_LIST_URL), ("eq_etfseclist.csv", NSE_ETF_LIST_URL))
              if market is Market.IN else
              (("nasdaqlisted.txt", NASDAQ_LISTED_URL), ("otherlisted.txt", OTHER_LISTED_URL)))
    texts: dict[str, str] = {}
    docs: list[SourceDocument] = []
    for name, url in wanted:
        texts[name], doc = _fetch_document(http, name, url)
        docs.append(doc)
    return texts, tuple(docs)


def _fetch_document(http: HttpClient, name: str, url: str) -> tuple[str, SourceDocument]:
    response = http.get(url)
    text = response.text
    head = text[:200].lstrip().lower()
    if not text.strip():
        raise SchemaError(f"Empty response from {url}.")
    if head.startswith("<") or "<html" in head:
        raise SchemaError(f"HTML (non-data) response from {url}; nothing inferred from it.")
    return text, SourceDocument(name, url, response.sha256, response.fetched_at)


def fetch_nse_universe(http: HttpClient, *, include_industry: bool = True) -> Universe:
    """Download official NSE lists and build the common-equity universe.

    The Nifty 500 industry file is optional: if it cannot be fetched or parsed,
    ``counts["industry_unavailable"]`` is 1 and members have ``industry=None``.
    """
    equity_text, equity_doc = _fetch_document(http, "EQUITY_L.csv", NSE_EQUITY_LIST_URL)
    etf_text, etf_doc = _fetch_document(http, "eq_etfseclist.csv", NSE_ETF_LIST_URL)
    sources = [equity_doc, etf_doc]
    industry_text, industry_unavailable = "", 0
    if include_industry:
        try:
            industry_text, industry_doc = _fetch_document(http, "ind_nifty500list.csv", NSE_NIFTY500_URL)
            _industry_map(industry_text)
        except DataError:
            industry_text, industry_unavailable = "", 1
        else:
            sources.append(industry_doc)
    built = build_nse_universe(equity_text, etf_text, industry_text)
    counts = {**built.counts, "industry_unavailable": industry_unavailable}
    return Universe(Market.IN, built.members, counts, tuple(sources))


def fetch_nse_etf_universe(http: HttpClient) -> Universe:
    """Download the official NSE ETF list and build the ETF universe."""
    text, doc = _fetch_document(http, "eq_etfseclist.csv", NSE_ETF_LIST_URL)
    built = build_nse_etf_universe(text)
    return Universe(Market.IN, built.members, built.counts, (doc,))


def fetch_us_universe(http: HttpClient) -> Universe:
    """Download Nasdaq Trader symbol directories and build the US universe."""
    nasdaq_text, nasdaq_doc = _fetch_document(http, "nasdaqlisted.txt", NASDAQ_LISTED_URL)
    other_text, other_doc = _fetch_document(http, "otherlisted.txt", OTHER_LISTED_URL)
    built = build_us_universe(nasdaq_text, other_text)
    return Universe(Market.US, built.members, built.counts, (nasdaq_doc, other_doc))


# --------------------------------------------------------------------------- liquidity


def _fmt(value: float) -> str:
    return f"{value:.3g}".replace("e+0", "e").replace("e+", "e")


def _screen(price: float, value: float, min_price: float, min_value: float, label: str) -> str | None:
    reasons = []
    if not price >= min_price:
        reasons.append(f"price {price:.2f} < {min_price:g}")
    if not value >= min_value:
        reasons.append(f"{label} traded value {_fmt(value)} < {_fmt(min_value)}")
    return "; ".join(reasons) or None


def liquidity_filter(members: Sequence[UniverseMember], bars: Mapping[str, pd.DataFrame], *,
                     min_price: float, min_median_traded_value: float, window: int = 20,
                     require_full_window: bool = True,
                     statistic: Literal["median", "mean"] = "median") -> LiquidityResult:
    """Screen members on last raw close and traded value (close * volume) of the last ``window`` bars.

    ``statistic="median"`` (default) is robust to single block trades;
    ``statistic="mean"`` reproduces the US research scan's 20-day *average*
    dollar volume. ``min_median_traded_value`` is the threshold for whichever
    statistic is chosen.
    """
    if window < 1:
        raise ValueError("window must be >= 1")
    if statistic not in ("median", "mean"):
        raise ValueError(f"Unknown statistic {statistic!r}")
    passed: list[UniverseMember] = []
    rejected: dict[str, str] = {}
    metrics: dict[str, dict[str, float]] = {}
    for member in members:
        frame = bars.get(member.symbol)
        if frame is None or frame.empty:
            rejected[member.symbol] = "no bars"
            continue
        missing = {"close", "volume"} - set(frame.columns)
        if missing:
            raise SchemaError(f"Bars for {member.symbol} lack columns {sorted(missing)}.")
        tail = frame.iloc[-window:]
        close = tail["close"].astype(float)
        traded = close * tail["volume"].astype(float)
        sessions = len(tail)
        if sessions < window and require_full_window:
            rejected[member.symbol] = f"insufficient history {sessions}/{window} sessions"
            metrics[member.symbol] = {"sessions": float(sessions)}
            continue
        if not traded.notna().all() or not all(map(math.isfinite, traded)):
            rejected[member.symbol] = "non-finite close/volume in window"
            metrics[member.symbol] = {"sessions": float(sessions)}
            continue
        last_close = float(close.iloc[-1])
        median, mean = float(traded.median()), float(traded.mean())
        metrics[member.symbol] = {"last_close": last_close, "median_traded_value": median,
                                  "mean_traded_value": mean, "sessions": float(sessions)}
        value = median if statistic == "median" else mean
        reason = _screen(last_close, value, min_price, min_median_traded_value, statistic)
        if reason:
            rejected[member.symbol] = reason
        else:
            passed.append(member)
    return LiquidityResult(tuple(passed), rejected, metrics)


def nse_session_liquidity_filter(members: Sequence[UniverseMember], sessions: Mapping[date, pd.DataFrame], *,
                                 min_price: float = IN_DEFAULT_MIN_PRICE,
                                 min_median_traded_value: float = IN_DEFAULT_MIN_TRADED_VALUE,
                                 window: int = 20) -> LiquidityResult:
    """Research-faithful NSE screen over the latest ``window`` official bhavcopy sessions.

    Each frame is indexed by symbol with ``series, close, volume, traded_value``
    (INR). Only EQ/BE rows count. A member must appear in every session of the
    window; the price test uses the latest session's close. Fewer than
    ``window`` sessions raises ``DataUnavailableError`` (no partial screen is claimed).
    """
    if window < 1:
        raise ValueError("window must be >= 1")
    if len(sessions) < window:
        raise DataUnavailableError(
            f"Only {len(sessions)} official sessions; a {window}-session liquidity screen cannot be claimed.")
    chosen = sorted(sessions)[-window:]
    tables: list[pd.DataFrame] = []
    for day in chosen:
        frame = sessions[day]
        missing = _SESSION_COLUMNS - set(frame.columns)
        if missing:
            raise SchemaError(f"Session {day} lacks columns {sorted(missing)}.")
        eligible = frame[frame["series"].astype(str).str.strip().isin(NSE_SERIES)]
        if eligible.index.has_duplicates:
            raise SchemaError(f"Duplicate EQ/BE symbols in session {day}.")
        tables.append(eligible)

    passed: list[UniverseMember] = []
    rejected: dict[str, str] = {}
    metrics: dict[str, dict[str, float]] = {}
    for member in members:
        present = [table.loc[member.symbol] for table in tables if member.symbol in table.index]
        if len(present) < window:
            rejected[member.symbol] = f"missing {window - len(present)}/{window} sessions"
            metrics[member.symbol] = {"sessions": float(len(present))}
            continue
        values = [float(row["traded_value"]) for row in present]
        last_close = float(present[-1]["close"])
        if not all(map(math.isfinite, [*values, last_close])):
            rejected[member.symbol] = "non-finite close/traded value in window"
            metrics[member.symbol] = {"sessions": float(len(present))}
            continue
        median = float(pd.Series(values).median())
        metrics[member.symbol] = {"last_close": last_close, "median_traded_value": median,
                                  "mean_traded_value": float(sum(values) / len(values)),
                                  "sessions": float(len(present))}
        reason = _screen(last_close, median, min_price, min_median_traded_value, "median")
        if reason:
            rejected[member.symbol] = reason
        else:
            passed.append(member)
    return LiquidityResult(tuple(passed), rejected, metrics)
