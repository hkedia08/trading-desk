"""Optional data-source secrets: environment first, then the OS keyring (Windows Credential Manager).

Every value is optional: a missing secret only disables the source that needs it ("not configured").
Values are never logged, printed, returned by :func:`status` or written to files by this module.

| Name | Environment variable | Keyring (service ``trading_system``) | Used by |
|---|---|---|---|
| ``tiingo`` | ``TS_TIINGO_API_KEY`` | ``tiingo`` | Tiingo U.S. EOD (incl. delisted tickers) |
| ``alpaca_key_id`` | ``TS_ALPACA_KEY_ID`` | ``alpaca_key_id`` | Alpaca market-data API (paper keys, data only) |
| ``alpaca_secret_key`` | ``TS_ALPACA_SECRET_KEY`` | ``alpaca_secret_key`` | Alpaca market-data API |
| ``sec_contact`` | ``TS_SEC_CONTACT`` | ``sec_contact`` | SEC EDGAR User-Agent (``"Name email@example.com"``) |
| ``dhan_client_id`` | ``TS_DHAN_CLIENT_ID`` | ``dhan_client_id`` | DhanHQ sandbox client id (``DhanBroker``) |
| ``dhan_access_token`` | ``TS_DHAN_ACCESS_TOKEN`` | ``dhan_access_token`` | DhanHQ sandbox token (valid 24 h) |

The Alpaca paper keys are also used by the ``sandbox`` environment's ``alpaca_paper`` broker when the
broker-style names ``ALPACA_API_KEY_ID`` / ``ALPACA_API_SECRET_KEY`` are not set.

CLI: ``python -m trading_system secrets set|status|delete <name>``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

KEYRING_SERVICE = "trading_system"


class SecretsError(RuntimeError):
    """The OS keyring is unavailable or refused the operation (the message never contains a value)."""


@dataclass(frozen=True)
class SecretSpec:
    name: str
    env: str
    keyring_key: str
    description: str


SECRETS: dict[str, SecretSpec] = {s.name: s for s in (
    SecretSpec("tiingo", "TS_TIINGO_API_KEY", "tiingo", "Tiingo API token: U.S. EOD history incl. delisted tickers"),
    SecretSpec("alpaca_key_id", "TS_ALPACA_KEY_ID", "alpaca_key_id",
               "Alpaca PAPER key id (market data; also the sandbox alpaca_paper broker)"),
    SecretSpec("alpaca_secret_key", "TS_ALPACA_SECRET_KEY", "alpaca_secret_key",
               "Alpaca PAPER secret key (market data; also the sandbox alpaca_paper broker)"),
    SecretSpec("sec_contact", "TS_SEC_CONTACT", "sec_contact",
               "SEC EDGAR contact for the User-Agent, e.g. 'Jane Doe jane@example.com'"),
    SecretSpec("dhan_client_id", "TS_DHAN_CLIENT_ID", "dhan_client_id",
               "DhanHQ SANDBOX client id (Dhan Cloud; needs a KYC'd Dhan account)"),
    SecretSpec("dhan_access_token", "TS_DHAN_ACCESS_TOKEN", "dhan_access_token",
               "DhanHQ SANDBOX access token (JWT, valid 24 h)"),
)}


def spec(name: str) -> SecretSpec:
    try:
        return SECRETS[name]
    except KeyError as exc:
        raise SecretsError(f"unknown secret {name!r}; known: {', '.join(sorted(SECRETS))}") from exc


def _keyring() -> Any | None:
    try:
        import keyring  # type: ignore[import-not-found,import-untyped,unused-ignore]
    except ImportError:
        return None
    return keyring


def _from_keyring(key: str) -> str | None:
    module = _keyring()
    if module is None:
        return None
    try:
        value = module.get_password(KEYRING_SERVICE, key)
    except Exception:  # heterogeneous backend errors: treat as absent
        return None
    return value if isinstance(value, str) and value.strip() else None


def lookup(name: str, *, environ: Mapping[str, str] | None = None, use_keyring: bool = True) -> str | None:
    """The secret's value (environment variable first, then keyring), or ``None`` when not configured."""
    s = spec(name)
    value = (os.environ if environ is None else environ).get(s.env, "").strip()
    if value:
        return value
    if use_keyring:
        found = _from_keyring(s.keyring_key)
        return found.strip() if found else None
    return None


def status(name: str, *, environ: Mapping[str, str] | None = None, use_keyring: bool = True) -> dict[str, Any]:
    """Presence only - never the value: ``{name, configured, source, env, description}``."""
    s = spec(name)
    env_value = (os.environ if environ is None else environ).get(s.env, "").strip()
    source = f"env {s.env}" if env_value else None
    if source is None and use_keyring and _from_keyring(s.keyring_key):
        source = f"keyring {KEYRING_SERVICE}/{s.keyring_key}"
    return {"name": s.name, "configured": source is not None, "source": source or "not configured",
            "env": s.env, "description": s.description}


def status_all(*, environ: Mapping[str, str] | None = None, use_keyring: bool = True) -> list[dict[str, Any]]:
    return [status(n, environ=environ, use_keyring=use_keyring) for n in SECRETS]


def keyring_backend() -> str:
    module = _keyring()
    if module is None:
        return "unavailable (pip install keyring)"
    try:
        return type(module.get_keyring()).__name__
    except Exception as exc:
        return f"error: {type(exc).__name__}"


def set_secret(name: str, value: str) -> None:
    s = spec(name)
    if not value or not value.strip():
        raise SecretsError("empty value; nothing stored")
    module = _keyring()
    if module is None:
        raise SecretsError("the 'keyring' package is not installed (pip install keyring)")
    try:
        module.set_password(KEYRING_SERVICE, s.keyring_key, value.strip())
    except Exception as exc:
        raise SecretsError(f"keyring refused to store {name}: {type(exc).__name__}") from None


def delete_secret(name: str) -> bool:
    """Remove the keyring entry; ``False`` if there was none. Environment variables are not touched."""
    s = spec(name)
    module = _keyring()
    if module is None:
        raise SecretsError("the 'keyring' package is not installed (pip install keyring)")
    if _from_keyring(s.keyring_key) is None:
        return False
    try:
        module.delete_password(KEYRING_SERVICE, s.keyring_key)
    except Exception as exc:
        raise SecretsError(f"keyring refused to delete {name}: {type(exc).__name__}") from None
    return True
