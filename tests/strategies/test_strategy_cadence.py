"""Rebalance cadence: month-end signals on the exchange calendars and the rebalance_due rules.

Exact parity of these rules with the frozen research calendars is tested in the research repository.
"""

from __future__ import annotations

from datetime import date
from itertools import pairwise

from strategy_fixtures import holdings_of

from trading_system.strategies import (
    BuyAndHoldStrategy,
    IndiaEtfDualMomentumConfig,
    IndiaEtfDualMomentumStrategy,
    IndiaMomentumStrategy,
    RebalancePolicy,
    USEtfDualMomentumStrategy,
    india_instrument,
    month_end_sessions,
    month_end_signal,
)


def test_month_end_is_last_session_of_each_month(india, us):
    for sessions in (india.sessions, us.sessions):
        following = dict(pairwise(sessions))
        checked = [day for day in sessions if day <= date(2026, 11, 30)]
        expected = [day for day in checked if following[day].month != day.month]
        assert [day for day in checked if month_end_signal(day, sessions)] == expected
        assert [day for day in month_end_sessions(sessions) if day <= date(2026, 11, 30)] == expected
    assert date(2026, 3, 30) in month_end_sessions(india.sessions)  # 2026-03-31 is a holiday
    assert date(2026, 11, 8) in india.sessions  # the special Sunday (Muhurat) session is a session
    assert not month_end_signal(date(2026, 3, 31), india.sessions)  # holiday, not a session


def test_rebalance_due_only_on_month_end_when_holdings_present(india):
    strategy = IndiaEtfDualMomentumStrategy(holdings_of(["NIFTYBEES", "GOLDBEES"]))
    data = india.provider()
    june = [day for day in india.sessions if day.year == 2026 and day.month == 6]
    assert [day for day in june if strategy.rebalance_due(day, data)] == [date(2026, 6, 30)]
    assert strategy.target_weights(date(2026, 6, 29), data) == []
    assert strategy.last_diagnostics["due"] is False
    targets = strategy.target_weights(date(2026, 6, 30), data)
    assert targets and strategy.last_diagnostics["due_reason"] == "month_end"
    assert sum(target.weight for target in targets) <= 1
    assert strategy.target_weights(date(2026, 12, 31), data)  # December month end needs no 2027 calendar


def test_initial_build_due_any_session_unless_disabled(india):
    data = india.provider()
    fresh = IndiaEtfDualMomentumStrategy(holdings_of(["INS100"]))  # holdings of another sleeve do not count
    assert fresh.rebalance_due(date(2026, 6, 15), data)
    assert fresh.due_reason(date(2026, 6, 15), data) == "initial_build"
    assert fresh.target_weights(date(2026, 6, 15), data)
    assert not fresh.rebalance_due(date(2026, 6, 13), data)  # Saturday: not a session
    assert not fresh.rebalance_due(date(2026, 3, 31), data)  # holiday
    config = IndiaEtfDualMomentumConfig(rebalance=RebalancePolicy(initial_build=False))
    assert not IndiaEtfDualMomentumStrategy(config=config).rebalance_due(date(2026, 6, 15), data)
    assert IndiaEtfDualMomentumStrategy(config=config).rebalance_due(date(2026, 6, 30), data)


def test_momentum_initial_build_ignores_etf_holdings(india):
    data = india.provider()
    etf_only = IndiaMomentumStrategy(india.universe(), holdings_of(["NIFTYBEES", "LIQUIDBEES"]))
    assert etf_only.due_reason(date(2026, 6, 15), data) == "initial_build"
    built = IndiaMomentumStrategy(india.universe(), holdings_of(["INS100", "NIFTYBEES"]))
    assert not built.rebalance_due(date(2026, 6, 15), data)
    assert built.target_weights(date(2026, 6, 15), data) == []


def test_buy_and_hold_only_builds_once(india, us):
    data = india.provider()
    held = BuyAndHoldStrategy(india_instrument("NIFTYBEES"), holdings_of(["NIFTYBEES"]))
    assert not held.rebalance_due(date(2026, 6, 30), data)  # research never rebalances the benchmark
    assert held.target_weights(date(2026, 6, 30), data) == []
    assert len(held.compute_targets(date(2026, 6, 30), data)) == 1
    empty = BuyAndHoldStrategy(india_instrument("NIFTYBEES"))
    targets = empty.target_weights(date(2026, 6, 15), data)
    assert [(target.instrument.symbol, str(target.weight)) for target in targets] == [("NIFTYBEES", "1.0000000000")]
    monthly = BuyAndHoldStrategy(india_instrument("NIFTYBEES"), holdings_of(["NIFTYBEES"]),
                                 rebalance=RebalancePolicy(month_end=True))
    assert monthly.rebalance_due(date(2026, 6, 30), data)


def test_signal_date_is_last_session_on_or_before_as_of(us):
    strategy = USEtfDualMomentumStrategy()
    targets = strategy.compute_targets(date(2026, 7, 5), us.provider())  # Sunday after the July 3 holiday
    assert {target.as_of for target in targets} == {date(2026, 7, 2)}
    assert strategy.last_diagnostics["signal_date"] == "2026-07-02"
