"""Credential lookup from environment variables, then the OS keyring; values are never logged."""

from __future__ import annotations

import os
from collections.abc import Mapping

from trading_system.secrets import note_secret_value

from .errors import CredentialError

KEYRING_SERVICE = "trading_system"


def _keyring_lookup(service: str, name: str) -> str | None:
    try:
        import keyring  # type: ignore[import-not-found,import-untyped,unused-ignore]
    except ImportError:
        return None
    try:
        value = keyring.get_password(service, name)
    except Exception:  # keyring backends raise heterogeneous errors; treat as absent
        return None
    return value if isinstance(value, str) and value else None


def get_secret(
    name: str,
    *,
    env: Mapping[str, str] | None = None,
    use_keyring: bool = True,
    keyring_service: str = KEYRING_SERVICE,
    required: bool = True,
) -> str | None:
    """Return the secret ``name`` from env (preferred) or keyring; raise if required and absent."""
    source = os.environ if env is None else env
    value = source.get(name)
    if value:
        note_secret_value(value)
        return value
    if use_keyring:
        value = _keyring_lookup(keyring_service, name)
        if value:
            note_secret_value(value)
            return value
    if required:
        raise CredentialError(
            f"Credential {name} not found in environment or OS keyring service '{keyring_service}'."
        )
    return None


def redact(value: str | None, keep: int = 4) -> str:
    """Mask a secret for display: only the last ``keep`` characters survive."""
    if not value:
        return "<unset>"
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * (len(value) - keep) + value[-keep:]
