"""SleeveAllocator / combine_sleeves: weights, due logic, completeness and diagnostics."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from strategy_fixtures import as_floats

from trading_system.core.models import Instrument, TargetWeight
from trading_system.strategies import (
    BuyAndHoldStrategy,
    IndiaEtfDualMomentumStrategy,
    IndiaMomentumStrategy,
    SleeveAllocator,
    USCoreSatelliteStrategy,
    USEtfDualMomentumStrategy,
    combine_sleeves,
    india_instrument,
)

MONTH_END = date(2026, 9, 30)
MID_MONTH = date(2026, 9, 15)


def india_core(fixture, holdings=None):
    provider = (lambda: frozenset(holdings)) if holdings is not None else None
    return SleeveAllocator("IN-core", [
        (IndiaMomentumStrategy(fixture.universe(), provider), Decimal("0.5")),
        (IndiaEtfDualMomentumStrategy(provider), Decimal("0.3")),
        (BuyAndHoldStrategy(india_instrument("NIFTYBEES"), provider, strategy_id="in_buy_hold"), Decimal("0.2")),
    ])


def test_combined_weights_are_allocation_weighted_sums(india):
    allocator = india_core(india)
    data = india.provider()
    combined = allocator.compute_targets(MONTH_END, data)
    expected: dict[str, Decimal] = {}
    for sleeve in allocator.sleeves:
        for target in sleeve.strategy.compute_targets(MONTH_END, data):
            expected[target.instrument.symbol] = expected.get(target.instrument.symbol, Decimal(0)) + (
                sleeve.allocation * target.weight)
    got = {target.instrument.symbol: target.weight for target in combined}
    assert set(got) == set(expected)
    for symbol, weight in expected.items():
        assert abs(got[symbol] - weight) <= Decimal("1e-10")
    assert sum(got.values()) <= 1
    assert sum(got.values()) > Decimal("0.999999")
    assert {target.strategy_id for target in combined} == {"IN-core"}
    assert {target.as_of for target in combined} == {MONTH_END}
    assert got["NIFTYBEES"] >= Decimal("0.2")
    nifty = next(target for target in combined if target.instrument.symbol == "NIFTYBEES")
    assert "in_buy_hold" in nifty.reason
    assert set(allocator.last_diagnostics["sleeves"]) == {"in_momentum", "in_etf_dual_momentum", "in_buy_hold"}
    assert allocator.last_diagnostics["sleeves"]["in_momentum"]["stages"]["quality_pass"] > 30


def test_due_if_any_sleeve_due_and_recomputes_all(india):
    probe = india_core(india)
    built = probe.compute_targets(MONTH_END, india.provider())
    holdings = [target.instrument.symbol for target in built]
    allocator = india_core(india, holdings)
    data = india.provider()
    assert not allocator.rebalance_due(MID_MONTH, data)
    assert allocator.target_weights(MID_MONTH, data) == []
    assert allocator.last_diagnostics["due"] is False
    next_month_end = date(2026, 10, 30)
    assert allocator.due_sleeves(next_month_end, data) == ["in_momentum", "in_etf_dual_momentum"]
    targets = allocator.target_weights(next_month_end, data)
    # The buy-and-hold sleeve is not due but is still computed, so NIFTYBEES is not liquidated.
    assert "NIFTYBEES" in as_floats(targets)
    assert as_floats(targets)["NIFTYBEES"] >= 0.2
    assert "in_buy_hold" in allocator.last_diagnostics["sleeves"]


def test_initial_build_of_one_sleeve_triggers_combined_rebalance(india):
    holdings = ["NIFTYBEES", "LIQUIDBEES"]  # ETF + benchmark sleeves built, momentum sleeve not
    allocator = india_core(india, holdings)
    assert allocator.due_sleeves(MID_MONTH, india.provider()) == ["in_momentum"]
    assert len(allocator.target_weights(MID_MONTH, india.provider())) > 30


def test_skipped_sleeve_skips_whole_combined_rebalance(india_illiquid_defensive):
    fixture = india_illiquid_defensive
    holdings = ["NIFTYBEES", fixture.stock_symbols[10]]
    allocator = SleeveAllocator("IN-core", [
        (IndiaEtfDualMomentumStrategy(lambda: frozenset(holdings)), Decimal("0.5")),
        (BuyAndHoldStrategy(india_instrument("NIFTYBEES"), lambda: frozenset(holdings)), Decimal("0.5")),
    ])
    assert allocator.target_weights(MONTH_END, fixture.provider()) == []
    assert "LIQUIDBEES" in allocator.last_diagnostics["skipped"]
    assert "skipped" in allocator.last_diagnostics["sleeves"]["in_etf_dual_momentum"]


def test_us_core_allocator_mixes_sleeves(us):
    allocator = SleeveAllocator("US-core", [
        (USCoreSatelliteStrategy(us.universe()), Decimal("0.6")),
        (USEtfDualMomentumStrategy(), Decimal("0.4")),
    ])
    targets = allocator.target_weights(MONTH_END, us.provider())
    weights = as_floats(targets)
    assert weights["SPY"] >= 0.48 - 1e-9
    assert sum(target.weight for target in targets) <= 1
    assert len([symbol for symbol in weights if symbol.startswith("USS")]) == 50


def test_allocator_validation(india, us):
    momentum = IndiaMomentumStrategy(india.universe())
    with pytest.raises(ValueError, match="sum to"):
        SleeveAllocator("x", [(momentum, Decimal("0.7")), (IndiaEtfDualMomentumStrategy(), Decimal("0.4"))])
    with pytest.raises(ValueError, match="same market"):
        SleeveAllocator("x", [(momentum, Decimal("0.5")), (USEtfDualMomentumStrategy(), Decimal("0.5"))])
    with pytest.raises(ValueError, match="positive"):
        SleeveAllocator("x", [(momentum, Decimal("0"))])
    with pytest.raises(ValueError, match="unique"):
        SleeveAllocator("x", [(momentum, Decimal("0.5")), (momentum, Decimal("0.5"))])


def test_combine_sleeves_rejects_inconsistent_inputs():
    nifty = india_instrument("NIFTYBEES")
    first = [TargetWeight("a", nifty, Decimal("1"), date(2026, 9, 30), "r")]
    second = [TargetWeight("b", nifty, Decimal("1"), date(2026, 9, 29), "r")]
    with pytest.raises(ValueError, match="signal date"):
        combine_sleeves("c", [("a", Decimal("0.5"), first), ("b", Decimal("0.5"), second)])
    other = [TargetWeight("b", Instrument("NIFTYBEES", nifty.market, "BSE", "INR"),
                          Decimal("1"), date(2026, 9, 30), "r")]
    with pytest.raises(ValueError, match="instrument"):
        combine_sleeves("c", [("a", Decimal("0.5"), first), ("b", Decimal("0.5"), other)])
    thirds = [TargetWeight("a", india_instrument(symbol), Decimal(1) / 3, date(2026, 9, 30), "r")
              for symbol in ("A", "B", "C")]
    combined = combine_sleeves("c", [("a", Decimal("1"), thirds)])
    assert sum(target.weight for target in combined) <= 1
    assert combine_sleeves("c", []) == []
