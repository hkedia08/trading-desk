"""OmsExecutor with ``limits.credit_pending_sells``: a sell the broker does not accept must not leave the buys it
was funding unfunded - they are re-checked (trimmed to cash) before being sent."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from trading_system.app.execution import OmsExecutor
from trading_system.core.models import Order, OrderStatus, OrderType, Side

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "risk"))
from risk_testkit import INFY, TCS, Env, position

AFTER_CLOSE = datetime(2026, 11, 9, 13, 0, tzinfo=UTC)  # Monday 18:30 IST: MOO for the next open


class FakeOms:
    """Minimal OMS: the 'broker' rejects the ids in ``reject``; un-pre-approved submits run the risk check."""

    def __init__(self, risk: Any, account: Any, reject: set[str]) -> None:
        self.risk, self.account, self.reject = risk, account, reject
        self.records: dict[str, Any] = {}
        self.store = SimpleNamespace(get=self.records.get)
        self.sent: list[Order] = []

    def submit(self, order: Order, prices: Any, account: Any = None, *, pre_approved: Any = None) -> Any:
        status = OrderStatus.SUBMITTED
        if pre_approved is None:
            decision = self.risk.check(order, self.account, dict(prices))
            if not decision.approved:
                status = OrderStatus.REJECTED
            elif decision.adjusted_quantity is not None:
                order = replace(order, quantity=decision.adjusted_quantity)
        if order.client_order_id in self.reject:
            status = OrderStatus.REJECTED
        record = SimpleNamespace(order=order, status=status, broker_order_id=None, last_error=None)
        self.records[order.client_order_id] = record
        if status is OrderStatus.SUBMITTED:
            self.sent.append(order)
        return record

    def resume_pending(self, prices: Any) -> list[Any]:
        return []

    def forward_to_risk(self) -> list[str]:
        for cid, record in self.records.items():
            if record.status is OrderStatus.REJECTED:
                self.risk.on_order_closed(cid, OrderStatus.REJECTED)
        return []


def _orders(env: Env) -> list[Order]:
    def moo(side: Side, qty: int, inst: Any, cid: str) -> Order:
        return env.order(qty=qty, side=side, order_type=OrderType.MOO, limit=None, instrument=inst, cid=cid)
    return [moo(Side.SELL, 1000, INFY, "s1"), moo(Side.BUY, 990, TCS, "b1")]


def _approve(env: Env, account: Any, orders: list[Order]) -> list[Order]:
    approved = []
    for order in orders:  # the pipeline risk step
        decision = env.engine.check(order, account, env.prices)
        assert decision.approved and decision.adjusted_quantity is None, decision.reasons
        approved.append(order)
    return approved


def _env() -> tuple[Env, Any]:
    env = Env({"limits": {"allow_downsize": True, "credit_pending_sells": True,
                          "market_order_price_buffer_pct": "0.01"}}, now=AFTER_CLOSE)
    return env, env.account(cash=1000, positions=(position(INFY, 1000),))


def test_broker_rejected_sell_makes_dependent_buy_rechecked_and_trimmed() -> None:
    env, account = _env()
    approved = _approve(env, account, _orders(env))
    oms = FakeOms(env.engine, account, reject={"s1"})
    reports = OmsExecutor(oms, lambda: env.prices).execute(list(reversed(approved)))  # sells still go first
    assert [r.client_order_id for r in reports] == ["s1", "b1"]
    assert not reports[0].accepted and reports[1].accepted and "re-checked" in (reports[1].message or "")
    [buy] = oms.sent
    assert buy.client_order_id == "b1" and buy.quantity == 9  # only the INR 1,000 cash: 9 x 101
    assert Decimal(buy.quantity) * Decimal("101") <= account.cash


def test_accepted_sell_keeps_the_funded_buy() -> None:
    env, account = _env()
    approved = _approve(env, account, _orders(env))
    oms = FakeOms(env.engine, account, reject=set())
    reports = OmsExecutor(oms, lambda: env.prices).execute(approved)
    assert all(r.accepted for r in reports)
    assert [(o.client_order_id, o.quantity) for o in oms.sent] == [("s1", 1000), ("b1", 990)]

def test_sell_credit_only_for_the_paper_simulator(tmp_path: Path) -> None:
    import dataclasses

    from trading_system.app.config import load_app_config
    from trading_system.app.factory import MarketPaths, build_risk_engine
    from trading_system.core.models import Market
    from trading_system.ops.config import load_settings

    env = {"TS_HOME": str(tmp_path), "TS__SECRETS__USE_KEYRING": "false", "TS__LOGGING__CONSOLE": "false"}
    settings = load_settings("paper", environ=env, validate_secrets=False)
    for market in Market:
        paper = load_app_config("paper", market)
        # Any other (real) broker would not guarantee sells-before-buys at the same open: credit off.
        for app, expected in ((paper, True), (dataclasses.replace(paper, broker="real_broker"), False)):
            engine = build_risk_engine(app, settings, MarketPaths.for_settings(settings, market),
                                       provider=None, clock=lambda: AFTER_CLOSE)
            assert engine.config.limits.credit_pending_sells is expected, (market, app.broker)
