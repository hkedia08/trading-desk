"""Planner, OMS ledger/statement, risk engine and app wiring with fractional shares."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_system.app.completion import COMPLETION_PREFIX, FractionalCompletion, is_completion, latest_plan_skips
from trading_system.app.config import AppConfigError, load_app_config
from trading_system.broker.audit import AuditLog
from trading_system.broker.paper import PaperBroker, PriceBar
from trading_system.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    OrderStatus,
    Position,
    Side,
    TargetWeight,
    TradingMode,
)
from trading_system.oms import OmsStore, OrderManager, PlannerConfig, plan_rebalance
from trading_system.oms.statement import build_statement

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "risk"))
from risk_testkit import Env

NY = timezone(timedelta(hours=-5))
D = date(2026, 11, 9)
SIGNAL = datetime(2026, 11, 9, 22, 30, tzinfo=NY)
OPEN2 = datetime(2026, 11, 10, 9, 30, tzinfo=NY)
SPY = Instrument("SPY", Market.US, "NYSE Arca", "USD")
AMD = Instrument("AMD", Market.US, "NASDAQ", "USD")
MU = Instrument("MU", Market.US, "NASDAQ", "USD")
REL = Instrument("RELIANCE", Market.IN, "NSE", "INR")
FRACTIONAL = PlannerConfig(min_notional=Decimal("50"), cost_reserve_bps=Decimal("25"), fractional_shares=True)
WHOLE = replace(FRACTIONAL, fractional_shares=False)
PRICES = {"SPY": Decimal("600"), "AMD": Decimal("508.579987"), "MU": Decimal("733.150024")}


def account(cash: str = "100000", positions: tuple[Position, ...] = (), currency: str = "USD") -> AccountSnapshot:
    equity = Decimal(cash) + sum((PRICES.get(p.instrument.symbol, p.avg_cost) * p.quantity for p in positions),
                                 Decimal(0))
    return AccountSnapshot("acct", TradingMode.PAPER, currency, Decimal(cash), positions, equity, SIGNAL)


def tw(inst: Instrument, w: str, reason: str = "sleeves") -> TargetWeight:
    return TargetWeight("US-core", inst, Decimal(w), D, reason)


TARGETS = [tw(SPY, "0.4"), tw(AMD, "0.002"), tw(MU, "0.002")]


def test_whole_shares_skip_expensive_targets_fractional_buys_them() -> None:
    whole = plan_rebalance(TARGETS, account(), PRICES, config=WHOLE)
    assert {s.symbol for s in whole.skipped} == {"AMD", "MU"}
    assert all("whole shares only" in s.reason for s in whole.skipped)
    assert [(i.instrument.symbol, i.quantity) for i in whole.intents] == [("SPY", 65)]

    frac = plan_rebalance(TARGETS, account(), PRICES, config=FRACTIONAL)
    assert not frac.skipped
    qty = {i.instrument.symbol: i.quantity for i in frac.intents}
    assert qty["AMD"] == Decimal("0.385386")       # 196 / 508.579987 floored to 1e-6
    assert qty["MU"] == Decimal("0.267339")
    assert qty["SPY"] == Decimal("65.333333")
    assert all(i.instrument.fractionable for i in frac.intents)
    weight = {t.instrument.symbol: t.weight for t in TARGETS}
    assert all(i.notional <= Decimal("98000") * weight[i.instrument.symbol] for i in frac.intents)


def test_fractional_minimum_notional_and_partial_sell() -> None:
    cfg = replace(FRACTIONAL, min_notional=Decimal("0"), fractional_min_notional=Decimal("1"))
    tiny = plan_rebalance([tw(AMD, "0.000005")], account(), PRICES, config=cfg)  # $0.49 target
    assert not tiny.intents and "below minimum" in tiny.skipped[0].reason
    held = (Position(AMD, Decimal("1.5"), Decimal("500")),)
    trim = plan_rebalance([tw(AMD, "0.004")], account("99237.13", held), PRICES, config=FRACTIONAL)
    (intent,) = trim.intents
    assert intent.side is Side.SELL and intent.quantity == Decimal("0.729227")  # 1.5 - 392/508.579987
    exit_ = plan_rebalance([], account("99237.13", held), PRICES, config=FRACTIONAL, strategy_id="US-core", as_of=D)
    assert exit_.intents[0].quantity == Decimal("1.5")  # full exit of a fractional holding


def test_india_whole_share_planning_is_unchanged_and_fractional_is_refused() -> None:
    cfg = PlannerConfig(min_notional=Decimal("2000"))
    inr = AccountSnapshot("in", TradingMode.PAPER, "INR", Decimal("1000000"), (), Decimal("1000000"), SIGNAL)
    plan = plan_rebalance([TargetWeight("IN-core", REL, Decimal("0.0163"), D, "x")], inr,
                          {"RELIANCE": Decimal("27840")}, config=cfg)
    assert not plan.intents
    assert plan.skipped[0].reason == "target 15974.00 is below one lot at 27840; whole shares only"
    with pytest.raises(AppConfigError, match="whole shares"):
        _user_overlay_config(Market.IN, "[IN.planner]\nfractional_shares = true\n")
    assert load_app_config("paper", Market.US).planner.fractional_shares
    assert not load_app_config("paper", Market.IN).planner.fractional_shares


def _user_overlay_config(market: Market, text: str) -> Any:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "app.toml"
        path.write_text(text, encoding="utf-8")
        return load_app_config("paper", market, user_file=path)


class _Risk:
    def check(self, order: Any, account: Any, prices: Any) -> Any:
        from trading_system.core.models import RiskDecision

        return RiskDecision(True, order, ("ok",))

    def kill_switch_active(self) -> bool:
        return False


def test_oms_ledger_reconcile_and_statement_with_fractional_fills(tmp_path: Path) -> None:
    clock = {"t": SIGNAL}
    audit = AuditLog(tmp_path / "audit.jsonl", clock=lambda: clock["t"])
    paper = PaperBroker(tmp_path / "paper.sqlite", market=Market.US, initial_cash=Decimal("100000"), audit=audit,
                        clock=lambda: clock["t"])
    store = OmsStore(tmp_path / "oms.sqlite", clock=lambda: clock["t"])
    oms = OrderManager(paper, _Risk(), store, audit, planner_config=FRACTIONAL, clock=lambda: clock["t"])
    result = oms.rebalance(TARGETS, PRICES)
    assert len(result.submitted) == 3
    statement = build_statement(store, D, tz=NY, marks=PRICES, reconciliation=None, mode=TradingMode.PAPER,
                                generated_at=SIGNAL)
    rows = {r["symbol"]: r for r in statement.to_dict()["order_details"]}  # type: ignore[union-attr]
    assert rows["AMD"]["quantity"] == "0.385386" and rows["AMD"]["pending"]
    assert rows["AMD"]["est_notional"] == "196.00"
    assert "| AMD | BUY | 0.385386 | 0 |" in statement.to_markdown()

    clock["t"] = OPEN2 + timedelta(minutes=1)
    paper.process_session(OPEN2, {s: PriceBar(p, close=p) for s, p in PRICES.items()})
    oms.sync()
    assert all(o.status is OrderStatus.FILLED for o in store.orders())
    ledger = {p.instrument.symbol: p.quantity for p in store.ledger_positions()}
    assert ledger["AMD"] == Decimal("0.385386") and ledger["SPY"] == Decimal("65.333333")
    report = oms.reconcile()
    assert report.ok, report.to_markdown()
    store.close()
    reopened = OmsStore(tmp_path / "oms.sqlite", clock=lambda: clock["t"])
    assert {p.instrument.symbol: p.quantity for p in reopened.ledger_positions()} == ledger
    assert sum(f.fill.quantity for f in reopened.fills()) == sum(ledger.values())


def test_risk_engine_approves_and_downsizes_in_qty_steps() -> None:
    env = Env({"limits": {"max_position_weight": "0.001", "allow_downsize": True}},
              now=datetime(2026, 11, 9, 15, 0, tzinfo=UTC))
    env.prices["AMD"] = Decimal("500")
    frac = Instrument("AMD", Market.US, "NASDAQ", "USD", fractionable=True)
    acct = env.account(cash=100_000, currency="USD")
    ok = env.check(env.order(qty=Decimal("0.1"), instrument=frac, limit="500.00"), acct)  # type: ignore[arg-type]
    assert ok.approved and ok.adjusted_quantity is None
    big = env.check(env.order(qty=Decimal("0.5"), instrument=frac, limit="500.00"), acct)  # type: ignore[arg-type]
    assert big.approved and big.adjusted_quantity is not None
    # 0.1% of $100k = $100 = 0.2 share, of which 0.1 is already reserved by the first approval
    assert Decimal("0.09") < big.adjusted_quantity <= Decimal("0.1")
    assert (Decimal(big.adjusted_quantity) / Decimal("0.000001")) % 1 == 0
    off_step = env.check(env.order(qty=Decimal("0.1000001"), instrument=frac, limit="500.00"), acct)  # type: ignore[arg-type]
    assert not off_step.approved and "qty step" in " ".join(off_step.reasons)
    whole = env.check(env.order(qty=Decimal("0.5"), instrument=replace(frac, fractionable=False), limit="500.00"),  # type: ignore[arg-type]
                      acct)
    assert not whole.approved and "lot size" in " ".join(whole.reasons)


class _Inner:
    strategy_id = "US-core"
    market = Market.US

    def __init__(self, targets: list[TargetWeight] | None = None, diag: dict[str, Any] | None = None) -> None:
        self.targets = targets or []
        self.last_diagnostics = diag if diag is not None else {"due": False}

    def target_weights(self, as_of: date, data: Any) -> list[TargetWeight]:
        return list(self.targets)

    def rebalance_due(self, as_of: date, data: Any) -> bool:
        return bool(self.targets)


SKIPS = [{"symbol": "AMD", "target_weight": "0.002", "price": "508.58",
          "reason": "target 196.00 is below one lot at 508.579987; whole shares only"},
         {"symbol": "MU", "target_weight": "0.002",
          "reason": "target 196.00 is below one lot at 733.15; whole shares only"},
         {"symbol": "XYZ", "target_weight": "0.002", "reason": "data quality: stale"},
         {"symbol": "TER", "target_weight": "0.002",
          "reason": "target 196.00 is below one lot at 246; whole shares only"}]


def _completion(inner: _Inner, *, held: set[str] = frozenset({"TER"}), enabled: bool = True,  # type: ignore[assignment]
                skips: Any = (D, SKIPS)) -> FractionalCompletion:
    return FractionalCompletion(inner, enabled=enabled, plan_skips=lambda as_of: skips, held=lambda: set(held),
                                instrument=lambda s: Instrument(s, Market.US, "NASDAQ", "USD"))


def test_completion_reemits_only_whole_share_skips_not_held() -> None:
    wed = date(2026, 11, 11)
    strategy = _completion(_Inner())
    targets = strategy.target_weights(wed, None)
    assert [(t.instrument.symbol, t.weight, t.as_of) for t in targets] == [
        ("AMD", Decimal("0.002"), wed), ("MU", Decimal("0.002"), wed)]
    assert is_completion(targets) and all(t.reason.startswith(COMPLETION_PREFIX) for t in targets)
    assert strategy.last_diagnostics["completion"]["excluded"] == {"TER": "already held"}

    # disabled, a real rebalance, a skipped rebalance, stale plans and missing history => no completion
    assert _completion(_Inner(), enabled=False).target_weights(wed, None) == []
    real = [tw(SPY, "0.5")]
    assert _completion(_Inner(real, {"due": True})).target_weights(wed, None) == real
    assert _completion(_Inner(diag={"due": True, "skipped": "data"})).target_weights(wed, None) == []
    assert _completion(_Inner(), skips=(D - timedelta(days=30), SKIPS)).target_weights(wed, None) == []
    assert _completion(_Inner(), skips=None).target_weights(wed, None) == []


def test_completion_does_not_retry_a_failed_completion_order() -> None:
    strategy = FractionalCompletion(_Inner(), enabled=True, plan_skips=lambda as_of: (D, SKIPS), held=lambda: set(),
                                    instrument=lambda s: Instrument(s, Market.US, "NASDAQ", "USD"),
                                    failed_since=lambda plan_date: {"AMD": "REJECTED"} if plan_date == D else {})
    targets = strategy.target_weights(date(2026, 11, 12), None)
    assert {t.instrument.symbol for t in targets} == {"MU", "TER"}
    assert strategy.last_diagnostics["completion"]["excluded"]["AMD"].startswith("completion order already REJECTED")


def test_completion_plans_buys_only_and_never_liquidates() -> None:
    held = (Position(SPY, 65, Decimal("600")),)
    targets = _completion(_Inner()).target_weights(date(2026, 11, 11), None)
    cfg = replace(FRACTIONAL, liquidate_unlisted=False)
    plan = plan_rebalance(targets, account("61000", held), PRICES, config=cfg)
    assert {(i.instrument.symbol, i.side) for i in plan.intents} == {("AMD", Side.BUY), ("MU", Side.BUY)}


def test_latest_plan_skips_uses_the_latest_planning_run(tmp_path: Path) -> None:
    from trading_system.ops.state import StateStore

    now = {"t": datetime(2026, 11, 10, 3, 30, tzinfo=UTC)}
    store = StateStore(tmp_path / "ops.sqlite", clock=lambda: now["t"])

    def run(session: date, summary: dict[str, Any], status: str = "succeeded") -> None:
        run_id = f"daily-US-{session:%Y%m%d}"
        store.acquire_run(run_id=run_id, kind="daily", market="US", session_date=session, mode="PAPER",
                          stale_after=timedelta(hours=1))
        store.finish_run(run_id, status, summary=summary)
        now["t"] += timedelta(days=1)

    run(date(2026, 11, 6), {"targets": 54, "skipped_targets": [{"symbol": "OLD"}]})
    run(date(2026, 11, 9), {"targets": 54, "skipped_targets": SKIPS})
    run(date(2026, 11, 10), {"targets": 0}, status="failed")
    found = latest_plan_skips(store, Market.US, "PAPER", date(2026, 11, 11))
    assert found is not None and found[0] == date(2026, 11, 9) and found[1] == SKIPS
    assert latest_plan_skips(store, Market.US, "PAPER", date(2026, 11, 9))[0] == date(2026, 11, 6)  # type: ignore[index]
    assert latest_plan_skips(store, Market.US, "SANDBOX", date(2026, 11, 11)) is None


def test_split_after_fractional_top_up_keeps_broker_ledger_and_risk_books_aligned(tmp_path: Path) -> None:
    """Review finding: a whole-share holding topped up fractionally must split identically everywhere."""
    from trading_system.core.models import Order, OrderType

    clock = {"t": SIGNAL}
    audit = AuditLog(tmp_path / "audit.jsonl", clock=lambda: clock["t"])
    paper = PaperBroker(tmp_path / "paper.sqlite", market=Market.US, initial_cash=Decimal("100000"), audit=audit,
                        clock=lambda: clock["t"])
    store = OmsStore(tmp_path / "oms.sqlite", clock=lambda: clock["t"])
    oms = OrderManager(paper, _Risk(), store, audit, planner_config=FRACTIONAL, clock=lambda: clock["t"])
    aapl = Instrument("AAPL", Market.US, "NASDAQ", "USD")
    for cid, inst, qty in (("w", aapl, 10), ("f", replace(aapl, fractionable=True), Decimal("0.37"))):
        oms.submit(Order(cid, "US-core", inst, Side.BUY, qty, OrderType.MOO, None, clock["t"], TradingMode.PAPER),
                   {"AAPL": Decimal("200")})
        clock["t"] += timedelta(days=1)
        paper.process_session(clock["t"], {"AAPL": PriceBar(Decimal("200"))})
        oms.sync()
    clock["t"] += timedelta(hours=1)
    broker_split = paper.apply_split("s", "AAPL", Decimal("2"), Decimal("100"), effective=date(2026, 11, 12))
    ledger_split = oms.apply_split("s", aapl, Decimal("2"), Decimal("100"))
    assert broker_split is not None and ledger_split is not None
    assert broker_split["new_quantity"] == ledger_split["new_quantity"] == "20.74"
    assert broker_split["cash_in_lieu"] == "0.00" and ledger_split["cash_in_lieu"] == "0.00"
    assert oms.reconcile().ok
