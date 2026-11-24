"""Offline end-to-end harness: real ops orchestrator + real app wiring (strategies, OMS, risk engine,
paper broker, reconciliation, reports) over deterministic synthetic market data. No network."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trading_system.app.config import load_app_config
from trading_system.app.factory import MarketPaths, assemble
from trading_system.core.models import Market
from trading_system.ops.components import Components
from trading_system.ops.config import Settings, load_settings
from trading_system.ops.killswitch import FileKillSwitch, Heartbeat
from trading_system.ops.notify import AlertManager, MemoryNotifier
from trading_system.ops.orchestrator import Orchestrator, RunOutcome
from trading_system.ops.state import StateStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "strategies"))
import strategy_fixtures as sf

RUN_TIME = {Market.IN: (ZoneInfo("Asia/Kolkata"), time(16, 30)),
            Market.US: (ZoneInfo("America/New_York"), time(16, 45))}

_FIXTURES: dict[Market, sf.Fixture] = {}


def fixture(market: Market) -> sf.Fixture:
    """Shared synthetic market (smaller universes than the parity tests to keep E2E fast)."""
    if market not in _FIXTURES:
        _FIXTURES[market] = sf.india_fixture(stocks=80) if market is Market.IN else sf.us_fixture(stocks=120)
    return _FIXTURES[market]


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def env_for(home: Path, **extra: str) -> dict[str, str]:
    return {"TS_HOME": str(home), "TS__SECRETS__USE_KEYRING": "false", "TS__LOGGING__CONSOLE": "false",
            "TS__NOTIFICATIONS__CHANNELS": "file", **extra}


@dataclass
class Harness:
    home: Path
    market: Market
    failures: dict[str, Exception] = field(default_factory=dict)
    crash_after_submits: int | None = None
    notifier: MemoryNotifier = field(default_factory=MemoryNotifier)
    last_components: Components | None = None
    app_overlay: Path | None = None  # user app-config TOML merged over the packaged paper.toml

    def __post_init__(self) -> None:
        self.settings: Settings = load_settings("paper", environ=env_for(self.home))
        self.clock = Clock(datetime(2026, 1, 1, tzinfo=UTC))
        self.fx = fixture(self.market)
        self.store = StateStore(self.settings.paths.state_db, clock=self.clock)
        self.alerts = AlertManager(self.notifier, environment="paper", store=self.store)
        self.kill_switch = FileKillSwitch.for_paths(self.settings.paths, clock=self.clock)

    # ------------------------------------------------------------------ wiring
    def factory(self, settings: Settings, market: Market, session_date: date | None = None) -> Components:
        app = load_app_config("paper", market, user_file=self.app_overlay)
        provider = self.fx.provider(self.failures)
        components = assemble(app, settings, reconciled=self.wrap_provider(provider), scan=None,
                              universe=self.universe(), clock=self.clock, symbol_changes=self.symbol_changes,
                              alerts=self.alerts, session_date=session_date)
        if self.crash_after_submits is not None:
            components.broker.submit = _crashing(components.broker.submit, self.crash_after_submits)  # type: ignore[union-attr,method-assign]
        self.last_components = components
        return components

    # Hooks for scenario tests (corporate actions, renames, delistings); identity by default.
    symbol_changes: Any = None

    def wrap_provider(self, provider: Any) -> Any:
        return provider

    def universe(self) -> Any:
        return self.fx.universe()

    def orchestrator(self) -> Orchestrator:
        return Orchestrator(self.settings, store=self.store, alerts=self.alerts, kill_switch=self.kill_switch,
                            components_factory=self.factory,
                            heartbeat=Heartbeat(self.settings.heartbeat_file, clock=self.clock), clock=self.clock)

    def at_run_time(self, session: date, *, minutes_late: int = 0) -> None:
        tz, t = RUN_TIME[self.market]
        local = datetime.combine(session, t, tz)
        self.clock.now = local.astimezone(UTC) + _minutes(minutes_late)

    def run(self, session: date, *, force: bool = False, minutes_late: int = 0) -> RunOutcome:
        self.at_run_time(session, minutes_late=minutes_late)
        return self.orchestrator().run_daily(self.market, session_date=session, force=force)

    # ------------------------------------------------------------------ inspection (fresh read-only handles)
    @property
    def paths(self) -> MarketPaths:
        return MarketPaths.for_settings(self.settings, self.market)

    def broker(self) -> Any:
        from trading_system.broker.paper import PaperBroker

        app = load_app_config("paper", self.market, user_file=self.app_overlay)
        return PaperBroker(self.paths.broker_db, market=self.market, initial_cash=app.initial_cash,
                           account_id=app.account_id, clock=self.clock)

    def oms_store(self) -> Any:
        from trading_system.oms import OmsStore

        return OmsStore(self.paths.oms_db, clock=self.clock)

    def sessions_after(self, d: date, n: int = 1) -> list[date]:
        later = [s for s in self.fx.sessions if s > d]
        return later[:n]

    def statement(self, session: date) -> dict[str, Any]:
        directory = self.settings.paths.report_dir / "statements" / self.market.value
        matches = sorted(directory.glob(f"*{session.isoformat()}*.json"))
        assert matches, f"no EOD statement for {session} in {directory}: {list(directory.glob('*'))}"
        return dict(json.loads(matches[-1].read_text(encoding="utf-8")))


class Crash(BaseException):
    """Simulated hard process death (not an Exception: nothing in the pipeline may swallow it)."""


def _crashing(submit: Any, after: int) -> Any:
    calls = {"n": 0}

    def wrapped(order: Any) -> str:
        result = submit(order)  # the broker DID accept the order ...
        calls["n"] += 1
        if calls["n"] >= after:
            raise Crash(f"process died after broker accepted order #{calls['n']}")  # ... but we never saw it
        return str(result)

    return wrapped


def _minutes(n: int) -> Any:
    from datetime import timedelta

    return timedelta(minutes=n)


def mid_month_session(market: Market, year: int = 2026, month: int = 3, day: int = 10) -> date:
    target = date(year, month, day)
    return min(s for s in fixture(market).sessions if s >= target)


def month_end_session(market: Market, year: int = 2026, month: int = 3) -> date:
    return max(s for s in fixture(market).sessions if s.year == year and s.month == month)


def weights(broker: Any, closes: dict[str, Decimal] | None = None) -> dict[str, Decimal]:
    account = broker.get_account()
    marks = broker.marks()
    out = {}
    for p in account.positions:
        price = (closes or {}).get(p.instrument.symbol) or marks.get(p.instrument.symbol, p.avg_cost)
        out[p.instrument.symbol] = Decimal(p.quantity) * price / account.equity
    return out
