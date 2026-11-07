#!/usr/bin/env python
"""Local CI: ruff + mypy + pytest (same gates as .github/workflows/ci.yml).

Usage: python scripts/ci.py [--fix] [--no-tests] [--cov]
Exit code is non-zero if any gate fails. Runs every gate even after a failure.
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINT_PATHS = ["trading_system", "tests", "scripts", "deploy"]


def run(name: str, cmd: list[str]) -> bool:
    print(f"\n=== {name}: {' '.join(cmd)}", flush=True)
    start = time.monotonic()
    ok = subprocess.run(cmd, cwd=ROOT, check=False).returncode == 0
    print(f"=== {name}: {'PASS' if ok else 'FAIL'} ({time.monotonic() - start:.1f}s)", flush=True)
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fix", action="store_true", help="let ruff apply safe fixes")
    ap.add_argument("--no-tests", action="store_true")
    ap.add_argument("--cov", action="store_true", help="collect coverage (needs pytest-cov)")
    args = ap.parse_args()
    py = sys.executable
    paths = [p for p in LINT_PATHS if (ROOT / p).exists()]
    results = {
        "ruff": run("ruff", [py, "-m", "ruff", "check", *paths, *(["--fix"] if args.fix else [])]),
        "mypy": run("mypy", [py, "-m", "mypy"]),
    }
    if not args.no_tests:
        cmd = [py, "-m", "pytest", "-q"]
        if args.cov:
            cmd += ["--cov=trading_system", "--cov-report=term-missing:skip-covered"]
        results["pytest"] = run("pytest", cmd)
        research = sorted(p.name for p in (ROOT / "honest-test").glob("test_*.py"))
        if research and importlib.util.find_spec("backtesting") is not None:
            results["research"] = run("research tests", [py, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                                         "--rootdir", "honest-test",
                                                         *[f"honest-test/{n}" for n in research]])
        elif research:
            print("\n=== research tests: SKIPPED (pip install backtesting to run honest-test/test_*.py)")
    print("\nSummary: " + ", ".join(f"{k}={'ok' if v else 'FAILED'}" for k, v in results.items()))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
