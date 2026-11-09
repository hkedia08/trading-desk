"""Repository-wide test isolation."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True, scope="session")
def _isolated_user_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Point ``~`` (HOME / USERPROFILE) at a temp dir: defaults such as ``[backup] secondary_dir =
    "~/TradingSystemBackups"`` must never write into the real user profile during tests."""
    home = tmp_path_factory.mktemp("user-home")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("USERPROFILE", str(home))
        yield
