"""Offline tests for the polite HTTP client and per-host rate limiter."""

from __future__ import annotations

import hashlib
import json

import pytest
import requests
from data_testkit import FakeResponse, FakeSession, fake_http, fixed_now, utc

from trading_system.data.errors import (
    AccessDeniedError,
    DataUnavailableError,
    TransientSourceError,
)
from trading_system.data.http import (
    DEFAULT_USER_AGENT,
    HttpClient,
    HttpResponse,
    RateLimiter,
    RetryPolicy,
)

URL = "https://example.test/data.json"


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


# --------------------------------------------------------------------- success


def test_success_returns_http_response_with_hash_text_and_json(session: FakeSession) -> None:
    body = json.dumps({"a": 1, "b": [1, 2]}).encode()
    session.add("example.test", FakeResponse(200, body, {"Content-Type": "application/json"}))
    fetched = utc(2024, 11, 9, 12)
    client = fake_http(session, clock=fixed_now(fetched))

    response = client.get(URL, params={"x": 1})

    assert isinstance(response, HttpResponse)
    assert response.status == 200
    assert response.url == URL
    assert response.content == body
    assert response.text == body.decode()
    assert response.json() == {"a": 1, "b": [1, 2]}
    assert response.sha256 == hashlib.sha256(body).hexdigest()
    assert response.headers["Content-Type"] == "application/json"
    assert response.fetched_at == fetched
    assert session.calls[0]["params"] == {"x": 1}
    assert client.sleeps == []


def test_text_and_json_strip_utf8_bom(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(200, b"\xef\xbb\xbf{\"k\": \"v\"}"))
    response = fake_http(session).get(URL)
    assert response.text == '{"k": "v"}'
    assert response.json() == {"k": "v"}


def test_user_agent_default_and_call_headers_are_merged(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(200, b"ok"))
    client = fake_http(session, default_headers={"Accept": "*/*", "Referer": "https://ref.test/"}, timeout=7.5)

    client.get(URL, headers={"Referer": "https://override.test/", "X-Extra": "1"})

    call = session.calls[0]
    assert call["headers"] == {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*",
                               "Referer": "https://override.test/", "X-Extra": "1"}
    assert call["timeout"] == 7.5


def test_custom_user_agent_used(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(200, b"ok"))
    fake_http(session, user_agent="Mozilla/5.0").get(URL)
    assert session.calls[0]["headers"]["User-Agent"] == "Mozilla/5.0"


# ------------------------------------------------------------- client errors


def test_404_raises_data_unavailable_without_retry(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(404, b"missing"))
    client = fake_http(session)
    with pytest.raises(DataUnavailableError):
        client.get(URL)
    assert len(session.calls) == 1
    assert client.sleeps == []
    assert not client.blocked


def test_non_retryable_400_raises_data_unavailable(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(400, b"bad request"))
    client = fake_http(session)
    with pytest.raises(DataUnavailableError, match="HTTP 400"):
        client.get(URL)
    assert len(session.calls) == 1
    assert not client.blocked


def test_403_raises_access_denied_and_blocks_until_reset(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(403, b"denied"), FakeResponse(200, b"ok"))
    client = fake_http(session, name="src")

    with pytest.raises(AccessDeniedError):
        client.get(URL)
    assert client.blocked
    assert len(session.calls) == 1

    with pytest.raises(AccessDeniedError, match="requests stopped"):
        client.get("https://other-host.test/x")
    assert len(session.calls) == 1, "a blocked client must not touch the session"

    client.reset_block()
    assert not client.blocked
    assert client.get(URL).content == b"ok"
    assert len(session.calls) == 2


def test_429_in_deny_statuses_blocks_like_403(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(429, b"slow down", {"Retry-After": "1"}))
    client = fake_http(session, retry=RetryPolicy(deny_statuses=frozenset({403, 429})))

    with pytest.raises(AccessDeniedError):
        client.get(URL)
    assert client.blocked
    assert client.sleeps == []
    with pytest.raises(AccessDeniedError):
        client.get(URL)
    assert len(session.calls) == 1


def test_429_without_deny_is_retried(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(429, b""), FakeResponse(200, b"ok"))
    client = fake_http(session)
    assert client.get(URL).content == b"ok"
    assert not client.blocked
    assert client.sleeps == [1.0]


# --------------------------------------------------------------------- retries


def test_retryable_503_then_200_succeeds_after_backoff(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(503), FakeResponse(503), FakeResponse(200, b"ok"))
    client = fake_http(session, retry=RetryPolicy(max_attempts=4, backoff_base=0.5))

    assert client.get(URL).content == b"ok"
    assert len(session.calls) == 3
    assert client.sleeps == [0.5, 1.0]


def test_backoff_is_exponential_and_capped_then_transient_error(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(503))
    client = fake_http(session, retry=RetryPolicy(max_attempts=5, backoff_base=2.0, backoff_max=5.0))

    with pytest.raises(TransientSourceError, match="5 attempts"):
        client.get(URL)
    assert len(session.calls) == 5
    assert client.sleeps == [2.0, 4.0, 5.0, 5.0]  # no sleep after the final attempt
    assert not client.blocked


def test_retry_policy_backoff_values() -> None:
    policy = RetryPolicy(backoff_base=1.0, backoff_max=30.0)
    assert [policy.backoff(a) for a in range(7)] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_retry_after_header_is_honored(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(503, b"", {"Retry-After": "7"}), FakeResponse(200, b"ok"))
    client = fake_http(session)
    assert client.get(URL).content == b"ok"
    assert client.sleeps == [7.0]


def test_retry_after_is_capped_by_retry_after_max(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(503, b"", {"Retry-After": "3600"}), FakeResponse(200, b"ok"))
    client = fake_http(session, retry=RetryPolicy(retry_after_max=12.0))
    client.get(URL)
    assert client.sleeps == [12.0]


def test_unparseable_retry_after_falls_back_to_backoff(session: FakeSession) -> None:
    session.add("example.test", FakeResponse(502, b"", {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
                FakeResponse(200, b"ok"))
    client = fake_http(session, retry=RetryPolicy(backoff_base=3.0))
    client.get(URL)
    assert client.sleeps == [3.0]


@pytest.mark.parametrize("exc", [requests.ConnectionError("reset"), requests.Timeout("slow")])
def test_network_errors_are_retried_then_raise_transient(session: FakeSession, exc: Exception) -> None:
    session.add("example.test", exc)
    client = fake_http(session, retry=RetryPolicy(max_attempts=3, backoff_base=1.0))

    with pytest.raises(TransientSourceError, match=type(exc).__name__):
        client.get(URL)
    assert len(session.calls) == 3
    assert client.sleeps == [1.0, 2.0]
    assert not client.blocked


def test_network_error_then_success(session: FakeSession) -> None:
    session.add("example.test", requests.ConnectionError("reset"), FakeResponse(200, b"ok"))
    client = fake_http(session)
    assert client.get(URL).content == b"ok"
    assert client.sleeps == [1.0]


# ---------------------------------------------------------------- rate limiter


def test_rate_limiter_enforces_min_interval_per_host() -> None:
    clock, sleeps = FakeClock(), []
    limiter = RateLimiter(1.0, sleep=sleeps.append, monotonic=clock)

    limiter.wait("a.test")
    assert sleeps == []
    clock.now = 0.25
    limiter.wait("a.test")
    assert sleeps == [0.75]
    limiter.wait("b.test")  # independent host: no wait
    assert sleeps == [0.75]
    clock.now = 5.0  # long after both reservations
    limiter.wait("a.test")
    limiter.wait("b.test")
    assert sleeps == [0.75]


def test_rate_limiter_queues_back_to_back_requests() -> None:
    clock, sleeps = FakeClock(10.0), []
    limiter = RateLimiter(2.0, sleep=sleeps.append, monotonic=clock)
    for _ in range(3):
        limiter.wait("h")
    assert sleeps == [2.0, 4.0]


def test_rate_limiter_negative_interval_is_clamped() -> None:
    sleeps: list[float] = []
    limiter = RateLimiter(-5.0, sleep=sleeps.append, monotonic=FakeClock())
    limiter.wait("h")
    limiter.wait("h")
    assert limiter.min_interval == 0.0
    assert sleeps == []


def test_client_rate_limits_same_host_but_not_other_hosts(session: FakeSession) -> None:
    session.add(".test", FakeResponse(200, b"ok"))
    clock, sleeps = FakeClock(), []
    client = HttpClient(name="rl", session=session, min_interval=1.5, sleep=sleeps.append, monotonic=clock)

    client.get("https://one.test/a")
    client.get("https://two.test/a")
    assert sleeps == []
    client.get("https://one.test/b")
    assert sleeps == [1.5]
