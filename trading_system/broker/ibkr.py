"""Interactive Brokers (IBKR) adapter stub - mode gating only, no order routing yet.

Safety model
------------
* Defaults to ``TradingMode.PAPER``. ``TradingMode.SANDBOX`` is treated as the paper account.
* ``TradingMode.LIVE`` requires ``allow_live=True`` *and* ``TS_LIVE_CONFIRM=I_UNDERSTAND_LIVE_RISK`` in
  the environment, exactly like every other adapter; otherwise construction raises
  :class:`LiveTradingNotAuthorizedError`. ``TradingMode.BACKTEST`` raises ``ValueError``.
* The stub is credential-free: IBKR authentication happens inside TWS / IB Gateway (or the Client
  Portal gateway session), never via API keys held by this process.

Port convention
---------------
By IBKR convention TWS listens on **7497 for the paper-trading account** and **7496 for the live
account** (IB Gateway uses 4002 / 4001). The stub picks 7497 for PAPER/SANDBOX and 7496 for LIVE
unless ``port`` is given explicitly, so a future implementation inherits the safe default.

Future work
-----------
Implement order routing with either the IB Client Portal Web API
(https://www.interactivebrokers.com/campus/ibkr-api-page/cpapi-v1/) or the TWS API, e.g. via
``ib_insync`` / ``ib_async``. Until then every :class:`Broker` method raises NotImplementedError.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from trading_system.core.models import AccountSnapshot, Fill, Order, OrderStatus, TradingMode

from .safety import resolve_mode

PAPER_PORT = 7497
LIVE_PORT = 7496
DEFAULT_HOST = "127.0.0.1"

_NOT_IMPLEMENTED = (
    "IBKRBroker.{method} is not implemented yet: IBKR support is a stub. Future work: integrate "
    "the IB Client Portal Web API or the TWS API (e.g. ib_insync) - paper port 7497, live 7496."
)


class IBKRBroker:
    """Structural :class:`trading_system.core.interfaces.Broker` placeholder for IBKR."""

    def __init__(
        self,
        *,
        mode: TradingMode = TradingMode.PAPER,
        allow_live: bool = False,
        env: Mapping[str, str] | None = None,
        host: str = DEFAULT_HOST,
        port: int | None = None,
        client_id: int = 1,
    ) -> None:
        self.mode: TradingMode = resolve_mode(mode, allow_live=allow_live, env=env)
        self.host = host
        self.port = port if port is not None else (
            LIVE_PORT if self.mode is TradingMode.LIVE else PAPER_PORT)
        self.client_id = client_id

    def __repr__(self) -> str:
        return f"IBKRBroker(mode={self.mode.value}, host={self.host!r}, port={self.port})"

    @staticmethod
    def _unavailable(method: str) -> NotImplementedError:
        return NotImplementedError(_NOT_IMPLEMENTED.format(method=method))

    def get_account(self) -> AccountSnapshot:
        raise self._unavailable("get_account")

    def submit(self, order: Order) -> str:
        raise self._unavailable("submit")

    def cancel(self, client_order_id: str) -> None:
        raise self._unavailable("cancel")

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        raise self._unavailable("get_order_status")

    def get_fills(self, since: datetime) -> list[Fill]:
        raise self._unavailable("get_fills")


__all__ = ["DEFAULT_HOST", "IBKRBroker", "LIVE_PORT", "PAPER_PORT"]
