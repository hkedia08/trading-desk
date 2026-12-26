import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trading_system.broker.audit import AuditLog
from trading_system.broker.errors import OrderRejectedError, TransientBrokerError
from trading_system.broker.paper import PaperBroker, PriceBar
from trading_system.broker.ratelimit import RateLimiter
from trading_system.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    RiskDecision,
    Side,
    TargetWeight,
    TradingMode,
)
from trading_system.oms import (
    KillSwitchActiveError,
    OmsStore,
    OrderManager,
    RebalanceConflictError,
    RetryPolicy,
)

IST = timezone(timedelta(hours=5, minutes=30))
SIGNAL = datetime(2026, 11, 9, 16, 0, tzinfo=IST)
OPEN2 = datetime(2026, 11, 10, 9, 15, tzinfo=IST)
OPEN3 = datetime(2026, 11, 11, 9, 15, tzinfo=IST)
D = date(2026, 11, 9)
NB = Instrument("NIFTYBEES", Market.IN, "NSE", "INR")
GB = Instrument("GOLDBEES", Market.IN, "NSE", "INR")
PRICES = {"NIFTYBEES": Decimal("280"), "GOLDBEES": Decimal("60")}


class StubRisk:
    def __init__(self):
        self.kill = False
        self.reject = set()
        self.adjust = {}
        self.calls = []

    def check(self, order, account, prices):
        self.calls.append((order.client_order_id, dict(prices)))
        if order.instrument.symbol in self.reject:
            return RiskDecision(False, order, ("max position exceeded",))
        if order.instrument.symbol in self.adjust:
            return RiskDecision(True, order, ("trimmed",), self.adjust[order.instrument.symbol])
        return RiskDecision(True, order, ("ok",))

    def kill_switch_active(self):
        return self.kill


class FlakyBroker:
    """Wraps a broker; the first ``failures`` submits raise TransientBrokerError.

    With ``lose_response`` the order *is* placed before the error is raised, simulating a timeout
    after the broker accepted the request.
    """

    def __init__(self, inner, failures, lose_response=False, permanent=False):
        self.inner, self.failures, self.lose_response, self.permanent = inner, failures, lose_response, permanent
        self.mode = inner.mode
        self.submits = 0

    def submit(self, order):
        self.submits += 1
        if self.permanent:
            raise OrderRejectedError("RMS: insufficient margin")
        if self.failures > 0:
            self.failures -= 1
            if self.lose_response:
                self.inner.submit(order)
            raise TransientBrokerError("timeout")
        return self.inner.submit(order)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class Clock:
    def __init__(self, t=SIGNAL):
        self.t = t

    def __call__(self):
        return self.t


def tw(inst, w, as_of=D):
    return TargetWeight("momo", inst, Decimal(w), as_of, "rank")


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    audit = AuditLog(tmp_path / "audit.jsonl", clock=clock)
    paper = PaperBroker(tmp_path / "paper.sqlite", market=Market.IN, initial_cash=Decimal("1000000"),
                        audit=audit, clock=clock)
    risk = StubRisk()
    sleeps = []
    store = OmsStore(tmp_path / "oms.sqlite", clock=clock)

    def manager(broker=paper, **kw):
        kw.setdefault("retry", RetryPolicy(max_attempts=3, base_delay=0.1))
        return OrderManager(broker, risk, store, audit, clock=clock, sleep=sleeps.append, **kw)

    return {"paper": paper, "risk": risk, "store": store, "audit": audit, "clock": clock,
            "manager": manager, "sleeps": sleeps, "tmp": tmp_path}


def bars(nb="281", gb="60.5", **kw):
    return {"NIFTYBEES": PriceBar(Decimal(nb), close=Decimal(nb), **kw),
            "GOLDBEES": PriceBar(Decimal(gb), close=Decimal(gb), **kw)}


def test_end_to_end_rebalance_fill_reconcile_statement(env):
    oms = env["manager"]()
    result = oms.rebalance([tw(NB, "0.5"), tw(GB, "0.3")], PRICES)
    assert len(result.orders) == 2 and len(result.submitted) == 2
    assert all(o.status is OrderStatus.SUBMITTED and o.broker_order_id for o in result.orders)
    assert all(o.order.mode is TradingMode.PAPER and o.order.tag == "momo" for o in result.orders)
    assert env["risk"].calls and env["risk"].calls[0][1] == PRICES

    env["paper"].process_session(OPEN2, bars())
    env["clock"].t = OPEN2 + timedelta(hours=7)
    sync = oms.sync()
    assert len(sync.new_fills) == 2 and not sync.errors
    assert {o.status for o in env["store"].orders()} == {OrderStatus.FILLED}
    assert oms.sync().new_fills == ()  # idempotent

    report = oms.reconcile()
    assert report.ok, report.to_markdown()
    assert env["store"].ledger_cash() == env["paper"].get_account().cash

    statement = oms.end_of_day_statement(OPEN2.date(), tz=IST, marks={"NIFTYBEES": Decimal("290")})
    assert len(statement.fills) == 2 and statement.fees > 0
    assert statement.order_counts == {"FILLED": 2} and len(statement.orders) == 2
    assert statement.gross_bought > 0 and statement.gross_sold == 0
    assert statement.reconciliation is not None and statement.reconciliation.ok
    nb_pos = next(p for p in statement.positions if p.symbol == "NIFTYBEES")
    assert nb_pos.marked and nb_pos.unrealized_pnl > 0
    json_path, md_path = statement.write(env["tmp"] / "statements")
    assert json.loads(json_path.read_text())["fills"] == 2
    assert "End-of-day statement 2026-11-10" in md_path.read_text()

    audit = env["audit"]
    assert audit.verify() > 10
    for order in env["store"].orders():
        events = {r["event"] for r in audit.read(client_order_id=order.client_order_id)}
        assert {"order_created", "risk_decision", "submit_attempt", "order_status", "fill",
                "paper_submit", "paper_fill"} <= events
    history = [e.to_status for e in env["store"].events(result.orders[0].client_order_id)]
    assert history == [OrderStatus.NEW, OrderStatus.SUBMITTED, OrderStatus.FILLED]


def test_rebalance_replay_is_idempotent_and_conflicts_detected(env):
    oms = env["manager"]()
    first = oms.rebalance([tw(NB, "0.5")], PRICES)
    second = oms.rebalance([tw(NB, "0.5")], PRICES)
    assert second.replayed
    assert [o.client_order_id for o in first.orders] == [o.client_order_id for o in second.orders]
    assert len(env["paper"].open_orders()) == 1
    with pytest.raises(RebalanceConflictError):
        oms.rebalance([tw(NB, "0.6")], PRICES)
    third = oms.rebalance([tw(NB, "0.6")], PRICES, run_tag="r2")
    assert third.orders[0].client_order_id != first.orders[0].client_order_id


def test_sell_rebalance_and_realized_pnl(env):
    oms = env["manager"]()
    oms.rebalance([tw(NB, "0.5")], PRICES)
    env["paper"].process_session(OPEN2, bars())
    env["clock"].t = OPEN2 + timedelta(hours=7)
    oms.sync()
    result = oms.rebalance([], {"NIFTYBEES": Decimal("300")}, strategy_id="momo", as_of=OPEN2.date())
    assert result.orders[0].order.side is Side.SELL
    env["paper"].process_session(OPEN3, bars(nb="310"))
    env["clock"].t = OPEN3 + timedelta(hours=7)
    oms.sync()
    assert env["store"].ledger_positions() == []
    statement = oms.end_of_day_statement(OPEN3.date(), tz=IST)
    assert statement.realized_pnl > 0 and statement.gross_sold > 0
    assert statement.reconciliation.ok


def test_same_open_sell_books_before_buy_like_the_broker(env):
    """Sell ``z`` and buy ``a`` at one open: the OMS must book the sell first (as the paper broker fills it),
    otherwise the buy is averaged into the basis the sell then realizes against."""
    oms = env["manager"]()
    oms.submit(Order("b0", "momo", NB, Side.BUY, 1, OrderType.MOO, None, SIGNAL, TradingMode.PAPER), PRICES)
    env["paper"].process_session(OPEN2, {"NIFTYBEES": PriceBar(Decimal("100"), close=Decimal("100"))})
    env["clock"].t = OPEN2 + timedelta(hours=7)
    oms.sync()
    later = OPEN2 + timedelta(hours=7)
    oms.submit(Order("z", "momo", NB, Side.SELL, 1, OrderType.MOO, None, later, TradingMode.PAPER), PRICES)
    oms.submit(Order("a", "momo", NB, Side.BUY, 1, OrderType.MOO, None, later, TradingMode.PAPER), PRICES)
    env["paper"].process_session(OPEN3, {"NIFTYBEES": PriceBar(Decimal("120"), close=Decimal("120"))})
    env["clock"].t = OPEN3 + timedelta(hours=7)
    assert not oms.sync().errors
    broker_pos = {p.instrument.symbol: p for p in env["paper"].get_account().positions}["NIFTYBEES"]
    ledger_pos = {p.instrument.symbol: p for p in env["store"].ledger_positions()}["NIFTYBEES"]
    assert ledger_pos.quantity == broker_pos.quantity == 1
    assert ledger_pos.avg_cost == broker_pos.avg_cost
    realized = sum((f.realized_pnl for f in env["store"].fills()), Decimal("0"))
    assert realized.quantize(Decimal("0.01")) == env["paper"].realized_pnl()["NIFTYBEES"] > 0


def test_kill_switch_refuses_and_cancels(env):
    oms = env["manager"]()
    env["risk"].kill = True
    with pytest.raises(KillSwitchActiveError):
        oms.rebalance([tw(NB, "0.5")], PRICES)
    order = Order("k1", "momo", NB, Side.BUY, 1, OrderType.MOO, None, SIGNAL, TradingMode.PAPER)
    record = oms.submit(order, PRICES)
    assert record.status is OrderStatus.REJECTED and "kill switch" in record.reasons[0]
    assert env["paper"].open_orders() == []
    env["risk"].kill = False
    oms.rebalance([tw(NB, "0.5")], PRICES)
    assert len(env["store"].open_orders()) == 1
    env["risk"].kill = True
    cancelled = oms.enforce_kill_switch()
    assert [c.status for c in cancelled] == [OrderStatus.CANCELLED]
    assert env["paper"].open_orders() == []
    assert env["audit"].read(event="kill_switch_enforced")


def test_risk_rejection_and_adjustment(env):
    oms = env["manager"]()
    env["risk"].reject = {"GOLDBEES"}
    env["risk"].adjust = {"NIFTYBEES": 100}
    result = oms.rebalance([tw(NB, "0.5"), tw(GB, "0.3")], PRICES)
    by = {o.order.instrument.symbol: o for o in result.orders}
    assert by["GOLDBEES"].status is OrderStatus.REJECTED
    assert by["GOLDBEES"].reasons == ("max position exceeded",)
    assert by["NIFTYBEES"].status is OrderStatus.SUBMITTED and by["NIFTYBEES"].order.quantity == 100
    assert env["paper"].get_order(by["NIFTYBEES"].client_order_id).order.quantity == 100
    assert len(result.rejected) == 1


def test_transient_errors_retry_with_backoff(env):
    flaky = FlakyBroker(env["paper"], failures=2)
    oms = env["manager"](broker=flaky)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.SUBMITTED and record.attempts == 3
    assert env["sleeps"] == [0.1, 0.2]
    assert env["audit"].read(event="submit_transient_error")


def test_lost_response_does_not_duplicate(env):
    flaky = FlakyBroker(env["paper"], failures=1, lose_response=True)
    oms = env["manager"](broker=flaky)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.SUBMITTED
    assert flaky.submits == 2 and len(env["paper"].open_orders()) == 1


def test_exhausted_retries_leave_new_then_resume(env):
    flaky = FlakyBroker(env["paper"], failures=5)
    oms = env["manager"](broker=flaky)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.NEW and record.last_error == "timeout"
    assert env["audit"].read(event="submit_gave_up")
    flaky.failures = 0
    calls_before = len(env["risk"].calls)
    resumed = oms.resume_pending(PRICES)
    assert resumed[0].status is OrderStatus.SUBMITTED
    assert len(env["risk"].calls) == calls_before  # approval is not re-run on resume


def test_kill_switch_on_resume_withdraws_possible_broker_order(env):
    flaky = FlakyBroker(env["paper"], failures=5, lose_response=True)
    oms = env["manager"](broker=flaky)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.NEW and len(env["paper"].open_orders()) == 1
    env["risk"].kill = True
    refused = oms.resume_pending(PRICES)[0]
    assert refused.status is OrderStatus.CANCELLED  # it existed at the broker and was withdrawn
    assert env["paper"].open_orders() == []


def test_permanent_broker_rejection(env):
    oms = env["manager"](broker=FlakyBroker(env["paper"], failures=0, permanent=True))
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.REJECTED and "insufficient margin" in record.reasons[0]


def test_submit_is_rate_limited(env):
    class Fake:
        def __init__(self):
            self.t = 0.0
            self.sent = []

        def __call__(self):
            return self.t

        def sleep(self, s):
            self.t += s

    fake = Fake()
    limiter = RateLimiter(clock=fake, sleep=fake.sleep)
    risk = env["risk"]
    original = env["paper"].submit

    def timed_submit(order):
        fake.sent.append(fake.t)
        return original(order)

    env["paper"].submit = timed_submit
    oms = env["manager"](rate_limiter=limiter)
    insts = [Instrument(f"S{i:02d}", Market.IN, "NSE", "INR") for i in range(20)]
    for i, inst in enumerate(insts):
        oms.submit(Order(f"o{i}", "momo", inst, Side.BUY, 1, OrderType.MOO, None, SIGNAL, TradingMode.PAPER),
                   {inst.symbol: Decimal("10")})
    assert len(fake.sent) == 20 and risk.calls
    for start in fake.sent:
        assert sum(1 for t in fake.sent if start <= t < start + 1.0) < 10


def test_partial_fills_and_cancel(tmp_path, env):
    paper = PaperBroker(tmp_path / "partial.sqlite", market=Market.IN, initial_cash=Decimal("1000000"),
                        max_participation=Decimal("0.5"), clock=env["clock"])
    oms = env["manager"](broker=paper)
    record = oms.submit(Order("p1", "momo", NB, Side.BUY, 100, OrderType.MOO, None, SIGNAL, TradingMode.PAPER),
                        PRICES)
    paper.process_session(OPEN2, {"NIFTYBEES": PriceBar(Decimal("280"), volume=80)})
    oms.sync()
    record = env["store"].require("p1")
    assert record.status is OrderStatus.PARTIALLY_FILLED and record.filled_quantity == 40
    cancelled = oms.cancel("p1")
    assert cancelled.status is OrderStatus.CANCELLED
    assert oms.cancel("p1").status is OrderStatus.CANCELLED  # idempotent on terminal
    report = oms.reconcile()
    assert report.ok


def test_reconciliation_reports_discrepancies(env):
    oms = env["manager"]()
    oms.initialize_ledger()
    rogue = Order("manual-1", "manual", GB, Side.BUY, 50, OrderType.MOO, None, SIGNAL, TradingMode.PAPER)
    env["paper"].submit(rogue)  # placed outside the OMS
    env["paper"].process_session(OPEN2, bars())
    sync = oms.sync()
    assert [f.client_order_id for f in sync.unknown_fills] == ["manual-1"]
    report = oms.reconcile()
    assert not report.ok and not report.cash_ok
    disc = report.position_discrepancies[0]
    assert (disc.symbol, disc.broker_quantity, disc.ledger_quantity, disc.difference) == ("GOLDBEES", 50, 0, 50)
    assert "MISMATCH" in report.to_markdown()
    assert env["store"].reconciliations()[-1]["ok"] is False
    assert env["audit"].read(event="unknown_fill")


def test_state_persists_across_restart(env):
    oms = env["manager"]()
    first = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    env["store"].close()
    store = OmsStore(env["tmp"] / "oms.sqlite", clock=env["clock"])
    oms2 = OrderManager(env["paper"], env["risk"], store, env["audit"], clock=env["clock"])
    assert store.require(first.client_order_id).status is OrderStatus.SUBMITTED
    replay = oms2.rebalance([tw(NB, "0.5")], PRICES)
    assert replay.replayed and replay.orders[0].client_order_id == first.client_order_id
    env["paper"].process_session(OPEN2, bars())
    assert oms2.sync().new_fills


def test_new_order_cancel_without_broker(env):
    flaky = FlakyBroker(env["paper"], failures=5)
    oms = env["manager"](broker=flaky)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert oms.cancel(record.client_order_id).status is OrderStatus.CANCELLED
    assert oms.cancel_all_open() == []


def test_account_snapshot_shape_used_for_risk(env):
    oms = env["manager"]()
    snapshot = env["paper"].get_account()
    assert isinstance(snapshot, AccountSnapshot)
    order = Order("x1", "momo", NB, Side.BUY, 1, OrderType.MOO, None, SIGNAL, TradingMode.PAPER)
    assert oms.submit(order, PRICES, snapshot).status is OrderStatus.SUBMITTED
    assert oms.submit(order, PRICES).status is OrderStatus.SUBMITTED  # idempotent
    assert env["audit"].read(event="submit_idempotent_skip")

# ----------------------------------------------------------------------------- review regressions
class AmbiguousBroker(FlakyBroker):
    """First submit is placed but times out; later behaviour configurable."""

    def __init__(self, inner, *, later_error=None, cancel_error=None, status_error=None):
        super().__init__(inner, failures=1, lose_response=True)
        self.later_error, self.cancel_error, self.status_error = later_error, cancel_error, status_error

    def submit(self, order):
        if self.failures == 0 and self.later_error is not None:
            self.submits += 1
            raise self.later_error
        return super().submit(order)

    def cancel(self, cid):
        if self.cancel_error is not None:
            raise self.cancel_error
        return self.inner.cancel(cid)

    def get_order_status(self, cid):
        if self.status_error is not None:
            raise self.status_error
        return self.inner.get_order_status(cid)


def test_kill_switch_never_finalises_an_order_still_live_at_broker(env):
    broker = AmbiguousBroker(env["paper"], later_error=TransientBrokerError("down"),
                             cancel_error=TransientBrokerError("cancel timeout"))
    oms = env["manager"](broker=broker)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.NEW and len(env["paper"].open_orders()) == 1
    env["risk"].kill = True
    adopted = oms.resume_pending(PRICES)[0]
    assert adopted.status is OrderStatus.SUBMITTED  # still tracked, not REJECTED
    broker.cancel_error = None
    cancelled = oms.enforce_kill_switch()
    assert [c.status for c in cancelled] == [OrderStatus.CANCELLED]
    assert env["paper"].open_orders() == []


def test_unknown_broker_state_keeps_order_new(env):
    broker = AmbiguousBroker(env["paper"], later_error=TransientBrokerError("down"),
                             cancel_error=TransientBrokerError("x"), status_error=TransientBrokerError("y"))
    oms = env["manager"](broker=broker)
    oms.rebalance([tw(NB, "0.5")], PRICES)
    env["risk"].kill = True
    record = oms.resume_pending(PRICES)[0]
    assert record.status is OrderStatus.NEW and "may be live" in (record.last_error or "")
    assert oms.cancel(record.client_order_id).status is OrderStatus.NEW
    assert env["audit"].read(event="order_state_unresolved")


def test_non_transient_error_after_lost_response_adopts_broker_order(env):
    from trading_system.broker.errors import BrokerError
    broker = AmbiguousBroker(env["paper"], later_error=BrokerError("HTTP 403: lookup forbidden"))
    oms = env["manager"](broker=broker)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.SUBMITTED
    assert env["paper"].open_orders()[0].order.client_order_id == record.client_order_id


def test_cancel_of_new_order_checks_broker_when_previously_sent(env):
    broker = AmbiguousBroker(env["paper"], later_error=TransientBrokerError("down"))
    oms = env["manager"](broker=broker)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.NEW
    assert oms.cancel(record.client_order_id).status is OrderStatus.CANCELLED
    assert env["paper"].open_orders() == []


def test_identical_auction_fills_are_both_booked(env):
    from trading_system.core.models import Fill

    class TwinFillBroker(FlakyBroker):
        def get_fills(self, since):
            return [Fill(cid, "B1", NB, Side.BUY, 5, Decimal("280"), Decimal("1"), OPEN2)
                    for cid in ("twin", "twin")]

        def get_order_status(self, cid):
            return OrderStatus.FILLED

    broker = TwinFillBroker(env["paper"], failures=0)
    oms = env["manager"](broker=broker)
    oms.submit(Order("twin", "momo", NB, Side.BUY, 10, OrderType.MOO, None, SIGNAL, TradingMode.PAPER), PRICES)
    assert len(oms.sync().new_fills) == 2
    assert oms.sync().new_fills == ()
    record = env["store"].require("twin")
    assert record.filled_quantity == 10 and record.status is OrderStatus.FILLED


def test_cancelled_unresolved_new_order_is_never_resent(env):
    broker = AmbiguousBroker(env["paper"], later_error=TransientBrokerError("down"))
    broker.lose_response = False  # nothing reaches the broker, but the OMS cannot know that
    broker.failures = 5
    oms = env["manager"](broker=broker)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.NEW and record.attempts == 3
    broker.cancel_error = TransientBrokerError("x")
    broker.status_error = TransientBrokerError("y")
    assert oms.cancel(record.client_order_id).status is OrderStatus.NEW
    broker.failures, broker.later_error = 0, None
    broker.cancel_error = broker.status_error = None
    resumed = oms.resume_pending(PRICES)[0]
    assert resumed.status is OrderStatus.CANCELLED
    assert env["paper"].open_orders() == [] and broker.submits == 3
    assert env["audit"].read(event="submit_blocked_withdrawal_pending")


def test_rejection_after_lost_response_probes_broker(env):
    broker = AmbiguousBroker(env["paper"], later_error=OrderRejectedError("422 duplicate; lookup failed"))
    oms = env["manager"](broker=broker)
    record = oms.rebalance([tw(NB, "0.5")], PRICES).orders[0]
    assert record.status is OrderStatus.SUBMITTED


class RecordingRisk(StubRisk):
    def __init__(self, fail_fills=0):
        super().__init__()
        self.fills, self.closed, self.fail_fills = [], [], fail_fills

    def on_fill(self, fill):
        if self.fail_fills:
            self.fail_fills -= 1
            raise RuntimeError("risk latched")
        self.fills.append(fill.client_order_id)

    def on_order_closed(self, cid, status):
        self.closed.append((cid, status))


def test_sync_forwards_fills_and_closures_to_risk_durably(env):
    risk = RecordingRisk(fail_fills=1)
    oms = OrderManager(env["paper"], risk, env["store"], env["audit"], clock=env["clock"],
                       sleep=env["sleeps"].append)
    result = oms.rebalance([tw(NB, "0.5"), tw(GB, "0.3")], PRICES)
    env["paper"].process_session(OPEN2, {"NIFTYBEES": PriceBar(Decimal("281"), close=Decimal("281"))})
    env["clock"].t = OPEN2 + timedelta(hours=7)
    first = oms.sync()
    assert risk.fills == [] and any("risk on_fill" in e for e in first.errors)
    oms.sync()  # replayed from the durable cursor once the engine accepts it
    nb_id = next(o.client_order_id for o in result.orders if o.order.instrument.symbol == "NIFTYBEES")
    assert risk.fills == [nb_id]
    oms.sync()
    assert risk.fills == [nb_id], "fills are forwarded exactly once"
    env["paper"].expire_open_orders("day end")
    oms.sync()
    gb_id = next(o.client_order_id for o in result.orders if o.order.instrument.symbol == "GOLDBEES")
    assert risk.closed == [(gb_id, OrderStatus.EXPIRED)]
    oms.sync()
    assert len(risk.closed) == 1


def test_pre_approved_order_skips_second_risk_check(env):
    oms = env["manager"]()
    order = Order("cid-pre-1", "momo", NB, Side.BUY, 10, OrderType.MOO, None, SIGNAL, TradingMode.PAPER)
    decision = RiskDecision(True, order, ("ok",))
    record = oms.submit(order, PRICES, pre_approved=decision)
    assert record.status is OrderStatus.SUBMITTED and env["risk"].calls == []
    again = oms.submit(order, PRICES, pre_approved=decision)
    assert again.status is OrderStatus.SUBMITTED and env["risk"].calls == []
    other = Order("cid-pre-2", "momo", NB, Side.BUY, 10, OrderType.MOO, None, SIGNAL, TradingMode.PAPER)
    with pytest.raises(ValueError, match="pre_approved"):
        oms.submit(other, PRICES, pre_approved=decision)


def test_pre_approved_order_still_respects_kill_switch(env):
    oms = env["manager"]()
    env["risk"].kill = True
    order = Order("cid-pre-3", "momo", NB, Side.BUY, 10, OrderType.MOO, None, SIGNAL, TradingMode.PAPER)
    record = oms.submit(order, PRICES, pre_approved=RiskDecision(True, order, ("ok",)))
    assert record.status is OrderStatus.REJECTED and env["paper"].open_orders() == []


def test_rereconciling_an_older_session_keeps_its_statement_and_snapshots(env):
    from types import SimpleNamespace

    from trading_system.app.execution import OmsReconciler
    from trading_system.ops.pipeline import step_reconcile, step_report

    oms = env["manager"]()
    oms.rebalance([tw(NB, "0.5")], PRICES)  # Monday: submitted, not filled
    reconciler = OmsReconciler(oms, lambda _d: PRICES, env["tmp"] / "statements", IST)
    monday = reconciler.reconcile(Market.IN, D)
    assert monday.ok and not monday.books_after_session and not monday.account.positions
    json_path, md_path = reconciler.last_paths
    statement_before = (json_path.read_text(encoding="utf-8"), md_path.read_text(encoding="utf-8"))

    env["paper"].process_session(OPEN2, bars())  # Tuesday's open fills it
    env["clock"].t = OPEN2 + timedelta(hours=7)
    recorded = []
    ctx = SimpleNamespace(
        components=SimpleNamespace(reconciler=reconciler, broker=env["paper"], benchmark_source=None),
        artifacts={}, summary={}, market=Market.IN, session_date=D, mode=TradingMode.PAPER, run_id="r",
        store=SimpleNamespace(record_equity=lambda *a: recorded.append(("equity", a)),
                              record_positions=lambda *a: recorded.append(("positions", a))))
    assert step_reconcile(ctx) == {"ok": True, "breaks": []}  # reconcile Monday again
    assert ctx.artifacts["account"].positions  # the books now hold Tuesday's NIFTYBEES ...
    assert reconciler.last_paths is None
    assert (json_path.read_text(encoding="utf-8"), md_path.read_text(encoding="utf-8")) == statement_before
    report = step_report(ctx)
    assert recorded == [] and "snapshot" in report  # ... which must not become Monday's equity/positions


@pytest.mark.parametrize(("start", "funded"), [("1.50", False), ("2.50", True)])
def test_sell_rejected_for_fees_stays_consistent_in_oms_and_reconciles(env, start, funded):
    from trading_system.broker.costs import USCostModel, USRates

    ny = timezone(timedelta(hours=-5))
    spy = Instrument("SPY", Market.US, "NYSE Arca", "USD")
    rates = USRates(commission_per_order=Decimal("1"), sec_fee_per_million=Decimal("0"),
                    finra_taf_per_share=Decimal("0"))
    paper = PaperBroker(env["tmp"] / "us.sqlite", market=Market.US, initial_cash=Decimal(start),
                        cost_model=USCostModel(rates, slippage_bps_default=Decimal("0")), clock=env["clock"])
    oms = env["manager"](broker=paper)
    oms.initialize_ledger()
    prices = {"SPY": Decimal("0.50")}
    oms.submit(Order("b", "etf", spy, Side.BUY, 1, OrderType.MOO, None,
                     datetime(2026, 11, 9, 16, 5, tzinfo=ny), TradingMode.PAPER), prices)
    paper.process_session(datetime(2026, 11, 10, 9, 30, tzinfo=ny), {"SPY": PriceBar(Decimal("0.50"))})
    oms.sync()
    oms.submit(Order("s", "etf", spy, Side.SELL, 1, OrderType.MOO, None,
                     datetime(2026, 11, 10, 16, 5, tzinfo=ny), TradingMode.PAPER), prices)
    paper.process_session(datetime(2026, 11, 11, 9, 30, tzinfo=ny), {"SPY": PriceBar(Decimal("0.50"))})
    result = oms.sync()
    record = env["store"].require("s")
    if funded:
        assert record.status is OrderStatus.FILLED and [f.client_order_id for f in result.new_fills] == ["s"]
        assert env["store"].ledger_cash() == Decimal("0.50") and env["store"].ledger_positions() == []
    else:  # 0 + 0.50 - 1.00 fee would leave -0.50 cash: no phantom fill anywhere
        assert record.status is OrderStatus.REJECTED and result.new_fills == ()
        assert any("insufficient cash to cover sell fees" in r for r in record.reasons)
        assert [f.fill.client_order_id for f in env["store"].fills()] == ["b"]
        assert env["store"].ledger_cash() == Decimal("0")
        assert [(p.instrument.symbol, p.quantity) for p in env["store"].ledger_positions()] == [("SPY", 1)]
    assert oms.reconcile().ok
