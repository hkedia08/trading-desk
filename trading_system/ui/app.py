"""FastAPI application: GET-only HTML pages + JSON API over read-only data sources."""

from __future__ import annotations

import dataclasses
import json
import logging
import threading
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.templating import Jinja2Templates

from . import fmt
from .cache import SnapshotCache
from .pages import Pages
from .production import Production, UiConfig
from .readonly import Issues
from .research import Research

log = logging.getLogger("trading_system.ui")
HERE = Path(__file__).parent
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
SAFE_METHODS = frozenset({"GET", "HEAD"})
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
       "form-action 'self'")

# Built page view models are reused until one of their input files changes, and at most this long (so that
# time-relative values such as "today" and data staleness stay current).
PAGE_TTL_S = 45.0
RESEARCH_TTL_S = 900.0

# (key, path, title, keyboard shortcut)
NAV = [
    ("overview", "/", "Desk", "1"),
    ("positions", "/positions", "Positions", "2"),
    ("orders", "/orders", "Orders & Trades", "3"),
    ("performance", "/performance", "Performance", "4"),
    ("risk", "/risk", "Risk & Data", "5"),
    ("runs", "/runs", "Runs & Alerts", "6"),
    ("research", "/research", "Research", "7"),
]
ORDER_FILTERS = ("market", "strategy", "status", "side", "date_from", "date_to", "q")
# Query parameters each page reads; the page cache is keyed on these only (others are ignored).
PAGE_PARAMS = {"orders": ORDER_FILTERS, "runs": ("run", "severity")}


def _default(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, datetime | date):
        return obj.isoformat()
    if isinstance(obj, set | frozenset | tuple):
        return list(obj)
    return str(obj)


def to_json(obj: Any) -> str:
    return json.dumps(obj, default=_default, allow_nan=False, separators=(",", ":"))


def _tojson_html(obj: Any) -> str:
    """JSON safe to embed in a <script type="application/json"> element."""
    from markupsafe import Markup

    text = to_json(_finite(obj)).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return Markup(text)  # noqa: S704 - escaped above, never executed (application/json)


def _finite(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_finite(v) for v in obj]
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _finite(dataclasses.asdict(obj))
    return obj


def _pretty(obj: Any, indent: int | None = 2) -> str:
    """Readable JSON (or the plain string) for display; autoescaped by Jinja."""
    if obj is None or obj == "":
        return ""
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, default=_default, indent=indent or None, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(obj)


def build_templates() -> Jinja2Templates:
    env = Environment(loader=FileSystemLoader(str(HERE / "templates")),
                      autoescape=select_autoescape(["html", "xml"], default=True),
                      trim_blocks=True, lstrip_blocks=True)
    env.filters.update(fmt.FILTERS)
    env.filters["tojson_safe"] = _tojson_html
    env.filters["pretty"] = _pretty
    env.filters["dayiso"] = fmt.fmt_day_iso
    env.globals["NAV"] = NAV
    return Jinja2Templates(env=env)


def create_app(cfg: UiConfig, *, clock: Callable[[], datetime] | None = None,
               allowed_hosts: list[str] | None = None, warm: bool = False) -> FastAPI:
    """``warm``: load the exchange calendar and pre-build the slow pages in a background thread at startup."""
    prod = Production(cfg, clock=clock)
    pages = Pages(prod, Research(cfg.research_dir))
    page_cache = SnapshotCache()
    templates = build_templates()
    app = FastAPI(title="Trading system dashboard (read-only)", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.cfg = cfg
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or ALLOWED_HOSTS)

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.method not in SAFE_METHODS:
            return JSONResponse({"error": "read-only dashboard: only GET is allowed"}, status_code=405,
                                headers={"Allow": "GET, HEAD"})
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    builders: dict[str, Callable[[Request, Issues], dict[str, Any]]] = {
        "overview": lambda req, iss: pages.overview(iss),
        "positions": lambda req, iss: pages.positions(iss),
        "orders": lambda req, iss: pages.orders(iss, {k: req.query_params.get(k, "").strip()
                                                      for k in ORDER_FILTERS}),
        "performance": lambda req, iss: pages.performance(iss),
        "risk": lambda req, iss: pages.risk(iss),
        "runs": lambda req, iss: pages.runs(iss, req.query_params.get("run"),
                                            req.query_params.get("severity", "").upper() or None),
        "research": lambda req, iss: pages.research_page(iss),
    }

    def cached(key: str, request: Request | None, params: tuple[Any, ...], issues: Issues | None) -> dict[str, Any]:
        def compute(iss: Issues) -> dict[str, Any]:
            out = builders[key](request, iss)  # type: ignore[arg-type]  # warm-up pages ignore the request
            out["charts_json"] = _tojson_html(out.get("charts") or {})
            return out

        return page_cache.get((key, params), pages.fingerprint(key), compute, issues,
                              RESEARCH_TTL_S if key == "research" else PAGE_TTL_S)

    def build(key: str, request: Request) -> tuple[dict[str, Any], Issues]:
        issues = Issues()
        t0 = time.perf_counter()
        try:
            params = tuple(request.query_params.get(k, "").strip() for k in PAGE_PARAMS.get(key, ()))
            ctx = dict(cached(key, request, params, issues))
        except Exception as exc:  # never 500 on bad data; show what failed
            log.exception("page %s failed", key)
            issues.add(key, f"page could not be built: {exc.__class__.__name__}: {exc}", "error")
            ctx = {"page_error": traceback.format_exc(limit=3)}
        t1 = time.perf_counter()
        try:
            chrome = pages.chrome(issues)
        except Exception as exc:
            issues.add("status", f"status unavailable: {exc}", "error")
            chrome = {"kill_switch": {"active": None, "state": "unknown"}, "health": {"ok": False, "message": "?"},
                      "next_runs": {}, "sessions": {}, "environment": cfg.environment, "mode": cfg.mode,
                      "markets": list(cfg.markets), "refresh_seconds": cfg.refresh_seconds, "now": None}
        ctx["chrome"] = chrome
        ctx["chrome_json"] = _tojson_html({k: chrome.get(k) for k in ("next_runs", "sessions", "now", "markets")})
        ctx["_timing"] = f"page;dur={(t1 - t0) * 1000:.1f}, chrome;dur={(time.perf_counter() - t1) * 1000:.1f}"
        return ctx, issues

    def page(key: str) -> Callable[[Request], Response]:
        def handler(request: Request) -> Response:
            t0 = time.perf_counter()
            ctx, issues = build(key, request)
            partial = request.headers.get("x-partial") == "1"
            ctx.update(request=request, page=key, issues=issues.items, partial=partial,
                       layout="partial.html" if partial else "base.html",
                       title=next(t for k, _, t, _ in NAV if k == key))
            ctx.setdefault("charts", {})
            ctx.setdefault("charts_json", _tojson_html(ctx["charts"]))
            response = templates.TemplateResponse(request, f"{key}.html", ctx)
            response.headers["Server-Timing"] = f"{ctx['_timing']}, total;dur={(time.perf_counter() - t0) * 1000:.1f}"
            return response

        handler.__name__ = f"page_{key}"
        return handler

    for key, path, _, _ in NAV:
        app.add_api_route(path, page(key), methods=["GET"], response_class=HTMLResponse, include_in_schema=False)

    @app.get("/api/{key}")
    def api(key: str, request: Request) -> Response:
        if key not in builders:
            return JSONResponse({"error": f"unknown page {key!r}", "pages": list(builders)}, status_code=404)
        ctx, issues = build(key, request)
        for k in ("request", "charts_json", "chrome_json", "_timing"):
            ctx.pop(k, None)
        ctx["issues"] = issues.items
        return Response(to_json(_finite(ctx)), media_type="application/json")

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "app": "trading-system-dashboard", "read_only": True, "environment": cfg.environment}

    if warm:
        def _warm() -> None:
            """Load the exchange calendar and build the slow pages once, so the first visit is fast."""
            prod.load_calendar()
            for key in ("overview", "research", "positions"):
                try:
                    cached(key, None, (), None)
                except Exception:
                    log.exception("warm-up of %s failed", key)

        threading.Thread(target=_warm, name="ui-warmup", daemon=True).start()

    return app
