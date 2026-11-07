"""Session-scoped synthetic fixtures for strategy parity tests (deterministic; no network)."""

from __future__ import annotations

from datetime import date

import pytest
from strategy_fixtures import Fixture, india_fixture, research, us_fixture


@pytest.fixture(scope="session")
def honest() -> object:
    return research()


@pytest.fixture(scope="session")
def india() -> Fixture:
    return india_fixture()


@pytest.fixture(scope="session")
def us() -> Fixture:
    return us_fixture()


@pytest.fixture(scope="session")
def india_high_hurdle() -> Fixture:
    return india_fixture(stocks=60, defensive_drift=0.6)


@pytest.fixture(scope="session")
def india_illiquid_defensive() -> Fixture:
    return india_fixture(stocks=60, defensive_value=1e5)


@pytest.fixture(scope="session")
def us_high_hurdle() -> Fixture:
    return us_fixture(stocks=80, defensive_drift=0.6)


@pytest.fixture(scope="session")
def us_short_defensive() -> Fixture:
    return us_fixture(stocks=80, defensive_start=date(2026, 1, 5))
