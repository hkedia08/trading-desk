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
* ``sandbox``: IN -> Zerodha Kite **dry-run** (payloads audited, never sent; needs read credentials);
  US -> Alpaca **paper** endpoint (only if credentials are present; otherwise the run is skipped with a
  clear message).
* ``live``: intentionally **not wired**. Construction raises; see the production-readiness checklist.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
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
from trading_system.risk import DefaultRiskEngine, calendar_from_provider, load_config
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

class BrokerUnavailableError(ComponentsUnavailableError):
    """The configured sandbox broker cannot be used (e.g. missing credentials): the run is skipped."""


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

    @property
    def risk_dir(self) -> Path:
        return self.root / "risk"

    @property
    def frozen_registry(self) -> Path:
        return self.root / "frozen.json"


def build_risk_engine(app: MarketAppConfig, settings: Settings, paths: MarketPaths, *, provider: Any,
                      clock: Callable[[], datetime]) -> DefaultRiskEngine:
    """Risk engine whose kill switch IS the system kill switch (``settings.paths.kill_switch_file``)."""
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
    paths.risk_dir.mkdir(parents=True, exist_ok=True)
    config = RiskConfig.model_validate(data)
    return DefaultRiskEngine(config, trading_day=calendar_from_provider(provider), clock=clock)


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
        if mode not in (TradingMode.PAPER, TradingMode.BACKTEST, TradingMode.SANDBOX):
            raise BrokerUnavailableError(f"paper broker cannot run in {mode.value}")
        return PaperBroker(paths.broker_db, market=app.market, initial_cash=app.initial_cash,
                           account_id=app.account_id, mode=mode, currency=app.currency,
                           max_participation=app.max_participation, audit=audit, clock=clock)
    from trading_system.broker.idmap import OrderIdMap

    if app.broker == "kite_dry_run":
        from trading_system.broker.kite import KiteBroker

        if not (get_secret("KITE_API_KEY") and get_secret("KITE_ACCESS_TOKEN")):
            raise BrokerUnavailableError(
                "sandbox IN uses Zerodha Kite DRY-RUN, which needs read-only credentials KITE_API_KEY and "
                "KITE_ACCESS_TOKEN (account/holdings). They are not set, so the IN sandbox run is skipped. "
                "Zerodha has no official sandbox; dry-run never sends order writes.")
        return KiteBroker(mode=TradingMode.SANDBOX, allow_live=False, id_map=OrderIdMap(paths.broker_ids),
                          audit=audit, clock=clock)
    if app.broker == "alpaca_paper":
        from trading_system.broker.alpaca import AlpacaBroker

        if not (get_secret("ALPACA_API_KEY_ID") and get_secret("ALPACA_API_SECRET_KEY")):
            raise BrokerUnavailableError(
                "sandbox US uses the Alpaca PAPER endpoint, which needs paper API keys ALPACA_API_KEY_ID and "
                "ALPACA_API_SECRET_KEY. They are not set, so the US sandbox run is skipped.")
        return AlpacaBroker(mode=TradingMode.PAPER if mode is TradingMode.PAPER else TradingMode.SANDBOX,
                            allow_live=False, id_map=OrderIdMap(paths.broker_ids), audit=audit, clock=clock)
    raise BrokerUnavailableError(f"unknown broker {app.broker!r}")


def _sleeve_strategy(name: str, market: Market, params: dict[str, Any], universe: Any,
                     holdings: Callable[[], set[str]]) -> Any:
    from trading_system.strategies import build_strategy

    deps: dict[str, Any] = {"holdings_provider": holdings}
    if name in ("in_momentum", "us_core_satellite"):
        deps["universe_provider"] = universe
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
    from trading_system.strategies import SleeveAllocator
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

    sleeves: list[tuple[Any, Decimal]] = []
    for sleeve in app.sleeves:
        sleeves.append((_sleeve_strategy(sleeve.strategy, market, dict(sleeve.params), universe, held),
                        sleeve.allocation))
    allocator = SleeveAllocator(app.strategy_id, sleeves)
    required_symbols: set[str] = {app.benchmark}
    for strategy, _ in sleeves:
        required_symbols |= required_symbols_of(strategy)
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
    risk = build_risk_engine(app, settings, paths, provider=gated, clock=clock)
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

    components = Components(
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
    return components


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
    stack = build_data_stack(settings.paths.state_dir / "market_data.sqlite")
    # Official NSE symbol changes, refreshed at most daily (cached with provenance; a failed refresh
    # keeps the cached copy). Own HTTP client: a refusal there must not block the bhavcopy reference.
    # The U.S. has no free official rename feed.
    from trading_system.data.providers.nse import nse_http

    changes = (SymbolChangeFeed(settings.paths.state_dir / "universe" / Market.IN.value, nse_http)
               if market is Market.IN else None)
    return assemble(app, settings, reconciled=stack.reconciled, scan=stack.scan, universe=_universe(app, stack),
                    calendars=stack.calendars, symbol_changes=changes, alerts=_production_alerts(settings),
                    source_status=stack.configured)
