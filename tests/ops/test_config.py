from __future__ import annotations

import sys
import types
from datetime import time, timedelta
from pathlib import Path

import pytest

from trading_system.core.models import Market, TradingMode
from trading_system.ops.config import (
    LIVE_CONFIRM_VALUE,
    ConfigError,
    SecretProvider,
    load_settings,
)

from .conftest import base_env


def test_defaults_and_environment_overlay(tmp_path: Path) -> None:
    s = load_settings(environ=base_env(tmp_path))
    assert s.environment == "paper" and s.mode is TradingMode.PAPER
    assert s.paths.state_dir == tmp_path / "var/paper/state"
    assert s.paths.state_db.name == "ops.sqlite"
    assert s.markets == (Market.IN, Market.US)
    assert s.schedules[Market.IN].run_time == time(19, 0)
    assert s.schedules[Market.IN].run_timezone.key == "Asia/Kolkata"  # type: ignore[union-attr]
    assert s.schedules[Market.IN].session_close == time(15, 30)
    assert s.schedules[Market.US].timezone.key == "America/New_York"
    assert s.schedules[Market.US].run_time == time(9, 0)
    assert s.schedules[Market.US].run_timezone.key == "Asia/Kolkata"  # type: ignore[union-attr]
    assert s.schedules[Market.US].session_close == time(16, 0)
    assert s.schedules[Market.IN].max_catchup.total_seconds() == 13 * 3600
    assert s.schedules[Market.US].max_catchup.total_seconds() == 9 * 3600
    assert s.health_min_free_gb == 2.0 and s.maintenance_skip_jobs == ()
    assert s.heartbeat_file == s.paths.state_dir / "heartbeat.json"
    assert s.notifications.channels == ("console", "file")
    assert "package:environments/paper.toml" in s.sources

    b = load_settings("backtest", environ=base_env(tmp_path))
    assert b.mode is TradingMode.BACKTEST
    assert b.notifications.channels == ("console",)
    assert b.paths.state_dir == tmp_path / "var/backtest/state"


def test_ts_env_selects_environment(tmp_path: Path) -> None:
    s = load_settings(environ=base_env(tmp_path, TS_ENV="backtest"))
    assert s.mode is TradingMode.BACKTEST


def test_unknown_environment(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Unknown environment"):
        load_settings("prod", environ=base_env(tmp_path))


def test_user_file_and_environment_sibling(tmp_path: Path) -> None:
    cfg = tmp_path / "ts.toml"
    cfg.write_text('[logging]\nlevel = "DEBUG"\n[trading]\nmarkets = ["IN"]\n'
                   '[trading.benchmarks]\nIN = "NIFTY50"\n', encoding="utf-8")
    (tmp_path / "ts.paper.toml").write_text("[scheduler]\npoll_seconds = 42\n", encoding="utf-8")
    s = load_settings(config_file=cfg, environ=base_env(tmp_path))
    assert s.logging.level == "DEBUG"
    assert s.markets == (Market.IN,) and Market.US not in s.schedules
    assert s.benchmarks["IN"] == "NIFTY50"
    assert s.scheduler_poll_seconds == 42
    assert str(tmp_path / "ts.paper.toml") in s.sources


def test_config_file_from_env_var_with_bom(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_bytes(b"\xef\xbb\xbf[locks]\nstale_after_minutes = 5\n")
    s = load_settings(environ=base_env(tmp_path, TS_CONFIG_FILE=str(cfg)))
    assert s.lock_stale_after == timedelta(minutes=5)


def test_unknown_key_in_user_file_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text("[logging]\nlevle = 'DEBUG'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"Unknown config key 'logging.levle'"):
        load_settings(config_file=cfg, environ=base_env(tmp_path))


def test_missing_and_invalid_files(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_settings(config_file=tmp_path / "nope.toml", environ=base_env(tmp_path))
    bad = tmp_path / "bad.toml"
    bad.write_text("[x\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_settings(config_file=bad, environ=base_env(tmp_path))


def test_env_overrides_are_typed(tmp_path: Path) -> None:
    s = load_settings(environ=base_env(
        tmp_path,
        TS__LOGGING__LEVEL="warning",
        TS__LOGGING__JSON="false",
        TS__SCHEDULER__POLL_SECONDS="60",
        TS__NOTIFICATIONS__CHANNELS="console",
        TS__SCHEDULE__in__RUN_TIME="17:05",
        TS__SCHEDULE__IN__WEEKDAYS="0,1,2",
        TS__TRADING__BENCHMARKS__us="VOO",
    ))
    assert s.logging.level == "WARNING" and s.logging.json is False
    assert s.scheduler_poll_seconds == 60
    assert s.notifications.channels == ("console",)
    assert s.schedules[Market.IN].run_time == time(17, 5)
    assert s.schedules[Market.IN].weekdays == frozenset({0, 1, 2})
    assert s.benchmarks["US"] == "VOO"
    assert "env:TS__LOGGING__LEVEL" in s.sources


@pytest.mark.parametrize(("name", "value", "match"), [
    ("TS__LOGGING__LEVLE", "DEBUG", "unknown key"),
    ("TS__NOPE__X", "1", "unknown section"),
    ("TS__LOGGING__JSON", "maybe", "Cannot parse"),
    ("TS__SCHEDULER__POLL_SECONDS", "abc", "Cannot parse"),
    ("TS__NOTIFICATIONS__WEBHOOK__URL_SECRET", "x", None),
])
def test_env_override_errors(tmp_path: Path, name: str, value: str, match: str | None) -> None:
    if match is None:
        load_settings(environ=base_env(tmp_path, **{name: value}))
        return
    with pytest.raises(ConfigError, match=match):
        load_settings(environ=base_env(tmp_path, **{name: value}))


def test_inline_secrets_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text("[notifications.email]\nsmtp_password = 'hunter2'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="looks like a secret"):
        load_settings(config_file=cfg, environ=base_env(tmp_path))
    with pytest.raises(ConfigError, match="secret"):
        load_settings(environ=base_env(tmp_path, TS__NOTIFICATIONS__WEBHOOK__TOKEN="abc"))


@pytest.mark.parametrize(("toml", "match"), [
    ("[schedule.IN]\ntimezone = 'Mars/Base'\n", "unknown timezone"),
    ("[schedule.IN]\nrun_time = '25:00'\n", "HH:MM"),
    ("[schedule.IN]\nweekdays = [9]\n", "weekdays"),
    ("[trading]\nmarkets = ['JP']\n", "trading.markets"),
    ("[trading]\nmarkets = []\n", "must not be empty"),
    ("[logging]\nlevel = 'LOUD'\n", "level must be"),
    ("[locks]\nstale_after_minutes = 0\n", "must be > 0"),
    ("[notifications]\nchannels = ['pager']\n", "unknown"),
    ("[notifications.webhook]\nformat = 'xml'\n", "generic, slack or teams"),
    ("[pipeline]\ncomponents_factory = 'not a path'\n", "components_factory"),
    ("[schedule.IN]\nholidays_file = 'missing.txt'\n", "holidays_file not found"),
    ("[notifications.email]\nuse_ssl = true\nuse_tls = true\n", "mutually exclusive"),
])
def test_validation_errors(tmp_path: Path, toml: str, match: str) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(toml, encoding="utf-8")
    env = base_env(tmp_path)
    env.pop("TS__PIPELINE__COMPONENTS_FACTORY")  # let the file value be validated
    with pytest.raises(ConfigError, match=match):
        load_settings(config_file=cfg, environ=env)


def test_email_channel_requires_config_and_secret(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text("[notifications]\nchannels = ['email']\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_settings(config_file=cfg, environ=base_env(tmp_path))
    msg = str(exc.value)
    assert "smtp_host" in msg and "sender" in msg and "recipients" in msg and "TS_SMTP_PASSWORD" in msg

    cfg.write_text("[notifications]\nchannels = ['email']\n[notifications.email]\nsmtp_host = 'smtp.x'\n"
                   "sender = 'a@x.com'\nrecipients = ['b@x.com']\n", encoding="utf-8")
    s = load_settings(config_file=cfg, environ=base_env(tmp_path, TS_SMTP_PASSWORD="pw-123"))
    assert s.notifications.email.recipients == ("b@x.com",)
    # Presence of secrets is not checked when validate_secrets=False (e.g. `config show`).
    load_settings(config_file=cfg, environ=base_env(tmp_path), validate_secrets=False)


def test_webhook_requires_https(tmp_path: Path) -> None:
    env = base_env(tmp_path, TS__NOTIFICATIONS__CHANNELS="webhook")
    with pytest.raises(ConfigError, match="TS_WEBHOOK_URL"):
        load_settings(environ=env)
    with pytest.raises(ConfigError, match="https"):
        load_settings(environ={**env, "TS_WEBHOOK_URL": "http://example.com/hook"})
    load_settings(environ={**env, "TS_WEBHOOK_URL": "https://example.com/hook"})


def test_live_requires_opt_in_and_confirmation(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="allow_live"):
        load_settings("live", environ=base_env(tmp_path))
    env = base_env(tmp_path, TS__TRADING__ALLOW_LIVE="true")
    with pytest.raises(ConfigError, match="TS_LIVE_CONFIRM"):
        load_settings("live", environ=env)
    with pytest.raises(ConfigError, match="TS_LIVE_CONFIRM"):
        load_settings("live", environ={**env, "TS_LIVE_CONFIRM": "yes"})
    s = load_settings("live", environ={**env, "TS_LIVE_CONFIRM": LIVE_CONFIRM_VALUE})
    assert s.mode is TradingMode.LIVE and s.lock_stale_after == timedelta(minutes=240)


def test_redacted_and_overrides(tmp_path: Path) -> None:
    s = load_settings(environ=base_env(tmp_path), overrides={"logging": {"level": "ERROR"}})
    assert s.logging.level == "ERROR"
    red = s.redacted()
    assert red["notifications"]["email"]["password_secret"] == "TS_SMTP_PASSWORD"
    from trading_system.ops.config import _redact
    assert _redact({"api_key": "abc", "nested": [{"token": "t"}], "url_secret": "NAME"}) == \
        {"api_key": "***", "nested": [{"token": "***"}], "url_secret": "NAME"}


def test_ts_home_and_absolute_paths(tmp_path: Path) -> None:
    abs_state = tmp_path / "elsewhere"
    s = load_settings(environ=base_env(tmp_path, TS__PATHS__STATE_DIR=str(abs_state)))
    assert s.paths.state_dir == abs_state
    assert s.paths.log_dir == tmp_path / "var/paper/logs"


def test_secret_provider_env_then_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.ModuleType("keyring")
    store = {("svc", "FROM_KEYRING"): "kr-value"}
    fake.get_password = lambda service, name: store.get((service, name))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", fake)
    sp = SecretProvider({"FROM_ENV": "env-value"}, keyring_service="svc")
    assert sp.get("FROM_ENV") == "env-value"
    assert sp.get("FROM_KEYRING") == "kr-value"
    assert sp.get("MISSING") is None and sp.get("") is None
    assert set(sp.resolved_values()) == {"env-value", "kr-value"}
    with pytest.raises(ConfigError, match="keyring set svc MISSING"):
        sp.require("MISSING")
    no_kr = SecretProvider({}, use_keyring=False, keyring_service="svc")
    assert no_kr.get("FROM_KEYRING") is None


def test_secret_provider_keyring_errors_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.ModuleType("keyring")

    def boom(service: str, name: str) -> str:
        raise RuntimeError("no backend")

    fake.get_password = boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", fake)
    assert SecretProvider({}).get("X") is None
