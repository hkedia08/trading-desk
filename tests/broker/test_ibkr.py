from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import pytest

from trading_system.broker.errors import LiveTradingNotAuthorizedError
from trading_system.broker.ibkr import LIVE_PORT, PAPER_PORT, IBKRBroker
from trading_system.core.models import Instrument, Market, Order, OrderType, Side, TradingMode

LIVE_ENV = {"TS_LIVE_CONFIRM": "I_UNDERSTAND_LIVE_RISK"}
NOW = datetime(2026, 11, 6, 15, tzinfo=timezone.utc)


def test_default_mode_is_paper() -> None:
    broker = IBKRBroker(env={})
    assert broker.mode is TradingMode.PAPER
    assert broker.port == PAPER_PORT == 7497


def test_live_requires_flag() -> None:
    with pytest.raises(LiveTradingNotAuthorizedError):
        IBKRBroker(mode=TradingMode.LIVE, env=LIVE_ENV)


def test_live_requires_env_confirmation() -> None:
    with pytest.raises(LiveTradingNotAuthorizedError):
        IBKRBroker(mode=TradingMode.LIVE, allow_live=True, env={})


def test_live_with_both_opt_ins() -> None:
    broker = IBKRBroker(mode=TradingMode.LIVE, allow_live=True, env=LIVE_ENV)
    assert broker.mode is TradingMode.LIVE
    assert broker.port == LIVE_PORT == 7496


def test_backtest_rejected() -> None:
    with pytest.raises(ValueError):
        IBKRBroker(mode=TradingMode.BACKTEST, env={})


def _order() -> Order:
    return Order("c-1", "momentum", Instrument("SPY", Market.US, "ARCA", "USD"), Side.BUY, 1,
                 OrderType.MARKET, None, NOW, TradingMode.PAPER)


@pytest.mark.parametrize("call", [
    lambda b: b.get_account(),
    lambda b: b.submit(_order()),
    lambda b: b.cancel("c-1"),
    lambda b: b.get_order_status("c-1"),
    lambda b: b.get_fills(NOW),
], ids=["get_account", "submit", "cancel", "get_order_status", "get_fills"])
def test_methods_not_implemented(call: Callable[[IBKRBroker], Any]) -> None:
    with pytest.raises(NotImplementedError, match="TWS|Client Portal"):
        call(IBKRBroker(env={}))


def test_repr_mentions_mode() -> None:
    assert "PAPER" in repr(IBKRBroker(env={}))
