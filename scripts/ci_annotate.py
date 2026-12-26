#!/usr/bin/env python
"""Turn pytest results into GitHub Actions annotations (visible on the run page without downloading logs).

Usage: python scripts/ci_annotate.py [--strict] JUNIT_XML [PROGRESS_FILE]

Always emits a ::notice with the executed totals (tests, passed, skipped, failed, errors), ::error for
failed/errored tests (test id and exception type only: no messages, data or tracebacks) and ::notice for the
slowest tests. Exits 1 when the JUnit report is missing, unreadable or contains no executed tests (a job must
never look green without a populated report); the last test recorded in PROGRESS_FILE is reported as the
last test pytest started or finished, not as proof that it hung. --strict also exits 1 when any test was
skipped, failed or errored.
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

MAX_FAILURES = 30
SLOWEST = 10


def _clean(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")[:2000]


def _exception_type(message: str) -> str:
    """Only the phase and exception class name (e.g. ``teardown: AssertionError``): never messages or data."""
    message = message.strip()
    phase = ""
    match = re.match(r'failed on (setup|teardown) with "', message)
    if match:
        phase, message = f"{match.group(1)}: ", message[match.end():]
    head = message.split(":", 1)[0].split("\n", 1)[0].strip()
    return phase + (head if head.replace(".", "").replace("_", "").isalnum() and len(head) <= 80 else "failure")


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # always fatal
    strict_problems: list[str] = field(default_factory=list)  # fatal with --strict


def analyse(junit: Path, progress: Path | None) -> Report:
    report = Report()
    try:
        cases = list(ET.parse(junit).getroot().iter("testcase"))  # noqa: S314 - our own pytest JUnit output
    except (OSError, ET.ParseError):
        last = progress.read_text(encoding="utf-8").strip() if progress and progress.exists() else ""
        where = f"; last test pytest recorded: {_clean(last[:300])}" if last else ""
        report.problems.append(f"no readable JUnit report{where}")
        return report
    counts = {"skipped": 0, "failure": 0, "error": 0}
    timed: list[tuple[float, str]] = []
    for case in cases:
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        timed.append((float(case.get("time") or 0.0), name))
        for kind in counts:
            node = case.find(kind)
            if node is None:
                continue
            counts[kind] += 1
            if kind != "skipped" and counts["failure"] + counts["error"] <= MAX_FAILURES:
                report.lines.append(f"::error title=test {kind}::{_clean(name)} "
                                    f"({_exception_type(node.get('message') or '')})")
    passed = len(cases) - sum(counts.values())
    report.lines.append(f"::notice title=pytest totals::{len(cases)} tests, {passed} passed, {counts['skipped']} "
                        f"skipped, {counts['failure']} failed, {counts['error']} errors")
    for seconds, name in sorted(timed, reverse=True)[:SLOWEST]:
        report.lines.append(f"::notice title=slow test {seconds:.1f}s::{_clean(name)}")
    if passed <= 0:
        report.problems.append("JUnit report has no passed tests")
    for kind, count in counts.items():
        if count:
            report.strict_problems.append(f"{count} test(s) {kind}")
    return report


def main(argv: list[str]) -> int:
    strict = "--strict" in argv
    args = [a for a in argv if a != "--strict"]
    if not args:
        print(__doc__)
        return 2
    report = analyse(Path(args[0]), Path(args[1]) if len(args) > 1 else None)
    fatal = report.problems + (report.strict_problems if strict else [])
    for line in report.lines:
        print(line)
    for problem in fatal:
        print(f"::error title=test report check::{problem}")
    return 1 if fatal else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
