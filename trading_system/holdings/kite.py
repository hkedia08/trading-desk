"""Opt-in, local, read-only Zerodha Kite Connect holdings sync (``GET /portfolio/holdings`` only).

Read-only is enforced by this module, **not by the credential**: a Kite Connect personal access token
is not scoped to read permissions and could place orders through other endpoints. This client can only
issue one fixed HTTPS GET to ``api.kite.trade/portfolio/holdings``: no other path or method exists, no
redirects are followed, environment proxies are ignored and the response is size-capped. Credentials
are supplied at run time by the account owner (environment or hidden prompt), used for one request and
never stored, logged, cached or echoed. Contract: https://kite.trade/docs/connect/v3/portfolio/#holdings

Mapping is fail-closed: an unexpected envelope, a missing/ill-typed field, a non-CNC product, a short
or price-discrepancy holding, a pending sale (``used_quantity``) or a non-NSE/BSE exchange rejects the
whole snapshot. Unsettled (``t1_quantity``) and margin-funded (``mtf``) quantity are never exported and
are reported. Non-equity instruments (bonds, SGBs, rights entitlements, ...) reject the snapshot unless
the owner explicitly asks to exclude them, in which case each exclusion is listed.
"""

from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from trading_system.secrets import note_secret_value

from .canonical import LIMIT, MAX_PLACES, Holding, HoldingsError, Snapshot, build_snapshot

HOLDINGS_URL = "https://api.kite.trade/portfolio/holdings"
API_HOST = "api.kite.trade"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TIMEOUT_SECONDS = 20.0
API_KEY_ENV = "TS_KITE_API_KEY"
ACCESS_TOKEN_ENV = "TS_KITE_ACCESS_TOKEN"  # noqa: S105 - environment variable name, not a value

_CREDENTIAL = re.compile(r"[A-Za-z0-9]{6,128}")
_EQUITY_ISIN = re.compile(r"INE[A-Z0-9]{4}01[A-Z0-9]{2}[0-9]")  # Indian equity share (security type 01)
_FUND_ISIN = re.compile(r"INF[A-Z0-9]{8}[0-9]")  # fund units, incl. exchange-traded funds
_EXCHANGES = frozenset({"NSE", "BSE"})
_QUANTUM = Decimal(1).scaleb(-MAX_PLACES)


class KiteSyncError(RuntimeError):
    """Sync failed closed; messages never contain credentials, account identifiers or raw bodies."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    content_type: str
    body: bytes


Transport = Callable[[str, Mapping[str, str]], HttpResponse]


@dataclass(frozen=True)
class Credentials:
    api_key: str
    access_token: str = field(repr=False)

    def __post_init__(self) -> None:
        for name, value in (("API key", self.api_key), ("access token", self.access_token)):
            if not _CREDENTIAL.fullmatch(value or ""):
                raise KiteSyncError(f"Kite {name} is missing or not in the expected format (value not shown).")
        note_secret_value(self.access_token)


@dataclass(frozen=True)
class SyncResult:
    snapshot: Snapshot
    notes: tuple[str, ...]
    excluded: tuple[str, ...]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def build_opener() -> urllib.request.OpenerDirector:
    """HTTPS opener with certificate verification, no proxies and no redirects."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                                       _NoRedirect())


def _read_capped(stream: Any) -> bytes:
    body = stream.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise KiteSyncError("Kite response exceeds the 4 MiB limit; nothing exported.")
    return bytes(body)


def urllib_transport(url: str, headers: Mapping[str, str]) -> HttpResponse:
    """Default transport: one GET to the fixed holdings URL."""
    if url != HOLDINGS_URL:
        raise KiteSyncError("refusing a request outside the read-only holdings endpoint")
    request = urllib.request.Request(url, headers=dict(headers), method="GET")  # noqa: S310 - fixed https URL
    try:
        with build_opener().open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.geturl() != HOLDINGS_URL:
                raise KiteSyncError("Kite response came from an unexpected location; nothing exported.")
            return HttpResponse(response.status, response.headers.get("Content-Type", ""), _read_capped(response))
    except urllib.error.HTTPError as exc:
        body = _read_capped(exc) if exc.fp is not None else b""
        return HttpResponse(exc.code, exc.headers.get("Content-Type", "") if exc.headers else "", body)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise KiteSyncError(f"Could not reach Kite ({type(exc).__name__}); nothing exported.") from None


def fetch_holdings(credentials: Credentials, transport: Transport = urllib_transport) -> list[Any]:
    """Issue the single read-only GET and return the validated ``data`` list."""
    headers = {"X-Kite-Version": "3", "Accept": "application/json",
               "Authorization": f"token {credentials.api_key}:{credentials.access_token}"}
    response = transport(HOLDINGS_URL, headers)
    if not response.content_type.split(";")[0].strip().lower() == "application/json":
        raise KiteSyncError(f"Kite returned HTTP {response.status} without JSON; nothing exported.")
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise KiteSyncError(f"Kite returned HTTP {response.status} with invalid JSON; nothing exported.") from None
    if response.status != 200 or not isinstance(payload, dict) or payload.get("status") != "success":
        error_type = payload.get("error_type") if isinstance(payload, dict) else None
        error_type = error_type if isinstance(error_type, str) and error_type.isalnum() else "unknown error"
        hint = (" The session expired or was invalidated; log in again to get a new access token."
                if error_type == "TokenException" else "")
        raise KiteSyncError(f"Kite returned HTTP {response.status} ({error_type}); nothing exported.{hint}")
    return holdings_list(payload)


def holdings_list(payload: Any) -> list[Any]:
    """Accept a holdings response envelope (``{"status": "success", "data": [...]}``) or a bare list."""
    if isinstance(payload, dict):
        if payload.get("status") != "success" or "data" not in payload:
            raise KiteSyncError("Not a successful Kite holdings response; nothing exported.")
        payload = payload["data"]
    if not isinstance(payload, list):
        raise KiteSyncError("Kite holdings data is not a list; nothing exported.")
    return payload


def _int(item: Mapping[str, Any], key: str, *, required: bool = True) -> int:
    value = item.get(key)
    if value is None and not required:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"missing or non-integer {key}")
    if value < 0:
        raise ValueError(f"negative {key}")
    return value


def _str(item: Mapping[str, Any], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing {key}")
    return value.strip()


def _price(item: Mapping[str, Any], key: str) -> Decimal:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"missing or non-numeric {key}")
    price = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    if not price.is_finite() or price <= 0:
        raise ValueError(f"{key} must be positive (resolve zero-cost or unpriced lots at source)")
    if price > LIMIT:
        raise ValueError(f"{key} exceeds supported limit")
    return price


def map_holdings(items: list[Any], *, asof: date, today: date, exclude_unsupported: bool = False) -> SyncResult:
    """Map Kite holdings to a validated INR canonical snapshot or raise (nothing partial)."""
    errors: list[str] = []
    notes: list[str] = []
    excluded: list[str] = []
    rows: list[Holding] = []
    for index, item in enumerate(items, start=1):
        label = f"item {index}"
        try:
            if not isinstance(item, dict):
                raise ValueError("not an object")
            symbol = _str(item, "tradingsymbol")
            label = symbol[:40] if symbol.isascii() else label
            exchange = _str(item, "exchange").upper()
            product = _str(item, "product").upper()
            isin = _str(item, "isin").upper()
            settled = _int(item, "quantity")
            unsettled = _int(item, "t1_quantity")
            if exchange not in _EXCHANGES:
                raise ValueError(f"unsupported exchange {exchange[:8]!r}; NSE/BSE cash equities only")
            if product != "CNC":
                raise ValueError(f"unsupported product {product[:8]!r}; delivery (CNC) holdings only")
            if item.get("discrepancy") is not False and item.get("discrepancy") is not None:
                raise ValueError("Kite flags a holding discrepancy; resolve it with the broker first")
            if _int(item, "short_quantity", required=False):
                raise ValueError("short quantity present; long-only holdings only")
            if _int(item, "used_quantity", required=False):
                raise ValueError("part of this holding was sold and is awaiting settlement; rerun after settlement")
            mtf = item.get("mtf")
            if mtf is not None and not isinstance(mtf, dict):
                raise ValueError("unexpected mtf field")
            if mtf and _int(mtf, "quantity", required=False):
                notes.append(f"{label}: margin-funded (MTF) quantity not exported.")
            if not (_EQUITY_ISIN.fullmatch(isin) or _FUND_ISIN.fullmatch(isin)):
                if not exclude_unsupported:
                    raise ValueError("not a listed equity share or exchange-traded fund (bond, gold bond, rights "
                                     "or other); rerun with --exclude-unsupported to leave it out")
                excluded.append(f"{label}: not an equity share or exchange-traded fund.")
                continue
            if settled == 0:
                excluded.append(f"{label}: no settled quantity"
                                + (" (T+1 quantity awaiting settlement)." if unsettled else "."))
                continue
            if unsettled:
                notes.append(f"{label}: {unsettled} unsettled (T+1) shares not exported; settled quantity only.")
            if _int(item, "collateral_quantity", required=False):
                notes.append(f"{label}: some shares are pledged as collateral; they remain in your holdings.")
            average = _price(item, "average_price")
            last = _price(item, "last_price")
            rounded = average.quantize(_QUANTUM, rounding=ROUND_HALF_EVEN)
            if rounded != average:
                notes.append(f"{label}: average price rounded to 8 decimals.")
            rows.append(Holding(symbol, Decimal(settled), rounded, last))
        except ValueError as exc:
            errors.append(f"{label}: {exc}.")
    if errors:
        raise HoldingsError(f"No export produced. {len(errors)} Kite holding(s) are unsupported or incomplete:",
                            tuple(errors))
    return SyncResult(build_snapshot("INR", asof, rows, today=today), tuple(notes), tuple(excluded))
