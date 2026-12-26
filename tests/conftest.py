"""Repository-wide test isolation."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int | None, str]) -> None:
    """CI only: record the running test so a hang that kills the job can still be attributed."""
    progress = os.environ.get("TS_CI_PROGRESS_FILE")
    if progress:
        Path(progress).write_text(nodeid, encoding="utf-8")


@pytest.fixture(autouse=True, scope="session")
def _isolated_user_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Point ``~`` (HOME / USERPROFILE) at a temp dir: defaults such as ``[backup] secondary_dir =
    "~/TradingSystemBackups"`` must never write into the real user profile during tests."""
    home = tmp_path_factory.mktemp("user-home")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("USERPROFILE", str(home))
        yield
