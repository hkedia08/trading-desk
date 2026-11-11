"""Optional data-source secrets: environment first, then the OS keyring (Windows Credential Manager).

Every value is optional: a missing secret only disables the source that needs it ("not configured").
Values are never logged, printed, returned by :func:`status` or written to files by this module; every
value :func:`lookup` returns is registered with the log/alert redactor (:func:`note_secret_value`).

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

import codecs
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

KEYRING_SERVICE = "trading_system"


# Values shorter than this are not registered for redaction (they would mask common substrings).
MIN_REDACT_LENGTH = 6
_seen_values: set[str] = set()
_listeners: list[Callable[[str], None]] = []


def note_secret_value(value: str | None) -> None:
    """Register a resolved secret value with the log/alert redactor (see :func:`on_secret_value`)."""
    if not value or len(value) < MIN_REDACT_LENGTH or value in _seen_values:
        return
    _seen_values.add(value)
    for callback in list(_listeners):
        callback(value)


def on_secret_value(callback: Callable[[str], None]) -> None:
    """Call ``callback`` with every secret value resolved so far and from now on (used by logging_setup)."""
    _listeners.append(callback)
    for value in list(_seen_values):
        callback(value)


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


# Accepted value shapes per secret (pattern, human description). `secrets set` refuses anything else unless
# --force; the messages describe the value (length, character classes) without revealing it.
_VALUE_RULES: dict[str, tuple[re.Pattern[str], str]] = {
    "alpaca_key_id": (re.compile(r"[A-Z0-9]{20,32}"), "20-32 upper-case letters/digits (Alpaca key ids are ~26)"),
    "alpaca_secret_key": (re.compile(r"[A-Za-z0-9]{40,50}"), "40-50 letters/digits (Alpaca secrets are ~44)"),
    "tiingo": (re.compile(r"[a-f0-9]{40}"), "exactly 40 lower-case hex characters"),
    "sec_contact": (re.compile(r".*[^@\s]+@[^@\s]+\.[^@\s]+.*"), "a name and an e-mail, e.g. 'Jane Doe jane@x.com'"),
    "dhan_client_id": (re.compile(r"[\x21-\x7e]{6,16}"), "6-16 printable characters without spaces (~10 digits)"),
    "dhan_access_token": (re.compile(r"[\x21-\x7e]{100,4096}"),
                          "a JWT: 100-4096 printable characters without spaces"),
}
# Byte-order marks decoded with the wrong codec (UTF-8 BOM as cp1252, UTF-16 BOMs as latin-1).
_MOJIBAKE_BOMS = ("\u00ef\u00bb\u00bf", "\u00ff\u00fe", "\u00fe\u00ff")


def decode_secret_input(data: bytes) -> str:
    """Decode piped stdin bytes: honour UTF-8/UTF-16 BOMs (PowerShell may send either), else UTF-8."""
    for bom, encoding in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                          (codecs.BOM_UTF16_BE, "utf-16-be")):
        if data.startswith(bom):
            return data[len(bom):].decode(encoding, errors="replace")
    if len(data) >= 2 and data[1:2] == b"\x00" and data[0:1] != b"\x00":
        return data.decode("utf-16-le", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def clean_secret_input(text: str) -> tuple[str, int]:
    """``(value, ignored_lines)``: the first non-blank line without BOMs, NULs or surrounding whitespace."""
    text = text.replace("\x00", "")
    for bom in _MOJIBAKE_BOMS:
        if text.startswith(bom):
            text = text[len(bom):]
    text = text.replace("\ufeff", "").replace("\u200b", "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (lines[0], len(lines) - 1) if lines else ("", 0)


def validate_secret(name: str, value: str) -> str | None:
    """``None`` if ``value`` has the expected shape for ``name``, else a reason that never reveals the value."""
    rule = _VALUE_RULES.get(name)
    if rule is None or rule[0].fullmatch(value):
        return None
    kinds = [label for label, test in (("upper-case", str.isupper), ("lower-case", str.islower),
                                       ("digits", str.isdigit), ("whitespace", str.isspace))
             if any(test(ch) for ch in value)]
    if any(not (ch.isascii() and ch.isprintable()) for ch in value):
        kinds.append("non-ASCII/control characters")
    if any(not (ch.isalnum() or ch.isspace()) and ch.isascii() for ch in value):
        kinds.append("punctuation")
    return (f"{name} does not look valid: got {len(value)} characters ({', '.join(kinds) or 'empty'}); expected "
            f"{rule[1]}")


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
    if not value and use_keyring:
        value = (_from_keyring(s.keyring_key) or "").strip()
    if not value:
        return None
    note_secret_value(value)
    return value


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
