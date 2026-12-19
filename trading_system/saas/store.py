"""Account data store: versioned schema, server-side sessions and strictly owner-scoped product data.

Every query that touches customer data filters on ``account_id``, which is derived only from a verified
OpenID Connect issuer + subject for this product. Times are integer UTC epoch seconds.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from . import PRODUCT

SCHEMA_VERSION = 3
MAX_RECORDS = 50
MAX_RUNS_PER_RECORD = 20
MAX_INBOX = 200
FLOW_TTL_S = 600
REFRESH_INTERVALS_H = (24, 168)
METRIC_ACTIONS = frozenset({"sign_in", "save_research", "rerun", "compare", "schedule", "export", "feedback"})
FEEDBACK_CATEGORIES = ("idea", "bug", "praise", "other")
MARKETS = ("AUTO", "IN", "US")

metadata = sa.MetaData()

schema_version = sa.Table("td_schema_version", metadata, sa.Column("version", sa.Integer, nullable=False))

accounts = sa.Table(
    "td_accounts", metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("issuer", sa.String(512), nullable=False),
    sa.Column("subject", sa.String(255), nullable=False),
    sa.Column("product", sa.String(40), nullable=False),
    sa.Column("created_at", sa.BigInteger, nullable=False),
    sa.Column("last_seen_at", sa.BigInteger, nullable=False),
    sa.UniqueConstraint("issuer", "subject", "product", name="uq_td_accounts_identity"),
)

sessions = sa.Table(
    "td_sessions", metadata,
    sa.Column("token_hash", sa.String(64), primary_key=True),
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), nullable=False,
              index=True),
    sa.Column("csrf", sa.String(64), nullable=False),
    sa.Column("display_name", sa.String(120)),
    sa.Column("created_at", sa.BigInteger, nullable=False),
    sa.Column("expires_at", sa.BigInteger, nullable=False),
    sa.Column("revoked_at", sa.BigInteger),
)

auth_flows = sa.Table(
    "td_auth_flows", metadata,
    sa.Column("state_hash", sa.String(64), primary_key=True),
    sa.Column("browser_hash", sa.String(64), nullable=False),  # binds the flow to the initiating browser
    sa.Column("code_verifier", sa.String(128), nullable=False),
    sa.Column("nonce", sa.String(128), nullable=False),
    sa.Column("return_to", sa.String(200), nullable=False),
    sa.Column("expires_at", sa.BigInteger, nullable=False),
)

preferences = sa.Table(
    "td_preferences", metadata,
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("onboarded", sa.Boolean, nullable=False, default=False),
    sa.Column("default_market", sa.String(8), nullable=False, default="AUTO"),
    sa.Column("default_range", sa.String(8), nullable=False, default="2y"),
    sa.Column("metrics_opt_in", sa.Boolean, nullable=False, default=False),
    sa.Column("notification_email", sa.String(254)),
    sa.Column("email_digest_enabled", sa.Boolean, nullable=False, default=False, server_default=sa.false()),
    sa.Column("updated_at", sa.BigInteger, nullable=False),
)

research = sa.Table(
    "td_research", metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), nullable=False,
              index=True),
    sa.Column("name", sa.String(120), nullable=False),
    sa.Column("plan_json", sa.Text, nullable=False),
    sa.Column("refresh_every_hours", sa.Integer),
    sa.Column("refresh_paused", sa.Boolean, nullable=False, default=False),
    sa.Column("next_refresh_at", sa.BigInteger, index=True),
    sa.Column("refresh_failures", sa.Integer, nullable=False, default=0),
    sa.Column("last_refresh_error", sa.String(400)),
    sa.Column("lease_until", sa.BigInteger),
    sa.Column("refresh_lease", sa.String(36)),  # token of the in-flight scheduled run; cleared by any schedule edit
    sa.Column("created_at", sa.BigInteger, nullable=False),
    sa.Column("updated_at", sa.BigInteger, nullable=False),
)

runs = sa.Table(
    "td_runs", metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("research_id", sa.String(36), sa.ForeignKey("td_research.id", ondelete="CASCADE"), nullable=False,
              index=True),
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), nullable=False,
              index=True),
    sa.Column("seq", sa.BigInteger, nullable=False),  # wall-clock ns: stable newest-first order within a second
    sa.Column("trigger", sa.String(16), nullable=False),
    sa.Column("status", sa.String(8), nullable=False),
    sa.Column("created_at", sa.BigInteger, nullable=False),
    sa.Column("summary_json", sa.Text),
    sa.Column("result_json", sa.Text),
    sa.Column("error", sa.String(400)),
)

inbox = sa.Table(
    "td_inbox", metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), nullable=False,
              index=True),
    sa.Column("research_id", sa.String(36), sa.ForeignKey("td_research.id", ondelete="CASCADE")),
    sa.Column("run_id", sa.String(36)),
    sa.Column("seq", sa.BigInteger, nullable=False),
    sa.Column("kind", sa.String(16), nullable=False),
    sa.Column("title", sa.String(200), nullable=False),
    sa.Column("body", sa.String(600), nullable=False),
    sa.Column("created_at", sa.BigInteger, nullable=False),
    sa.Column("read_at", sa.BigInteger),
)

activity = sa.Table(
    "td_activity", metadata,
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("day", sa.String(10), primary_key=True),
    sa.Column("action", sa.String(16), primary_key=True),
)

feedback = sa.Table(
    "td_feedback", metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), nullable=False,
              index=True),
    sa.Column("category", sa.String(10), nullable=False),
    sa.Column("message", sa.String(1000), nullable=False),
    sa.Column("created_at", sa.BigInteger, nullable=False),
)

subscriptions = sa.Table(
    "saas_subscriptions", metadata,
    sa.Column("account_id", sa.String(36), sa.ForeignKey("td_accounts.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("provider", sa.String(16), nullable=False),
    sa.Column("plan", sa.String(16), nullable=False, default="free"),
    sa.Column("status", sa.String(32), nullable=False, default="inactive"),
    sa.Column("provider_customer_id", sa.String(128), index=True),
    sa.Column("provider_subscription_id", sa.String(128), index=True),
    sa.Column("current_period_end", sa.BigInteger),
    sa.Column("cancel_at_period_end", sa.Boolean, nullable=False, default=False, server_default=sa.false()),
    sa.Column("updated_at", sa.BigInteger, nullable=False),
)

billing_events = sa.Table(
    "saas_billing_events", metadata,
    sa.Column("provider", sa.String(16), nullable=False),
    sa.Column("event_id", sa.String(128), nullable=False),
    sa.Column("event_type", sa.String(80), nullable=False),
    sa.Column("received_at", sa.BigInteger, nullable=False),
    sa.PrimaryKeyConstraint("provider", "event_id", name="pk_saas_billing_events"),
)

PRODUCT_TABLES = (subscriptions, feedback, activity, inbox, runs, research, preferences, sessions)


def _v1(conn: Connection) -> None:
    metadata.create_all(conn, checkfirst=True)


def _v2(conn: Connection) -> None:
    """Browser-bound sign-in flows and refresh lease tokens."""
    columns = {c["name"] for c in sa.inspect(conn).get_columns("td_research")}
    if "refresh_lease" not in columns:
        conn.execute(sa.text("ALTER TABLE td_research ADD COLUMN refresh_lease VARCHAR(36)"))
    flow_columns = {c["name"] for c in sa.inspect(conn).get_columns("td_auth_flows")}
    if "browser_hash" not in flow_columns:  # pending flows are disposable (10 minute lifetime)
        auth_flows.drop(conn)
        auth_flows.create(conn)


def _v3(conn: Connection) -> None:
    """Commercial billing subscriptions, idempotent webhook log and opt-in refresh email digests."""
    subscriptions.create(conn, checkfirst=True)
    billing_events.create(conn, checkfirst=True)
    pref_columns = {c["name"] for c in sa.inspect(conn).get_columns("td_preferences")}
    if "notification_email" not in pref_columns:
        conn.execute(sa.text("ALTER TABLE td_preferences ADD COLUMN notification_email VARCHAR(254)"))
    if "email_digest_enabled" not in pref_columns:
        conn.execute(sa.text(
            "ALTER TABLE td_preferences ADD COLUMN email_digest_enabled BOOLEAN NOT NULL DEFAULT FALSE"
        ))


MIGRATIONS: tuple[tuple[int, Callable[[Connection], None]], ...] = ((1, _v1), (2, _v2), (3, _v3))
MIGRATION_LOCK_KEY = 0x7464_7361_6173  # pg_advisory_xact_lock key: serializes concurrent startups


class NotFound(LookupError):
    """The record does not exist for this account (never reveals other accounts' records)."""


class LimitReached(ValueError):
    pass


class _LeaseLost(Exception):
    pass


@dataclass(frozen=True)
class Claim:
    """A leased scheduled refresh. Completion is applied only while this exact lease is still current."""
    account_id: str
    record_id: str
    name: str
    plan: dict[str, Any]
    lease: str


# (previous successful summary or None, new schedule state) -> (inbox kind, title, body)
InboxMessage = Callable[[dict[str, Any] | None, dict[str, Any]], tuple[str, str, str]]


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def iso(ts: int | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


@dataclass(frozen=True)
class Session:
    account_id: str
    csrf: str
    display_name: str | None
    expires_at: int


class Store:
    def __init__(self, url: str, *, clock: Callable[[], int] = _now) -> None:
        kwargs: dict[str, Any] = {"future": True, "pool_pre_ping": True}
        self.engine: Engine = sa.create_engine(url, **kwargs)
        self.clock = clock
        if self.engine.dialect.name == "sqlite":
            @sa.event.listens_for(self.engine, "connect")
            def _fk(dbapi_conn: Any, _record: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA busy_timeout=5000")
                cur.close()

    @contextmanager
    def tx(self) -> Iterator[Connection]:
        with self.engine.begin() as conn:
            yield conn

    # ------------------------------------------------------------------ schema
    def migrate(self) -> int:
        with self.tx() as conn:
            if conn.dialect.name == "postgresql":  # several app instances may start at once
                conn.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
            schema_version.create(conn, checkfirst=True)
            current = conn.execute(sa.select(sa.func.max(schema_version.c.version))).scalar() or 0
            for version, step in MIGRATIONS:
                if version > current:
                    step(conn)
                    conn.execute(schema_version.delete())
                    conn.execute(schema_version.insert().values(version=version))
                    current = version
            if current > SCHEMA_VERSION:
                raise RuntimeError(f"database schema {current} is newer than this app ({SCHEMA_VERSION})")
            return current

    # ------------------------------------------------------------------ login flow (one-use, browser-bound state)
    def create_flow(self, state: str, browser: str, code_verifier: str, nonce: str, return_to: str) -> None:
        now = self.clock()
        with self.tx() as conn:
            conn.execute(auth_flows.delete().where(auth_flows.c.expires_at < now))
            conn.execute(auth_flows.insert().values(state_hash=digest(state), browser_hash=digest(browser),
                                                    code_verifier=code_verifier, nonce=nonce, return_to=return_to,
                                                    expires_at=now + FLOW_TTL_S))

    def consume_flow(self, state: str, browser: str) -> tuple[str, str, str] | None:
        """Atomically delete and return (code_verifier, nonce, return_to).

        ``None`` if the state is unknown, used, expired or was started in a different browser. A presented state
        is always spent, so a mismatched attempt cannot be retried.
        """
        with self.tx() as conn:
            row = conn.execute(sa.select(auth_flows).where(auth_flows.c.state_hash == digest(state))).first()
            if row is None:
                return None
            deleted = conn.execute(auth_flows.delete().where(auth_flows.c.state_hash == row.state_hash)).rowcount
            if deleted != 1 or row.expires_at < self.clock() or not browser:
                return None
            if not hmac.compare_digest(row.browser_hash, digest(browser)):
                return None
            return row.code_verifier, row.nonce, row.return_to

    # ------------------------------------------------------------------ accounts & sessions
    def upsert_account(self, issuer: str, subject: str) -> str:
        now = self.clock()
        with self.tx() as conn:
            q = sa.select(accounts.c.id).where(accounts.c.issuer == issuer, accounts.c.subject == subject,
                                               accounts.c.product == PRODUCT)
            account_id = conn.execute(q).scalar()
            if account_id is None:
                account_id = str(uuid.uuid4())
                try:
                    with conn.begin_nested():
                        conn.execute(accounts.insert().values(id=account_id, issuer=issuer, subject=subject,
                                                              product=PRODUCT, created_at=now, last_seen_at=now))
                except sa.exc.IntegrityError:
                    account_id = conn.execute(q).scalar_one()
            conn.execute(accounts.update().where(accounts.c.id == account_id).values(last_seen_at=now))
            return str(account_id)

    def create_session(self, account_id: str, hours: int, display_name: str | None) -> str:
        token = secrets.token_urlsafe(32)
        now = self.clock()
        with self.tx() as conn:
            conn.execute(sessions.delete().where(sessions.c.expires_at < now))
            conn.execute(sessions.insert().values(
                token_hash=digest(token), account_id=account_id, csrf=secrets.token_urlsafe(32),
                display_name=(display_name or None) and display_name[:120], created_at=now,
                expires_at=now + hours * 3600))
        return token

    def get_session(self, token: str) -> Session | None:
        if not token or len(token) > 128:
            return None
        with self.tx() as conn:
            row = conn.execute(sa.select(sessions).where(sessions.c.token_hash == digest(token))).first()
        if row is None or row.revoked_at is not None or row.expires_at <= self.clock():
            return None
        return Session(row.account_id, row.csrf, row.display_name, row.expires_at)

    def revoke_session(self, token: str) -> None:
        with self.tx() as conn:
            conn.execute(sessions.update().where(sessions.c.token_hash == digest(token))
                         .values(revoked_at=self.clock()))

    # ------------------------------------------------------------------ preferences
    @staticmethod
    def _pref_dict(row: Any | None) -> dict[str, Any]:
        if row is None:
            return {
                "onboarded": False, "default_market": "AUTO", "default_range": "2y",
                "metrics_opt_in": False, "notification_email": None, "email_digest_enabled": False,
            }
        return {
            "onboarded": bool(row.onboarded), "default_market": row.default_market,
            "default_range": row.default_range, "metrics_opt_in": bool(row.metrics_opt_in),
            "notification_email": row.notification_email, "email_digest_enabled": bool(row.email_digest_enabled),
        }

    def get_preferences(self, account_id: str) -> dict[str, Any]:
        with self.tx() as conn:
            row = conn.execute(sa.select(preferences).where(preferences.c.account_id == account_id)).first()
        return self._pref_dict(row)

    def set_preferences(self, account_id: str, values: dict[str, Any]) -> dict[str, Any]:
        with self.tx() as conn:
            # Locking the row serializes with record_activity, so an opt-out deletes every row it could miss.
            row = conn.execute(sa.select(preferences).where(preferences.c.account_id == account_id)
                               .with_for_update()).first()
            current = self._pref_dict(row) if row is not None else {**self._pref_dict(None),
                                                                    **self.get_preferences(account_id)}
            merged = {**current, **values}
            stmt = (preferences.update().where(preferences.c.account_id == account_id) if row is not None
                    else preferences.insert().values(account_id=account_id))
            conn.execute(stmt.values(updated_at=self.clock(), **merged))
            if not merged["metrics_opt_in"]:
                conn.execute(activity.delete().where(activity.c.account_id == account_id))
        return merged

    # ------------------------------------------------------------------ billing & subscriptions
    @staticmethod
    def _sub_dict(row: Any | None) -> dict[str, Any]:
        if row is None:
            return {
                "provider": None, "plan": "free", "status": "inactive",
                "provider_customer_id": None, "provider_subscription_id": None,
                "current_period_end": None, "cancel_at_period_end": False,
            }
        return {
            "provider": row.provider, "plan": row.plan, "status": row.status,
            "provider_customer_id": row.provider_customer_id,
            "provider_subscription_id": row.provider_subscription_id,
            "current_period_end": iso(row.current_period_end),
            "cancel_at_period_end": bool(row.cancel_at_period_end),
        }

    def get_subscription(self, account_id: str) -> dict[str, Any]:
        with self.tx() as conn:
            row = conn.execute(sa.select(subscriptions).where(subscriptions.c.account_id == account_id)).first()
        return self._sub_dict(row)

    def save_pending_subscription(
        self,
        account_id: str,
        provider: str,
        *,
        provider_customer_id: str | None = None,
        provider_subscription_id: str | None = None,
    ) -> None:
        """Record provider IDs created during checkout without elevating plan until a signed webhook confirms."""
        now = self.clock()
        with self.tx() as conn:
            row = conn.execute(sa.select(subscriptions).where(subscriptions.c.account_id == account_id)
                               .with_for_update()).first()
            if row is None:
                conn.execute(subscriptions.insert().values(
                    account_id=account_id, provider=provider, plan="free", status="incomplete",
                    provider_customer_id=provider_customer_id, provider_subscription_id=provider_subscription_id,
                    current_period_end=None, cancel_at_period_end=False, updated_at=now,
                ))
            else:
                updates: dict[str, Any] = {"updated_at": now}
                if provider_customer_id and not row.provider_customer_id:
                    updates["provider_customer_id"] = provider_customer_id
                if provider_subscription_id and row.plan != "pro":
                    updates["provider_subscription_id"] = provider_subscription_id
                    updates["provider"] = provider
                conn.execute(subscriptions.update().where(subscriptions.c.account_id == account_id).values(**updates))

    def mark_cancel_at_period_end(self, account_id: str) -> dict[str, Any]:
        with self.tx() as conn:
            row = conn.execute(sa.select(subscriptions).where(subscriptions.c.account_id == account_id)
                               .with_for_update()).first()
            if row is None:
                return self._sub_dict(None)
            conn.execute(subscriptions.update().where(subscriptions.c.account_id == account_id)
                         .values(cancel_at_period_end=True, updated_at=self.clock()))
            updated = conn.execute(sa.select(subscriptions).where(subscriptions.c.account_id == account_id)).first()
        return self._sub_dict(updated)

    def apply_billing_event(self, event: Any) -> dict[str, Any]:
        """Atomically record a webhook event id and update the matching account's subscription once."""
        now = self.clock()
        with self.tx() as conn:
            try:
                with conn.begin_nested():
                    conn.execute(billing_events.insert().values(
                        provider=event.provider, event_id=event.event_id,
                        event_type=event.event_type[:80], received_at=now,
                    ))
            except sa.exc.IntegrityError:
                return {"duplicate": True, "applied": False}
            if not event.apply_update:
                return {"duplicate": False, "applied": False}
            account_id = event.account_id
            existing = None
            if account_id:
                exists = conn.execute(sa.select(accounts.c.id).where(accounts.c.id == account_id)).scalar()
                if exists is None:
                    account_id = None
            if account_id is None and event.provider_subscription_id:
                existing = conn.execute(sa.select(subscriptions).where(
                    subscriptions.c.provider == event.provider,
                    subscriptions.c.provider_subscription_id == event.provider_subscription_id,
                ).with_for_update()).first()
                if existing is not None:
                    account_id = existing.account_id
            if account_id is None and event.provider_customer_id:
                existing = conn.execute(sa.select(subscriptions).where(
                    subscriptions.c.provider == event.provider,
                    subscriptions.c.provider_customer_id == event.provider_customer_id,
                ).with_for_update()).first()
                if existing is not None:
                    account_id = existing.account_id
            if account_id is None:
                return {"duplicate": False, "applied": False}
            if existing is None:
                existing = conn.execute(sa.select(subscriptions).where(subscriptions.c.account_id == account_id)
                                        .with_for_update()).first()
            if existing is None:
                conn.execute(subscriptions.insert().values(
                    account_id=account_id, provider=event.provider, plan=event.plan, status=event.status,
                    provider_customer_id=event.provider_customer_id,
                    provider_subscription_id=event.provider_subscription_id,
                    current_period_end=event.current_period_end,
                    cancel_at_period_end=bool(event.cancel_at_period_end), updated_at=now,
                ))
            else:
                conn.execute(subscriptions.update().where(subscriptions.c.account_id == account_id).values(
                    provider=event.provider,
                    plan=event.plan,
                    status=event.status,
                    provider_customer_id=event.provider_customer_id or existing.provider_customer_id,
                    provider_subscription_id=event.provider_subscription_id or existing.provider_subscription_id,
                    current_period_end=(event.current_period_end if event.current_period_end is not None
                                        else existing.current_period_end),
                    cancel_at_period_end=bool(event.cancel_at_period_end),
                    updated_at=now,
                ))
            return {"duplicate": False, "applied": True, "account_id": account_id,
                    "plan": event.plan, "status": event.status}

    # ------------------------------------------------------------------ research records & runs
    def count_records(self, account_id: str) -> int:
        with self.tx() as conn:
            return int(conn.execute(sa.select(sa.func.count()).select_from(research)
                                    .where(research.c.account_id == account_id)).scalar_one())

    def count_active_schedules(self, account_id: str, *, exclude_record_id: str | None = None) -> int:
        with self.tx() as conn:
            q = sa.select(sa.func.count()).select_from(research).where(
                research.c.account_id == account_id,
                research.c.refresh_every_hours.is_not(None),
                research.c.refresh_paused.is_(False),
            )
            if exclude_record_id is not None:
                q = q.where(research.c.id != exclude_record_id)
            return int(conn.execute(q).scalar_one())

    def create_record(self, account_id: str, name: str, plan: dict[str, Any], *,
                      first_result: tuple[dict[str, Any], dict[str, Any]] | None = None,
                      max_records: int = MAX_RECORDS) -> str:
        """Create a record, with its verified first run ``(summary, result)`` in the same transaction."""
        record_id = str(uuid.uuid4())
        now = self.clock()
        with self.tx() as conn:
            # Lock the owning account row (Postgres) so concurrent saves cannot both pass the record cap.
            conn.execute(sa.select(accounts.c.id).where(accounts.c.id == account_id).with_for_update()).first()
            count = conn.execute(sa.select(sa.func.count()).select_from(research)
                                 .where(research.c.account_id == account_id)).scalar_one()
            if count >= max_records:
                raise LimitReached(f"{max_records} research records saved. Delete one before saving another.")
            conn.execute(research.insert().values(
                id=record_id, account_id=account_id, name=name, plan_json=json.dumps(plan, sort_keys=True),
                refresh_paused=False, refresh_failures=0, created_at=now, updated_at=now))
            if first_result is not None:
                summary, result = first_result
                self._insert_run(conn, account_id, record_id, trigger="save", summary=summary, result=result,
                                 error=None)
        return record_id

    def _record_row(self, conn: Connection, account_id: str, record_id: str) -> Any:
        row = conn.execute(sa.select(research).where(research.c.id == record_id,
                                                     research.c.account_id == account_id)).first()
        if row is None:
            raise NotFound("Research record not found.")
        return row

    def get_plan(self, account_id: str, record_id: str) -> dict[str, Any]:
        with self.tx() as conn:
            return dict(json.loads(self._record_row(conn, account_id, record_id).plan_json))

    def add_run(self, account_id: str, record_id: str, *, trigger: str, summary: dict[str, Any] | None,
                result: dict[str, Any] | None, error: str | None) -> str:
        with self.tx() as conn:
            self._record_row(conn, account_id, record_id)
            return self._insert_run(conn, account_id, record_id, trigger=trigger, summary=summary, result=result,
                                    error=error)

    def _insert_run(self, conn: Connection, account_id: str, record_id: str, *, trigger: str,
                    summary: dict[str, Any] | None, result: dict[str, Any] | None, error: str | None) -> str:
        run_id = str(uuid.uuid4())
        now = self.clock()
        conn.execute(runs.insert().values(
            id=run_id, research_id=record_id, account_id=account_id, trigger=trigger, seq=time.time_ns(),
            status="ok" if error is None else "failed", created_at=now,
            summary_json=json.dumps(summary) if summary is not None else None,
            result_json=json.dumps(result, allow_nan=False) if result is not None else None,
            error=error[:400] if error else None))
        conn.execute(research.update().where(research.c.id == record_id).values(updated_at=now))
        keep = sa.select(runs.c.id).where(runs.c.research_id == record_id).order_by(
            runs.c.created_at.desc(), runs.c.seq.desc()).limit(MAX_RUNS_PER_RECORD)
        stale = [r.id for r in conn.execute(sa.select(runs.c.id).where(
            runs.c.research_id == record_id, runs.c.id.not_in(keep.scalar_subquery())))]
        if stale:
            conn.execute(runs.delete().where(runs.c.id.in_(stale)))
        return run_id

    def _record_dict(self, row: Any) -> dict[str, Any]:
        return {
            "id": row.id, "name": row.name, "plan": json.loads(row.plan_json),
            "created_at": iso(row.created_at), "updated_at": iso(row.updated_at),
            "refresh": {
                "enabled": row.refresh_every_hours is not None, "every_hours": row.refresh_every_hours,
                "paused": bool(row.refresh_paused), "next_at": iso(row.next_refresh_at),
                "failures": row.refresh_failures, "last_error": row.last_refresh_error,
            },
        }

    @staticmethod
    def _run_dict(row: Any, *, full: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": row.id, "trigger": row.trigger, "status": row.status, "created_at": iso(row.created_at),
            "summary": json.loads(row.summary_json) if row.summary_json else None, "error": row.error,
        }
        if full:
            out["result"] = json.loads(row.result_json) if row.result_json else None
        return out

    def list_records(self, account_id: str) -> list[dict[str, Any]]:
        with self.tx() as conn:
            rows = conn.execute(sa.select(research).where(research.c.account_id == account_id)
                                .order_by(research.c.updated_at.desc(), research.c.id)).all()
            out = []
            for row in rows:
                item = self._record_dict(row)
                latest = conn.execute(sa.select(runs).where(runs.c.research_id == row.id)
                                      .order_by(runs.c.created_at.desc(), runs.c.seq.desc()).limit(1)).first()
                item["latest_run"] = self._run_dict(latest, full=False) if latest else None
                item["run_count"] = conn.execute(sa.select(sa.func.count()).select_from(runs)
                                                 .where(runs.c.research_id == row.id)).scalar_one()
                out.append(item)
            return out

    def get_record(self, account_id: str, record_id: str) -> dict[str, Any]:
        with self.tx() as conn:
            item = self._record_dict(self._record_row(conn, account_id, record_id))
            rows = conn.execute(sa.select(runs).where(runs.c.research_id == record_id, runs.c.account_id == account_id)
                                .order_by(runs.c.created_at.desc(), runs.c.seq.desc())).all()
        item["runs"] = [self._run_dict(r, full=False) for r in rows]
        return item

    def get_run(self, account_id: str, run_id: str) -> dict[str, Any]:
        with self.tx() as conn:
            row = conn.execute(sa.select(runs).where(runs.c.id == run_id, runs.c.account_id == account_id)).first()
        if row is None:
            raise NotFound("Run not found.")
        out = self._run_dict(row, full=True)
        out["research_id"] = row.research_id
        return out

    def get_runs(self, account_id: str, run_ids: list[str]) -> list[dict[str, Any]]:
        return [self.get_run(account_id, run_id) for run_id in run_ids]

    def rename_record(self, account_id: str, record_id: str, name: str) -> None:
        with self.tx() as conn:
            self._record_row(conn, account_id, record_id)
            conn.execute(research.update().where(research.c.id == record_id)
                         .values(name=name, updated_at=self.clock()))

    def delete_record(self, account_id: str, record_id: str) -> None:
        with self.tx() as conn:
            self._record_row(conn, account_id, record_id)
            conn.execute(inbox.delete().where(inbox.c.research_id == record_id, inbox.c.account_id == account_id))
            conn.execute(runs.delete().where(runs.c.research_id == record_id, runs.c.account_id == account_id))
            conn.execute(research.delete().where(research.c.id == record_id, research.c.account_id == account_id))

    # ------------------------------------------------------------------ scheduled refresh
    def set_schedule(self, account_id: str, record_id: str, every_hours: int | None, paused: bool, *,
                     max_schedules: int | None = None) -> None:
        if every_hours is not None and every_hours not in REFRESH_INTERVALS_H:
            raise ValueError("Choose a daily or weekly refresh.")
        now = self.clock()
        with self.tx() as conn:
            if max_schedules is not None and every_hours is not None and not paused:
                conn.execute(sa.select(accounts.c.id).where(accounts.c.id == account_id).with_for_update()).first()
            row = self._record_row(conn, account_id, record_id)
            if max_schedules is not None and every_hours is not None and not paused:
                active_other = int(conn.execute(sa.select(sa.func.count()).select_from(research).where(
                    research.c.account_id == account_id,
                    research.c.id != record_id,
                    research.c.refresh_every_hours.is_not(None),
                    research.c.refresh_paused.is_(False),
                )).scalar_one())
                if active_other >= max_schedules:
                    noun = "scheduled refresh" if max_schedules == 1 else "scheduled refreshes"
                    raise LimitReached(
                        f"Your plan allows up to {max_schedules} active {noun}. Pause another schedule or upgrade."
                    )
            # Any schedule edit (including pause and off) invalidates an in-flight scheduled run's lease.
            values: dict[str, Any] = {"refresh_every_hours": every_hours, "refresh_paused": paused,
                                      "updated_at": now, "refresh_lease": None, "lease_until": None}
            if every_hours is None:
                values.update(next_refresh_at=None, refresh_failures=0, last_refresh_error=None)
            elif paused:
                values["next_refresh_at"] = None
            elif row.refresh_paused or row.refresh_every_hours != every_hours or row.next_refresh_at is None:
                values.update(next_refresh_at=now + every_hours * 3600, refresh_failures=0, last_refresh_error=None)
            conn.execute(research.update().where(research.c.id == record_id).values(**values))

    @staticmethod
    def _due(now: int) -> list[Any]:
        return [research.c.refresh_every_hours.is_not(None), research.c.refresh_paused.is_(False),
                research.c.next_refresh_at.is_not(None), research.c.next_refresh_at <= now,
                sa.or_(research.c.lease_until.is_(None), research.c.lease_until < now)]

    def claim_due(self, limit: int = 5, lease_s: int = 600) -> list[Claim]:
        """Lease due, unpaused records. Each lease is taken with a guarded update, so several workers are safe."""
        now = self.clock()
        claimed = []
        with self.tx() as conn:
            rows = conn.execute(sa.select(research.c.id).where(*self._due(now))
                                .order_by(research.c.next_refresh_at).limit(limit)).all()
        for candidate in rows:
            lease = str(uuid.uuid4())
            with self.tx() as conn:
                got = conn.execute(research.update().where(research.c.id == candidate.id, *self._due(now))
                                   .values(lease_until=now + lease_s, refresh_lease=lease)).rowcount
                row = conn.execute(sa.select(research).where(research.c.id == candidate.id)).first() if got else None
            if row is not None:
                claimed.append(Claim(row.account_id, row.id, row.name, json.loads(row.plan_json), lease))
        return claimed

    def complete_refresh(self, claim: Claim, *, summary: dict[str, Any] | None, result: dict[str, Any] | None,
                         error: str | None, message: InboxMessage, max_failures: int = 3) -> dict[str, Any] | None:
        """Record a scheduled run, its inbox item and the next schedule in one transaction.

        Applied only while ``claim.lease`` is still current: if the record was deleted, paused, switched off or
        rescheduled during the run (or the lease expired and was re-taken), nothing is written and ``None`` is
        returned. Completing the same claim twice is a no-op.
        """
        now = self.clock()
        try:
            with self.tx() as conn:
                row = conn.execute(sa.select(research).where(
                    research.c.id == claim.record_id, research.c.account_id == claim.account_id,
                    research.c.refresh_lease == claim.lease).with_for_update()).first()
                if row is None or row.refresh_every_hours is None or row.refresh_paused:
                    return None
                every = int(row.refresh_every_hours)
                if error is None:
                    state: dict[str, Any] = {"refresh_failures": 0, "last_refresh_error": None,
                                             "refresh_paused": False, "next_refresh_at": now + every * 3600}
                else:
                    failures = row.refresh_failures + 1
                    paused = failures >= max_failures
                    state = {"refresh_failures": failures, "last_refresh_error": (error or "failed")[:400],
                             "refresh_paused": paused,
                             "next_refresh_at": None if paused else now + min(every * 3600, 3600 * 2 ** failures)}
                got = conn.execute(research.update().where(
                    research.c.id == claim.record_id, research.c.refresh_lease == claim.lease,
                ).values(lease_until=None, refresh_lease=None, **state)).rowcount
                if got != 1:
                    raise _LeaseLost
                previous = conn.execute(sa.select(runs.c.summary_json).where(
                    runs.c.research_id == claim.record_id, runs.c.status == "ok",
                ).order_by(runs.c.created_at.desc(), runs.c.seq.desc()).limit(1)).scalar()
                run_id = self._insert_run(conn, claim.account_id, claim.record_id, trigger="scheduled",
                                          summary=summary, result=result, error=error)
                kind, title, body = message(json.loads(previous) if previous else None, state)
                self._insert_inbox(conn, claim.account_id, claim.record_id, run_id, kind, title, body)
                return {**state, "run_id": run_id, "inbox": {"kind": kind, "title": title, "body": body}}
        except _LeaseLost:
            return None

    # ------------------------------------------------------------------ inbox
    def _insert_inbox(self, conn: Connection, account_id: str, research_id: str | None, run_id: str | None,
                      kind: str, title: str, body: str) -> None:
        conn.execute(inbox.insert().values(id=str(uuid.uuid4()), seq=time.time_ns(), account_id=account_id,
                                           research_id=research_id, run_id=run_id, kind=kind, title=title[:200],
                                           body=body[:600], created_at=self.clock()))
        keep = sa.select(inbox.c.id).where(inbox.c.account_id == account_id).order_by(
            inbox.c.created_at.desc(), inbox.c.seq.desc()).limit(MAX_INBOX)
        conn.execute(inbox.delete().where(inbox.c.account_id == account_id,
                                          inbox.c.id.not_in(keep.scalar_subquery())))

    def list_inbox(self, account_id: str) -> list[dict[str, Any]]:
        with self.tx() as conn:
            rows = conn.execute(sa.select(inbox).where(inbox.c.account_id == account_id)
                                .order_by(inbox.c.created_at.desc(), inbox.c.seq.desc())).all()
        return [{"id": r.id, "research_id": r.research_id, "run_id": r.run_id, "kind": r.kind, "title": r.title,
                 "body": r.body, "created_at": iso(r.created_at), "read": r.read_at is not None} for r in rows]

    def unread_count(self, account_id: str) -> int:
        with self.tx() as conn:
            return int(conn.execute(sa.select(sa.func.count()).select_from(inbox).where(
                inbox.c.account_id == account_id, inbox.c.read_at.is_(None))).scalar_one())

    def mark_inbox_read(self, account_id: str, item_id: str | None) -> None:
        with self.tx() as conn:
            q = inbox.update().where(inbox.c.account_id == account_id, inbox.c.read_at.is_(None))
            if item_id is not None:
                q = q.where(inbox.c.id == item_id)
            conn.execute(q.values(read_at=self.clock()))

    # ------------------------------------------------------------------ opt-in metrics & feedback
    def record_activity(self, account_id: str, action: str) -> bool:
        """Record one (account, UTC day, action) row, only while the customer is opted in.

        The opt-in check and the insert are one statement, run under a lock on the preferences row (Postgres) or
        SQLite's single writer, so a concurrent opt-out can never leave a row behind.
        """
        if action not in METRIC_ACTIONS:
            return False
        day = time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
        with self.tx() as conn:
            conn.execute(sa.select(preferences.c.account_id)
                         .where(preferences.c.account_id == account_id).with_for_update()).first()
            already = sa.exists().where(activity.c.account_id == account_id, activity.c.day == day,
                                        activity.c.action == action)
            source = sa.select(preferences.c.account_id, sa.literal(day, sa.String), sa.literal(action, sa.String)) \
                .where(preferences.c.account_id == account_id, preferences.c.metrics_opt_in == sa.true(), ~already)
            try:
                with conn.begin_nested():
                    conn.execute(activity.insert().from_select(["account_id", "day", "action"], source))
            except sa.exc.IntegrityError:
                pass
            return bool(conn.execute(sa.select(preferences.c.metrics_opt_in)
                                     .where(preferences.c.account_id == account_id)).scalar())

    def metrics_summary(self, days: int = 28) -> dict[str, Any]:
        """Aggregates only: distinct active / returning opted-in accounts. No identities or research content."""
        today = self.clock()
        start = time.strftime("%Y-%m-%d", time.gmtime(today - (days - 1) * 86400))
        with self.tx() as conn:
            rows = conn.execute(sa.select(activity.c.account_id, activity.c.day, activity.c.action)).all()
        window = [r for r in rows if r.day >= start]
        active = {r.account_id for r in window}
        days_by_account: dict[str, set[str]] = {}
        for r in rows:
            days_by_account.setdefault(r.account_id, set()).add(r.day)
        returning = {a for a in active if len(days_by_account[a]) >= 2}
        per_day: dict[str, set[str]] = {}
        per_action: dict[str, set[str]] = {}
        for r in window:
            per_day.setdefault(r.day, set()).add(r.account_id)
            per_action.setdefault(r.action, set()).add(r.account_id)
        return {
            "window_days": days, "since": start, "active_accounts": len(active),
            "returning_accounts": len(returning),
            "daily_active": {d: len(v) for d, v in sorted(per_day.items())},
            "accounts_by_action": {a: len(v) for a, v in sorted(per_action.items())},
            "note": "Opted-in accounts only; meaningful actions; no tickers, holdings, goals or identities.",
        }

    def add_feedback(self, account_id: str, category: str, message: str) -> None:
        with self.tx() as conn:
            conn.execute(feedback.insert().values(id=str(uuid.uuid4()), account_id=account_id, category=category,
                                                  message=message, created_at=self.clock()))

    # ------------------------------------------------------------------ export & deletion
    def export(self, account_id: str) -> dict[str, Any]:
        records = []
        for rec in self.list_records(account_id):
            detail = self.get_record(account_id, rec["id"])
            detail["runs"] = [self.get_run(account_id, r["id"]) for r in detail["runs"]]
            records.append(detail)
        with self.tx() as conn:
            fb = conn.execute(sa.select(feedback).where(feedback.c.account_id == account_id)
                              .order_by(feedback.c.created_at)).all()
            acts = conn.execute(sa.select(activity).where(activity.c.account_id == account_id)
                                .order_by(activity.c.day)).all()
            acct = conn.execute(sa.select(accounts).where(accounts.c.id == account_id)).first()
        return {
            "format": "trading-desk-account-export", "version": 1, "product": PRODUCT,
            "exported_at": iso(self.clock()),
            "account": {"created_at": iso(acct.created_at) if acct else None},
            "preferences": self.get_preferences(account_id),
            "subscription": {
                k: v for k, v in self.get_subscription(account_id).items()
                if k in ("provider", "plan", "status", "current_period_end", "cancel_at_period_end")
            },
            "research": records,
            "inbox": self.list_inbox(account_id),
            "feedback": [{"category": f.category, "message": f.message, "created_at": iso(f.created_at)} for f in fb],
            "activity_days": [{"day": a.day, "action": a.action} for a in acts],
            "not_included": ("Holdings CSVs and saved Lab snapshots stay in your browser. Lab simulations you ran "
                             "without choosing Save were computed on the server but never linked to this account."),
        }

    def delete_account_data(self, account_id: str) -> None:
        with self.tx() as conn:
            for table in PRODUCT_TABLES:
                conn.execute(table.delete().where(table.c.account_id == account_id))
            conn.execute(accounts.delete().where(accounts.c.id == account_id))
