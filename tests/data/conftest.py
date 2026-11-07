"""Data-layer pytest hooks. No test touches the network unless it is marked
``network`` and ``TRADING_SYSTEM_NETWORK_TESTS=1`` is set."""

from __future__ import annotations

import os

import pytest

from data_testkit import FakeSession

NETWORK_ENV = "TRADING_SYSTEM_NETWORK_TESTS"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", f"network: live-internet smoke test; runs only when {NETWORK_ENV}=1")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get(NETWORK_ENV) == "1":
        return
    skip = pytest.mark.skip(reason=f"network test; set {NETWORK_ENV}=1 to run")
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def session() -> FakeSession:
    return FakeSession()
