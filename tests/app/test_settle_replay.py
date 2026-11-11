"""Paper catch-up replay across a later split: fills happen at as-traded prices, never at back-adjusted ones."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from trading_system.app.execution import SETTLED_META, Settler
from trading_system.broker.audit import AuditLog
from trading_system.broker.paper import PaperBroker
from trading_system.core.models import Instrument, Market, Order, OrderType, RiskDecision, Side, TradingMode
from trading_system.data.corporate_actions import SPLIT, CorporateAction
from trading_system.data.frames import BASIS_OFFICIAL_ADJUSTED, BASIS_PROVIDER_ADJUSTED, BASIS_TOTAL_RETURN
from trading_system.oms import OmsStore, OrderManager

NY = ZoneInfo("America/New_York")
MON, TUE, WED, THU = (date(2026, 3, d) for d in (9, 10, 11, 12))
SESSIONS = [MON, TUE, WED, THU]
STK = Instrument("STK", Market.US, "NASDAQ", "USD")
AS_TRADED = {MON: 200.0, TUE: 202.0, WED: 102.0, THU: 103.0}  # 2:1 split ex Wednesday
ADJUSTED = {MON: 100.0, TUE: 101.0, WED: 102.0, THU: 103.0}  # the same history fetched on Thursday


class Provider:
    def __init__(self, prices: dict[date, float], basis: str, actions: list[CorporateAction] | None) -> None:
        self.prices, self.basis, self.actions = prices, basis, actions

    def get_daily_bars(self, inst: Instrument, start: date, end: date) -> pd.DataFrame:
        days = [d for d in SESSIONS if start <= d <= end]
        px = [self.prices[d] for d in days]
        frame = pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "adj_close": px, "volume": 1e7},
                             index=pd.DatetimeIndex([pd.Timestamp(d) for d in days], name="date"))
        frame.attrs["provenance"] = {"source": "src", "basis": self.basis}
        frame.attrs["corporate_actions"] = None if self.actions is None else list(self.actions)
        return frame

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        return [d for d in SESSIONS if start <= d <= end]


class Risk:
    config = SimpleNamespace(portfolio=SimpleNamespace(timezone="America/New_York",
                                                       day_boundary=SimpleNamespace(hour=0, minute=0)))
    state = SimpleNamespace(account=lambda _id: SimpleNamespace(sod_day=None, sod_source=None))

    def kill_switch_active(self) -> bool:
        return False

    def set_start_of_day_equity(self, *_: Any) -> None:
        return None


def _settle(tmp_path: Path, provider: Provider) -> tuple[dict[str, Any], PaperBroker, OrderManager]:
    broker = PaperBroker(tmp_path / "paper.sqlite", market=Market.US, initial_cash=Decimal("100000"),
                         clock=lambda: datetime(2026, 3, 12, 18, tzinfo=NY))
    oms = OrderManager(broker, cast(Any, Risk()), OmsStore(tmp_path / "oms.sqlite"), AuditLog(tmp_path / "a.jsonl"))
    oms.initialize_ledger()
    oms.store.set_meta(SETTLED_META, MON.isoformat())  # the laptop slept through Tuesday and Wednesday
    order = Order("buy-1", "s", STK, Side.BUY, 10, OrderType.MOO, None, datetime(2026, 3, 9, 20, tzinfo=NY),
                  TradingMode.PAPER)
    oms.submit(order, {"STK": Decimal("200")}, pre_approved=RiskDecision(True, order, ("test",)))
    settler = Settler(oms, Risk(), provider, market=Market.US, account_id=broker.get_account().account_id,
                      session_open=lambda d: datetime.combine(d, time(9, 30), NY),
                      previous_session=lambda d: max(s for s in SESSIONS if s < d),
                      clock=lambda: datetime(2026, 3, 12, 18, tzinfo=NY))
    return settler.settle(Market.US, THU), broker, oms


@pytest.mark.parametrize(("prices", "basis"), [(ADJUSTED, BASIS_TOTAL_RETURN), (AS_TRADED, BASIS_OFFICIAL_ADJUSTED)])
def test_replayed_session_fills_at_the_as_traded_open(tmp_path: Path, prices: dict[date, float], basis: str) -> None:
    split = CorporateAction("STK", WED, SPLIT, 2.0, "src")
    out, broker, _ = _settle(tmp_path, Provider(prices, basis, [split]))
    assert out["simulated_sessions"] == [TUE.isoformat(), WED.isoformat(), THU.isoformat()]
    [fill] = broker.get_fills(datetime(2026, 1, 1, tzinfo=UTC))
    assert fill.quantity == 10 and fill.filled_at.date() == TUE
    assert Decimal("201") < fill.price < Decimal("204")  # Tuesday's real open (+ slippage), not the adjusted 101


def test_replay_price_that_cannot_be_restored_is_not_filled(tmp_path: Path) -> None:
    # Split-adjusted source without an event feed (Nasdaq while Yahoo is down): a later split can't be ruled out.
    out, broker, oms = _settle(tmp_path, Provider(ADJUSTED, BASIS_PROVIDER_ADJUSTED, None))
    assert broker.get_fills(datetime(2026, 1, 1, tzinfo=UTC)) == []
    assert out["replay_unverified"] == [f"STK@{TUE.isoformat()}"] and out["cancelled"] == 1
    assert oms.store.require("buy-1").status.value == "CANCELLED"
