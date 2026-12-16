from __future__ import annotations

import io
import json
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from trading_system import mcp_server
from trading_system.risk.config import RiskConfig, load_config
from trading_system.ui import backtest_lab as lab

INIT = {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}


def message(method: str, params: dict[str, Any] | None = None, ident: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}


def tool(server: mcp_server.Server, name: str, **arguments: Any) -> Any:
    reply = server.message(message("tools/call", {"name": name, "arguments": arguments}))
    assert reply is not None
    result = reply["result"]
    text = result["content"][0]["text"]
    return text if result.get("isError") or name == "export_tradegate_policy" else json.loads(text)


@pytest.fixture
def ready() -> mcp_server.Server:
    server = mcp_server.Server()
    server.message(message("initialize", INIT))
    return server


def test_stdio_cli_handshake_and_errors() -> None:
    lines = [
        b"{malformed",
        json.dumps(message("tools/list", ident=0)).encode(),
        json.dumps(message("initialize", INIT, ident=2)).encode(),
        b'{"jsonrpc":"2.0","method":"notifications/initialized"}',
        json.dumps(message("tools/list", ident=3)).encode(),
        json.dumps(message("unknown", ident=4)).encode(),
        json.dumps(message("tools/call", {"name": "place_order"}, 5)).encode(),
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "trading_system", "mcp"], input=b"\n".join(lines) + b"\n",
        capture_output=True, timeout=30, check=True,
    )
    parse, early, init, listed, missing, invalid = map(json.loads, proc.stdout.splitlines())
    assert parse["id"] is None and parse["error"]["code"] == -32700
    assert early["id"] == 0 and early["error"]["code"] == -32002
    assert init["result"]["protocolVersion"] == "2024-11-05" and init["id"] == 2
    assert {t["name"] for t in listed["result"]["tools"]} == set(mcp_server.TOOLS)
    assert missing["error"]["code"] == -32601 and invalid["error"]["code"] == -32602


def test_oversized_stdio_message_recovers() -> None:
    stdout = io.StringIO()
    source = io.BytesIO(b"x" * (mcp_server.MAX_LINE + 5) + b"\n" + json.dumps(message("ping")).encode())
    assert mcp_server.serve(source, stdout) == 0
    too_large, ping = map(json.loads, stdout.getvalue().splitlines())
    assert too_large["error"]["code"] == -32700 and ping["result"] == {}


def test_offline_results_and_policy_use_same_verified_metrics(
    ready: mcp_server.Server, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = {"symbol": "AAPL", "range": "1y", "offline": True, "strategy": "dual_ema"}
    catalog = tool(ready, "list_strategies_and_costs")
    assert catalog["defaults"]["benchmark"] == "^NSEI"
    one = tool(ready, "run_backtest", **settings)
    assert one == tool(ready, "run_backtest", **settings)
    assert one["benchmark_covers_sessions"] is True and one["data_source"] == "offline_fallback"
    assert one["cost_model"]["id"] == "us_zero" and one["entries"]["attempted"] >= one["entries"]["filled"]
    comparison = tool(ready, "compare_strategies", **settings, second_strategy="rsi_reversion")
    a, b = comparison["runs"]
    for key in ("cost_model", "data_fingerprint", "metrics"):
        assert a[key] == one[key]
    assert a["data_fingerprint"] == b["data_fingerprint"] and a["params"] | {"strategy": "rsi_reversion"} == b["params"]
    assert comparison["gross_return_gap_percentage_points"] == round(
        a["metrics"]["gross_return_pct"] - b["metrics"]["gross_return_pct"], 2,
    )
    policy = tool(ready, "export_tradegate_policy", **settings)
    assert policy == one["tradegate_policy"]["yaml"] and "AAPL" in policy
    assert list(tmp_path.iterdir()) == []
    assert "warm-up" in tool(ready, "run_backtest", **settings, slow_window=300)
    assert "matching market" in tool(ready, "run_backtest", **settings, cost_mode="india_delivery")
    assert "Invalid argument" in tool(ready, "run_backtest", offline="true")


def test_catalog_defaults_are_a_run_backtest_argument_object(ready: mcp_server.Server) -> None:
    defaults = tool(ready, "list_strategies_and_costs")["defaults"]
    assert defaults.keys() <= mcp_server.FIELDS.keys() and defaults["range"] == "2y"
    result = tool(ready, "run_backtest", **(defaults | {"offline": True}))
    assert result["ok"] and result["data_source"] == "offline_fallback"
    assert result["params"] == {key: value for key, value in defaults.items() if key != "offline"} | {"market": "IN"}


@pytest.mark.parametrize(("symbol", "qualified", "strategy"), [
    ("RELIANCE.NS", "IN:RELIANCE.NS", "dual_ema"),
    ("AAPL", "US:AAPL", "vol_target_trend"),
])
def test_tradegate_yaml_round_trips_exact_risk_config(
    ready: mcp_server.Server, tmp_path: Path, symbol: str, qualified: str, strategy: str,
) -> None:
    text = tool(ready, "export_tradegate_policy", symbol=symbol, offline=True, strategy=strategy)
    raw = yaml.safe_load(text)
    assert raw.keys() == {"version", "allowed_modes", "limits", "restricted", "portfolio"}
    assert type(raw["version"]) is int and raw["version"] == 1
    assert raw["allowed_modes"] == ["BACKTEST", "PAPER", "SANDBOX"]
    limits = raw["limits"]
    fractions = {"max_position_weight", "max_gross_exposure", "max_order_pct_equity", "cash_buffer_pct"}
    assert limits.keys() == fractions | {"max_orders_per_day", "allow_downsize"}
    assert all(type(limits[key]) is str for key in fractions)
    assert type(limits["max_orders_per_day"]) is int and limits["allow_downsize"] is True
    assert raw["restricted"] == {"allowed": [qualified], "allow_reducing_sells": True}
    portfolio = raw["portfolio"]
    vol = strategy == "vol_target_trend"
    assert portfolio.keys() == {"daily_loss_limit_pct", "drawdown_levels"} | ({"vol_target"} if vol else set())
    assert type(portfolio["daily_loss_limit_pct"]) is str
    for level in portfolio["drawdown_levels"]:
        assert level.keys() == {"drawdown", "max_gross_exposure", "kill_switch"}
        assert type(level["drawdown"]) is type(level["max_gross_exposure"]) is str
        assert type(level["kill_switch"]) is bool
    if vol:
        assert portfolio["vol_target"] == {"enabled": True, "target_annual_vol": "0.15"}

    path = tmp_path / "policy.yaml"
    path.write_text(text, encoding="utf-8")
    config = load_config(path)
    assert config == RiskConfig.model_validate(raw)
    assert config.portfolio.vol_target.enabled is vol
    assert 0 < config.limits.max_order_pct_equity < config.limits.max_position_weight
    assert config.limits.max_position_weight == config.limits.max_gross_exposure <= Decimal("0.20")
    assert 0 < config.limits.cash_buffer_pct <= Decimal("0.06")
    warn, reduce, kill = config.portfolio.drawdown_levels
    assert 0 < warn.drawdown < reduce.drawdown < kill.drawdown <= Decimal("0.25")
    assert config.limits.max_gross_exposure > warn.max_gross_exposure > reduce.max_gross_exposure > 0
    assert not warn.kill_switch and not reduce.kill_switch and kill.kill_switch and kill.max_gross_exposure == 0


@pytest.mark.parametrize("placeholder,benchmark", [(True, "AUTO"), (True, "NONE"), (False, "AUTO")])
def test_blocks_bad_market_data_before_simulating(
    monkeypatch: pytest.MonkeyPatch, ready: mcp_server.Server, placeholder: bool, benchmark: str,
) -> None:
    data = lab.generate_offline_series("AAPL", "1y", end_day=date(2026, 12, 16))
    for i, day in enumerate(data.index):
        data.loc[day, ["open", "high", "low", "close"]] = 100 + (i if i < 61 else i + 15)
    flagged = data.index[61]
    if placeholder:
        data.loc[flagged, ["open", "high", "low", "close", "volume"]] = [160] * 4 + [0]
    gap = data.drop(flagged) if not placeholder else data.copy()
    data.attrs["instrument"] = {"symbol": "AAPL", "currency": "USD", "exchange": "NMS"}
    gap.attrs["instrument"] = {"symbol": "SPY", "currency": "USD", "exchange": "PCX"}

    def fetch(symbol: str, *_args: Any, **_kwargs: Any) -> lab.SeriesResult:
        return lab.SeriesResult(symbol, data if symbol == "AAPL" else gap, "live_yahoo", "Live Market Data")

    def no_simulation(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("No fills should be simulated for rejected input")

    monkeypatch.setattr(lab, "fetch_daily_bars", fetch)
    monkeypatch.setattr(lab, "_simulate_single", no_simulation)
    settings = {"symbol": "AAPL", "range": "1y", "strategy": "dual_ema", "benchmark": benchmark}
    for name in ("run_backtest", "compare_strategies", "export_tradegate_policy"):
        args = settings | ({"second_strategy": "rsi_reversion"} if name == "compare_strategies" else {})
        error = tool(ready, name, **args)
        assert flagged.date().isoformat() in error
        assert ("zero-volume" if placeholder else "lacks valid prices") in error


def test_compare_with_no_fill_withholds_ranking(
    ready: mcp_server.Server, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = lab.generate_offline_series

    def rising(symbol: str, period: str) -> Any:
        frame = original(symbol, period, end_day=date(2026, 12, 16))
        for column in ("open", "high", "low", "close"):
            frame[column] = [100 + i / 100 for i in range(len(frame))]
        return frame

    monkeypatch.setattr(lab, "generate_offline_series", rising)
    result = tool(
        ready, "compare_strategies", symbol="AAPL", offline=True, benchmark="NONE", strategy="dual_ema",
        second_strategy="rsi_reversion", position_size_pct=100, slippage_bps=200,
    )
    a, b = result["runs"]
    assert a["entries"]["unaffordable"] == a["entries"]["attempted"] > 0
    assert a["entries"]["filled"] == b["entries"]["attempted"] == 0
    assert not result["ranked"] and result["higher_net_return_strategy"] is None
    assert result["net_return_gap_percentage_points"] is None
