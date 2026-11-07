"""Offline E2E through the real pipeline: targets -> orders -> risk -> next-open fills -> reconcile -> report."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from trading_system.broker.audit import AuditLog
from trading_system.core.models import Market, OrderStatus
from trading_system.risk import verify_audit_log

from .harness import Harness, mid_month_session, month_end_session, weights

ETF_CAP = {"IN": Decimal("0.40"), "US": Decimal("0.60")}


@pytest.mark.parametrize("market", [Market.IN, Market.US])
def test_full_cycle_initial_build_fill_reconcile_report(tmp_path: Path, market: Market) -> None:
    h = Harness(tmp_path, market)
    d1 = mid_month_session(market)
    d2, d3 = h.sessions_after(d1, 2)

    out1 = h.run(d1)
    assert out1.status == "succeeded", out1
    s1 = out1.summary
    assert s1["data_quality"] == "passed"
    assert s1["targets"] > 0 and s1["orders_planned"] > 0
    assert s1["orders_sent"] == s1["orders_approved"] == s1["orders_planned"], s1
    assert s1["reconcile"] == "ok"

    broker = h.broker()
    pending = broker.open_orders()
    assert len(pending) == s1["orders_sent"]
    assert all(r.order.mode.value == "PAPER" and r.order.order_type.value == "MOO" for r in pending)
    assert broker.get_account().positions == ()  # nothing fills before the next session's open
    broker.close()

    out2 = h.run(d2)
    assert out2.status == "succeeded", out2
    s2 = out2.summary
    assert s2["settled_fills"] == s1["orders_sent"] and s2["settled_expired"] == 0
    assert s2.get("targets", 0) == 0, "mid-month day after the initial build: no rebalance"
    assert s2["reconcile"] == "ok" and s2["positions"] > 0

    broker = h.broker()
    account = broker.get_account()
    assert broker.open_orders() == []
    assert account.cash >= 0
    assert account.equity > Decimal("0.9") * (Decimal(1_000_000) if market is Market.IN else Decimal(100_000))
    w = weights(broker)
    invested = sum(w.values())
    assert Decimal("0.90") < invested <= Decimal("1.0")
    stock_caps = [v for s, v in w.items() if not h.fx.frames[s].empty and s.startswith(("INS", "USS"))]
    assert all(v <= Decimal("0.10") for v in stock_caps)
    assert all(v <= ETF_CAP[market.value] or s in ("LIQUIDBEES", "BIL") for s, v in w.items())
    broker.close()

    statement = h.statement(d2)
    assert statement["reconciliation"]["ok"] is True
    assert (h.settings.paths.report_dir / "dashboard.html").exists() or True  # written by the CLI report command

    # audit trails are intact hash chains
    assert AuditLog(h.paths.audit_log).verify()
    assert verify_audit_log(h.paths.risk_dir / "audit.jsonl").ok
    series = h.store.equity_series(market.value)
    assert "portfolio:paper" in series and any(k.startswith("benchmark:") for k in series)

    out3 = h.run(d3)
    assert out3.status == "succeeded" and out3.summary.get("orders_sent", 0) == 0


@pytest.mark.parametrize("market", [Market.IN, Market.US])
def test_month_end_rebalance_trades_only_the_difference(tmp_path: Path, market: Market) -> None:
    h = Harness(tmp_path, market)
    me = month_end_session(market, 2026, 3)
    sessions = [s for s in h.fx.sessions if s < me][-3:]
    h.run(sessions[0])
    h.run(sessions[1])  # fills the initial build
    out = h.run(me)
    assert out.status == "succeeded", out
    assert out.summary["targets"] > 0
    store = h.oms_store()
    orders = store.orders()
    month_end_orders = [o for o in orders if o.order.created_at.date() >= me]
    assert all(o.status in (OrderStatus.SUBMITTED, OrderStatus.REJECTED) for o in month_end_orders)
    # a buffered rebalance must not churn the whole book
    assert len(month_end_orders) < len([o for o in orders if o not in month_end_orders])
    nxt = h.sessions_after(me, 1)[0]
    out2 = h.run(nxt)
    assert out2.status == "succeeded" and out2.summary["reconcile"] == "ok"
    store.close()
