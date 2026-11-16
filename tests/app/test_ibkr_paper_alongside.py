"""U.S. strategy on IBKR paper alongside the simulator: companion runs, fail-closed IBKR session probe,
ledger cash sync for an INR-base IBKR paper account, and the read-only IBKR-vs-simulator comparison."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_system.app import factory
from trading_system.app.config import load_app_config
from trading_system.app.factory import BrokerUnavailableError, MarketPaths, build_broker, read_broker_binding
from trading_system.broker.audit import AuditLog
from trading_system.broker.ibkr import IBAccountValue, IBKRBroker, IBPosition
from trading_system.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from trading_system.oms import OmsStore, OrderManager
from trading_system.ops.cli import main
from trading_system.ops.companion import CHILD_FLAG, run_companions, user_config_file
from trading_system.ops.config import ConfigError, load_settings
from trading_system.ops.state import StateStore
from trading_system.ui.compare import CompareSources, build_comparison, compare_sources, format_text

NOW = datetime(2026, 11, 17, 3, 45, tzinfo=UTC)


def base_env(home: Path, **extra: str) -> dict[str, str]:
    return {"TS_HOME": str(home), "TS__SECRETS__USE_KEYRING": "false", "TS__LOGGING__CONSOLE": "false",
            "TS__MAINTENANCE__ENABLED": "false", **extra}


# ---------------------------------------------------------------- companion configuration and runner


def test_companion_config_allows_only_sandbox(tmp_path: Path) -> None:
    s = load_settings("paper", environ=base_env(tmp_path, TS__COMPANION__ENVIRONMENTS="sandbox"),
                      validate_secrets=False)
    assert s.companions == ("sandbox",) and s.companion_timeout == timedelta(minutes=60)
    assert load_settings("paper", environ=base_env(tmp_path), validate_secrets=False).companions == ()
    for bad, env in (("live", "paper"), ("paper", "sandbox"), ("backtest", "paper")):
        with pytest.raises(ConfigError, match=r"companion\.environments"):
            load_settings(env, environ=base_env(tmp_path, TS__COMPANION__ENVIRONMENTS=bad), validate_secrets=False)
    # The same (shared) setting reaching the sandbox itself is ignored there.
    assert load_settings("sandbox", environ=base_env(tmp_path, TS__COMPANION__ENVIRONMENTS="sandbox"),
                         validate_secrets=False).companions == ()


def test_packaged_sandbox_runs_us_after_the_paper_run(tmp_path: Path) -> None:
    paper = load_settings("paper", environ=base_env(tmp_path), validate_secrets=False)
    sandbox = load_settings("sandbox", environ=base_env(tmp_path), validate_secrets=False)
    assert (paper.schedules[Market.US].run_time.isoformat(), sandbox.schedules[Market.US].run_time.isoformat()) \
        == ("09:00:00", "09:10:00")
    assert sandbox.paths.state_dir != paper.paths.state_dir
    # Backup retention counts every archive in its folder: sandbox archives must never push out paper ones.
    assert sandbox.paths.backup_dir != paper.paths.backup_dir and sandbox.paths.backup_extra == ()


class FakeRunner:
    def __init__(self, returncode: int = 0, exc: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.returncode, self.exc = returncode, exc

    def __call__(self, cmd: list[str], **kwargs: Any) -> Any:
        self.calls.append({"cmd": cmd, **kwargs})
        kwargs["stdout"].write("child output\n")
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(cmd, self.returncode)


def test_run_companions_starts_isolated_sandbox_tick_and_logs(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text("[companion]\nenvironments = [\"sandbox\"]\n", encoding="utf-8")
    env = base_env(tmp_path, TS_CONFIG_FILE=str(cfg))
    s = load_settings("paper", environ=env, validate_secrets=False)
    assert user_config_file(s) == cfg
    runner = FakeRunner(returncode=1)
    (result,) = run_companions(s, environ=env, runner=runner, python="py")
    call = runner.calls[0]
    assert call["cmd"] == ["py", "-m", "trading_system", "--env", "sandbox", "--config", str(cfg), "scheduler",
                           "--once"]
    assert call["env"]["TS_ENV"] == "sandbox" and call["env"][CHILD_FLAG] == "paper"
    assert call["timeout"] == 3600 and call["check"] is False
    assert result["status"] == "failed" and result["exit_code"] == 1
    log = (tmp_path / "var" / "sandbox" / "logs" / "task-companion.log").read_text(encoding="utf-8")
    assert "START companion env=sandbox of=paper" in log and "child output" in log and "result=1" in log
    assert not (tmp_path / "var" / "paper" / "logs" / "task-companion.log").exists()
    # A companion never starts companions of its own.
    assert run_companions(s, environ={**env, CHILD_FLAG: "paper"}, runner=runner) == []
    assert len(runner.calls) == 1


def test_run_companions_timeout_and_errors_never_raise(tmp_path: Path) -> None:
    env = base_env(tmp_path, TS__COMPANION__ENVIRONMENTS="sandbox")
    s = load_settings("paper", environ=env, validate_secrets=False)
    (timed_out,) = run_companions(s, environ=env, runner=FakeRunner(exc=subprocess.TimeoutExpired("x", 1)))
    assert timed_out["status"] == "timeout"
    (broken,) = run_companions(s, environ=env, runner=FakeRunner(exc=OSError("no python")))
    assert broken["status"] == "error" and "no python" in broken["error"]


def test_scheduler_tick_exit_code_ignores_the_companion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_system.ops.companion as companion

    seen: list[str] = []

    def fake(settings: Any, **kwargs: Any) -> list[dict[str, Any]]:
        seen.append(settings.environment)
        raise RuntimeError("sandbox crashed")

    monkeypatch.setattr(companion, "run_companions", fake)
    env = base_env(tmp_path, TS__COMPANION__ENVIRONMENTS="sandbox", TS__TRADING__MARKETS="US")
    clock = lambda: datetime(2026, 11, 14, 12, 0, tzinfo=UTC)  # Saturday: nothing due
    out: list[str] = []

    class Out:
        def write(self, text: str) -> int:
            out.append(text)
            return len(text)

    code = main(["--env", "paper", "scheduler", "--once", "--demo"], stdout=Out(), clock=clock,  # type: ignore[arg-type]
                environ=env)
    assert code == 0 and seen == ["paper"]


# ---------------------------------------------------------------- IBKR session probe: fail closed, no fallback


class FakeIB:
    def __init__(self, *, fail: bool = False) -> None:
        self.connected, self.fail = False, fail

    def connect(self, host: str, port: int, client_id: int, timeout: float) -> None:
        if self.fail:
            raise TimeoutError()
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def set_error_handler(self, handler: Callable[[int, int, str], None]) -> None:
        pass

    def managed_accounts(self) -> list[str]:
        return ["DUR346129"]

    def account_values(self, account: str) -> list[IBAccountValue]:
        return [IBAccountValue("TradingType-S", "STKCASH"), IBAccountValue("CashBalance", "1000000", "BASE"),
                IBAccountValue("ExchangeRate", "94", "USD")]

    def positions(self, account: str) -> list[IBPosition]:
        return []


def _ibkr_app(tmp_path: Path) -> Any:
    path = tmp_path / "app.toml"
    path.write_text('[US]\nbroker = "ibkr_paper"\nbroker_fallback = "alpaca_paper"\n[US.broker_options]\n'
                    'account = "DUR346129"\nfx_mode = "convert_base"\n', encoding="utf-8")
    return load_app_config("sandbox", Market.US, user_file=path)


def _patch_construct(monkeypatch: pytest.MonkeyPatch, *, gateway_session_ok: bool) -> list[str]:
    built: list[str] = []

    def construct(name: str, app: Any, settings: Any, **kwargs: Any) -> Any:
        built.append(name)
        if name == "ibkr_paper":
            return IBKRBroker(mode=TradingMode.SANDBOX, account="DUR346129", fx_mode="convert_base",
                              client_factory=lambda: FakeIB(fail=not gateway_session_ok), sleep=lambda s: None,
                              max_reconnect_attempts=1)
        return object()

    monkeypatch.setattr(factory, "construct_broker", construct)
    return built


def test_gateway_listening_but_not_logged_in_skips_without_fallback(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    built = _patch_construct(monkeypatch, gateway_session_ok=False)
    s = load_settings("sandbox", environ=base_env(tmp_path), validate_secrets=False)
    paths = MarketPaths.for_settings(s, Market.US)
    with pytest.raises(BrokerUnavailableError, match="No other broker is tried"):
        build_broker(_ibkr_app(tmp_path), s, paths, AuditLog(paths.audit_log), lambda: NOW)
    assert built == ["ibkr_paper"]  # Alpaca (configured as fallback) was never built
    assert read_broker_binding(paths.root, Market.US) is None  # nothing bound to a broker that did not work


def test_logged_in_gateway_binds_the_us_sandbox_state_to_ibkr(tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_construct(monkeypatch, gateway_session_ok=True)
    s = load_settings("sandbox", environ=base_env(tmp_path), validate_secrets=False)
    paths = MarketPaths.for_settings(s, Market.US)
    broker = build_broker(_ibkr_app(tmp_path), s, paths, AuditLog(paths.audit_log), lambda: NOW)
    assert isinstance(broker, IBKRBroker) and broker.get_account().account_id == "DUR346129"
    assert read_broker_binding(paths.root, Market.US) == "ibkr_paper"


# ---------------------------------------------------------------- ledger cash sync (INR base / FX revaluation)


SPY = Instrument("SPY", Market.US, "ARCA", "USD")


class CashBroker:
    mode = TradingMode.SANDBOX
    ledger_cash_sync = True

    def __init__(self, cash: str, positions: tuple[Position, ...] = (), equity: str = "10600") -> None:
        self.cash, self.positions, self.equity = Decimal(cash), positions, Decimal(equity)

    def get_account(self) -> AccountSnapshot:
        return AccountSnapshot("DUR346129", self.mode, "USD", self.cash, self.positions, self.equity, NOW)


def _oms(tmp_path: Path, broker: Any) -> OrderManager:
    oms = OrderManager(broker, None, OmsStore(tmp_path / "oms.sqlite"), AuditLog(tmp_path / "audit.jsonl"),  # type: ignore[arg-type]
                       clock=lambda: NOW)
    oms.initialize_ledger()
    return oms


def test_ledger_cash_follows_ibkr_fx_revaluation_when_positions_agree(tmp_path: Path) -> None:
    broker = CashBroker("10638.30")  # INR 10,00,000 at 94.00
    oms = _oms(tmp_path, broker)
    broker.cash = Decimal("10604.45")  # next day: INR 10,00,000 at 94.30
    adj = oms.sync_ledger_cash()
    assert adj is not None and adj["kind"] == "cash_sync" and Decimal(str(adj["amount"])) == Decimal("-33.85")
    assert oms.store.ledger_cash() == Decimal("10604.45") and oms.reconcile().ok
    assert oms.sync_ledger_cash() is None  # nothing left to adopt


def test_ledger_cash_sync_refuses_when_positions_differ_or_jump_is_large(tmp_path: Path) -> None:
    broker = CashBroker("10638.30")
    oms = _oms(tmp_path, broker)
    broker.positions = (Position(SPY, 1, Decimal("600")),)  # a fill not booked yet: positions differ
    broker.cash = Decimal("10038.30")
    assert oms.sync_ledger_cash() is None and oms.store.ledger_cash() == Decimal("10638.30")
    broker.positions = ()
    broker.cash = Decimal("9000")  # > 5% of equity: left for reconciliation to flag
    assert oms.sync_ledger_cash() is None and not oms.reconcile().ok


def test_paper_broker_cash_is_never_synced(tmp_path: Path) -> None:
    broker = CashBroker("100000")
    broker.ledger_cash_sync = False  # type: ignore[misc]
    oms = _oms(tmp_path, broker)
    broker.cash = Decimal("99990")
    assert oms.sync_ledger_cash() is None


# ---------------------------------------------------------------- read-only comparison


def _order(cid: str, symbol: str, side: Side, qty: Any) -> Order:
    inst = Instrument(symbol, Market.US, "SMART", "USD", fractionable=True)
    return Order(cid, "US-core", inst, side, qty, OrderType.MOO, None, NOW, TradingMode.SANDBOX)


def _fill(store: OmsStore, order: Order, price: str, fees: str = "0.35") -> None:
    store.insert(order)
    store.transition(order.client_order_id, OrderStatus.SUBMITTED)
    store.apply_fill(Fill(order.client_order_id, "b", order.instrument, order.side, order.quantity, Decimal(price),
                          Decimal(fees), NOW))
    store.transition(order.client_order_id, OrderStatus.FILLED)


def build_states(root: Path) -> CompareSources:
    sim_state, ibkr_state = root / "var" / "paper" / "state", root / "var" / "sandbox" / "state"
    for state, series, equity in ((sim_state, "portfolio:paper", (100000.0, 101000.0, 102000.0)),
                                  (ibkr_state, "portfolio:sandbox", (None, 10600.0, 10812.0))):
        (state / "markets" / "US").mkdir(parents=True)
        ops = StateStore(state / "ops.sqlite")
        for day, value in zip(("2026-11-13", "2026-11-16", "2026-11-17"), equity, strict=True):
            if value is not None:
                ops.record_equity("US", series, date.fromisoformat(day), value)
    sim_ops, ibkr_ops = StateStore(sim_state / "ops.sqlite"), StateStore(ibkr_state / "ops.sqlite")
    sim_ops.record_positions("US", date(2026, 11, 17), [
        {"symbol": "SPY", "quantity": 70, "avg_cost": 600, "last_price": 600, "market_value": 42000},
        {"symbol": "AAPL", "quantity": 1, "avg_cost": 200, "last_price": 204, "market_value": 204}])
    ibkr_ops.record_positions("US", date(2026, 11, 17), [
        {"symbol": "SPY", "quantity": 7, "avg_cost": 600, "last_price": 600, "market_value": 4200},
        {"symbol": "XLK", "quantity": 1, "avg_cost": 250, "last_price": 250, "market_value": 250}])
    sim = OmsStore(sim_state / "markets" / "US" / "oms.sqlite")
    _fill(sim, _order("US-core-20261116-B-SPY-1", "SPY", Side.BUY, 70), "600.00")
    _fill(sim, _order("US-core-20261116-S-MSFT-1", "MSFT", Side.SELL, 2), "400.00")
    ibkr = OmsStore(ibkr_state / "markets" / "US" / "oms.sqlite")
    _fill(ibkr, _order("US-core-20261116-B-SPY-1", "SPY", Side.BUY, 7), "600.30")
    _fill(ibkr, _order("US-core-20261116-S-MSFT-1", "MSFT", Side.SELL, Decimal("0.2")), "399.60")
    _fill(ibkr, _order("US-core-20261116-B-XLK-1", "XLK", Side.BUY, 1), "250.00")
    rejected = _order("US-core-20261116-B-AAPL-1", "AAPL", Side.BUY, Decimal("0.1"))
    ibkr.insert(rejected)
    ibkr.transition(rejected.client_order_id, OrderStatus.REJECTED, detail="IBKR: fractional not permitted")
    ibkr.set_error(rejected.client_order_id, "IBKR rejected order: fractional shares not permitted")
    ibkr_ops.record_skip(run_id="daily-US-x", kind="daily", market="US", session_date=date(2026, 11, 16),
                         mode="SANDBOX", reason="components unavailable: IB Gateway not logged in")
    MarketPaths(ibkr_state / "markets" / "US").bind_broker("ibkr_paper", NOW)
    for store in (sim, ibkr):
        store.close()
    return CompareSources(sim_state, ibkr_state)


def test_comparison_in_percent_terms(tmp_path: Path) -> None:
    cmp = build_comparison(build_states(tmp_path))
    eq = cmp["equity"]
    assert cmp["broker"] == "ibkr_paper" and eq["start"] == "2026-11-16"
    assert eq["ibkr_return"] == pytest.approx(0.02) and eq["sim_return"] == pytest.approx(102000 / 101000 - 1)
    assert eq["difference"] == pytest.approx(0.02 - (102000 / 101000 - 1))
    fills = {(r["symbol"], r["side"]): r for r in cmp["fills"]["rows"]}
    assert fills[("SPY", "BUY")]["slippage_bps"] == pytest.approx(5.0)  # paid 0.30 more on 600: IBKR worse
    assert fills[("MSFT", "SELL")]["slippage_bps"] == pytest.approx(10.0)  # sold 0.40 lower: IBKR worse
    assert [r["symbol"] for r in cmp["fills"]["unmatched"]] == ["XLK"]
    assert cmp["fills"]["summary"]["matched"] == 2
    rj = cmp["rejections"]
    assert (rj["ibkr_orders"], rj["ibkr_rejected"]) == (4, 1) and "fractional" in rj["rows"][0]["last_error"]
    h = {r["symbol"]: r for r in cmp["holdings"]["rows"]}
    assert h["SPY"]["ibkr_weight"] == pytest.approx(4200 / 10812)
    assert h["SPY"]["sim_weight"] == pytest.approx(42000 / 102000)
    assert (h["XLK"]["where"], h["AAPL"]["where"]) == ("IBKR only", "simulator only")
    assert cmp["last_run"]["status"] == "skipped" and "IB Gateway" in cmp["last_run"]["reason"]
    text = format_text(cmp)
    assert "+5.0 bp" in text and "1 rejected" in text and "XLK" in text


def tree_digest(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_report_compare_cli_is_read_only(tmp_path: Path) -> None:
    build_states(tmp_path)
    before = tree_digest(tmp_path / "var")
    out: list[str] = []

    class Out:
        def write(self, text: str) -> int:
            out.append(text)
            return len(text)

    env = base_env(tmp_path)
    assert main(["report", "--compare"], stdout=Out(), environ=env) == 0  # type: ignore[arg-type]
    assert "IBKR paper (sandbox, broker ibkr_paper)" in "".join(out)
    out.clear()
    assert main(["report", "--compare", "--json"], stdout=Out(), environ=env) == 0  # type: ignore[arg-type]
    assert json.loads("".join(out))["fills"]["summary"]["matched"] == 2
    assert tree_digest(tmp_path / "var") == before
    src = compare_sources(load_settings("paper", environ=env, validate_secrets=False), env)
    assert src == CompareSources((tmp_path / "var" / "paper" / "state").resolve(),
                                 (tmp_path / "var" / "sandbox" / "state").resolve())


def test_comparison_without_sandbox_state(tmp_path: Path) -> None:
    src = CompareSources(tmp_path / "p", tmp_path / "s")
    cmp = build_comparison(src)
    assert not cmp["available"] and "first IBKR paper run has not happened" in format_text(cmp)
    assert not (tmp_path / "s").exists()
    # Sandbox state created (e.g. by `--env sandbox status`) but no IBKR run/holdings yet: nothing to compare.
    full = build_states(tmp_path / "full")
    empty = tmp_path / "empty"
    empty.mkdir()
    StateStore(empty / "ops.sqlite")
    cmp = build_comparison(CompareSources(full.sim_state, empty))
    assert not cmp["available"] and cmp["holdings"]["rows"] == []


def test_dashboard_performance_section(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from trading_system.ui.app import create_app
    from trading_system.ui.production import UiConfig

    src = build_states(tmp_path)
    before = tree_digest(tmp_path / "var")
    cfg = UiConfig(environment="paper", mode="PAPER", state_dir=src.sim_state, report_dir=tmp_path / "reports",
                   research_dir=tmp_path / "research", markets=("US",), compare=src)
    with TestClient(create_app(cfg, clock=lambda: NOW), base_url="http://127.0.0.1") as client:
        html = client.get("/performance").text
        assert "IBKR paper vs simulator" in html and "+5.0 bp" in html and "fractional" in html
        data = client.get("/api/performance").json()
        assert data["comparison"]["holdings"]["ibkr_only"] == 1
        assert data["charts"]["cmp-US"]["series"][0]["name"] == "IBKR paper"
    no_cmp = dataclasses.replace(cfg, compare=None)
    with TestClient(create_app(no_cmp, clock=lambda: NOW), base_url="http://127.0.0.1") as client:
        assert "IBKR paper vs simulator" not in client.get("/performance").text
    assert tree_digest(tmp_path / "var") == before
