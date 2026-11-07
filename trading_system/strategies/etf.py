"""ETF dual momentum (India, US) and buy-and-hold strategies."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

import pandas as pd

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Instrument, Market, TargetWeight

from .base import BaseStrategy, HoldingsProvider, PriceWindow, RebalancePolicy, RebalanceSkipped, finite_or_none
from .instruments import (
    INDIA_DEFENSIVE,
    INDIA_ETF_RISK,
    US_DEFENSIVE,
    US_ETF_RISK,
    india_instrument,
    us_instrument,
)
from .signals import (
    dual_weights,
    india_etf_momentum_values,
    india_features,
    required_sessions,
    us_etf_momentum_values,
)


@dataclass(frozen=True)
class IndiaEtfDualMomentumConfig:
    """Frozen ``india_forward_paper.DESIGNS["etfs"]`` parameters."""

    holdings: int = 3
    min_median_value: float = 10_000_000.0
    short_sessions: int = 20
    momentum_skip: int = 21
    momentum_lookback: int = 252
    lookback: int = 253
    jump_up: float = 0.5
    jump_down: float = -0.6
    lookback_calendar_days: int = 500
    rebalance: RebalancePolicy = field(default_factory=RebalancePolicy)


@dataclass(frozen=True)
class USEtfDualMomentumConfig:
    """Frozen ``us_forward_paper.DESIGNS["etfs"]`` parameters."""

    holdings: int = 3
    momentum_skip: int = 21
    momentum_lookback: int = 252
    lookback: int = 253
    lookback_calendar_days: int = 500
    rebalance: RebalancePolicy = field(default_factory=RebalancePolicy)


class _EtfDualMomentumStrategy(BaseStrategy):
    """Every ETF (risk set + defensive) is required: any data error propagates (no silent replacement)."""

    holdings: int

    def __init__(self, *, strategy_id: str, market: Market, holdings_provider: HoldingsProvider | None,
                 risk_instruments: Sequence[Instrument], defensive_instrument: Instrument, holdings: int,
                 rebalance: RebalancePolicy, lookback_calendar_days: int, min_sessions: int) -> None:
        super().__init__(strategy_id=strategy_id, market=market, holdings_provider=holdings_provider,
                         rebalance=rebalance, lookback_calendar_days=lookback_calendar_days, min_sessions=min_sessions)
        self.risk_instruments = list(risk_instruments)
        self.defensive_instrument = defensive_instrument
        self.instruments = [*self.risk_instruments, defensive_instrument]
        symbols = [instrument.symbol for instrument in self.instruments]
        if len(set(symbols)) != len(symbols):
            raise ValueError("ETF symbols must be unique and exclude the defensive ETF from the risk set.")
        if holdings <= 0:
            raise ValueError("holdings must be positive.")
        self.symbols = symbols
        self.defensive = defensive_instrument.symbol
        self.holdings = holdings

    def owned_symbols(self, held: set[str]) -> set[str]:
        return held & set(self.symbols)

    def momentum_values(self, window: PriceWindow) -> pd.Series:
        raise NotImplementedError

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        signal, sessions = self.window_sessions(as_of, data)
        held = self.held_symbols()
        initial = not self.owned_symbols(held)
        window = self.load_window(data, self.instruments, signal, sessions, required=set(self.symbols))
        values = self.momentum_values(window)
        eligible = [symbol for symbol in self.symbols if math.isfinite(values[symbol])]
        self.last_diagnostics = {
            **self.base_diagnostics(as_of, signal, initial),
            "momentum": {symbol: finite_or_none(values[symbol]) for symbol in self.symbols},
            "eligible": eligible,
            "defensive": self.defensive,
        }
        if not math.isfinite(values[self.defensive]):
            if initial:
                raise ValueError(f"{self.strategy_id}: {self.defensive} eligibility unavailable; "
                                 "initial portfolio cannot be built.")
            raise RebalanceSkipped(f"ETF monthly rebalance skipped: {self.defensive} fails frozen eligibility.")
        weights = dual_weights(values, self.defensive, self.holdings)
        window.require_anchors({*weights, *(held & set(self.symbols))})
        self.last_diagnostics["weights"] = dict(weights)
        hurdle = float(values[self.defensive])
        ranked = values.drop(labels=[self.defensive]).dropna().sort_values(ascending=False, kind="stable")
        ranks = {symbol: position for position, symbol in enumerate(ranked.index, start=1)}
        by_symbol = {instrument.symbol: instrument for instrument in self.instruments}
        targets = []
        for symbol, weight in weights.items():
            if symbol == self.defensive:
                unfilled = round(weight * self.holdings)
                reason = f"defensive {symbol}: {unfilled} of {self.holdings} slots unfilled (hurdle {hurdle:.2%})"
            else:
                reason = (f"dual momentum rank {ranks[symbol]} of {len(ranks)} eligible; "
                          f"{float(values[symbol]):.2%} beats {self.defensive} {hurdle:.2%}")
            targets.append(self.make_target(by_symbol[symbol], weight, signal, reason))
        return targets


class IndiaEtfDualMomentumStrategy(_EtfDualMomentumStrategy):
    """Top-3 of the research NSE risk ETFs beating LIQUIDBEES momentum, 1/3 each; remainder LIQUIDBEES.

    Eligibility (``india_forward_paper.make_pending``): complete 253 adjusted closes, 20-session median traded
    value >= INR 1 crore, no +50%/-60% raw/adjusted daily jump in 253 sessions.  LIQUIDBEES ineligible: the
    rebalance is skipped (``RebalanceSkipped`` -> ``target_weights`` returns ``[]``); on an initial build it raises.
    """

    def __init__(self, holdings_provider: HoldingsProvider | None = None,
                 config: IndiaEtfDualMomentumConfig | None = None, *, strategy_id: str = "in_etf_dual_momentum",
                 risk_instruments: Sequence[Instrument] | None = None,
                 defensive_instrument: Instrument | None = None) -> None:
        self.config = config or IndiaEtfDualMomentumConfig()
        cfg = self.config
        super().__init__(
            strategy_id=strategy_id, market=Market.IN, holdings_provider=holdings_provider,
            risk_instruments=risk_instruments or [india_instrument(symbol) for symbol in INDIA_ETF_RISK],
            defensive_instrument=defensive_instrument or india_instrument(INDIA_DEFENSIVE),
            holdings=cfg.holdings, rebalance=cfg.rebalance, lookback_calendar_days=cfg.lookback_calendar_days,
            min_sessions=required_sessions(momentum_lookback=cfg.momentum_lookback, lookback=cfg.lookback,
                                           vol_sessions=1, adv_sessions=cfg.short_sessions),
        )

    def momentum_values(self, window: PriceWindow) -> pd.Series:
        cfg = self.config
        f = india_features(
            window.matrix("adj_close", self.symbols), window.matrix("close", self.symbols),
            window.matrix("volume", self.symbols), momentum_skip=cfg.momentum_skip,
            momentum_lookback=cfg.momentum_lookback, short_sessions=cfg.short_sessions, lookback=cfg.lookback,
            jump_up=cfg.jump_up, jump_down=cfg.jump_down,
        )
        return india_etf_momentum_values(f, window.when, self.symbols, min_median_value=cfg.min_median_value)


class USEtfDualMomentumStrategy(_EtfDualMomentumStrategy):
    """Top-3 of the research US risk ETFs beating BIL momentum, 1/3 each; remainder BIL.

    Eligibility (``us_forward_paper.pending_targets``): complete 253 adjusted closes.  BIL ineligible: the
    rebalance is skipped (``target_weights`` returns ``[]``); on an initial build it raises.
    """

    def __init__(self, holdings_provider: HoldingsProvider | None = None,
                 config: USEtfDualMomentumConfig | None = None, *, strategy_id: str = "us_etf_dual_momentum",
                 risk_instruments: Sequence[Instrument] | None = None,
                 defensive_instrument: Instrument | None = None) -> None:
        self.config = config or USEtfDualMomentumConfig()
        cfg = self.config
        super().__init__(
            strategy_id=strategy_id, market=Market.US, holdings_provider=holdings_provider,
            risk_instruments=risk_instruments or [us_instrument(symbol) for symbol in US_ETF_RISK],
            defensive_instrument=defensive_instrument or us_instrument(US_DEFENSIVE),
            holdings=cfg.holdings, rebalance=cfg.rebalance, lookback_calendar_days=cfg.lookback_calendar_days,
            min_sessions=required_sessions(momentum_lookback=cfg.momentum_lookback, lookback=cfg.lookback,
                                           vol_sessions=1, adv_sessions=1),
        )

    def momentum_values(self, window: PriceWindow) -> pd.Series:
        cfg = self.config
        return us_etf_momentum_values(window.matrix("adj_close", self.symbols), window.when,
                                      momentum_skip=cfg.momentum_skip, momentum_lookback=cfg.momentum_lookback,
                                      lookback=cfg.lookback)


class BuyAndHoldStrategy(BaseStrategy):
    """100% in one instrument (NIFTYBEES for IN, SPY for US benchmarks).

    Research buys once at the initial freeze and never rebalances, so by default only the initial-build rule
    applies (``RebalancePolicy(month_end=False)``).  ``compute_targets`` always returns the 100% target, so a
    ``SleeveAllocator`` recomputing all sleeves keeps the position.  The instrument's data is always required.
    """

    def __init__(self, instrument: Instrument, holdings_provider: HoldingsProvider | None = None, *,
                 strategy_id: str | None = None, rebalance: RebalancePolicy | None = None,
                 lookback_calendar_days: int = 14) -> None:
        super().__init__(strategy_id=strategy_id or f"{instrument.market.value.lower()}_buy_hold_{instrument.symbol}",
                         market=instrument.market, holdings_provider=holdings_provider,
                         rebalance=rebalance or RebalancePolicy(month_end=False, initial_build=True),
                         lookback_calendar_days=lookback_calendar_days, min_sessions=1)
        self.instrument = instrument

    def owned_symbols(self, held: set[str]) -> set[str]:
        return held & {self.instrument.symbol}

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        signal, sessions = self.window_sessions(as_of, data)
        initial = self.needs_initial_build()
        window = self.load_window(data, [self.instrument], signal, sessions, required={self.instrument.symbol})
        self.last_diagnostics = self.base_diagnostics(as_of, signal, initial)
        window.require_anchors([self.instrument.symbol])
        return [self.make_target(self.instrument, 1.0, signal, f"buy and hold {self.instrument.symbol} 100%")]
