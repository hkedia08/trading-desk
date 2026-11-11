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



def test_pin_compatibility_detects_ib_async_tzdata_conflict() -> None:
    pins = {"ib-async": ("ib_async", "2.1.0"), "tzdata": ("tzdata", "2026.2"), "aeventkit": ("aeventkit", "2.1.0")}
    meta = {"ib_async": ["aeventkit<3.0.0,>=2.1.0", "nest_asyncio", "tzdata<2026.0,>=2025.2"],
            "tzdata": [], "aeventkit": ["numpy; python_version < '3'"]}
    problems, unverified = lock_deps.check_pins_compatible(pins, lambda name, version: meta.get(name))
    assert len(problems) == 1 and "tzdata<2026.0,>=2025.2" in problems[0] and "tzdata==2026.2" in problems[0]
    assert unverified == []
    pins["ib-async"] = ("ib_async", "2.0.1")
    meta["ib_async"] = ["aeventkit<3.0.0,>=2.1.0", "nest_asyncio"]
    assert lock_deps.check_pins_compatible(pins, lambda name, version: meta.get(name)) == ([], [])


def test_pin_compatibility_reports_unverified_and_skips_extras_markers() -> None:
    pins = {"a": ("a", "1.0"), "b": ("b", "1.0")}
    problems, unverified = lock_deps.check_pins_compatible(
        pins, lambda name, version: ['b>=2; extra == "x"'] if name == "a" else None)
    assert problems == [] and unverified == ["b==1.0"]


def test_committed_lock_pins_are_mutually_compatible() -> None:
    problems, _ = lock_deps.check_pins_compatible(lock_deps.read_lock())
    assert problems == []
    pins = lock_deps.read_lock()
    assert pins["ib-async"][1] != "2.1.0" and pins["tzdata"][1] == "2026.2"


def test_check_installed_reports_pins_that_are_not_installed(capsys: pytest.CaptureFixture[str],
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    pins = {"pytest": ("pytest", "0.0.1"), "no-such-dist-xyz": ("no-such-dist-xyz", "1.0")}
    assert lock_deps.not_installed(pins) == ["no-such-dist-xyz==1.0"]
    monkeypatch.setattr(lock_deps, "read_lock", lambda path=None: pins)
    monkeypatch.setattr(lock_deps, "check_lock", lambda **_: [])
    assert lock_deps.main(["--check-installed"]) == 0  # informational: the exit code is unchanged
    assert "not installed (informational" in capsys.readouterr().out
