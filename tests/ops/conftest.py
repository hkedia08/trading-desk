from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_system.core.models import Market
from trading_system.ops.components import Components
from trading_system.ops.config import Settings, load_settings
from trading_system.ops.killswitch import FileKillSwitch, Heartbeat
from trading_system.ops.notify import AlertManager, MemoryNotifier
from trading_system.ops.orchestrator import Orchestrator
from trading_system.ops.state import StateStore
from trading_system.ops.testing import (
    DEMO_UNIVERSE,
    BrokerReconciler,
    FakeDataProvider,
    FakeQualityGate,
    FakeRiskEngine,
    PaperBroker,
    StaticWeightsStrategy,
    SyntheticBenchmark,
    SyntheticPriceSource,
    TargetWeightPlanner,
)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: Any) -> None:
        self.now += timedelta(**kw)


def base_env(home: Path, **extra: str) -> dict[str, str]:
    # Ops tests are hermetic: never reach the production factory (network data) by default.
    # Maintenance jobs (backups, calendar/rate refresh with network) are off unless a test opts in.
    env = {"TS_HOME": str(home), "TS__SECRETS__USE_KEYRING": "false", "TS__LOGGING__CONSOLE": "false",
           "TS__PIPELINE__COMPONENTS_FACTORY": "", "TS__MAINTENANCE__ENABLED": "false"}
    env.update(extra)
    return env


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    logger = logging.getLogger("trading_system")
    for h in list(logger.handlers):
        if getattr(h, "_trading_system_ops", False):
            logger.removeHandler(h)
            h.close()
    logger.propagate = True


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return base_env(tmp_path)


@pytest.fixture
def settings(env: dict[str, str]) -> Settings:
    return load_settings("paper", environ=env)


@pytest.fixture
def clock() -> Clock:
    # Friday 2026-11-06 19:30 IST -> IN session 2026-11-06 is due (run 19:00 IST); the US Friday session
    # is still open (its run is Saturday 09:00 IST).
    return Clock(datetime(2026, 11, 6, 14, 0, tzinfo=UTC))


@pytest.fixture
def store(settings: Settings, clock: Clock) -> StateStore:
    return StateStore(settings.paths.state_db, clock=clock)


@pytest.fixture
def notifier() -> MemoryNotifier:
    return MemoryNotifier()


@pytest.fixture
def alerts(notifier: MemoryNotifier, store: StateStore) -> AlertManager:
    return AlertManager(notifier, environment="paper", store=store)


@pytest.fixture
def kill_switch(settings: Settings) -> FileKillSwitch:
    return FileKillSwitch.for_paths(settings.paths)


def make_components(market: Market = Market.IN, *, session: date | None = None, **overrides: Any) -> Components:
    universe = DEMO_UNIVERSE[market]
    broker = overrides.pop("broker", None) or PaperBroker(market, cash=Decimal("1000000"), price_on=session)
    c = Components(
        data_provider=FakeDataProvider(),
        quality_gate=FakeQualityGate(),
        strategies=[StaticWeightsStrategy("s1", {i: Decimal("0.3") for i in universe})],
        price_source=SyntheticPriceSource(),
        order_planner=TargetWeightPlanner(),
        risk_engine=FakeRiskEngine(),
        broker=broker,
        reconciler=BrokerReconciler(broker),
        benchmark_source=SyntheticBenchmark(["NIFTYBEES" if market is Market.IN else "SPY"]),
    )
    for k, v in overrides.items():
        setattr(c, k, v)
    return c


@pytest.fixture
def make_orchestrator(settings: Settings, store: StateStore, alerts: AlertManager, kill_switch: FileKillSwitch,
                      clock: Clock):
    def _make(factory: Any = None, **kw: Any) -> Orchestrator:
        return Orchestrator(settings, store=store, alerts=alerts, kill_switch=kill_switch,
                            components_factory=factory or (lambda s, m: make_components(m)),
                            heartbeat=Heartbeat(settings.heartbeat_file, clock=clock), clock=clock, **kw)
    return _make
