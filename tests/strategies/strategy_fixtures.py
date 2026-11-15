"""Deterministic synthetic market fixtures and a fake MarketDataProvider (self-contained; no research imports).

Parity against the frozen research runners lives in the separate research repository (``tests/parity``),
which keeps the research-adapter version of this module.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from trading_system.core.models import Instrument, Market
from trading_system.data.errors import DataQualityError, DataUnavailableError
from trading_system.data.quality import CheckResult, QualityReport, Severity
from trading_system.strategies.instruments import (
    INDIA_ETF_RISK,
    US_ETF_SYMBOLS,
    india_instrument,
    us_instrument,
)

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")
START = date(2024, 9, 2)
END = date(2026, 12, 31)

IN_HOLIDAYS = {
    date(2024, 10, 2): "Gandhi Jayanti", date(2024, 11, 15): "Gurunanak", date(2024, 12, 25): "Christmas",
    date(2025, 2, 26): "Mahashivratri", date(2025, 3, 14): "Holi", date(2025, 3, 31): "Id",
    date(2025, 4, 10): "Mahavir", date(2025, 4, 14): "Ambedkar", date(2025, 4, 18): "Good Friday",
    date(2025, 5, 1): "Maharashtra Day", date(2025, 8, 15): "Independence", date(2025, 8, 27): "Ganesh",
    date(2025, 10, 2): "Gandhi Jayanti", date(2025, 10, 22): "Balipratipada", date(2025, 11, 5): "Gurunanak",
    date(2025, 12, 25): "Christmas", date(2026, 1, 26): "Republic Day", date(2026, 3, 3): "Holi",
    date(2026, 3, 26): "Ram Navami", date(2026, 3, 31): "Mahavir", date(2026, 4, 3): "Good Friday",
    date(2026, 4, 14): "Ambedkar", date(2026, 5, 1): "Maharashtra Day", date(2026, 5, 28): "Bakri Id",
    date(2026, 6, 26): "Muharram", date(2026, 9, 14): "Ganesh", date(2026, 10, 2): "Gandhi Jayanti",
    date(2026, 10, 20): "Dussehra", date(2026, 11, 10): "Diwali", date(2026, 11, 24): "Gurunanak",
    date(2026, 12, 25): "Christmas",
}
US_HOLIDAYS = [
    "2024-09-02", "2024-11-28", "2024-12-25", "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17",
    "2025-04-18", "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03",
    "2026-09-07", "2026-11-26", "2026-12-25",
]
US_CALENDAR = {"years": [2024, 2025, 2026], "holidays": dict.fromkeys(US_HOLIDAYS, "holiday"), "early_closes": {}}

IN_SPECIAL = {  # symbol -> special behaviour
    "INS003": "dq_fail", "INS007": "jump_up", "INS011": "split", "INS015": "gap", "INS019": "short",
    "INS023": "low_price", "INS027": "wild", "INS031": "stale",
}
US_SPECIAL = {
    "USS003": "dq_fail", "USS007": "jump_up", "USS011": "split", "USS015": "gap", "USS019": "short",
    "USS023": "low_price", "USS027": "wild", "USS031": "stale", "USS035": "flat",
}
GAP_DAY = date(2026, 4, 15)
SHORT_START = date(2026, 1, 5)
STALE_END = date(2026, 5, 20)


# --------------------------------------------------------------------------- calendars
IN_SPECIAL_SESSIONS = {date(2026, 11, 8)}  # Sunday Muhurat session (NSE circular CMTR76941)


def _days() -> Iterable[date]:
    return (START + timedelta(days=offset) for offset in range((END - START).days + 1))


def india_sessions() -> list[date]:
    return [day for day in _days()
            if day in IN_SPECIAL_SESSIONS or (day.weekday() < 5 and day not in IN_HOLIDAYS)]


def us_sessions() -> list[date]:
    return [day for day in _days() if day.weekday() < 5 and str(day) not in US_CALENDAR["holidays"]]


# --------------------------------------------------------------------------- fake provider
class FakeMarketData:
    """In-memory ``MarketDataProvider``: calendar = fixture sessions; bars sliced to the requested span."""

    def __init__(self, market: Market, sessions: Sequence[date], frames: dict[str, pd.DataFrame],
                 failures: dict[str, Exception] | None = None) -> None:
        self.market = market
        self.sessions = list(sessions)
        self.frames = frames
        self.failures = dict(failures or {})
        self.requests: list[tuple[str, date, date]] = []

    def get_daily_bars(self, instrument: Instrument, start: date, end: date) -> pd.DataFrame:
        assert instrument.market is self.market
        self.requests.append((instrument.symbol, start, end))
        if instrument.symbol in self.failures:
            raise self.failures[instrument.symbol]
        frame = self.frames.get(instrument.symbol)
        if frame is None:
            raise DataUnavailableError(f"no bars for {instrument.symbol}")
        index = frame.index
        return frame.loc[(index >= pd.Timestamp(start)) & (index <= pd.Timestamp(end))].copy()

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        assert market is self.market
        return [day for day in self.sessions if start <= day <= end]

    def is_session_complete(self, market: Market, d: date) -> bool:
        return True

    def max_requested_end(self) -> date:
        return max(end for _, _, end in self.requests)


def holdings_of(symbols: Iterable[str]) -> Callable[[], frozenset[str]]:
    """A strategy ``holdings`` callback that always reports ``symbols``."""
    frozen = frozenset(symbols)
    return lambda: frozen


def quality_error(symbol: str, market: Market) -> DataQualityError:
    now = datetime(2026, 11, 7, tzinfo=UTC)
    report = QualityReport(market=market.value, symbol=symbol, source="fake", generated_at=now, as_of=now,
                           first_date=None, last_date=None, bars=0,
                           checks=(CheckResult("unexplained_jumps", Severity.FAIL, "synthetic failure"),))
    return DataQualityError(report)


# --------------------------------------------------------------------------- synthetic bars
def _frame(index: pd.DatetimeIndex, close: np.ndarray, adj: np.ndarray, volume: np.ndarray,
           rng: np.random.Generator) -> pd.DataFrame:
    opening = close * np.exp(rng.normal(0, 0.004, len(close)))
    frame = pd.DataFrame({
        "open": opening, "high": np.maximum(opening, close) * 1.004, "low": np.minimum(opening, close) * 0.996,
        "close": close, "adj_close": adj, "volume": volume,
    }, index=index)
    frame.index.name = "date"
    return frame


def walk(rng: np.random.Generator, sessions: int, start_price: float, drift: float, vol: float) -> np.ndarray:
    returns = rng.normal(drift / 252, vol / math.sqrt(252), sessions)
    return start_price * np.exp(np.cumsum(returns))


@dataclass
class Fixture:
    market: Market
    sessions: list[date]
    frames: dict[str, pd.DataFrame]
    stocks: list[Instrument]
    etfs: list[Instrument]
    failures: dict[str, Exception] = field(default_factory=dict)

    def provider(self, failures: dict[str, Exception] | None = None) -> FakeMarketData:
        merged = {**self.failures, **(failures or {})}
        return FakeMarketData(self.market, self.sessions, self.frames, merged)

    def universe(self, symbols: Iterable[str] | None = None) -> Callable[[date], list[Instrument]]:
        wanted = None if symbols is None else set(symbols)
        chosen = [item for item in self.stocks if wanted is None or item.symbol in wanted]
        return lambda _day: list(chosen)

    @property
    def stock_symbols(self) -> list[str]:
        return [item.symbol for item in self.stocks]


def _stock_frames(rng: np.random.Generator, sessions: list[date], symbols: list[str], special: dict[str, str], *,
                  price_median: float, value_median: float, low_price: float) -> dict[str, pd.DataFrame]:
    index = pd.DatetimeIndex([pd.Timestamp(day) for day in sessions], name="date")
    count = len(sessions)
    frames = {}
    for symbol in symbols:
        kind = special.get(symbol, "")
        drift = rng.uniform(-0.3, 0.6)
        vol = rng.uniform(0.18, 0.55)
        start = price_median * math.exp(rng.normal(0, 0.9))
        if kind == "dq_fail":
            drift, vol = 1.4, 0.2
        elif kind == "jump_up":
            drift, vol = 0.8, 0.2
        elif kind == "low_price":
            start, drift, vol = low_price, 0.0, 0.2
        elif kind == "wild":
            vol, drift = 1.4, 1.0
        close = walk(rng, count, start, drift, vol)
        dividend = rng.uniform(0.0, 0.03)
        ex_date = int(rng.integers(count // 4, count))
        factor = np.where(np.arange(count) < ex_date, 1 - dividend, 1.0)
        adj = close * factor
        value = value_median * math.exp(rng.normal(0, 1.4))
        if kind == "dq_fail":
            value = value_median * 5
        volume = np.round(value / close * np.exp(rng.normal(0, 0.3, count)))
        if kind == "jump_up":
            bump = np.where(np.arange(count) >= count - 200, 1.6, 1.0)
            close, adj = close * bump, adj * bump
        if kind == "split":
            after = np.arange(count) >= count - 260
            close = np.where(after, close / 3, close)
            volume = np.where(after, volume * 3, volume)
            adj = adj / 3
        if kind == "flat":
            close = np.where(np.arange(count) >= count - 300, close[count - 300], close)
            adj = close.copy()
        frame = _frame(index, close, adj, volume, rng)
        if kind == "gap":
            frame = frame.drop(pd.Timestamp(GAP_DAY))
        elif kind == "short":
            frame = frame.loc[pd.Timestamp(SHORT_START):]
        elif kind == "stale":
            frame = frame.loc[:pd.Timestamp(STALE_END)]
        frames[symbol] = frame
    return frames


def _etf_frames(rng: np.random.Generator, sessions: list[date], params: dict[str, tuple[float, float, float]],
                starts: dict[str, date] | None = None) -> dict[str, pd.DataFrame]:
    index = pd.DatetimeIndex([pd.Timestamp(day) for day in sessions], name="date")
    frames = {}
    for symbol, (drift, vol, value) in params.items():
        close = walk(rng, len(sessions), 100 * math.exp(rng.normal(0, 0.5)), drift, vol)
        adj = close * np.where(np.arange(len(sessions)) < len(sessions) // 2, 0.99, 1.0)
        volume = np.round(value / close * np.exp(rng.normal(0, 0.2, len(sessions))))
        frame = _frame(index, close, adj, volume, rng)
        if starts and symbol in starts:
            frame = frame.loc[pd.Timestamp(starts[symbol]):]
        frames[symbol] = frame
    return frames


def india_fixture(*, stocks: int = 230, seed: int = 7, defensive_drift: float = 0.065,
                  defensive_value: float = 5e8) -> Fixture:
    sessions = india_sessions()
    rng = np.random.default_rng(seed)
    symbols = [f"INS{number:03d}" for number in range(stocks)]
    frames = _stock_frames(rng, sessions, symbols, IN_SPECIAL, price_median=400.0, value_median=2e8,
                           low_price=15.0)
    drifts = dict(zip(INDIA_ETF_RISK, (0.12, 0.2, 0.25, -0.05, 0.35, 0.1, 0.3, 0.4), strict=True))
    params = {symbol: (drift, 0.16, 2e6 if symbol == "PHARMABEES" else 5e8) for symbol, drift in drifts.items()}
    params["LIQUIDBEES"] = (defensive_drift, 0.005, defensive_value)
    frames.update(_etf_frames(np.random.default_rng(seed + 1), sessions, params))
    return Fixture(Market.IN, sessions, frames, [india_instrument(symbol) for symbol in symbols],
                   [india_instrument(symbol) for symbol in params],
                   {"INS003": quality_error("INS003", Market.IN)})


def us_fixture(*, stocks: int = 530, seed: int = 11, defensive_drift: float = 0.045,
               defensive_start: date | None = None) -> Fixture:
    sessions = us_sessions()
    rng = np.random.default_rng(seed)
    symbols = [f"USS{number:03d}" for number in range(stocks)]
    frames = _stock_frames(rng, sessions, symbols, US_SPECIAL, price_median=60.0, value_median=5e7,
                           low_price=3.0)
    etf_rng = np.random.default_rng(seed + 1)
    params = {symbol: (float(etf_rng.uniform(-0.1, 0.4)), 0.18, 1e9) for symbol in US_ETF_SYMBOLS}
    params["BIL"] = (defensive_drift, 0.005, 2e8)
    starts = {"BIL": defensive_start} if defensive_start else None
    frames.update(_etf_frames(np.random.default_rng(seed + 2), sessions, params, starts))
    return Fixture(Market.US, sessions, frames, [us_instrument(symbol) for symbol in symbols],
                   [us_instrument(symbol) for symbol in US_ETF_SYMBOLS],
                   {"USS003": quality_error("USS003", Market.US)})


def as_floats(targets: Iterable) -> dict[str, float]:
    return {target.instrument.symbol: float(target.weight) for target in targets}
