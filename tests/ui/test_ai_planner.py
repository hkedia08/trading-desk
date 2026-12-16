from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from trading_system.ui import ai_planner as planner
from trading_system.ui.app import create_app

GOAL = "Please compare Dual EMA and RSI on AAPL over 2 years against SPY with US zero commission and 5 bps slippage."
DRAFT = "/api/lab/ai/draft"
STATUS = "/api/lab/ai/status"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    state: dict[str, Any] = {"calls": [], "mode": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append((self.path, self.headers["Authorization"], data))
            mode = state["mode"]
            if mode == "redirect":
                self.send_response(307)
                self.send_header("Location", "/private")
                self.end_headers()
                return
            if mode == "slow":
                time.sleep(0.25)
            plan = json.loads(data["messages"][-1]["content"])
            if mode == "changed":
                plan["slippage_bps"] = 25
            result = json.dumps({"choices": [{"message": {"content": json.dumps(plan)}}]}).encode()
            if mode == "oversized":
                result += b" " * planner.MAX_RESPONSE
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(result)
            except OSError:
                return

        def log_message(self, _format: str, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv("TRADING_DESK_AI_BASE_URL", f"http://127.0.0.1:{httpd.server_port}/v1")
        monkeypatch.setenv("TRADING_DESK_AI_API_KEY", "local-test-key")
        monkeypatch.setenv("TRADING_DESK_AI_MODEL", "local-test-model")
        try:
            yield state
        finally:
            httpd.shutdown()
            thread.join()


def test_disabled_and_read_only_routes(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_DESK_AI_BASE_URL", raising=False)
    with TestClient(create_app(env["cfg"]), base_url="http://127.0.0.1") as client:
        assert client.get(STATUS).json() == {"enabled": False}
        assert client.post(DRAFT, json={"goal": GOAL}).status_code == 503
        assert client.post("/api/lab/run", json={}).status_code == 405
        assert client.put(DRAFT, json={}).status_code == 405
        html = client.get("/lab").text
        assert 'id="research-server-panel"' not in html
        assert "Draft with configured AI" not in html


def test_grounding_privacy_and_ip_limit(env: dict[str, Any], provider: dict[str, Any]) -> None:
    with TestClient(create_app(env["cfg"]), base_url="http://127.0.0.1") as client:
        assert client.get(STATUS).json() == {"enabled": True}
        assert not provider["calls"]
        assert client.post(DRAFT, json={"goal": GOAL}, headers={"Origin": "https://example.com"}).status_code == 403
        assert client.post(DRAFT, content=GOAL).status_code == 415
        for clause in ("over 5 bps slippage", "5 bps fees", "5 bps slippage or 10 bps slippage"):
            assert client.post(DRAFT, json={"goal": GOAL.replace("5 bps slippage", clause)}).status_code == 422
        assert not provider["calls"]
        approved = client.post(DRAFT, json={"goal": GOAL})
        assert approved.status_code == 200 and approved.json()["proposal"] == planner.ground_goal(GOAL)
        path, key, data = provider["calls"][0]
        assert path == "/v1/chat/completions" and key == "Bearer local-test-key"
        assert GOAL not in str(data) and "Please" not in str(data)
        assert json.loads(data["messages"][-1]["content"]) == approved.json()["proposal"]
        assert client.post(DRAFT, json={"goal": "x" * 361}).status_code == 400
        assert client.post(DRAFT, json={"goal": GOAL}, headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 429
        assert len(provider["calls"]) == 1


def test_provider_failures_are_bounded_and_do_not_redirect(
    env: dict[str, Any], provider: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_app(env["cfg"]), base_url="http://127.0.0.1") as client:
        for mode in ("changed", "redirect", "oversized"):
            provider["mode"] = mode
            reply = client.post(DRAFT, json={"goal": GOAL})
            assert reply.status_code == 502 and "proposal" not in reply.json()
        assert [call[0] for call in provider["calls"]] == ["/v1/chat/completions"] * 3
        assert client.post(DRAFT, json={"goal": "x" * 5000}).status_code == 413
        provider["mode"] = "slow"
        monkeypatch.setattr(planner, "TIMEOUT", 0.1)
        assert client.post(DRAFT, json={"goal": GOAL}).status_code == 504


@pytest.mark.parametrize("url", [
    "http://example.com/v1", "https://169.254.169.254", "https://10.1.1.1", "http://127.0.0.1@evil.example",
    "file:///v1", "http://[::ffff:127.0.0.1]", "https://example.com/v1?secret=yes",
    "https://example.com/v1/../private", "https://127.0.0.1:0",
])
def test_disallowed_provider_urls(url: str) -> None:
    assert planner.Config.from_env({
        "TRADING_DESK_AI_BASE_URL": url, "TRADING_DESK_AI_API_KEY": "key", "TRADING_DESK_AI_MODEL": "model",
    }) is None


def test_checks_resolved_ip_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = planner.Config.from_env({
        "TRADING_DESK_AI_BASE_URL": "https://planner.example/v1",
        "TRADING_DESK_AI_API_KEY": "key", "TRADING_DESK_AI_MODEL": "model",
    })
    assert cfg is not None
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
    ])

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("A mixed private DNS answer must be rejected before connecting")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    with pytest.raises(planner.ProviderError):
        planner.draft_with_provider(cfg, planner.ground_goal(GOAL))
