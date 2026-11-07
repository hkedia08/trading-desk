"""Stock momentum strategies: India buffered top-30 and US SPY core + top-50 satellite."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pandas as pd

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Instrument, Market, TargetWeight

from .base import BaseStrategy, HoldingsProvider, InstrumentFactory, PriceWindow, RebalancePolicy, UniverseProvider
from .instruments import INDIA_ETFS, US_BENCHMARK, US_ETF_SYMBOLS, default_instrument
from .signals import (
    buffered_holdings,
    india_features,
    india_stock_rank,
    required_sessions,
    us_liquid_rank,
    us_stock_features,
    with_exact_volatility,
)


@dataclass(frozen=True)
class IndiaMomentumConfig:
    """Frozen ``india_forward_paper.DESIGNS["stocks"]`` parameters."""

    holdings: int = 30
    buffer_rank: int = 60
    top_liquidity: int = 200
    min_price: float = 50.0
    max_annual_vol: float = 0.8
    momentum_skip: int = 21
    momentum_lookback: int = 252
    vol_sessions: int = 63
    adv_sessions: int = 63
    short_sessions: int = 20
    lookback: int = 253
    jump_up: float = 0.5
    jump_down: float = -0.6
    require_full_count: bool = True
    max_candidate_failure_fraction: float = 0.2
    lookback_calendar_days: int = 500
    non_stock_symbols: frozenset[str] = frozenset(INDIA_ETFS)
    rebalance: RebalancePolicy = field(default_factory=RebalancePolicy)


@dataclass(frozen=True)
class USCoreSatelliteConfig:
    """Frozen ``us_forward_paper.DESIGNS["stocks"]`` parameters (core80_satellite20 account)."""

    holdings: int = 50
    buffer_rank: int = 100
    top_liquidity: int = 500
    min_price: float = 10.0
    max_annual_vol: float = 0.8
    momentum_skip: int = 21
    momentum_lookback: int = 252
    vol_sessions: int = 63
    adv_sessions: int = 63
    short_sessions: int = 20
    lookback: int = 253
    jump_up: float = 0.5
    jump_down: float = -0.6
    satellite_weight_per_name: float = 0.004
    core_symbol: str = US_BENCHMARK
    core_weight: float = 0.8
    require_full_count: bool = False
    max_candidate_failure_fraction: float = 0.2
    lookback_calendar_days: int = 500
    non_stock_symbols: frozenset[str] = frozenset(US_ETF_SYMBOLS)
    rebalance: RebalancePolicy = field(default_factory=RebalancePolicy)


class _StockMomentumStrategy(BaseStrategy):
    """Candidate pool = injected universe + held stocks; candidate data failures are excluded, held ones fail."""

    def __init__(self, *, strategy_id: str, market: Market, universe_provider: UniverseProvider,
                 holdings_provider: HoldingsProvider | None, instrument_factory: InstrumentFactory | None,
                 rebalance: RebalancePolicy, lookback_calendar_days: int, min_sessions: int,
                 non_stock_symbols: frozenset[str], max_candidate_failure_fraction: float) -> None:
        super().__init__(strategy_id=strategy_id, market=market, holdings_provider=holdings_provider,
                         rebalance=rebalance, lookback_calendar_days=lookback_calendar_days,
                         min_sessions=min_sessions)
        if not 0 <= max_candidate_failure_fraction <= 1:
            raise ValueError("max_candidate_failure_fraction must be within [0, 1].")
        self.universe_provider = universe_provider
        self.instrument_factory = instrument_factory or (lambda symbol: default_instrument(symbol, market))
        self.non_stock_symbols = non_stock_symbols
        self.max_candidate_failure_fraction = max_candidate_failure_fraction

    def incumbents(self, held: set[str]) -> list[str]:
        return sorted(symbol for symbol in held if symbol not in self.non_stock_symbols)

    def owned_symbols(self, held: set[str]) -> set[str]:
        return set(self.incumbents(held))

    def candidate_pool(self, signal: date, incumbents: Sequence[str]) -> tuple[list[Instrument], dict[str, str]]:
        pool: list[Instrument] = []
        notes: dict[str, str] = {}
        seen: set[str] = set()
        for instrument in self.universe_provider(signal):
            if instrument.symbol in self.non_stock_symbols:
                notes[instrument.symbol] = "non-stock symbol removed from stock universe"
                continue
            if instrument.symbol in seen:
                continue
            seen.add(instrument.symbol)
            pool.append(instrument)
        for symbol in incumbents:
            if symbol not in seen:
                seen.add(symbol)
                pool.append(self.instrument_factory(symbol))
                notes[symbol] = "held incumbent outside injected universe; ranked under the same rules"
        return pool, notes

    def check_failures(self, window: PriceWindow, pool: Sequence[Instrument], required: set[str]) -> None:
        candidates = [instrument.symbol for instrument in pool if instrument.symbol not in required]
        failed = [symbol for symbol in candidates if symbol in window.excluded]
        if candidates and len(failed) / len(candidates) > self.max_candidate_failure_fraction:
            raise ValueError(f"{self.strategy_id}: {len(failed)}/{len(candidates)} candidate data failures exceed "
                             f"{self.max_candidate_failure_fraction:.0%}; refusing a silently reduced universe.")

    def stock_diagnostics(self, as_of: date, signal: date, initial: bool, pool: Sequence[Instrument],
                          notes: dict[str, str], window: PriceWindow, stages: dict[str, Any], ranking: pd.Series,
                          incumbents: Sequence[str], selected: Sequence[str]) -> dict[str, Any]:
        ranked = list(ranking.index)
        top = set(ranked[: len(selected)])
        return {
            **self.base_diagnostics(as_of, signal, initial),
            "pool_size": len(pool),
            "loaded": len(window.frames),
            "excluded": dict(sorted(window.excluded.items())),
            "universe_notes": dict(sorted(notes.items())),
            "stages": stages,
            "ranking_size": len(ranked),
            "ranking": ranked,
            "incumbents": list(incumbents),
            "retained_incumbents": [symbol for symbol in selected if symbol in set(incumbents)],
            "buffer_retained": [symbol for symbol in selected if symbol not in top],
            "selected": list(selected),
        }

    @staticmethod
    def rank_reason(symbol: str, ranks: dict[str, int], total: int, count: int, buffer_rank: int,
                    incumbents: set[str]) -> str:
        rank = ranks[symbol]
        text = f"momentum rank {rank} of {total}; buffered top-{count} (buffer {buffer_rank})"
        if rank > count and symbol in incumbents:
            text += "; incumbent retained"
        return text


class IndiaMomentumStrategy(_StockMomentumStrategy):
    """Buffered top-30 NSE stock momentum, 1/30 each (``india_forward_paper`` ``stock_momentum`` account).

    Rank: close >= INR 50, top 200 by 63-session mean traded value, complete 253 adjusted closes, 63-session
    annualized vol <= 80%, no +50%/-60% raw or adjusted daily jump in 253 sessions, momentum
    ``adj[t-21]/adj[t-252]-1`` descending.  Incumbents ranked within the top 60 are kept.  Fewer than 30
    eligible stocks raises ``ValueError`` (research requires review, no tuning).
    """

    def __init__(self, universe_provider: UniverseProvider, holdings_provider: HoldingsProvider | None = None,
                 config: IndiaMomentumConfig | None = None, *, strategy_id: str = "in_momentum",
                 instrument_factory: InstrumentFactory | None = None) -> None:
        self.config = config or IndiaMomentumConfig()
        cfg = self.config
        super().__init__(strategy_id=strategy_id, market=Market.IN, universe_provider=universe_provider,
                         holdings_provider=holdings_provider, instrument_factory=instrument_factory,
                         rebalance=cfg.rebalance, lookback_calendar_days=cfg.lookback_calendar_days,
                         min_sessions=required_sessions(momentum_lookback=cfg.momentum_lookback,
                                                        lookback=cfg.lookback, vol_sessions=cfg.vol_sessions,
                                                        adv_sessions=cfg.adv_sessions),
                         non_stock_symbols=cfg.non_stock_symbols,
                         max_candidate_failure_fraction=cfg.max_candidate_failure_fraction)

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        cfg = self.config
        signal, sessions = self.window_sessions(as_of, data)
        held = self.held_symbols()
        initial = not self.owned_symbols(held)
        incumbents = self.incumbents(held)
        pool, notes = self.candidate_pool(signal, incumbents)
        required = set(incumbents)
        window = self.load_window(data, pool, signal, sessions, required)
        self.check_failures(window, pool, required)
        symbols = [instrument.symbol for instrument in pool if instrument.symbol in window.frames]
        adjusted = window.matrix("adj_close", symbols)
        f = india_features(
            adjusted, window.matrix("close", symbols), window.matrix("volume", symbols),
            momentum_skip=cfg.momentum_skip, momentum_lookback=cfg.momentum_lookback, vol_sessions=cfg.vol_sessions,
            adv_sessions=cfg.adv_sessions, short_sessions=cfg.short_sessions, lookback=cfg.lookback,
            jump_up=cfg.jump_up, jump_down=cfg.jump_down,
        )
        f = with_exact_volatility(f, adjusted, window.when, cfg.vol_sessions)
        ranking, stages = india_stock_rank(f, window.when, min_price=cfg.min_price, top_liquidity=cfg.top_liquidity,
                                           max_annual_vol=cfg.max_annual_vol)
        selected = buffered_holdings(ranking, incumbents, count=cfg.holdings, buffer_rank=cfg.buffer_rank)
        self.last_diagnostics = self.stock_diagnostics(as_of, signal, initial, pool, notes, window, stages, ranking,
                                                       incumbents, selected)
        if cfg.require_full_count and len(selected) != cfg.holdings:
            raise ValueError(f"{self.strategy_id}: fewer than {cfg.holdings} eligible stocks ({len(selected)}); "
                             "selection requires review, no tuning.")
        window.require_anchors({*selected, *incumbents})
        by_symbol = {instrument.symbol: instrument for instrument in pool}
        ranks = {symbol: position for position, symbol in enumerate(ranking.index, start=1)}
        return [self.make_target(by_symbol[symbol], 1 / cfg.holdings, signal,
                                 self.rank_reason(symbol, ranks, len(ranks), cfg.holdings, cfg.buffer_rank,
                                                  required))
                for symbol in selected]


class USCoreSatelliteStrategy(_StockMomentumStrategy):
    """SPY 80% core + buffered top-50 US stock momentum at 0.4% each (``us_forward_paper`` core80_satellite20).

    Rank: close >= $10, top 500 by 63-session mean dollar volume, complete 253 adjusted closes,
    0 < 63-session annualized vol <= 80%, no +50%/-60% raw daily jump in 253 sessions, momentum descending.
    Incumbents ranked within the top 100 are kept.  Fewer than 50 eligible names leaves the remainder in cash
    (research behaviour; no error).
    """

    def __init__(self, universe_provider: UniverseProvider, holdings_provider: HoldingsProvider | None = None,
                 config: USCoreSatelliteConfig | None = None, *, strategy_id: str = "us_core_satellite",
                 core_instrument: Instrument | None = None,
                 instrument_factory: InstrumentFactory | None = None) -> None:
        self.config = config or USCoreSatelliteConfig()
        cfg = self.config
        if cfg.core_weight + cfg.holdings * cfg.satellite_weight_per_name > 1 + 1e-12:
            raise ValueError("Core plus satellite weights exceed 100%.")
        super().__init__(strategy_id=strategy_id, market=Market.US, universe_provider=universe_provider,
                         holdings_provider=holdings_provider, instrument_factory=instrument_factory,
                         rebalance=cfg.rebalance, lookback_calendar_days=cfg.lookback_calendar_days,
                         min_sessions=required_sessions(momentum_lookback=cfg.momentum_lookback,
                                                        lookback=cfg.lookback, vol_sessions=cfg.vol_sessions,
                                                        adv_sessions=cfg.adv_sessions),
                         non_stock_symbols=cfg.non_stock_symbols | {cfg.core_symbol},
                         max_candidate_failure_fraction=cfg.max_candidate_failure_fraction)
        self.core_instrument = core_instrument or default_instrument(cfg.core_symbol, Market.US)
        if self.core_instrument.symbol != cfg.core_symbol:
            raise ValueError("core_instrument symbol must match config.core_symbol.")

    def owned_symbols(self, held: set[str]) -> set[str]:
        return set(self.incumbents(held)) | (held & {self.config.core_symbol})

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        cfg = self.config
        signal, sessions = self.window_sessions(as_of, data)
        held = self.held_symbols()
        initial = not self.owned_symbols(held)
        incumbents = self.incumbents(held)
        pool, notes = self.candidate_pool(signal, incumbents)
        required = {*incumbents, cfg.core_symbol}
        window = self.load_window(data, [self.core_instrument, *pool], signal, sessions, required)
        self.check_failures(window, pool, required)
        symbols = [instrument.symbol for instrument in pool if instrument.symbol in window.frames]
        adjusted = window.matrix("adj_close", symbols)
        features = us_stock_features(
            adjusted, window.matrix("close", symbols), window.matrix("volume", symbols),
            None, momentum_skip=cfg.momentum_skip, momentum_lookback=cfg.momentum_lookback,
            vol_sessions=cfg.vol_sessions, adv_sessions=cfg.adv_sessions, short_sessions=cfg.short_sessions,
            lookback=cfg.lookback, jump_up=cfg.jump_up, jump_down=cfg.jump_down,
        )
        features = with_exact_volatility(features, adjusted, window.when, cfg.vol_sessions)
        ranking, stages = us_liquid_rank(features, window.when, min_price=cfg.min_price,
                                         top_liquidity=cfg.top_liquidity, max_annual_vol=cfg.max_annual_vol)
        selected = buffered_holdings(ranking, incumbents, count=cfg.holdings, buffer_rank=cfg.buffer_rank)
        self.last_diagnostics = self.stock_diagnostics(as_of, signal, initial, pool, notes, window, stages, ranking,
                                                       incumbents, selected)
        if cfg.require_full_count and len(selected) != cfg.holdings:
            raise ValueError(f"{self.strategy_id}: fewer than {cfg.holdings} eligible stocks ({len(selected)}).")
        window.require_anchors([cfg.core_symbol], columns=("close", "adj_close"))
        window.require_anchors({*selected, *incumbents})
        by_symbol = {instrument.symbol: instrument for instrument in pool}
        ranks = {symbol: position for position, symbol in enumerate(ranking.index, start=1)}
        targets = [self.make_target(by_symbol[symbol], cfg.satellite_weight_per_name, signal,
                                    "satellite: " + self.rank_reason(symbol, ranks, len(ranks), cfg.holdings,
                                                                     cfg.buffer_rank, set(incumbents)))
                   for symbol in selected]
        targets.insert(0, self.make_target(self.core_instrument, cfg.core_weight, signal,
                                           f"core {cfg.core_symbol} {cfg.core_weight:.0%}"))
        return targets
