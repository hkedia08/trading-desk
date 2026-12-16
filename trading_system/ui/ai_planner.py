"""Opt-in Lab planner. Only independently grounded plan fields leave the server."""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .backtest_lab import infer_market, validate_symbol

MAX_GOAL = 360
MAX_REQUEST = 4096
MAX_RESPONSE = 16_384
TIMEOUT = 15
STRATEGIES = {
    "dual_ema": r"dual[- ]ema(?: trend)?",
    "rsi_reversion": r"rsi(?: mean)?(?: reversion)?",
    "mtf_regime_momentum": r"mtf(?: sma \+ ema)?|multi[- ]timeframe momentum",
    "bollinger_breakout": r"bollinger(?: band)?(?: breakout)?",
    "vol_target_trend": r"vol(?:atility)?[- ]target(?:ed)?(?: trend)?",
}
COSTS = {
    "india_delivery": r"(?:india(?:n)? )?(?:nse )?delivery",
    "india_intraday": r"(?:india(?:n)? )?(?:nse )?intraday",
    "us_zero": r"(?:us )?zero[- ]commission",
}


class AmbiguousGoal(ValueError):
    pass


class ProviderError(ValueError):
    pass


def _public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and (
        address.ipv4_mapped is not None or address.sixtofour is not None or address.teredo is not None
        or address in ipaddress.IPv6Network("64:ff9b::/96")
    ):
        return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def ground_goal(goal: str) -> dict[str, Any]:
    """Mirror the browser's constrained English grammar; reject all unmatched directives."""
    rest = original = re.sub(r"[.?]$", "", goal.strip())

    def take(pattern: str) -> re.Match[str]:
        nonlocal rest
        matches = list(re.finditer(pattern, rest, re.IGNORECASE | re.ASCII))
        if len(matches) != 1:
            raise AmbiguousGoal
        m = matches[0]
        rest = rest[:m.start()] + " " + rest[m.end():]
        return m

    slip = take(
        r"\b(?:(\d+(?:\.\d+)?)\s*(?:bps|basis points?)\s+(?:of\s+)?slippage"
        r"|slippage\s+(?:(?:of|at)\s+)?(\d+(?:\.\d+)?)\s*(?:bps|basis points?))\b"
    )
    slip_bps = float(slip[1] or slip[2])
    ticker = take(r"\b(?:on|for|ticker)\s+(?![125]\s*(?:y|years?|yrs?)\b)([a-z0-9][a-z0-9.-]*)(?=\s|,|$)")
    symbol = ticker[1].upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]*(?:\.(?:NS|BO))?", symbol) or len(symbol) > 20:
        raise AmbiguousGoal
    symbol = validate_symbol(symbol)
    bench = take(
        r"\b(?:against|benchmark(?:ed)?(?: to)?)\s+(\^NSEI|NIFTYBEES\.NS|SPY|QQQ)\b"
        r"|\b(?:no|without(?: a)?)\s+benchmark\b"
    )
    benchmark = (bench[1] or "NONE").upper()
    period = take(r"\b(?:over\s+(?:the\s+)?(?:last\s+)?)?([125])\s*(?:y|years?|yrs?)\b")
    india = infer_market(symbol) == "IN"
    if (period[0] not in original or not 0 <= slip_bps <= 200 or symbol == benchmark or
            (benchmark != "NONE" and infer_market(benchmark) != infer_market(symbol))):
        raise AmbiguousGoal
    cost = [name for name, pattern in COSTS.items() if re.search(rf"\b(?:{pattern})\b", rest, re.I | re.ASCII)]
    if len(cost) != 1 or cost[0].startswith("india_") != india:
        raise AmbiguousGoal
    take(rf"\b(?:{COSTS[cost[0]]})\b")
    matches = sorted(
        (match.start(), match.end(), name)
        for name, pattern in STRATEGIES.items()
        for match in re.finditer(rf"\b(?:{pattern})\b", rest, re.I | re.ASCII)
    )
    if (len(matches) != 2 or matches[0][2] == matches[1][2] or
            not re.search(r"\b(?:and|versus|vs)\b|,", rest[matches[0][1]:matches[1][0]], re.I | re.ASCII)):
        raise AmbiguousGoal
    for start, end, _ in reversed(matches):
        rest = rest[:start] + " " + rest[end:]
    if re.sub(
        r"\b(compare|please|test|backtest|versus|vs|and|with|using|for|the|last|at|of|after|costs?)\b|[\s,]",
        "", rest, flags=re.I | re.ASCII,
    ):
        raise AmbiguousGoal
    return {
        "clear": True, "symbol": symbol, "first": matches[0][2], "second": matches[1][2], "range": period[1] + "y",
        "benchmark": benchmark, "cost_mode": cost[0], "slippage_bps": slip_bps,
    }


@dataclass(frozen=True)
class Config:
    scheme: str
    host: str
    port: int
    path: str
    model: str
    key: str
    loopback: bool

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config | None:
        base, key, model = (env.get(f"TRADING_DESK_AI_{name}", "") for name in ("BASE_URL", "API_KEY", "MODEL"))
        if (not all((base, key, model)) or len(base) > 2048 or len(key) > 4096 or len(model) > 200 or
                not base.isascii() or any(not c.isprintable() or c.isspace() for c in base) or
                any(not 33 <= ord(c) <= 126 for c in key) or any(not c.isprintable() for c in model)):
            return None
        try:
            url = urlsplit(base)
            host = url.hostname or ""
            port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
            if (not host or "@" in url.netloc or "\\" in base or "?" in base or "#" in base or not port or
                    "%" in host or not re.fullmatch(r"(?:/[a-zA-Z0-9_.~-]+)*/?", url.path) or
                    any(p in (".", "..") for p in url.path.split("/"))):
                return None
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
                    return None
                loopback = host == "localhost"
                if not loopback and "." not in host:
                    return None
            else:
                if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                    return None
                loopback = address.is_loopback
                if not loopback and not _public_address(address):
                    return None
            if url.scheme != "https" and not (url.scheme == "http" and loopback):
                return None
        except ValueError:
            return None
        return cls(url.scheme, host, port, url.path.rstrip("/") + "/chat/completions", model, key, loopback)


def _address(cfg: Config) -> str:
    addresses = socket.getaddrinfo(cfg.host, cfg.port, type=socket.SOCK_STREAM)
    for entry in addresses:
        ip = ipaddress.ip_address(entry[4][0])
        if not (ip.is_loopback if cfg.loopback else _public_address(ip)):
            raise ProviderError("Provider address is not allowed.")
    if not addresses:
        raise ProviderError("Provider has no address.")
    return str(addresses[0][4][0])


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON fields.")
    return result


def draft_with_provider(cfg: Config, grounded: dict[str, Any]) -> dict[str, Any]:
    deadline = time.monotonic() + TIMEOUT
    conn = http.client.HTTPConnection(cfg.host, cfg.port)
    conn.auto_open = 0

    def time_left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    try:
        address = _address(cfg)
        with socket.create_connection((address, cfg.port), timeout=time_left()) as transport:
            transport.settimeout(time_left())
            if cfg.scheme == "https":
                conn.sock = ssl.create_default_context().wrap_socket(transport, server_hostname=cfg.host)
            else:
                conn.sock = transport
            connection = conn.sock

            def interrupt() -> None:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # The connection already closed.

            timer = threading.Timer(time_left(), interrupt)
            timer.daemon = True
            timer.start()
            try:
                payload = {
                    "model": cfg.model, "temperature": 0, "max_tokens": 256,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": "Return exactly this JSON plan. Do not add or change fields."},
                        {"role": "user", "content": json.dumps(grounded, separators=(",", ":"))},
                    ],
                }
                conn.request("POST", cfg.path, body=json.dumps(payload).encode(),
                             headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.key}"})
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise ProviderError("Provider rejected the draft.")
                    raw = response.read(MAX_RESPONSE + 1)
            finally:
                timer.cancel()
        if len(raw) > MAX_RESPONSE:
            raise ProviderError("Provider response exceeded the size limit.")
        envelope = json.loads(raw, object_pairs_hook=_unique_pairs)
        if len(envelope["choices"]) != 1:
            raise ValueError("Expected one choice.")
        proposed = json.loads(envelope["choices"][0]["message"]["content"], object_pairs_hook=_unique_pairs)
        if (not isinstance(proposed, dict) or proposed != grounded or proposed.get("clear") is not True or
                type(proposed.get("slippage_bps")) not in (int, float)):
            raise ValueError("Proposal differs from the verified plan.")
        return grounded
    except TimeoutError:
        raise
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError, RecursionError):
        time_left()  # A socket interrupted at the deadline can surface as EOF rather than TimeoutError.
        raise ProviderError("Configured planner did not return a verified draft.") from None
    finally:
        conn.close()


class RateLimit:
    def __init__(self) -> None:
        self._clients: dict[str, tuple[float, int]] = {}

    def take(self, ip: str) -> bool:
        now = time.monotonic()
        self._clients = {key: value for key, value in self._clients.items() if value[0] > now}
        expiry, count = self._clients.get(ip, (now + 60, 0))
        if count >= 5 or (not count and len(self._clients) >= 1024):
            return False
        self._clients[ip] = (expiry, count + 1)
        return True
