"""Dependency-free Node coverage of the same CSV/math module used by the browser."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_holdings_csv_and_exact_decimal_math() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the pure browser CSV module tests")
    script = Path(__file__).with_name("holdings-csv.test.cjs")
    result = subprocess.run([node, "--test", str(script)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
