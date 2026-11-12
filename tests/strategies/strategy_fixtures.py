"""Deterministic synthetic market fixtures, a fake MarketDataProvider and research-runner adapters.

Research modules live in ``honest-test/`` (hyphenated, not a package).  They are imported read-only with
bytecode writing disabled so nothing is written into the frozen research directory.
"""

from __future__ import annotations

import importlib
import math
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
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

ROOT = Path(__file__).resolve().parents[2]
HONEST = ROOT / "honest-test"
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


# --------------------------------------------------------------------------- research import
_research: SimpleNamespace | None = None


def research() -> SimpleNamespace:
    """Import the frozen research modules without writing bytecode into ``honest-test``."""
    global _research
    if _research is None:
        if str(HONEST) not in sys.path:
            sys.path.append(str(HONEST))
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            modules: dict[str, ModuleType] = {
                name: importlib.import_module(name)
                for name in ("india_momentum", "momentum_improvements", "momentum_portfolio",
                             "india_forward_paper", "us_forward_paper")
            }
        finally:
            sys.dont_write_bytecode = previous
        _research = SimpleNamespace(
            india=modules["india_momentum"], improvements=modules["momentum_improvements"],
            portfolio=modules["momentum_portfolio"], india_forward=modules["india_forward_paper"],
            us_forward=modules["us_forward_paper"],
        )
    return _research


# --------------------------------------------------------------------------- calendars
def india_sessions() -> list[date]:
    forward = research().india_forward
    days = (START + timedelta(days=offset) for offset in range((END - START).days + 1))
    return [day for day in days if forward.session_hours(day, IN_HOLIDAYS)]


def us_sessions() -> list[date]:
    forward = research().us_forward
    days = (START + timedelta(days=offset) for offset in range((END - START).days + 1))
    return [day for day in days if forward.hours(day, US_CALENDAR)]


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

    def research_histories(self, exclude: Iterable[str] = ()) -> dict[str, pd.DataFrame]:
        """Research-style frames (Open, Close, AdjustedClose, Volume) for every symbol with data."""
        skip = set(exclude)
        return {
            symbol: pd.DataFrame({"Open": frame["open"], "Close": frame["close"],
                                  "AdjustedClose": frame["adj_close"], "Volume": frame["volume"]})
            for symbol, frame in self.frames.items() if symbol not in skip
        }

    def month_ends(self, after: int = 260) -> list[date]:
        """Month-end sessions with enough history, ending before the fixture's final month."""
        positions = research().portfolio.monthly_signal_dates(pd.DatetimeIndex(self.sessions))
        return [self.sessions[position] for position in positions if position >= after][:-2]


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


# --------------------------------------------------------------------------- research runners
def research_india_pending(fixture: Fixture, signal: date, *, stock_symbols: Sequence[str],
                           momentum_units: Iterable[str] = (), etf_units: Iterable[str] = (),
                           initial: bool = False, exclude: Iterable[str] = (),
                           capture: dict | None = None) -> tuple[dict, list[str]]:
    """Call ``india_forward_paper.make_pending`` with a bundle assembled exactly like ``data_bundle``."""
    r = research()
    histories = fixture.research_histories(exclude)
    when = pd.Timestamp(signal)
    calendar = histories["NIFTYBEES"].dropna(subset=["Open", "Close"]).index
    calendar = calendar[calendar <= when]
    calendar = calendar[~calendar.isin([pd.Timestamp(day) for day in IN_HOLIDAYS
                                        if str(day) not in r.india_forward.SPECIAL])]
    adjusted = pd.DataFrame({symbol: frame.AdjustedClose.reindex(calendar) for symbol, frame in histories.items()})
    raw = pd.DataFrame({symbol: frame.Close.reindex(calendar) for symbol, frame in histories.items()})
    volume = pd.DataFrame({symbol: frame.Volume.reindex(calendar) for symbol, frame in histories.items()})
    bundle = {"date": str(signal), "histories": histories, "features": r.india.features(adjusted, raw, volume),
              "stock_symbols": list(stock_symbols)}
    if capture is not None:
        capture.update(bundle)
    state = {"accounts": {
        "stock_momentum": {"units": dict.fromkeys(momentum_units, 1.0)},
        "etf_dual_momentum": {"units": dict.fromkeys(etf_units, 1.0)},
        "NIFTYBEES_buy_hold": {"units": {}},
    }}
    now = datetime.combine(signal, time(19, 0), IST)
    return r.india_forward.make_pending(state, bundle, now, IN_HOLIDAYS, initial=initial)


def research_us_pending(fixture: Fixture, signal: date, *, core_units: Iterable[str] = (),
                        etf_units: Iterable[str] = (), initial: bool = False,
                        exclude: Iterable[str] = (), capture: dict | None = None) -> tuple[dict, list[str]]:
    """Call ``us_forward_paper.pending_targets`` with data assembled exactly like ``us_forward_paper.bundle``."""
    r = research()
    cutoff = pd.Timestamp(signal)
    skip = set(exclude)
    stock_set = set(fixture.stock_symbols)
    raw = {symbol: frame.loc[:cutoff] for symbol, frame in fixture.frames.items()
           if symbol in stock_set and symbol not in skip and cutoff in frame.index}
    prices = pd.DataFrame({symbol: frame.close for symbol, frame in raw.items()})
    volumes = pd.DataFrame({symbol: frame.volume for symbol, frame in raw.items()})
    adv = (prices * volumes).rolling(63, min_periods=63).mean()
    selected = list(adv.loc[cutoff].loc[prices.loc[cutoff].ge(10) & adv.loc[cutoff].notna()]
                    .sort_values(ascending=False, kind="stable").head(500).index)
    core_units = list(core_units)
    needed = sorted(set(r.us_forward.ETF_SYMBOLS) | set(core_units) | set(etf_units) | set(selected))
    every = fixture.research_histories()
    histories = {symbol: every[symbol].loc[:cutoff] for symbol in needed}
    calendar = histories["SPY"].index
    adjusted = pd.DataFrame({symbol: histories[symbol].AdjustedClose.reindex(calendar) for symbol in selected})
    raw_prices = prices.reindex(index=calendar, columns=selected)
    raw_volumes = volumes.reindex(index=calendar, columns=selected)
    flags = pd.DataFrame(False, index=calendar, columns=selected)
    refreshed = pd.DataFrame({symbol: histories[symbol].Close.reindex(calendar) for symbol in selected})
    returns = refreshed.pct_change(fill_method=None)
    flags |= returns.gt(.5) | returns.lt(-.6)
    data = {"date": str(signal), "histories": histories,
            "stock_features": r.improvements.stock_features(adjusted, raw_prices, raw_volumes, flags)}
    if capture is not None:
        capture.update(data)
    state = {"accounts": {
        "etf_dual_momentum": {"units": dict.fromkeys(etf_units, 1.0)},
        "core80_satellite20": {"units": dict.fromkeys([*core_units, "SPY"], 1.0)},
        "SPY_buy_hold": {"units": {}},
    }}
    now = datetime.combine(signal, time(18, 0), NY)
    return r.us_forward.pending_targets(state, data, now, US_CALENDAR, initial=initial)


def as_floats(targets: Iterable) -> dict[str, float]:
    return {target.instrument.symbol: float(target.weight) for target in targets}


def assert_weights_equal(actual: dict[str, float], expected: dict[str, float], tolerance: float = 1e-9) -> None:
    assert set(actual) == set(expected), (sorted(set(actual) - set(expected)), sorted(set(expected) - set(actual)))
    for symbol, weight in expected.items():
        assert abs(actual[symbol] - weight) <= tolerance, (symbol, actual[symbol], weight)


def check_special_exclusions(fixture: Fixture, special: dict[str, str], rankings: dict[date, list[str]]) -> None:
    """Every injected data defect keeps its symbol out of the momentum ranking while it should."""
    count = len(fixture.sessions)
    jump_day, split_day = fixture.sessions[count - 200], fixture.sessions[count - 260]
    by_kind = {kind: symbol for symbol, kind in special.items()}
    seen_before_jump = False
    for signal, ranking in rankings.items():
        ranked = set(ranking)
        for kind in ("short", "low_price", "wild", "dq_fail"):
            if kind in by_kind:
                assert by_kind[kind] not in ranked, (signal, kind)
        if "flat" in by_kind and signal >= fixture.sessions[count - 300 + 63]:
            assert by_kind["flat"] not in ranked, signal
        if signal >= jump_day:
            assert by_kind["jump_up"] not in ranked, signal
        else:
            seen_before_jump |= by_kind["jump_up"] in ranked
        if signal >= split_day:
            assert by_kind["split"] not in ranked, signal
        if signal >= GAP_DAY:
            assert by_kind["gap"] not in ranked, signal
        if signal > STALE_END:
            assert by_kind["stale"] not in ranked, signal
    assert seen_before_jump  # the jump filter, not a generic defect, removes it later
