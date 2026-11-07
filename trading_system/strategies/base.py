"""Shared strategy plumbing: rebalance cadence, bar loading, data-failure policy and target construction."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

import pandas as pd

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Instrument, Market, TargetWeight
from trading_system.data.errors import DataError, SchemaError

from .signals import last_day_of_month, month_end_signal, to_decimal_weight

HoldingsProvider = Callable[[], Collection[str]]
"""Returns the symbols currently held in the account the strategy trades (incumbents / initial-build check)."""

UniverseProvider = Callable[[date], Sequence[Instrument]]
"""Returns the candidate stock instruments for a signal date (e.g. an NSE bhavcopy liquidity prefilter)."""

InstrumentFactory = Callable[[str], Instrument]

BAR_FIELDS = ("close", "adj_close", "volume")


class RebalanceSkipped(Exception):
    """The frozen research rules say this rebalance must be skipped (no orders), e.g. defensive ETF ineligible."""


@dataclass(frozen=True)
class RebalancePolicy:
    """When ``rebalance_due`` is true.

    * ``month_end``: ``as_of`` is the last trading session of its calendar month (signal at that close,
      fill at the next session's open).
    * ``initial_build``: none of the strategy's own symbols is currently held (per ``holdings_provider``), so the
      first portfolio is built at the first run regardless of the date (research "freeze" initial targets).
    """

    month_end: bool = True
    initial_build: bool = True


class SleeveStrategy(Protocol):
    """What the ``SleeveAllocator`` (and the integrator) needs beyond the core ``Strategy`` protocol."""

    strategy_id: str
    market: Market
    last_diagnostics: dict[str, Any]

    def rebalance_due(self, as_of: date, data: MarketDataProvider) -> bool: ...

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]: ...

    def target_weights(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]: ...


def _as_date(value: Any) -> date:
    return value if type(value) is date else pd.Timestamp(value).date()


def validate_bars(frame: Any, symbol: str) -> pd.DataFrame:
    """Return ``close/adj_close/volume`` as floats on a normalized tz-naive index, or raise ``SchemaError``."""
    if not isinstance(frame, pd.DataFrame):
        raise SchemaError(f"{symbol}: bars are not a DataFrame")
    missing = [column for column in BAR_FIELDS if column not in frame.columns]
    if missing:
        raise SchemaError(f"{symbol}: bars missing columns {missing}")
    try:
        index = pd.DatetimeIndex(frame.index)
    except (TypeError, ValueError) as exc:
        raise SchemaError(f"{symbol}: bar index is not a date index") from exc
    if index.tz is not None:
        raise SchemaError(f"{symbol}: bar index must be tz-naive exchange-local dates")
    index = index.normalize()
    if index.has_duplicates or not index.is_monotonic_increasing:
        raise SchemaError(f"{symbol}: bar index must be unique and increasing")
    out = frame.loc[:, list(BAR_FIELDS)].astype(float)
    out.index = index
    return out


@dataclass
class PriceWindow:
    """Bars for a set of instruments aligned to the exchange calendar window ending at the signal session."""

    signal_date: date
    sessions: list[date]
    frames: dict[str, pd.DataFrame]
    excluded: dict[str, str] = field(default_factory=dict)

    @property
    def index(self) -> pd.DatetimeIndex:
        """Calendar sessions for which the data source published at least one bar.

        Research used the data's own session index (NIFTYBEES/SPY bars), not the official calendar.
        Official special sessions a source never publishes (e.g. Yahoo has no bar for NSE's Sunday
        2026-02-01 Budget session) would otherwise make every instrument look incomplete over its
        253-session lookback. Sessions with no bar at all are therefore dropped; a session missing for
        only some instruments still counts as missing for them (completeness filter unchanged).
        """
        published: set[pd.Timestamp] = set()
        for frame in self.frames.values():
            published.update(frame.index)
        days = [pd.Timestamp(day) for day in self.sessions]
        if published:
            days = [day for day in days if day in published or day == pd.Timestamp(self.signal_date)]
        return pd.DatetimeIndex(days, name="date")

    @property
    def when(self) -> pd.Timestamp:
        return pd.Timestamp(self.signal_date)

    def matrix(self, column: str, symbols: Sequence[str]) -> pd.DataFrame:
        index = self.index
        return pd.DataFrame({symbol: self.frames[symbol][column].reindex(index) for symbol in symbols},
                            index=index, columns=list(symbols), dtype=float)

    def value_at_signal(self, symbol: str, column: str = "close") -> float:
        frame = self.frames.get(symbol)
        if frame is None or self.when not in frame.index:
            return math.nan
        return float(frame.at[self.when, column])

    def require_anchors(self, symbols: Iterable[str], columns: Sequence[str] = ("close",)) -> None:
        """Research atomic-failure rule: every target/held symbol needs a valid signal-session close."""
        for symbol in sorted(set(symbols)):
            for column in columns:
                value = self.value_at_signal(symbol, column)
                if not math.isfinite(value) or value <= 0:
                    raise ValueError(f"Missing signal-close anchor {symbol} ({column}) at {self.signal_date}; "
                                     "refusing to trade on incomplete data.")


class BaseStrategy:
    """Common cadence/data plumbing. Subclasses implement ``compute_targets`` and ``owned_symbols``."""

    strategy_id: str
    market: Market

    def __init__(self, *, strategy_id: str, market: Market, holdings_provider: HoldingsProvider | None,
                 rebalance: RebalancePolicy, lookback_calendar_days: int, min_sessions: int) -> None:
        if lookback_calendar_days <= 0 or min_sessions <= 0:
            raise ValueError("lookback_calendar_days and min_sessions must be positive.")
        self.strategy_id = strategy_id
        self.market = market
        self.holdings_provider = holdings_provider
        self.rebalance = rebalance
        self.lookback_calendar_days = lookback_calendar_days
        self.min_sessions = min_sessions
        self.last_diagnostics: dict[str, Any] = {}

    # ------------------------------------------------------------------ holdings / cadence
    def held_symbols(self) -> set[str]:
        return set(self.holdings_provider()) if self.holdings_provider is not None else set()

    def owned_symbols(self, held: set[str]) -> set[str]:
        """Held symbols that belong to this strategy (used by the initial-build rule)."""
        raise NotImplementedError

    def needs_initial_build(self) -> bool:
        return not self.owned_symbols(self.held_symbols())

    def due_reason(self, as_of: date, data: MarketDataProvider) -> str | None:
        """``"month_end"``, ``"initial_build"`` or ``None`` (not due). Non-sessions are never due."""
        month_sessions = [_as_date(day) for day in data.trading_calendar(self.market, as_of, last_day_of_month(as_of))]
        if as_of not in month_sessions:
            return None
        if self.rebalance.month_end and month_end_signal(as_of, month_sessions):
            return "month_end"
        if self.rebalance.initial_build and self.needs_initial_build():
            return "initial_build"
        return None

    def rebalance_due(self, as_of: date, data: MarketDataProvider) -> bool:
        return self.due_reason(as_of, data) is not None

    def target_weights(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        """Core ``Strategy`` protocol: full target list when due, ``[]`` (no rebalance today) otherwise."""
        reason = self.due_reason(as_of, data)
        if reason is None:
            self.last_diagnostics = {"strategy_id": self.strategy_id, "as_of": as_of.isoformat(), "due": False}
            return []
        try:
            targets = self.compute_targets(as_of, data)
        except RebalanceSkipped as exc:
            self.last_diagnostics.update({"due": True, "due_reason": reason, "skipped": str(exc)})
            return []
        self.last_diagnostics.update({"due": True, "due_reason": reason})
        return targets

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        """Always compute the full target list for the last session <= ``as_of`` (parity tests / forced runs)."""
        raise NotImplementedError

    # ------------------------------------------------------------------ data
    def window_sessions(self, as_of: date, data: MarketDataProvider) -> tuple[date, list[date]]:
        start = as_of - timedelta(days=self.lookback_calendar_days)
        sessions = sorted({_as_date(day) for day in data.trading_calendar(self.market, start, as_of)})
        sessions = [day for day in sessions if day <= as_of]
        if not sessions:
            raise ValueError(f"{self.strategy_id}: no trading session on or before {as_of}.")
        if len(sessions) < self.min_sessions:
            raise ValueError(f"{self.strategy_id}: only {len(sessions)} sessions in {self.lookback_calendar_days} "
                             f"calendar days; need {self.min_sessions}. Increase lookback_calendar_days.")
        return sessions[-1], sessions

    def load_window(self, data: MarketDataProvider, instruments: Sequence[Instrument], signal: date,
                    sessions: list[date], required: Collection[str]) -> PriceWindow:
        """Fetch bars. Errors on ``required`` symbols propagate (fail closed); others are excluded and recorded."""
        frames: dict[str, pd.DataFrame] = {}
        excluded: dict[str, str] = {}
        for instrument in instruments:
            if instrument.market is not self.market:
                raise ValueError(f"{self.strategy_id}: {instrument.symbol} is {instrument.market.value}, "
                                 f"strategy market is {self.market.value}.")
            try:
                frame = validate_bars(data.get_daily_bars(instrument, sessions[0], signal), instrument.symbol)
            except DataError as exc:
                if instrument.symbol in required:
                    raise
                excluded[instrument.symbol] = f"{type(exc).__name__}: {exc}"
                continue
            frames[instrument.symbol] = frame.loc[frame.index <= pd.Timestamp(signal)]
        return PriceWindow(signal, sessions, frames, excluded)

    def make_target(self, instrument: Instrument, weight: float, signal: date, reason: str) -> TargetWeight:
        return TargetWeight(strategy_id=self.strategy_id, instrument=instrument, weight=to_decimal_weight(weight),
                            as_of=signal, reason=reason)

    def base_diagnostics(self, as_of: date, signal: date, initial: bool) -> dict[str, Any]:
        return {"strategy_id": self.strategy_id, "as_of": as_of.isoformat(), "signal_date": signal.isoformat(),
                "initial_build": initial}


def finite_or_none(value: Any) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None
