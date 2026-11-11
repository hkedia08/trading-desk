"""Holdings guard: frozen registry, quality-gate integration, planner filter, report-only for real brokers."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pandas as pd
import pytest

from trading_system.app.corporate_actions import (
    Alerter,
    CorporateActionProcessor,
    CorporateActionsUnknownError,
    FrozenRegistry,
    HoldingsGuard,
    guard_prices,
)
from trading_system.app.data import QualityGate
from trading_system.broker.paper import PaperBroker, PriceBar
from trading_system.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    Order,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from trading_system.data.corporate_actions import DIVIDEND, SPLIT, CorporateAction
from trading_system.data.errors import DataUnavailableError
from trading_system.data.symbol_changes import StaticSymbolChanges, SymbolChange

IST = timezone(timedelta(hours=5, minutes=30))
D0, D1 = date(2026, 3, 10), date(2026, 3, 12)
STOCK = Instrument("STK", Market.IN, "NSE", "INR")
ETF = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")


class Alerts:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def maintenance(self, level: str, title: str, body: str = "", *, market: str | None = None,
                    details: Any = None) -> None:
        self.sent.append((level, title))


class Bars:
    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames

    def get_daily_bars(self, inst: Instrument, start: date, end: date) -> pd.DataFrame:
        if inst.symbol not in self.frames:
            raise DataUnavailableError(f"no bars for {inst.symbol}")
        frame = self.frames[inst.symbol]
        return frame.loc[(frame.index >= pd.Timestamp(start)) & (frame.index <= pd.Timestamp(end))].copy()

    def trading_calendar(self, market: Market, start: date, end: date) -> list[date]:
        return [d for d in (D0, D1) if start <= d <= end]

    def is_session_complete(self, market: Market, d: date) -> bool:
        return True


def _frame(days: list[date], price: float = 100.0) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days], name="date")
    return pd.DataFrame({"open": price, "high": price, "low": price, "close": price, "adj_close": price,
                         "volume": 1e6}, index=idx)


def _paper(tmp_path: Path) -> PaperBroker:
    broker = PaperBroker(tmp_path / "paper.sqlite", market=Market.IN, initial_cash=Decimal("100000"),
                         clock=lambda: datetime(2026, 3, 9, 16, tzinfo=IST))
    for cid, inst in (("b1", STOCK), ("b2", ETF)):
        broker.submit(Order(cid, "s", inst, Side.BUY, 10, OrderType.MOO, None, datetime(2026, 3, 9, 16, tzinfo=IST),
                            TradingMode.PAPER))
    broker.process_session(datetime(2026, 3, 10, 9, 15, tzinfo=IST),
                           {"STK": PriceBar(Decimal("100"), close=Decimal("101")),
                            "NIFTYBEES": PriceBar(Decimal("250"), close=Decimal("251"))})
    return broker


def _guard(tmp_path: Path, broker: Any, **kw: Any) -> tuple[HoldingsGuard, Alerts]:
    alerts = Alerts()
    guard = HoldingsGuard(market=Market.IN, broker=broker, registry=FrozenRegistry(tmp_path / "frozen.json"),
                          core_symbols={"NIFTYBEES"}, alert=Alerter(alerts, Market.IN), **kw)
    return guard, alerts


def _gate(provider: Bars, broker: PaperBroker, guard: HoldingsGuard) -> QualityGate:
    def required() -> list[Instrument]:
        return [p.instrument for p in broker.get_account().positions]

    return QualityGate(provider, required, 30, guard=guard)


def test_frozen_registry_round_trip(tmp_path: Path) -> None:
    reg = FrozenRegistry(tmp_path / "frozen.json")
    assert reg.freeze("A", reason="stale", kind="data", since=D0, last_mark=Decimal("5"))
    assert not reg.freeze("A", reason="still stale", kind="data", since=D1, last_mark=None)
    assert reg.get("A") == {"since": "2026-03-10", "reason": "still stale", "kind": "data", "updated": "2026-03-12",
                            "last_mark": "5"}
    assert reg.rename("A", "B") and reg.symbols() == {"B"}
    assert reg.prune({"C"}) == ["B"] and reg.symbols() == set()
    assert reg.unfreeze("B") is None


def test_gate_freezes_stale_held_stock_but_fails_closed_for_core(tmp_path: Path) -> None:
    broker = _paper(tmp_path)
    guard, alerts = _guard(tmp_path, broker)
    provider = Bars({"STK": _frame([D0]), "NIFTYBEES": _frame([D0, D1])})
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.passed, result.issues
    assert "STK" in result.details["frozen"] and guard.frozen() == {"STK"}
    assert alerts.sent == [("WARNING", "Holding STK frozen")]
    assert (guard.registry.get("STK") or {})["last_mark"] == "101"
    # valued at its last mark; still frozen on the next run without a second alert
    assert guard_prices({}, [STOCK], guard) == {"STK": Decimal("101")}
    _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert len(alerts.sent) == 1

    # data back: unfrozen automatically
    provider.frames["STK"] = _frame([D0, D1])
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.passed and result.details["unfrozen"] == ["STK"] and guard.frozen() == set()
    assert alerts.sent[-1] == ("INFO", "Holding STK unfrozen")

    # a held core ETF never freezes: the run is blocked (fail closed)
    provider.frames["NIFTYBEES"] = _frame([D0])
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert not result.passed and "NIFTYBEES" in result.issues[0] and guard.frozen() == set()


def test_gate_freezes_held_stock_without_a_corporate_action_feed_but_fails_closed_for_core(tmp_path: Path) -> None:
    """Review finding: one holding served only by a source without events (Nasdaq/Alpaca) must not block the
    whole market's settlement every day; it is frozen at its last mark until events are available again."""
    broker = _paper(tmp_path)
    guard, alerts = _guard(tmp_path, broker)
    no_events = _frame([D0, D1])
    no_events.attrs["corporate_actions"] = None
    with_events = _frame([D0, D1])
    with_events.attrs["corporate_actions"] = []
    provider = Bars({"STK": no_events, "NIFTYBEES": with_events})
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.passed, result.issues
    assert "corporate actions unknown" in result.details["frozen"]["STK"] and guard.frozen() == {"STK"}

    provider.frames["STK"] = with_events.copy()
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.passed and result.details["unfrozen"] == ["STK"] and guard.frozen() == set()

    provider.frames["NIFTYBEES"] = no_events.copy()
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert not result.passed and "NIFTYBEES: corporate actions unknown" in result.issues[0]
    assert alerts.sent[0] == ("WARNING", "Holding STK frozen")


def test_gate_freezes_holdings_removed_from_listings_unless_renamed(tmp_path: Path) -> None:
    broker = _paper(tmp_path)

    class Listings:
        def __init__(self, removed: dict[str, Any]) -> None:
            self._removed = removed

        def removed(self) -> dict[str, Any]:
            return self._removed

    guard, _ = _guard(tmp_path, broker, listings=Listings({"STK": {"removed_on": "2026-03-01"}}))
    provider = Bars({"STK": _frame([D0, D1]), "NIFTYBEES": _frame([D0, D1])})
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.passed and "official IN listings" in result.details["frozen"]["STK"]

    renamed, _ = _guard(tmp_path / "x", broker,
                        listings=Listings({"STK": {"removed_on": "2026-03-01", "renamed_to": "NEWSTK"}}))
    assert renamed.listing_problem("STK") is None


def test_gate_checks_renamed_holding_under_its_new_symbol(tmp_path: Path) -> None:
    broker = _paper(tmp_path)
    guard, alerts = _guard(tmp_path, broker,
                           symbol_changes=StaticSymbolChanges([SymbolChange("STK", "NEWSTK", D1)]))
    provider = Bars({"STK": _frame([D0]), "NEWSTK": _frame([D0, D1]), "NIFTYBEES": _frame([D0, D1])})
    result = _gate(provider, broker, guard).evaluate(Market.IN, D1)
    assert result.passed and result.details["renamed"] == {"STK": "NEWSTK"} and "frozen" not in result.details
    assert alerts.sent == []


def test_settle_processor_renames_then_splits_paper_holdings(tmp_path: Path) -> None:
    from trading_system.broker.audit import AuditLog
    from trading_system.oms import OmsStore, OrderManager

    broker = _paper(tmp_path)

    class Risk:
        def kill_switch_active(self) -> bool:
            return False

    oms = OrderManager(cast(Any, broker), cast(Any, Risk()), OmsStore(tmp_path / "oms.sqlite"),
                       AuditLog(tmp_path / "audit.jsonl"))
    oms.initialize_ledger()
    guard, alerts = _guard(tmp_path, broker,
                           symbol_changes=StaticSymbolChanges([SymbolChange("STK", "NEWSTK", D1)]))
    guard.registry.freeze("STK", reason="stale", kind="data", since=D1, last_mark=None)
    frame = _frame([D0, D1], 50.0)
    frame.attrs["corporate_actions"] = [CorporateAction("NEWSTK", D1, SPLIT, 2.0, "yahoo"),
                                        CorporateAction("NEWSTK", D0, SPLIT, 5.0, "yahoo")]  # before we held it
    processor = CorporateActionProcessor(oms, Bars({"NEWSTK": frame}), market=Market.IN, guard=guard)
    out = processor.process(D1)
    assert [r["new"] for r in out["renames"]] == ["NEWSTK"]
    assert [(a["kind"], a["new_quantity"]) for a in out["actions"]] == [("split", 20)]
    positions = {p.instrument.symbol: p.quantity for p in broker.get_account().positions}
    assert positions == {"NEWSTK": 20, "NIFTYBEES": 10}
    assert guard.registry.symbols() == {"NEWSTK"}
    assert oms.reconcile().ok
    assert [t for _, t in alerts.sent] == ["Symbol change applied: STK -> NEWSTK", "Split/bonus applied: NEWSTK x2"]
    assert processor.process(D1) == {}  # idempotent


def test_actions_applied_before_a_rename_are_not_applied_again_under_the_new_symbol(tmp_path: Path) -> None:
    from trading_system.broker.audit import AuditLog
    from trading_system.oms import OmsStore, OrderManager

    broker = _paper(tmp_path)

    class Risk:
        def kill_switch_active(self) -> bool:
            return False

    oms = OrderManager(cast(Any, broker), cast(Any, Risk()), OmsStore(tmp_path / "oms.sqlite"),
                       AuditLog(tmp_path / "audit.jsonl"))
    oms.initialize_ledger()
    ex = date(2026, 3, 11)
    guard, _ = _guard(tmp_path, broker, symbol_changes=StaticSymbolChanges([SymbolChange("STK", "NEWSTK", D1)]))
    old, new = _frame([D0, ex], 50.0), _frame([D0, ex, D1], 50.0)
    old.attrs["corporate_actions"] = [CorporateAction("STK", ex, SPLIT, 2.0, "yahoo"),
                                      CorporateAction("STK", ex, DIVIDEND, 1.0, "yahoo")]
    # Yahoo serves the renamed ticker's full history, including the events booked under the old symbol.
    new.attrs["corporate_actions"] = [CorporateAction("NEWSTK", ex, SPLIT, 2.0, "yahoo"),
                                      CorporateAction("NEWSTK", ex, DIVIDEND, 1.0, "yahoo")]
    processor = CorporateActionProcessor(oms, Bars({"STK": old, "NEWSTK": new}), market=Market.IN, guard=guard)
    first = processor.process(ex)
    assert [a["kind"] for a in first["actions"]] == ["split", "dividend"]
    cash = broker.get_account().cash

    out = processor.process(D1)
    assert [r["new"] for r in out["renames"]] == ["NEWSTK"] and "actions" not in out
    assert broker.rename_predecessors("NEWSTK") == ["STK"]
    assert broker.get_account().cash == cash
    assert {p.instrument.symbol: p.quantity for p in broker.get_account().positions} == {"NEWSTK": 20,
                                                                                         "NIFTYBEES": 10}
    assert [a["kind"] for a in broker.adjustments()] == ["split", "dividend", "rename"]
    assert oms.reconcile().ok
    assert processor.process(D1) == {}


class TruncatingBars(Bars):
    """Like a real provider: a frame only carries events in ``[start - 7 days, end]``."""

    def get_daily_bars(self, inst: Instrument, start: date, end: date) -> pd.DataFrame:
        frame = super().get_daily_bars(inst, start, end)
        frame.attrs["corporate_actions"] = [a for a in self.frames[inst.symbol].attrs["corporate_actions"]
                                            if start - timedelta(days=7) <= a.ex_date <= end]
        return frame


@pytest.mark.parametrize("replay", [True, False])
def test_dividend_before_a_later_split_credits_the_as_traded_amount(tmp_path: Path, replay: bool) -> None:
    broker = _paper(tmp_path)  # holds 10 STK since D0
    oms = _oms(tmp_path, broker)
    div_ex = date(2026, 3, 11)
    frame = _frame([D0, div_ex, D1], 50.0)
    # Fetched after the 2:1 split ex D1: Yahoo states the dividend per post-split share (2.0 per old share).
    frame.attrs["corporate_actions"] = [CorporateAction("STK", div_ex, DIVIDEND, 1.0, "yahoo"),
                                        CorporateAction("STK", D1, SPLIT, 2.0, "yahoo")]
    guard, _ = _guard(tmp_path, broker)
    processor = CorporateActionProcessor(oms, TruncatingBars({"STK": frame, "NIFTYBEES": _frame([D0, D1], 250.0)}),
                                         market=Market.IN, guard=guard)
    cash = broker.get_account().cash
    if replay:  # catch-up: the missed div_ex session is replayed first, the split day settled after it
        first = processor.process(div_ex, latest=D1)
        assert [a["kind"] for a in first["actions"]] == ["dividend"]
    processor.process(D1)
    assert broker.get_account().cash - cash == Decimal("20")  # 10 old shares x 2.0, not 10 x 1.0
    assert {p.instrument.symbol: p.quantity for p in broker.get_account().positions}["STK"] == 20
    assert oms.reconcile().ok
    assert "actions" not in processor.process(D1)


def _oms(tmp_path: Path, broker: PaperBroker) -> Any:
    from trading_system.broker.audit import AuditLog
    from trading_system.oms import OmsStore, OrderManager

    class Risk:
        def kill_switch_active(self) -> bool:
            return False

    oms = OrderManager(cast(Any, broker), cast(Any, Risk()), OmsStore(tmp_path / "oms.sqlite"),
                       AuditLog(tmp_path / "audit.jsonl"))
    oms.initialize_ledger()
    return oms


def test_replayed_dividend_fails_closed_when_later_events_are_unknown(tmp_path: Path) -> None:
    broker = _paper(tmp_path)
    div_ex = date(2026, 3, 11)
    frame = _frame([D0, div_ex], 50.0)
    frame.attrs["corporate_actions"] = [CorporateAction("STK", div_ex, DIVIDEND, 1.0, "yahoo")]

    class NoLaterEvents(TruncatingBars):
        def get_daily_bars(self, inst: Instrument, start: date, end: date) -> pd.DataFrame:
            if end > div_ex:
                raise DataUnavailableError("down")
            return super().get_daily_bars(inst, start, end)

    guard, _ = _guard(tmp_path, broker)
    processor = CorporateActionProcessor(_oms(tmp_path, broker),
                                         NoLaterEvents({"STK": frame, "NIFTYBEES": _frame([D0], 250.0)}),
                                         market=Market.IN, guard=guard)
    cash = broker.get_account().cash
    with pytest.raises(CorporateActionsUnknownError, match="dividend"):
        processor.process(div_ex, latest=D1)  # fail closed: the settle is retried, never credited late
    assert broker.get_account().cash == cash and broker.adjustments() == []


def test_dividend_retry_after_a_partial_failure_books_the_broker_amount_in_the_oms(tmp_path: Path) -> None:
    broker = _paper(tmp_path)
    oms = _oms(tmp_path, broker)
    div_ex = date(2026, 3, 11)
    frame = _frame([D0, div_ex, D1], 50.0)
    frame.attrs["corporate_actions"] = [CorporateAction("STK", div_ex, DIVIDEND, 1.0, "yahoo"),
                                        CorporateAction("STK", D1, SPLIT, 2.0, "yahoo")]
    guard, _ = _guard(tmp_path, broker)
    processor = CorporateActionProcessor(oms, TruncatingBars({"STK": frame, "NIFTYBEES": _frame([D0, D1], 250.0)}),
                                         market=Market.IN, guard=guard)
    real = oms.apply_cash_dividend

    def crash(*_: Any) -> None:
        raise RuntimeError("database is locked")

    oms.apply_cash_dividend = crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        processor.process(div_ex, latest=D1)  # broker credited, OMS ledger not
    oms.apply_cash_dividend = real  # type: ignore[method-assign]
    processor.process(div_ex, latest=D1)  # the retried replay
    processor.process(D1)
    assert oms.reconcile().ok  # the OMS ledger booked 2.0/share, exactly like the broker


def test_settle_fails_closed_when_a_holdings_source_has_no_corporate_action_feed(tmp_path: Path) -> None:
    broker = _paper(tmp_path)

    class Oms:
        def __init__(self) -> None:
            self.broker = broker
            self.store = type("S", (), {"orders": staticmethod(lambda statuses=None: [])})()

    guard, _ = _guard(tmp_path, broker)
    frame = _frame([D0, D1], 50.0)  # e.g. Nasdaq while Yahoo is down: split-adjusted prices, no events
    frame.attrs["corporate_actions"] = None
    processor = CorporateActionProcessor(Oms(), Bars({"STK": frame, "NIFTYBEES": _frame([D0, D1], 250.0)}),
                                         market=Market.IN, guard=guard)
    with pytest.raises(CorporateActionsUnknownError, match="held STK") as err:
        processor.process(D1)
    assert isinstance(err.value, DataUnavailableError)
    assert {p.instrument.symbol: p.quantity for p in broker.get_account().positions} == {"STK": 10, "NIFTYBEES": 10}

    guard.registry.freeze("STK", reason="stale", kind="data", since=D1, last_mark=None)
    assert processor.process(D1) == {}  # a frozen holding is not traded; it catches up once unfrozen


def test_real_broker_corporate_actions_are_reported_not_applied(tmp_path: Path) -> None:
    class RealBroker:
        mode = TradingMode.SANDBOX

        def get_account(self) -> AccountSnapshot:
            return AccountSnapshot("kite", self.mode, "INR", Decimal("1000"), (Position(STOCK, 10, Decimal("90")),),
                                   Decimal("2000"), datetime(2026, 3, 12, tzinfo=UTC))

    class Store:
        def __init__(self) -> None:
            self.meta_: dict[str, str] = {}

        def orders(self, statuses: Any = None) -> list[Any]:
            return []

        def meta(self, key: str) -> str | None:
            return self.meta_.get(key)

        def set_meta(self, key: str, value: str) -> None:
            self.meta_[key] = value

    class Oms:
        broker = RealBroker()
        store = Store()

    frame = _frame([D0, D1])
    frame.attrs["corporate_actions"] = [CorporateAction("STK", D1, SPLIT, 2.0, "yahoo")]
    guard, alerts = _guard(tmp_path, RealBroker())
    processor = CorporateActionProcessor(Oms(), Bars({"STK": frame}), market=Market.IN, guard=guard)
    out = processor.process(D1)
    assert out["reported"][0]["kind"] == "split"
    assert alerts.sent == [("INFO", "Corporate action on held STK (broker-handled)")]
    assert processor.process(D1) == {}  # reported once
