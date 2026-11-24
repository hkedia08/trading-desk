"""Name-based factory for the production strategy ports."""

from __future__ import annotations

from typing import Any

from trading_system.core.models import Market

from .base import BaseStrategy
from .etf import BuyAndHoldStrategy, IndiaEtfDualMomentumStrategy, USEtfDualMomentumStrategy
from .instruments import INDIA_BENCHMARK, US_BENCHMARK, india_instrument, us_instrument
from .momentum import (
    IndiaLowVolStrategy,
    IndiaMomentumStrategy,
    IndiaMomentumV1Strategy,
    USCoreSatelliteStrategy,
)

STRATEGY_MARKETS: dict[str, Market] = {
    "in_momentum": Market.IN,
    "in_momentum_v1": Market.IN,
    "in_low_vol": Market.IN,
    "in_etf_dual_momentum": Market.IN,
    "in_buy_hold": Market.IN,
    "us_etf_dual_momentum": Market.US,
    "us_core_satellite": Market.US,
    "us_buy_hold": Market.US,
}
STRATEGY_NAMES: tuple[str, ...] = tuple(STRATEGY_MARKETS)

_ALLOWED_DEPS: dict[str, frozenset[str]] = {
    "in_momentum": frozenset({"universe_provider", "holdings_provider", "config", "strategy_id",
                              "instrument_factory", "regime_instrument", "defensive_instrument"}),
    "in_momentum_v1": frozenset({"universe_provider", "holdings_provider", "config", "strategy_id",
                                 "instrument_factory", "regime_instrument", "defensive_instrument"}),
    "in_low_vol": frozenset({"universe_provider", "holdings_provider", "config", "strategy_id",
                             "instrument_factory"}),
    "us_core_satellite": frozenset({"universe_provider", "holdings_provider", "config", "strategy_id",
                                    "instrument_factory", "core_instrument"}),
    "in_etf_dual_momentum": frozenset({"holdings_provider", "config", "strategy_id", "risk_instruments",
                                       "defensive_instrument"}),
    "us_etf_dual_momentum": frozenset({"holdings_provider", "config", "strategy_id", "risk_instruments",
                                       "defensive_instrument"}),
    "in_buy_hold": frozenset({"holdings_provider", "strategy_id", "instrument", "rebalance",
                              "lookback_calendar_days"}),
    "us_buy_hold": frozenset({"holdings_provider", "strategy_id", "instrument", "rebalance",
                              "lookback_calendar_days"}),
}


def build_strategy(name: str, market: Market | str | None = None, **deps: Any) -> BaseStrategy:
    """Build a strategy by registry name; ``strategy_id`` defaults to ``name``.

    ``market`` (optional) must match the name's market.  Stock strategies require ``universe_provider``; all
    accept ``holdings_provider`` and (except buy-and-hold) a ``config`` dataclass.  Unknown deps raise
    ``TypeError``.
    """
    if name not in STRATEGY_MARKETS:
        raise ValueError(f"Unknown strategy {name!r}; expected one of {', '.join(STRATEGY_NAMES)}.")
    expected = STRATEGY_MARKETS[name]
    if market is not None and Market(market) is not expected:
        raise ValueError(f"Strategy {name!r} trades {expected.value}, not {Market(market).value}.")
    unknown = set(deps) - _ALLOWED_DEPS[name]
    if unknown:
        raise TypeError(f"Unexpected dependencies for {name!r}: {sorted(unknown)}.")
    deps.setdefault("strategy_id", name)
    if name in ("in_momentum", "in_momentum_v1", "in_low_vol", "us_core_satellite"):
        universe_provider = deps.pop("universe_provider", None)
        if universe_provider is None:
            raise ValueError(f"Strategy {name!r} requires a universe_provider.")
        if name == "in_momentum":
            return IndiaMomentumStrategy(universe_provider, **deps)
        if name == "in_momentum_v1":
            return IndiaMomentumV1Strategy(universe_provider, **deps)
        if name == "in_low_vol":
            return IndiaLowVolStrategy(universe_provider, **deps)
        return USCoreSatelliteStrategy(universe_provider, **deps)
    if name == "in_etf_dual_momentum":
        return IndiaEtfDualMomentumStrategy(**deps)
    if name == "us_etf_dual_momentum":
        return USEtfDualMomentumStrategy(**deps)
    default = india_instrument(INDIA_BENCHMARK) if expected is Market.IN else us_instrument(US_BENCHMARK)
    instrument = deps.pop("instrument", None) or default
    if instrument.market is not expected:
        raise ValueError(f"Buy-and-hold instrument {instrument.symbol} must be a {expected.value} instrument.")
    return BuyAndHoldStrategy(instrument, **deps)
