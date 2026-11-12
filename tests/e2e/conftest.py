"""End-to-end tests run whole paper sessions and dominate the suite's wall time; they are marked ``slow``.

``scripts/ci.py`` runs everything; for a fast inner loop use ``python -m pytest -m "not slow"``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if _HERE in item.path.resolve().parents:
            item.add_marker(pytest.mark.slow)
