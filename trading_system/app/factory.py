"""``pipeline.components_factory`` for the production system.

``components_factory(settings, market, session_date=None)`` wires, per market and per run::

    free data (Yahoo + NSE bhavcopy / Nasdaq, cached in SQLite) -> quality gate
      -> settle (paper: migrate renamed symbols, apply splits/bonuses/dividends, simulate the open for
         earlier MOO orders; book fills; pin start-of-day equity)
      -> sleeve strategies (frozen research ports) -> OMS planner (deterministic MOO orders)
      -> risk engine (DefaultRiskEngine; single shared kill switch) -> OMS executor -> broker
      -> reconcile + end-of-day statement -> report/dashboard

Brokers by environment (``app/config/<env>.toml``):

* ``paper`` / ``backtest``: :class:`~trading_system.broker.paper.PaperBroker` (local SQLite; no network writes).
* ``sandbox``: IN -> DhanHQ **sandbox** (fallback: Zerodha Kite **dry-run**, payloads audited, never sent);
  US -> Alpaca **paper** endpoint (or IBKR **paper** via IB Gateway when configured). A broker without
  credentials/connectivity is skipped with a clear message; the first usable one binds the market's state
  (``broker_binding.json``) so one OMS ledger never mixes broker accounts.
* ``live``: intentionally **not wired**. Construction raises; see the production-readiness checklist.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.broker.audit import AuditLog
from trading_system.broker.credentials import get_secret
from trading_system.broker.paper import PaperBroker
from trading_system.core.models import Instrument, Market, OrderStatus, Side, TradingMode
from trading_system.oms import OmsStore, OrderManager
from trading_system.oms.statement import plan_date_of
from trading_system.ops.components import Components, ComponentsUnavailableError
from trading_system.ops.config import Settings
from trading_system.risk import DefaultRiskEngine, calendar_from_provider, load_config, session_hours_from_calendars
from trading_system.risk.config import RiskConfig

from .completion import FractionalCompletion, latest_plan_skips
from .config import MarketAppConfig, load_app_config
from .corporate_actions import (
    Alerter,
    CorporateActionProcessor,
    FrozenRegistry,
    HoldingsGuard,
    LazyAlerts,
    guard_prices,
)
from .data import (
    BenchmarkSource,
    DataCalendar,
    DataRefresher,
    NasdaqScreenerUniverse,
    NseLiquidityUniverse,
    QualityGate,
    RunCachedProvider,
    SafePriceSource,
    StaticUniverse,
    TieredProvider,
    build_data_stack,
)
from .execution import OPEN as OPEN_ORDER_STATUSES
from .execution import KillSwitchEnforcer, OmsExecutor, OmsPlanner, OmsReconciler, Settler

log = logging.getLogger("trading_system.app.factory")

EXCHANGE_TZ = {Market.IN: ZoneInfo("Asia/Kolkata"), Market.US: ZoneInfo("America/New_York")}
DEFAULT_OPEN = {Market.IN: time(9, 15), Market.US: time(9, 30)}


UNFILLED_TERMINAL = frozenset({OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.EXPIRED})
BINDING_FILE = "broker_binding.json"
# Sandbox state created before broker bindings existed belongs to the brokers that were the defaults then.
LEGACY_BINDING = {Market.IN: "kite_dry_run", Market.US: "alpaca_paper"}
_ID_MAP_FILES = {"dhan_sandbox": "dhan_ids.sqlite", "dhan_dry_run": "dhan_ids.sqlite", "ibkr_paper": "ibkr_ids.sqlite"}
_DHAN_OPTIONS = frozenset({"amo_time", "base_url"})
_IBKR_OPTIONS = frozenset({"host", "port", "client_id", "account", "allow_margin_paper_account", "fx_mode",
                           "connect_timeout", "read_timeout", "fx_max_age_days"})

class BrokerUnavailableError(ComponentsUnavailableError):
    """The configured sandbox broker cannot be used (e.g. missing credentials): the run is skipped."""


class BrokerNotConfiguredError(BrokerUnavailableError):
    """The broker has no credentials / optional package configured (reported as "not configured", run skipped)."""


class LiveNotWiredError(RuntimeError):
    """LIVE trading is intentionally not wired in this build (run fails, never silently skips)."""


@dataclass
class MarketPaths:
    root: Path

    @classmethod
    def for_settings(cls, settings: Settings, market: Market) -> MarketPaths:
        return cls(settings.paths.state_dir / "markets" / market.value)

    def __post_init__(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def broker_db(self) -> Path:
        return self.root / "paper_broker.sqlite"

    @property
    def oms_db(self) -> Path:
        return self.root / "oms.sqlite"

    @property
    def audit_log(self) -> Path:
        return self.root / "oms_audit.jsonl"

    @property
    def broker_ids(self) -> Path:
        return self.root / "broker_ids.sqlite"

    def ids_for(self, broker: str) -> Path:
        """Order-id map of a real-broker adapter (Kite/Alpaca keep the historical ``broker_ids.sqlite``)."""
        return self.root / _ID_MAP_FILES.get(broker, "broker_ids.sqlite")

    @property
    def broker_binding(self) -> Path:
        return self.root / BINDING_FILE

    def bind_broker(self, broker: str, when: datetime) -> None:
        tmp = self.broker_binding.with_suffix(".tmp")
        tmp.write_text(json.dumps({"broker": broker, "bound_at": when.isoformat(),
                                   "note": "this market's OMS ledger belongs to this broker account; archive the "
                                           "directory to switch brokers"}, indent=1), encoding="utf-8")
        tmp.replace(self.broker_binding)

    @property
    def risk_dir(self) -> Path:
        return self.root / "risk"

    @property
    def frozen_registry(self) -> Path:
        return self.root / "frozen.json"


# Brokers for which ``limits.credit_pending_sells`` is safe: the local paper simulator fills every MOO sell
# before any buy at the same open and refuses a buy its cash cannot fund at fill time. Real broker APIs
# (Alpaca sends fractional MOO as DAY orders after the auction and paper accounts have margin buying power;
# IBKR/Dhan cash accounts reject buys funded by pending sells) do not guarantee that, so the credit is off.
SELL_CREDIT_BROKERS = frozenset({"paper"})


def build_risk_engine(app: MarketAppConfig, settings: Settings, paths: MarketPaths, *, provider: Any,
                      clock: Callable[[], datetime], calendars: Any = None) -> DefaultRiskEngine:
    """Risk engine whose kill switch IS the system kill switch (``settings.paths.kill_switch_file``).

    ``calendars`` (``{Market: ExchangeCalendar}``): the same exchange calendars the scheduler and the paper
    replay use, so special sessions (weekend Budget days, Muhurat) and early closes agree everywhere."""
    base = load_config(app.risk_config)
    if TradingMode.LIVE in base.allowed_modes:
        raise ValueError(f"{app.risk_config}: LIVE must not be an allowed mode in packaged/paper risk configs")
    data = base.model_dump()
    data["paths"].update(
        state_path=str(paths.risk_dir / "state.json"),
        audit_log_path=str(paths.risk_dir / "audit.jsonl"),
        kill_switch_state_path=str(settings.paths.kill_switch_file),
        kill_switch_flag_path=str(settings.paths.kill_switch_flag_file),
    )
    if app.broker not in SELL_CREDIT_BROKERS:
        data["limits"]["credit_pending_sells"] = False
    paths.risk_dir.mkdir(parents=True, exist_ok=True)
    config = RiskConfig.model_validate(data)
    return DefaultRiskEngine(config, trading_day=calendar_from_provider(provider),
                             session_hours=session_hours_from_calendars(calendars) if calendars else None,
                             clock=clock)


def _user_app_config(settings: Settings) -> str | None:
    value = str(dict(settings.raw.get("pipeline", {})).get("app_config", "") or "")
    if not value:
        return None
    path = Path(value).expanduser()
    return str(path if path.is_absolute() else settings.paths.home / path)


def _environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def alpaca_paper_keys(settings: Settings, environ: Mapping[str, str] | None = None) -> tuple[str | None, str | None]:
    """Alpaca paper keys: broker-style ``ALPACA_API_*`` names first, then the secrets registry (``alpaca_key_id``)."""
    from trading_system import secrets as sec

    env, kr = _environ(environ), settings.use_keyring
    key = (get_secret("ALPACA_API_KEY_ID", env=env, use_keyring=kr, required=False)
           or sec.lookup("alpaca_key_id", environ=env, use_keyring=kr))
    secret = (get_secret("ALPACA_API_SECRET_KEY", env=env, use_keyring=kr, required=False)
              or sec.lookup("alpaca_secret_key", environ=env, use_keyring=kr))
    return key, secret


def _options(app: MarketAppConfig, allowed: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in app.broker_options.items() if k in allowed}


def _check_options(app: MarketAppConfig) -> None:
    unknown = sorted(set(app.broker_options) - _DHAN_OPTIONS - _IBKR_OPTIONS)
    if unknown:
        raise BrokerUnavailableError(f"[{app.market.value}.broker_options]: unknown option(s) {unknown}; known: "
                                     f"{sorted(_DHAN_OPTIONS | _IBKR_OPTIONS)}")


def construct_broker(name: str, app: MarketAppConfig, settings: Settings, *, id_map: Callable[[], Any],
                     audit: AuditLog | None, clock: Callable[[], datetime],
                     environ: Mapping[str, str] | None = None, ibkr_client_factory: Any = None) -> Any:
    """Build one non-paper broker by name; :class:`BrokerUnavailableError` when it cannot be used (skip, no crash).

    ``id_map`` is a factory so no id-map file is created for a broker that turns out to be unavailable.
    """
    mode = settings.mode
    if mode is TradingMode.LIVE:
        raise LiveNotWiredError("LIVE trading is intentionally not wired in this build")
    if mode not in (TradingMode.PAPER, TradingMode.SANDBOX):
        raise BrokerUnavailableError(f"broker {name!r} cannot run in {mode.value}")
    _check_options(app)
    env, kr = _environ(environ), settings.use_keyring
    if name == "kite_dry_run":
        from trading_system.broker.kite import KiteBroker

        if not (get_secret("KITE_API_KEY", env=env, use_keyring=kr, required=False)
                and get_secret("KITE_ACCESS_TOKEN", env=env, use_keyring=kr, required=False)):
            raise BrokerNotConfiguredError(
                "Zerodha Kite DRY-RUN needs read-only credentials KITE_API_KEY and KITE_ACCESS_TOKEN "
                "(account/holdings); they are not set. Zerodha has no official sandbox; dry-run never sends writes.")
        return KiteBroker(mode=TradingMode.SANDBOX, allow_live=False, env=env, use_keyring=kr, id_map=id_map(),
                          audit=audit, clock=clock)
    if name == "alpaca_paper":
        from trading_system.broker.alpaca import API_KEY_ID_ENV, API_SECRET_KEY_ENV, AlpacaBroker

        key, secret = alpaca_paper_keys(settings, environ)
        if not (key and secret):
            raise BrokerNotConfiguredError(
                "the Alpaca PAPER endpoint needs paper API keys (secrets alpaca_key_id / alpaca_secret_key, or "
                "ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY); they are not set.")
        return AlpacaBroker(mode=TradingMode.PAPER if mode is TradingMode.PAPER else TradingMode.SANDBOX,
                            allow_live=False, env={API_KEY_ID_ENV: key, API_SECRET_KEY_ENV: secret},
                            id_map=id_map(), audit=audit, clock=clock)
    if name in ("dhan_sandbox", "dhan_dry_run"):
        from trading_system import secrets as sec
        from trading_system.broker.dhan import SANDBOX_BASE_URL as DHAN_SANDBOX_BASE_URL
        from trading_system.broker.dhan import DhanBroker, DhanEndpoint
        from trading_system.broker.dhan_instruments import DhanInstrumentMaster

        if not (sec.lookup("dhan_client_id", environ=env, use_keyring=kr)
                and sec.lookup("dhan_access_token", environ=env, use_keyring=kr)):
            raise BrokerNotConfiguredError(
                "the DhanHQ sandbox needs dhan_client_id and dhan_access_token; they are not set. DhanHQ sandbox "
                "access now requires logging in with a KYC'd Dhan trading account (Dhan Cloud), so without one "
                "this broker stays unconfigured (see docs/brokers-onboarding.md).")
        options = _options(app, _DHAN_OPTIONS)
        return DhanBroker(mode=mode, endpoint=DhanEndpoint.DRY_RUN if name == "dhan_dry_run" else DhanEndpoint.SANDBOX,
                          env=env, use_keyring=kr, id_map=id_map(), audit=audit, clock=clock,
                          instruments=DhanInstrumentMaster(settings.paths.state_dir / "brokers" / "dhan"),
                          amo_time=str(options.get("amo_time", "OPEN")),
                          base_url=str(options.get("base_url", DHAN_SANDBOX_BASE_URL)))
    if name == "ibkr_paper":
        from trading_system.broker.fx import FxRateProvider
        from trading_system.broker.ibkr import DEFAULT_CLIENT_ID, DEFAULT_HOST, PAPER_PORT, IBKRBroker

        options = _options(app, _IBKR_OPTIONS)
        host = str(options.get("host", DEFAULT_HOST))
        port = int(options.get("port", PAPER_PORT))
        if ibkr_client_factory is None:
            if importlib.util.find_spec("ib_async") is None:
                raise BrokerNotConfiguredError('IBKR needs the optional ib_async package: '
                                             'pip install -c requirements.lock -e ".[ibkr]"')
            from trading_system.broker.ibkr import _gateway_listening

            if not _gateway_listening(host, port):
                raise BrokerUnavailableError(
                    f"IB Gateway/TWS is not listening on {host}:{port}. Start IB Gateway, log into the PAPER account "
                    "(manual re-login at least weekly) and enable the API socket (see docs/brokers-onboarding.md).")
        return IBKRBroker(mode=mode, host=host, port=port,
                          client_id=int(options.get("client_id", DEFAULT_CLIENT_ID)),
                          account=str(options["account"]) if options.get("account") else None,
                          allow_margin_paper_account=bool(options.get("allow_margin_paper_account", False)),
                          fx_mode=str(options.get("fx_mode", "usd_cash_only")),
                          connect_timeout=float(options.get("connect_timeout", 10.0)),
                          read_timeout=float(options.get("read_timeout", 8.0)),
                          fx_provider=FxRateProvider(settings.paths.state_dir / "brokers" / "fx",
                                                     max_age=timedelta(days=int(options.get("fx_max_age_days", 5)))),
                          client_factory=ibkr_client_factory, id_map=id_map(), audit=audit, clock=clock)
    raise BrokerUnavailableError(f"unknown broker {name!r}")


def read_broker_binding(market_root: Path, market: Market) -> str | None:
    """The broker this market's state belongs to (legacy state without a binding file -> the old default)."""
    path = market_root / BINDING_FILE
    if path.is_file():
        try:
            return str(json.loads(path.read_text(encoding="utf-8"))["broker"])
        except (OSError, ValueError, KeyError) as exc:
            raise BrokerUnavailableError(f"unreadable broker binding {path}: {exc}") from exc
    if (market_root / "oms.sqlite").exists():
        return LEGACY_BINDING[market]
    return None


def broker_candidates(app: MarketAppConfig, bound: str | None) -> list[str]:
    candidates = [app.broker] + ([app.broker_fallback] if app.broker_fallback else [])
    if bound is None:
        return candidates
    if bound not in candidates:
        raise BrokerUnavailableError(
            f"the {app.market.value} state is bound to broker {bound!r} (its OMS ledger belongs to that account) but "
            f"the configuration now asks for {candidates}. Archive the state directory markets/{app.market.value} "
            "to start fresh with the new broker; nothing was switched automatically.")
    return [bound]


def build_broker(app: MarketAppConfig, settings: Settings, paths: MarketPaths, audit: AuditLog,
                 clock: Callable[[], datetime]) -> Any:
    mode = settings.mode
    if mode is TradingMode.LIVE:
        raise LiveNotWiredError("LIVE trading is intentionally not wired in this build "
                                     "(see docs/ARCHITECTURE.md, production readiness checklist)")
    if app.broker == "paper":
        if mode not in (TradingMode.PAPER, TradingMode.BACKTEST, TradingMode.SANDBOX):
            raise BrokerUnavailableError(f"paper broker cannot run in {mode.value}")
        return PaperBroker(paths.broker_db, market=app.market, initial_cash=app.initial_cash,
                           account_id=app.account_id, mode=mode, currency=app.currency,
                           max_participation=app.max_participation, audit=audit, clock=clock)
    from trading_system.broker.idmap import OrderIdMap

    bound = read_broker_binding(paths.root, app.market)
    candidates = broker_candidates(app, bound)
    if bound is not None and bound != app.broker:
        log.warning("%s sandbox state is bound to %s, not the configured primary %s; staying on %s",
                    app.market.value, bound, app.broker, bound)
    reasons: list[str] = []
    for name in candidates:
        try:
            broker = construct_broker(name, app, settings, id_map=partial(OrderIdMap, paths.ids_for(name)),
                                      audit=audit, clock=clock)
        except BrokerUnavailableError as exc:
            reasons.append(f"{name}: {exc}")
            continue
        if name in _SESSION_PROBED:
            _probe_session(broker, name, app.market)
        if bound is None:
            paths.bind_broker(name, clock())
        return broker
    raise BrokerUnavailableError(f"no usable {app.market.value} sandbox broker, so the run is skipped - "
                                 + " | ".join(reasons))


# Brokers whose usability depends on a session the operator logs into (IB Gateway): probed once before use.
_SESSION_PROBED = frozenset({"ibkr_paper"})


def _probe_session(broker: Any, name: str, market: Market) -> None:
    """Fail closed when the gateway listens but its session cannot be used yet (logged out, login pending, API
    handshake refused): :class:`BrokerUnavailableError` skips the run (retried on the next tick) and deliberately
    does **not** try a fallback broker. Non-paper accounts and other errors still raise (the run fails)."""
    from trading_system.broker.errors import TransientBrokerError

    try:
        broker.get_account()
    except TransientBrokerError as exc:
        with contextlib.suppress(Exception):
            broker.close()
        raise BrokerUnavailableError(
            f"{name}: the gateway is listening but its session is not usable now ({exc}). Log IB Gateway into the "
            f"PAPER account; the {market.value} run is retried on every tick until the catch-up cutoff. No other "
            "broker is tried.") from exc


BUY_HOLD_REBALANCE = ("initial_only", "month_end")


def _sleeve_strategy(name: str, market: Market, params: dict[str, Any], universe: Any,
                     holdings: Callable[[], set[str]]) -> Any:
    from trading_system.strategies import RebalancePolicy, build_strategy

    deps: dict[str, Any] = {"holdings_provider": holdings}
    if name in ("in_momentum", "us_core_satellite"):
        deps["universe_provider"] = universe
    if name in ("in_buy_hold", "us_buy_hold"):
        # Buy-and-hold has no research parameters; only its cadence is configurable:
        #   "initial_only" (default, research): buy once (initial build), never rebalanced;
        #   "month_end": re-weighted to its allocation at every month-end rebalance, no initial-build trigger
        #   (so a missing position never causes a mid-month rebalance of the whole account).
        params = dict(params)
        cadence = str(params.pop("rebalance", "initial_only"))
        if cadence not in BUY_HOLD_REBALANCE:
            raise ValueError(f"sleeve {name}: params.rebalance must be one of {BUY_HOLD_REBALANCE}, got {cadence!r}")
        if cadence == "month_end":
            deps["rebalance"] = RebalancePolicy(month_end=True, initial_build=False)
    if params:
        raise ValueError(f"sleeve {name}: per-sleeve parameter overrides are not supported; the research "
                         "parameters are frozen (change them in code with a new parity test)")
    return build_strategy(name, market, **deps)


def required_symbols_of(strategy: Any) -> set[str]:
    """Symbols a sleeve must have clean data for (ETF sets, defensive fallback, SPY core, buy-hold)."""
    out: set[str] = set()
    for attr in ("instruments",):
        out |= {i.symbol for i in getattr(strategy, attr, None) or ()}
    for attr in ("defensive_instrument", "core_instrument", "instrument"):
        inst = getattr(strategy, attr, None)
        if inst is not None:
            out.add(inst.symbol)
    return out


def _universe(app: MarketAppConfig, stack: Any) -> Any:
    kind = str(app.universe.get("kind", ""))
    if kind == "nse_liquidity":
        return NseLiquidityUniverse(stack.nse, stack.nse_http, pool_size=int(app.universe.get("pool_size", 300)),
                                    sessions=int(app.universe.get("sessions", 63)),
                                    min_price=float(app.universe.get("min_price", 50)))
    if kind == "nasdaq_screener":
        return NasdaqScreenerUniverse(stack.nasdaq_http, stack.nasdaq_http,
                                      pool_size=int(app.universe.get("pool_size", 700)),
                                      min_price=float(app.universe.get("min_price", 10)))
    if kind == "static":
        from trading_system.strategies.instruments import default_instrument

        return StaticUniverse([default_instrument(str(s), app.market) for s in app.universe.get("symbols", [])])
    raise ValueError(f"[{app.market.value}.universe].kind must be nse_liquidity, nasdaq_screener or static")


def assemble(app: MarketAppConfig, settings: Settings, *, reconciled: Any, scan: Any | None,
             universe: Any, calendars: Any | None = None,
             clock: Callable[[], datetime] = lambda: datetime.now(UTC),
             symbol_changes: Any | None = None, listings: Any | None = None,
             alerts: Any | None = None, source_status: dict[str, Any] | None = None,
             action_review: Any | None = None) -> Components:
    """Wire components from already-built data providers (used by the factory and by offline E2E tests).

    ``symbol_changes`` (``changes(market) -> [SymbolChange]``; production: the cached official NSE list),
    ``listings`` (``removed() -> {symbol: ...}``; default: the snapshots of the ``universe_refresh`` job
    under ``<state_dir>/universe/<M>``) and ``alerts`` (``maintenance(level, title, body, ...)``) drive
    the automatic holdings maintenance (see :mod:`trading_system.app.corporate_actions`).
    """
    from trading_system.app.action_review import ReviewStore
    from trading_system.data.symbol_changes import ListingStore
    from trading_system.strategies import Sleeve, SleeveAllocator
    from trading_system.strategies.instruments import default_instrument

    market = app.market
    paths = MarketPaths.for_settings(settings, market)
    audit = AuditLog(paths.audit_log, clock=clock)
    broker = build_broker(app, settings, paths, audit, clock)
    guard_ref: dict[str, HoldingsGuard] = {}

    def held() -> set[str]:
        # Frozen holdings (stale/delisted) are not incumbents: strategies neither keep nor trade them.
        frozen = guard_ref["guard"].frozen() if "guard" in guard_ref else set()
        return {p.instrument.symbol for p in broker.get_account().positions
                if p.quantity and p.instrument.market is market} - frozen

    sleeves: list[Sleeve] = []
    for sleeve in app.sleeves:
        sleeves.append(Sleeve(_sleeve_strategy(sleeve.strategy, market, dict(sleeve.params), universe, held),
                              sleeve.allocation, sleeve.effective_from, sleeve.effective_until))
    allocator = SleeveAllocator(app.strategy_id, sleeves)
    # Every scheduled sleeve (past, current and future) keeps its instruments "required": clean data is needed
    # before a changeover and retired sleeves' holdings until they are sold.
    required_symbols: set[str] = {app.benchmark}
    for scheduled in sleeves:
        required_symbols |= required_symbols_of(scheduled.strategy)
    benchmark = default_instrument(app.benchmark, market)
    alert = Alerter(alerts, market)
    guard = HoldingsGuard(
        market=market, broker=broker, registry=FrozenRegistry(paths.frozen_registry), core_symbols=required_symbols,
        symbol_changes=symbol_changes,
        listings=(listings if listings is not None
                  else ListingStore(settings.paths.state_dir / "universe" / market.value)),
        alert=alert,
        review=(action_review if action_review is not None
                else ReviewStore.for_state_dir(settings.paths.state_dir, market)))
    guard_ref["guard"] = guard

    def required() -> list[Instrument]:
        out = {s: default_instrument(s, market) for s in sorted(required_symbols)}
        for pos in broker.get_account().positions:
            if pos.quantity and pos.instrument.market is market:
                out[pos.instrument.symbol] = pos.instrument
        return list(out.values())

    important_cache: dict[str, set[str]] = {}

    def important() -> set[str]:
        # Evaluated once, when the strategies first read data (after the settle step booked fills).
        if "value" not in important_cache:
            important_cache["value"] = {i.symbol for i in required()}
        return important_cache["value"]

    gated = RunCachedProvider(reconciled)
    provider: Any = TieredProvider(gated, scan, important) if scan is not None else gated
    risk = build_risk_engine(app, settings, paths, provider=gated, clock=clock,
                             calendars=calendars if isinstance(calendars, Mapping) else None)
    oms = OrderManager(broker, risk, OmsStore(paths.oms_db, clock=clock), audit, planner_config=app.planner,
                       cash_tolerance=app.cash_tolerance, clock=clock, tag=app.strategy_id)
    prices = SafePriceSource(gated)
    tz = EXCHANGE_TZ[market]

    def session_open(d: date) -> datetime:
        cal = calendars.get(market) if isinstance(calendars, dict) else None
        if cal is not None:
            with contextlib.suppress(Exception):  # fall back to the regular session open
                return cal.session_open(d)
        return datetime.combine(d, DEFAULT_OPEN[market], tz)

    def previous_session(d: date) -> date:
        sessions = gated.trading_calendar(market, d - timedelta(days=20), d - timedelta(days=1))
        if not sessions:
            raise ValueError(f"no {market.value} session in the 20 days before {d}")
        return max(sessions)

    last_prices: dict[str, Any] = {}

    def run_prices() -> dict[str, Decimal]:
        return dict(last_prices.get("value", {}))

    class _RecordingPrices:
        """Session closes; frozen holdings without a current close are valued at their last mark."""

        def prices(self, m: Market, session_date: date, instruments: Any) -> dict[str, Decimal]:
            instruments = list(instruments)
            value = guard_prices(prices.prices(m, session_date, instruments), instruments, guard)
            last_prices["value"] = value
            return value

    def marks(session_date: date) -> dict[str, Decimal]:
        # Held positions plus instruments with pending orders (EOD statement estimates their notional).
        insts = {p.instrument.symbol: p.instrument for p in broker.get_account().positions
                 if p.instrument.market is market}
        for record in oms.store.orders(OPEN_ORDER_STATUSES):
            insts.setdefault(record.order.instrument.symbol, record.order.instrument)
        listed = list(insts.values())
        return guard_prices(prices.prices(market, session_date, listed), listed, guard)

    def frozen_reasons() -> dict[str, str]:
        entries = guard.registry.entries()
        return {s: str(entries.get(s, {}).get("reason", "frozen")) for s in guard.frozen()}

    def plan_skips(as_of: date) -> Any:
        from trading_system.ops.state import StateStore

        state_db = settings.paths.state_db
        if not Path(state_db).exists():
            return None
        return latest_plan_skips(StateStore(state_db, read_only=True), market, broker.mode.value, as_of)

    def failed_since(plan_date: date) -> dict[str, str]:
        # Buys planned after the skipping plan that ended without any fill (rejected/cancelled/expired).
        out: dict[str, str] = {}
        for record in oms.store.orders():
            planned = plan_date_of(record.client_order_id)
            if (planned is not None and planned > plan_date and record.order.side is Side.BUY
                    and record.status in UNFILLED_TERMINAL and not record.filled_quantity):
                out[record.order.instrument.symbol] = record.status.value
        return out

    strategy = FractionalCompletion(allocator, enabled=app.planner.fractional_shares, plan_skips=plan_skips,
                                    held=held, instrument=lambda s: default_instrument(s, market),
                                    failed_since=failed_since)

    return Components(
        data_refresher=DataRefresher(gated, required, app.data_lookback_days,
                                     configured=(lambda: dict(source_status)) if source_status is not None else None),
        quality_gate=QualityGate(gated, required, app.data_lookback_days, guard=guard),
        data_provider=provider,
        strategies=[strategy],
        price_source=_RecordingPrices(),
        order_planner=OmsPlanner(oms, app.planner, order_type=app.order_type, frozen=frozen_reasons),
        risk_engine=risk,
        broker=broker,
        executor=OmsExecutor(oms, run_prices),
        reconciler=OmsReconciler(oms, marks, settings.paths.report_dir / "statements" / market.value, tz),
        benchmark_source=BenchmarkSource(gated, benchmark),
        calendar=DataCalendar(gated),
        settler=Settler(oms, risk, gated, market=market, account_id=broker.get_account().account_id,
                        session_open=session_open, previous_session=previous_session, clock=clock,
                        holdings=CorporateActionProcessor(oms, gated, market=market, guard=guard, alert=alert)),
        kill_switch_enforcer=KillSwitchEnforcer(oms),
        extras={"app_config": app, "oms": oms, "allocator": allocator, "paths": paths, "prices": prices,
                "holdings_guard": guard, "alerter": alert},
        closeables=[c for c in (broker, oms.store, risk) if hasattr(c, "close")],
    )


def _production_alerts(settings: Settings) -> Any:
    """AlertManager like the CLI's, built lazily on the first holdings alert of a run."""

    def build() -> Any:
        from trading_system.ops.notify import AlertManager, build_notifier
        from trading_system.ops.state import StateStore

        return AlertManager(build_notifier(settings, strict=False), environment=settings.environment,
                            store=StateStore(settings.paths.state_db))

    return LazyAlerts(build)


def components_factory(settings: Settings, market: Market, session_date: date | None = None) -> Components:
    """Entry point configured as ``pipeline.components_factory``."""
    from trading_system.data.symbol_changes import SymbolChangeFeed

    app = load_app_config(settings.environment, market, user_file=_user_app_config(settings))
    if settings.mode is TradingMode.LIVE:
        raise LiveNotWiredError("LIVE trading is intentionally not wired in this build")
    # secrets.use_keyring = false must keep the data layer's optional keys (Tiingo/Alpaca) out of the
    # OS keyring too: environment variables only.
    stack = build_data_stack(settings.paths.state_dir / "market_data.sqlite",
                             environ=None if settings.use_keyring else dict(os.environ))
    # Official NSE symbol changes, refreshed at most daily (cached with provenance; a failed refresh
    # keeps the cached copy). Own HTTP client: a refusal there must not block the bhavcopy reference.
    # The U.S. has no free official rename feed.
    from trading_system.data.providers.nse import nse_http

    changes = (SymbolChangeFeed(settings.paths.state_dir / "universe" / Market.IN.value, nse_http)
               if market is Market.IN else None)
    return assemble(app, settings, reconciled=stack.reconciled, scan=stack.scan, universe=_universe(app, stack),
                    calendars=stack.calendars, symbol_changes=changes, alerts=_production_alerts(settings),
                    source_status=stack.configured)
