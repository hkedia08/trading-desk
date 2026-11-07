"""OMS ledger corporate-action adjustments: idempotent, audited, mirrored in the risk books."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from trading_system.broker.audit import AuditLog
from trading_system.broker.paper import PaperBroker, PriceBar
from trading_system.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    Order,
    OrderType,
    RiskDecision,
    Side,
    TradingMode,
)
from trading_system.oms import OmsStore, OrderManager

IST = timezone(timedelta(hours=5, minutes=30))
OLD = Instrument("OLDCO", Market.IN, "NSE", "INR")
NEW = Instrument("NEWCO", Market.IN, "NSE", "INR")


@dataclass
class Books:
    strategy_books: dict[str, dict[str, int]] = field(default_factory=dict)


class FakeRisk:
    def __init__(self) -> None:
        self.books = Books()
        self.calls: list[tuple[str, str, int]] = []
        self.fail = False

    @property
    def state(self) -> Any:
        risk = self

        class _State:
            def account(self, account_id: str) -> Books:
                return risk.books

        return _State()

    def attribute_position(self, account_id: str, strategy_id: str, key: str, quantity: int, reason: str,
                           actor: str) -> None:
        if self.fail:
            raise RuntimeError("risk engine latched")
        self.calls.append((strategy_id, key, quantity))
        book = self.books.strategy_books.setdefault(strategy_id, {})
        if quantity:
            book[key] = quantity
        else:
            book.pop(key, None)

    def check(self, order: Order, account: Any, prices: Any) -> RiskDecision:
        return RiskDecision(True, order, ("ok",))

    def kill_switch_active(self) -> bool:
        return False


def _setup(tmp_path: Path) -> tuple[OrderManager, PaperBroker, FakeRisk]:
    def clock() -> datetime:
        return datetime(2026, 3, 11, 16, tzinfo=IST)

    broker = PaperBroker(tmp_path / "paper.sqlite", market=Market.IN, initial_cash=Decimal("100000"), clock=clock)
    risk = FakeRisk()
    oms = OrderManager(cast(Any, broker), cast(Any, risk), OmsStore(tmp_path / "oms.sqlite", clock=clock),
                       AuditLog(tmp_path / "a.jsonl"), clock=clock, sleep=lambda _s: None)
    order = Order("b1", "IN-core", OLD, Side.BUY, 15, OrderType.MOO, None, datetime(2026, 3, 9, 16, tzinfo=IST),
                  TradingMode.PAPER)
    oms.submit(order, {"OLDCO": Decimal("200")})
    broker.process_session(datetime(2026, 3, 10, 9, 15, tzinfo=IST), {"OLDCO": PriceBar(Decimal("200"))})
    oms.sync()
    risk.books.strategy_books = {"IN-core": {"IN:OLDCO": 15, "IN:OTHER": 3}, "IN-x": {"IN:OTHER": 1}}
    return oms, broker, risk


def test_store_adjustments_are_idempotent(tmp_path: Path) -> None:
    store = OmsStore(tmp_path / "oms.sqlite")
    store.seed_ledger(AccountSnapshot("x", TradingMode.PAPER, "INR", Decimal("100"), (), Decimal("100"),
                                      datetime(2026, 1, 1, tzinfo=IST)))
    store.rename_position("r", "NONE", NEW)  # nothing held: still recorded (idempotency marker)
    assert store.has_adjustment("r") and store.rename_position("r", "NONE", NEW) is None
    assert store.apply_cash_credit("d", "NONE", Decimal("1")) == {
        "key": "d", "kind": "dividend", "symbol": "NONE", "quantity": 0, "amount_per_share": "1", "credit": "0.00"}
    assert store.ledger_cash() == Decimal("100")


def test_split_dividend_rename_keep_reconcile_clean_and_books_consistent(tmp_path: Path) -> None:
    oms, broker, risk = _setup(tmp_path)
    assert oms.reconcile().ok

    key = "IN:split:OLDCO:2026-03-12"
    broker.apply_split(key, "OLDCO", Decimal("1.5"), Decimal("140"), effective=date(2026, 3, 12))
    applied = oms.apply_split(key, OLD, Decimal("1.5"), Decimal("140"))
    assert applied is not None and applied["new_quantity"] == 22 and applied["cash_in_lieu"] == "70.00"
    assert oms.apply_split(key, OLD, Decimal("1.5"), Decimal("140")) is None
    assert risk.books.strategy_books["IN-core"]["IN:OLDCO"] == 22  # scaled exactly once
    report = oms.reconcile()
    assert report.ok, report.to_dict()

    broker.apply_cash_dividend("div", "OLDCO", Decimal("2"), effective=date(2026, 3, 13))
    oms.apply_cash_dividend("div", OLD, Decimal("2"))
    oms.apply_cash_dividend("div", OLD, Decimal("2"))
    assert oms.reconcile().ok

    rkey = "IN:rename:OLDCO:NEWCO:2026-03-16"
    broker.rename_symbol(rkey, "OLDCO", NEW, effective=date(2026, 3, 16))
    oms.apply_symbol_change(rkey, OLD, NEW)
    assert {p.instrument.symbol: p.quantity for p in oms.store.ledger_positions()} == {"NEWCO": 22}
    assert risk.books.strategy_books == {"IN-core": {"IN:NEWCO": 22, "IN:OTHER": 3}, "IN-x": {"IN:OTHER": 1}}
    assert oms.reconcile().ok
    assert [a["kind"] for a in oms.store.adjustments()] == ["split", "dividend", "rename"]
    events = (tmp_path / "a.jsonl").read_text(encoding="utf-8")
    assert events.count("ledger_corporate_action") == 3


def test_risk_book_failure_is_retried_without_double_scaling(tmp_path: Path) -> None:
    oms, broker, risk = _setup(tmp_path)
    risk.fail = True
    key = "IN:split:OLDCO:2026-03-12"
    broker.apply_split(key, "OLDCO", Decimal("2"), Decimal("100"), effective=date(2026, 3, 12))
    oms.apply_split(key, OLD, Decimal("2"), Decimal("100"))
    assert risk.books.strategy_books["IN-core"]["IN:OLDCO"] == 15
    risk.fail = False
    oms.apply_split(key, OLD, Decimal("2"), Decimal("100"))  # next settle completes the missing part
    oms.apply_split(key, OLD, Decimal("2"), Decimal("100"))
    assert risk.books.strategy_books["IN-core"]["IN:OLDCO"] == 30
    assert oms.reconcile().ok
