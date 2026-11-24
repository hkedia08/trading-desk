"""Stock momentum and factor strategies: India momentum (V0/V1), India low-vol, and US core-satellite."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from trading_system.core.interfaces import MarketDataProvider
from trading_system.core.models import Instrument, Market, TargetWeight

from .base import BaseStrategy, HoldingsProvider, InstrumentFactory, PriceWindow, RebalancePolicy, UniverseProvider
from .instruments import INDIA_BENCHMARK, INDIA_DEFENSIVE, INDIA_ETFS, US_BENCHMARK, US_ETF_SYMBOLS, default_instrument
from .signals import (
    buffered_holdings,
    india_features,
    india_low_vol_rank,
    india_regime_off,
    india_stock_rank,
    required_sessions,
    trailing_volatility,
    us_liquid_rank,
    us_stock_features,
    with_exact_volatility,
)


@dataclass(frozen=True)
class IndiaMomentumConfig:
    """Frozen ``india_forward_paper.DESIGNS["stocks"]`` parameters (optional V1 SMA200 crash guard)."""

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
    # V1 crash guard (india-momentum-v2-research/PREREGISTRATION.md): when regime_symbol is set (e.g.
    # NIFTYBEES), move 100% into defensive_symbol (LIQUIDBEES) whenever close < SMA(regime_sma_sessions).
    regime_symbol: str | None = None
    regime_sma_sessions: int = 200
    regime_max_stale_sessions: int = 5
    defensive_symbol: str = INDIA_DEFENSIVE


@dataclass(frozen=True)
class IndiaLowVolConfig:
    """Frozen ``india_factors`` / ``india_forward_lv_paper`` pre-registered low-volatility parameters."""

    holdings: int = 30
    buffer_rank: int = 60
    top_liquidity: int = 200
    min_price: float = 50.0
    max_annual_vol: float = 0.8
    vol_sessions: int = 63
    score_vol_sessions: int = 252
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
    """Buffered top-30 NSE stock momentum, 1/30 each (``india_forward_paper`` ``stock_momentum`` account),
    with an optional pre-registered V1 SMA200 crash guard (``NIFTYBEES < 200d SMA`` -> 100% ``LIQUIDBEES``).

    Rank: close >= INR 50, top 200 by 63-session mean traded value, complete 253 adjusted closes, 63-session
    annualized vol <= 80%, no +50%/-60% raw or adjusted daily jump in 253 sessions, momentum
    ``adj[t-21]/adj[t-252]-1`` descending.  Incumbents ranked within the top 60 are kept.  Fewer than 30
    eligible stocks raises ``ValueError`` (research requires review, no tuning).
    """

    def __init__(self, universe_provider: UniverseProvider, holdings_provider: HoldingsProvider | None = None,
                 config: IndiaMomentumConfig | None = None, *, strategy_id: str = "in_momentum",
                 instrument_factory: InstrumentFactory | None = None,
                 regime_instrument: Instrument | None = None,
                 defensive_instrument: Instrument | None = None) -> None:
        self.config = config or IndiaMomentumConfig()
        cfg = self.config
        extra_non_stock = {cfg.regime_symbol, cfg.defensive_symbol} if cfg.regime_symbol is not None else set()
        super().__init__(strategy_id=strategy_id, market=Market.IN, universe_provider=universe_provider,
                         holdings_provider=holdings_provider, instrument_factory=instrument_factory,
                         rebalance=cfg.rebalance, lookback_calendar_days=cfg.lookback_calendar_days,
                         min_sessions=required_sessions(momentum_lookback=cfg.momentum_lookback,
                                                        lookback=cfg.lookback, vol_sessions=cfg.vol_sessions,
                                                        adv_sessions=cfg.adv_sessions,
                                                        sma_sessions=cfg.regime_sma_sessions
                                                        if cfg.regime_symbol is not None else 0),
                         non_stock_symbols=cfg.non_stock_symbols | frozenset(extra_non_stock),
                         max_candidate_failure_fraction=cfg.max_candidate_failure_fraction)
        if cfg.regime_symbol is not None:
            self.regime_instrument: Instrument | None = (
                regime_instrument or self.instrument_factory(cfg.regime_symbol)
            )
            self.defensive_instrument: Instrument | None = (
                defensive_instrument or self.instrument_factory(cfg.defensive_symbol)
            )
            if self.regime_instrument.symbol != cfg.regime_symbol:
                raise ValueError("regime_instrument symbol must match config.regime_symbol.")
            if self.defensive_instrument.symbol != cfg.defensive_symbol:
                raise ValueError("defensive_instrument symbol must match config.defensive_symbol.")
            if self.regime_instrument.market is not Market.IN or self.defensive_instrument.market is not Market.IN:
                raise ValueError("regime_instrument and defensive_instrument must be IN instruments.")
        else:
            self.regime_instrument = None
            self.defensive_instrument = None

    def owned_symbols(self, held: set[str]) -> set[str]:
        owned = set(self.incumbents(held))
        if self.config.regime_symbol is not None:
            owned |= held & {self.config.defensive_symbol}
        return owned

    def compute_targets(self, as_of: date, data: MarketDataProvider) -> list[TargetWeight]:
        cfg = self.config
        signal, sessions = self.window_sessions(as_of, data)
        held = self.held_symbols()
        initial = not self.owned_symbols(held)
        incumbents = self.incumbents(held)
        regime_info: dict[str, Any] | None = None
        if cfg.regime_symbol is not None:
            if self.regime_instrument is None or self.defensive_instrument is None:
                raise ValueError(f"{self.strategy_id}: regime and defensive instruments must be configured.")
            regime_instruments = [self.regime_instrument, self.defensive_instrument]
            regime_window = self.load_window(data, regime_instruments, signal, sessions,
                                             required={cfg.regime_symbol, cfg.defensive_symbol})
            regime_window.require_anchors([cfg.regime_symbol])
            regime_series = regime_window.matrix("close", [cfg.regime_symbol])[cfg.regime_symbol]
            risk_off, regime_info = india_regime_off(
                regime_series, regime_window.when, sma_sessions=cfg.regime_sma_sessions,
                max_stale_sessions=cfg.regime_max_stale_sessions, symbol=cfg.regime_symbol,
            )
            if risk_off:
                regime_window.require_anchors([cfg.defensive_symbol])
                if incumbents:
                    inc_instruments = [self.instrument_factory(symbol) for symbol in incumbents]
                    inc_window = self.load_window(data, inc_instruments, signal, sessions, required=set(incumbents))
                    inc_window.require_anchors(incumbents)
                self.last_diagnostics = {
                    **self.base_diagnostics(as_of, signal, initial),
                    "regime": regime_info,
                    "incumbents": list(incumbents),
                    "selected": [cfg.defensive_symbol],
                }
                reason = (f"regime risk-off: {cfg.regime_symbol} {regime_info['close']:.2f} < "
                          f"SMA{cfg.regime_sma_sessions} {regime_info['sma']:.2f}; 100% {cfg.defensive_symbol}")
                return [self.make_target(self.defensive_instrument, 1.0, signal, reason)]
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
        if regime_info is not None:
            self.last_diagnostics["regime"] = regime_info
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


class IndiaMomentumV1Strategy(IndiaMomentumStrategy):
    """Pre-registered India momentum V1: ``IndiaMomentumStrategy`` with the NIFTYBEES SMA200 crash guard."""

    def __init__(self, universe_provider: UniverseProvider, holdings_provider: HoldingsProvider | None = None,
                 config: IndiaMomentumConfig | None = None, *, strategy_id: str = "in_momentum_v1",
                 instrument_factory: InstrumentFactory | None = None,
                 regime_instrument: Instrument | None = None,
                 defensive_instrument: Instrument | None = None) -> None:
        cfg = config if config is not None else IndiaMomentumConfig(regime_symbol=INDIA_BENCHMARK)
        if cfg.regime_symbol is None:
            raise ValueError("IndiaMomentumV1Strategy requires config.regime_symbol to be set.")
        super().__init__(universe_provider, holdings_provider, cfg, strategy_id=strategy_id,
                         instrument_factory=instrument_factory, regime_instrument=regime_instrument,
                         defensive_instrument=defensive_instrument)


class IndiaLowVolStrategy(_StockMomentumStrategy):
    """Buffered top-30 NSE low-volatility stocks, 1/30 each (``india_factors`` / ``india_forward_lv_paper``).

    Rank: close >= INR 50, top 200 by 63-session mean traded value, complete 253 adjusted closes, 63-session
    annualized vol <= 80%, no +50%/-60% raw or adjusted daily jump in 253 sessions, ranked by lowest
    252-session annualized daily adjusted-close volatility (``std(ddof=1) * sqrt(252)``), ties broken by
    symbol ascending.  Incumbents ranked within the top 60 are kept.  Fewer than 30 eligible stocks raises
    ``ValueError`` (fail closed; no tuning).
    """

    def __init__(self, universe_provider: UniverseProvider, holdings_provider: HoldingsProvider | None = None,
                 config: IndiaLowVolConfig | None = None, *, strategy_id: str = "in_low_vol",
                 instrument_factory: InstrumentFactory | None = None) -> None:
        self.config = config or IndiaLowVolConfig()
        cfg = self.config
        super().__init__(strategy_id=strategy_id, market=Market.IN, universe_provider=universe_provider,
                         holdings_provider=holdings_provider, instrument_factory=instrument_factory,
                         rebalance=cfg.rebalance, lookback_calendar_days=cfg.lookback_calendar_days,
                         min_sessions=required_sessions(momentum_lookback=cfg.score_vol_sessions,
                                                        lookback=cfg.lookback,
                                                        vol_sessions=max(cfg.vol_sessions, cfg.score_vol_sessions),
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
            vol_sessions=cfg.vol_sessions, adv_sessions=cfg.adv_sessions, short_sessions=cfg.short_sessions,
            lookback=cfg.lookback, jump_up=cfg.jump_up, jump_down=cfg.jump_down,
        )
        f = with_exact_volatility(f, adjusted, window.when, cfg.vol_sessions)
        vol252 = trailing_volatility(adjusted, window.when, cfg.score_vol_sessions)
        ranking, stages = india_low_vol_rank(f, window.when, vol252=vol252, min_price=cfg.min_price,
                                             top_liquidity=cfg.top_liquidity, max_annual_vol=cfg.max_annual_vol)
        selected = buffered_holdings(ranking, incumbents, count=cfg.holdings, buffer_rank=cfg.buffer_rank)
        self.last_diagnostics = self.stock_diagnostics(as_of, signal, initial, pool, notes, window, stages, ranking,
                                                       incumbents, selected)
        if selected:
            vols = [float(vol252[symbol]) for symbol in selected]
            self.last_diagnostics["lv_mean_vol252"] = float(np.mean(vols))
            self.last_diagnostics["lv_max_vol252"] = float(max(vols))
        if cfg.require_full_count and len(selected) != cfg.holdings:
            raise ValueError(f"{self.strategy_id}: fewer than {cfg.holdings} eligible stocks ({len(selected)}); "
                             "selection requires review, no tuning.")
        window.require_anchors({*selected, *incumbents})
        by_symbol = {instrument.symbol: instrument for instrument in pool}
        ranks = {symbol: position for position, symbol in enumerate(ranking.index, start=1)}
        return [self.make_target(by_symbol[symbol], 1 / cfg.holdings, signal,
                                 self._lv_reason(symbol, ranks, len(ranks), float(vol252[symbol]), cfg.holdings,
                                                 cfg.buffer_rank, required))
                for symbol in selected]

    @staticmethod
    def _lv_reason(symbol: str, ranks: dict[str, int], total: int, vol: float, count: int, buffer_rank: int,
                   incumbents: set[str]) -> str:
        rank = ranks[symbol]
        text = f"low-vol rank {rank} of {total} (252d vol {vol:.2%}); buffered top-{count} (buffer {buffer_rank})"
        if rank > count and symbol in incumbents:
            text += "; incumbent retained"
        return text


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
