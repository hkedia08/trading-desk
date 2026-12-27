"""Offline tests for zero-card demo hosting: Vercel ASGI entrypoint and static site exporter."""

from __future__ import annotations

import importlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from trading_system.ui.app import NAV
from trading_system.ui.release import release_info

ROOT = Path(__file__).resolve().parents[2]
FIXED_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
PAGE_ROUTES = [path for _, path, _, _ in NAV]
STATIC_ASSETS = ("app.css", "app.js", "favicon.svg", "theme.js", "vendor/echarts.min.js")
ATTR_URL_RE = re.compile(r"""\b(?:href|src|action)=(["'])([^"']+)\1""", re.IGNORECASE)
ABS_STATIC_RE = re.compile(r"""(?<![.\w:/])/static/""", re.IGNORECASE)


def _load_exporter() -> Any:
    spec = importlib.util.spec_from_file_location("export_static_demo", ROOT / "scripts" / "export_static_demo.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["export_static_demo"] = mod
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- Vercel ASGI entrypoint


def test_vercel_api_index_serves_all_routes_read_only_without_touching_var_paper() -> None:
    paper_dir = ROOT / "var" / "paper"
    paper_existed = paper_dir.exists()

    api_index = importlib.import_module("api.index")
    assert api_index.app is not None

    with TestClient(api_index.app, base_url="https://trading-desk-demo.vercel.app") as client:
        for route in PAGE_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200, route
            html = resp.text
            assert "page could not be built" not in html, route
            assert "Some data is unavailable or degraded" not in html, route
            assert "READ-ONLY" in html, route
            assert ("YOUR ACTUAL HOLDINGS" if route == "/" else "PAPER·DEMO") in html, route
            match = re.search(r'<script type="application/json" id="charts-data">(.*?)</script>', html, re.S)
            assert match is not None, route
            json.loads(match.group(1))

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {
            "ok": True,
            "app": "trading-system-dashboard",
            "read_only": True,
            "environment": "demo",
            "release": release_info(),
        }

        css = client.get("/static/app.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]

        echarts = client.get("/static/vendor/echarts.min.js")
        assert echarts.status_code == 200
        assert len(echarts.content) > 100_000

        for method in ("POST", "PUT", "PATCH", "DELETE"):
            resp = client.request(method, "/")
            assert resp.status_code == 405, method
            assert resp.headers.get("allow") == "GET, HEAD"

    assert paper_dir.exists() == paper_existed, "api.index must never create or modify var/paper"


def test_vercel_build_demo_app_honors_allowed_hosts_and_refuses_var_paper(tmp_path: Path) -> None:
    api_index = importlib.import_module("api.index")

    with pytest.raises(ValueError, match="var/paper"):
        api_index.build_demo_app(demo_dir=tmp_path / "var" / "paper", now=FIXED_NOW)

    pinned = api_index.build_demo_app(
        demo_dir=tmp_path / "demo-pinned",
        environ={"TS_ALLOWED_HOSTS": "trading-desk.vercel.app, preview.vercel.app"},
        now=FIXED_NOW,
        clock=lambda: FIXED_NOW,
    )
    with TestClient(pinned, base_url="https://trading-desk.vercel.app") as client:
        assert client.get("/healthz", headers={"host": "trading-desk.vercel.app"}).status_code == 200
        assert client.get("/healthz", headers={"host": "preview.vercel.app"}).status_code == 200
        assert client.get("/healthz", headers={"host": "untrusted.example"}).status_code == 400
        assert client.post("/").status_code == 405

    assert not (tmp_path / "var" / "paper").exists()


def test_vercel_deployment_manifests_are_valid_and_lean() -> None:
    cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert cfg["services"]["trading-desk-demo"]["entrypoint"] == "api/index.py"
    assert cfg["rewrites"] == [
        {"source": "/(.*)", "destination": {"type": "service", "service": "trading-desk-demo"}}
    ]
    assert (ROOT / ".vercelignore").is_file()

    reqs = (ROOT / "api" / "requirements.txt").read_text(encoding="utf-8").lower()
    for needed in ("fastapi", "jinja2", "pandas", "numpy", "pydantic", "requests", "tzdata"):
        assert needed in reqs, f"missing {needed} in api/requirements.txt"
    for heavy in ("lightgbm", "backtesting", "pytest", "mypy", "ruff"):
        assert heavy not in reqs, f"unexpected dev/research dependency {heavy} in api/requirements.txt"


# --------------------------------------------------------------------------- Static demo exporter


def test_export_static_demo_renders_all_pages_with_subpath_safe_relative_links(tmp_path: Path) -> None:
    exporter = _load_exporter()
    out_dir = tmp_path / "site"

    code = exporter.main(["--out", str(out_dir), "--snapshot-at", FIXED_NOW.isoformat()])
    assert code == 0

    assert (out_dir / ".nojekyll").is_file()
    for asset in STATIC_ASSETS:
        asset_path = out_dir / "static" / asset
        assert asset_path.is_file() and asset_path.stat().st_size > 0, f"missing static asset {asset}"

    expected_pages = {
        "/": out_dir / "index.html",
        "/paper": out_dir / "paper" / "index.html",
        "/positions": out_dir / "positions" / "index.html",
        "/orders": out_dir / "orders" / "index.html",
        "/performance": out_dir / "performance" / "index.html",
        "/risk": out_dir / "risk" / "index.html",
        "/runs": out_dir / "runs" / "index.html",
        "/research": out_dir / "research" / "index.html",
    }

    for route, page_file in expected_pages.items():
        assert page_file.is_file(), f"missing exported page for {route}: {page_file}"
        html = page_file.read_text(encoding="utf-8")
        assert "<!doctype html>" in html.lower() and "</html>" in html.lower(), route
        assert "READ-ONLY" in html, route
        assert ("YOUR ACTUAL HOLDINGS" if route == "/" else "PAPER·DEMO") in html, route
        assert 'data-static-demo="1"' in html, route
        assert "page could not be built" not in html, route
        assert "Some data is unavailable or degraded" not in html, route
        assert not ABS_STATIC_RE.search(html), f"absolute /static/ leaked in {page_file}"

        charts_match = re.search(r'<script type="application/json" id="charts-data">(.*?)</script>', html, re.S)
        assert charts_match is not None, route
        json.loads(charts_match.group(1))

        # Every href/src/action must be external or a subpath-safe relative path resolving inside out_dir.
        for _, url in ATTR_URL_RE.findall(html):
            if url.startswith(("http://", "https://", "mailto:", "#")):
                continue
            assert not url.startswith("/"), f"root-relative URL {url!r} found in {page_file}"
            target_path = url.split("?", 1)[0].split("#", 1)[0]
            resolved = (page_file.parent / target_path).resolve()
            assert resolved.is_relative_to(out_dir.resolve()), f"{url!r} escapes export root in {page_file}"
            assert resolved.is_file(), f"broken relative link {url!r} -> {resolved} in {page_file}"

    # Verify depth-specific relative prefixes explicitly
    root_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert 'href="./static/app.css"' in root_html
    assert 'src="./static/holdings-csv.js"' in root_html
    assert 'src="./static/holdings.js"' in root_html
    assert 'href="./paper/index.html"' in root_html
    assert "vendor/echarts.min.js" not in root_html and 'src="./static/app.js"' not in root_html
    # The holdings research hand-off opens the Lab through this in-bundle link, never a site-root /lab.
    assert 'href="./lab/index.html" id="holdings-lab-link"' in root_html
    assert (out_dir / "lab" / "index.html").is_file()
    holdings_js = (out_dir / "static" / "holdings.js").read_text(encoding="utf-8")
    assert 'el("lab-link")' in holdings_js and '"/lab#' not in holdings_js

    sub_html = (out_dir / "positions" / "index.html").read_text(encoding="utf-8")
    assert 'href="../static/app.css"' in sub_html
    assert 'src="../static/vendor/echarts.min.js"' in sub_html
    assert 'href="../index.html"' in sub_html
    assert 'href="../orders/index.html"' in sub_html

    assert not (tmp_path / "var" / "paper").exists()


def test_export_static_demo_refuses_var_paper(tmp_path: Path) -> None:
    exporter = _load_exporter()
    with pytest.raises(ValueError, match="var/paper"):
        exporter.export_static_demo(tmp_path / "var" / "paper", now=FIXED_NOW)
    assert exporter.main(["--out", str(tmp_path / "var" / "paper" / "sub")]) == 1


def test_shell_scripts_are_committed_executable() -> None:
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("git checkout unavailable")
    listing = subprocess.run([git, "ls-files", "-s", "--", "*.sh"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.splitlines()
    modes = {line.split("\t", 1)[1]: line.split()[0] for line in listing}
    assert {"deploy/linux/backup.sh", "deploy/systemd/install.sh", "scripts/install.sh"} <= modes.keys()
    assert {path: mode for path, mode in modes.items() if mode != "100755"} == {}
