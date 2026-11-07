"""Shared provider plumbing: calendar handling, completed-session filtering, provenance."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd

from trading_system.core.models import Instrument, Market

from ..calendars import CalendarMixin, CalendarRegistry, default_calendars
from ..corporate_actions import CorporateAction
from ..errors import DataUnavailableError
from ..frames import (
    Provenance,
    attach_provenance,
    frame_sha256,
    keep_sessions,
    normalize_bars,
    slice_dates,
    to_timestamp,
)


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class FetchResult:
    """Raw provider output before contract enforcement."""

    frame: pd.DataFrame
    url: str
    fetched_at: datetime
    basis: str
    actions: list[CorporateAction] | None = None  # None = source has no corporate-action feed
    notes: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


class BaseProvider(CalendarMixin, ABC):
    """Implements ``MarketDataProvider``; subclasses only implement ``_fetch``.

    Returned frames contain only *completed* official sessions within
    ``[start, end]``: bars dated on non-sessions are rejected (and listed in
    ``attrs["rejected_non_session_dates"]``) and an unfinished current session is
    dropped (``attrs["dropped_unfinished"]``).
    """

    name: str = "base"
    markets: frozenset[Market] = frozenset({Market.IN, Market.US})

    def __init__(self, *, calendars: CalendarRegistry | None = None,
                 now_fn: Callable[[], datetime] = utc_now) -> None:
        self.calendars = calendars if calendars is not None else default_calendars()
        self.now_fn = now_fn

    def supports(self, market: Market) -> bool:
        return market in self.markets

    @abstractmethod
    def _fetch(self, instrument: Instrument, start: date, end: date) -> FetchResult: ...

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        if start > end:
            raise ValueError(f"start {start} is after end {end}.")
        if not self.supports(instrument.market):
            raise DataUnavailableError(f"{self.name} does not serve {instrument.market.value}.")
        calendar = self.calendar(instrument.market)
        now = self.now_fn()
        last_complete = calendar.last_completed_session(now)
        effective_end = min(end, last_complete)
        if effective_end < start:
            raise DataUnavailableError(
                f"No completed {instrument.market.value} session in [{start}, {end}] as of {now.isoformat()}."
            )
        result = self._fetch(instrument, start, effective_end)
        frame = normalize_bars(result.frame)
        dropped_unfinished = [str(ts.date()) for ts in frame.index if ts > to_timestamp(last_complete)]
        frame = frame.loc[frame.index <= to_timestamp(last_complete)]
        frame = slice_dates(frame, start, effective_end)
        sessions = calendar.sessions(frame.index[0].date(), frame.index[-1].date()) if len(frame) else []
        frame, rejected = keep_sessions(frame, sessions)
        if frame.empty:
            raise DataUnavailableError(f"{self.name}: no bars for {instrument.symbol} in [{start}, {effective_end}].")
        provenance = Provenance(
            source=self.name, fetched_at=result.fetched_at, sha256=frame_sha256(frame), url=result.url,
            basis=result.basis, notes=tuple(result.notes), extra=result.extra,
        )
        return attach_provenance(
            frame, provenance,
            symbol=instrument.symbol, market=instrument.market.value,
            corporate_actions=None if result.actions is None else [
                a for a in result.actions if start - timedelta(days=7) <= a.ex_date <= effective_end],
            rejected_non_session_dates=rejected, dropped_unfinished=dropped_unfinished,
        )

    def get_corporate_actions(self, instrument: Instrument, start: date, end: date) -> list[CorporateAction]:
        """Default: no corporate-action feed for this source."""
        return []
