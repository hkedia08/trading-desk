#!/usr/bin/env python
"""Export a self-contained static HTML + JS/CSS synthetic demo site for Trading Desk.

Seeds an isolated, deterministic offline synthetic demo into a temporary directory
(never touching ``var/paper``), renders all 7 dashboard pages via Starlette's
``TestClient``, rewrites internal links and ``/static/...`` asset paths to
subpath-safe relative paths, and copies ``trading_system/ui/static/`` (including
vendored Apache ECharts).

The exported folder works identically on:
* root domains (Cloudflare Pages, Netlify, ``python -m http.server``),
* subpath URLs (GitHub Pages ``https://<user>.github.io/<repo>/``), and
* local ``file://`` previews.

Usage::

    python scripts/export_static_demo.py --out dist/demo
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_ATTR_URL_RE = re.compile(r"""(\b(?:href|src|action)=)(["'])(/[^"'<>]*)\2""", re.IGNORECASE)
_ABS_STATIC_RE = re.compile(r"""(?<![.\w:/])/static/""", re.IGNORECASE)
_BODY_TAG_RE = re.compile(r"<body\b([^>]*)>", re.IGNORECASE)
_DATA_REFRESH_RE = re.compile(r"""\bdata-refresh=(["'])[^"']*\1""", re.IGNORECASE)
_STATIC_DIR = REPO_ROOT / "trading_system" / "ui" / "static"


@dataclass(frozen=True)
class ExportResult:
    """Summary of an exported static demo directory."""

    out_dir: Path
    pages: tuple[Path, ...]
    static_files: tuple[Path, ...]
    snapshot_at: datetime


def _assert_safe_out_dir(out_dir: Path) -> Path:
    resolved = out_dir.resolve()
    parts = [p.lower() for p in resolved.parts]
    for idx in range(len(parts) - 1):
        if parts[idx] == "var" and parts[idx + 1] == "paper":
            raise ValueError(
                f"Refusing to export static demo into production var/paper directory ({resolved}); "
                "choose a dedicated output folder (e.g. dist/demo)."
            )
    return resolved


def _split_url(url: str) -> tuple[str, str]:
    """Split a root-relative URL into ``(path, suffix)`` at the first ``?`` or ``#``."""
    for idx, ch in enumerate(url):
        if ch in ("?", "#"):
            return url[:idx], url[idx:]
    return url, ""


PUBLIC_EXTRA_ROUTES = ("/pricing", "/privacy", "/terms")


def _route_map(nav: list[tuple[str, str, str, str]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for _, route_path, _, _ in nav:
        if route_path == "/":
            mapping["/"] = "index.html"
        else:
            slug = route_path.strip("/")
            mapping[f"/{slug}"] = f"{slug}/index.html"
    for route_path in PUBLIC_EXTRA_ROUTES:
        slug = route_path.strip("/")
        mapping[f"/{slug}"] = f"{slug}/index.html"
    return mapping


def rewrite_html_for_static(html: str, *, route_path: str, route_map: dict[str, str]) -> str:
    """Rewrite root-relative links/assets to relative paths and mark body as static snapshot."""
    target_rel = route_map[route_path]
    depth = target_rel.count("/")
    prefix = "./" if depth == 0 else "../" * depth

    def _replace_attr(match: re.Match[str]) -> str:
        attr_eq, quote, url = match.group(1), match.group(2), match.group(3)
        if url.startswith("//"):
            return match.group(0)
        path, suffix = _split_url(url)
        if path.startswith("/static/"):
            rewritten = f"{prefix}{path.lstrip('/')}{suffix}"
            return f"{attr_eq}{quote}{rewritten}{quote}"
        normalized = "/" if path == "/" else path.rstrip("/")
        if normalized in route_map:
            rewritten = f"{prefix}{route_map[normalized]}{suffix}"
            return f"{attr_eq}{quote}{rewritten}{quote}"
        raise ValueError(f"Unmapped root-relative URL {url!r} found while exporting {route_path!r}")

    rewritten_html = _ATTR_URL_RE.sub(_replace_attr, html)

    def _mark_body(match: re.Match[str]) -> str:
        attrs = _DATA_REFRESH_RE.sub('data-refresh="0"', match.group(1))
        if "data-static-demo=" not in attrs.lower():
            attrs = f'{attrs} data-static-demo="1"'
        return f"<body{attrs}>"

    rewritten_html = _BODY_TAG_RE.sub(_mark_body, rewritten_html, count=1)

    if _ABS_STATIC_RE.search(rewritten_html):
        raise ValueError(f"Unrewritten absolute /static/ reference remains in exported {route_path!r}")
    return rewritten_html


def export_static_demo(
    out_dir: Path,
    *,
    now: datetime | None = None,
    clean: bool = False,
) -> ExportResult:
    """Render the synthetic demo and write a subpath-safe static site to ``out_dir``."""
    from fastapi.testclient import TestClient

    from trading_system.ops.config import load_settings
    from trading_system.ui.app import NAV, create_app
    from trading_system.ui.config import UiConfig
    from trading_system.ui.demo_seed import seed_demo_state

    target_out = _assert_safe_out_dir(out_dir)
    if clean and target_out.exists():
        shutil.rmtree(target_out)
    target_out.mkdir(parents=True, exist_ok=True)

    routes = _route_map(NAV)
    written_pages: list[Path] = []

    with tempfile.TemporaryDirectory(prefix="trading-desk-static-") as tmp:
        tmp_root = Path(tmp)
        demo = seed_demo_state(tmp_root / "demo", now=now)
        settings = load_settings("paper", environ={"TS_HOME": str(demo.home)}, validate_secrets=False)
        cfg = UiConfig(
            environment="demo",
            mode="PAPER",
            state_dir=demo.state_dir,
            report_dir=demo.report_dir,
            research_dir=demo.research_dir,
            markets=tuple(m.value for m in settings.markets),
            benchmarks=dict(settings.benchmarks),
            heartbeat_file=demo.state_dir / "heartbeat.json",
            heartbeat_stale_after=settings.heartbeat_stale_after,
            refresh_seconds=60,
            settings=settings,
            state_label="synthetic demo",
            research_label="synthetic demo",
            snapshot_at=demo.snapshot_at,
        )
        app = create_app(cfg, clock=lambda: demo.snapshot_at, warm=False)

        with TestClient(app, base_url="http://127.0.0.1") as client:
            for route_path in [p for _, p, _, _ in NAV] + list(PUBLIC_EXTRA_ROUTES):
                resp = client.get(route_path)
                if resp.status_code != 200:
                    raise RuntimeError(f"GET {route_path} failed with HTTP {resp.status_code}")
                html = resp.text
                if "page could not be built" in html or "Some data is unavailable or degraded" in html:
                    raise RuntimeError(f"Page {route_path} rendered with an error or degraded banner")
                if str(tmp_root) in html:
                    raise RuntimeError(f"Temporary host path leaked into exported {route_path}")
                static_html = rewrite_html_for_static(html, route_path=route_path, route_map=routes)
                dest = target_out / routes[route_path]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(static_html, encoding="utf-8", newline="\n")
                written_pages.append(dest)

        snapshot_at = demo.snapshot_at

    dest_static = target_out / "static"
    if dest_static.exists():
        shutil.rmtree(dest_static)
    shutil.copytree(_STATIC_DIR, dest_static, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    (target_out / ".nojekyll").write_text("", encoding="utf-8")

    static_files = tuple(sorted(p for p in dest_static.rglob("*") if p.is_file()))
    return ExportResult(
        out_dir=target_out,
        pages=tuple(written_pages),
        static_files=static_files,
        snapshot_at=snapshot_at,
    )


def _parse_iso_datetime(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="destination directory for the static demo site")
    parser.add_argument("--clean", action="store_true", help="remove existing contents of --out before exporting")
    parser.add_argument(
        "--snapshot-at",
        type=_parse_iso_datetime,
        default=None,
        help="optional ISO-8601 UTC timestamp for deterministic exports (defaults to current UTC time)",
    )
    args = parser.parse_args(argv)
    try:
        result = export_static_demo(args.out, now=args.snapshot_at, clean=args.clean)
    except (ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Exported {len(result.pages)} pages and {len(result.static_files)} static asset(s) "
        f"to {result.out_dir} (snapshot {result.snapshot_at.isoformat()})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
