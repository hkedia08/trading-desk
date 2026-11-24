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

import contextlib
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.broker.audit import AuditLog
from trading_system.broker.paper import PaperBroker
from trading_system.core.models import Instrument, Market, OrderStatus, Side, TradingMode
from trading_system.oms import OmsStore, OrderManager
from trading_system.oms.statement import plan_date_of
from trading_system.ops.components import Components
from trading_system.ops.config import Settings
from trading_system.risk import DefaultRiskEngine, calendar_from_provider, load_config, session_hours_from_calendars
from trading_system.risk.config import RiskConfig

from .completion import FractionalCompletion, latest_plan_skips
from .config import MarketAppConfig, SleeveConfig, load_app_config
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
    def risk_dir(self) -> Path:
        return self.root / "risk"

    @property
    def frozen_registry(self) -> Path:
        return self.root / "frozen.json"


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
STOCK_STRATEGIES = frozenset({"in_momentum", "in_momentum_v1", "in_low_vol", "us_core_satellite"})
# Lineage for incumbent continuity when a sleeve is upgraded at a scheduled changeover.
SLEEVE_PREDECESSORS: dict[str, str] = {"in_momentum_v1": "in_momentum"}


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


def latest_sleeve_targets(state_db: Path, market: Market, mode: str,
                          before: date | None = None) -> tuple[date, dict[str, set[str]]] | None:
    """Most recent succeeded, non-dry-run daily run's per-sleeve target symbols (for incumbent isolation)."""
    if not Path(state_db).exists():
        return None
    from trading_system.ops.state import StateStore

    try:
        runs = StateStore(state_db, read_only=True).succeeded_runs(
            "daily", market.value, mode, before=before)
    except Exception as exc:
        log.warning("sleeve incumbents: run history unavailable (%s); falling back to account holdings", exc)
        return None
    for run in runs:
        if not run.session_date or run.summary.get("dry_run"):
            continue
        session = date.fromisoformat(run.session_date)
        if before is not None and session >= before:
            continue
        raw = run.summary.get("sleeve_targets")
        if isinstance(raw, Mapping) and raw:
            parsed = {str(k): {str(s) for s in v} for k, v in raw.items()
                      if isinstance(v, list | tuple | set)}
            if parsed:
                return session, parsed
    return None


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
    from trading_system.data.symbol_changes import ListingStore, rename_chain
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

    prior_cache: dict[str, tuple[date, dict[str, set[str]]] | None] = {}

    def prior_targets() -> tuple[date, dict[str, set[str]]] | None:
        if "value" not in prior_cache:
            prior_cache["value"] = latest_sleeve_targets(
                settings.paths.state_db, market, broker.mode.value, session_date)
        return prior_cache["value"]

    def _is_new_stock_sleeve_at_changeover(sleeve_cfg: SleeveConfig) -> bool:
        if sleeve_cfg.strategy not in STOCK_STRATEGIES or sleeve_cfg.effective_from is None:
            return False
        if sleeve_cfg.strategy in SLEEVE_PREDECESSORS:
            return False
        if session_date is not None and session_date > sleeve_cfg.effective_from:
            return False
        return any(
            other.strategy in STOCK_STRATEGIES
            and (other.effective_from is None or other.effective_from < sleeve_cfg.effective_from)
            for other in app.sleeves
        )

    def sleeve_held(sleeve_cfg: SleeveConfig) -> Callable[[], set[str]]:
        # Isolate per-sleeve incumbents using the latest persisted sleeve target breakdown intersected with
        # live broker positions so multiple stock sleeves (e.g. in_low_vol + in_momentum_v1) never distort
        # each other's rank-60 buffer. Falls back cleanly when no prior sleeve breakdown exists yet.
        name = sleeve_cfg.strategy
        predecessor = SLEEVE_PREDECESSORS.get(name)
        new_at_changeover = _is_new_stock_sleeve_at_changeover(sleeve_cfg)

        def resolve() -> set[str]:
            account_held = held()
            if not account_held:
                return set()
            prior = prior_targets()
            if prior is None:
                return set() if new_at_changeover else account_held
            prior_date, by_sleeve = prior
            symbols = by_sleeve.get(name)
            if symbols is None and predecessor is not None:
                symbols = by_sleeve.get(predecessor)
            if symbols is None:
                return set()
            matched = set(symbols) & account_held
            unmatched = set(symbols) - matched
            if unmatched and "guard" in guard_ref:
                changes = guard_ref["guard"].changes()
                if changes:
                    upto = session_date or clock().date()
                    for old in unmatched:
                        chain = rename_chain(changes, old, after=prior_date, upto=upto)
                        if chain and chain[-1].new in account_held:
                            matched.add(chain[-1].new)
            return matched

        return resolve

    sleeves: list[Sleeve] = []
    for sleeve in app.sleeves:
        sleeves.append(Sleeve(
            _sleeve_strategy(sleeve.strategy, market, dict(sleeve.params), universe, sleeve_held(sleeve)),
            sleeve.allocation, sleeve.effective_from, sleeve.effective_until))
    allocator = SleeveAllocator(app.strategy_id, sleeves)
    # When a session date is known, only active sleeves' instruments (plus the benchmark) are core-required;
    # retired sleeves' holdings remain in required() via broker positions until sold and settled.
    active_for_required = allocator.active_sleeves(session_date) if session_date is not None else sleeves
    required_symbols: set[str] = {app.benchmark}
    for scheduled in active_for_required:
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
                    source_status=stack.configured, session_date=session_date)
