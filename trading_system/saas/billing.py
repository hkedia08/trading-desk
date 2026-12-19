"""Pluggable commercial billing (Stripe, Razorpay, Paddle) and server-enforced entitlements.

Billing is off by default unless ``BILLING_ENABLED=1`` *and* every required variable for the selected
``BILLING_PROVIDER`` is present and valid. Partial or invalid configuration fails closed and logs only
variable names, never secret values. Webhook signatures are verified over raw request bytes with stdlib
HMAC-SHA256 before any JSON is parsed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from .oidc import http

log = logging.getLogger("trading_system.saas")

PROVIDERS = frozenset({"stripe", "razorpay", "paddle"})
PRO_ACTIVE_STATUSES = frozenset({"active", "trialing"})
WEBHOOK_TOLERANCE_S = 300
MAX_WEBHOOK_BODY = 256 * 1024
HTTP_TIMEOUT_S = 15.0

PROVIDER_VARS: dict[str, tuple[str, ...]] = {
    "stripe": ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_ID"),
    "razorpay": ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "RAZORPAY_PLAN_ID"),
    "paddle": ("PADDLE_API_KEY", "PADDLE_WEBHOOK_SECRET", "PADDLE_PRICE_ID"),
}


class BillingError(Exception):
    """Safe customer-facing billing error. Never includes provider secrets or raw credentials."""


class WebhookSignatureError(BillingError):
    """Invalid, missing or expired webhook signature."""


@dataclass(frozen=True)
class Entitlements:
    plan: str
    max_records: int
    max_schedules: int
    runs_per_hour: int
    email_digest: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_records": self.max_records,
            "max_schedules": self.max_schedules,
            "runs_per_hour": self.runs_per_hour,
            "email_digest": self.email_digest,
        }


DEFAULT_LIMITS = Entitlements(plan="free", max_records=50, max_schedules=50, runs_per_hour=30, email_digest=True)
FREE_LIMITS = Entitlements(plan="free", max_records=5, max_schedules=1, runs_per_hour=30, email_digest=False)
PRO_LIMITS = Entitlements(plan="pro", max_records=50, max_schedules=25, runs_per_hour=120, email_digest=True)


def is_pro(subscription: Mapping[str, Any] | None) -> bool:
    if not subscription:
        return False
    return subscription.get("plan") == "pro" and subscription.get("status") in PRO_ACTIVE_STATUSES


def entitlements_for(billing_enabled: bool, subscription: Mapping[str, Any] | None) -> Entitlements:
    if not billing_enabled:
        return DEFAULT_LIMITS
    return PRO_LIMITS if is_pro(subscription) else FREE_LIMITS


@dataclass(frozen=True)
class BillingConfig:
    provider: str
    webhook_secret: str
    # Stripe
    stripe_secret_key: str = ""
    stripe_price_id: str = ""
    # Razorpay
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_plan_id: str = ""
    # Paddle
    paddle_api_key: str = ""
    paddle_price_id: str = ""
    paddle_env: str = "live"

    @property
    def paddle_api_base(self) -> str:
        return "https://sandbox-api.paddle.com" if self.paddle_env == "sandbox" else "https://api.paddle.com"

    @property
    def portal_supported(self) -> bool:
        return self.provider in ("stripe", "paddle")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> BillingConfig | None:
        """``None`` unless ``BILLING_ENABLED=1`` and the chosen provider is completely, validly configured."""
        if env.get("BILLING_ENABLED", "").strip() != "1":
            return None
        provider = env.get("BILLING_PROVIDER", "").strip().lower()
        if provider not in PROVIDERS:
            log.warning(
                "Billing stays disabled: missing or invalid settings: BILLING_PROVIDER (stripe|razorpay|paddle)"
            )
            return None
        problems = [name for name in PROVIDER_VARS[provider] if not env.get(name, "").strip()]
        paddle_env = (env.get("PADDLE_ENV", "live").strip().lower() or "live")
        if provider == "paddle" and paddle_env not in ("live", "sandbox"):
            problems.append("PADDLE_ENV (live|sandbox)")
        if problems:
            log.warning("Billing stays disabled: missing or invalid settings: %s", ", ".join(problems))
            return None
        if provider == "stripe":
            return cls(
                provider="stripe",
                webhook_secret=env["STRIPE_WEBHOOK_SECRET"].strip(),
                stripe_secret_key=env["STRIPE_SECRET_KEY"].strip(),
                stripe_price_id=env["STRIPE_PRICE_ID"].strip(),
            )
        if provider == "razorpay":
            return cls(
                provider="razorpay",
                webhook_secret=env["RAZORPAY_WEBHOOK_SECRET"].strip(),
                razorpay_key_id=env["RAZORPAY_KEY_ID"].strip(),
                razorpay_key_secret=env["RAZORPAY_KEY_SECRET"].strip(),
                razorpay_plan_id=env["RAZORPAY_PLAN_ID"].strip(),
            )
        return cls(
            provider="paddle",
            webhook_secret=env["PADDLE_WEBHOOK_SECRET"].strip(),
            paddle_api_key=env["PADDLE_API_KEY"].strip(),
            paddle_price_id=env["PADDLE_PRICE_ID"].strip(),
            paddle_env=paddle_env,
        )


@dataclass(frozen=True)
class WebhookEvent:
    provider: str
    event_id: str
    event_type: str
    apply_update: bool
    account_id: str | None = None
    provider_customer_id: str | None = None
    provider_subscription_id: str | None = None
    plan: str = "free"
    status: str = "inactive"
    current_period_end: int | None = None
    cancel_at_period_end: bool = False


def _now() -> int:
    return int(time.time())


def _safe_https_url(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise BillingError(f"Payment provider did not return a valid {label} URL.")
    parsed = urlsplit(value.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise BillingError(f"Payment provider returned an untrusted {label} URL.")
    return value.strip()


def _parse_iso_epoch(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return int(datetime.fromisoformat(raw).timestamp())
    except ValueError:
        return None


# ------------------------------------------------------------------ webhook HMAC verification


def verify_stripe_signature(
    raw_body: bytes,
    header: str,
    secret: str,
    *,
    now: int | None = None,
    tolerance_s: int = WEBHOOK_TOLERANCE_S,
) -> None:
    """Verify Stripe ``Stripe-Signature: t=...,v1=...`` HMAC-SHA256 over raw bytes within ±300s."""
    if not header or not secret:
        raise WebhookSignatureError("Missing Stripe signature.")
    ts_str: str | None = None
    v1_sigs: list[str] = []
    for part in header.split(","):
        key, sep, val = part.strip().partition("=")
        if not sep:
            continue
        if key == "t":
            ts_str = val.strip()
        elif key == "v1":
            v1_sigs.append(val.strip().lower())
    if ts_str is None or not v1_sigs:
        raise WebhookSignatureError("Malformed Stripe signature header.")
    try:
        ts = int(ts_str)
    except ValueError as exc:
        raise WebhookSignatureError("Invalid Stripe signature timestamp.") from exc
    current = _now() if now is None else now
    if abs(current - ts) > tolerance_s:
        raise WebhookSignatureError("Stripe webhook timestamp outside allowed window.")
    signed = f"{ts}.".encode() + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in v1_sigs):
        raise WebhookSignatureError("Invalid Stripe webhook signature.")


def verify_razorpay_signature(raw_body: bytes, header: str, secret: str) -> None:
    """Verify Razorpay ``X-Razorpay-Signature`` HMAC-SHA256 over raw request bytes."""
    sig = (header or "").strip().lower()
    if not sig or not secret:
        raise WebhookSignatureError("Missing Razorpay signature.")
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise WebhookSignatureError("Invalid Razorpay webhook signature.")


def verify_paddle_signature(
    raw_body: bytes,
    header: str,
    secret: str,
    *,
    now: int | None = None,
    tolerance_s: int = WEBHOOK_TOLERANCE_S,
) -> None:
    """Verify Paddle ``Paddle-Signature: ts=...;h1=...`` HMAC-SHA256 over raw bytes within ±300s."""
    if not header or not secret:
        raise WebhookSignatureError("Missing Paddle signature.")
    ts_str: str | None = None
    h1_sigs: list[str] = []
    for part in header.split(";"):
        key, sep, val = part.strip().partition("=")
        if not sep:
            continue
        if key == "ts":
            ts_str = val.strip()
        elif key == "h1":
            h1_sigs.append(val.strip().lower())
    if ts_str is None or not h1_sigs:
        raise WebhookSignatureError("Malformed Paddle signature header.")
    try:
        ts = int(ts_str)
    except ValueError as exc:
        raise WebhookSignatureError("Invalid Paddle signature timestamp.") from exc
    current = _now() if now is None else now
    if abs(current - ts) > tolerance_s:
        raise WebhookSignatureError("Paddle webhook timestamp outside allowed window.")
    signed = f"{ts}:".encode() + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in h1_sigs):
        raise WebhookSignatureError("Invalid Paddle webhook signature.")


def _header(headers: Mapping[str, str], name: str) -> str:
    lower = name.lower()
    for k, v in headers.items():
        if k.lower() == lower:
            return v
    return ""


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parse_stripe_event(data: dict[str, Any]) -> WebhookEvent:
    event_id = str(data.get("id") or "").strip()
    event_type = str(data.get("type") or "").strip()
    if not event_id or not event_type:
        raise BillingError("Missing Stripe event id or type.")
    obj = _as_dict(data.get("data")).get("object")
    if not isinstance(obj, dict):
        return WebhookEvent(provider="stripe", event_id=event_id, event_type=event_type, apply_update=False)
    meta = _as_dict(obj.get("metadata"))
    account_id = str(obj.get("client_reference_id") or meta.get("account_id") or "").strip() or None
    customer_id = str(obj.get("customer") or "").strip() or None
    if event_type == "checkout.session.completed":
        sub_id = str(obj.get("subscription") or "").strip() or None
        paid = obj.get("payment_status") in ("paid", "no_payment_required") or obj.get("mode") == "subscription"
        return WebhookEvent(
            provider="stripe", event_id=event_id, event_type=event_type, apply_update=paid,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="pro" if paid else "free", status="active" if paid else "incomplete",
        )
    if event_type in ("customer.subscription.created", "customer.subscription.updated"):
        sub_id = str(obj.get("id") or "").strip() or None
        st = str(obj.get("status") or "inactive").strip().lower()
        period_end = _parse_iso_epoch(obj.get("current_period_end"))
        if period_end is None:
            items = ((obj.get("items") or {}).get("data") or [])
            if isinstance(items, list) and items and isinstance(items[0], dict):
                period_end = _parse_iso_epoch(items[0].get("current_period_end"))
        return WebhookEvent(
            provider="stripe", event_id=event_id, event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="pro" if st in PRO_ACTIVE_STATUSES else "free", status=st[:32],
            current_period_end=period_end, cancel_at_period_end=bool(obj.get("cancel_at_period_end", False)),
        )
    if event_type == "customer.subscription.deleted":
        sub_id = str(obj.get("id") or "").strip() or None
        return WebhookEvent(
            provider="stripe", event_id=event_id, event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="free", status="canceled",
            current_period_end=_parse_iso_epoch(obj.get("current_period_end")), cancel_at_period_end=False,
        )
    if event_type == "invoice.payment_failed":
        sub_id = str(obj.get("subscription") or "").strip() or None
        return WebhookEvent(
            provider="stripe", event_id=event_id, event_type=event_type, apply_update=bool(sub_id or customer_id),
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="free", status="past_due",
        )
    if event_type in ("invoice.paid", "invoice.payment_succeeded"):
        sub_id = str(obj.get("subscription") or "").strip() or None
        lines = ((obj.get("lines") or {}).get("data") or [])
        period_end = None
        if isinstance(lines, list) and lines and isinstance(lines[0], dict):
            period_end = _parse_iso_epoch((lines[0].get("period") or {}).get("end"))
        return WebhookEvent(
            provider="stripe", event_id=event_id, event_type=event_type, apply_update=bool(sub_id or customer_id),
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="pro", status="active", current_period_end=period_end,
        )
    return WebhookEvent(provider="stripe", event_id=event_id, event_type=event_type, apply_update=False)


def _parse_razorpay_event(data: dict[str, Any], headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
    event_type = str(data.get("event") or "").strip()
    if not event_type:
        raise BillingError("Missing Razorpay event type.")
    event_id = (_header(headers, "x-razorpay-event-id").strip() or str(data.get("id") or "").strip()
                or f"rzp:{hashlib.sha256(raw_body).hexdigest()[:40]}")
    sub = _as_dict(_as_dict(data.get("payload")).get("subscription")).get("entity")
    if not isinstance(sub, dict):
        return WebhookEvent(provider="razorpay", event_id=event_id[:128], event_type=event_type, apply_update=False)
    notes = _as_dict(sub.get("notes"))
    account_id = str(notes.get("account_id") or "").strip() or None
    sub_id = str(sub.get("id") or "").strip() or None
    customer_id = str(sub.get("customer_id") or "").strip() or None
    period_end = _parse_iso_epoch(sub.get("current_end") or sub.get("charge_at"))
    if event_type in ("subscription.authenticated", "subscription.activated", "subscription.charged",
                      "subscription.resumed"):
        return WebhookEvent(
            provider="razorpay", event_id=event_id[:128], event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="pro", status="active", current_period_end=period_end, cancel_at_period_end=False,
        )
    if event_type in ("subscription.pending", "subscription.halted"):
        return WebhookEvent(
            provider="razorpay", event_id=event_id[:128], event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="free", status="past_due", current_period_end=period_end,
        )
    if event_type in ("subscription.cancelled", "subscription.completed", "subscription.expired"):
        return WebhookEvent(
            provider="razorpay", event_id=event_id[:128], event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="free", status="canceled", current_period_end=period_end, cancel_at_period_end=False,
        )
    if event_type == "subscription.paused":
        return WebhookEvent(
            provider="razorpay", event_id=event_id[:128], event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="free", status="paused", current_period_end=period_end,
        )
    return WebhookEvent(provider="razorpay", event_id=event_id[:128], event_type=event_type, apply_update=False)


def _parse_paddle_event(data: dict[str, Any]) -> WebhookEvent:
    event_id = str(data.get("event_id") or "").strip()
    event_type = str(data.get("event_type") or "").strip()
    if not event_id or not event_type:
        raise BillingError("Missing Paddle event_id or event_type.")
    obj = data.get("data")
    if not isinstance(obj, dict):
        return WebhookEvent(provider="paddle", event_id=event_id[:128], event_type=event_type, apply_update=False)
    custom = _as_dict(obj.get("custom_data"))
    account_id = str(custom.get("account_id") or "").strip() or None
    customer_id = str(obj.get("customer_id") or "").strip() or None
    period = _as_dict(obj.get("current_billing_period"))
    period_end = _parse_iso_epoch(period.get("ends_at"))
    sched = _as_dict(obj.get("scheduled_change"))
    cancel_end = sched.get("action") == "cancel"
    if event_type in ("subscription.created", "subscription.activated", "subscription.updated", "subscription.resumed"):
        sub_id = str(obj.get("id") or "").strip() or None
        st = str(obj.get("status") or "inactive").strip().lower()
        return WebhookEvent(
            provider="paddle", event_id=event_id[:128], event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="pro" if st in PRO_ACTIVE_STATUSES else "free", status=st[:32],
            current_period_end=period_end, cancel_at_period_end=cancel_end,
        )
    if event_type == "subscription.canceled":
        sub_id = str(obj.get("id") or "").strip() or None
        return WebhookEvent(
            provider="paddle", event_id=event_id[:128], event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="free", status="canceled", current_period_end=period_end, cancel_at_period_end=False,
        )
    if event_type in ("subscription.past_due", "subscription.paused"):
        sub_id = str(obj.get("id") or "").strip() or None
        st = "past_due" if event_type == "subscription.past_due" else "paused"
        return WebhookEvent(
            provider="paddle", event_id=event_id[:128], event_type=event_type, apply_update=True,
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="free", status=st, current_period_end=period_end, cancel_at_period_end=cancel_end,
        )
    if event_type == "transaction.completed":
        sub_id = str(obj.get("subscription_id") or "").strip() or None
        return WebhookEvent(
            provider="paddle", event_id=event_id[:128], event_type=event_type, apply_update=bool(sub_id),
            account_id=account_id, provider_customer_id=customer_id, provider_subscription_id=sub_id,
            plan="pro", status="active", current_period_end=period_end,
        )
    return WebhookEvent(provider="paddle", event_id=event_id[:128], event_type=event_type, apply_update=False)


def parse_webhook(
    cfg: BillingConfig,
    raw_body: bytes,
    headers: Mapping[str, str],
    *,
    now: int | None = None,
) -> WebhookEvent:
    """Verify HMAC signature over ``raw_body`` BEFORE JSON parsing, then normalize the provider event."""
    if cfg.provider == "stripe":
        verify_stripe_signature(raw_body, _header(headers, "stripe-signature"), cfg.webhook_secret, now=now)
    elif cfg.provider == "razorpay":
        verify_razorpay_signature(raw_body, _header(headers, "x-razorpay-signature"), cfg.webhook_secret)
    elif cfg.provider == "paddle":
        verify_paddle_signature(raw_body, _header(headers, "paddle-signature"), cfg.webhook_secret, now=now)
    else:
        raise BillingError("Unsupported billing provider.")
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BillingError("Webhook payload is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise BillingError("Webhook payload must be a JSON object.")
    if cfg.provider == "stripe":
        return _parse_stripe_event(data)
    if cfg.provider == "razorpay":
        return _parse_razorpay_event(data, headers, raw_body)
    return _parse_paddle_event(data)


# ------------------------------------------------------------------ provider API client


class BillingClient:
    """Outbound checkout, billing-portal and cancellation calls for Stripe, Razorpay and Paddle."""

    def __init__(
        self,
        cfg: BillingConfig,
        public_origin: str,
        *,
        transport: http.BaseTransport | None = None,
        clock: Callable[[], int] = _now,
    ) -> None:
        self.cfg = cfg
        self.public_origin = public_origin.rstrip("/")
        self._transport = transport
        self.clock = clock

    def _client(self) -> http.Client:
        return http.Client(timeout=HTTP_TIMEOUT_S, transport=self._transport)

    def _json(self, response: http.Response, action: str) -> dict[str, Any]:
        if not 200 <= response.status_code < 300:
            raise BillingError(f"Payment provider could not complete {action} (HTTP {response.status_code}).")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BillingError(f"Payment provider returned an unreadable response for {action}.") from exc
        if not isinstance(payload, dict):
            raise BillingError(f"Payment provider returned an unexpected response for {action}.")
        return payload

    def create_checkout(self, account_id: str, subscription: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Create a provider-hosted checkout or subscription link for upgrading to Pro."""
        customer_id = str((subscription or {}).get("provider_customer_id") or "").strip() or None
        try:
            with self._client() as client:
                if self.cfg.provider == "stripe":
                    form: dict[str, str] = {
                        "mode": "subscription",
                        "line_items[0][price]": self.cfg.stripe_price_id,
                        "line_items[0][quantity]": "1",
                        "client_reference_id": account_id,
                        "metadata[account_id]": account_id,
                        "subscription_data[metadata][account_id]": account_id,
                        "success_url": f"{self.public_origin}/workspace?billing=success",
                        "cancel_url": f"{self.public_origin}/pricing?billing=canceled",
                    }
                    if customer_id:
                        form["customer"] = customer_id
                    resp = client.post(
                        "https://api.stripe.com/v1/checkout/sessions",
                        headers={"Authorization": f"Bearer {self.cfg.stripe_secret_key}"},
                        data=form,
                    )
                    body = self._json(resp, "checkout")
                    return {
                        "provider": "stripe",
                        "checkout_url": _safe_https_url(body.get("url"), "checkout"),
                        "session_id": str(body.get("id") or ""),
                    }
                if self.cfg.provider == "razorpay":
                    resp = client.post(
                        "https://api.razorpay.com/v1/subscriptions",
                        auth=(self.cfg.razorpay_key_id, self.cfg.razorpay_key_secret),
                        json={
                            "plan_id": self.cfg.razorpay_plan_id,
                            "total_count": 120,
                            "customer_notify": 1,
                            "notes": {"account_id": account_id, "product": "trading-desk"},
                        },
                    )
                    body = self._json(resp, "checkout")
                    return {
                        "provider": "razorpay",
                        "checkout_url": _safe_https_url(body.get("short_url"), "checkout"),
                        "provider_subscription_id": str(body.get("id") or ""),
                    }
                # Paddle Billing v2
                payload: dict[str, Any] = {
                    "items": [{"price_id": self.cfg.paddle_price_id, "quantity": 1}],
                    "custom_data": {"account_id": account_id, "product": "trading-desk"},
                    "checkout": {"url": f"{self.public_origin}/workspace?billing=success"},
                }
                if customer_id:
                    payload["customer_id"] = customer_id
                resp = client.post(
                    f"{self.cfg.paddle_api_base}/transactions",
                    headers={"Authorization": f"Bearer {self.cfg.paddle_api_key}"},
                    json=payload,
                )
                body = self._json(resp, "checkout")
                data = _as_dict(body.get("data"))
                checkout = _as_dict(data.get("checkout"))
                return {
                    "provider": "paddle",
                    "checkout_url": _safe_https_url(checkout.get("url"), "checkout"),
                    "transaction_id": str(data.get("id") or ""),
                }
        except BillingError:
            raise
        except Exception as exc:
            raise BillingError("Could not reach the payment provider. Try again shortly.") from exc

    def create_portal(self, subscription: Mapping[str, Any]) -> dict[str, Any]:
        """Create a provider-hosted self-serve billing portal session."""
        if not self.cfg.portal_supported:
            raise BillingError("This payment provider does not offer a hosted billing portal; use Cancel in Workspace.")
        customer_id = str(subscription.get("provider_customer_id") or "").strip()
        if not customer_id:
            raise BillingError("No active billing profile found for this account yet.")
        sub_id = str(subscription.get("provider_subscription_id") or "").strip() or None
        try:
            with self._client() as client:
                if self.cfg.provider == "stripe":
                    resp = client.post(
                        "https://api.stripe.com/v1/billing_portal/sessions",
                        headers={"Authorization": f"Bearer {self.cfg.stripe_secret_key}"},
                        data={"customer": customer_id, "return_url": f"{self.public_origin}/workspace"},
                    )
                    body = self._json(resp, "billing portal")
                    return {"provider": "stripe", "portal_url": _safe_https_url(body.get("url"), "portal")}
                # Paddle customer portal session
                resp = client.post(
                    f"{self.cfg.paddle_api_base}/customers/{customer_id}/portal-sessions",
                    headers={"Authorization": f"Bearer {self.cfg.paddle_api_key}"},
                    json={"subscription_ids": [sub_id]} if sub_id else {},
                )
                body = self._json(resp, "billing portal")
                data = _as_dict(body.get("data"))
                urls = _as_dict(data.get("urls"))
                general = _as_dict(urls.get("general"))
                return {"provider": "paddle", "portal_url": _safe_https_url(general.get("overview"), "portal")}
        except BillingError:
            raise
        except Exception as exc:
            raise BillingError("Could not reach the payment provider. Try again shortly.") from exc

    def cancel_subscription(self, subscription: Mapping[str, Any]) -> dict[str, Any]:
        """Schedule cancellation at the end of the current billing period."""
        sub_id = str(subscription.get("provider_subscription_id") or "").strip()
        if not sub_id:
            raise BillingError("No active subscription to cancel.")
        try:
            with self._client() as client:
                if self.cfg.provider == "stripe":
                    resp = client.post(
                        f"https://api.stripe.com/v1/subscriptions/{sub_id}",
                        headers={"Authorization": f"Bearer {self.cfg.stripe_secret_key}"},
                        data={"cancel_at_period_end": "true"},
                    )
                    self._json(resp, "cancellation")
                elif self.cfg.provider == "razorpay":
                    resp = client.post(
                        f"https://api.razorpay.com/v1/subscriptions/{sub_id}/cancel",
                        auth=(self.cfg.razorpay_key_id, self.cfg.razorpay_key_secret),
                        json={"cancel_at_cycle_end": 1},
                    )
                    self._json(resp, "cancellation")
                else:
                    resp = client.post(
                        f"{self.cfg.paddle_api_base}/subscriptions/{sub_id}/cancel",
                        headers={"Authorization": f"Bearer {self.cfg.paddle_api_key}"},
                        json={"effective_from": "next_billing_period"},
                    )
                    self._json(resp, "cancellation")
        except BillingError:
            raise
        except Exception as exc:
            raise BillingError("Could not reach the payment provider. Try again shortly.") from exc
        return {"provider": self.cfg.provider, "cancel_at_period_end": True}

    def parse_webhook(self, raw_body: bytes, headers: Mapping[str, str]) -> WebhookEvent:
        return parse_webhook(self.cfg, raw_body, headers, now=self.clock())
