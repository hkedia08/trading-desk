"""Sandbox broker wiring: per-market broker choice, fallback, sticky binding, `broker check` (no network)."""

from __future__ import annotations

import dataclasses
import io
import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_system.app.broker_check import check_brokers
from trading_system.app.config import AppConfigError, load_app_config
from trading_system.app.factory import (
    BrokerNotConfiguredError,
    BrokerUnavailableError,
    LiveNotWiredError,
    MarketPaths,
    _sleeve_strategy,
    build_broker,
    construct_broker,
    read_broker_binding,
)
from trading_system.broker.alpaca import AlpacaBroker
from trading_system.broker.audit import AuditLog
from trading_system.broker.dhan import DhanBroker, DhanEndpoint
from trading_system.broker.errors import LiveTradingNotAuthorizedError
from trading_system.broker.ibkr import IBAccountValue, IBKRBroker
from trading_system.broker.idmap import OrderIdMap
from trading_system.broker.kite import KiteBroker
from trading_system.core.models import Market, TradingMode
from trading_system.ops.cli import main
from trading_system.ops.config import Settings, load_settings

NOW = datetime(2026, 11, 10, 12, tzinfo=UTC)
CRED_VARS = ("TS_DHAN_CLIENT_ID", "TS_DHAN_ACCESS_TOKEN", "KITE_API_KEY", "KITE_ACCESS_TOKEN", "ALPACA_API_KEY_ID",
             "ALPACA_API_SECRET_KEY", "TS_ALPACA_KEY_ID", "TS_ALPACA_SECRET_KEY")
DHAN = {"TS_DHAN_CLIENT_ID": "1100", "TS_DHAN_ACCESS_TOKEN": "tok"}
KITE = {"KITE_API_KEY": "k", "KITE_ACCESS_TOKEN": "t"}


@pytest.fixture(autouse=True)
def _no_ambient_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in CRED_VARS:
        monkeypatch.delenv(name, raising=False)


def base_env(home: Path, **extra: str) -> dict[str, str]:
    env = {"TS_HOME": str(home), "TS__SECRETS__USE_KEYRING": "false", "TS__LOGGING__CONSOLE": "false",
           "TS__PIPELINE__COMPONENTS_FACTORY": "", "TS__MAINTENANCE__ENABLED": "false"}
    env.update(extra)
    return env


def sandbox(tmp_path: Path, **extra: str) -> Settings:
    return load_settings("sandbox", environ=base_env(tmp_path, **extra), validate_secrets=False)


def user_config(tmp_path: Path, text: str) -> str:
    path = tmp_path / "app.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


class FakeIB:
    def __init__(self) -> None:
        self.connected = False

    def connect(self, host: str, port: int, client_id: int, timeout: float) -> None:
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
        return [IBAccountValue("TradingType-S", "STKMRGN"), IBAccountValue("NetLiquidation", "1000000", "INR"),
                IBAccountValue("CashBalance", "1000000", "BASE"), IBAccountValue("ExchangeRate", "88", "USD")]

    def positions(self, account: str) -> list[Any]:
        return []

    def qualify_stock(self, symbol: str) -> bool:
        return True

    def find_orders(self, order_ref: str, *, strict: bool = False) -> list[Any]:
        return []

    def executions(self) -> list[Any]:
        return []


# ---------------------------------------------------------------- packaged config

def test_packaged_sandbox_and_paper_wiring() -> None:
    in_cfg = load_app_config("sandbox", Market.IN)
    assert (in_cfg.broker, in_cfg.broker_fallback, dict(in_cfg.broker_options)) == \
        ("dhan_sandbox", "kite_dry_run", {"amo_time": "OPEN"})
    us_cfg = load_app_config("sandbox", Market.US)
    assert (us_cfg.broker, us_cfg.broker_fallback) == ("alpaca_paper", None)
    for market in Market:
        paper = load_app_config("paper", market)
        assert paper.broker == "paper" and paper.broker_fallback is None and not paper.broker_options


def test_packaged_sleeve_schedule_is_identical_in_paper_and_sandbox() -> None:
    changeover = date(2026, 11, 30)
    expected = {
        Market.IN: [("in_momentum", "0.5", None, None, {}),
                    ("in_etf_dual_momentum", "0.5", None, changeover, {}),
                    ("in_buy_hold", "0.5", changeover, None, {"rebalance": "month_end"})],
        Market.US: [("us_core_satellite", "0.5", None, changeover, {}),
                    ("us_etf_dual_momentum", "0.5", None, changeover, {}),
                    ("us_core_satellite", "1.0", changeover, None, {})]}
    for env in ("paper", "sandbox"):
        for market in Market:
            sleeves = load_app_config(env, market).sleeves
            assert [(s.strategy, str(s.allocation), s.effective_from, s.effective_until, dict(s.params))
                    for s in sleeves] == expected[market], (env, market)


SLEEVE = '[[IN.sleeves]]\nstrategy = "{}"\nallocation = "{}"\n{}\n'


@pytest.mark.parametrize(("text", "match"), [
    (SLEEVE.format("in_momentum", "1", "effective_from = 2026-11-30T00:00:00"), "date-time"),
    (SLEEVE.format("in_momentum", "1", 'effective_until = "30/11/2026"'), "expected a date"),
    (SLEEVE.format("in_momentum", "1", "effective_from = 2026-11-30"), "No sleeve is active before"),
    (SLEEVE.format("in_momentum", "1", "") + SLEEVE.format("in_buy_hold", "0.5", "effective_from = 2026-11-30"),
     r"sum to 1\.5 > 1 \(active from 2026-11-30\)"),
])
def test_sleeve_schedule_validation(tmp_path: Path, text: str, match: str) -> None:
    with pytest.raises(AppConfigError, match=match):
        load_app_config("paper", Market.IN, user_file=user_config(tmp_path, text))


def test_buy_hold_sleeve_cadence_param() -> None:
    held: Callable[[], set[str]] = set
    default = _sleeve_strategy("in_buy_hold", Market.IN, {}, None, held)
    assert (default.rebalance.month_end, default.rebalance.initial_build) == (False, True)
    monthly = _sleeve_strategy("in_buy_hold", Market.IN, {"rebalance": "month_end"}, None, held)
    assert (monthly.rebalance.month_end, monthly.rebalance.initial_build) == (True, False)
    with pytest.raises(ValueError, match=r"params\.rebalance"):
        _sleeve_strategy("us_buy_hold", Market.US, {"rebalance": "weekly"}, None, held)
    with pytest.raises(ValueError, match="frozen"):
        _sleeve_strategy("in_momentum", Market.IN, {"rebalance": "month_end"}, lambda d: [], held)


@pytest.mark.parametrize(("text", "match"), [
    ('[IN]\nbroker = "alpaca_paper"\n', "cannot trade"),
    ('[US]\nbroker = "dhan_sandbox"\n', "cannot trade"),
    ('[IN]\nbroker_fallback = "paper"\n', "non-paper"),
    ('[IN]\nbroker_fallback = "dhan_sandbox"\n', "differ"),
    ('[IN]\nbroker_fallback = "ibkr_paper"\n', "differ"),
    ('[IN]\nbroker = "dhan_live"\n', "LIVE brokers are not wired"),
    ('[IN]\nbroker_options = "x"\n', "table"),
])
def test_config_validation(tmp_path: Path, text: str, match: str) -> None:
    market = Market.US if "[US]" in text else Market.IN
    with pytest.raises(AppConfigError, match=match):
        load_app_config("sandbox", market, user_file=user_config(tmp_path, text))


def test_paper_env_rejects_fallback_on_paper_broker(tmp_path: Path) -> None:
    with pytest.raises(AppConfigError, match="non-paper"):
        load_app_config("paper", Market.IN, user_file=user_config(tmp_path, '[IN]\nbroker_fallback = "kite_dry_run"\n'))


# ---------------------------------------------------------------- construct_broker

def construct(name: str, settings: Settings, market: Market = Market.IN, environ: dict[str, str] | None = None,
              app: Any = None, **kwargs: Any) -> Any:
    app = app or load_app_config("sandbox", market)
    return construct_broker(name, app, settings, id_map=OrderIdMap, audit=None, clock=lambda: NOW,
                            environ=environ or {}, **kwargs)


def test_construct_dhan_modes(tmp_path: Path) -> None:
    s = sandbox(tmp_path)
    b = construct("dhan_sandbox", s, environ=DHAN)
    assert isinstance(b, DhanBroker) and b.endpoint is DhanEndpoint.SANDBOX and b.mode is TradingMode.SANDBOX
    assert b.amo_time == "OPEN" and b.instruments.cache_dir == s.paths.state_dir / "brokers" / "dhan"
    assert construct("dhan_dry_run", s, environ=DHAN).dry_run
    with pytest.raises(BrokerNotConfiguredError, match="KYC"):
        construct("dhan_sandbox", s)


def test_construct_kite_and_alpaca(tmp_path: Path) -> None:
    s = sandbox(tmp_path)
    assert isinstance(construct("kite_dry_run", s, environ=KITE), KiteBroker)
    with pytest.raises(BrokerUnavailableError, match="KITE_API_KEY"):
        construct("kite_dry_run", s)
    # Keys stored through the secrets CLI (registry names) are used by the alpaca_paper broker too.
    alpaca = construct("alpaca_paper", s, Market.US, {"TS_ALPACA_KEY_ID": "PKX", "TS_ALPACA_SECRET_KEY": "sss"})
    assert isinstance(alpaca, AlpacaBroker) and alpaca.base_url == "https://paper-api.alpaca.markets"
    with pytest.raises(BrokerUnavailableError, match="alpaca_key_id"):
        construct("alpaca_paper", s, Market.US)


def test_construct_ibkr_options(tmp_path: Path) -> None:
    s = sandbox(tmp_path)
    app = load_app_config("sandbox", Market.US, user_file=user_config(tmp_path, (
        '[US]\nbroker = "ibkr_paper"\nbroker_fallback = "alpaca_paper"\n[US.broker_options]\nport = 7497\n'
        'allow_margin_paper_account = true\nfx_mode = "convert_base"\nclient_id = 5\n')))
    b = construct("ibkr_paper", s, Market.US, app=app, ibkr_client_factory=FakeIB)
    assert isinstance(b, IBKRBroker) and (b.port, b.client_id, b.fx_mode) == (7497, 5, "convert_base")
    assert b.get_account().cash == (Decimal(1000000) / 88).quantize(Decimal("0.01"))
    live = dataclasses.replace(app, broker_options={"port": 4001})
    with pytest.raises(LiveTradingNotAuthorizedError):
        construct("ibkr_paper", s, Market.US, app=live, ibkr_client_factory=FakeIB)
    bad = dataclasses.replace(app, broker_options={"prot": 1})
    with pytest.raises(BrokerUnavailableError, match="unknown option"):
        construct("ibkr_paper", s, Market.US, app=bad, ibkr_client_factory=FakeIB)


def test_ibkr_without_gateway_is_unavailable(tmp_path: Path) -> None:
    pytest.importorskip("ib_async")
    app = dataclasses.replace(load_app_config("sandbox", Market.US), broker="ibkr_paper",
                              broker_options={"port": 1})
    with pytest.raises(BrokerUnavailableError, match="not listening"):
        construct("ibkr_paper", sandbox(tmp_path), Market.US, app=app)


def test_live_is_not_wired(tmp_path: Path) -> None:
    live = dataclasses.replace(sandbox(tmp_path), mode=TradingMode.LIVE)
    app = load_app_config("sandbox", Market.IN)
    with pytest.raises(LiveNotWiredError):
        construct("dhan_sandbox", live, environ=DHAN)
    paths = MarketPaths(tmp_path / "m")
    with pytest.raises(LiveNotWiredError):
        build_broker(app, live, paths, AuditLog(tmp_path / "a.jsonl"), lambda: NOW)


# ---------------------------------------------------------------- fallback + sticky binding

def build(settings: Settings, market: Market = Market.IN) -> Any:
    app = load_app_config("sandbox", market)
    paths = MarketPaths.for_settings(settings, market)
    return build_broker(app, settings, paths, AuditLog(paths.audit_log), lambda: NOW), paths


def test_fallback_binds_and_sticks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = sandbox(tmp_path)
    with pytest.raises(BrokerUnavailableError) as info:
        build(s)
    assert "dhan_sandbox" in str(info.value) and "kite_dry_run" in str(info.value)
    assert not (s.paths.state_dir / "markets" / "IN" / "broker_binding.json").exists()

    for k, v in KITE.items():
        monkeypatch.setenv(k, v)
    broker, paths = build(s)
    assert isinstance(broker, KiteBroker)
    assert json.loads(paths.broker_binding.read_text())["broker"] == "kite_dry_run"
    assert paths.ids_for("kite_dry_run").name == "broker_ids.sqlite"

    # Dhan credentials appear later: the state stays with the Kite account (no silent account switch).
    for k, v in DHAN.items():
        monkeypatch.setenv(k, v)
    broker, _ = build(s)
    assert isinstance(broker, KiteBroker)


def test_primary_binds_with_own_id_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in DHAN.items():
        monkeypatch.setenv(k, v)
    s = sandbox(tmp_path)
    broker, paths = build(s)
    assert isinstance(broker, DhanBroker)
    assert read_broker_binding(paths.root, Market.IN) == "dhan_sandbox"
    assert paths.ids_for("dhan_sandbox").name == "dhan_ids.sqlite"


def test_binding_outside_candidates_refuses(tmp_path: Path) -> None:
    s = sandbox(tmp_path)
    paths = MarketPaths.for_settings(s, Market.IN)
    paths.bind_broker("dhan_dry_run", NOW)
    with pytest.raises(BrokerUnavailableError, match="Archive"):
        build(s)


def test_legacy_state_is_bound_to_old_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in {**DHAN, **KITE}.items():
        monkeypatch.setenv(k, v)
    s = sandbox(tmp_path)
    paths = MarketPaths.for_settings(s, Market.IN)
    (paths.root / "oms.sqlite").write_bytes(b"")
    broker, _ = build(s)
    assert isinstance(broker, KiteBroker)  # pre-existing Kite ledger is not re-used for Dhan


# ---------------------------------------------------------------- broker check

def test_check_reports_unavailable_without_side_effects(tmp_path: Path) -> None:
    s = sandbox(tmp_path)
    ok, report = check_brokers(s, Market.IN, environ={})
    assert not ok and report["would_use"] is None and report["configured_any"] is False
    assert [(r["broker"], r["configured"]) for r in report["results"]] == [("dhan_sandbox", False),
                                                                          ("kite_dry_run", False)]
    assert not (s.paths.state_dir / "markets" / "IN" / "broker_binding.json").exists()


def test_check_paper_env(tmp_path: Path) -> None:
    s = load_settings("paper", environ=base_env(tmp_path), validate_secrets=False)
    ok, report = check_brokers(s, Market.US)
    assert ok and report["would_use"] == "paper"


def test_check_ibkr_with_fake_gateway(tmp_path: Path) -> None:
    cfg = user_config(tmp_path, '[US]\nbroker = "ibkr_paper"\n[US.broker_options]\n'
                                'allow_margin_paper_account = true\nfx_mode = "convert_base"\n')
    s = sandbox(tmp_path, TS__PIPELINE__APP_CONFIG=cfg)
    ok, report = check_brokers(s, Market.US, ibkr_client_factory=FakeIB)
    assert ok and report["would_use"] == "ibkr_paper"
    detail = report["results"][0]["detail"]
    assert detail["account"] == "DUR346129" and detail["base_currency"] == "INR"


def test_check_failure_of_available_primary_is_not_masked(tmp_path: Path) -> None:
    cfg = user_config(tmp_path, '[US]\nbroker = "ibkr_paper"\n')  # margin-type account, not allowed
    s = sandbox(tmp_path, TS__PIPELINE__APP_CONFIG=cfg)
    ok, report = check_brokers(s, Market.US, ibkr_client_factory=FakeIB)
    assert not ok and report["would_use"] == "ibkr_paper" and "margin-type" in report["results"][0]["error"]


def test_cli_broker_check(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    out = io.StringIO()
    assert main(["broker", "check", "--market", "IN", "--env", "sandbox"], stdout=out, environ=env) == 1
    text = out.getvalue()
    assert "dhan_sandbox  NOT CONFIGURED" in text and "kite_dry_run  NOT CONFIGURED" in text
    assert "no IN broker is configured" in text and "no orders were placed" in text
    out = io.StringIO()
    assert main(["--env", "sandbox", "broker", "check", "--market", "IN", "--json"], stdout=out, environ=env) == 1
    assert json.loads(out.getvalue())["environment"] == "sandbox"
    out = io.StringIO()
    assert main(["broker", "check", "--market", "US"], stdout=out, environ=env) == 0
    assert "paper" in out.getvalue()


def test_secrets_cli_lists_dhan(tmp_path: Path) -> None:
    out = io.StringIO()
    assert main(["secrets", "status"], stdout=out, environ={"TS_DHAN_CLIENT_ID": "SECRETVALUE42"}) == 0
    text = out.getvalue()
    assert "dhan_client_id" in text and "dhan_access_token" in text and "SECRETVALUE42" not in text



def test_user_broker_override_does_not_inherit_packaged_fallback(tmp_path: Path) -> None:
    kite = load_app_config("sandbox", Market.IN, user_file=user_config(tmp_path, '[IN]\nbroker = "kite_dry_run"\n'))
    assert (kite.broker, kite.broker_fallback) == ("kite_dry_run", None)
    paper = load_app_config("sandbox", Market.IN, user_file=user_config(tmp_path, '[IN]\nbroker = "paper"\n'))
    assert (paper.broker, paper.broker_fallback) == ("paper", None)
    both = load_app_config("sandbox", Market.IN, user_file=user_config(
        tmp_path, '[IN]\nbroker = "dhan_dry_run"\nbroker_fallback = "kite_dry_run"\n'))
    assert (both.broker, both.broker_fallback) == ("dhan_dry_run", "kite_dry_run")



def test_check_explains_deliberate_no_fallback(tmp_path: Path) -> None:
    cfg = user_config(tmp_path, '[US]\nbroker = "ibkr_paper"\nbroker_fallback = "alpaca_paper"\n')  # margin refused
    s = sandbox(tmp_path, TS__PIPELINE__APP_CONFIG=cfg)
    ok, report = check_brokers(s, Market.US, ibkr_client_factory=FakeIB)
    assert not ok and report["would_use"] == "ibkr_paper"
    assert "deliberate" in report["note"] and "never falls back to alpaca_paper" in report["note"]


class ReadOnlyApiFakeIB(FakeIB):
    def set_error_handler(self, handler: Callable[[int, int, str], None]) -> None:
        self.handler = handler

    def find_orders(self, order_ref: str, *, strict: bool = False) -> list[Any]:
        self.handler(-1, 321, "Error validating request.-'bZ' : cause - The API interface is currently in "
                              "Read-Only mode.")
        return []


def test_check_passes_but_notes_read_only_api(tmp_path: Path) -> None:
    cfg = user_config(tmp_path, '[US]\nbroker = "ibkr_paper"\n[US.broker_options]\n'
                                'allow_margin_paper_account = true\nfx_mode = "convert_base"\n')
    s = sandbox(tmp_path, TS__PIPELINE__APP_CONFIG=cfg)
    ok, report = check_brokers(s, Market.US, ibkr_client_factory=ReadOnlyApiFakeIB)
    assert ok and report["results"][0]["detail"]["api_mode"].startswith("READ-ONLY")
    assert "orders are refused" in report["note"]
