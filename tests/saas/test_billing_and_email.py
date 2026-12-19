"""Commercial billing, HSTS, public pages, schema v3 migration and outbound email tests."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest
from starlette.testclient import TestClient

from trading_system.saas import billing, email, research
from trading_system.saas.oidc import http
from trading_system.saas.store import Store
from trading_system.ui.app import CSP, create_app

from .conftest import OFFLINE_PLAN, db_url, make_desk

NOW = 1_800_000_000
STRIPE_SECRET = "whsec_test_stripe_secret"
RAZORPAY_SECRET = "whsec_test_razorpay_secret"
PADDLE_SECRET = "whsec_test_paddle_secret"
ACS_KEY_B64 = base64.b64encode(b"acs-test-signing-key-32-bytes-ok").decode("ascii")


def _sign_stripe(raw: bytes, secret: str = STRIPE_SECRET, ts: int = NOW) -> str:
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def _sign_razorpay(raw: bytes, secret: str = RAZORPAY_SECRET) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _sign_paddle(raw: bytes, secret: str = PADDLE_SECRET, ts: int = NOW) -> str:
    sig = hmac.new(secret.encode(), f"{ts}:".encode() + raw, hashlib.sha256).hexdigest()
    return f"ts={ts};h1={sig}"


class _MockTransport(http.BaseTransport):
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []

    def handle_request(self, request: Any) -> Any:
        body = request.read()
        self.requests.append((request.method, str(request.url), dict(request.headers), body))
        status, payload = self.handler(request.method, str(request.url), dict(request.headers), body)
        content = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        return http.Response(status, headers={"content-type": "application/json"}, content=content)


def _billing_env(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setenv("BILLING_ENABLED", "1")
    monkeypatch.setenv("BILLING_PROVIDER", provider)
    if provider == "stripe":
        monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
        monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", STRIPE_SECRET)
        monkeypatch.setenv("STRIPE_PRICE_ID", "price_pro_123")
    elif provider == "razorpay":
        monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_id")
        monkeypatch.setenv("RAZORPAY_KEY_SECRET", "rzp_test_secret")
        monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", RAZORPAY_SECRET)
        monkeypatch.setenv("RAZORPAY_PLAN_ID", "plan_pro_123")
    elif provider == "paddle":
        monkeypatch.setenv("PADDLE_API_KEY", "pdl_test_key")
        monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", PADDLE_SECRET)
        monkeypatch.setenv("PADDLE_PRICE_ID", "pri_pro_123")
        monkeypatch.setenv("PADDLE_ENV", "sandbox")


def _fast_result() -> dict[str, Any]:
    params, _ = research.parse_plan(OFFLINE_PLAN)
    return research.default_runner(params)


# ---------------------------------------------------------------------- HSTS & public pages


def test_hsts_header_sent_on_https_and_forwarded_proto_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desk = make_desk(tmp_path, monkeypatch)
    for var in ("SAAS_ENABLED", "SAAS_PUBLIC_ORIGIN", "PUBLIC_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    app = create_app(desk.app.state.cfg, allowed_hosts=["127.0.0.1", "desk.example.com"])

    plain = TestClient(app, base_url="http://127.0.0.1").get("/")
    assert "strict-transport-security" not in plain.headers
    assert plain.headers["content-security-policy"] == CSP
    assert plain.headers["x-frame-options"] == "DENY"

    forwarded = TestClient(app, base_url="http://desk.example.com").get(
        "/", headers={"X-Forwarded-Proto": "https"},
    )
    assert forwarded.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
    assert forwarded.headers["content-security-policy"] == CSP
    assert forwarded.headers["x-frame-options"] == "DENY"

    direct_https = TestClient(app, base_url="https://desk.example.com").get("/")
    assert direct_https.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"

    monkeypatch.setenv("PUBLIC_BASE_URL", "https://desk.example.com")
    app_https_origin = create_app(desk.app.state.cfg, allowed_hosts=["127.0.0.1"])
    r = TestClient(app_https_origin, base_url="http://127.0.0.1").get("/")
    assert r.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"


def test_public_pricing_privacy_terms_and_footer_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desk = make_desk(tmp_path, monkeypatch)
    for var in ("SAAS_ENABLED", "BILLING_ENABLED", "SAAS_SUPPORT_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    anon_app = create_app(desk.app.state.cfg, allowed_hosts=["127.0.0.1"])
    anon = TestClient(anon_app, base_url="http://127.0.0.1")

    pricing = anon.get("/pricing")
    assert pricing.status_code == 200
    assert "Pro billing coming soon" in pricing.text
    assert "Free tier is active" in pricing.text
    assert 'id="pricing-upgrade-btn"' not in pricing.text  # never a fake upgrade button when billing is off
    assert "harshkedia600@gmail.com" in pricing.text
    assert "5 saved research plans" in pricing.text and "50 saved research plans" in pricing.text

    privacy = anon.get("/privacy")
    assert privacy.status_code == 200
    assert "dedicated PostgreSQL database" in privacy.text
    assert "harshkedia600@gmail.com" in privacy.text

    terms = anon.get("/terms")
    assert terms.status_code == 200
    assert "14 days" in terms.text and "not investment" in terms.text.lower()
    assert "harshkedia600@gmail.com" in terms.text

    # Footer links present on main pages too.
    for path in ("/", "/lab", "/pricing", "/privacy", "/terms"):
        html = anon.get(path).text
        assert 'href="/pricing"' in html and 'href="/privacy"' in html and 'href="/terms"' in html

    # Custom support email + live billing UI when billing is enabled.
    monkeypatch.setenv("SAAS_SUPPORT_EMAIL", "support@desk.example.com")
    _billing_env(monkeypatch, "stripe")
    paid_desk = make_desk(tmp_path, monkeypatch, db_name="paid-pages")
    live_pricing = paid_desk.client().get("/pricing")
    assert live_pricing.status_code == 200
    assert 'id="pricing-upgrade-btn"' in live_pricing.text
    assert "Pro billing coming soon" not in live_pricing.text
    assert "support@desk.example.com" in paid_desk.client().get("/privacy").text
    assert "support@desk.example.com" in paid_desk.client().get("/terms").text


# ---------------------------------------------------------------------- billing config & webhook HMAC


@pytest.mark.parametrize("env", [
    {},
    {"BILLING_ENABLED": "0", "BILLING_PROVIDER": "stripe", "STRIPE_SECRET_KEY": "sk",
     "STRIPE_WEBHOOK_SECRET": "wh", "STRIPE_PRICE_ID": "pr"},
    {"BILLING_ENABLED": "1", "BILLING_PROVIDER": "unknown"},
    {"BILLING_ENABLED": "1", "BILLING_PROVIDER": "stripe", "STRIPE_SECRET_KEY": "super-secret-val"},
    {"BILLING_ENABLED": "1", "BILLING_PROVIDER": "razorpay", "RAZORPAY_KEY_ID": "id"},
    {"BILLING_ENABLED": "1", "BILLING_PROVIDER": "paddle", "PADDLE_API_KEY": "k",
     "PADDLE_WEBHOOK_SECRET": "w", "PADDLE_PRICE_ID": "p", "PADDLE_ENV": "staging"},
])
def test_billing_config_fails_closed_without_leaking_secrets(
    env: dict[str, str], caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        assert billing.BillingConfig.from_env(env) is None
    assert "super-secret-val" not in caplog.text


def test_webhook_hmac_verification_stripe_razorpay_paddle() -> None:
    body = b'{"id":"evt_1","type":"customer.subscription.updated","data":{"object":{}}}'

    # Stripe: valid, tampered, expired past, expired future, missing
    billing.verify_stripe_signature(body, _sign_stripe(body), STRIPE_SECRET, now=NOW)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_stripe_signature(body + b" ", _sign_stripe(body), STRIPE_SECRET, now=NOW)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_stripe_signature(body, _sign_stripe(body, ts=NOW - 301), STRIPE_SECRET, now=NOW)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_stripe_signature(body, _sign_stripe(body, ts=NOW + 301), STRIPE_SECRET, now=NOW)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_stripe_signature(body, "", STRIPE_SECRET, now=NOW)

    # Razorpay: valid, tampered, missing
    billing.verify_razorpay_signature(body, _sign_razorpay(body), RAZORPAY_SECRET)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_razorpay_signature(body + b"x", _sign_razorpay(body), RAZORPAY_SECRET)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_razorpay_signature(body, "", RAZORPAY_SECRET)

    # Paddle: valid, tampered, expired replay, missing
    billing.verify_paddle_signature(body, _sign_paddle(body), PADDLE_SECRET, now=NOW)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_paddle_signature(body + b"!", _sign_paddle(body), PADDLE_SECRET, now=NOW)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_paddle_signature(body, _sign_paddle(body, ts=NOW - 301), PADDLE_SECRET, now=NOW)
    with pytest.raises(billing.WebhookSignatureError):
        billing.verify_paddle_signature(body, "", PADDLE_SECRET, now=NOW)

    # Signature is checked BEFORE JSON parsing: invalid JSON + bad sig raises WebhookSignatureError, not JSON error.
    cfg = billing.BillingConfig(
        provider="stripe", webhook_secret=STRIPE_SECRET, stripe_secret_key="sk", stripe_price_id="pr",
    )
    with pytest.raises(billing.WebhookSignatureError):
        billing.parse_webhook(cfg, b"not-json{", {"Stripe-Signature": "t=1800000000,v1=deadbeef"}, now=NOW)


@pytest.mark.parametrize("provider", ["stripe", "razorpay", "paddle"])
def test_billing_checkout_portal_cancel_and_webhook_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    _billing_env(monkeypatch, provider)

    def handler(method: str, url: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, Any]]:
        if provider == "stripe":
            if url.endswith("/v1/checkout/sessions"):
                form = parse_qs(body.decode())
                assert form["line_items[0][price]"] == ["price_pro_123"]
                return 200, {"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"}
            if url.endswith("/v1/billing_portal/sessions"):
                return 200, {"url": "https://billing.stripe.com/p/session/bps_1"}
            if "/v1/subscriptions/" in url:
                return 200, {"id": "sub_stripe_1", "cancel_at_period_end": True}
        elif provider == "razorpay":
            if url.endswith("/v1/subscriptions"):
                return 200, {"id": "sub_rzp_1", "short_url": "https://rzp.io/i/sub_rzp_1"}
            if url.endswith("/cancel"):
                return 200, {"id": "sub_rzp_1", "status": "active"}
        else:
            if url.endswith("/transactions"):
                return 200, {"data": {"id": "txn_1", "checkout": {"url": "https://sandbox-checkout.paddle.com/t/1"}}}
            if url.endswith("/portal-sessions"):
                return 200, {"data": {"urls": {"general": {"overview": "https://sandbox-customer.paddle.com/p/1"}}}}
            if url.endswith("/cancel"):
                return 200, {"data": {"id": "sub_pdl_1", "status": "active"}}
        return 404, {"error": "unexpected"}

    transport = _MockTransport(handler)
    desk = make_desk(
        tmp_path, monkeypatch, db_name=f"bill-{provider}",
        billing_transport=transport, billing_clock=lambda: NOW,
    )
    alice, ah = desk.signed_in("alice")
    account_id = desk.app.state.saas.store.upsert_account(desk.issuer, "dev|alice")

    # Checkout requires auth + Origin + CSRF.
    assert desk.client().post("/api/billing/checkout", json={}).status_code == 403
    assert alice.post("/api/billing/checkout", json={}, headers={"Origin": desk.origin}).status_code == 403
    checkout = alice.post("/api/billing/checkout", json={}, headers=ah)
    assert checkout.status_code == 200
    assert checkout.json()["checkout_url"].startswith("https://")

    # Wrong provider webhook is rejected cleanly.
    other = "paddle" if provider != "paddle" else "stripe"
    assert desk.client().post(f"/api/billing/webhook/{other}", content=b"{}").status_code == 404

    # Signed activation webhook upgrades account to Pro (no Origin/CSRF headers needed).
    if provider == "stripe":
        ev = {
            "id": "evt_act_1", "type": "customer.subscription.created",
            "data": {"object": {
                "id": "sub_stripe_1", "customer": "cus_stripe_1", "status": "active",
                "current_period_end": NOW + 30 * 86400, "cancel_at_period_end": False,
                "metadata": {"account_id": account_id},
            }},
        }
        raw = json.dumps(ev).encode()
        wh_headers = {"Stripe-Signature": _sign_stripe(raw)}
    elif provider == "razorpay":
        ev = {
            "event": "subscription.activated",
            "payload": {"subscription": {"entity": {
                "id": "sub_rzp_1", "customer_id": "cust_rzp_1", "current_end": NOW + 30 * 86400,
                "notes": {"account_id": account_id},
            }}},
        }
        raw = json.dumps(ev).encode()
        wh_headers = {"X-Razorpay-Signature": _sign_razorpay(raw), "X-Razorpay-Event-Id": "evt_rzp_1"}
    else:
        ev = {
            "event_id": "evt_pdl_1", "event_type": "subscription.activated",
            "data": {
                "id": "sub_pdl_1", "customer_id": "ctm_pdl_1", "status": "active",
                "current_billing_period": {"ends_at": "2027-02-15T00:00:00Z"},
                "custom_data": {"account_id": account_id},
            },
        }
        raw = json.dumps(ev).encode()
        wh_headers = {"Paddle-Signature": _sign_paddle(raw)}

    # Tampered signature rejected before processing.
    bad = desk.client().post(f"/api/billing/webhook/{provider}", content=raw + b" ", headers=wh_headers)
    assert bad.status_code == 400

    ok = desk.client().post(f"/api/billing/webhook/{provider}", content=raw, headers=wh_headers)
    assert ok.status_code == 200 and ok.json() == {"ok": True, "duplicate": False, "applied": True}

    # Replay of same event_id is strictly idempotent.
    dup = desk.client().post(f"/api/billing/webhook/{provider}", content=raw, headers=wh_headers)
    assert dup.status_code == 200 and dup.json() == {"ok": True, "duplicate": True, "applied": False}

    # /api/account reflects Pro entitlements.
    acct = alice.get("/api/account").json()
    assert acct["billing"]["enabled"] is True and acct["billing"]["provider"] == provider
    assert acct["billing"]["plan"] == "pro" and acct["billing"]["status"] == "active"
    assert acct["billing"]["limits"] == {
        "max_records": 50, "max_schedules": 25, "runs_per_hour": 120, "email_digest": True,
    }

    # Portal (Stripe & Paddle) or clean 400 (Razorpay).
    portal = alice.post("/api/billing/portal", json={}, headers=ah)
    if provider == "razorpay":
        assert portal.status_code == 400
    else:
        assert portal.status_code == 200 and portal.json()["portal_url"].startswith("https://")

    # Cancel at period end keeps Pro active until period ends.
    cancel = alice.post("/api/billing/cancel", json={}, headers=ah)
    assert cancel.status_code == 200 and cancel.json()["billing"]["cancel_at_period_end"] is True

    # Export includes subscription summary; confirmed delete removes subscription rows.
    exported = alice.get("/api/account/export").json()
    assert exported["subscription"]["plan"] == "pro" and exported["subscription"]["provider"] == provider
    assert alice.post("/api/account/delete", json={"confirm": "DELETE"}, headers=ah).status_code == 200
    assert desk.app.state.saas.store.get_subscription(account_id)["plan"] == "free"


# ---------------------------------------------------------------------- server-enforced Free vs Pro caps


def test_server_enforced_free_vs_pro_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _billing_env(monkeypatch, "stripe")
    cached = _fast_result()
    desk = make_desk(
        tmp_path, monkeypatch, db_name="limits",
        runner=lambda _params: cached, billing_clock=lambda: NOW,
    )
    alice, ah = desk.signed_in("alice")
    account_id = desk.app.state.saas.store.upsert_account(desk.issuer, "dev|alice")

    # Free: 5 saved research records cap.
    rec_ids = []
    for i in range(5):
        r = alice.post("/api/research", json={"name": f"Plan {i}", "plan": OFFLINE_PLAN}, headers=ah)
        assert r.status_code == 201, r.text
        rec_ids.append(r.json()["record"]["id"])
    sixth = alice.post("/api/research", json={"name": "Plan 6", "plan": OFFLINE_PLAN}, headers=ah)
    assert sixth.status_code == 409

    # Free: 1 active scheduled refresh cap (pausing first allows activating second).
    assert alice.post(f"/api/research/{rec_ids[0]}/schedule", json={"every_hours": 24, "paused": False},
                      headers=ah).status_code == 200
    assert alice.post(f"/api/research/{rec_ids[1]}/schedule", json={"every_hours": 24, "paused": False},
                      headers=ah).status_code == 409
    assert alice.post(f"/api/research/{rec_ids[0]}/schedule", json={"every_hours": 24, "paused": True},
                      headers=ah).status_code == 200
    assert alice.post(f"/api/research/{rec_ids[1]}/schedule", json={"every_hours": 24, "paused": False},
                      headers=ah).status_code == 200

    # Free: 30 simulations/hr cap (5 saves already spent 5; next 25 reruns pass, 31st returns 429).
    for _ in range(25):
        assert alice.post(f"/api/research/{rec_ids[0]}/rerun", json={}, headers=ah).status_code == 200
    assert alice.post(f"/api/research/{rec_ids[0]}/rerun", json={}, headers=ah).status_code == 429

    # Upgrade to Pro via signed webhook -> 6th record, 2nd schedule, and 31st+ hourly runs now succeed.
    ev = {
        "id": "evt_pro_up", "type": "customer.subscription.created",
        "data": {"object": {
            "id": "sub_pro_1", "customer": "cus_pro_1", "status": "active",
            "current_period_end": NOW + 30 * 86400, "metadata": {"account_id": account_id},
        }},
    }
    raw = json.dumps(ev).encode()
    assert desk.client().post("/api/billing/webhook/stripe", content=raw,
                              headers={"Stripe-Signature": _sign_stripe(raw)}).status_code == 200

    assert alice.post("/api/research", json={"name": "Plan 6 Pro", "plan": OFFLINE_PLAN}, headers=ah).status_code == 201
    assert alice.post(f"/api/research/{rec_ids[0]}/schedule", json={"every_hours": 24, "paused": False},
                      headers=ah).status_code == 200
    assert alice.post(f"/api/research/{rec_ids[0]}/rerun", json={}, headers=ah).status_code == 200

    # Downgrade via subscription.deleted -> Free limits enforced again.
    ev_down = {
        "id": "evt_pro_del", "type": "customer.subscription.deleted",
        "data": {"object": {"id": "sub_pro_1", "customer": "cus_pro_1", "status": "canceled"}},
    }
    raw_down = json.dumps(ev_down).encode()
    assert desk.client().post("/api/billing/webhook/stripe", content=raw_down,
                              headers={"Stripe-Signature": _sign_stripe(raw_down)}).status_code == 200
    assert alice.post(
        "/api/research", json={"name": "Plan 7 Free", "plan": OFFLINE_PLAN}, headers=ah,
    ).status_code == 409


# ---------------------------------------------------------------------- v2 -> v3 migration


def test_v2_database_upgrades_to_v3_preserving_data(tmp_path: Path) -> None:
    import sqlalchemy as sa

    from trading_system.saas import store as store_module

    store = Store(db_url(tmp_path, "v2_to_v3"))
    with store.tx() as conn:
        store_module.schema_version.create(conn)
        conn.execute(store_module.schema_version.insert().values(version=2))
        legacy = sa.MetaData()
        skip_tables = {"td_schema_version", "saas_subscriptions", "saas_billing_events"}
        for table in store_module.metadata.sorted_tables:
            if table.name in skip_tables:
                continue
            drop = {"notification_email", "email_digest_enabled"} if table.name == "td_preferences" else set()
            cols = [c._copy() for c in table.columns if c.name not in drop]
            sa.Table(table.name, legacy, *cols)
        legacy.create_all(conn)
        conn.execute(sa.text(
            "INSERT INTO td_accounts (id, issuer, subject, product, created_at, last_seen_at) "
            "VALUES ('acc-1', 'https://idp.test', 'sub-1', 'trading-desk', 100, 100)"
        ))
        conn.execute(sa.text(
            "INSERT INTO td_preferences (account_id, onboarded, default_market, default_range, metrics_opt_in, "
            "updated_at) VALUES ('acc-1', TRUE, 'IN', '5y', FALSE, 100)"
        ))

    assert store.migrate() == store_module.SCHEMA_VERSION == 3
    assert store.migrate() == 3  # idempotent
    prefs = store.get_preferences("acc-1")
    assert prefs == {
        "onboarded": True, "default_market": "IN", "default_range": "5y",
        "metrics_opt_in": False, "notification_email": None, "email_digest_enabled": False,
    }
    assert store.get_subscription("acc-1")["plan"] == "free"


# ---------------------------------------------------------------------- outbound transactional email


@pytest.mark.parametrize("env", [
    {},
    {"EMAIL_PROVIDER": "unknown", "EMAIL_FROM": "noreply@desk.test"},
    {"EMAIL_PROVIDER": "acs", "EMAIL_FROM": "noreply@desk.test",
     "ACS_EMAIL_CONNECTION_STRING": "endpoint=http://insecure;accesskey=not-base64!!!"},
    {"EMAIL_PROVIDER": "resend", "EMAIL_FROM": "bad-email", "RESEND_API_KEY": "re_secret_123"},
    {"EMAIL_PROVIDER": "smtp", "EMAIL_FROM": "noreply@desk.test", "SMTP_HOST": "mail.test",
     "SMTP_PORT": "bad", "SMTP_USERNAME": "u", "SMTP_PASSWORD": "smtp-secret-value"},
])
def test_email_config_fails_closed_without_leaking_secrets(
    env: dict[str, str], caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        assert email.EmailConfig.from_env(env) is None
    assert "re_secret_123" not in caplog.text and "smtp-secret-value" not in caplog.text


def test_acs_hmac_signing_resend_and_smtp_delivery() -> None:
    # 1. Azure Communication Services HMAC-SHA256 verification
    acs_cfg = email.EmailConfig.from_env({
        "EMAIL_PROVIDER": "acs",
        "EMAIL_FROM": "Trading Desk <noreply@desk.example.com>",
        "ACS_EMAIL_CONNECTION_STRING": f"endpoint=https://desk-acs.communication.azure.com/;accesskey={ACS_KEY_B64}",
    })
    assert acs_cfg is not None
    acs_transport = _MockTransport(lambda *_args: (202, {"id": "op-1", "status": "Running"}))
    acs_sender = email.EmailSender(acs_cfg, transport=acs_transport, clock=lambda: float(NOW))
    assert acs_sender.send("alice@example.com", "Refresh ready", "Net +4.2%", "<p>Net +4.2%</p>")["status"] == 202
    method, url, headers, raw = acs_transport.requests[0]
    assert method == "POST" and url == "https://desk-acs.communication.azure.com/emails:send?api-version=2023-03-31"
    lower_headers = {k.lower(): v for k, v in headers.items()}
    expected_hash = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
    assert lower_headers["x-ms-content-sha256"] == expected_hash
    string_to_sign = (
        f"POST\n/emails:send?api-version=2023-03-31\n"
        f"{lower_headers['x-ms-date']};desk-acs.communication.azure.com;{expected_hash}"
    )
    expected_sig = base64.b64encode(
        hmac.new(base64.b64decode(ACS_KEY_B64), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    assert lower_headers["authorization"] == (
        f"HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature={expected_sig}"
    )
    sent_json = json.loads(raw.decode())
    assert sent_json["senderAddress"] == "noreply@desk.example.com"
    assert sent_json["recipients"]["to"] == [{"address": "alice@example.com"}]

    # 2. Resend API delivery
    resend_cfg = email.EmailConfig.from_env({
        "EMAIL_PROVIDER": "resend",
        "EMAIL_FROM": "Trading Desk <noreply@desk.example.com>",
        "RESEND_API_KEY": "re_test_key",
    })
    assert resend_cfg is not None
    resend_transport = _MockTransport(lambda *_args: (200, {"id": "em_123"}))
    resend_sender = email.EmailSender(resend_cfg, transport=resend_transport)
    assert resend_sender.send("alice@example.com", "Subject", "Body text")["provider"] == "resend"
    rm, ru, rh, rb = resend_transport.requests[0]
    assert rm == "POST" and ru == "https://api.resend.com/emails"
    assert {k.lower(): v for k, v in rh.items()}["authorization"] == "Bearer re_test_key"
    assert json.loads(rb.decode())["to"] == ["alice@example.com"]

    # 3. SMTP STARTTLS delivery
    smtp_cfg = email.EmailConfig.from_env({
        "EMAIL_PROVIDER": "smtp",
        "EMAIL_FROM": "noreply@desk.example.com",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_PORT": "587",
        "SMTP_USERNAME": "mailer",
        "SMTP_PASSWORD": "pw",
        "SMTP_TLS": "1",
    })
    assert smtp_cfg is not None
    events: list[str] = []

    class _FakeSmtp:
        def __init__(self, host: str, port: int, timeout: float = 15.0) -> None:
            events.append(f"connect:{host}:{port}")

        def __enter__(self) -> _FakeSmtp:
            return self

        def __exit__(self, *_a: Any) -> None:
            events.append("close")

        def starttls(self, **_kw: Any) -> None:
            events.append("starttls")

        def login(self, user: str, pwd: str) -> None:
            events.append(f"login:{user}")

        def send_message(self, msg: Any) -> None:
            events.append(f"send:{msg['To']}:{msg['Subject']}")

    smtp_sender = email.EmailSender(smtp_cfg, smtp_factory=_FakeSmtp)
    assert smtp_sender.send("alice@example.com", "Hello\r\nInjected", "Body")["provider"] == "smtp"
    assert events == [
        "connect:smtp.example.com:587", "starttls", "login:mailer",
        "send:alice@example.com:Hello Injected", "close",
    ]


def test_scheduled_refresh_digest_pro_gating_resilience_and_test_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = {"t": NOW}
    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("EMAIL_FROM", "Trading Desk <noreply@desk.example.com>")
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    _billing_env(monkeypatch, "stripe")

    sent_emails: list[dict[str, Any]] = []
    fail_delivery = {"on": False}

    def email_handler(method: str, url: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, Any]]:
        if fail_delivery["on"]:
            return 503, {"error": "down"}
        sent_emails.append(json.loads(body.decode()))
        return 200, {"id": f"em_{len(sent_emails)}"}

    cached = _fast_result()
    desk = make_desk(
        tmp_path, monkeypatch, db_name="email-digest",
        store=Store(db_url(tmp_path, "email-digest"), clock=lambda: now["t"]),
        runner=lambda _p: cached,
        email_transport=_MockTransport(email_handler),
        billing_clock=lambda: now["t"],
    )
    store: Store = desk.app.state.saas.store
    notifier = desk.app.state.saas.notifier
    assert notifier is not None

    alice, ah = desk.signed_in("alice")
    account_id = store.upsert_account(desk.issuer, "dev|alice")

    # Invalid email rejected; valid email + digest opt-in saved and exported.
    assert alice.post("/api/account/preferences", json={"notification_email": "not-an-email"},
                      headers=ah).status_code == 400
    assert alice.post(
        "/api/account/preferences",
        json={"notification_email": "alice@example.com", "email_digest_enabled": True},
        headers=ah,
    ).status_code == 200
    assert alice.get("/api/account/export").json()["preferences"]["notification_email"] == "alice@example.com"

    # Free user under BILLING_ENABLED=1: /api/email/test blocked (403) and refresh digest skipped.
    assert alice.post("/api/email/test", json={}, headers=ah).status_code == 403
    rec_id = alice.post("/api/research", json={"name": "Digest plan", "plan": OFFLINE_PLAN},
                        headers=ah).json()["record"]["id"]
    assert alice.post(f"/api/research/{rec_id}/schedule", json={"every_hours": 24, "paused": False},
                      headers=ah).status_code == 200
    now["t"] += 24 * 3600 + 1
    assert research.refresh_due(store, runner=lambda _p: cached, notifier=notifier) == 1
    assert sent_emails == []  # gated to Pro when billing is enabled

    # Upgrade to Pro -> refresh digest delivered on completion and on failure pause, and test endpoint rate-limited.
    ev = {
        "id": "evt_email_pro", "type": "customer.subscription.created",
        "data": {"object": {
            "id": "sub_em_1", "customer": "cus_em_1", "status": "active",
            "current_period_end": now["t"] + 30 * 86400, "metadata": {"account_id": account_id},
        }},
    }
    raw = json.dumps(ev).encode()
    assert desk.client().post("/api/billing/webhook/stripe", content=raw,
                              headers={"Stripe-Signature": _sign_stripe(raw, ts=now["t"])}).status_code == 200

    now["t"] += 24 * 3600 + 1
    assert research.refresh_due(store, runner=lambda _p: cached, notifier=notifier) == 1
    assert len(sent_emails) == 1
    assert sent_emails[0]["to"] == ["alice@example.com"]
    assert "Refreshed: Digest plan" in sent_emails[0]["subject"]

    # Delivery failure NEVER breaks refresh recording or inbox writes!
    fail_delivery["on"] = True
    now["t"] += 24 * 3600 + 1
    runs_before = len(store.get_record(account_id, rec_id)["runs"])
    assert research.refresh_due(store, runner=lambda _p: cached, notifier=notifier) == 1
    assert len(store.get_record(account_id, rec_id)["runs"]) == runs_before + 1
    fail_delivery["on"] = False

    # Repeated failures auto-pause after 3 and send one pause digest email.
    from trading_system.ui.backtest_lab import LabDataUnavailable

    def failing(_p: Any) -> dict[str, Any]:
        raise LabDataUnavailable("RELIANCE.NS")

    sent_before_fail = len(sent_emails)
    for _ in range(3):
        now["t"] += 24 * 3600 + 1
        assert research.refresh_due(store, runner=failing, notifier=notifier) == 1
    assert len(sent_emails) == sent_before_fail + 1
    assert "Refresh paused: Digest plan" in sent_emails[-1]["subject"]

    # Re-sign in (clock advanced several days past the 12-hour session) and verify /api/email/test rate limit (3/hr).
    alice, ah = desk.signed_in("alice")
    for _ in range(3):
        r = alice.post("/api/email/test", json={}, headers=ah)
        assert r.status_code == 200 and r.json()["sent_to"] == "alice@example.com"
    assert alice.post("/api/email/test", json={}, headers=ah).status_code == 429
