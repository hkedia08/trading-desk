from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from trading_system.core.models import Market, TradingMode
from trading_system.risk import ConfigError, RiskConfig, config_json_schema, load_config, parse_config

EXAMPLES = Path(__file__).resolve().parents[2] / "trading_system" / "risk" / "examples"


def test_defaults_are_safe():
    cfg = RiskConfig()
    assert TradingMode.LIVE not in cfg.allowed_modes
    assert cfg.limits.max_gross_exposure <= 1
    assert set(cfg.markets) == {Market.IN, Market.US}
    assert cfg.lrs.annual_limit_usd == Decimal("250000")
    assert cfg.lrs.tcs_rates_verified is False


@pytest.mark.parametrize("name", ["risk.example.yaml", "risk.example.toml"])
def test_examples_validate(name):
    cfg = load_config(EXAMPLES / name)
    assert cfg.paths.state_path and Path(cfg.paths.state_path).is_absolute()
    assert len(cfg.fingerprint()) == 16


def test_json_and_relative_paths(tmp_path):
    path = tmp_path / "risk.json"
    path.write_text(json.dumps({"paths": {"state_path": "state/s.json"}, "lrs": {"ledger_path": "l.jsonl"}}))
    cfg = load_config(path)
    assert Path(cfg.paths.state_path) == (tmp_path / "state" / "s.json").resolve()
    assert Path(cfg.lrs.ledger_path) == (tmp_path / "l.jsonl").resolve()


def test_float_values_keep_decimal_precision(tmp_path):
    path = tmp_path / "r.yaml"
    path.write_text("limits:\n  max_position_weight: 0.1\n")
    assert load_config(path).limits.max_position_weight == Decimal("0.1")


@pytest.mark.parametrize("data,fragment", [
    ({"limits": {"max_postion_weight": "0.1"}}, "extra"),
    ({"limits": {"max_gross_exposure": "1.01"}}, "max_gross_exposure"),
    ({"limits": {"max_position_weight": "0"}}, "max_position_weight"),
    ({"limits": {"max_orders_per_day": 0}}, "max_orders_per_day"),
    ({"strategies": {"allocations": {"a": "0.6", "b": "0.5"}}}, "sum to <= 1"),
    ({"strategies": {"allocations": {"a": "0"}}}, "(0, 1]"),
    ({"portfolio": {"drawdown_levels": [{"drawdown": "0.2", "max_gross_exposure": "0.5"},
                                        {"drawdown": "0.1", "max_gross_exposure": "0.3"}]}}, "strictly increasing"),
    ({"portfolio": {"drawdown_levels": [{"drawdown": "0.1", "max_gross_exposure": "0.5"},
                                        {"drawdown": "0.2", "max_gross_exposure": "0.6"}]}}, "non-increasing"),
    ({"portfolio": {"drawdown_levels": [{"drawdown": "0.1", "max_gross_exposure": "0", "kill_switch": True},
                                        {"drawdown": "0.2", "max_gross_exposure": "0"}]}}, "deeper levels"),
    ({"portfolio": {"timezone": "Mars/Base"}}, "unknown timezone"),
    ({"portfolio": {"vol_target": {"lookback_days": 5, "min_observations": 6}}}, "min_observations"),
    ({"markets": {"IN": {"timezone": "Asia/Kolkata", "session_open": 555, "session_close": "15:30"}}}, "quoted"),
    ({"markets": {"IN": {"timezone": "Asia/Kolkata", "session_open": "16:00", "session_close": "15:30"}}},
     "before session_close"),
    ({"markets": {"IN": {"timezone": "Asia/Kolkata", "session_open": "09:15", "session_close": "15:30",
                         "weekdays": [7]}}}, "weekdays"),
    ({"markets": {"XX": {"timezone": "UTC", "session_open": "09:00", "session_close": "10:00"}}}, "markets"),
    ({"allowed_modes": []}, "allowed_modes"),
    ({"allowed_modes": ["YOLO"]}, "allowed_modes"),
    ({"version": 2}, "version"),
    ({"restricted": {"blocked": [" "]}}, "non-empty"),
    ({"lrs": {"tcs_rate": "0.2"}}, "extra"),
])
def test_invalid_configs_rejected(data, fragment):
    with pytest.raises(ConfigError) as info:
        parse_config(data)
    assert fragment in str(info.value)


def test_unquoted_yaml_time_rejected(tmp_path):
    path = tmp_path / "r.yaml"
    path.write_text("markets:\n  IN:\n    timezone: Asia/Kolkata\n    session_open: '09:15'\n"
                    "    session_close: 15:30\n")
    with pytest.raises(ConfigError, match="quoted"):
        load_config(path)


@pytest.mark.parametrize("name,content,fragment", [
    ("r.ini", "", "unsupported config extension"),
    ("r.yaml", "- a\n- b\n", "root must be a mapping"),
    ("r.toml", "limits = [", "cannot parse"),
])
def test_unreadable_configs(tmp_path, name, content, fragment):
    path = tmp_path / name
    path.write_text(content)
    with pytest.raises(ConfigError, match=fragment):
        load_config(path)


def test_missing_file():
    with pytest.raises(ConfigError, match="cannot read"):
        load_config("does/not/exist.yaml")


def test_empty_yaml_gives_defaults(tmp_path):
    path = tmp_path / "r.yaml"
    path.write_text("")
    assert load_config(path) == RiskConfig()


def test_fingerprint_changes_with_limits():
    assert RiskConfig().fingerprint() != parse_config({"limits": {"max_orders_per_day": 7}}).fingerprint()


def test_json_schema_exposes_limits():
    schema = config_json_schema()
    assert "limits" in schema["properties"]


@pytest.mark.parametrize("name,content", [
    ("risk.toml", "[limits]\nmax_orders_per_day = 17\n"),
    ("risk.json", '{"limits": {"max_orders_per_day": 17}}\n'),
    ("risk.yaml", "limits:\n  max_orders_per_day: 17\n"),
])
def test_utf8_bom_configs_load(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))
    assert load_config(path).limits.max_orders_per_day == 17
