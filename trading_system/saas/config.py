"""Deployment-local account settings. Only names (never values) of problems are ever reported."""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

log = logging.getLogger("trading_system.saas")

REQUIRED = ("SAAS_OIDC_ISSUER", "SAAS_OIDC_CLIENT_ID", "SAAS_OIDC_CLIENT_SECRET", "SAAS_PUBLIC_ORIGIN",
            "SAAS_DATABASE_URL")
# Opt-in deployment guard for moving an existing account deployment to a new host: accounts are keyed by the
# verified issuer + subject, and providers such as Entra issue a different subject per app registration.
EXPECTED = ("SAAS_EXPECTED_OIDC_ISSUER", "SAAS_EXPECTED_OIDC_CLIENT_ID")
LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})


DEFAULT_SUPPORT_EMAIL = "harshkedia600@gmail.com"


def support_email(env: Mapping[str, str]) -> str:
    """Public support contact email (``SAAS_SUPPORT_EMAIL``, defaulting to ``harshkedia600@gmail.com``)."""
    raw = env.get("SAAS_SUPPORT_EMAIL", "").strip()
    if raw and len(raw) <= 254 and "@" in raw and not any(c.isspace() or c in '<>"\'\\' for c in raw):
        return raw
    return DEFAULT_SUPPORT_EMAIL


def _is_loopback(host: str) -> bool:
    if host in LOOPBACK_NAMES or host.endswith(".localhost"):  # RFC 6761: *.localhost is always loopback
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _origin(value: str, *, allow_path: bool = False) -> str | None:
    """A normalized ``scheme://host[:port]`` (https, or http only on loopback for local testing)."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if (not host or parts.username or parts.password or parts.query or parts.fragment or port == 0
            or any(c.isspace() for c in value)):
        return None
    if parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(host)):
        path = parts.path.rstrip("/")
        if path and not allow_path:
            return None
        netloc = f"[{host}]" if ":" in host else host
        return f"{parts.scheme}://{netloc}{f':{port}' if port else ''}{path if allow_path else ''}"
    return None


def _issuer(value: str) -> str | None:
    """The issuer exactly as configured (OIDC compares it byte for byte, including any trailing slash)."""
    issuer = value.strip()
    return issuer if _origin(issuer, allow_path=True) is not None else None


def _database_url(value: str) -> str | None:
    url = value.strip()
    lower = url.lower()
    if lower.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]  # psycopg 3, from the postgres extra
    if lower.startswith(("postgresql+psycopg://", "postgresql+psycopg2://")):
        return url
    if lower.startswith("sqlite:///") and ":memory:" not in lower and "mode=memory" not in lower:
        return url if len(url) > len("sqlite:///") else None
    return None  # no in-memory or unknown backends: data must persist across restarts


class DeploymentGuardError(RuntimeError):
    """The account deployment guard failed: start nothing (no migration, no sign-in, no guest fallback).

    The message names settings only, never their values.
    """


def guard_requested(env: Mapping[str, str]) -> bool:
    """Whether the deployment guard is on: either expected setting is present, even if blank."""
    return any(name in env for name in EXPECTED)


def check_deployment_guard(env: Mapping[str, str], cfg: SaasConfig | None) -> None:
    """Raise unless the guard is off, or accounts are fully configured with exactly the expected identity."""
    if not guard_requested(env):
        return
    problems = [f"{name} (blank or missing)" for name in EXPECTED if not env.get(name, "").strip()]
    if env.get("SAAS_ENABLED", "").strip() != "1":
        problems.append("SAAS_ENABLED (must be 1)")
    if cfg is None:
        problems.append("SAAS_* account settings (incomplete or invalid)")
    else:
        for actual, expected, value in (("SAAS_OIDC_ISSUER", "SAAS_EXPECTED_OIDC_ISSUER", cfg.issuer),
                                        ("SAAS_OIDC_CLIENT_ID", "SAAS_EXPECTED_OIDC_CLIENT_ID", cfg.client_id)):
            want = env.get(expected, "")
            if want.strip() and (want != env.get(actual) or want != value):
                problems.append(f"{actual} (does not exactly match {expected})")
    if problems:
        raise DeploymentGuardError("Account deployment guard failed; nothing started: " + ", ".join(problems))


@dataclass(frozen=True)
class SaasConfig:
    issuer: str
    client_id: str
    client_secret: str
    public_origin: str
    database_url: str
    session_hours: int = 12
    refresh_worker: bool = True

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_origin}/auth/callback"

    @property
    def secure_transport(self) -> bool:
        return self.public_origin.startswith("https://")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> SaasConfig | None:
        """``None`` unless explicitly enabled and completely, validly configured.

        Raises ``DeploymentGuardError`` instead when the opt-in ``SAAS_EXPECTED_OIDC_*`` guard is set and not met.
        """
        cfg = cls._parse(env)
        check_deployment_guard(env, cfg)
        return cfg

    @classmethod
    def _parse(cls, env: Mapping[str, str]) -> SaasConfig | None:
        if env.get("SAAS_ENABLED", "").strip() != "1":
            return None
        problems = [name for name in REQUIRED if not env.get(name, "").strip()]
        issuer = _issuer(env.get("SAAS_OIDC_ISSUER", ""))
        origin = _origin(env.get("SAAS_PUBLIC_ORIGIN", ""))
        database = _database_url(env.get("SAAS_DATABASE_URL", ""))
        if env.get("SAAS_OIDC_ISSUER", "").strip() and issuer is None:
            problems.append("SAAS_OIDC_ISSUER (https URL required)")
        if env.get("SAAS_PUBLIC_ORIGIN", "").strip() and origin is None:
            problems.append("SAAS_PUBLIC_ORIGIN (https origin, or http on loopback only)")
        if env.get("SAAS_DATABASE_URL", "").strip() and database is None:
            problems.append("SAAS_DATABASE_URL (postgresql:// or a sqlite:/// file; never in-memory)")
        hours_raw = env.get("SAAS_SESSION_HOURS", "12").strip() or "12"
        try:
            hours = int(hours_raw)
        except ValueError:
            hours = -1
        if not 1 <= hours <= 168:
            problems.append("SAAS_SESSION_HOURS (1-168)")
        if problems or issuer is None or origin is None or database is None:
            log.warning("Accounts stay disabled: missing or invalid settings: %s", ", ".join(problems))
            return None
        return cls(
            issuer=issuer,
            client_id=env["SAAS_OIDC_CLIENT_ID"].strip(),
            client_secret=env["SAAS_OIDC_CLIENT_SECRET"].strip(),
            public_origin=origin,
            database_url=database,
            session_hours=hours,
            refresh_worker=env.get("SAAS_REFRESH_WORKER", "1").strip() != "0",
        )
