"""Application config: packaged paper wiring, dated sleeve schedule, paper-only broker, LIVE not wired."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from trading_system.app.config import AppConfigError, load_app_config
from trading_system.app.factory import LiveNotWiredError, MarketPaths, _sleeve_strategy, build_broker
from trading_system.broker.audit import AuditLog
from trading_system.broker.paper import PaperBroker
from trading_system.core.models import Market, TradingMode
from trading_system.ops.config import ConfigError, load_settings

NOW = datetime(2026, 11, 10, 12, tzinfo=UTC)


def user_config(tmp_path: Path, text: str) -> str:
    path = tmp_path / "app.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def paper_settings(tmp_path: Path) -> object:
    return load_settings("paper", environ={"TS_HOME": str(tmp_path), "TS__SECRETS__USE_KEYRING": "false"},
                         validate_secrets=False)


def test_packaged_paper_wiring_uses_the_simulator() -> None:
    for market in Market:
        assert load_app_config("paper", market).broker == "paper"


def test_packaged_sleeve_schedule() -> None:
    changeover = date(2026, 11, 30)
    expected = {
        Market.IN: [("in_momentum", "0.5", None, changeover, {}),
                    ("in_etf_dual_momentum", "0.5", None, changeover, {}),
                    ("in_buy_hold", "0.4", changeover, None, {"rebalance": "month_end"}),
                    ("in_low_vol", "0.3", changeover, None, {}),
                    ("in_momentum_v1", "0.3", changeover, None, {})],
        Market.US: [("us_core_satellite", "0.5", None, changeover, {}),
                    ("us_etf_dual_momentum", "0.5", None, changeover, {}),
                    ("us_buy_hold", "1.0", changeover, None, {"rebalance": "month_end"})]}
    for market in Market:
        sleeves = load_app_config("paper", market).sleeves
        assert [(s.strategy, str(s.allocation), s.effective_from, s.effective_until, dict(s.params))
                for s in sleeves] == expected[market], market


def test_required_symbols_and_optional_universe_for_upgraded_sleeves(tmp_path: Path) -> None:
    from trading_system.app.factory import _universe, required_symbols_of
    from trading_system.risk import load_config

    held: Callable[[], set[str]] = set
    v1 = _sleeve_strategy("in_momentum_v1", Market.IN, {}, lambda d: [], held)
    assert required_symbols_of(v1) == {"NIFTYBEES", "LIQUIDBEES"}
    lv = _sleeve_strategy("in_low_vol", Market.IN, {}, lambda d: [], held)
    assert required_symbols_of(lv) == set()

    # A buy-and-hold-only market (after retired stock sleeves are cleaned up) needs no universe config.
    us_only = load_app_config("paper", Market.US, user_file=user_config(
        tmp_path,
        '[US]\nuniverse = {}\n[[US.sleeves]]\nstrategy = "us_buy_hold"\nallocation = "1.0"\n'
        'params = { rebalance = "month_end" }\n',
    ))
    assert _universe(us_only, stack=None) is None

    risk_in = load_config(load_app_config("paper", Market.IN).risk_config)
    assert risk_in.limits.max_positions == 90
    assert risk_in.limits.max_orders_per_day == 120
    assert str(risk_in.limits.position_cap("IN", "NIFTYBEES")) == "0.55"
    assert str(risk_in.limits.position_cap("IN", "LIQUIDBEES")) == "1.0"

    risk_us = load_config(load_app_config("paper", Market.US).risk_config)
    assert str(risk_us.limits.position_cap("US", "SPY")) == "1.0"
    assert str(risk_us.limits.max_order_pct_equity) == "1.0"
    assert str(risk_us.markets[Market.US].max_order_notional) == "150000"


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


@pytest.mark.parametrize("broker", ["alpaca_paper", "dhan_sandbox", "kite_dry_run", "ibkr_paper", "dhan_live"])
def test_only_the_paper_broker_is_configurable(tmp_path: Path, broker: str) -> None:
    with pytest.raises(AppConfigError, match="LIVE brokers are not wired"):
        load_app_config("paper", Market.IN, user_file=user_config(tmp_path, f'[IN]\nbroker = "{broker}"\n'))


@pytest.mark.parametrize("env", ["sandbox", "live"])
def test_no_app_wiring_outside_paper(env: str) -> None:
    with pytest.raises(AppConfigError, match="no packaged application wiring"):
        load_app_config(env, Market.US)


def test_sandbox_environment_is_gone(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Unknown environment"):
        load_settings("sandbox", environ={"TS_HOME": str(tmp_path)}, validate_secrets=False)


def test_build_broker_is_the_paper_simulator_and_live_is_not_wired(tmp_path: Path) -> None:
    settings = paper_settings(tmp_path)
    app = load_app_config("paper", Market.IN)
    paths = MarketPaths(tmp_path / "m")
    broker = build_broker(app, settings, paths, AuditLog(tmp_path / "a.jsonl"), lambda: NOW)  # type: ignore[arg-type]
    assert isinstance(broker, PaperBroker) and broker.mode is TradingMode.PAPER
    live = dataclasses.replace(settings, mode=TradingMode.LIVE)  # type: ignore[type-var]
    with pytest.raises(LiveNotWiredError):
        build_broker(app, live, paths, AuditLog(tmp_path / "b.jsonl"), lambda: NOW)  # type: ignore[arg-type]
