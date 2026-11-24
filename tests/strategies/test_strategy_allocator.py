"""SleeveAllocator / combine_sleeves: weights, due logic, completeness and diagnostics."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from strategy_fixtures import as_floats

from trading_system.core.models import Instrument, TargetWeight
from trading_system.strategies import (
    INDIA_DEFENSIVE,
    INDIA_ETF_RISK,
    BuyAndHoldStrategy,
    IndiaEtfDualMomentumStrategy,
    IndiaMomentumStrategy,
    RebalancePolicy,
    Sleeve,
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
    assert set(allocator.last_diagnostics["sleeve_targets"]) == {"in_momentum", "in_etf_dual_momentum", "in_buy_hold"}
    assert allocator.last_diagnostics["sleeve_targets"]["in_buy_hold"] == ["NIFTYBEES"]
    assert len(allocator.last_diagnostics["sleeve_targets"]["in_momentum"]) == 30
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

# ------------------------------------------------------------------ scheduled sleeve mix (dated sleeves)

CHANGEOVER = date(2026, 11, 30)  # last fixture session of November 2026 (NSE 24 Nov / NYSE 26 Nov holidays)


def scheduled_india(fixture, holdings):
    provider = lambda: frozenset(holdings)
    month_end_hold = RebalancePolicy(month_end=True, initial_build=False)
    return SleeveAllocator("IN-core", [
        Sleeve(IndiaMomentumStrategy(fixture.universe(), provider), Decimal("0.5")),
        Sleeve(IndiaEtfDualMomentumStrategy(provider), Decimal("0.5"), effective_until=CHANGEOVER),
        Sleeve(BuyAndHoldStrategy(india_instrument("NIFTYBEES"), provider, strategy_id="in_buy_hold",
                                  rebalance=month_end_hold), Decimal("0.5"), effective_from=CHANGEOVER),
    ])


def test_scheduled_mix_switches_only_at_the_changeover(india):
    data = india.provider()
    built = india_core(india).compute_targets(date(2026, 10, 30), data)
    # Old mix held (momentum + ETF rotation), deliberately WITHOUT NIFTYBEES: the new buy-and-hold sleeve
    # would be due for an initial build if it existed before the changeover.
    holdings = {t.instrument.symbol for t in built} - {"NIFTYBEES"}
    allocator = scheduled_india(india, holdings)
    assert allocator.changeovers == [CHANGEOVER]
    for mid_november in (date(2026, 11, 17), date(2026, 11, 27)):
        assert allocator.target_weights(mid_november, data) == []
        assert allocator.last_diagnostics["regime"]["sleeves"] == {"in_momentum": "0.5",
                                                                   "in_etf_dual_momentum": "0.5"}
    targets = as_floats(allocator.target_weights(CHANGEOVER, data))
    assert allocator.last_diagnostics["changeover"] is True
    assert set(allocator.last_diagnostics["sleeves"]) == {"in_momentum", "in_buy_hold"}
    assert targets["NIFTYBEES"] == pytest.approx(0.5)
    assert not set(targets) & ({*INDIA_ETF_RISK, INDIA_DEFENSIVE} - {"NIFTYBEES"})
    assert sum(targets.values()) == pytest.approx(1.0, abs=1e-6)
    # December: new mix held except NIFTYBEES (e.g. its buy failed): no initial-build trigger mid-month,
    # back to 50% at the December month end.
    december = {s for s in targets if s != "NIFTYBEES"}
    allocator = scheduled_india(india, december)
    assert allocator.target_weights(date(2026, 12, 15), data) == []
    assert allocator.last_diagnostics["regime"]["effective_from"] == CHANGEOVER.isoformat()
    assert allocator.due_sleeves(date(2026, 12, 31), data) == ["in_momentum", "in_buy_hold"]
    assert as_floats(allocator.target_weights(date(2026, 12, 31), data))["NIFTYBEES"] == pytest.approx(0.5)


def test_changeover_must_be_the_month_end_session(india):
    data = india.provider()
    allocator = SleeveAllocator("IN-core", [
        Sleeve(BuyAndHoldStrategy(india_instrument("NIFTYBEES")), Decimal("1"), effective_until=date(2026, 11, 27)),
        Sleeve(BuyAndHoldStrategy(india_instrument("GOLDBEES")), Decimal("1"), effective_from=date(2026, 11, 27)),
    ])
    for session in (date(2026, 11, 17), date(2026, 11, 27), date(2026, 11, 30)):
        with pytest.raises(ValueError, match="not the last IN session"):
            allocator.target_weights(session, data)
    allocator.target_weights(date(2026, 10, 15), data)  # other months are unaffected
    allocator.target_weights(date(2026, 12, 15), data)


def test_schedule_validation_per_period(india):
    nifty, gold = BuyAndHoldStrategy(india_instrument("NIFTYBEES")), BuyAndHoldStrategy(india_instrument("GOLDBEES"))
    with pytest.raises(ValueError, match=r"sum to 1\.5 > 1 \(active from 2026-11-30\)"):
        SleeveAllocator("x", [Sleeve(nifty, Decimal("1")), Sleeve(gold, Decimal("0.5"), effective_from=CHANGEOVER)])
    with pytest.raises(ValueError, match="No sleeve is active before the first changeover"):
        SleeveAllocator("x", [Sleeve(nifty, Decimal("1"), effective_from=CHANGEOVER)])
    with pytest.raises(ValueError, match="unique"):
        SleeveAllocator("x", [Sleeve(nifty, Decimal("0.5")), Sleeve(nifty, Decimal("0.5"), effective_from=CHANGEOVER)])
    with pytest.raises(ValueError, match="must be before"):
        SleeveAllocator("x", [Sleeve(nifty, Decimal("1"), effective_from=CHANGEOVER, effective_until=CHANGEOVER)])
    # the same strategy id in consecutive, non-overlapping periods is fine (e.g. 0.5 -> 1.0)
    allocator = SleeveAllocator("x", [Sleeve(nifty, Decimal("0.5"), effective_until=CHANGEOVER),
                                      Sleeve(gold, Decimal("0.5"), effective_until=CHANGEOVER),
                                      Sleeve(nifty, Decimal("1"), effective_from=CHANGEOVER)])
    assert [s.allocation for s in allocator.active_sleeves(CHANGEOVER)] == [Decimal("1")]
