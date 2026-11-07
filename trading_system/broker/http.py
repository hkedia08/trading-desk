"""Minimal injectable HTTP transport so adapters are testable without network access."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from .errors import BrokerHttpError, TransientBrokerError

RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


@dataclass(frozen=True)
class HttpRequest:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    params: dict[str, str] | None = None
    form: dict[str, str] | None = None
    json_body: dict[str, Any] | None = None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: Any
    headers: dict[str, str] = field(default_factory=dict)


class HttpTransport(Protocol):
    def send(self, request: HttpRequest) -> HttpResponse: ...


class UrllibTransport:
    """Standard-library transport. Network errors and 429/5xx become TransientBrokerError."""

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout

    def send(self, request: HttpRequest) -> HttpResponse:
        url = request.url
        if request.params:
            url = f"{url}?{urllib.parse.urlencode(request.params)}"
        headers = dict(request.headers)
        data: bytes | None = None
        if request.form is not None:
            data = urllib.parse.urlencode(request.form).encode()
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif request.json_body is not None:
            data = json.dumps(request.json_body).encode()
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=headers, method=request.method)  # noqa: S310 - fixed https hosts
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - fixed https hosts
                return HttpResponse(resp.status, _decode(resp.read()), dict(resp.headers))
        except urllib.error.HTTPError as exc:
            body = _decode(exc.read())
            if exc.code in RETRYABLE_STATUS:
                raise TransientBrokerError(f"HTTP {exc.code}: {body}") from exc
            return HttpResponse(exc.code, body, dict(exc.headers or {}))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise TransientBrokerError(f"Network error: {exc}") from exc


def _decode(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")


def raise_for_status(response: HttpResponse, context: str) -> None:
    if response.status in RETRYABLE_STATUS:
        raise TransientBrokerError(f"{context}: HTTP {response.status}: {response.body}")
    if response.status >= 400:
        raise BrokerHttpError(response.status, f"{context}: {response.body}")
