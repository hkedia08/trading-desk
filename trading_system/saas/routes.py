"""HTTP surface for opt-in accounts: OIDC sign-in, sessions, workspace APIs and a narrow write allowlist.

When accounts are disabled only ``GET /api/account`` exists (``enabled: false``) and the anonymous,
read-only dashboard is unchanged. Writes are limited to the exact routes in ``WRITE_ROUTES`` and each one
requires a live server-side session, an exact same-origin ``Origin`` and the session's CSRF token.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.templating import Jinja2Templates

from ..ui.backtest_lab import STRATEGIES, VALID_RANGES
from . import billing, email, research
from .config import SaasConfig, support_email
from .oidc import OidcClient, OidcError, http
from .store import FEEDBACK_CATEGORIES, FLOW_TTL_S, MARKETS, LimitReached, NotFound, Session, Store

log = logging.getLogger("trading_system.saas")

COOKIE = "__Host-td_session"
FLOW_COOKIE = "__Host-td_auth_flow"  # short-lived; binds one sign-in attempt to the browser that started it
MAX_BODY = 16 * 1024
ID = r"[0-9a-f-]{36}"
WRITE_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    ("POST", re.compile(f"^{pattern}$")) for pattern in (
        "/auth/logout", "/api/account/preferences", "/api/account/delete", "/api/feedback", "/api/inbox/read",
        "/api/research", f"/api/research/{ID}/rerun", f"/api/research/{ID}/schedule",
        f"/api/research/{ID}/rename", f"/api/research/{ID}/delete",
        "/api/billing/checkout", "/api/billing/portal", "/api/billing/cancel",
        "/api/billing/webhook/(?:stripe|razorpay|paddle)",
        "/api/email/test",
    )
)
RETURN_PATHS = frozenset({"/", "/lab", "/workspace", "/paper", "/research", "/pricing"})
RUNS_PER_HOUR = 30
EMAIL_TESTS_PER_HOUR = 3


def is_allowed_write(method: str, path: str) -> bool:
    return any(method == m and pattern.fullmatch(path) for m, pattern in WRITE_ROUTES)


class RedactAuthQuery(logging.Filter):
    """Drops query strings (authorization codes, state) from access-log lines for ``/auth/*``.

    The bundled server already runs with access logging off; this covers other ASGI servers and hosts.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].startswith("/auth/"):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def _redact_access_logs() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactAuthQuery) for f in access.filters):
        access.addFilter(RedactAuthQuery())


class _RunBudget:
    """Per-account cap on server-side simulations (protects the shared market-data source)."""

    def __init__(self, per_hour: int = RUNS_PER_HOUR) -> None:
        self.per_hour = per_hour
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def take(self, account_id: str, limit: int | None = None) -> bool:
        cap = self.per_hour if limit is None else limit
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(account_id, deque())
            while hits and now - hits[0] > 3600:
                hits.popleft()
            if len(hits) >= cap:
                return False
            hits.append(now)
            return True


class SaasRuntime:
    def __init__(
        self,
        cfg: SaasConfig,
        store: Store,
        oidc: OidcClient,
        runner: research.Runner,
        *,
        billing_client: billing.BillingClient | None = None,
        email_sender: email.EmailSender | None = None,
        notifier: research.DigestNotifier | None = None,
    ) -> None:
        self.cfg, self.store, self.oidc, self.runner = cfg, store, oidc, runner
        self.budget = _RunBudget()
        self.email_budget = _RunBudget(per_hour=EMAIL_TESTS_PER_HOUR)
        self.billing = billing_client
        self.email = email_sender
        self.notifier = notifier
        self.worker: research.RefreshWorker | None = None


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


def install(
    app: FastAPI,
    templates: Jinja2Templates,
    cfg: SaasConfig | None,
    *,
    transport: http.BaseTransport | None = None,
    runner: research.Runner | None = None,
    store: Store | None = None,
    billing_transport: http.BaseTransport | None = None,
    billing_clock: Callable[[], int] | None = None,
    email_transport: http.BaseTransport | None = None,
    smtp_factory: Callable[..., Any] | None = None,
    email_clock: Callable[[], float] | None = None,
) -> SaasRuntime | None:
    """Mount account routes. Returns ``None`` (only ``/api/account`` mounted) when accounts are disabled."""
    if cfg is None:
        @app.get("/api/account")
        def account_disabled() -> JSONResponse:
            return JSONResponse({"enabled": False, "authenticated": False})

        return None

    store = store or Store(cfg.database_url)
    store.migrate()
    _redact_access_logs()
    billing_cfg = billing.BillingConfig.from_env(os.environ)
    billing_client = (
        billing.BillingClient(
            billing_cfg, cfg.public_origin, transport=billing_transport,
            clock=billing_clock or store.clock,
        )
        if billing_cfg is not None else None
    )
    email_cfg = email.EmailConfig.from_env(os.environ)
    email_sender = (
        email.EmailSender(
            email_cfg, transport=email_transport, smtp_factory=smtp_factory,
            clock=email_clock or time.time,
        )
        if email_cfg is not None else None
    )
    notifier = (
        research.make_digest_notifier(
            store, email_sender, cfg.public_origin, billing_enabled=billing_client is not None,
        )
        if email_sender is not None else None
    )
    rt = SaasRuntime(
        cfg, store, OidcClient(cfg, transport=transport), runner or research.default_runner,
        billing_client=billing_client, email_sender=email_sender, notifier=notifier,
    )
    if cfg.refresh_worker:
        rt.worker = research.RefreshWorker(store, rt.runner, notifier=notifier)
        rt.worker.start()

    def session_of(request: Request) -> tuple[str | None, Session | None]:
        token = request.cookies.get(COOKIE)
        return token, store.get_session(token) if token else None

    def clear_cookie(response: Response) -> Response:
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    def same_origin(request: Request) -> bool:
        if request.headers.get("origin") != cfg.public_origin:
            return False
        return request.headers.get("sec-fetch-site") in (None, "same-origin")

    async def write_context(request: Request) -> tuple[Session, dict[str, Any]] | JSONResponse:
        if not same_origin(request):
            return _error(403, "Use this action from the Trading Desk page.")
        _, session = session_of(request)
        if session is None:
            return _error(401, "Sign in required.")
        sent = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(sent.encode(), session.csrf.encode()):
            return _error(403, "This page is out of date. Reload and try again.")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return _error(415, "Send JSON.")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                return _error(413, "Request too large.")
        try:
            data = json.loads(body or b"{}")
        except (ValueError, RecursionError):
            return _error(400, "Send a JSON object.")
        if not isinstance(data, dict):
            return _error(400, "Send a JSON object.")
        return session, data

    def read_session(request: Request) -> Session | JSONResponse:
        _, session = session_of(request)
        return session if session is not None else _error(401, "Sign in required.")

    def safe_return(value: str | None) -> str:
        return value if value in RETURN_PATHS else "/workspace"

    def track(account_id: str, action: str) -> None:
        try:
            store.record_activity(account_id, action)
        except Exception:
            log.warning("activity metric not recorded")

    def entitlements_of(account_id: str) -> billing.Entitlements:
        sub = store.get_subscription(account_id) if rt.billing is not None else None
        return billing.entitlements_for(rt.billing is not None, sub)

    def billing_payload(account_id: str | None) -> dict[str, Any]:
        sub = store.get_subscription(account_id) if account_id is not None else None
        ent = billing.entitlements_for(rt.billing is not None, sub)
        return {
            "enabled": rt.billing is not None,
            "provider": rt.billing.cfg.provider if rt.billing is not None else None,
            "plan": ent.plan if rt.billing is not None else "free",
            "status": (sub or {}).get("status", "inactive"),
            "current_period_end": (sub or {}).get("current_period_end"),
            "cancel_at_period_end": bool((sub or {}).get("cancel_at_period_end", False)),
            "portal_supported": rt.billing.cfg.portal_supported if rt.billing is not None else False,
            "limits": ent.to_dict(),
        }

    # ------------------------------------------------------------------ account state
    @app.get("/api/account")
    def account(request: Request) -> JSONResponse:
        _, session = session_of(request)
        payload: dict[str, Any] = {
            "enabled": True,
            "authenticated": session is not None,
            "billing": billing_payload(session.account_id if session is not None else None),
            "email": {"enabled": rt.email is not None},
        }
        if session is not None:
            payload.update(display_name=session.display_name, csrf=session.csrf,
                           preferences=store.get_preferences(session.account_id),
                           unread=store.unread_count(session.account_id))
        response = JSONResponse(payload)
        response.headers["Vary"] = "Cookie"
        return response

    # ------------------------------------------------------------------ sign-in
    def flow_cookie(response: Response, value: str | None) -> Response:
        if value is None:
            response.delete_cookie(FLOW_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        else:
            response.set_cookie(FLOW_COOKIE, value, max_age=FLOW_TTL_S, path="/", secure=True, httponly=True,
                                samesite="lax")
        return response

    @app.get("/auth/login")
    def login(request: Request) -> Response:
        state, verifier, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(64), secrets.token_urlsafe(32)
        browser = secrets.token_urlsafe(32)
        try:
            url = rt.oidc.authorization_url(state=state, code_verifier=verifier, nonce=nonce)
        except OidcError as exc:
            return auth_page(request, str(exc), 503)
        store.create_flow(state, browser, verifier, nonce, safe_return(request.query_params.get("next")))
        return flow_cookie(RedirectResponse(url, status_code=303), browser)

    @app.get("/auth/callback")
    def callback(request: Request) -> Response:
        qp = request.query_params
        browser = request.cookies.get(FLOW_COOKIE, "")
        flow = store.consume_flow(qp.get("state", ""), browser) if qp.get("state") else None
        if flow is None:
            return flow_cookie(auth_page(
                request, "This sign-in link expired, was already used or was started in another browser. "
                         "Start again.", 400), None)
        verifier, nonce, return_to = flow
        if qp.get("error") or not qp.get("code"):
            return flow_cookie(auth_page(
                request, "Sign-in was cancelled or refused by the provider. Nothing was changed.", 400), None)
        try:
            identity = rt.oidc.exchange(code=qp["code"], code_verifier=verifier, nonce=nonce)
        except OidcError as exc:
            return flow_cookie(auth_page(request, str(exc), 400), None)
        replaced = request.cookies.get(COOKIE)
        if replaced:
            store.revoke_session(replaced)  # never leave an older session for this browser alive
        account_id = store.upsert_account(identity.issuer, identity.subject)
        token = store.create_session(account_id, cfg.session_hours, identity.display_name)
        track(account_id, "sign_in")
        response = flow_cookie(RedirectResponse(return_to, status_code=303), None)
        response.set_cookie(COOKIE, token, max_age=cfg.session_hours * 3600, path="/", secure=True,
                            httponly=True, samesite="lax")
        return response

    @app.post("/auth/logout")
    async def logout(request: Request) -> Response:
        if not same_origin(request):
            return _error(403, "Use this action from the Trading Desk page.")
        token, session = session_of(request)
        if session is not None:
            if not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode(), session.csrf.encode()):
                return _error(403, "This page is out of date. Reload and try again.")
            store.revoke_session(token or "")
        response = clear_cookie(JSONResponse({"ok": True}))
        response.headers["Clear-Site-Data"] = '"cache"'
        return response

    def auth_page(request: Request, message: str, status: int) -> Response:
        return templates.TemplateResponse(request, "workspace.html", {
            "auth_message": message, "seo_title": "Sign-in · Trading Desk"}, status_code=status)

    # ------------------------------------------------------------------ workspace page
    @app.get("/workspace", response_class=HTMLResponse)
    def workspace(request: Request) -> Response:
        return templates.TemplateResponse(request, "workspace.html", {
            "auth_message": None, "seo_title": "Workspace · Trading Desk",
            "ranges": VALID_RANGES, "markets": MARKETS, "feedback_categories": FEEDBACK_CATEGORIES,
            "strategy_labels": {s["id"]: s["short"] for s in STRATEGIES},
            "support_email": support_email(os.environ)})

    # ------------------------------------------------------------------ preferences / export / deletion
    @app.post("/api/account/preferences")
    async def set_preferences(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        allowed = {
            "onboarded": bool, "metrics_opt_in": bool, "default_market": str, "default_range": str,
            "email_digest_enabled": bool,
        }
        valid_keys = set(allowed) | {"notification_email"}
        if not data or not set(data) <= valid_keys:
            return _error(400, "Unknown or invalid preference.")
        updates: dict[str, Any] = {}
        for k, v in data.items():
            if k == "notification_email":
                if v is None or (isinstance(v, str) and not v.strip()):
                    updates[k] = None
                elif isinstance(v, str):
                    clean = email.validate_email(v)
                    if clean is None:
                        return _error(400, "Enter a valid notification email address.")
                    updates[k] = clean
                else:
                    return _error(400, "Enter a valid notification email address.")
            elif not isinstance(v, allowed[k]):
                return _error(400, "Unknown or invalid preference.")
            else:
                updates[k] = v
        if (updates.get("default_market", "AUTO") not in MARKETS
                or updates.get("default_range", "2y") not in VALID_RANGES):
            return _error(400, "Unknown or invalid preference.")
        return JSONResponse({"ok": True, "preferences": store.set_preferences(session.account_id, updates)})

    @app.get("/api/account/export")
    def export(request: Request) -> Response:
        session = read_session(request)
        if isinstance(session, JSONResponse):
            return session
        track(session.account_id, "export")
        body = json.dumps(store.export(session.account_id), indent=2, allow_nan=False)
        return Response(body, media_type="application/json", headers={
            "Content-Disposition": 'attachment; filename="trading-desk-account-export.json"'})

    @app.post("/api/account/delete")
    async def delete_account(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        if data != {"confirm": "DELETE"}:
            return _error(400, 'Type DELETE to confirm. Nothing was deleted.')
        store.delete_account_data(session.account_id)
        response = clear_cookie(JSONResponse({"ok": True, "deleted": True}))
        response.headers["Clear-Site-Data"] = '"cache"'
        return response

    @app.post("/api/feedback")
    async def send_feedback(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        message = data.get("message")
        if (set(data) != {"category", "message"} or data.get("category") not in FEEDBACK_CATEGORIES
                or not isinstance(message, str) or not message.strip() or len(message) > 1000):
            return _error(400, "Choose a category and write 1 to 1000 characters.")
        store.add_feedback(session.account_id, data["category"], message.strip())
        track(session.account_id, "feedback")
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------------ inbox
    @app.get("/api/inbox")
    def list_inbox(request: Request) -> Response:
        session = read_session(request)
        if isinstance(session, JSONResponse):
            return session
        return JSONResponse({"ok": True, "items": store.list_inbox(session.account_id)})

    @app.post("/api/inbox/read")
    async def read_inbox(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        item = data.get("id")
        if set(data) != {"id"} or (item is not None and not isinstance(item, str)):
            return _error(400, "Send an inbox item id or null for all.")
        store.mark_inbox_read(session.account_id, item)
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------------ research records
    def run_and_store(account_id: str, record_id: str, plan: dict[str, Any], trigger: str) -> dict[str, Any]:
        result, error = research.execute(plan, rt.runner)
        summary = research.summarize(result) if result else None
        run_id = store.add_run(account_id, record_id, trigger=trigger, summary=summary, result=result, error=error)
        return {"id": run_id, "status": "ok" if error is None else "failed", "summary": summary, "error": error}

    @app.get("/api/research")
    def list_research(request: Request) -> Response:
        session = read_session(request)
        if isinstance(session, JSONResponse):
            return session
        return JSONResponse({"ok": True, "records": store.list_records(session.account_id)})

    @app.post("/api/research")
    async def save_research(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        name = data.get("name")
        if set(data) != {"name", "plan"} or not isinstance(name, str) or not 0 < len(name.strip()) <= 120:
            return _error(400, "Send a name (1-120 characters) and a Lab plan.")
        try:
            _, plan = research.parse_plan(data["plan"])
        except research.PlanError as exc:
            return _error(400, str(exc))
        ent = entitlements_of(session.account_id)
        if store.count_records(session.account_id) >= ent.max_records:
            return _error(409, f"{ent.max_records} research records saved. Delete one before saving another.")
        if not rt.budget.take(session.account_id, limit=ent.runs_per_hour):
            return _error(429, "Hourly simulation limit reached. Try again later.")
        result, error = await anyio.to_thread.run_sync(research.execute, plan, rt.runner)
        if result is None:
            return _error(422, f"{error} Nothing was saved.")
        try:
            record_id = store.create_record(
                session.account_id, name.strip(), plan,
                first_result=(research.summarize(result), result), max_records=ent.max_records,
            )
        except LimitReached as exc:
            return _error(409, str(exc))
        track(session.account_id, "save_research")
        return JSONResponse({"ok": True, "record": store.get_record(session.account_id, record_id)}, status_code=201)

    @app.get("/api/research/compare")
    def compare_runs(request: Request) -> Response:
        session = read_session(request)
        if isinstance(session, JSONResponse):
            return session
        ids = [i for i in request.query_params.get("runs", "").split(",") if i]
        if not 2 <= len(ids) <= 6 or len(set(ids)) != len(ids) or not all(re.fullmatch(ID, i) for i in ids):
            return _error(400, "Choose 2 to 6 different runs.")
        try:
            chosen = store.get_runs(session.account_id, ids)
        except NotFound:
            return _error(404, "Run not found.")
        track(session.account_id, "compare")
        return JSONResponse({"ok": True, **research.compare(chosen)})

    @app.get("/api/research/{record_id}")
    def get_research(record_id: str, request: Request) -> Response:
        session = read_session(request)
        if isinstance(session, JSONResponse):
            return session
        try:
            return JSONResponse({"ok": True, "record": store.get_record(session.account_id, record_id)})
        except NotFound:
            return _error(404, "Research record not found.")

    @app.get("/api/research/{record_id}/runs/{run_id}")
    def get_run(record_id: str, run_id: str, request: Request) -> Response:
        session = read_session(request)
        if isinstance(session, JSONResponse):
            return session
        try:
            run = store.get_run(session.account_id, run_id)
        except NotFound:
            return _error(404, "Run not found.")
        if run["research_id"] != record_id:
            return _error(404, "Run not found.")
        return JSONResponse({"ok": True, "run": run})

    async def record_write(request: Request, record_id: str) -> tuple[Session, dict[str, Any]] | JSONResponse:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            store.get_plan(ctx[0].account_id, record_id)
        except NotFound:
            return _error(404, "Research record not found.")
        return ctx

    @app.post("/api/research/{record_id}/rerun")
    async def rerun(record_id: str, request: Request) -> Response:
        ctx = await record_write(request, record_id)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, _ = ctx
        ent = entitlements_of(session.account_id)
        if not rt.budget.take(session.account_id, limit=ent.runs_per_hour):
            return _error(429, "Hourly simulation limit reached. Try again later.")
        plan = store.get_plan(session.account_id, record_id)
        run = await anyio.to_thread.run_sync(run_and_store, session.account_id, record_id, plan, "rerun")
        track(session.account_id, "rerun")
        return JSONResponse({"ok": run["status"] == "ok", "run": run,
                             "record": store.get_record(session.account_id, record_id)},
                            status_code=200 if run["status"] == "ok" else 422)

    @app.post("/api/research/{record_id}/schedule")
    async def schedule(record_id: str, request: Request) -> Response:
        ctx = await record_write(request, record_id)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        every, paused = data.get("every_hours"), data.get("paused", False)
        if not set(data) <= {"every_hours", "paused"} or not isinstance(paused, bool) or (
                every is not None and (isinstance(every, bool) or every not in (24, 168))):
            return _error(400, "Choose daily (24), weekly (168) or off (null), and paused true/false.")
        ent = entitlements_of(session.account_id)
        try:
            store.set_schedule(session.account_id, record_id, every, paused, max_schedules=ent.max_schedules)
        except LimitReached as exc:
            return _error(409, str(exc))
        if every is not None and not paused:
            track(session.account_id, "schedule")
        return JSONResponse({"ok": True, "record": store.get_record(session.account_id, record_id)})

    @app.post("/api/research/{record_id}/rename")
    async def rename(record_id: str, request: Request) -> Response:
        ctx = await record_write(request, record_id)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        name = data.get("name")
        if set(data) != {"name"} or not isinstance(name, str) or not 0 < len(name.strip()) <= 120:
            return _error(400, "Use a name of 1 to 120 characters.")
        store.rename_record(session.account_id, record_id, name.strip())
        return JSONResponse({"ok": True})

    @app.post("/api/research/{record_id}/delete")
    async def delete_research(record_id: str, request: Request) -> Response:
        ctx = await record_write(request, record_id)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, data = ctx
        if data != {"confirm": True}:
            return _error(400, "Confirm deletion. Nothing was deleted.")
        store.delete_record(session.account_id, record_id)
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------------ billing
    @app.post("/api/billing/checkout")
    async def billing_checkout(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, _ = ctx
        if rt.billing is None:
            return _error(503, "Pro billing is not enabled on this deployment.")
        sub = store.get_subscription(session.account_id)
        if billing.is_pro(sub):
            return _error(409, "Your Pro subscription is already active.")
        try:
            result = await anyio.to_thread.run_sync(rt.billing.create_checkout, session.account_id, sub)
        except billing.BillingError as exc:
            return _error(502, str(exc))
        if result.get("provider_subscription_id"):
            store.save_pending_subscription(
                session.account_id, rt.billing.cfg.provider,
                provider_subscription_id=str(result["provider_subscription_id"]),
            )
        return JSONResponse({"ok": True, "checkout_url": result["checkout_url"], "provider": result["provider"]})

    @app.post("/api/billing/portal")
    async def billing_portal(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, _ = ctx
        if rt.billing is None:
            return _error(503, "Pro billing is not enabled on this deployment.")
        sub = store.get_subscription(session.account_id)
        try:
            result = await anyio.to_thread.run_sync(rt.billing.create_portal, sub)
        except billing.BillingError as exc:
            status = 400 if "portal" in str(exc).lower() or "profile" in str(exc).lower() else 502
            return _error(status, str(exc))
        return JSONResponse({"ok": True, "portal_url": result["portal_url"], "provider": result["provider"]})

    @app.post("/api/billing/cancel")
    async def billing_cancel(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, _ = ctx
        if rt.billing is None:
            return _error(503, "Pro billing is not enabled on this deployment.")
        sub = store.get_subscription(session.account_id)
        if not sub.get("provider_subscription_id") or sub.get("provider") != rt.billing.cfg.provider:
            return _error(400, "No active subscription to cancel.")
        try:
            await anyio.to_thread.run_sync(rt.billing.cancel_subscription, sub)
        except billing.BillingError as exc:
            return _error(502, str(exc))
        store.mark_cancel_at_period_end(session.account_id)
        return JSONResponse({"ok": True, "billing": billing_payload(session.account_id)})

    @app.post("/api/billing/webhook/{provider}")
    async def billing_webhook(provider: str, request: Request) -> Response:
        """Provider-to-server webhook: exempt from Origin/CSRF; verifies HMAC over raw bytes before JSON parsing."""
        if rt.billing is None or provider != rt.billing.cfg.provider:
            return _error(404, "Billing webhook not enabled for this provider.")
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > billing.MAX_WEBHOOK_BODY:
                return _error(413, "Webhook payload too large.")
        try:
            event = rt.billing.parse_webhook(bytes(raw), request.headers)
        except billing.WebhookSignatureError as exc:
            return _error(400, str(exc))
        except billing.BillingError as exc:
            return _error(400, str(exc))
        outcome = store.apply_billing_event(event)
        return JSONResponse({"ok": True, "duplicate": outcome["duplicate"], "applied": outcome["applied"]})

    # ------------------------------------------------------------------ outbound test email
    @app.post("/api/email/test")
    async def email_test(request: Request) -> Response:
        ctx = await write_context(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        session, _ = ctx
        if rt.email is None:
            return _error(503, "Outbound email delivery is not configured on this deployment.")
        ent = entitlements_of(session.account_id)
        if not ent.email_digest:
            return _error(403, "Scheduled refresh email digests require a Pro plan.")
        prefs = store.get_preferences(session.account_id)
        target = email.validate_email(prefs.get("notification_email"))
        if target is None:
            return _error(400, "Save a valid notification email in Preferences first.")
        if not rt.email_budget.take(session.account_id):
            return _error(429, "Hourly test email limit reached. Try again later.")
        subject, plain, html_body = email.format_refresh_digest(
            "Test notification",
            "refresh_ok",
            "Trading Desk email delivery is working",
            "This test confirms scheduled refresh digests can reach your notification email.",
            cfg.public_origin,
        )
        try:
            await anyio.to_thread.run_sync(rt.email.send, target, subject, plain, html_body)
        except email.EmailError as exc:
            return _error(502, str(exc))
        return JSONResponse({"ok": True, "sent_to": target})

    @app.get("/api/lab/plan-link")
    def plan_link(request: Request) -> Response:
        """``/lab?...`` link for a stored plan so it can be reopened and edited in the Lab."""
        session = read_session(request)
        if isinstance(session, JSONResponse):
            return session
        try:
            plan = store.get_plan(session.account_id, request.query_params.get("id", ""))
        except NotFound:
            return _error(404, "Research record not found.")
        query = {k: ("1" if v else "") if isinstance(v, bool) else v for k, v in plan.items()}
        return JSONResponse({"ok": True, "href": "/lab?" + urlencode({k: v for k, v in query.items() if v != ""})})

    return rt
