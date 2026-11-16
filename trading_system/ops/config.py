"""Layered, validated configuration for the trading system's operations layer.

Precedence (lowest to highest): packaged ``defaults.toml`` -> packaged
``environments/<env>.toml`` -> optional user config file and its
``<stem>.<env>.toml`` sibling -> ``TS__SECTION__KEY`` environment variables ->
explicit CLI overrides. Secrets never live in config files: they are resolved
by :class:`SecretProvider` from environment variables or the OS keyring.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import tomllib
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import time, timedelta
from importlib import resources
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from trading_system.core.models import Market, TradingMode
from trading_system.live_guard import LIVE_CONFIRM_ENV, LIVE_CONFIRM_VALUE, live_confirm_hint, live_confirmed

ENVIRONMENTS = ("backtest", "paper", "sandbox", "live")
# Environments allowed as ``[companion]`` runs after another environment's tick (never live).
COMPANION_ENVIRONMENTS = ("sandbox",)
ENV_PREFIX = "TS__"
__all__ = ["LIVE_CONFIRM_ENV", "LIVE_CONFIRM_VALUE"]
NOTIFIER_CHANNELS = ("console", "file", "email", "webhook")
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_SECRET_KEY_RE = re.compile(r"(password|passwd|token|api_?key|secret|webhook_url|private_key)$", re.I)
_SECRET_REF_SUFFIX = "_secret"  # noqa: S105 - suffix marking a secret *reference*, not a secret


class ConfigError(ValueError):
    """Raised when configuration is missing, malformed or unsafe."""


# --------------------------------------------------------------------------- secrets


class SecretProvider:
    """Resolve secrets from environment variables, then the OS keyring.

    Secret *names* (e.g. ``TS_SMTP_PASSWORD``) appear in config; values never do.
    """

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        *,
        use_keyring: bool = True,
        keyring_service: str = "trading-system",
    ) -> None:
        self._environ = os.environ if environ is None else environ
        self._use_keyring = use_keyring
        self._service = keyring_service
        self._resolved: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        if not name:
            return None
        value = self._environ.get(name)
        if not value and self._use_keyring:
            value = self._from_keyring(name)
        if value:
            self._resolved[name] = value
            return value
        return None

    def require(self, name: str) -> str:
        value = self.get(name)
        if value is None:
            raise ConfigError(
                f"Secret {name!r} is not set. Export it as an environment variable or store it "
                f"with: python -m keyring set {self._service} {name}"
            )
        return value

    def resolved_values(self) -> list[str]:
        """Values fetched so far; used to redact logs."""
        return [v for v in self._resolved.values() if len(v) >= 4]

    def _from_keyring(self, name: str) -> str | None:
        try:
            import keyring
        except Exception:
            return None
        try:
            value = keyring.get_password(self._service, name)
        except Exception:
            return None
        return str(value) if value else None


# --------------------------------------------------------------------------- settings


@dataclass(frozen=True)
class PathsConfig:
    home: Path
    state_dir: Path
    log_dir: Path
    report_dir: Path
    backup_dir: Path
    backup_extra: tuple[Path, ...]
    research_dir: Path  # research repository's honest-test/ (read-only dashboard view; may be missing)
    @property
    def state_db(self) -> Path:
        return self.state_dir / "ops.sqlite"

    @property
    def kill_switch_file(self) -> Path:
        """The single system kill switch state (shared by ops and every risk engine)."""
        return self.state_dir / "KILL_SWITCH.json"

    @property
    def kill_switch_flag_file(self) -> Path:
        """Operator flag file: creating it engages the kill switch (latched until reset)."""
        return self.state_dir / "KILL"

    @property
    def kill_switch_audit_file(self) -> Path:
        return self.state_dir / "kill_switch_audit.jsonl"


@dataclass(frozen=True)
class LoggingConfig:
    level: str
    json: bool
    console: bool
    file_name: str
    max_bytes: int
    backup_count: int


@dataclass(frozen=True)
class MarketSchedule:
    market: Market
    timezone: ZoneInfo
    run_time: time
    weekdays: frozenset[int]
    max_catchup: timedelta
    holidays_file: Path | None
    # Run at the first ``run_time`` (wall clock in ``run_timezone``) at/after the session closes in
    # ``timezone``. Both zones come from the tz database, so U.S. DST is handled automatically.
    run_timezone: ZoneInfo | None = None
    session_close: time | None = None
    # Retry cadence while the session's official post-close data is not published yet (special sessions,
    # late bhavcopy); retried until the catch-up window closes, alerted once per session.
    data_retry: timedelta = timedelta(minutes=30)


@dataclass(frozen=True)
class EmailConfig:
    min_level: str
    smtp_host: str
    smtp_port: int
    use_tls: bool
    use_ssl: bool
    sender: str
    recipients: tuple[str, ...]
    timeout_seconds: float
    username_secret: str
    password_secret: str


@dataclass(frozen=True)
class WebhookConfig:
    min_level: str
    format: str
    timeout_seconds: float
    retries: int
    url_secret: str


@dataclass(frozen=True)
class NotificationsConfig:
    channels: tuple[str, ...]
    min_level: str
    file_path: Path
    email: EmailConfig
    webhook: WebhookConfig


@dataclass(frozen=True)
class Settings:
    environment: str
    mode: TradingMode
    display_timezone: ZoneInfo
    paths: PathsConfig
    logging: LoggingConfig
    markets: tuple[Market, ...]
    allow_live: bool
    benchmarks: Mapping[str, str]
    schedules: Mapping[Market, MarketSchedule]
    lock_stale_after: timedelta
    heartbeat_file: Path
    heartbeat_stale_after: timedelta
    scheduler_poll_seconds: int
    components_factory: str
    abort_on_reconcile_break: bool
    notifications: NotificationsConfig
    backup_keep_last: int
    backup_max_age_days: int
    use_keyring: bool
    keyring_service: str
    health_min_free_gb: float = 2.0
    maintenance_enabled: bool = True
    maintenance_skip_jobs: tuple[str, ...] = ()
    # Second backup location (another folder/drive outside the repo); None disables the copy.
    backup_secondary_dir: Path | None = None
    backup_include_env_file: bool = False
    # Hard cap on archives kept per location (primary and secondary), regardless of keep_last/age.
    backup_max_archives: int = 30
    # Environments run as separate processes after each scheduler tick (``[companion]``; sandbox only).
    companions: tuple[str, ...] = ()
    companion_timeout: timedelta = timedelta(minutes=60)
    sources: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def secret_provider(self, environ: Mapping[str, str] | None = None) -> SecretProvider:
        return SecretProvider(environ, use_keyring=self.use_keyring, keyring_service=self.keyring_service)

    def redacted(self) -> dict[str, Any]:
        """Raw merged configuration safe to print (secret refs are names, not values)."""
        result: dict[str, Any] = _redact(copy.deepcopy(dict(self.raw)))
        return result


# --------------------------------------------------------------------------- loading


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
        return tomllib.loads(text)
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc


def _packaged(name: str) -> dict[str, Any]:
    ref = resources.files("trading_system.ops").joinpath(name)
    if not ref.is_file():
        return {}
    return tomllib.loads(ref.read_text(encoding="utf-8-sig"))


def _is_open_table(path: str) -> bool:
    # Tables whose keys are user-defined.
    return path in {"trading.benchmarks", "schedule"}


def deep_merge(base: MutableMapping[str, Any], overlay: Mapping[str, Any], *, strict: bool, origin: str,
               _path: str = "") -> MutableMapping[str, Any]:
    """Merge ``overlay`` into ``base`` in place. ``strict`` rejects unknown keys (typo guard)."""
    for key, value in overlay.items():
        dotted = f"{_path}.{key}" if _path else key
        if key not in base:
            if strict and not _is_open_table(_path):
                raise ConfigError(f"Unknown config key {dotted!r} in {origin}")
            base[key] = copy.deepcopy(value)
        elif isinstance(base[key], dict) and isinstance(value, Mapping):
            deep_merge(base[key], value, strict=strict, origin=origin, _path=dotted)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _looks_secret(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key)) and not key.endswith(_SECRET_REF_SUFFIX)


def _check_no_inline_secrets(data: Mapping[str, Any], origin: str, _path: str = "") -> None:
    for key, value in data.items():
        dotted = f"{_path}.{key}" if _path else key
        if isinstance(value, Mapping):
            _check_no_inline_secrets(value, origin, dotted)
        elif isinstance(value, str) and value and _looks_secret(key):
            raise ConfigError(
                f"{origin}: {dotted!r} looks like a secret value. Store secrets in environment "
                f"variables or the OS keyring and reference them by name (e.g. '{key}_secret')."
            )


def _coerce(raw: str, current: Any, dotted: str) -> Any:
    try:
        if isinstance(current, bool):
            low = raw.strip().lower()
            if low in {"1", "true", "yes", "on"}:
                return True
            if low in {"0", "false", "no", "off"}:
                return False
            raise ValueError(raw)
        if isinstance(current, int):
            return int(raw)
        if isinstance(current, float):
            return float(raw)
        if isinstance(current, list):
            stripped = raw.strip()
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError(raw)
                return parsed
            items = [p.strip() for p in stripped.split(",") if p.strip()]
            if current and all(isinstance(x, int) for x in current):
                return [int(x) for x in items]
            return items
        if isinstance(current, dict):
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(raw)
            return parsed
    except (ValueError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot parse env override for {dotted!r}: {raw!r}") from exc
    return raw


def apply_env_overrides(data: MutableMapping[str, Any], environ: Mapping[str, str]) -> list[str]:
    """Apply ``TS__SECTION__KEY=value`` overrides; unknown keys are errors (typo guard)."""
    applied: list[str] = []
    for name in sorted(environ):
        if not name.startswith(ENV_PREFIX):
            continue
        parts = [p.lower() for p in name[len(ENV_PREFIX):].split("__") if p]
        if not parts:
            continue
        # Market keys are upper-case by convention.
        if parts[0] == "schedule" and len(parts) > 1:
            parts[1] = parts[1].upper()
        if parts[:2] == ["trading", "benchmarks"] and len(parts) > 2:
            parts[2] = parts[2].upper()
        dotted = ".".join(parts)
        leaf = parts[-1]
        if _looks_secret(leaf):
            raise ConfigError(f"Env override {name} would place a secret in config; use a *_secret reference")
        node: Any = data
        for part in parts[:-1]:
            if not isinstance(node, dict) or part not in node:
                raise ConfigError(f"Env override {name} targets unknown section {dotted!r}")
            node = node[part]
        if not isinstance(node, dict) or (leaf not in node and not _is_open_table(".".join(parts[:-1]))):
            raise ConfigError(f"Env override {name} targets unknown key {dotted!r}")
        node[leaf] = _coerce(environ[name], node.get(leaf, ""), dotted)
        applied.append(name)
    return applied


def load_settings(
    environment: str | None = None,
    *,
    config_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
    validate_secrets: bool = True,
) -> Settings:
    """Load, merge and validate settings. Raises :class:`ConfigError` on any problem."""
    env = dict(os.environ if environ is None else environ)
    data = _packaged("defaults.toml")
    sources = ["package:defaults.toml"]

    env_name = (environment or env.get("TS_ENV") or data["app"]["environment"]).strip().lower()
    if env_name not in ENVIRONMENTS:
        raise ConfigError(f"Unknown environment {env_name!r}; expected one of {ENVIRONMENTS}")

    overlay = _packaged(f"environments/{env_name}.toml")
    if overlay:
        _check_no_inline_secrets(overlay, f"environments/{env_name}.toml")
        deep_merge(data, overlay, strict=True, origin=f"environments/{env_name}.toml")
        sources.append(f"package:environments/{env_name}.toml")

    user_file = config_file or env.get("TS_CONFIG_FILE")
    if user_file:
        path = Path(user_file)
        user = _read_toml(path)
        _check_no_inline_secrets(user, str(path))
        deep_merge(data, user, strict=True, origin=str(path))
        sources.append(str(path))
        sibling = path.with_name(f"{path.stem}.{env_name}{path.suffix}")
        if sibling.exists():
            extra = _read_toml(sibling)
            _check_no_inline_secrets(extra, str(sibling))
            deep_merge(data, extra, strict=True, origin=str(sibling))
            sources.append(str(sibling))

    applied = apply_env_overrides(data, env)
    sources.extend(f"env:{n}" for n in applied)
    if env.get("TS_HOME") and "TS__APP__HOME" not in applied:
        data["app"]["home"] = env["TS_HOME"]
        sources.append("env:TS_HOME")
    if overrides:
        _check_no_inline_secrets(overrides, "overrides")
        deep_merge(data, overrides, strict=True, origin="overrides")
        sources.append("overrides")
    data["app"]["environment"] = env_name

    settings = _build(data, tuple(sources))
    validate(settings, env if validate_secrets else None)
    return settings


# --------------------------------------------------------------------------- building/validation


def _zone(name: str, where: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"{where}: unknown timezone {name!r} (pip install tzdata on Windows)") from exc


def _hhmm(value: str, where: str) -> time:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value).strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ConfigError(f"{where}: run_time must be HH:MM, got {value!r}")
    return time(int(m.group(1)), int(m.group(2)))


def _level(value: str, where: str) -> str:
    up = str(value).upper()
    if up not in LEVELS:
        raise ConfigError(f"{where}: level must be one of {LEVELS}, got {value!r}")
    return up


def _positive(value: Any, where: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{where}: expected a number, got {value!r}")
    if value < 0 or (value == 0 and not allow_zero):
        raise ConfigError(f"{where}: must be {'>= 0' if allow_zero else '> 0'}, got {value!r}")
    return int(value)


def _non_negative_float(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ConfigError(f"{where}: expected a number >= 0, got {value!r}")
    return float(value)


def _secondary_dir(raw: Any, home: Path) -> Path | None:
    """``[backup] secondary_dir``: ``~`` and ``%VAR%``/``$VAR`` expanded; empty disables; relative = under home.

    Never fatal: emergency commands must work in a bare shell without HOME/USERPROFILE (copy disabled then).
    """
    text = os.path.expandvars(str(raw or "").strip())
    if not text:
        return None
    try:
        return _rel(text, home)
    except RuntimeError as exc:  # "Could not determine home directory"
        logging.getLogger("trading_system.ops.config").warning(
            "backup.secondary_dir %r not usable (%s); second backup copy disabled", text, exc)
        return None


def _rel(p: str, base: Path) -> Path:
    q = Path(str(p)).expanduser()
    return q if q.is_absolute() else base / q


def _build(data: Mapping[str, Any], sources: tuple[str, ...]) -> Settings:
    try:
        app, paths, trading = data["app"], data["paths"], data["trading"]
        home = Path(str(app["home"])).expanduser()
        state_dir = _rel(paths["state_dir"], home)
        log_dir = _rel(paths["log_dir"], home)
        pc = PathsConfig(
            home=home,
            state_dir=state_dir,
            log_dir=log_dir,
            report_dir=_rel(paths["report_dir"], home),
            backup_dir=_rel(paths["backup_dir"], home),
            backup_extra=tuple(_rel(p, home) for p in paths.get("backup_extra", [])),
            research_dir=_rel(paths.get("research_dir") or "../trading-research/honest-test", home),
        )
        lg = data["logging"]
        logging_cfg = LoggingConfig(
            level=_level(lg["level"], "logging.level"),
            json=bool(lg["json"]),
            console=bool(lg["console"]),
            file_name=str(lg["file_name"]),
            max_bytes=_positive(lg["max_bytes"], "logging.max_bytes"),
            backup_count=_positive(lg["backup_count"], "logging.backup_count", allow_zero=True),
        )
        try:
            markets = tuple(Market(str(m).upper()) for m in trading["markets"])
        except ValueError as exc:
            raise ConfigError(f"trading.markets: {exc}") from exc
        if not markets:
            raise ConfigError("trading.markets must not be empty")

        schedules: dict[Market, MarketSchedule] = {}
        for market in markets:
            raw = data.get("schedule", {}).get(market.value)
            if raw is None:
                raise ConfigError(f"schedule.{market.value} missing for enabled market")
            where = f"schedule.{market.value}"
            weekdays = frozenset(int(d) for d in raw["weekdays"])
            if not weekdays or not weekdays <= set(range(7)):
                raise ConfigError(f"{where}.weekdays must be a non-empty subset of 0..6")
            hol = str(raw.get("holidays_file", "") or "")
            run_tz = str(raw.get("run_timezone", "") or "")
            close = str(raw.get("session_close", "") or "")
            schedules[market] = MarketSchedule(
                market=market,
                timezone=_zone(str(raw["timezone"]), where),
                run_time=_hhmm(raw["run_time"], where),
                weekdays=weekdays,
                max_catchup=timedelta(hours=_positive(raw["max_catchup_hours"], f"{where}.max_catchup_hours")),
                holidays_file=_rel(hol, home) if hol else None,
                run_timezone=_zone(run_tz, f"{where}.run_timezone") if run_tz else None,
                session_close=_hhmm(close, f"{where}.session_close") if close else None,
                data_retry=timedelta(minutes=_positive(raw.get("data_retry_minutes", 30),
                                                       f"{where}.data_retry_minutes")),
            )

        n = data["notifications"]
        channels = tuple(str(c).lower() for c in n["channels"])
        bad = [c for c in channels if c not in NOTIFIER_CHANNELS]
        if bad:
            raise ConfigError(f"notifications.channels: unknown {bad}; allowed {NOTIFIER_CHANNELS}")
        e, w = n["email"], n["webhook"]
        notifications = NotificationsConfig(
            channels=channels,
            min_level=_level(n["min_level"], "notifications.min_level"),
            file_path=_rel(n["file_path"], log_dir),
            email=EmailConfig(
                min_level=_level(e["min_level"], "notifications.email.min_level"),
                smtp_host=str(e["smtp_host"]),
                smtp_port=_positive(e["smtp_port"], "notifications.email.smtp_port"),
                use_tls=bool(e["use_tls"]),
                use_ssl=bool(e["use_ssl"]),
                sender=str(e["sender"]),
                recipients=tuple(str(r) for r in e["recipients"]),
                timeout_seconds=float(e["timeout_seconds"]),
                username_secret=str(e["username_secret"]),
                password_secret=str(e["password_secret"]),
            ),
            webhook=WebhookConfig(
                min_level=_level(w["min_level"], "notifications.webhook.min_level"),
                format=str(w["format"]).lower(),
                timeout_seconds=float(w["timeout_seconds"]),
                retries=_positive(w["retries"], "notifications.webhook.retries", allow_zero=True),
                url_secret=str(w["url_secret"]),
            ),
        )
        env_name = str(app["environment"])
        comp = data.get("companion", {})
        companions = tuple(dict.fromkeys(str(e).strip().lower() for e in comp.get("environments", [])))
        bad_companions = [e for e in companions if e not in COMPANION_ENVIRONMENTS]
        if bad_companions:
            raise ConfigError(f"companion.environments: {bad_companions} not allowed; only "
                              f"{list(COMPANION_ENVIRONMENTS)} (never live)")
        # A shared config (config.toml / TS__COMPANION__*) also reaches the companion itself: it never runs itself.
        companions = tuple(e for e in companions if e != env_name)
        return Settings(
            environment=env_name,
            mode=TradingMode(env_name.upper()),
            display_timezone=_zone(str(app["display_timezone"]), "app.display_timezone"),
            paths=pc,
            logging=logging_cfg,
            markets=markets,
            allow_live=bool(trading["allow_live"]),
            benchmarks={str(k).upper(): str(v) for k, v in dict(trading.get("benchmarks", {})).items()},
            schedules=schedules,
            lock_stale_after=timedelta(minutes=_positive(data["locks"]["stale_after_minutes"],
                                                         "locks.stale_after_minutes")),
            heartbeat_file=_rel(data["health"]["heartbeat_file"], state_dir),
            heartbeat_stale_after=timedelta(minutes=_positive(data["health"]["stale_after_minutes"],
                                                              "health.stale_after_minutes")),
            scheduler_poll_seconds=_positive(data["scheduler"]["poll_seconds"], "scheduler.poll_seconds"),
            components_factory=str(data["pipeline"]["components_factory"]),
            abort_on_reconcile_break=bool(data["pipeline"]["abort_on_reconcile_break"]),
            notifications=notifications,
            backup_keep_last=_positive(data["backup"]["keep_last"], "backup.keep_last"),
            backup_max_age_days=_positive(data["backup"]["max_age_days"], "backup.max_age_days"),
            use_keyring=bool(data["secrets"]["use_keyring"]),
            keyring_service=str(data["secrets"]["keyring_service"]),
            health_min_free_gb=_non_negative_float(data["health"].get("min_free_gb", 2), "health.min_free_gb"),
            maintenance_enabled=bool(data.get("maintenance", {}).get("enabled", True)),
            maintenance_skip_jobs=tuple(str(j) for j in data.get("maintenance", {}).get("skip_jobs", [])),
            backup_secondary_dir=_secondary_dir(data["backup"].get("secondary_dir", ""), home),
            backup_include_env_file=bool(data["backup"].get("include_env_file", False)),
            backup_max_archives=_positive(data["backup"].get("max_archives", 30), "backup.max_archives"),
            companions=companions,
            companion_timeout=timedelta(minutes=_positive(comp.get("timeout_minutes", 60),
                                                          "companion.timeout_minutes")),
            sources=sources,
            raw=copy.deepcopy(dict(data)),
        )
    except KeyError as exc:
        raise ConfigError(f"Missing required config key: {exc}") from exc


def validate(settings: Settings, environ: Mapping[str, str] | None) -> None:
    """Startup validation. ``environ=None`` skips secret presence checks (e.g. ``config show``)."""
    problems: list[str] = []
    n = settings.notifications
    if settings.components_factory and not re.fullmatch(r"[\w.]+:[\w.]+", settings.components_factory):
        problems.append("pipeline.components_factory must look like 'package.module:function'")
    if n.webhook.format not in {"generic", "slack", "teams"}:
        problems.append("notifications.webhook.format must be generic, slack or teams")
    if n.email.use_ssl and n.email.use_tls:
        problems.append("notifications.email: use_ssl and use_tls are mutually exclusive")
    if "email" in n.channels:
        if not n.email.smtp_host:
            problems.append("notifications.email.smtp_host is required when email channel is enabled")
        if not n.email.sender or "@" not in n.email.sender:
            problems.append("notifications.email.sender must be an email address")
        if not n.email.recipients or any("@" not in r for r in n.email.recipients):
            problems.append("notifications.email.recipients must be a non-empty list of addresses")
    for m, sched in settings.schedules.items():
        if sched.holidays_file is not None and not sched.holidays_file.exists():
            problems.append(f"schedule.{m.value}.holidays_file not found: {sched.holidays_file}")

    # Secret presence and live-trading authorisation are only checked for commands that trade/alert
    # (environ given); read-only/emergency commands such as `kill-switch on` must always work.
    if environ is not None:
        if settings.mode is TradingMode.LIVE and not settings.allow_live:
            problems.append("environment 'live' requires trading.allow_live = true in a user config file")
        secrets = settings.secret_provider(environ)
        if "email" in n.channels and not secrets.get(n.email.password_secret):
            problems.append(f"email channel enabled but secret {n.email.password_secret} is not set")
        if "webhook" in n.channels:
            url = secrets.get(n.webhook.url_secret)
            if not url:
                problems.append(f"webhook channel enabled but secret {n.webhook.url_secret} is not set")
            elif not url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
                problems.append("webhook URL must use https:// (http only allowed for localhost)")
        if settings.mode is TradingMode.LIVE and not live_confirmed({LIVE_CONFIRM_ENV: secrets.get(LIVE_CONFIRM_ENV)}):
            problems.append(f"live mode requires secret {live_confirm_hint()}")
    if problems:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(problems))


def _redact(data: Any) -> Any:
    if isinstance(data, dict):
        return {k: ("***" if isinstance(v, str) and v and _looks_secret(k) else _redact(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [_redact(v) for v in data]
    return data


def ensure_dirs(settings: Settings) -> None:
    for p in (settings.paths.state_dir, settings.paths.log_dir, settings.paths.report_dir,
              settings.paths.backup_dir):
        p.mkdir(parents=True, exist_ok=True)
