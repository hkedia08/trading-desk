"""scripts/lock_deps.py: the committed lock pins every pyproject dependency within its range."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lock_deps", ROOT / "scripts" / "lock_deps.py")
assert spec is not None and spec.loader is not None
lock_deps = importlib.util.module_from_spec(spec)
sys.modules["lock_deps"] = lock_deps
spec.loader.exec_module(lock_deps)


def test_committed_lock_covers_pyproject() -> None:
    assert lock_deps.check_lock() == []
    pins = lock_deps.read_lock()
    assert {"pandas", "numpy", "pydantic", "requests", "tzdata", "pytest", "ruff", "mypy", "backtesting",
            "fastapi", "uvicorn", "jinja2", "httpx"} <= set(pins)
    assert "ultralytics" not in pins and "trading-system" not in pins  # unrelated / self never pinned


def _pyproject(tmp_path: Path, deps: str) -> Path:
    p = tmp_path / "pyproject.toml"
    p.write_text(f"[project]\nname='x'\ndependencies = [{deps}]\n[project.optional-dependencies]\n"
                 "yaml=[]\nkeyring=[]\ndev=[]\nresearch=[]\nui=[]\nibkr=[]\n", encoding="utf-8")
    return p


def test_check_reports_unpinned_and_out_of_range(tmp_path: Path) -> None:
    lock = tmp_path / "requirements.lock"
    lock.write_text("# header\npandas==3.0.3\nnumpy==1.20.0\n", encoding="utf-8")
    problems = lock_deps.check_lock(lock, _pyproject(tmp_path, "'pandas>=2.2', 'numpy>=1.26', 'requests>=2'"))
    assert any("numpy==1.20.0" in p and "violates" in p for p in problems)
    assert any(p.startswith("requests: in pyproject.toml but not pinned") for p in problems)
    assert not any(p.startswith("pandas") for p in problems)


@pytest.mark.parametrize("line", ["pandas>=2", "pandas", "-e .", "pandas==3.0.3\npandas==3.0.3"])
def test_lock_must_contain_exact_unique_pins(tmp_path: Path, line: str) -> None:
    lock = tmp_path / "requirements.lock"
    lock.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        lock_deps.read_lock(lock)


def test_missing_lock_is_a_problem(tmp_path: Path) -> None:
    assert lock_deps.check_lock(tmp_path / "nope.lock") == ["nope.lock missing; run scripts/lock_deps.py"]
