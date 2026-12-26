#!/usr/bin/env python
"""Guest demo smoke test against a running demo server (stdlib only; run inside the demo container).

Usage: python scripts/demo_smoke.py [BASE_URL]   (default http://127.0.0.1:$PORT)
Checks every dashboard page renders with valid chart data, static assets load, health reports
read-only, and write methods are refused. Exits non-zero on the first failure.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request

from trading_system.ui.app import NAV

CHARTS_RE = re.compile(r'<script type="application/json" id="charts-data">(.*?)</script>', re.S)
STATIC_ASSETS = ("app.css", "app.js", "favicon.svg", "theme.js", "vendor/echarts.min.js")


def fetch(base: str, path: str, method: str = "GET") -> tuple[int, bytes]:
    req = urllib.request.Request(base + path, method=method)  # noqa: S310 - local http(s) base URL only
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def check(base: str) -> list[str]:
    problems: list[str] = []
    status, body = fetch(base, "/healthz")
    if status != 200 or json.loads(body).get("read_only") is not True:
        problems.append(f"/healthz: status {status}, read_only must be true")
    for _, path, _, _ in NAV:
        status, body = fetch(base, path)
        html = body.decode("utf-8", "replace")
        if status != 200:
            problems.append(f"{path}: status {status}")
            continue
        if "page could not be built" in html or "Some data is unavailable or degraded" in html:
            problems.append(f"{path}: degraded page")
        if "READ-ONLY" not in html:
            problems.append(f"{path}: missing READ-ONLY marker")
        match = CHARTS_RE.search(html)
        if match is None:
            problems.append(f"{path}: missing charts-data")
        else:
            try:
                json.loads(match.group(1))
            except ValueError:
                problems.append(f"{path}: invalid charts-data JSON")
    for asset in STATIC_ASSETS:
        status, body = fetch(base, f"/static/{asset}")
        if status != 200 or not body:
            problems.append(f"/static/{asset}: status {status}")
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        status, _ = fetch(base, "/", method)
        if status != 405:
            problems.append(f"{method} /: expected 405, got {status}")
    return problems


def main(argv: list[str]) -> int:
    base = (argv[0] if argv else f"http://127.0.0.1:{os.environ.get('PORT', '8787')}").rstrip("/")
    if not base.startswith(("http://", "https://")):
        print("BASE_URL must be http(s)")
        return 2
    problems = check(base)
    for problem in problems:
        print(f"FAIL {problem}")
    print(f"demo smoke: {len(NAV)} pages, {len(STATIC_ASSETS)} assets, {'FAILED' if problems else 'ok'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
