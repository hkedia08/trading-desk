"""Parity: production ports produce the research runners' targets on identical synthetic data."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from strategy_fixtures import (
    IN_SPECIAL,
    STALE_END,
    US_SPECIAL,
    as_floats,
    assert_weights_equal,
    check_special_exclusions,
    research,
    research_india_pending,
    research_us_pending,
)

from trading_system.strategies import (
    BuyAndHoldStrategy,
    IndiaEtfDualMomentumStrategy,
    IndiaMomentumStrategy,
    RebalanceSkipped,
    USCoreSatelliteStrategy,
    USEtfDualMomentumStrategy,
    india_instrument,
    us_instrument,
)

IN_STAGE_KEYS = {"price_adv63": "price50_adv63", "top_liquidity": "top200", "complete_lookback": "complete253",
                 "volatility_pass": "volatility_pass", "quality_pass": "quality_pass"}
# Research pre-cuts its raw universe to the top 500 before ranking, so only the post-cut counts are comparable.
US_STAGE_KEYS = {"top_liquidity": "top_liquidity_universe",
                 "complete_lookback": "complete_lookback", "volatility_pass": "volatility_pass",
                 "quality_pass": "data_quality_pass"}


def holdings_of(symbols):
    frozen = frozenset(symbols)
    return lambda: frozen


def test_india_monthly_chain_matches_make_pending(india):
    universe = [symbol for symbol in india.stock_symbols if symbol != "INS003"]
    held_stocks: list[str] = []
    held_etfs: list[str] = []
    signals = india.month_ends()
    assert len(signals) >= 12
    buffer_months = 0
    rankings: dict[date, list[str]] = {}
    for position, signal in enumerate(signals):
        initial = position == 0
        holdings = holdings_of([*held_stocks, *held_etfs])
        momentum = IndiaMomentumStrategy(india.universe(), holdings)
        etf = IndiaEtfDualMomentumStrategy(holdings)
        benchmark = BuyAndHoldStrategy(india_instrument("NIFTYBEES"), holdings, strategy_id="in_buy_hold")
        data = india.provider()
        stocks, etfs, bench = (momentum.compute_targets(signal, data), etf.compute_targets(signal, data),
                               benchmark.compute_targets(signal, data))
        captured: dict = {}
        pending, issues = research_india_pending(india, signal, stock_symbols=universe, momentum_units=held_stocks,
                                                 etf_units=held_etfs, initial=initial, exclude=["INS003"],
                                                 capture=captured)
        assert issues == []
        assert_weights_equal(as_floats(stocks), pending["weights"]["stock_momentum"])
        assert_weights_equal(as_floats(etfs), pending["weights"]["etf_dual_momentum"])
        if initial:
            assert_weights_equal(as_floats(bench), pending["weights"]["NIFTYBEES_buy_hold"])
        diagnostics = momentum.last_diagnostics
        stock_features = {key: frame.loc[:, universe] for key, frame in captured["features"].items()}
        research_ranking, _ = research().india.stock_rank(stock_features, pd.Timestamp(signal))
        assert diagnostics["ranking"] == list(research_ranking.index)  # full order, not just the top 30
        assert {key: diagnostics["stages"][key] for key in IN_STAGE_KEYS} == {
            key: pending["filter_counts"][value] for key, value in IN_STAGE_KEYS.items()}
        assert diagnostics["stages"]["top_liquidity"] == 200  # the liquidity cut bites
        assert "DataQualityError" in diagnostics["excluded"]["INS003"]
        assert diagnostics["signal_date"] == signal.isoformat() and diagnostics["initial_build"] is initial
        assert all(target.as_of == signal for target in [*stocks, *etfs, *bench])
        assert all(target.strategy_id == "in_momentum" for target in stocks)
        assert data.max_requested_end() <= signal  # no look-ahead
        rankings[signal] = diagnostics["ranking"]
        buffer_months += bool(diagnostics["buffer_retained"])
        held_stocks = [target.instrument.symbol for target in stocks]
        held_etfs = list(as_floats(etfs))
    assert buffer_months > 0  # incumbents ranked 31-60 were retained in some month
    check_special_exclusions(india, IN_SPECIAL, rankings)


def test_india_buffer_incumbents_explicit(india):
    signal = india.month_ends()[-1]
    probe = IndiaMomentumStrategy(india.universe())
    probe.compute_targets(signal, india.provider())
    ranking = probe.last_diagnostics["ranking"]
    previous = [*ranking[35:40], ranking[65], "INS027"]  # inside buffer, outside buffer, ineligible (wild vol)
    strategy = IndiaMomentumStrategy(india.universe(), holdings_of(previous))
    targets = as_floats(strategy.compute_targets(signal, india.provider()))
    universe = [symbol for symbol in india.stock_symbols if symbol != "INS003"]
    pending, _ = research_india_pending(india, signal, stock_symbols=universe, momentum_units=sorted(previous),
                                       exclude=["INS003"])
    assert_weights_equal(targets, pending["weights"]["stock_momentum"])
    assert set(ranking[35:40]) <= set(targets)
    assert ranking[65] not in targets and "INS027" not in targets
    assert set(ranking[:25]) <= set(targets) and len(targets) == 30
    assert set(strategy.last_diagnostics["buffer_retained"]) == set(ranking[35:40])
    reasons = {target.instrument.symbol: target.reason for target in strategy.compute_targets(signal,
                                                                                             india.provider())}
    assert "incumbent retained" in reasons[ranking[35]]
    assert reasons[ranking[0]].startswith("momentum rank 1 of ")


def test_india_fewer_than_30_eligible_raises_like_research(india):
    signal = india.month_ends()[-1]
    small = [symbol for symbol in india.stock_symbols if symbol != "INS003"][:25]
    with pytest.raises(ValueError, match="fewer than 30 eligible"):
        IndiaMomentumStrategy(india.universe(small)).compute_targets(signal, india.provider())
    with pytest.raises(ValueError, match="Fewer than 30 eligible"):
        research_india_pending(india, signal, stock_symbols=small, exclude=["INS003"])


def test_india_held_stock_without_signal_close_fails_like_research(india):
    signal = next(day for day in india.month_ends() if day > STALE_END)
    universe = [symbol for symbol in india.stock_symbols if symbol != "INS003"]
    with pytest.raises(ValueError, match="Missing signal-close anchor INS031"):
        IndiaMomentumStrategy(india.universe(), holdings_of(["INS031"])).compute_targets(signal, india.provider())
    with pytest.raises((KeyError, ValueError)):  # research: missing anchor row -> KeyError (atomic failure)
        research_india_pending(india, signal, stock_symbols=universe, momentum_units=["INS031"],
                               exclude=["INS003"])


def test_india_liquidbees_hurdle_fallback(india_high_hurdle):
    fixture = india_high_hurdle
    signal = fixture.month_ends()[-1]
    strategy = IndiaEtfDualMomentumStrategy(holdings_of(["LIQUIDBEES"]))
    targets = as_floats(strategy.compute_targets(signal, fixture.provider()))
    pending, _ = research_india_pending(fixture, signal, stock_symbols=fixture.stock_symbols[4:],
                                        etf_units=["LIQUIDBEES"], exclude=["INS003"])
    assert_weights_equal(targets, pending["weights"]["etf_dual_momentum"])
    assert targets["LIQUIDBEES"] >= 1 / 3 - 1e-9
    assert "PHARMABEES" not in strategy.last_diagnostics["eligible"]  # illiquid ETF (median value < 1 crore)


def test_india_liquidbees_ineligible_skips_or_blocks_initial(india_illiquid_defensive):
    fixture = india_illiquid_defensive
    signal = fixture.month_ends()[-1]
    stocks = fixture.stock_symbols[4:]
    pending, issues = research_india_pending(fixture, signal, stock_symbols=stocks, etf_units=["NIFTYBEES"],
                                             exclude=["INS003"])
    assert "etf_dual_momentum" not in pending["weights"] and "LIQUIDBEES" in issues[0]
    held = IndiaEtfDualMomentumStrategy(holdings_of(["NIFTYBEES"]))
    with pytest.raises(RebalanceSkipped):
        held.compute_targets(signal, fixture.provider())
    assert held.target_weights(signal, fixture.provider()) == []
    assert "LIQUIDBEES" in held.last_diagnostics["skipped"]
    with pytest.raises(ValueError, match="LIQUIDBEES eligibility unavailable"):
        research_india_pending(fixture, signal, stock_symbols=stocks, initial=True, exclude=["INS003"])
    with pytest.raises(ValueError, match="LIQUIDBEES eligibility unavailable"):
        IndiaEtfDualMomentumStrategy().compute_targets(signal, fixture.provider())


def test_us_monthly_chain_matches_pending_targets(us):
    held_stocks: list[str] = []
    held_etfs: list[str] = []
    signals = us.month_ends()
    assert len(signals) >= 12
    buffer_months = 0
    rankings: dict[date, list[str]] = {}
    for position, signal in enumerate(signals):
        initial = position == 0
        holdings = holdings_of([*held_stocks, *held_etfs, *([] if initial else ["SPY"])])
        core = USCoreSatelliteStrategy(us.universe(), holdings)
        etf = USEtfDualMomentumStrategy(holdings)
        benchmark = BuyAndHoldStrategy(us_instrument("SPY"), holdings, strategy_id="us_buy_hold")
        data = us.provider()
        stocks, etfs, bench = (core.compute_targets(signal, data), etf.compute_targets(signal, data),
                               benchmark.compute_targets(signal, data))
        captured: dict = {}
        pending, _ = research_us_pending(us, signal, core_units=held_stocks, etf_units=held_etfs, initial=initial,
                                         exclude=["USS003"], capture=captured)
        assert_weights_equal(as_floats(stocks), pending["weights"]["core80_satellite20"])
        assert_weights_equal(as_floats(etfs), pending["weights"]["etf_dual_momentum"])
        if initial:
            assert_weights_equal(as_floats(bench), pending["weights"]["SPY_buy_hold"])
        diagnostics = core.last_diagnostics
        research_ranking, _ = research().improvements.liquid_rank(captured["stock_features"], pd.Timestamp(signal))
        # Known research artifact: pandas' online rolling std leaves ~1e-8 residue on the zero-variance USS035
        # depending on history length, so research may count it as vol > 0; the port's exact std is 0.
        flat_vol = captured["stock_features"]["vol63"].get("USS035")
        artifact = int("USS035" in research_ranking.index and flat_vol is not None
                       and flat_vol.loc[pd.Timestamp(signal)] < 1e-6)
        assert list(diagnostics["ranking"]) == [symbol for symbol in research_ranking.index
                                                if not (artifact and symbol == "USS035")]
        expected = {key: pending["filter_counts"][value] for key, value in US_STAGE_KEYS.items()}
        expected["volatility_pass"] -= artifact
        expected["quality_pass"] -= artifact
        assert {key: diagnostics["stages"][key] for key in US_STAGE_KEYS} == expected
        assert diagnostics["stages"]["top_liquidity"] == 500
        assert "USS003" in diagnostics["excluded"]
        assert data.max_requested_end() <= signal
        assert sum(target.weight for target in stocks) <= 1
        assert as_floats(stocks)["SPY"] == pytest.approx(0.8)
        assert "USS035" not in as_floats(stocks)  # zero volatility fails vol > 0
        rankings[signal] = diagnostics["ranking"]
        buffer_months += bool(diagnostics["buffer_retained"])
        held_stocks = [target.instrument.symbol for target in stocks if target.instrument.symbol != "SPY"]
        held_etfs = list(as_floats(etfs))
    assert buffer_months > 0
    check_special_exclusions(us, US_SPECIAL, rankings)


def test_us_bil_hurdle_fallback(us_high_hurdle):
    fixture = us_high_hurdle
    signal = fixture.month_ends()[-1]
    targets = as_floats(USEtfDualMomentumStrategy(holdings_of(["BIL"])).compute_targets(signal, fixture.provider()))
    pending, _ = research_us_pending(fixture, signal, etf_units=["BIL"], exclude=["USS003"])
    assert_weights_equal(targets, pending["weights"]["etf_dual_momentum"])
    assert targets["BIL"] >= 1 / 3 - 1e-9


def test_us_bil_incomplete_skips_or_blocks_initial(us_short_defensive):
    fixture = us_short_defensive
    signal = fixture.month_ends()[-1]
    pending, issues = research_us_pending(fixture, signal, etf_units=["SPY"], exclude=["USS003"])
    assert "etf_dual_momentum" not in pending["weights"] and "BIL" in issues[0]
    strategy = USEtfDualMomentumStrategy(holdings_of(["SPY"]))
    assert strategy.target_weights(signal, fixture.provider()) == []
    assert strategy.last_diagnostics["skipped"]
    with pytest.raises(ValueError, match="BIL"):
        research_us_pending(fixture, signal, initial=True, exclude=["USS003"])
    with pytest.raises(ValueError, match="BIL eligibility unavailable"):
        USEtfDualMomentumStrategy().compute_targets(signal, fixture.provider())
