"""Table-driven tests for every pre-trade rule, including exact boundaries."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from risk_testkit import INFY, NOW, SPY, TCS, Env, deep_merge, position, reasons_text

from trading_system.core.models import (
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Side,
    TradingMode,
)

UTC = UTC
ITC = Instrument("ITC", Market.IN, "NSE", "INR")


def approved(decision) -> bool:
    return decision.approved and decision.adjusted_quantity is None


# ------------------------------------------------------------------ happy path

def test_clean_order_is_approved_with_reason():
    env = Env()
    decision = env.check()
    assert approved(decision)
    assert decision.reasons and decision.reasons[0].startswith("approved")


# ------------------------------------------------------------------ mode

def test_live_mode_blocked_by_default():
    env = Env()
    d = env.check(env.order(mode=TradingMode.LIVE), env.account(mode=TradingMode.LIVE))
    assert not d.approved and "LIVE orders are not allowed" in reasons_text(d)


def test_live_mode_allowed_only_when_configured():
    env = Env({"allowed_modes": ["PAPER", "LIVE"]})
    assert env.check(env.order(mode=TradingMode.LIVE), env.account(mode=TradingMode.LIVE)).approved


def test_order_and_account_mode_must_match():
    env = Env()
    d = env.check(env.order(mode=TradingMode.PAPER), env.account(mode=TradingMode.SANDBOX))
    assert not d.approved and "!= account mode" in reasons_text(d)


# ------------------------------------------------------------------ order sanity

LOT10 = Instrument("LOTX", Market.IN, "NSE", "INR", lot_size=10)


@pytest.mark.parametrize("qty,limit,instrument,expected", [
    (0, "100", INFY, "quantity must be positive"),
    (-5, "100", INFY, "quantity must be positive"),
    (15, "100", LOT10, "not a multiple of lot size"),
    (10, None, INFY, "LIMIT order needs a positive limit_price"),
    (10, "0", INFY, "LIMIT order needs a positive limit_price"),
    (10, "100.005", INFY, "tick size"),
])
def test_order_sanity_rejections(qty, limit, instrument, expected):
    env = Env()
    env.prices["LOTX"] = Decimal("100")
    d = env.check(env.order(qty=qty, limit=limit, instrument=instrument))
    assert not d.approved and expected in reasons_text(d)


def test_lot_multiple_accepted():
    env = Env()
    env.prices["LOTX"] = Decimal("100")
    assert env.check(env.order(qty=20, instrument=LOT10)).approved


def test_market_order_with_limit_price_rejected():
    env = Env()
    order = Order("m1", "s1", INFY, Side.BUY, 10, OrderType.MARKET, Decimal("100"), NOW, TradingMode.PAPER)
    d = env.check(order)
    assert not d.approved and "must not carry a limit_price" in reasons_text(d)


def test_empty_strategy_rejected():
    env = Env()
    d = env.check(env.order(strategy=" "))
    assert not d.approved and "strategy_id is empty" in reasons_text(d)


def test_market_without_config_rejected():
    from risk_testkit import BASE, deep_merge

    from trading_system.risk import DefaultRiskEngine, parse_config
    data = deep_merge(BASE, {})
    del data["markets"]["US"]
    env = Env(now=_at(2026, 11, 9, 15, 0))
    engine = DefaultRiskEngine(parse_config(data), clock=lambda: env.now, fx_rate=lambda a, b: Decimal("85"))
    d = engine.check(env.order(instrument=SPY, limit="500"), env.account(), env.prices)
    assert not d.approved and "no market configuration for US" in reasons_text(d)


# ------------------------------------------------------------------ restricted list

@pytest.mark.parametrize("blocked,allowed,side,held,ok", [
    (["INFY"], None, Side.BUY, 0, False),
    (["in:infy"], None, Side.BUY, 0, False),
    (["US:INFY"], None, Side.BUY, 0, True),
    (["INFY"], None, Side.SELL, 10, True),
    ([], ["TCS"], Side.BUY, 0, False),
    ([], ["INFY"], Side.BUY, 0, True),
    ([], ["TCS"], Side.SELL, 10, True),
])
def test_restricted_symbols(blocked, allowed, side, held, ok):
    env = Env({"restricted": {"blocked": blocked, "allowed": allowed}})
    positions = (position(INFY, held),) if held else ()
    d = env.check(env.order(side=side), env.account(positions=positions))
    assert d.approved is ok
    if not ok:
        assert "restricted:" in reasons_text(d)


def test_blocked_sell_rejected_when_reducing_sells_disallowed():
    env = Env({"restricted": {"blocked": ["INFY"], "allow_reducing_sells": False}})
    d = env.check(env.order(side=Side.SELL), env.account(positions=(position(INFY, 10),)))
    assert not d.approved and "blocked list" in reasons_text(d)


# ------------------------------------------------------------------ market hours

def _at(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize("now,order_type,ok,expected", [
    (_at(2026, 11, 9, 3, 45), OrderType.LIMIT, True, None),                  # 09:15 IST open, inclusive
    (_at(2026, 11, 9, 3, 44, 59), OrderType.LIMIT, False, "outside the"),
    (_at(2026, 11, 9, 9, 59, 59), OrderType.MARKET, True, None),             # 15:29:59 IST
    (_at(2026, 11, 9, 10, 0), OrderType.LIMIT, False, "outside the"),        # 15:30 close, exclusive
    (_at(2026, 11, 7, 5, 0), OrderType.LIMIT, False, "non-trading day"),     # Saturday
    (_at(2026, 11, 9, 3, 38), OrderType.MOO, True, None),                    # 09:08 IST: exactly 7 min lead
    (_at(2026, 11, 9, 3, 38, 1), OrderType.MOO, False, "MOO cutoff passed"),
    (_at(2026, 11, 9, 5, 0), OrderType.MOO, False, "session is open"),
    (_at(2026, 11, 9, 1, 0), OrderType.MOO, True, None),                     # 06:30 IST pre-market
    (_at(2026, 11, 6, 10, 30), OrderType.MOO, True, None),                   # Friday 16:00 IST -> Monday
])
def test_india_market_hours(now, order_type, ok, expected):
    env = Env(now=now)
    limit = "100.00" if order_type is OrderType.LIMIT else None
    d = env.check(env.order(order_type=order_type, limit=limit, created=now))
    assert d.approved is ok, d.reasons
    if expected:
        assert expected in reasons_text(d)


def test_moo_max_lead_hours():
    friday_evening = _at(2026, 11, 6, 10, 30)
    env = Env({"markets": {"IN": {"moo_max_lead_hours": "24"}}}, now=friday_evening)
    d = env.check(env.order(order_type=OrderType.MOO, limit=None))
    assert not d.approved and "lead" in reasons_text(d)


def test_moo_during_session_when_allowed():
    env = Env({"markets": {"IN": {"allow_moo_during_session": True}}})
    assert env.check(env.order(order_type=OrderType.MOO, limit=None)).approved


def test_configured_holiday_closes_market():
    env = Env({"markets": {"IN": {"holidays": ["2026-11-09"]}}})
    d = env.check()
    assert not d.approved and "non-trading day" in reasons_text(d)


def test_trading_day_hook_is_consulted():
    calls: list[tuple[Market, date]] = []

    def hook(market: Market, d: date) -> bool:
        calls.append((market, d))
        return False

    env = Env(trading_day=hook)
    d = env.check()
    assert not d.approved and calls and calls[0] == (Market.IN, date(2026, 11, 9))


def test_weekend_special_session_follows_the_exchange_calendar():
    from datetime import time

    from trading_system.risk import MarketClock

    saturday = date(2026, 11, 7)
    cfg = Env().config.markets[Market.IN]

    def calendar(market: Market, d: date) -> bool:
        return d.weekday() < 5 or d == saturday  # e.g. a Budget-day Saturday session

    def hours(market: Market, d: date) -> tuple[time, time] | None:
        return (time(14, 20), time(16, 15)) if d == saturday else None

    friday_evening = _at(2026, 11, 6, 13, 30)  # 19:00 IST
    plain = MarketClock(Market.IN, cfg)
    assert not plain.is_trading_day(saturday)  # no calendar: configured weekdays only
    assert plain.next_open(friday_evening).date() == date(2026, 11, 9)
    clock = MarketClock(Market.IN, cfg, calendar, hours)
    assert clock.is_trading_day(saturday) and not clock.is_trading_day(date(2026, 11, 8))
    # MOO orders now book against the session the paper replay will fill them in, at its real hours
    assert clock.next_open(friday_evening) == datetime(2026, 11, 7, 14, 20, tzinfo=clock.tz)
    assert clock.in_session(_at(2026, 11, 7, 9, 0)) and not clock.in_session(_at(2026, 11, 7, 4, 0))
    assert MarketClock(Market.IN, cfg, calendar).session(saturday)[0].time() == cfg.session_open
    # a configured holiday still closes the day whatever the calendar says
    closed = cfg.model_copy(update={"holidays": [saturday]})
    assert not MarketClock(Market.IN, closed, calendar, hours).is_trading_day(saturday)


def test_enforce_hours_disabled():
    late = _at(2026, 11, 9, 16, 30)
    env = Env({"markets": {"IN": {"enforce_hours": False}}}, now=late)
    assert env.check().approved


@pytest.mark.parametrize("now,ok", [
    (_at(2026, 11, 9, 14, 30), True),       # 09:30 EST (after DST ended)
    (_at(2026, 11, 9, 14, 29), False),
    (_at(2026, 7, 6, 13, 30), True),        # 09:30 EDT
    (_at(2026, 7, 6, 13, 29), False),
    (_at(2026, 7, 6, 19, 59), True),        # 15:59 EDT
    (_at(2026, 7, 6, 20, 0), False),
])
def test_us_market_hours_respect_dst(now, ok):
    env = Env(now=now)
    d = env.check(env.order(instrument=SPY, limit="500.00"), env.account(currency="USD", cash=100000))
    assert d.approved is ok, d.reasons


# ------------------------------------------------------------------ stale orders / clock skew

@pytest.mark.parametrize("offset_s,ok,expected", [
    (-300, True, None), (-301, False, "stale order"), (60, True, None), (61, False, "clock skew"),
])
def test_order_age_and_skew(offset_s, ok, expected):
    env = Env()
    d = env.check(env.order(created=NOW + timedelta(seconds=offset_s)))
    assert d.approved is ok
    if expected:
        assert expected in reasons_text(d)


def test_backtest_mode_uses_order_time():
    env = Env(now=_at(2030, 1, 1))
    old = _at(2026, 11, 9, 5, 0)
    d = env.check(env.order(created=old, mode=TradingMode.BACKTEST), env.account(mode=TradingMode.BACKTEST))
    assert d.approved, d.reasons


# ------------------------------------------------------------------ duplicates

def test_duplicate_client_order_id_rejected():
    env = Env()
    assert env.check(env.order(cid="dup")).approved
    d = env.check(env.order(cid="dup"))
    assert not d.approved and "already approved" in reasons_text(d)


def test_rejected_client_order_id_can_be_retried():
    env = Env()
    assert not env.check(env.order(cid="retry", qty=0)).approved
    assert env.check(env.order(cid="retry", qty=10)).approved


@pytest.mark.parametrize("elapsed,ok", [(0, False), (300, False), (301, True)])
def test_identical_order_within_window(elapsed, ok):
    env = Env({"limits": {"duplicate_window_seconds": 300}})
    assert env.check(env.order(cid="a")).approved
    env.now = NOW + timedelta(seconds=elapsed)
    d = env.check(env.order(cid="b", created=env.now))
    assert d.approved is ok
    if not ok:
        assert "identical order" in reasons_text(d)


def test_different_quantity_is_not_a_duplicate():
    env = Env({"limits": {"duplicate_window_seconds": 300}})
    assert env.check(env.order(qty=10)).approved
    assert env.check(env.order(qty=11)).approved


# ------------------------------------------------------------------ price & collar

@pytest.mark.parametrize("prices,expected", [
    ({}, "no positive reference price"),
    ({"INFY": Decimal("0")}, "no positive reference price"),
])
def test_missing_reference_price(prices, expected):
    env = Env()
    d = env.check(prices=prices)
    assert not d.approved and expected in reasons_text(d)


@pytest.mark.parametrize("limit,side,ok", [
    ("105.00", Side.BUY, True), ("105.01", Side.BUY, False),
    ("95.00", Side.BUY, True), ("94.99", Side.BUY, False),
    ("95.00", Side.SELL, True), ("94.99", Side.SELL, False),
])
def test_price_collar_boundaries(limit, side, ok):
    env = Env()
    d = env.check(env.order(qty=1, limit=limit, side=side), env.account(positions=(position(INFY, 10),)))
    assert d.approved is ok
    if not ok:
        assert "price collar" in reasons_text(d)


def test_market_qualified_price_key_takes_precedence():
    env = Env()
    d = env.check(prices={"INFY": Decimal("1"), "IN:INFY": Decimal("100")})
    assert d.approved


# ------------------------------------------------------------------ order notional

@pytest.mark.parametrize("qty,ok", [(100, True), (101, False)])
def test_order_notional_pct_equity(qty, ok):
    env = Env({"limits": {"max_order_pct_equity": "0.01"}})
    d = env.check(env.order(qty=qty))
    assert d.approved is ok
    if not ok:
        assert "order notional" in reasons_text(d)


@pytest.mark.parametrize("qty,ok", [(50, True), (51, False)])
def test_order_notional_absolute_market_cap(qty, ok):
    env = Env({"markets": {"IN": {"max_order_notional": "5000"}}})
    assert env.check(env.order(qty=qty)).approved is ok


def test_order_notional_applies_to_sells():
    env = Env({"markets": {"IN": {"max_order_notional": "5000"}}})
    d = env.check(env.order(qty=51, side=Side.SELL), env.account(positions=(position(INFY, 100),)))
    assert not d.approved and "order notional" in reasons_text(d)


# ------------------------------------------------------------------ orders per day

def test_max_orders_per_day_and_rollover():
    env = Env({"limits": {"max_orders_per_day": 3}})
    for _ in range(3):
        assert env.check().approved
    d = env.check()
    assert not d.approved and "order count" in reasons_text(d)
    env.now = NOW + timedelta(days=1)
    assert env.check(env.order(created=env.now)).approved


# ------------------------------------------------------------------ turnover

def test_daily_turnover_boundary_counts_buys_and_sells():
    env = Env({"limits": {"max_turnover_pct_per_day": "0.01"}})  # 10_000 on 1_000_000
    acct = env.account(cash=990_000, positions=(position(INFY, 100),))
    assert env.check(env.order(qty=60), acct).approved
    assert env.check(env.order(qty=40, side=Side.SELL), acct).approved
    d = env.check(env.order(qty=1), acct)
    assert not d.approved and "turnover" in reasons_text(d)


# ------------------------------------------------------------------ position weight

@pytest.mark.parametrize("held,qty,ok", [(0, 1000, True), (0, 1001, False), (500, 500, True), (500, 501, False)])
def test_position_weight_boundaries(held, qty, ok):
    env = Env({"limits": {"max_position_weight": "0.10"}})
    positions = (position(INFY, held),) if held else ()
    acct = env.account(cash=1_000_000 - 100 * held, positions=positions)
    d = env.check(env.order(qty=qty), acct)
    assert d.approved is ok
    if not ok:
        assert "position weight" in reasons_text(d)


def test_position_weight_includes_pending_buys():
    env = Env({"limits": {"max_position_weight": "0.10"}})
    assert env.check(env.order(qty=1000)).approved
    d = env.check(env.order(qty=1))
    assert not d.approved and "position weight" in reasons_text(d)


def test_sells_never_blocked_by_position_weight():
    env = Env({"limits": {"max_position_weight": "0.10"}})
    acct = env.account(cash=0, positions=(position(INFY, 10_000),))
    assert env.check(env.order(qty=100, side=Side.SELL), acct).approved


@pytest.mark.parametrize("overrides,qty,ok", [
    ({"IN:INFY": "0.40"}, 4000, True), ({"IN:INFY": "0.40"}, 4001, False),
    ({"INFY": "0.40"}, 4000, True), ({"INFY": "0.40", "IN:INFY": "0.05"}, 501, False),
    ({"US:INFY": "0.40"}, 1001, False),
])
def test_position_weight_overrides_per_symbol(overrides, qty, ok):
    env = Env({"limits": {"max_position_weight": "0.10", "max_order_pct_equity": "1",
                          "position_weight_overrides": overrides}})
    d = env.check(env.order(qty=qty))
    assert d.approved is ok, reasons_text(d)
    if not ok:
        assert "position weight" in reasons_text(d)


def test_position_weight_override_validation():
    with pytest.raises(Exception, match="position_weight_overrides"):
        Env({"limits": {"position_weight_overrides": {"IN:INFY": "1.5"}}})


# ------------------------------------------------------------------ gross exposure

@pytest.mark.parametrize("qty,ok", [(5000, True), (5001, False)])
def test_gross_exposure_cap(qty, ok):
    env = Env({"limits": {"max_gross_exposure": "0.5"}})
    d = env.check(env.order(qty=qty))
    assert d.approved is ok
    if not ok:
        assert "gross exposure" in reasons_text(d)


def test_gross_exposure_includes_existing_positions():
    env = Env({"limits": {"max_gross_exposure": "0.5"}})
    acct = env.account(cash=600_000, positions=(position(TCS, 4000),))  # 40% invested
    assert env.check(env.order(qty=1000), acct).approved
    assert not env.check(env.order(qty=1), acct).approved


# ------------------------------------------------------------------ cash & fees

@pytest.mark.parametrize("cash,qty,fees,ok", [
    (1000, 10, {}, True),
    (1000, 11, {}, False),
    (1000, 10, {"buy_bps": "10"}, False),          # 1000 + 1.00 fee
    (1001, 10, {"buy_bps": "10"}, True),
    (905, 9, {"min_per_order": "5"}, True),        # 900 + 5 minimum fee
    (904.99, 9, {"min_per_order": "5"}, False),
    (1020, 10, {"buy_fixed": "20"}, True),
])
def test_cash_sufficiency_includes_fees(cash, qty, fees, ok):
    env = Env({"markets": {"IN": {"fees": fees}}})
    acct = env.account(cash=cash, positions=(position(TCS, 9990),))
    d = env.check(env.order(qty=qty), acct)
    assert d.approved is ok, d.reasons
    if not ok:
        assert "cash:" in reasons_text(d)


def test_cash_buffer_is_respected():
    env = Env({"limits": {"cash_buffer_pct": "0.001"}})  # 1000 on 1_000_000 equity
    acct = env.account(cash=2000, positions=(position(TCS, 9980),))
    assert env.check(env.order(qty=10), acct).approved
    assert not env.check(env.order(qty=1), acct).approved


def test_market_order_buffer_used_for_cash():
    env = Env({"limits": {"market_order_price_buffer_pct": "0.02"}})
    rich = env.account(cash=1020, positions=(position(TCS, 9990),))
    poor = env.account(cash=1019, positions=(position(TCS, 9990),))
    assert env.check(env.order(qty=10, order_type=OrderType.MARKET, limit=None), rich).approved
    assert not env.check(env.order(qty=10, order_type=OrderType.MARKET, limit=None), poor).approved


def test_cash_reservations_accumulate_and_release():
    env = Env()
    acct = env.account(cash=2000, positions=(position(TCS, 9980),))
    first = env.order(qty=10)
    assert env.check(first, acct).approved
    assert env.check(env.order(qty=10), acct).approved
    assert not env.check(env.order(qty=1), acct).approved
    env.engine.on_order_closed(first.client_order_id, OrderStatus.CANCELLED)
    assert env.check(env.order(qty=10), acct).approved


def test_partial_fill_releases_part_of_reservation():
    from trading_system.core.models import Fill
    env = Env()
    acct = env.account(cash=1000, positions=(position(TCS, 9990),))
    first = env.order(qty=10)
    assert env.check(first, acct).approved
    env.engine.on_fill(Fill(first.client_order_id, "b1", INFY, Side.BUY, 4, Decimal("100"), Decimal("0"), NOW))
    assert env.check(env.order(qty=4), acct).approved
    assert not env.check(env.order(qty=1), acct).approved


def test_on_order_closed_rejects_non_terminal_status():
    env = Env()
    with pytest.raises(ValueError):
        env.engine.on_order_closed("x", OrderStatus.SUBMITTED)


def test_stale_open_orders_block_until_reconciled():
    env = Env({"paths": {"stale_order_hours": 1}})
    acct = env.account(cash=1000, positions=(position(TCS, 9990),))
    first = env.order(qty=10)
    assert env.check(first, acct).approved
    env.now = NOW + timedelta(hours=1, seconds=1)
    fresh = env.account(cash=1000, positions=(position(TCS, 9990),))
    d = env.check(env.order(qty=1, side=Side.SELL, instrument=TCS, created=env.now), fresh)
    assert not d.approved and "reconciliation required" in reasons_text(d)
    env.engine.on_order_closed(first.client_order_id, OrderStatus.EXPIRED)
    assert env.check(env.order(qty=10, created=env.now), fresh).approved


@pytest.mark.parametrize("age_s,ok", [(300, True), (301, False), (-60, True), (-61, False)])
def test_account_snapshot_freshness(age_s, ok):
    env = Env()
    acct = env.account()
    from dataclasses import replace
    d = env.check(account=replace(acct, as_of=NOW - timedelta(seconds=age_s)))
    assert d.approved is ok
    if not ok:
        assert "account snapshot" in reasons_text(d)


def test_naive_account_snapshot_rejected():
    from dataclasses import replace
    env = Env()
    d = env.check(account=replace(env.account(), as_of=datetime(2026, 11, 9, 5, 0)))
    assert not d.approved and "timezone-aware" in reasons_text(d)


def test_backtest_skips_snapshot_freshness():
    from dataclasses import replace
    env = Env(now=_at(2030, 1, 1))
    acct = replace(env.account(mode=TradingMode.BACKTEST), as_of=_at(2020, 1, 1))
    assert env.check(env.order(mode=TradingMode.BACKTEST, created=NOW), acct).approved


@pytest.mark.parametrize("overrides,kwargs,ok", [
    ({}, {}, False),
    ({}, {"trading_day": lambda m, d: True}, True),
    ({"markets": {"IN": {"holidays": ["2026-11-10"]}}}, {}, True),
    ({"markets": {"IN": {"holidays": ["2025-11-10"]}}}, {}, False),
    ({"markets": {"IN": {"enforce_hours": False}}}, {}, True),
])
def test_calendar_required_in_paper_mode(overrides, kwargs, ok):
    env = Env({"require_calendar_in": ["PAPER", "SANDBOX", "LIVE"], **overrides}, **kwargs)
    d = env.check()
    assert d.approved is ok
    if not ok:
        assert "calendar:" in reasons_text(d)


def test_calendar_not_required_for_backtest():
    env = Env({"require_calendar_in": ["PAPER", "LIVE"]})
    assert env.check(env.order(mode=TradingMode.BACKTEST), env.account(mode=TradingMode.BACKTEST)).approved


def test_order_count_uses_exchange_session_day():
    """A U.S. session spans midnight IST; both orders belong to the same NYSE day."""
    before = _at(2026, 11, 9, 18, 25)   # 23:55 IST, 13:25 EST
    after = _at(2026, 11, 9, 18, 35)    # 00:05 IST next day, 13:35 EST
    env = Env({"limits": {"max_orders_per_day": 1}}, now=before)
    usd = dict(currency="USD", cash=100_000)
    assert env.check(env.order(instrument=SPY, limit="500.00"), env.account(**usd)).approved
    env.now = after
    d = env.check(env.order(instrument=SPY, limit="500.00", created=after), env.account(**usd))
    assert not d.approved and "order count" in reasons_text(d)


def test_order_count_is_per_market():
    env = Env({"limits": {"max_orders_per_day": 1}}, now=_at(2026, 11, 9, 9, 0),
              fx_rate=lambda a, b: Decimal("85"))
    assert env.check(env.order(created=env.now)).approved
    env.now = _at(2026, 11, 9, 15, 0)
    assert env.check(env.order(instrument=SPY, limit="500.00", created=env.now)).approved


@pytest.mark.parametrize("lead_hours,ok", [("66", False), ("66.5", True)])
def test_moo_lead_uses_elapsed_time_across_dst(lead_hours, ok):
    friday_close = _at(2026, 10, 30, 20, 0)   # 16:00 EDT; DST ends Sun 1 Nov; Monday open 14:30 UTC
    env = Env({"markets": {"US": {"moo_max_lead_hours": lead_hours}}}, now=friday_close)
    d = env.check(env.order(instrument=SPY, order_type=OrderType.MOO, limit=None),
                  env.account(currency="USD", cash=100_000))
    assert d.approved is ok, d.reasons


def test_moo_orders_count_against_target_session():
    friday_evening = _at(2026, 11, 6, 12, 0)   # 17:30 IST Friday -> targets Monday 9 Nov
    env = Env({"limits": {"max_orders_per_day": 1}}, now=friday_evening)
    assert env.check(env.order(order_type=OrderType.MOO, limit=None)).approved
    env.now = _at(2026, 11, 9, 1, 0)           # Monday 06:30 IST pre-market, same target session
    d = env.check(env.order(order_type=OrderType.MOO, limit=None, created=env.now))
    assert not d.approved and "2026-11-09" in reasons_text(d)


def test_moo_calendar_must_cover_target_session_year():
    new_year_eve = _at(2026, 12, 31, 12, 0)    # Thursday 17:30 IST -> next open in 2027
    env = Env({"require_calendar_in": ["PAPER"], "markets": {"IN": {"holidays": ["2026-12-25"]}}},
              now=new_year_eve)
    d = env.check(env.order(order_type=OrderType.MOO, limit=None))
    assert not d.approved and "holiday calendar for 2027" in reasons_text(d)


def test_negative_cash_blocks_buys_but_not_sells():
    env = Env()
    acct = env.account(cash=-1, positions=(position(INFY, 10),), equity=999)
    assert "margin is not permitted" in reasons_text(env.check(env.order(qty=1), acct))
    assert env.check(env.order(qty=1, side=Side.SELL), acct).approved


def test_non_positive_equity_rejected():
    env = Env()
    d = env.check(account=env.account(cash=0, equity=0))
    assert not d.approved and "non-positive equity" in reasons_text(d)


# ------------------------------------------------------------------ no shorting

@pytest.mark.parametrize("held,qty,ok", [(0, 1, False), (10, 10, True), (10, 11, False)])
def test_no_shorting(held, qty, ok):
    env = Env()
    positions = (position(INFY, held),) if held else ()
    d = env.check(env.order(qty=qty, side=Side.SELL), env.account(positions=positions))
    assert d.approved is ok
    if not ok:
        assert "no shorting" in reasons_text(d)


def test_pending_sells_reduce_available_quantity():
    env = Env()
    acct = env.account(positions=(position(INFY, 10),))
    assert env.check(env.order(qty=6, side=Side.SELL), acct).approved
    d = env.check(env.order(qty=5, side=Side.SELL), acct)
    assert not d.approved and "pending sells 6" in reasons_text(d)


def test_short_position_in_snapshot_fails_closed():
    env = Env()
    d = env.check(account=env.account(positions=(position(INFY, -5),), equity=1_000_000))
    assert not d.approved and "risk engine error" in reasons_text(d)


# ------------------------------------------------------------------ strategy allocation

def test_unknown_strategy_rejected():
    env = Env({"strategies": {"allocations": {"s1": "0.1"}}})
    d = env.check(env.order(strategy="s2"))
    assert not d.approved and "no capital allocation" in reasons_text(d)


def test_unknown_strategy_allowed_when_not_required():
    env = Env({"strategies": {"allocations": {"s1": "0.1"}, "require_known_strategy": False}})
    assert env.check(env.order(strategy="s2", qty=5000)).approved


@pytest.mark.parametrize("qty,ok", [(1000, True), (1001, False)])
def test_strategy_allocation_cap(qty, ok):
    env = Env({"strategies": {"allocations": {"s1": "0.1"}}})
    d = env.check(env.order(qty=qty))
    assert d.approved is ok
    if not ok:
        assert "strategy allocation" in reasons_text(d)


def test_strategy_book_tracks_fills():
    from trading_system.core.models import Fill
    env = Env({"strategies": {"allocations": {"s1": "0.1", "s2": "0.5"}}})
    first = env.order(qty=600)
    assert env.check(first).approved
    env.engine.on_fill(Fill(first.client_order_id, "b1", INFY, Side.BUY, 600, Decimal("100"), Decimal("0"), NOW))
    acct = env.account(cash=940_000, positions=(position(INFY, 600),))
    assert env.check(env.order(qty=400), acct).approved
    assert not env.check(env.order(qty=1), acct).approved
    assert env.check(env.order(qty=1000, strategy="s2"), acct).approved


def test_unattributed_holdings_block_buys_until_attributed():
    env = Env({"strategies": {"allocations": {"s1": "0.5", "s2": "0.5"}}})
    acct = env.account(cash=990_000, positions=(position(INFY, 100),))
    d = env.check(env.order(instrument=TCS), acct)
    assert not d.approved and "not attributed" in reasons_text(d)
    env.engine.attribute_position("acct", "s1", "IN:INFY", 100, "seed pre-existing holding", "harsh")
    assert env.check(env.order(instrument=TCS), acct).approved


@pytest.mark.parametrize("strategy,qty,ok", [("s1", 100, True), ("s1", 101, False), ("s2", 1, False)])
def test_sells_limited_to_strategy_book(strategy, qty, ok):
    env = Env({"strategies": {"allocations": {"s1": "0.5", "s2": "0.5"}}})
    env.engine.attribute_position("acct", "s1", "IN:INFY", 100, "seed pre-existing holding", "harsh")
    acct = env.account(cash=990_000, positions=(position(INFY, 100),))
    d = env.check(env.order(qty=qty, side=Side.SELL, strategy=strategy), acct)
    assert d.approved is ok
    if not ok:
        assert "no shorting" in reasons_text(d) or "strategy book" in reasons_text(d)


# ------------------------------------------------------------------ sector & concentration

@pytest.mark.parametrize("qty,ok", [(500, True), (501, False)])
def test_sector_weight_cap(qty, ok):
    env = Env({"portfolio": {"sectors": {"sector_map": {"INFY": "IT", "IN:TCS": "IT"},
                                         "max_sector_weight": "0.2"}}})
    acct = env.account(cash=850_000, positions=(position(TCS, 1500),))
    d = env.check(env.order(qty=qty), acct)
    assert d.approved is ok
    if not ok:
        assert "sector: IT" in reasons_text(d)


@pytest.mark.parametrize("qty,ok", [(500, True), (501, False)])
def test_unclassified_weight_cap(qty, ok):
    env = Env({"portfolio": {"sectors": {"sector_map": {"INFY": "IT"}, "max_unclassified_weight": "0.05"}}})
    env.prices["ITC"] = Decimal("100")
    assert env.check(env.order(qty=qty, instrument=ITC)).approved is ok


def test_max_positions():
    env = Env({"limits": {"max_positions": 2}})
    env.prices["ITC"] = Decimal("100")
    acct = env.account(cash=980_000, positions=(position(INFY, 100), position(TCS, 100)))
    d = env.check(env.order(instrument=ITC), acct)
    assert not d.approved and "max positions" in reasons_text(d)
    assert env.check(env.order(instrument=INFY), acct).approved


def test_max_positions_counts_pending_new_buys():
    env = Env({"limits": {"max_positions": 2}})
    env.prices["ITC"] = Decimal("100")
    acct = env.account(cash=990_000, positions=(position(INFY, 100),))
    assert env.check(env.order(instrument=TCS), acct).approved
    assert not env.check(env.order(instrument=ITC), acct).approved


# ------------------------------------------------------------------ min notional & FX

@pytest.mark.parametrize("qty,ok", [(9, False), (10, True)])
def test_min_order_notional(qty, ok):
    env = Env({"markets": {"IN": {"min_order_notional": "1000"}}})
    assert env.check(env.order(qty=qty)).approved is ok


@pytest.mark.parametrize("held,qty,ok", [(5, 5, True), (5, 4, False), (1, 1, True)])
def test_min_order_notional_exempts_full_exit_sells(held, qty, ok):
    # approved rule change: selling the entire position is never stranded by the minimum order size
    env = Env({"markets": {"IN": {"min_order_notional": "1000"}}})
    acct = env.account(cash=1_000_000 - 100 * held, positions=(position(INFY, held),))
    d = env.check(env.order(qty=qty, side=Side.SELL), acct)
    assert d.approved is ok
    if not ok:
        assert "min notional" in reasons_text(d)


def test_min_order_notional_full_exit_counts_pending_sells():
    env = Env({"markets": {"IN": {"min_order_notional": "300"}}})
    acct = env.account(cash=999_500, positions=(position(INFY, 5),))
    assert env.check(env.order(qty=3, side=Side.SELL), acct).approved          # 300: meets the minimum
    assert env.check(env.order(qty=2, side=Side.SELL), acct).approved          # 200: closes the rest


def test_min_order_notional_still_applies_to_small_buys_and_partial_sells():
    env = Env({"markets": {"IN": {"min_order_notional": "1000"}}})
    acct = env.account(cash=999_000, positions=(position(INFY, 10),))
    assert "min notional" in reasons_text(env.check(env.order(qty=9, side=Side.SELL), acct))
    assert "min notional" in reasons_text(env.check(env.order(qty=1), acct))


US_OPEN = _at(2026, 11, 9, 15, 0)


def test_cross_currency_without_fx_rejected():
    env = Env(now=US_OPEN)
    d = env.check(env.order(instrument=SPY, limit="500.00"))
    assert not d.approved and "fx: no USD->INR rate" in reasons_text(d)


def test_cross_currency_with_fx_uses_converted_notional():
    env = Env({"markets": {"US": {"max_order_notional": "1000"}}}, now=US_OPEN,
              fx_rate=lambda a, b: Decimal("85") if (a, b) == ("USD", "INR") else None)
    assert env.check(env.order(instrument=SPY, limit="500.00", qty=2)).approved
    d = env.check(env.order(instrument=SPY, limit="500.00", qty=3))
    assert not d.approved and "cap 85000.00" in reasons_text(d)


# ------------------------------------------------------------------ downsizing

def test_downsize_to_largest_feasible_quantity():
    env = Env({"limits": {"max_position_weight": "0.10", "allow_downsize": True}})
    d = env.check(env.order(qty=1500))
    assert d.approved and d.adjusted_quantity == 1000
    assert d.reasons[0].startswith("downsized 1500 -> 1000")


def test_downsize_respects_lot_size():
    env = Env({"limits": {"max_position_weight": "0.10", "allow_downsize": True}})
    lot7 = Instrument("LOT7", Market.IN, "NSE", "INR", lot_size=7)
    env.prices["LOT7"] = Decimal("100")
    d = env.check(env.order(qty=1505, instrument=lot7))
    assert d.approved and d.adjusted_quantity == 994


def test_downsize_records_adjusted_quantity_for_reservation():
    env = Env({"limits": {"max_position_weight": "0.10", "allow_downsize": True}})
    assert env.check(env.order(qty=1500)).adjusted_quantity == 1000
    d = env.check(env.order(qty=10))
    assert not d.approved


def test_downsize_to_zero_rejects():
    env = Env({"limits": {"allow_downsize": True}})
    d = env.check(env.order(qty=1, side=Side.SELL))
    assert not d.approved and "no shorting" in reasons_text(d)


def test_downsize_below_min_notional_rejects():
    env = Env({"limits": {"max_position_weight": "0.10", "allow_downsize": True},
               "markets": {"IN": {"min_order_notional": "200000"}}})
    d = env.check(env.order(qty=2500))
    assert not d.approved and "min notional" in reasons_text(d)


def test_gate_failures_are_never_downsized():
    env = Env({"limits": {"max_position_weight": "0.10", "allow_downsize": True},
               "restricted": {"blocked": ["INFY"]}})
    d = env.check(env.order(qty=1500))
    assert not d.approved and "restricted" in reasons_text(d) and "position weight" in reasons_text(d)


def test_all_violations_are_reported_together():
    env = Env({"limits": {"max_position_weight": "0.10", "max_gross_exposure": "0.05"}})
    d = env.check(env.order(qty=2000, limit="110.00"))
    text = reasons_text(d)
    assert not d.approved
    assert "price collar" in text and "position weight" in text and "gross exposure" in text

# ---------------------------------------------------------------- limits.credit_pending_sells

AFTER_CLOSE = datetime(2026, 11, 9, 13, 0, tzinfo=UTC)  # Monday 18:30 IST: MOO for the next open
CREDIT = {"limits": {"allow_downsize": True, "credit_pending_sells": True, "market_order_price_buffer_pct": "0.01"}}


def _rebalance_env(overrides: dict[str, Any] | None = None) -> tuple[Env, Any]:
    env = Env(deep_merge(CREDIT, overrides or {}), now=AFTER_CLOSE)
    # INR 1,000 cash + INFY 1000 x 100: switching INFY -> TCS needs the sell's proceeds.
    return env, env.account(cash=1000, positions=(position(INFY, 1000),))


def _moo(env: Env, side: Side, qty: int, instrument: Instrument, cid: str) -> Order:
    return env.order(qty=qty, side=side, order_type=OrderType.MOO, limit=None, instrument=instrument, cid=cid)


def test_same_open_sell_funds_buy():
    env, acct = _rebalance_env()
    assert env.check(_moo(env, Side.SELL, 1000, INFY, "s1"), acct).approved
    d = env.check(_moo(env, Side.BUY, 990, TCS, "b1"), acct)  # 990 x 101 = 99,990 <= 1,000 + 100,000 x 0.99
    assert d.approved and d.adjusted_quantity is None, reasons_text(d)


def test_without_the_flag_the_buy_is_cash_limited():
    env, acct = _rebalance_env({"limits": {"credit_pending_sells": False}})
    assert env.check(_moo(env, Side.SELL, 1000, INFY, "s1"), acct).approved
    d = env.check(_moo(env, Side.BUY, 990, TCS, "b1"), acct)
    assert d.approved and d.adjusted_quantity == 9  # 1,000 cash / 101


def test_rejected_sell_never_funds_buys_which_are_trimmed_to_cash():
    env, acct = _rebalance_env({"restricted": {"blocked": ["INFY"], "allow_reducing_sells": False}})
    sell = env.check(_moo(env, Side.SELL, 1000, INFY, "s1"), acct)
    assert not sell.approved
    d = env.check(_moo(env, Side.BUY, 990, TCS, "b1"), acct)
    assert d.approved and d.adjusted_quantity == 9, reasons_text(d)
    assert Decimal(9) * Decimal("101") <= acct.cash  # no negative cash


def test_credit_is_limited_to_the_sell_proceeds_after_haircut_and_fees():
    env, acct = _rebalance_env({"markets": {"IN": {"fees": {"sell_bps": "100"}}}})
    assert env.check(_moo(env, Side.SELL, 1000, INFY, "s1"), acct).approved
    # proceeds 100,000 x 0.99 - 1% fees (1,000) = 98,000; + 1,000 cash = 99,000 -> 980 x 101 = 98,980
    d = env.check(_moo(env, Side.BUY, 990, TCS, "b1"), acct)
    assert d.approved and d.adjusted_quantity == 980, reasons_text(d)


def test_no_credit_from_revoked_or_earlier_run_sells():
    env, acct = _rebalance_env()
    assert env.check(_moo(env, Side.SELL, 1000, INFY, "s1"), acct).approved
    env.engine.revoke_sell_credit("s1")  # e.g. the broker did not accept it
    assert env.check(_moo(env, Side.BUY, 990, TCS, "b1"), acct).adjusted_quantity == 9
    env, acct = _rebalance_env()
    assert env.check(_moo(env, Side.SELL, 1000, INFY, "s1"), acct).approved
    env.now = AFTER_CLOSE + timedelta(seconds=env.config.limits.max_order_age_seconds + 1)  # an earlier run
    acct = env.account(cash=1000, positions=(position(INFY, 1000),))
    assert env.check(_moo(env, Side.BUY, 990, TCS, "b2"), acct).adjusted_quantity == 9
