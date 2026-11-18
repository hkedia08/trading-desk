"""Packaged PAPER wiring: the sleeve-mix changeover at the November 2026 month-end rebalance
(docs/decisions/2026-11-strategy-mix.md), through the real pipeline (strategies -> planner -> risk -> fills).

* sessions before 2026-11-30 run the old mix exactly as before: no orders mid-month, and the new sleeves
  (which hold none of their own symbols) never trigger their initial-build rule;
* the 2026-11-30 signal (last NSE/NYSE session of November) produces the transition orders;
* a mid-December session produces no orders.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from trading_system.core.models import Market, Side
from trading_system.strategies.instruments import INDIA_DEFENSIVE, INDIA_ETF_RISK, US_DEFENSIVE, US_ETF_RISK

from .harness import Harness, weights

CHANGEOVER = date(2026, 11, 30)
BUILD, FILL, MID_NOV, MID_DEC = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 17), date(2026, 12, 15)
INDEX = {Market.IN: "NIFTYBEES", Market.US: "SPY"}
ROTATION = {Market.IN: {*INDIA_ETF_RISK, INDIA_DEFENSIVE}, Market.US: {*US_ETF_RISK, US_DEFENSIVE}}


def _orders_on(h: Harness, session: date) -> list:
    store = h.oms_store()
    try:
        return [o for o in store.orders() if o.order.created_at.date() == session]
    finally:
        store.close()


@pytest.mark.parametrize("market", [Market.IN, Market.US])
def test_changeover_only_at_the_november_month_end(tmp_path: Path, market: Market) -> None:
    h = Harness(tmp_path, market)
    assert max(s for s in h.fx.sessions if (s.year, s.month) == (2026, 11)) == CHANGEOVER

    built = h.run(BUILD)
    assert built.status == "succeeded" and built.summary["orders_sent"] > 0
    diag = h.last_components.strategies[0].last_diagnostics  # type: ignore[union-attr]
    assert diag["regime"]["effective_until"] == CHANGEOVER.isoformat()
    assert h.run(FILL).status == "succeeded"
    broker = h.broker()
    before = {p.instrument.symbol: p.quantity for p in broker.get_account().positions}
    broker.close()
    rotation_held = (set(before) & ROTATION[market]) - {INDEX[market]}
    assert rotation_held, "the old mix holds ETF-rotation positions"

    mid = h.run(MID_NOV)
    assert mid.status == "succeeded", mid
    assert mid.summary.get("targets", 0) == 0 and mid.summary.get("orders_planned", 0) == 0
    diag = h.last_components.strategies[0].last_diagnostics  # type: ignore[union-attr]
    assert diag["due"] is False and diag["regime"]["sleeves"] == (
        {"in_momentum": "0.5", "in_etf_dual_momentum": "0.5"} if market is Market.IN
        else {"us_core_satellite": "0.5", "us_etf_dual_momentum": "0.5"})

    out = h.run(CHANGEOVER)
    assert out.status == "succeeded", out
    diag = h.last_components.strategies[0].last_diagnostics  # type: ignore[union-attr]
    assert diag["changeover"] is True and diag["regime"]["effective_from"] == CHANGEOVER.isoformat()
    assert diag["allocations"] == ({"in_momentum": "0.5", "in_buy_hold": "0.5"} if market is Market.IN
                                   else {"us_core_satellite": "1.0"})
    orders = _orders_on(h, CHANGEOVER)
    sells = {o.order.instrument.symbol: o.order.quantity for o in orders if o.order.side is Side.SELL}
    buys = {o.order.instrument.symbol for o in orders if o.order.side is Side.BUY}
    for symbol in rotation_held:  # every ETF-rotation holding is sold in full
        assert sells.get(symbol) == before[symbol], (symbol, sells)
    assert INDEX[market] in buys
    assert not (buys & ROTATION[market]) - {INDEX[market]}

    assert h.run(h.sessions_after(CHANGEOVER, 1)[0]).status == "succeeded"  # fills at the December open
    broker = h.broker()
    account = broker.get_account()
    w = weights(broker)
    broker.close()
    assert not set(w) & ROTATION[market] - {INDEX[market]}
    # fully reinvested (risk R1 caps + same-open sell credit): index ~50% / ~80%, cash near the 2% buffer
    low, high = (Decimal("0.46"), Decimal("0.51")) if market is Market.IN else (Decimal("0.76"), Decimal("0.81"))
    assert low < w[INDEX[market]] < high, w[INDEX[market]]
    assert account.cash / account.equity < Decimal("0.05")

    dec = h.run(MID_DEC)
    assert dec.status == "succeeded", dec
    assert dec.summary.get("targets", 0) == 0 and dec.summary.get("orders_planned", 0) == 0

