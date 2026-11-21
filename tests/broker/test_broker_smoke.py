"""Opt-in smoke test against the real DhanHQ SANDBOX.

Skipped unless ``TS_BROKER_SMOKE=1`` *and* the prerequisite exists:

* Dhan: sandbox credentials (``python -m trading_system secrets set dhan_client_id`` / ``dhan_access_token``).
  Places one 1-share NIFTYBEES AMO in the **sandbox** (no real money), reads it back and cancels it if working.

Run: ``TS_BROKER_SMOKE=1 python -m pytest -q tests/broker/test_broker_smoke.py -rs``
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trading_system import secrets as sec
from trading_system.core.models import Instrument, Market, Order, OrderStatus, OrderType, Side, TradingMode

pytestmark = pytest.mark.integration
SMOKE = os.environ.get("TS_BROKER_SMOKE") == "1"


def test_dhan_sandbox_smoke(tmp_path: Path) -> None:
    if not SMOKE:
        pytest.skip("opt-in: set TS_BROKER_SMOKE=1")
    if not (sec.lookup("dhan_client_id") and sec.lookup("dhan_access_token")):
        pytest.skip("no Dhan sandbox credentials (secrets dhan_client_id / dhan_access_token)")
    from trading_system.broker.audit import AuditLog
    from trading_system.broker.dhan import DhanBroker
    from trading_system.broker.dhan_instruments import DhanInstrumentMaster

    broker = DhanBroker(instruments=DhanInstrumentMaster(tmp_path / "instruments"),
                        audit=AuditLog(tmp_path / "audit.jsonl"))
    assert broker.base_url.startswith("https://sandbox.dhan.co")
    detail = broker.check()
    assert detail["credentials"] and detail["instruments_nse"] > 1000
    stamp = datetime.now(UTC)
    order = Order(f"smoke-{stamp:%Y%m%d%H%M%S%f}", "smoke", Instrument("NIFTYBEES", Market.IN, "NSE", "INR"),
                  Side.BUY, 1, OrderType.MOO, None, stamp, TradingMode.SANDBOX, "smoke")
    broker_id = broker.submit(order)
    assert broker_id
    assert broker.submit(order) == broker_id  # idempotent
    status = broker.get_order_status(order.client_order_id)
    if status in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED):
        broker.cancel(order.client_order_id)
    broker.get_account()
