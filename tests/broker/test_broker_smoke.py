"""Opt-in smoke tests against the real DhanHQ SANDBOX and a local IBKR PAPER gateway.

Skipped unless ``TS_BROKER_SMOKE=1`` *and* the prerequisite exists:

* Dhan: sandbox credentials (``python -m trading_system secrets set dhan_client_id`` / ``dhan_access_token``).
  Places one 1-share NIFTYBEES AMO in the **sandbox** (no real money), reads it back and cancels it if working.
* IBKR: ``ib_async`` installed and IB Gateway/TWS listening on ``TS_IBKR_PORT`` (default 4002, paper). Read-only:
  connects, verifies the paper account/type/currencies and a U.S. stock contract; places no order. Set
  ``TS_IBKR_ALLOW_MARGIN=1`` for a margin-type free-trial paper account and ``TS_IBKR_FX_MODE=convert_base`` for
  an INR-based one.

Run: ``TS_BROKER_SMOKE=1 python -m pytest -q tests/broker/test_broker_smoke.py -rs``
"""

from __future__ import annotations

import importlib.util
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


def test_ibkr_paper_smoke() -> None:
    if not SMOKE:
        pytest.skip("opt-in: set TS_BROKER_SMOKE=1")
    if importlib.util.find_spec("ib_async") is None:
        pytest.skip('ib_async not installed (pip install -e ".[ibkr]")')
    from trading_system.broker.ibkr import PAPER_PORT, IBKRBroker, _gateway_listening

    port = int(os.environ.get("TS_IBKR_PORT", PAPER_PORT))
    if not _gateway_listening("127.0.0.1", port):
        pytest.skip(f"IB Gateway/TWS paper is not listening on 127.0.0.1:{port}")
    broker = IBKRBroker(port=port, client_id=int(os.environ.get("TS_IBKR_CLIENT_ID", "91")),
                        allow_margin_paper_account=os.environ.get("TS_IBKR_ALLOW_MARGIN") == "1",
                        fx_mode=os.environ.get("TS_IBKR_FX_MODE", "usd_cash_only"))
    try:
        detail = broker.check()
        assert str(detail["account"]).upper().startswith("D")
        assert detail["us_stock_contract_ok"]
        broker.get_account()
    finally:
        broker.close()
