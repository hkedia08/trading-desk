"""FastAPI dashboard over read-only data sources, with an opt-in planning endpoint."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.templating import Jinja2Templates

from . import ai_planner as planner
from . import fmt
from .backtest_lab import (
    LAB_CACHE,
    LAB_COUNTERS,
    LabDataUnavailable,
    LabValidationError,
    build_tradegate_policy,
    parse_lab_params,
    run_backtest,
)
from .cache import SnapshotCache
from .pages import Pages
from .production import Production, UiConfig
from .readonly import Issues
from .release import release_info
from .research import Research

log = logging.getLogger("trading_system.ui")
HERE = Path(__file__).parent
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
SAFE_METHODS = frozenset({"GET", "HEAD"})
AI_DRAFT_PATH = "/api/lab/ai/draft"
# Default canonical origin for unconfigured deployments: the current read-only guest demo. PUBLIC_BASE_URL overrides.
PUBLIC_DEMO_ORIGIN = "https://paper-trading-demo-pink.vercel.app"
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
       "form-action 'self'")

# Built page view models are reused until one of their input files changes, and at most this long (so that
# time-relative values such as "today" and data staleness stay current).
PAGE_TTL_S = 45.0
RESEARCH_TTL_S = 900.0

# (key, path, title, keyboard shortcut)
NAV = [
    ("holdings", "/", "My holdings", "1"),
    ("overview", "/paper", "Paper desk", "9"),
    ("positions", "/positions", "Positions", "2"),
    ("orders", "/orders", "Orders & Trades", "3"),
    ("performance", "/performance", "Performance", "4"),
    ("risk", "/risk", "Risk & Data", "5"),
    ("runs", "/runs", "Runs & Alerts", "6"),
    ("research", "/research", "Research", "7"),
    ("lab", "/lab", "Backtest Lab", "8"),
]
ORDER_FILTERS = ("market", "strategy", "status", "side", "date_from", "date_to", "q")
# Query parameters each page reads; the page cache is keyed on these only (others are ignored).
PAGE_PARAMS = {"orders": ORDER_FILTERS, "runs": ("run", "severity")}


def _public_base_url() -> str:
    value = os.environ.get("PUBLIC_BASE_URL", PUBLIC_DEMO_ORIGIN).rstrip("/")
    message = "PUBLIC_BASE_URL must be an absolute http(s) origin without credentials, path, query or fragment"
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username
            and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment
            and parsed.port != 0
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in '\\<>"&?#@' for c in value)
        )
    except ValueError:
        raise ValueError(message) from None
    if not valid:
        raise ValueError(message)
    return value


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
    env.globals["RELEASE"] = release_info()
    return Jinja2Templates(env=env)


def _saas_config(environ: Mapping[str, str]) -> Any:
    """Account settings, or ``None`` (anonymous app) unless explicitly and completely configured.

    With the opt-in ``SAAS_EXPECTED_OIDC_*`` deployment guard set, a failed check raises instead of serving guests.
    """
    from ..saas.config import DeploymentGuardError, SaasConfig, guard_requested

    guarded = guard_requested(environ)
    if environ.get("SAAS_ENABLED", "").strip() != "1" and not guarded:
        return None
    try:
        from ..saas.routes import install  # noqa: F401 - verifies the optional [saas] extra is importable
    except ImportError:
        if guarded:
            raise DeploymentGuardError("Account deployment guard failed; nothing started: optional [saas] extra "
                                       "is not installed") from None
        log.warning("Accounts stay disabled: install the optional extra with pip install -e \".[ui,saas]\"")
        return None
    return SaasConfig.from_env(environ)


def create_app(cfg: UiConfig, *, clock: Callable[[], datetime] | None = None,
               allowed_hosts: list[str] | None = None, warm: bool = False,
               saas_options: Mapping[str, Any] | None = None) -> FastAPI:
    """``warm``: load the exchange calendar and pre-build the slow pages in a background thread at startup.

    ``saas_options`` (tests only) may inject ``transport``, ``runner`` or ``store`` into the opt-in account layer.
    """
    prod = Production(cfg, clock=clock)
    pages = Pages(prod, Research(cfg.research_dir))
    page_cache = SnapshotCache()
    templates = build_templates()
    public_base_url = _public_base_url()
    site_verification = os.environ.get("GOOGLE_SITE_VERIFICATION", "")
    app = FastAPI(title="Trading system dashboard (read-only)", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.cfg = cfg
    ai_config = planner.Config.from_env(os.environ)
    ai_rate = planner.RateLimit()
    ai_jobs: set[asyncio.Task[dict[str, Any]]] = set()
    saas_cfg = _saas_config(os.environ)
    hosts = list(allowed_hosts or ALLOWED_HOSTS)
    if saas_cfg is not None and allowed_hosts is None:
        # The configured public origin's host (e.g. desk.localhost for local sign-in) must be reachable.
        public_host = urlsplit(saas_cfg.public_origin).hostname or ""
        if public_host and public_host not in hosts:
            hosts.append(public_host)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    saas_writes: Callable[[str, str], bool] = lambda method, path: False
    templates.env.globals["saas_enabled"] = saas_cfg is not None

    def _is_https_origin(raw: str) -> bool:
        raw = raw.strip()
        if not raw:
            return False
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return False
        return parsed.scheme == "https" and bool(parsed.hostname)

    configured_https = (
        (saas_cfg is not None and saas_cfg.public_origin.startswith("https://"))
        or _is_https_origin(os.environ.get("SAAS_PUBLIC_ORIGIN", ""))
        or _is_https_origin(os.environ.get("PUBLIC_BASE_URL", ""))
    )

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if (request.method not in SAFE_METHODS and (request.method, request.url.path) != ("POST", AI_DRAFT_PATH)
                and not saas_writes(request.method, request.url.path)):
            return JSONResponse({"error": "read-only dashboard: only GET is allowed"}, status_code=405,
                                headers={"Allow": "GET, HEAD"})
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        if request.url.scheme == "https" or proto == "https" or configured_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    if saas_cfg is None:
        @app.get("/api/account")
        def api_account_disabled() -> dict[str, bool]:
            return {"enabled": False, "authenticated": False}
    else:
        from ..saas.routes import install, is_allowed_write

        app.state.saas = install(app, templates, saas_cfg, **dict(saas_options or {}))
        saas_writes = is_allowed_write

    @app.get("/robots.txt")
    def robots() -> Response:
        return Response(
            "User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /healthz\n"
            f"Sitemap: {public_base_url}/sitemap.xml\n",
            media_type="text/plain",
        )

    @app.get("/sitemap.xml")
    def sitemap() -> Response:
        # No <lastmod>: deployed template mtimes are normalized by the build, not real edit dates.
        root = ET.Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")
        entries = (
            ("/", "1.0"),
            ("/lab", "0.9"),
            ("/pricing", "0.7"),
            ("/privacy", "0.5"),
            ("/terms", "0.5"),
        )
        for path, priority in entries:
            url = ET.SubElement(root, "url")
            ET.SubElement(url, "loc").text = public_base_url + path
            ET.SubElement(url, "changefreq").text = "weekly"
            ET.SubElement(url, "priority").text = priority
        return Response(
            ET.tostring(root, encoding="utf-8", xml_declaration=True),
            headers={"Content-Type": "application/xml; charset=utf-8"},
        )

    def _public_support_email() -> str:
        raw = os.environ.get("SAAS_SUPPORT_EMAIL", "").strip()
        if raw and len(raw) <= 254 and "@" in raw and not any(c.isspace() or c in '<>"\'\\' for c in raw):
            return raw
        return "harshkedia600@gmail.com"

    def _public_page(slug: str, seo_title: str, og_description: str) -> Callable[[Request], Response]:
        def handler(request: Request) -> Response:
            saas_rt = getattr(app.state, "saas", None)
            billing_rt = getattr(saas_rt, "billing", None) if saas_rt is not None else None
            return templates.TemplateResponse(request, f"{slug}.html", {
                "page": slug,
                "seo_title": seo_title,
                "og_description": og_description,
                "og_image": f"{public_base_url}/og-image.svg",
                "og_url": f"{public_base_url}/{slug}",
                "site_verification": site_verification,
                "support_email": _public_support_email(),
                "billing_enabled": billing_rt is not None,
                "billing_provider": billing_rt.cfg.provider if billing_rt is not None else None,
            })

        handler.__name__ = f"public_{slug}"
        return handler

    for slug, seo_title, og_desc in (
        (
            "pricing",
            "Pricing · Trading Desk — Free & Pro Research Plans",
            "Compare Trading Desk Free and Pro plans: browser-local holdings CSV analysis, saved Backtest Lab "
            "research plans, scheduled refreshes, and opt-in email digests.",
        ),
        (
            "privacy",
            "Privacy Policy · Trading Desk",
            "Trading Desk privacy policy: holdings CSVs stay in your browser, stateless Lab runs, standalone "
            "dedicated account database, opt-in usage counts, JSON export and deletion.",
        ),
        (
            "terms",
            "Terms of Service · Trading Desk",
            "Trading Desk terms of service: hypothetical paper research only, no broker connections or orders, "
            "not investment advice, cancellation and 14-day refund policy.",
        ),
    ):
        app.add_api_route(
            f"/{slug}", _public_page(slug, seo_title, og_desc),
            methods=["GET"], response_class=HTMLResponse, include_in_schema=False,
        )

    @app.get("/og-image.svg")
    def og_image() -> Response:
        return FileResponse(HERE / "static" / "og-image.svg", media_type="image/svg+xml")

    builders: dict[str, Callable[[Request, Issues], dict[str, Any]]] = {
        "holdings": lambda req, iss: {"browser_only": True, "read_only": True, "charts": {}},
        "overview": lambda req, iss: pages.overview(iss),
        "positions": lambda req, iss: pages.positions(iss),
        "orders": lambda req, iss: pages.orders(iss, {k: req.query_params.get(k, "").strip()
                                                      for k in ORDER_FILTERS}),
        "performance": lambda req, iss: pages.performance(iss),
        "risk": lambda req, iss: pages.risk(iss),
        "runs": lambda req, iss: pages.runs(iss, req.query_params.get("run"),
                                            req.query_params.get("severity", "").upper() or None),
        "research": lambda req, iss: pages.research_page(iss),
        "lab": lambda req, iss: pages.lab_page(iss),
    }

    def cached(key: str, request: Request | None, params: tuple[Any, ...], issues: Issues | None) -> dict[str, Any]:
        def compute(iss: Issues) -> dict[str, Any]:
            out = builders[key](request, iss)  # type: ignore[arg-type]  # warm-up pages ignore the request
            out["charts_json"] = _tojson_html(out.get("charts") or {})
            if key == "lab":
                out["initial_json"] = _tojson_html(out.get("initial") or {})
                out["catalog_json"] = _tojson_html(out.get("catalog") or {})
            return out

        return page_cache.get((key, params), pages.fingerprint(key), compute, issues,
                              RESEARCH_TTL_S if key in ("research", "lab") else PAGE_TTL_S)

    def build(key: str, request: Request) -> tuple[dict[str, Any], Issues]:
        issues = Issues()
        if key == "holdings":
            return {
                "browser_only": True, "read_only": True, "charts": {}, "chrome": {},
                "charts_json": _tojson_html({}), "chrome_json": _tojson_html({}),
                "_timing": "page;dur=0, chrome;dur=0",
            }, issues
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
            page_title = next(t for k, _, t, _ in NAV if k == key)
            seo_title = (
                "Trading Desk — Free Private Portfolio Analyzer for Broker Holdings CSV" if key == "holdings" else
                "Backtest Lab · Trading Desk — NSE 2026 Statutory Costs & Monte Carlo" if key == "lab" else
                f"{page_title} · Trading Desk"
            )
            og_desc = (
                "Review your actual holdings CSV privately in your browser. Inspect snapshot value, unrealized "
                "profit or loss and concentration, then export a canonical CSV locally. No upload or account access."
                if key == "holdings" else
                "Run hypothetical NSE & U.S. backtests using historical prices or explicitly selected synthetic "
                "samples. Explore NSE 2026 statutory costs, Monte Carlo scenarios and drawdowns. No live trading."
                if key == "lab"
                else "Open-source NSE & U.S. systematic quant workbench with interactive Backtest Lab, "
                "2026 SEBI statutory costs, Monte Carlo cones, and paper-only risk controls."
            )
            ctx.update(
                request=request,
                page=key,
                issues=issues.items,
                partial=partial,
                layout="partial.html" if partial else "base.html",
                title=page_title,
                seo_title=seo_title,
                site_verification=site_verification,
                noindex=key == "overview",
                structured_data={
                    "@context": "https://schema.org",
                    "@type": "WebApplication",
                    "name": "Trading Desk",
                    "url": f"{public_base_url}/",
                    "applicationCategory": "FinanceApplication",
                    "operatingSystem": "Web",
                    "description": og_desc,
                    "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
                    "author": {"@type": "Person", "name": "Harsh Kedia"},
                    "codeRepository": "https://github.com/hkedia08/trading-desk",
                    "license": "https://opensource.org/licenses/MIT",
                } if key in ("holdings", "lab") else None,
                og_title=seo_title,
                og_description=og_desc,
                og_image=f"{public_base_url}/og-image.svg",
                og_url=f"{public_base_url}{request.url.path}",
            )
            ctx.setdefault("charts", {})
            ctx.setdefault("charts_json", _tojson_html(ctx["charts"]))
            if key == "lab":
                ctx["ai_planner_enabled"] = ai_config is not None
            response = templates.TemplateResponse(request, f"{key}.html", ctx)
            response.headers["Server-Timing"] = f"{ctx['_timing']}, total;dur={(time.perf_counter() - t0) * 1000:.1f}"
            return response

        handler.__name__ = f"page_{key}"
        return handler

    for key, path, _, _ in NAV:
        app.add_api_route(path, page(key), methods=["GET"], response_class=HTMLResponse, include_in_schema=False)

    @app.get("/api/lab/ai/status")
    def api_ai_status() -> dict[str, bool]:
        return {"enabled": ai_config is not None}

    @app.post(AI_DRAFT_PATH)
    async def api_ai_draft(request: Request) -> JSONResponse:
        def fail(code: int, message: str) -> JSONResponse:
            return JSONResponse({"ok": False, "error": message}, status_code=code)

        if ai_config is None:
            return fail(503, "Configured planner unavailable. Use the on-device or manual plan.")
        if request.headers.get("origin") not in (None, f"{request.url.scheme}://{request.url.netloc}"):
            return fail(403, "Use the planner from this Lab page.")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return fail(415, "Send a JSON research goal.")
        if not ai_rate.take(request.client.host if request.client else "unknown"):
            return fail(429, "Planner rate limit reached. Wait a minute or use manual settings.")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > planner.MAX_REQUEST:
                return fail(413, "Use a goal of 1 to 360 characters.")
            body.extend(chunk)
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return fail(400, "Send a JSON research goal.")
        if (not isinstance(data, dict) or set(data) != {"goal"} or not isinstance(data["goal"], str)
                or not data["goal"].strip() or len(data["goal"]) > planner.MAX_GOAL):
            return fail(400, "Use a goal of 1 to 360 characters.")
        try:
            grounded = planner.ground_goal(data["goal"])
        except (planner.AmbiguousGoal, LabValidationError):
            return fail(422, "Could not verify one clear plan. Use the example or edit settings manually.")
        if len(ai_jobs) >= 4:
            return fail(429, "Configured planner is busy. Try again or use manual settings.")
        job = asyncio.create_task(asyncio.to_thread(planner.draft_with_provider, ai_config, grounded))
        ai_jobs.add(job)

        def finish(task: asyncio.Task[dict[str, Any]]) -> None:
            ai_jobs.discard(task)
            if not task.cancelled():
                task.exception()  # A timed-out request may have stopped awaiting this worker.

        job.add_done_callback(finish)
        try:
            proposal = await asyncio.wait_for(asyncio.shield(job), timeout=planner.TIMEOUT)
        except TimeoutError:
            return fail(504, "Configured planner timed out. Use manual settings or try again.")
        except planner.ProviderError:
            return fail(502, "Configured planner did not return a verified draft. Settings unchanged.")
        return JSONResponse({"ok": True, "proposal": proposal})

    @app.get("/api/lab/run")
    def api_lab_run(request: Request) -> Response:
        """Stateless in-memory backtest simulation (GET-only, zero SQLite/disk mutation)."""
        try:
            params = parse_lab_params(request.query_params)
            result = run_backtest(params)
        except LabValidationError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except LabDataUnavailable as exc:
            return JSONResponse(
                {"ok": False, "code": "market_data_unavailable", "symbol": exc.symbol, "error": str(exc)},
                status_code=503,
            )
        except Exception as exc:
            log.exception("backtest lab run failed")
            return JSONResponse({"ok": False, "error": f"Simulation error: {exc.__class__.__name__}: {exc}"},
                                status_code=500)
        return Response(to_json(_finite(result)), media_type="application/json")

    @app.get("/api/lab/tradegate-policy")
    def api_lab_tradegate_policy(request: Request) -> Response:
        """Generate a calibrated TradeGate policy.yaml from backtest risk metrics (stateless GET)."""
        qp = request.query_params
        fmt_mode = (qp.get("format") or "yaml").strip().lower()
        try:
            if "mc_p95_drawdown_pct" in qp and "annual_vol_pct" in qp:
                pol = build_tradegate_policy(
                    symbol=qp.get("symbol") or "RELIANCE.NS",
                    market=qp.get("market") or "AUTO",
                    strategy=qp.get("strategy") or "mtf_regime_momentum",
                    capital=float(qp.get("capital") or 1_000_000),
                    position_size_pct=float(qp.get("position_size_pct") or 95.0),
                    stop_loss_pct=float(qp.get("stop_loss_pct") or 8.0),
                    annual_vol_pct=float(qp.get("annual_vol_pct") or 20.0),
                    max_drawdown_pct=float(qp.get("max_drawdown_pct") or -12.0),
                    mc_p95_drawdown_pct=float(qp.get("mc_p95_drawdown_pct") or -16.0),
                    cost_mode=qp.get("cost_mode") or "AUTO",
                )
            else:
                params = parse_lab_params(qp)
                res = run_backtest(params, counters=None)
                pol = res["tradegate_policy"]
        except LabDataUnavailable as exc:
            return JSONResponse(
                {"ok": False, "code": "market_data_unavailable", "symbol": exc.symbol, "error": str(exc)},
                status_code=503,
            )
        except (LabValidationError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        LAB_COUNTERS.inc_policy_export()
        if fmt_mode == "json":
            return Response(to_json(_finite({**pol, "ok": True, "stats": LAB_COUNTERS.snapshot()})),
                            media_type="application/json")
        return Response(
            pol["yaml"],
            media_type="text/yaml; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{pol["filename"]}"'},
        )

    @app.get("/api/lab/stats")
    def api_lab_stats() -> dict[str, Any]:
        return {
            "ok": True,
            "read_only": True,
            **LAB_COUNTERS.snapshot(),
            "cache_entries": LAB_CACHE.size(),
        }

    @app.get("/api/{key}")
    def api(key: str, request: Request) -> Response:
        if key not in builders:
            return JSONResponse({"error": f"unknown page {key!r}", "pages": list(builders)}, status_code=404)
        ctx, issues = build(key, request)
        for k in ("request", "charts_json", "chrome_json", "initial_json", "catalog_json", "_timing"):
            ctx.pop(k, None)
        ctx["issues"] = issues.items
        return Response(to_json(_finite(ctx)), media_type="application/json")

    @app.get("/healthz")
    def healthz(response: Response) -> dict[str, Any]:
        stats = LAB_COUNTERS.snapshot()
        response.headers["X-Lab-Backtests-Run"] = str(stats["lab_backtests_run"])
        response.headers["X-Policy-Exports"] = str(stats["policy_exports"])
        return {"ok": True, "app": "trading-system-dashboard", "read_only": True, "environment": cfg.environment,
                "release": release_info()}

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
