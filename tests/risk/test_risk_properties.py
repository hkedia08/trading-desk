"""Property-based tests (hypothesis) for engine-wide invariants."""

from __future__ import annotations

from decimal import Decimal

import pytest

hypothesis = pytest.importorskip("hypothesis")
st = pytest.importorskip("hypothesis.strategies")
from hypothesis import HealthCheck, given, settings  # noqa: E402
from risk_testkit import INFY, TCS, Env, position  # noqa: E402

from trading_system.core.models import Instrument, Market, Side  # noqa: E402

D = Decimal
SETTINGS = settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@st.composite
def scenarios(draw):
    lot = draw(st.sampled_from([1, 1, 5, 25]))
    instrument = Instrument("PROP", Market.IN, "NSE", "INR", lot_size=lot)
    price = D(draw(st.integers(10, 5000)))
    held = draw(st.integers(0, 400)) * lot
    other = draw(st.integers(0, 2000))
    cash = D(draw(st.integers(0, 2_000_000)))
    limits = {
        "max_position_weight": str(draw(st.sampled_from(["0.05", "0.1", "0.2", "0.5", "1"]))),
        "max_gross_exposure": str(draw(st.sampled_from(["0.3", "0.6", "0.9", "1"]))),
        "max_order_pct_equity": str(draw(st.sampled_from(["0.02", "0.1", "1"]))),
        "max_turnover_pct_per_day": str(draw(st.sampled_from(["0.05", "0.5", "10"]))),
        "cash_buffer_pct": str(draw(st.sampled_from(["0", "0.01"]))),
    }
    fees = {"buy_bps": str(draw(st.sampled_from([0, 5, 12]))), "min_per_order": str(draw(st.sampled_from([0, 20])))}
    side = draw(st.sampled_from([Side.BUY, Side.SELL]))
    qty = draw(st.integers(1, 3000)) * lot
    return instrument, price, held, other, cash, limits, fees, side, qty


def build(scenario, downsize=False):
    instrument, price, held, other, cash, limits, fees, _side, _qty = scenario
    env = Env({"limits": {**limits, "allow_downsize": downsize}, "markets": {"IN": {"fees": fees}}})
    env.prices.update({"PROP": price, "TCS": D(100)})
    positions = tuple(p for p in (position(instrument, held, price), position(TCS, other)) if p.quantity)
    account = env.account(cash=cash, positions=positions)
    return env, account


def decide(scenario, qty, downsize=False):
    env, account = build(scenario, downsize)
    instrument, price, *_ , side, _ = scenario
    order = env.order(qty=qty, side=side, instrument=instrument, limit=f"{price}.00")
    return env, account, env.engine.check(order, account, env.prices)


@SETTINGS
@given(scenarios())
def test_approved_orders_respect_hard_limits(scenario):
    _instrument, price, held, other, cash, limits, fees, side, qty = scenario
    _env, account, decision = decide(scenario, qty)
    if not decision.approved:
        return
    equity = account.equity
    notional = price * qty
    assert notional <= D(limits["max_order_pct_equity"]) * equity
    assert notional <= D(limits["max_turnover_pct_per_day"]) * equity
    if side is Side.SELL:
        assert qty <= held
        return
    fee = max(D(fees["min_per_order"]), notional * D(fees["buy_bps"]) / 10000)
    assert notional + fee <= cash - D(limits["cash_buffer_pct"]) * equity
    assert (held * price + notional) / equity <= D(limits["max_position_weight"])
    assert (held * price + other * 100 + notional) / equity <= D(limits["max_gross_exposure"])


@SETTINGS
@given(scenarios(), st.integers(1, 100))
def test_approval_is_monotone_in_quantity(scenario, shrink):
    instrument, *_, qty = scenario
    *_, decision = decide(scenario, qty)
    smaller = max(instrument.lot_size, (qty * shrink // 100) // instrument.lot_size * instrument.lot_size)
    if decision.approved:
        assert decide(scenario, smaller)[2].approved


@SETTINGS
@given(scenarios())
def test_downsize_returns_the_largest_feasible_lot_multiple(scenario):
    instrument, *_, qty = scenario
    *_, decision = decide(scenario, qty, downsize=True)
    if not decision.approved:
        assert not decide(scenario, instrument.lot_size)[2].approved
        return
    approved_qty = decision.adjusted_quantity or qty
    assert approved_qty % instrument.lot_size == 0 and 0 < approved_qty <= qty
    assert decide(scenario, approved_qty)[2].approved
    if approved_qty < qty:
        assert not decide(scenario, approved_qty + instrument.lot_size)[2].approved


@SETTINGS
@given(st.lists(st.tuples(st.sampled_from([Side.BUY, Side.SELL]), st.integers(1, 400)), min_size=1, max_size=15))
def test_sequences_never_oversell_or_overspend(steps):
    env = Env({"limits": {"max_position_weight": "0.5"}})
    account = env.account(cash=50_000, positions=(position(INFY, 300),))
    bought = sold = D(0)
    for side, qty in steps:
        d = env.check(env.order(qty=qty, side=side), account)
        if d.approved:
            if side is Side.BUY:
                bought += 100 * qty
            else:
                sold += qty
    assert bought <= 50_000
    assert sold <= 300
