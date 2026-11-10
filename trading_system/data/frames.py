"""The daily-bar frame contract shared by every provider.

A bar frame has a tz-naive, normalized, strictly increasing ``DatetimeIndex``
named ``date`` (the exchange-local session date) and float columns
``open, high, low, close, adj_close, volume``. Provenance travels in
``frame.attrs["provenance"]``; pandas does not reliably propagate ``attrs``
through every operation, so consumers should read it right after the call.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd

from .errors import SchemaError

BAR_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "adj_close", "volume")
PRICE_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "adj_close")

# How ``adj_close`` was produced; consumers must not mix bases silently.
BASIS_TOTAL_RETURN = "provider_split_dividend_adjusted"   # Yahoo adjclose
BASIS_UNADJUSTED = "unadjusted"                           # NSE bhavcopy (adj_close == close)
BASIS_PROVIDER_ADJUSTED = "provider_adjusted_unverified"  # Stooq (adj_close == close)
# Official exchange prices back-adjusted here with corporate actions verified against those prices:
# open/high/low/close split-adjusted (the Yahoo "Close" convention), adj_close split- and dividend-adjusted.
BASIS_OFFICIAL_ADJUSTED = "official_split_dividend_adjusted"
# Split- and dividend-adjusted by a provider that publishes no per-event feed (Alpaca bars).
BASIS_TOTAL_RETURN_NO_EVENTS = "provider_split_dividend_adjusted_no_events"


@dataclass(frozen=True)
class Provenance:
    source: str
    fetched_at: datetime
    sha256: str
    url: str = ""
    basis: str = BASIS_UNADJUSTED
    notes: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["fetched_at"] = self.fetched_at.isoformat()
        out["notes"] = list(self.notes)
        return out


def empty_bars() -> pd.DataFrame:
    frame = pd.DataFrame({column: pd.Series(dtype="float64") for column in BAR_COLUMNS})
    frame.index = pd.DatetimeIndex([], name="date")
    return frame


def to_timestamp(d: date | datetime | pd.Timestamp | str) -> pd.Timestamp:
    ts = pd.Timestamp(d)
    if ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts.normalize()


def normalize_bars(frame: pd.DataFrame) -> pd.DataFrame:
    """Coerce to the contract: lower-case columns, float dtype, sorted unique normalized index."""
    if not isinstance(frame.index, pd.DatetimeIndex):
        raise SchemaError("Bar frame index must be a DatetimeIndex.")
    renamed = frame.rename(columns={column: str(column).strip().lower() for column in frame.columns})
    missing = [column for column in BAR_COLUMNS if column not in renamed.columns]
    if missing:
        raise SchemaError(f"Bar frame missing columns: {missing}")
    out = renamed.loc[:, list(BAR_COLUMNS)].apply(pd.to_numeric, errors="coerce").astype("float64")
    index = out.index
    if index.tz is not None:
        index = index.tz_localize(None)
    out.index = pd.DatetimeIndex(index.normalize(), name="date")
    out = out.loc[~out.index.duplicated(keep="last")].sort_index()
    out.attrs = dict(frame.attrs)
    return out


def frame_sha256(frame: pd.DataFrame) -> str:
    """Stable content hash over the contract columns (independent of attrs)."""
    canonical = frame.loc[:, list(BAR_COLUMNS)].copy()
    canonical.index = canonical.index.strftime("%Y-%m-%d")
    return hashlib.sha256(canonical.to_csv(float_format="%.10g", lineterminator="\n").encode()).hexdigest()


def slice_dates(frame: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    sliced = frame.loc[(frame.index >= to_timestamp(start)) & (frame.index <= to_timestamp(end))]
    sliced.attrs = dict(frame.attrs)
    return sliced


def attach_provenance(frame: pd.DataFrame, provenance: Provenance, **extra_attrs: Any) -> pd.DataFrame:
    frame.attrs["provenance"] = provenance.to_dict()
    frame.attrs.update(extra_attrs)
    return frame


def keep_sessions(frame: pd.DataFrame, sessions: Iterable[date]) -> tuple[pd.DataFrame, list[str]]:
    """Drop bars dated on non-sessions; returns the kept frame and rejected ISO dates."""
    allowed = pd.DatetimeIndex([pd.Timestamp(d) for d in sessions])
    mask = frame.index.isin(allowed)
    rejected = [str(ts.date()) for ts in frame.index[~mask]]
    kept = frame.loc[mask]
    kept.attrs = dict(frame.attrs)
    return kept, rejected
