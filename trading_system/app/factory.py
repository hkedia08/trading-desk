"""``pipeline.components_factory`` for the production system.

``components_factory(settings, market, session_date=None)`` wires, per market and per run::

    free data (Yahoo + NSE bhavcopy / Nasdaq, cached in SQLite) -> quality gate
      -> settle (paper: migrate renamed symbols, apply splits/bonuses/dividends, simulate the open for
         earlier MOO orders; book fills; pin start-of-day equity)
      -> sleeve strategies (frozen research ports) -> OMS planner (deterministic MOO orders)
      -> risk engine (DefaultRiskEngine; single shared kill switch) -> OMS executor -> broker
      -> reconcile + end-of-day statement -> report/dashboard

Brokers by environment (``app/config/paper.toml``):

* ``paper`` / ``backtest``: :class:`~trading_system.broker.paper.PaperBroker` (local SQLite; no network writes).
* ``live``: intentionally **not wired**. Construction raises; see the production-readiness checklist.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from trading_system.broker.audit import AuditLog
from trading_system.broker.paper import PaperBroker
from trading_system.core.layout import MarketLayout, StateLayout
from trading_system.core.models import Market, TradingMode
from trading_system.oms import OmsStore, OrderManager
from trading_system.ops.components import Components
from trading_system.ops.config import Settings
from trading_system.risk import DefaultRiskEngine, calendar_from_provider, load_config, session_hours_from_calendars
from trading_system.risk.config import RiskConfig

from .completion import FractionalCompletion
from .config import MarketAppConfig, load_app_config
from .corporate_actions import (
    Alerter,
    CorporateActionProcessor,
    FrozenRegistry,
    HoldingsGuard,
    LazyAlerts,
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
from .execution import KillSwitchEnforcer, OmsExecutor, OmsPlanner, OmsReconciler, Settler
from .incumbents import SLEEVE_PREDECESSORS, STOCK_STRATEGIES, SleeveIncumbentResolver, latest_sleeve_targets
from .runtime import DEFAULT_OPEN, EXCHANGE_TZ, UNFILLED_TERMINAL, MarketRuntime, RecordingPriceSource

log = logging.getLogger("trading_system.app.factory")

__all__ = [
    "BUY_HOLD_REBALANCE", "DEFAULT_OPEN", "EXCHANGE_TZ", "LiveNotWiredError", "MarketPaths",
    "SELL_CREDIT_BROKERS", "SLEEVE_PREDECESSORS", "STOCK_STRATEGIES", "UNFILLED_TERMINAL",
    "assemble", "build_broker", "build_risk_engine", "components_factory",
    "latest_sleeve_targets", "required_symbols_of",
]


class LiveNotWiredError(RuntimeError):
    """LIVE trading is intentionally not wired in this build (run fails, never silently skips)."""


@dataclass
class MarketPaths:
    root: Path

    @classmethod
    def for_settings(cls, settings: Settings, market: Market) -> MarketPaths:
        return cls(StateLayout(settings.paths.state_dir).market(market).root)

    def __post_init__(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def layout(self) -> MarketLayout:
        return MarketLayout(self.root)

    @property
    def broker_db(self) -> Path:
        return self.layout.broker_db

    @property
    def oms_db(self) -> Path:
        return self.layout.oms_db

    @property
    def audit_log(self) -> Path:
        return self.layout.oms_audit_log

    @property
    def risk_dir(self) -> Path:
        return self.layout.risk_dir

    @property
    def frozen_registry(self) -> Path:
        return self.layout.frozen_registry


# Brokers for which ``limits.credit_pending_sells`` is safe: the local paper simulator fills every MOO sell
# before any buy at the same open and refuses a buy its cash cannot fund at fill time. Real broker APIs (e.g.
# fractional MOO sent as DAY orders after the auction, margin buying power, cash accounts rejecting buys funded
# by pending sells) do not guarantee that, so the credit is off for anything else.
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
        state_path=str(paths.layout.risk_state),
        audit_log_path=str(paths.layout.risk_audit_log),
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


def build_broker(app: MarketAppConfig, settings: Settings, paths: MarketPaths, audit: AuditLog,
                 clock: Callable[[], datetime]) -> Any:
    mode = settings.mode
    if mode is TradingMode.LIVE:
        raise LiveNotWiredError("LIVE trading is intentionally not wired in this build "
                                     "(see docs/ARCHITECTURE.md, production readiness checklist)")
    if app.broker == "paper":
        if mode not in (TradingMode.PAPER, TradingMode.BACKTEST):
            raise ValueError(f"paper broker cannot run in {mode.value}")
        return PaperBroker(paths.broker_db, market=app.market, initial_cash=app.initial_cash,
                           account_id=app.account_id, mode=mode, currency=app.currency,
                           max_participation=app.max_participation, audit=audit, clock=clock)
    raise LiveNotWiredError(f"broker {app.broker!r} is not wired in this build (only the paper simulator is)")


BUY_HOLD_REBALANCE = ("initial_only", "month_end")


def _sleeve_strategy(name: str, market: Market, params: dict[str, Any], universe: Any,
                     holdings: Callable[[], set[str]]) -> Any:
    from trading_system.strategies import RebalancePolicy, build_strategy

    deps: dict[str, Any] = {"holdings_provider": holdings}
    if name in STOCK_STRATEGIES:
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
    """Symbols a sleeve must have clean data for (ETF sets, defensive/regime anchors, SPY core, buy-hold)."""
    out: set[str] = set()
    for attr in ("instruments",):
        out |= {i.symbol for i in getattr(strategy, attr, None) or ()}
    for attr in ("defensive_instrument", "regime_instrument", "core_instrument", "instrument"):
        inst = getattr(strategy, attr, None)
        if inst is not None:
            out.add(inst.symbol)
    return out


def _universe(app: MarketAppConfig, stack: Any) -> Any:
    if not any(sleeve.strategy in STOCK_STRATEGIES for sleeve in app.sleeves):
        return None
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
             action_review: Any | None = None, session_date: date | None = None) -> Components:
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
    state_layout = StateLayout(settings.paths.state_dir, settings.paths.report_dir)
    paths = MarketPaths.for_settings(settings, market)
    audit = AuditLog(paths.audit_log, clock=clock)
    broker = build_broker(app, settings, paths, audit, clock)
    rt = MarketRuntime(market=market, broker=broker, settings=settings, calendars=calendars, clock=clock)

    incumbents = SleeveIncumbentResolver(
        state_db=settings.paths.state_db, market=market, mode=broker.mode.value, sleeves=app.sleeves,
        held=rt.held, changes=rt.changes, clock=clock, session_date=session_date)
    sleeves = [
        Sleeve(_sleeve_strategy(s.strategy, market, dict(s.params), universe, incumbents.for_sleeve(s)),
               s.allocation, s.effective_from, s.effective_until)
        for s in app.sleeves
    ]
    allocator = SleeveAllocator(app.strategy_id, sleeves)
    # When a session date is known, only active sleeves' instruments (plus the benchmark) are core-required;
    # retired sleeves' holdings remain in required() via broker positions until sold and settled.
    active_for_required = allocator.active_sleeves(session_date) if session_date is not None else sleeves
    required_symbols: set[str] = {app.benchmark}
    for scheduled in active_for_required:
        required_symbols |= required_symbols_of(scheduled.strategy)
    rt.required_symbols = required_symbols

    alert = Alerter(alerts, market)
    guard = HoldingsGuard(
        market=market, broker=broker, registry=FrozenRegistry(paths.frozen_registry), core_symbols=required_symbols,
        symbol_changes=symbol_changes,
        listings=(listings if listings is not None else ListingStore(state_layout.universe_dir(market))),
        alert=alert,
        review=(action_review if action_review is not None
                else ReviewStore.for_state_dir(settings.paths.state_dir, market)))
    rt.guard = guard

    gated = RunCachedProvider(reconciled)
    rt.gated = gated
    provider: Any = TieredProvider(gated, scan, rt.important) if scan is not None else gated
    risk = build_risk_engine(app, settings, paths, provider=gated, clock=clock,
                             calendars=calendars if isinstance(calendars, Mapping) else None)
    oms = OrderManager(broker, risk, OmsStore(paths.oms_db, clock=clock), audit, planner_config=app.planner,
                       cash_tolerance=app.cash_tolerance, clock=clock, tag=app.strategy_id)
    rt.oms = oms
    prices = SafePriceSource(gated)
    rt.prices = prices
    recording_prices = RecordingPriceSource(prices, guard)
    strategy = FractionalCompletion(allocator, enabled=app.planner.fractional_shares, plan_skips=rt.plan_skips,
                                    held=rt.held, instrument=rt.instrument, failed_since=rt.failed_since)

    return Components(
        data_refresher=DataRefresher(gated, rt.required, app.data_lookback_days,
                                     configured=(lambda: dict(source_status)) if source_status is not None else None),
        quality_gate=QualityGate(gated, rt.required, app.data_lookback_days, guard=guard),
        data_provider=provider,
        strategies=[strategy],
        price_source=recording_prices,
        order_planner=OmsPlanner(oms, app.planner, order_type=app.order_type, frozen=rt.frozen_reasons),
        risk_engine=risk,
        broker=broker,
        executor=OmsExecutor(oms, recording_prices.last_prices),
        reconciler=OmsReconciler(oms, rt.marks, state_layout.statements_dir(market), rt.tz),
        benchmark_source=BenchmarkSource(gated, default_instrument(app.benchmark, market)),
        calendar=DataCalendar(gated),
        settler=Settler(oms, risk, gated, market=market, account_id=broker.get_account().account_id,
                        session_open=rt.session_open, previous_session=rt.previous_session, clock=clock,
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
    from trading_system.data.providers.nse import nse_http
    from trading_system.data.symbol_changes import SymbolChangeFeed

    app = load_app_config(settings.environment, market, user_file=_user_app_config(settings))
    if settings.mode is TradingMode.LIVE:
        raise LiveNotWiredError("LIVE trading is intentionally not wired in this build")
    layout = StateLayout(settings.paths.state_dir)
    # secrets.use_keyring = false must keep the data layer's optional keys (Tiingo/Alpaca) out of the
    # OS keyring too: environment variables only.
    stack = build_data_stack(layout.market_data_db, environ=None if settings.use_keyring else dict(os.environ))
    # Official NSE symbol changes, refreshed at most daily (cached with provenance; a failed refresh
    # keeps the cached copy). Own HTTP client: a refusal there must not block the bhavcopy reference.
    # The U.S. has no free official rename feed.
    changes = SymbolChangeFeed(layout.universe_dir(Market.IN), nse_http) if market is Market.IN else None
    return assemble(app, settings, reconciled=stack.reconciled, scan=stack.scan, universe=_universe(app, stack),
                    calendars=stack.calendars, symbol_changes=changes, alerts=_production_alerts(settings),
                    source_status=stack.configured, session_date=session_date)
