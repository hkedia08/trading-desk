"""Polite HTTP client: per-host rate limiting, bounded retries, timeouts, no bypassing.

No credentials are used. A denial (HTTP 403, and 429 for sources that treat it as
a block) trips a circuit breaker so the client stops instead of hammering or
working around the publisher's access controls.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

import requests

from trading_system.core.clock import utc_now

from .errors import AccessDeniedError, DataUnavailableError, TransientSourceError

DEFAULT_USER_AGENT = "paper-trading-system/0.1 (+personal research; paper only)"


class _ResponseLike(Protocol):
    status_code: int
    content: bytes
    headers: Mapping[str, str]


class SessionLike(Protocol):
    def get(self, url: str, *, params: Any = ..., headers: Any = ..., timeout: Any = ...) -> _ResponseLike: ...


TRANSIENT_STATUSES: frozenset[int] = frozenset({408, 500, 502, 503, 504})  # timeout / server error: retry
REFUSED_STATUSES: frozenset[int] = frozenset({401, 403, 429})  # auth refused / rate limited: stop, never retry


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    backoff_base: float = 1.0
    backoff_max: float = 30.0
    retry_after_max: float = 60.0
    retry_statuses: frozenset[int] = frozenset({408, 425, 429, 500, 502, 503, 504})
    deny_statuses: frozenset[int] = frozenset({403})

    def backoff(self, attempt: int) -> float:
        return float(min(self.backoff_base * (2 ** attempt), self.backoff_max))


@dataclass(frozen=True)
class HttpResponse:
    url: str
    status: int
    content: bytes
    headers: Mapping[str, str]
    fetched_at: datetime

    @property
    def text(self) -> str:
        return self.content.decode("utf-8-sig", errors="replace")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8-sig"))


class RateLimiter:
    """Enforces a minimum interval between requests to the same host (thread-safe)."""

    def __init__(self, min_interval: float, *, sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.min_interval = max(0.0, min_interval)
        self._sleep = sleep
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def wait(self, key: str) -> None:
        with self._lock:
            now = self._monotonic()
            ready = self._next.get(key, now)
            delay = max(0.0, ready - now)
            self._next[key] = max(now, ready) + self.min_interval
        if delay > 0:
            self._sleep(delay)


@dataclass
class HttpClient:
    """Small wrapper over ``requests`` used by every network-facing data source."""

    name: str = "http"
    session: SessionLike | None = None
    user_agent: str = DEFAULT_USER_AGENT
    timeout: float = 20.0
    min_interval: float = 0.5
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    default_headers: Mapping[str, str] = field(default_factory=dict)
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    clock: Callable[[], datetime] = utc_now

    def __post_init__(self) -> None:
        if self.session is None:
            self.session = requests.Session()
        self._limiter = RateLimiter(self.min_interval, sleep=self.sleep, monotonic=self.monotonic)
        self._blocked = threading.Event()
        self._block_reason = ""

    @property
    def blocked(self) -> bool:
        return self._blocked.is_set()

    def reset_block(self) -> None:
        """Manual operator action only; never called automatically."""
        self._blocked.clear()
        self._block_reason = ""

    def get(self, url: str, *, params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None) -> HttpResponse:
        return self._request("GET", url, params=params, headers=headers)

    def post(self, url: str, *, data: bytes | str | None = None,
             headers: Mapping[str, str] | None = None) -> HttpResponse:
        """POST (same politeness, retries and circuit breaker as :meth:`get`)."""
        return self._request("POST", url, data=data, headers=headers)

    def block(self, reason: str) -> None:
        """Trip the circuit breaker (e.g. a source answered 200 with a login/denial page)."""
        self._block_reason = reason
        self._blocked.set()

    def _request(self, method: str, url: str, *, params: Mapping[str, Any] | None = None,
                 data: bytes | str | None = None, headers: Mapping[str, str] | None = None) -> HttpResponse:
        if self._blocked.is_set():
            raise AccessDeniedError(f"{self.name}: requests stopped after {self._block_reason}; no bypass attempted.")
        merged = {"User-Agent": self.user_agent, **dict(self.default_headers), **dict(headers or {})}
        host = urlsplit(url).netloc
        last_error: str = ""
        if self.session is None:
            raise RuntimeError(f"{self.name}: HTTP session is not initialised")
        for attempt in range(self.retry.max_attempts):
            self._limiter.wait(host)
            delay = self.retry.backoff(attempt)
            try:
                if method == "POST":
                    response = self.session.post(url, data=data, headers=merged,  # type: ignore[attr-defined]
                                                 timeout=self.timeout)
                else:
                    response = self.session.get(url, params=params, headers=merged, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout, OSError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                status = int(response.status_code)
                if 200 <= status < 300:
                    return HttpResponse(url, status, bytes(response.content), dict(response.headers), self.clock())
                if status in self.retry.deny_statuses:
                    self._block_reason = f"HTTP {status} from {host}"
                    self._blocked.set()
                    raise AccessDeniedError(
                        f"{self.name}: HTTP {status} for {url}; requests stopped, no bypass attempted.")
                if status == 404:
                    raise DataUnavailableError(f"{self.name}: HTTP 404 for {url}")
                if status not in self.retry.retry_statuses:
                    raise DataUnavailableError(f"{self.name}: HTTP {status} for {url}")
                last_error = f"HTTP {status}"
                retry_after = response.headers.get("Retry-After") if response.headers else None
                if retry_after:
                    try:
                        delay = min(max(float(retry_after), 0.0), self.retry.retry_after_max)
                    except ValueError:
                        pass
            if attempt + 1 < self.retry.max_attempts:
                self.sleep(delay)
        raise TransientSourceError(
            f"{self.name}: {url} failed after {self.retry.max_attempts} attempts ({last_error}).")
