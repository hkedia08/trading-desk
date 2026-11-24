"""Packaged PAPER wiring: the sleeve-mix changeover at the November 2026 month-end rebalance
(docs/decisions/2026-11-strategy-mix.md), through the real pipeline (strategies -> planner -> risk -> fills).

* sessions before 2026-11-30 run the old mix exactly as before: no orders mid-month, and the new sleeves
  (which hold none of their own symbols) never trigger their initial-build rule;
* the 2026-11-30 signal (last NSE/NYSE session of November) produces the transition orders:
  - IN: 40% NIFTYBEES (in_buy_hold) + 30% in_low_vol + 30% in_momentum_v1 (SMA200 crash guard -> LIQUIDBEES);
  - US: 100% SPY (us_buy_hold), retiring both us_core_satellite and us_etf_dual_momentum (no U.S. universe fetch);
* a mid-December session produces no orders;
* the December month-end rebalance (2026-12-31) isolates per-sleeve incumbents between in_low_vol and
  in_momentum_v1 so neither sleeve's holdings pollute the other's rank-60 buffer.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from trading_system.core.models import Market, Side
from trading_system.data.errors import DataUnavailableError
from trading_system.strategies.instruments import INDIA_DEFENSIVE, INDIA_ETF_RISK, US_DEFENSIVE, US_ETF_RISK

from .harness import Harness, weights

CHANGEOVER = date(2026, 11, 30)
BUILD, FILL, MID_NOV, MID_DEC = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 17), date(2026, 12, 15)
DEC_END = date(2026, 12, 31)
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
    universe_calls: list[date] = []

    class TrackingHarness(Harness):
        def universe(self) -> Any:
            inner = super().universe()

            def wrapped(as_of: date) -> Any:
                universe_calls.append(as_of)
                return inner(as_of)

            return wrapped

    h = TrackingHarness(tmp_path, market)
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

    universe_calls.clear()
    out = h.run(CHANGEOVER)
    assert out.status == "succeeded", out
    assert out.summary.get("orders_rejected", 0) == 0, out.summary
    diag = h.last_components.strategies[0].last_diagnostics  # type: ignore[union-attr]
    assert diag["changeover"] is True and diag["regime"]["effective_from"] == CHANGEOVER.isoformat()
    expected_allocs = (
        {"in_buy_hold": "0.4", "in_low_vol": "0.3", "in_momentum_v1": "0.3"}
        if market is Market.IN else {"us_buy_hold": "1.0"}
    )
    assert diag["allocations"] == expected_allocs
    orders = _orders_on(h, CHANGEOVER)
    sells = {o.order.instrument.symbol: o.order.quantity for o in orders if o.order.side is Side.SELL}
    buys = {o.order.instrument.symbol for o in orders if o.order.side is Side.BUY}
    assert INDEX[market] in buys

    if market is Market.US:
        # Both active U.S. sleeves are retired: zero universe scan, every satellite stock & ETF sold.
        assert universe_calls == []
        for symbol, qty in before.items():
            if symbol != "SPY":
                assert sells.get(symbol) == qty, (symbol, sells)
        assert buys == {"SPY"}
    else:
        # in_low_vol starts fresh with no incumbents; in_momentum_v1 inherits November's in_momentum holdings.
        assert diag["sleeves"]["in_low_vol"]["incumbents"] == []
        prev_stocks = sorted(s for s in before if s not in ROTATION[Market.IN])
        assert diag["sleeves"]["in_momentum_v1"]["incumbents"] == prev_stocks
        risk_off = diag["sleeves"]["in_momentum_v1"]["regime"]["risk_off"]
        allowed_etfs = {INDEX[Market.IN]} | ({INDIA_DEFENSIVE} if risk_off else set())
        for symbol in rotation_held - allowed_etfs:
            assert sells.get(symbol) == before[symbol], (symbol, sells)
        assert not (buys & ROTATION[Market.IN]) - allowed_etfs

    assert h.run(h.sessions_after(CHANGEOVER, 1)[0]).status == "succeeded"  # fills at the December open
    broker = h.broker()
    account = broker.get_account()
    w = weights(broker)
    broker.close()

    if market is Market.US:
        assert set(w) == {"SPY"}
        assert Decimal("0.96") < w["SPY"] < Decimal("0.99"), w["SPY"]
        assert account.cash / account.equity < Decimal("0.04")
    else:
        risk_off = diag["sleeves"]["in_momentum_v1"]["regime"]["risk_off"]
        allowed_etfs = {INDEX[Market.IN]} | ({INDIA_DEFENSIVE} if risk_off else set())
        assert not (set(w) & ROTATION[Market.IN]) - allowed_etfs
        assert Decimal("0.37") < w["NIFTYBEES"] < Decimal("0.42"), w["NIFTYBEES"]
        assert account.cash / account.equity < Decimal("0.07")

    # Once retired ETFs are sold & settled, feed failures on retired ETFs must never block post-changeover runs.
    retired_etfs = (
        set(INDIA_ETF_RISK) - {"NIFTYBEES"}
        if market is Market.IN else (set(US_ETF_RISK) | {US_DEFENSIVE}) - {"SPY"}
    )
    for sym in retired_etfs:
        h.failures[sym] = DataUnavailableError(f"retired ETF {sym} feed outage")

    dec = h.run(MID_DEC)
    assert dec.status == "succeeded", dec
    assert dec.summary.get("targets", 0) == 0 and dec.summary.get("orders_planned", 0) == 0

    if market is Market.IN:
        # December month-end: verify per-sleeve incumbent isolation between in_low_vol and in_momentum_v1.
        nov_targets = out.summary["sleeve_targets"]
        dec_end = h.run(DEC_END)
        assert dec_end.status == "succeeded", dec_end
        dec_diag = h.last_components.strategies[0].last_diagnostics  # type: ignore[union-attr]
        lv_inc = set(dec_diag["sleeves"]["in_low_vol"]["incumbents"])
        mom_inc = set(dec_diag["sleeves"]["in_momentum_v1"]["incumbents"])
        assert lv_inc and lv_inc <= set(nov_targets["in_low_vol"])
        assert mom_inc <= set(nov_targets["in_momentum_v1"]) - {INDIA_DEFENSIVE}
        # Momentum-only stocks never enter LV incumbents, and LV-only stocks never enter momentum incumbents.
        assert not (lv_inc & (set(nov_targets["in_momentum_v1"]) - set(nov_targets["in_low_vol"])))
        assert not (mom_inc & (set(nov_targets["in_low_vol"]) - set(nov_targets["in_momentum_v1"])))


def test_india_changeover_risk_off_routes_momentum_sleeve_to_liquidbees(tmp_path: Path) -> None:
    """When NIFTYBEES < SMA200 at the 2026-11-30 changeover, IN holds 40% NIFTYBEES + 30% LV + 30% LIQUIDBEES."""

    class RiskOffHarness(Harness):
        def wrap_provider(self, provider: Any) -> Any:
            frames = dict(provider.frames)
            nifty = frames["NIFTYBEES"].copy()
            when = pd.Timestamp(CHANGEOVER)
            loc = nifty.index.get_loc(when)
            assert isinstance(loc, int) and loc >= 200
            # Keep NIFTYBEES steady at 300 before 2026-11-30 and at 250 from 2026-11-30 onward (close < SMA200).
            for col in ("open", "high", "low", "close", "adj_close"):
                nifty.iloc[:loc, nifty.columns.get_loc(col)] = 300.0
                nifty.iloc[loc:, nifty.columns.get_loc(col)] = 250.0
            frames["NIFTYBEES"] = nifty
            provider.frames = frames
            return provider

    h = RiskOffHarness(tmp_path, Market.IN)
    assert h.run(BUILD).status == "succeeded"
    assert h.run(FILL).status == "succeeded"

    out = h.run(CHANGEOVER)
    assert out.status == "succeeded", out
    assert out.summary.get("orders_rejected", 0) == 0
    diag = h.last_components.strategies[0].last_diagnostics  # type: ignore[union-attr]
    assert diag["sleeves"]["in_momentum_v1"]["regime"]["risk_off"] is True
    assert diag["sleeve_targets"]["in_momentum_v1"] == ["LIQUIDBEES"]
    assert len(diag["sleeve_targets"]["in_low_vol"]) == 30

    assert h.run(h.sessions_after(CHANGEOVER, 1)[0]).status == "succeeded"
    broker = h.broker()
    w = weights(broker)
    broker.close()
    assert Decimal("0.37") < w["NIFTYBEES"] < Decimal("0.42"), w["NIFTYBEES"]
    assert Decimal("0.27") < w["LIQUIDBEES"] < Decimal("0.32"), w["LIQUIDBEES"]

    # Mid-December must remain a no-op even while in_momentum_v1 holds LIQUIDBEES (0 momentum stocks).
    mid_dec = h.run(MID_DEC)
    assert mid_dec.status == "succeeded"
    assert mid_dec.summary.get("targets", 0) == 0 and mid_dec.summary.get("orders_planned", 0) == 0

