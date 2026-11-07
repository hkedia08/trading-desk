from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from trading_system.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    OrderStatus,
    Position,
    Side,
    TargetWeight,
    TradingMode,
)
from trading_system.oms.planner import PlannerConfig, make_client_order_id, plan_rebalance
from trading_system.oms.state import (
    TERMINAL,
    InvalidTransitionError,
    can_transition,
    check_transition,
    is_terminal,
)

NOW = datetime(2026, 11, 9, 10, tzinfo=UTC)
D = date(2026, 11, 9)
NB = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
GB = Instrument("GOLDBEES", Market.IN, "NSE", "INR")
LOT = Instrument("LOTTY", Market.IN, "NSE", "INR", lot_size=25)
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")


def acct(cash, positions=(), equity=None):
    if equity is None:
        equity = Decimal(cash) + sum(Decimal(p.quantity) * p.avg_cost for p in positions)
    return AccountSnapshot("a", TradingMode.PAPER, "INR", Decimal(cash), tuple(positions), Decimal(equity), NOW)


def tw(inst, w, strategy="momo", as_of=D):
    return TargetWeight(strategy, inst, Decimal(w), as_of, "rank")


PRICES = {"NIFTYBEES": Decimal("280"), "GOLDBEES": Decimal("60"), "LOTTY": Decimal("100")}


# ----------------------------------------------------------------------------- state machine
def test_state_machine():
    assert check_transition(OrderStatus.NEW, OrderStatus.SUBMITTED)
    assert not check_transition(OrderStatus.FILLED, OrderStatus.FILLED)
    assert can_transition(OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED)
    assert can_transition(OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED)
    for bad in [(OrderStatus.NEW, OrderStatus.FILLED), (OrderStatus.FILLED, OrderStatus.CANCELLED),
                (OrderStatus.PARTIALLY_FILLED, OrderStatus.SUBMITTED),
                (OrderStatus.CANCELLED, OrderStatus.SUBMITTED)]:
        with pytest.raises(InvalidTransitionError):
            check_transition(*bad)
    assert {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED} == TERMINAL
    assert is_terminal(OrderStatus.EXPIRED) and not is_terminal(OrderStatus.NEW)


# ----------------------------------------------------------------------------- planner
def test_plan_from_cash_respects_buffer_and_lots():
    plan = plan_rebalance([tw(NB, "0.5"), tw(LOT, "0.3")], acct("1000000"), PRICES)
    by = {i.instrument.symbol: i for i in plan.intents}
    assert by["NIFTYBEES"].quantity == 1750  # 980000*0.5/280
    assert by["LOTTY"].quantity == 2925      # floor(2940) to lot 25
    assert all(i.side is Side.BUY for i in plan.intents)
    assert plan.investable == Decimal("980000.00")
    assert plan.estimated_cash_after > 0


def test_diff_against_positions_and_liquidation_sells_first():
    positions = [Position(NB, 2000, Decimal("250")), Position(GB, 100, Decimal("55"))]
    account = acct("500000", positions, equity="1066000")
    plan = plan_rebalance([tw(NB, "0.5")], account, PRICES)
    assert [(i.instrument.symbol, i.side, i.quantity) for i in plan.intents] == [
        ("GOLDBEES", Side.SELL, 100), ("NIFTYBEES", Side.SELL, 135)]
    assert plan.intents[0].target_quantity == 0
    keep = plan_rebalance([tw(NB, "0.5")], account, PRICES, config=PlannerConfig(liquidate_unlisted=False))
    assert [i.instrument.symbol for i in keep.intents] == ["NIFTYBEES"]


def test_min_notional_skip_but_full_exit_allowed():
    positions = [Position(NB, 3500, Decimal("280")), Position(GB, 1, Decimal("60"))]
    account = acct("20000", positions)
    cfg = PlannerConfig(min_notional=Decimal("5000"), cash_buffer=Decimal("0"))
    plan = plan_rebalance([tw(NB, "0.982")], account, PRICES, config=cfg)
    assert [(i.instrument.symbol, i.side, i.quantity) for i in plan.intents] == [("GOLDBEES", Side.SELL, 1)]
    assert any("below minimum" in s.reason for s in plan.skipped)
    strict = PlannerConfig(min_notional=Decimal("5000"), cash_buffer=Decimal("0"),
                           full_exit_ignores_min_notional=False)
    assert plan_rebalance([tw(NB, "0.982")], account, PRICES, config=strict).intents == ()


def test_buys_scaled_to_available_cash():
    account = acct("100000", (), equity="1000000")  # equity marked high but little cash
    plan = plan_rebalance([tw(NB, "0.4"), tw(GB, "0.4")], account, PRICES)
    spent = sum(i.notional for i in plan.intents)
    assert spent <= Decimal("100000")
    assert all("scaled" in i.reason for i in plan.intents)
    assert plan.estimated_cash_after >= 0


def test_missing_price_skips_and_holds():
    plan = plan_rebalance([tw(NB, "0.5"), tw(Instrument("ZZZ", Market.IN, "NSE", "INR"), "0.1")],
                          acct("100000"), PRICES)
    assert [i.instrument.symbol for i in plan.intents] == ["NIFTYBEES"]
    assert plan.skipped[0].symbol == "ZZZ"


@pytest.mark.parametrize("targets,kwargs", [
    ([tw(NB, "-0.1")], {}),
    ([tw(NB, "0.7"), tw(GB, "0.4")], {}),
    ([tw(NB, "0.1"), tw(GB, "0.1", strategy="other")], {}),
    ([tw(NB, "0.1"), tw(NB, "0.1")], {}),
    ([tw(SPY, "0.1")], {}),
    ([tw(NB, "0.1"), tw(GB, "0.1", as_of=D + timedelta(days=1))], {}),
    ([tw(NB, "0.1")], {"strategy_id": "other"}),
])
def test_planner_validation(targets, kwargs):
    with pytest.raises(ValueError):
        plan_rebalance(targets, acct("100000"), PRICES, **kwargs)


def test_planner_requires_positive_equity_and_valid_config():
    with pytest.raises(ValueError):
        plan_rebalance([tw(NB, "0.1")], acct("0"), PRICES)
    with pytest.raises(ValueError):
        PlannerConfig(cash_buffer=Decimal("1"))


def test_empty_targets_liquidate_everything_when_strategy_given():
    account = acct("0", [Position(NB, 10, Decimal("280"))])
    plan = plan_rebalance([], account, PRICES, strategy_id="momo", as_of=D)
    assert [(i.side, i.quantity) for i in plan.intents] == [(Side.SELL, 10)]


def test_client_order_ids_are_deterministic_and_safe():
    a = make_client_order_id("Momo v2/IN", D, "M&M", Side.BUY, 10)
    assert a == make_client_order_id("Momo v2/IN", D, "M&M", Side.BUY, 10)
    assert a != make_client_order_id("Momo v2/IN", D, "M&M", Side.BUY, 11)
    assert a != make_client_order_id("Momo v2/IN", D, "M&M", Side.BUY, 10, run_tag="r2")
    assert a.startswith("Momov2IN-20261109-B-MM-") and len(a) <= 64
    p1 = plan_rebalance([tw(NB, "0.5")], acct("100000"), PRICES)
    p2 = plan_rebalance([tw(NB, "0.5")], acct("100000"), PRICES)
    assert p1.plan_hash == p2.plan_hash
