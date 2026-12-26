#!/usr/bin/env python
"""Turn pytest results into GitHub Actions annotations (visible on the run page without downloading logs).

Usage: python scripts/ci_annotate.py JUNIT_XML [PROGRESS_FILE]
Emits ::error for failed/errored tests (test id and exception type only: no messages, data or tracebacks),
::error for a test that was still running when pytest died (hang/timeout), and ::notice for the slowest tests.
Always exits 0; it only reports.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_FAILURES = 30
SLOWEST = 10


def _clean(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")[:2000]


def _exception_type(message: str) -> str:
    """Only the exception class name (e.g. ``AssertionError``): never messages, data or tracebacks."""
    head = message.strip().split(":", 1)[0].split("\n", 1)[0].strip()
    return head if head.replace(".", "").replace("_", "").isalnum() and len(head) <= 80 else "failure"


def annotate(junit: Path, progress: Path | None) -> list[str]:
    lines: list[str] = []
    if not junit.exists():
        running = progress.read_text(encoding="utf-8").strip() if progress and progress.exists() else ""
        where = f" while running {_clean(running[:300])}" if running else ""
        lines.append(f"::error title=pytest did not finish::no JUnit report was written{where}")
        return lines
    cases = ET.parse(junit).getroot().iter("testcase")  # noqa: S314 - our own pytest JUnit output
    timed: list[tuple[float, str]] = []
    failures = 0
    for case in cases:
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        timed.append((float(case.get("time") or 0.0), name))
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is not None and failures < MAX_FAILURES:
                failures += 1
                lines.append(f"::error title=test {kind}::{_clean(name)} ({_exception_type(node.get('message') or '')})")
    for seconds, name in sorted(timed, reverse=True)[:SLOWEST]:
        lines.append(f"::notice title=slow test {seconds:.1f}s::{_clean(name)}")
    return lines


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 0
    progress = Path(argv[1]) if len(argv) > 1 else None
    for line in annotate(Path(argv[0]), progress):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
