"""Opt-in accounts: OIDC sign-in, isolation, persistence, reruns, refresh inbox, privacy controls.

All tests use an in-process development OIDC provider and a disposable database file per test; no network,
real identities or real customer data.
"""

from __future__ import annotations

import ast
import json
import os
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
import sqlalchemy as sa
from starlette.testclient import TestClient

from trading_system.saas import billing, email, research
from trading_system.saas.__main__ import main as saas_main
from trading_system.saas.config import DeploymentGuardError, SaasConfig
from trading_system.saas.store import SCHEMA_VERSION, Store
from trading_system.ui import backtest_lab as lab
from trading_system.ui.app import create_app

from .conftest import CLIENT_ID, ISSUER, OFFLINE_PLAN, ORIGIN, SECRET, Desk, db_url, make_desk

ROOT = Path(__file__).resolve().parents[2]


def save(client: Any, headers: dict[str, str], plan: dict[str, Any] | None = None, name: str = "Plan") -> Any:
    return client.post("/api/research", json={"name": name, "plan": plan or OFFLINE_PLAN}, headers=headers)


# ---------------------------------------------------------------------- disabled by default


def test_disabled_by_default_keeps_anonymous_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desk = make_desk(tmp_path, monkeypatch)
    for key in ("SAAS_ENABLED", "SAAS_OIDC_ISSUER", "SAAS_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    client = TestClient(create_app(desk.app.state.cfg), base_url="http://127.0.0.1")
    account = client.get("/api/account")
    assert account.json() == {"enabled": False, "authenticated": False}
    assert account.headers["cache-control"] == "no-store"
    assert client.get("/auth/login", follow_redirects=False).status_code == 404
    assert client.get("/workspace").status_code == 404
    assert client.post("/api/research", json={}).status_code == 405
    assert client.post("/auth/logout").status_code == 405
    for page in ("/", "/lab", "/paper"):
        html = client.get(page).text
        assert "account.js" not in html and "account-slot" not in html


@pytest.mark.parametrize("overrides", [
    {"SAAS_OIDC_CLIENT_SECRET": ""},                       # partial config
    {"SAAS_DATABASE_URL": "sqlite:///:memory:"},           # no in-memory production fallback
    {"SAAS_DATABASE_URL": "sqlite://"},
    {"SAAS_PUBLIC_ORIGIN": "http://desk.test"},            # http only on loopback
    {"SAAS_OIDC_ISSUER": "ftp://idp.test"},
    {"SAAS_ENABLED": "true"},                              # only the exact opt-in value
])
def test_partial_or_invalid_config_never_simulates_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], caplog: pytest.LogCaptureFixture,
) -> None:
    desk = make_desk(tmp_path, monkeypatch)  # sets a valid environment
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    client = TestClient(create_app(desk.app.state.cfg, allowed_hosts=["desk.test"]), base_url=ORIGIN)
    assert client.get("/api/account").json() == {"enabled": False, "authenticated": False}
    assert client.get("/auth/login", follow_redirects=False).status_code == 404
    assert "test-only-secret" not in caplog.text


def test_default_hosts_admit_only_the_configured_public_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desk = make_desk(tmp_path, monkeypatch)
    app = create_app(desk.app.state.cfg, saas_options={"transport": desk.bridge})  # serve()'s default hosts
    assert TestClient(app, base_url=ORIGIN).get("/api/account").json()["enabled"] is True
    assert TestClient(app, base_url="http://127.0.0.1").get("/api/account").status_code == 200
    assert TestClient(app, base_url="https://other.test").get("/api/account").status_code == 400


# ---------------------------------------------------------------------- deployment guard (host migration)


def test_matching_deployment_guard_keeps_the_same_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAAS_EXPECTED_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("SAAS_EXPECTED_OIDC_CLIENT_ID", CLIENT_ID)
    desk = make_desk(tmp_path, monkeypatch)
    client, headers = desk.signed_in("alice")
    assert save(client, headers).status_code == 201
    moved = make_desk(tmp_path, monkeypatch)  # same database, issuer and client: a "new host"
    client, _ = moved.signed_in("alice")
    assert len(client.get("/api/research").json()["records"]) == 1


@pytest.mark.parametrize("overrides", [
    {"SAAS_EXPECTED_OIDC_CLIENT_ID": None},                                    # only one expected setting
    {"SAAS_EXPECTED_OIDC_ISSUER": ""},                                         # explicitly blank still arms it
    {"SAAS_EXPECTED_OIDC_ISSUER": ISSUER + "/"},                               # byte-exact, trailing slash
    {"SAAS_OIDC_ISSUER": " " + ISSUER},                                        # whitespace is not exact
    {"SAAS_EXPECTED_OIDC_CLIENT_ID": "other-registration"},                    # different app registration
    {"SAAS_ENABLED": "0"},                                                     # no silent guest fallback
    {"SAAS_OIDC_CLIENT_SECRET": ""},                                           # incomplete account settings
])
def test_failed_deployment_guard_stops_before_migration_or_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], overrides: dict[str, str | None],
) -> None:
    cfg = make_desk(tmp_path, monkeypatch).app.state.cfg
    caplog.clear()
    capsys.readouterr()
    target = tmp_path / "guarded.sqlite"
    env = {"SAAS_EXPECTED_OIDC_ISSUER": ISSUER, "SAAS_EXPECTED_OIDC_CLIENT_ID": CLIENT_ID,
           "SAAS_DATABASE_URL": f"sqlite:///{target.as_posix()}", **overrides}
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(DeploymentGuardError) as info:
        create_app(cfg, allowed_hosts=["desk.test"])
    assert saas_main(["migrate"]) == 2
    output = str(info.value) + capsys.readouterr().out + caplog.text
    assert "guard failed" in output
    assert not any(secret in output for secret in (SECRET, ISSUER, "other-registration"))
    assert not target.exists()


def test_guard_off_keeps_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("SAAS_EXPECTED_OIDC_ISSUER", "SAAS_EXPECTED_OIDC_CLIENT_ID", "BILLING_ENABLED", "EMAIL_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    desk = make_desk(tmp_path, monkeypatch)
    monkeypatch.setenv("SAAS_ENABLED", "0")
    client = TestClient(create_app(desk.app.state.cfg), base_url="http://127.0.0.1")
    assert client.get("/api/account").json() == {"enabled": False, "authenticated": False}
    monkeypatch.setenv("SAAS_ENABLED", "1")
    monkeypatch.delenv("SAAS_REFRESH_WORKER")
    cfg = SaasConfig.from_env(os.environ)
    assert cfg is not None and cfg.refresh_worker is True
    assert billing.BillingConfig.from_env(os.environ) is None and email.EmailConfig.from_env(os.environ) is None


# ---------------------------------------------------------------------- sign-in


def _cookies(response: Any) -> dict[str, str]:
    return {c.split("=", 1)[0]: c for c in response.headers.get_list("set-cookie")}


def test_login_uses_pkce_state_nonce_and_sets_host_only_secure_session(desk: Desk) -> None:
    client = desk.client()
    start = client.get("/auth/login?next=/lab", follow_redirects=False)
    flow = _cookies(start)["__Host-td_auth_flow"].lower()
    assert all(part in flow for part in ("secure", "httponly", "samesite=lax", "path=/", "max-age=600"))
    assert "domain=" not in flow
    params = dict(parse_qsl(urlsplit(start.headers["location"]).query))
    assert params["code_challenge_method"] == "S256" and len(params["code_challenge"]) == 43
    assert params["redirect_uri"] == f"{ORIGIN}/auth/callback" and params["client_id"] == "trading-desk"
    assert len(params["state"]) >= 32 and len(params["nonce"]) >= 32 and "code_verifier" not in params
    approved = desk.idp.post("/authorize", data={**params, "user": "alice"}, follow_redirects=False)
    back = urlsplit(approved.headers["location"])
    done = client.get(f"{back.path}?{back.query}", follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"] == "/lab"
    cookies = _cookies(done)
    assert "max-age=0" in cookies["__Host-td_auth_flow"].lower()  # the one-use flow cookie is cleared
    cookie = cookies["__Host-td_session"]
    lowered = cookie.lower()
    assert "secure" in lowered and "httponly" in lowered and "samesite=lax" in lowered and "path=/" in lowered
    assert "domain=" not in lowered
    account = client.get("/api/account")
    assert account.headers["cache-control"] == "no-store"
    body = account.json()
    assert body["enabled"] and body["authenticated"] and body["display_name"] == "Alice Example"
    assert set(body) == {
        "enabled", "authenticated", "display_name", "csrf", "preferences", "unread", "billing", "email",
    }
    # The state is single use: replaying the callback cannot create another session.
    replay = desk.client().get(f"{back.path}?{back.query}", follow_redirects=False)
    assert replay.status_code == 400 and "already used" in replay.text


def test_callback_is_bound_to_the_browser_that_started_sign_in(desk: Desk) -> None:
    victim, attacker = desk.client(), desk.client()
    start = attacker.get("/auth/login", follow_redirects=False)
    params = dict(parse_qsl(urlsplit(start.headers["location"]).query))
    approved = desk.idp.post("/authorize", data={**params, "user": "bob"}, follow_redirects=False)
    back = urlsplit(approved.headers["location"])
    # Login CSRF: another browser presenting the attacker's code + state is refused and the state is spent.
    forced = victim.get(f"{back.path}?{back.query}", follow_redirects=False)
    assert forced.status_code == 400 and "another browser" in forced.text
    assert "__Host-td_session" not in _cookies(forced)
    assert "max-age=0" in _cookies(forced)["__Host-td_auth_flow"].lower()
    assert victim.get("/api/account").json()["authenticated"] is False
    assert attacker.get(f"{back.path}?{back.query}", follow_redirects=False).status_code == 400  # spent
    # A forged flow cookie does not help either.
    start = attacker.get("/auth/login", follow_redirects=False)
    params = dict(parse_qsl(urlsplit(start.headers["location"]).query))
    back = urlsplit(desk.idp.post("/authorize", data={**params, "user": "bob"},
                                  follow_redirects=False).headers["location"])
    victim.cookies.set("__Host-td_auth_flow", "guessed", domain="desk.test")
    assert victim.get(f"{back.path}?{back.query}", follow_redirects=False).status_code == 400


def test_provider_error_clears_the_flow_cookie(desk: Desk) -> None:
    client = desk.client()
    start = client.get("/auth/login", follow_redirects=False)
    state = dict(parse_qsl(urlsplit(start.headers["location"]).query))["state"]
    refused = client.get(f"/auth/callback?error=access_denied&state={state}", follow_redirects=False)
    assert refused.status_code == 400 and "cancelled" in refused.text
    assert "max-age=0" in _cookies(refused)["__Host-td_auth_flow"].lower()


def test_signing_in_again_revokes_the_replaced_session(desk: Desk) -> None:
    client, _ = desk.signed_in("alice")
    old = client.cookies.get("__Host-td_session") or ""
    assert desk.login(client, "bob").status_code == 303  # same browser, new sign-in
    assert client.get("/api/account").json()["display_name"] == "Bob Example"
    stale = desk.client()
    stale.cookies.set("__Host-td_session", old, domain="desk.test")
    assert stale.get("/api/account").json()["authenticated"] is False


def test_issuer_is_matched_exactly_including_trailing_slash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desk = make_desk(tmp_path, monkeypatch, issuer="https://idp.test/")
    assert desk.app.state.saas.cfg.issuer == "https://idp.test/"
    _client, _ = desk.signed_in("alice")
    assert "GET /.well-known/openid-configuration" in desk.bridge.calls
    # The same provider advertising the issuer without the slash is a different issuer.
    other = make_desk(tmp_path, monkeypatch, "other", issuer="https://idp.test/")
    other.provider.issuer = "https://idp.test"
    response = other.client().get("/auth/login", follow_redirects=False)
    assert response.status_code == 503 and "does not match" in response.text


def test_auth_query_strings_are_redacted_from_access_logs() -> None:
    import logging

    from trading_system.saas.routes import RedactAuthQuery

    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:1", "GET", "/auth/callback?code=SECRETCODE&state=S", "1.1", 303), None)
    assert RedactAuthQuery().filter(record) and "SECRETCODE" not in record.getMessage()
    assert "/auth/callback" in record.getMessage()


def test_untrusted_return_path_falls_back_to_workspace(desk: Desk) -> None:
    client = desk.client()
    done = desk.login(client, "alice", next_path="https://evil.example/")
    assert done.headers["location"] == "/workspace"


@pytest.mark.parametrize("claims", [
    {"aud": "another-app"}, {"iss": "https://evil.example"}, {"iss": "https://idp.test/"}, {"nonce": "replayed"},
    {"exp": 1}, {"aud": ["trading-desk", "other"], "azp": "other"}, {"aud": ["trading-desk", "other"]},
    {"azp": "other"},
])
def test_invalid_id_tokens_are_rejected(desk: Desk, claims: dict[str, Any]) -> None:
    desk.provider.claim_overrides = claims
    client = desk.client()
    done = desk.login(client, "alice")
    assert done.status_code == 400 and "__Host-td_session" not in _cookies(done)
    assert client.get("/api/account").json()["authenticated"] is False


def test_matching_azp_is_accepted(desk: Desk) -> None:
    desk.provider.claim_overrides = {"aud": ["trading-desk", "api://other"], "azp": "trading-desk"}
    assert desk.login(desk.client(), "alice").status_code == 303


def test_concurrent_startups_migrate_once(tmp_path: Path) -> None:
    import threading

    from .conftest import PG_URL

    if not PG_URL:
        pytest.skip("needs the disposable PostgreSQL contract database (SAAS_TEST_DATABASE_URL)")
    url = db_url(tmp_path, "race")
    stores = [Store(url) for _ in range(4)]
    results: list[Any] = []

    def start(store: Store) -> None:
        try:
            results.append(store.migrate())
        except Exception as exc:  # pragma: no cover - reported by the assertion below
            results.append(exc)

    threads = [threading.Thread(target=start, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert results == [SCHEMA_VERSION] * 4


def test_tampered_signature_and_unknown_state_are_rejected(desk: Desk) -> None:
    from joserfc.jwk import RSAKey

    desk.provider.key = RSAKey.generate_key(2048, parameters={"kid": "dev-1"})
    client = desk.client()
    start = client.get("/auth/login", follow_redirects=False)  # discovery + JWKS cached with the old key
    desk.provider.key = RSAKey.generate_key(2048, parameters={"kid": "dev-1"})  # rotate after caching
    params = dict(parse_qsl(urlsplit(start.headers["location"]).query))
    approved = desk.idp.post("/authorize", data={**params, "user": "alice"}, follow_redirects=False)
    back = urlsplit(approved.headers["location"])
    # A key rotation is picked up by one forced JWKS refresh, so the provider's new key verifies.
    assert client.get(f"{back.path}?{back.query}", follow_redirects=False).status_code == 303
    assert desk.client().get("/auth/callback?code=x&state=forged").status_code == 400
    assert desk.client().get("/auth/callback?error=access_denied").status_code == 400


def test_unreachable_provider_shows_honest_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_system.saas.oidc import http

    class Down(http.BaseTransport):
        def handle_request(self, request: Any) -> Any:
            raise http.ConnectError("down", request=request)

    desk = make_desk(tmp_path, monkeypatch, transport=Down())
    response = desk.client().get("/auth/login", follow_redirects=False)
    assert response.status_code in (502, 503) and "unavailable" in response.text
    assert "set-cookie" not in response.headers


# ---------------------------------------------------------------------- write protection


def test_writes_need_session_same_origin_and_csrf(desk: Desk) -> None:
    client, headers = desk.signed_in("alice")
    assert save(client, {"X-CSRF-Token": headers["X-CSRF-Token"]}).status_code == 403  # no Origin
    assert save(client, {**headers, "Origin": "https://evil.example"}).status_code == 403
    assert save(client, {**headers, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert save(client, {**headers, "X-CSRF-Token": "wrong"}).status_code == 403
    assert client.post("/api/research", content=b"name=x", headers={**headers, "Content-Type": "text/plain"}
                       ).status_code == 415
    anonymous = desk.client()
    assert save(anonymous, {"Origin": ORIGIN, "X-CSRF-Token": "x"}).status_code == 401
    # Everything outside the narrow allowlist stays read-only, including the broker/ledger-backed pages.
    for method, path in [("POST", "/api/lab/run"), ("POST", "/api/positions"), ("PUT", "/api/research"),
                         ("DELETE", "/api/research"), ("POST", "/api/research/../../paper"), ("PATCH", "/")]:
        assert client.request(method, path, headers=headers).status_code == 405, (method, path)


def test_plan_accepts_public_lab_settings_only(desk: Desk) -> None:
    client, headers = desk.signed_in("alice")
    leaked = {**OFFLINE_PLAN, "holdings": "RELIANCE,10,100"}
    response = save(client, headers, leaked)
    assert response.status_code == 400
    assert client.get("/api/research").json()["records"] == []
    assert save(client, headers, {**OFFLINE_PLAN, "symbol": "../etc"}).status_code == 400


# ---------------------------------------------------------------------- two customers, persistence, devices


def test_two_customers_are_isolated(desk: Desk) -> None:
    alice, ah = desk.signed_in("alice")
    bob, bh = desk.signed_in("bob")
    created = save(alice, ah, name="Alice plan")
    assert created.status_code == 201, created.text
    record = created.json()["record"]
    run_id = record["runs"][0]["id"]
    assert bob.get("/api/research").json()["records"] == []
    for path in (f"/api/research/{record['id']}", f"/api/research/{record['id']}/runs/{run_id}",
                 "/api/lab/plan-link?id=" + record["id"]):
        assert bob.get(path).status_code == 404
    other = save(bob, bh, name="Bob plan").json()["record"]
    assert bob.get(f"/api/research/compare?runs={run_id},{other['runs'][0]['id']}").status_code == 404
    for action, body in (("rerun", {}), ("schedule", {"every_hours": 24}), ("rename", {"name": "x"}),
                         ("delete", {"confirm": True})):
        assert bob.post(f"/api/research/{record['id']}/{action}", json=body, headers=bh).status_code == 404
    assert [r["name"] for r in alice.get("/api/research").json()["records"]] == ["Alice plan"]
    assert "Alice plan" not in json.dumps(bob.get("/api/account/export").json())


def test_saved_research_persists_across_restart_and_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = make_desk(tmp_path, monkeypatch)
    laptop, headers = first.signed_in("alice")
    record = save(laptop, headers, name="Cross-device").json()["record"]
    saved_summary = record["runs"][0]["summary"]
    assert saved_summary["provenance"]["data_source_kind"] == "synthetic"
    assert saved_summary["provenance"]["engine_version"] and saved_summary["provenance"]["data_fingerprint"]

    restarted = make_desk(tmp_path, monkeypatch)  # new process, same database
    phone, _ = restarted.signed_in("alice")
    records = phone.get("/api/research").json()["records"]
    assert [r["name"] for r in records] == ["Cross-device"]
    detail = phone.get(f"/api/research/{record['id']}").json()["record"]
    assert detail["runs"][0]["summary"] == saved_summary
    full = phone.get(f"/api/research/{record['id']}/runs/{detail['runs'][0]['id']}").json()["run"]
    assert full["result"]["params"]["symbol"] == "RELIANCE.NS" and full["result"]["ok"] is True
    # The laptop's server-side session also survived the restart.
    resumed = restarted.client()
    resumed.cookies.set("__Host-td_session", laptop.cookies.get("__Host-td_session") or "", domain="desk.test")
    assert resumed.get("/api/account").json()["authenticated"] is True
    link = phone.get(f"/api/lab/plan-link?id={record['id']}").json()["href"]
    assert link.startswith("/lab?") and "symbol=RELIANCE.NS" in link and "offline=1" in link


# ---------------------------------------------------------------------- rerun, compare, honest failures


def test_rerun_history_and_comparability(desk: Desk) -> None:
    client, headers = desk.signed_in("alice")
    record = save(client, headers).json()["record"]
    rerun = client.post(f"/api/research/{record['id']}/rerun", json={}, headers=headers)
    assert rerun.status_code == 200 and rerun.json()["run"]["status"] == "ok"
    runs = [r["id"] for r in rerun.json()["record"]["runs"]]
    assert len(runs) == 2
    same = client.get(f"/api/research/compare?runs={','.join(runs)}").json()
    assert same["comparable"] is True
    # Identical inputs give identical outcomes: an honest tie, both ranked 1, never an arbitrary 1 and 2.
    assert sorted(r["run_id"] for r in same["ranking"]) == sorted(runs)
    assert [(r["rank"], r["tied"]) for r in same["ranking"]] == [(1, True), (1, True)]
    assert all("max_drawdown_pct" in row and "cost_drag_pct" in row and row["risk"] for row in same["rows"])

    other = save(client, headers, {**OFFLINE_PLAN, "symbol": "NVDA"}, name="US plan").json()["record"]
    mixed = client.get(f"/api/research/compare?runs={runs[0]},{other['runs'][0]['id']}").json()
    assert mixed["comparable"] is False and mixed["ranking"] is None
    assert any("currency" in reason for reason in mixed["reasons"])
    assert client.get(f"/api/research/compare?runs={runs[0]}").status_code == 400


def test_failures_are_recorded_without_fabricated_outcomes(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    client, headers = desk.signed_in("alice")

    def offline(*args: Any, **kwargs: Any) -> Any:
        raise lab.requests.ConnectionError("feed down")

    monkeypatch.setattr(lab.requests, "get", offline)
    lab.LAB_CACHE._store.clear()
    live = {"symbol": "ZZTEST.NS", "strategy": "mtf_regime_momentum", "range": "1y"}
    response = save(client, headers, live)
    assert response.status_code == 422 and "Nothing was saved" in response.json()["error"]
    assert client.get("/api/research").json()["records"] == []

    record = save(client, headers).json()["record"]
    calls = {"fail": True}

    def failing_runner(params: lab.LabParams) -> dict[str, Any]:
        if calls["fail"]:
            raise lab.LabDataUnavailable(params.symbol)
        return research.default_runner(params)

    desk.app.state.saas.runner = failing_runner
    failed = client.post(f"/api/research/{record['id']}/rerun", json={}, headers=headers)
    assert failed.status_code == 422
    run = failed.json()["run"]
    assert run["status"] == "failed" and run["summary"] is None and "unavailable" in run["error"]
    history = failed.json()["record"]["runs"]
    assert [r["status"] for r in history] == ["failed", "ok"]
    full = client.get(f"/api/research/{record['id']}/runs/{run['id']}").json()["run"]
    assert full["result"] is None
    blocked = client.get(f"/api/research/compare?runs={history[0]['id']},{history[1]['id']}").json()
    assert blocked["ranking"] is None and any("Failed" in r for r in blocked["reasons"])


# ---------------------------------------------------------------------- summaries and ranking guards


@pytest.fixture(scope="module")
def offline_result() -> dict[str, Any]:
    result, error = research.execute(OFFLINE_PLAN)
    assert result is not None, error
    return result


def _run(run_id: str, summary: dict[str, Any], created: str = "2026-01-01T00:00:00Z") -> dict[str, Any]:
    return {"id": run_id, "status": "ok", "summary": summary, "created_at": created, "trigger": "rerun"}


def _variant(result: dict[str, Any], **changes: Any) -> dict[str, Any]:
    copy = json.loads(json.dumps(result))
    for dotted, value in changes.items():
        target = copy
        *path, last = dotted.split("__")
        for part in path:
            target = target[part]
        target[last] = value
    return research.summarize(copy)


def test_summary_preserves_execution_settings_and_benchmark_provisional_date(offline_result: dict[str, Any]) -> None:
    summary = research.summarize(offline_result)
    assert summary["entries"] == {k: offline_result["entries"][k] for k in research.ENTRY_KEYS}
    assert summary["execution"] in ("filled", "no_signals", "all_rejected")
    assert summary["settings"]["stop_loss_pct"] == offline_result["params"]["stop_loss_pct"]
    assert summary["settings"]["position_size_pct"] == offline_result["params"]["position_size_pct"]
    assert summary["symbol"] == "RELIANCE.NS" and summary["data_quality"]["complete"] is True
    provisional = _variant(offline_result, benchmark_provisional_date="2026-12-18")
    assert provisional["data_quality"]["benchmark_provisional_date"] == "2026-12-18"
    assert research.execution_state({"attempted": 0, "filled": 0, "unaffordable": 0, "rounded_to_zero": 0}) == \
        "no_signals"
    assert research.execution_state({"attempted": 3, "filled": 0, "unaffordable": 2, "rounded_to_zero": 1}) == \
        "all_rejected"
    assert research.execution_state(None) == "unknown"


@pytest.mark.parametrize(("changes", "reason"), [
    ({"symbol": "TCS.NS"}, "symbol differs"),
    ({"params__stop_loss_pct": 3.0}, "risk setting stop loss differs"),
    ({"params__position_size_pct": 50.0}, "risk setting position size differs"),
    ({"entries": {"attempted": 4, "filled": 0, "unaffordable": 4, "rounded_to_zero": 0}}, "every buy attempt"),
    ({"provisional_date": "2026-12-18"}, "provisional (unsettled) ticker"),
    ({"benchmark_provisional_date": "2026-12-18"}, "provisional (unsettled) benchmark"),
    ({"benchmark_covers_sessions": False}, "data is incomplete"),
    ({"metrics__net_return_pct": None}, "data is incomplete"),
    ({"entries": None}, "rerun it to compare"),
])
def test_incomparable_or_untrustworthy_runs_are_never_ranked(
    offline_result: dict[str, Any], changes: dict[str, Any], reason: str,
) -> None:
    base = research.summarize(offline_result)
    out = research.compare([_run("a", base), _run("b", _variant(offline_result, **changes))])
    assert out["comparable"] is False and out["ranking"] is None
    assert any(reason in r for r in out["reasons"]), out["reasons"]
    assert len(out["rows"]) == 2  # still shown side by side


def test_ranking_uses_displayed_precision_ties_and_allows_other_strategies(offline_result: dict[str, Any]) -> None:
    def with_net(value: float, strategy: str = "sma_cross") -> dict[str, Any]:
        return _variant(offline_result, metrics__net_return_pct=value, strategy__short=strategy)

    no_signals = _variant(offline_result, metrics__net_return_pct=0.0,
                          entries={"attempted": 0, "filled": 0, "unaffordable": 0, "rounded_to_zero": 0})
    out = research.compare([_run("low", with_net(1.0)), _run("hi1", with_net(5.004), "2026-01-02"),
                            _run("hi2", with_net(4.996, "rsi"), "2026-01-03"), _run("flat", no_signals)])
    assert out["comparable"] is True, out["reasons"]
    assert [(r["run_id"], r["rank"], r["tied"]) for r in out["ranking"]] == [
        ("hi1", 1, True), ("hi2", 1, True), ("low", 3, False), ("flat", 4, False)]
    assert {row["run_id"]: row["execution"] for row in out["rows"]}["flat"] == "no_signals"


@pytest.mark.parametrize("raw", [
    OFFLINE_PLAN, {"symbol": "SPY"}, {"symbol": "SPY", "benchmark": "NONE"}, {"symbol": "^NSEI", "offline": True},
    {"symbol": "AAPL", "benchmark": "QQQ", "capital": 5000, "stop_loss_pct": 0},
    {"symbol": "TCS.NS", "benchmark": None, "stop_loss_pct": None, "take_profit_pct": None, "offline": None},
    *({"symbol": "INFY.NS", "strategy": s} for s in sorted(lab.STRATEGY_IDS)),
])
def test_parse_plan_rereads_its_own_output(raw: dict[str, Any]) -> None:
    _, plan = research.parse_plan(raw)
    assert research.parse_plan(plan)[1] == plan
    assert research.parse_plan(json.loads(json.dumps(plan)))[1] == plan


def test_parse_plan_requires_a_symbol() -> None:
    for raw in ({"symbol": None}, {"strategy": "sma_cross"}, {"symbol": ""}):
        with pytest.raises(research.PlanError):
            research.parse_plan(raw)


# ---------------------------------------------------------------------- refresh leases, atomicity, migrations


def _scheduled(tmp_path: Path, name: str = "lease") -> tuple[Store, dict[str, int], str, str]:
    now = {"t": 1_800_000_000}
    store = Store(db_url(tmp_path, name), clock=lambda: now["t"])
    store.migrate()
    account = store.upsert_account("https://idp.test", "dev|alice")
    result, _ = research.execute(OFFLINE_PLAN)
    assert result is not None
    _, plan = research.parse_plan(OFFLINE_PLAN)
    record = store.create_record(account, "Plan", plan, first_result=(research.summarize(result), result))
    store.set_schedule(account, record, 24, False)
    now["t"] += 24 * 3600 + 1
    return store, now, account, record


def _complete(store: Store, claim: Any, error: str | None = None) -> dict[str, Any] | None:
    return store.complete_refresh(claim, summary=None, result=None, error=error or "feed down",
                                  message=research.inbox_message(claim.name, None, error or "feed down"))


@pytest.mark.parametrize("edit", ["pause", "off", "reschedule", "delete"])
def test_refresh_completion_is_discarded_after_concurrent_edits(tmp_path: Path, edit: str) -> None:
    store, _, account, record = _scheduled(tmp_path)
    [claim] = store.claim_due()
    assert store.claim_due() == []  # leased
    if edit == "pause":
        store.set_schedule(account, record, 24, True)
    elif edit == "off":
        store.set_schedule(account, record, None, False)
    elif edit == "reschedule":
        store.set_schedule(account, record, 168, False)
    else:
        store.delete_record(account, record)
    assert _complete(store, claim) is None
    assert store.list_inbox(account) == []
    if edit != "delete":
        detail = store.get_record(account, record)
        assert [r["trigger"] for r in detail["runs"]] == ["save"]
        assert detail["refresh"]["failures"] == 0


def test_refresh_completion_is_atomic_and_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _now, account, record = _scheduled(tmp_path)
    [claim] = store.claim_due()

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("inbox write failed")

    monkeypatch.setattr(store, "_insert_inbox", broken)
    with pytest.raises(RuntimeError):
        _complete(store, claim)
    detail = store.get_record(account, record)
    assert [r["trigger"] for r in detail["runs"]] == ["save"] and detail["refresh"]["failures"] == 0
    monkeypatch.undo()
    state = _complete(store, claim)  # the lease survived the rolled-back attempt
    assert state is not None and state["refresh_failures"] == 1
    assert _complete(store, claim) is None  # a duplicate completion writes nothing
    assert len(store.list_inbox(account)) == 1
    assert [r["trigger"] for r in store.get_record(account, record)["runs"]] == ["scheduled", "save"]


def test_expired_lease_is_retaken_and_the_stale_worker_cannot_finish(tmp_path: Path) -> None:
    store, now, account, _record = _scheduled(tmp_path)
    [slow] = store.claim_due(lease_s=60)
    now["t"] += 61
    [fresh] = store.claim_due()
    assert fresh.lease != slow.lease
    assert _complete(store, slow) is None
    assert _complete(store, fresh) is not None
    assert len(store.list_inbox(account)) == 1


def test_first_save_and_initial_result_are_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(db_url(tmp_path, "atomic"))
    store.migrate()
    account = store.upsert_account("https://idp.test", "dev|alice")
    result, _ = research.execute(OFFLINE_PLAN)
    assert result is not None
    _, plan = research.parse_plan(OFFLINE_PLAN)

    def broken(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "_insert_run", broken)
    with pytest.raises(RuntimeError):
        store.create_record(account, "Plan", plan, first_result=(research.summarize(result), result))
    assert store.list_records(account) == []


def test_v1_database_upgrades_to_current_schema(tmp_path: Path) -> None:
    import sqlalchemy as sa

    from trading_system.saas import store as store_module

    store = Store(db_url(tmp_path, "upgrade"))
    with store.tx() as conn:  # build a version-1 database: original tables without the v2/v3 columns or v3 tables
        store_module.schema_version.create(conn)
        conn.execute(store_module.schema_version.insert().values(version=1))
        legacy = sa.MetaData()
        v3_tables = {"td_schema_version", "saas_subscriptions", "saas_billing_events"}
        drop_cols = {
            "td_research": {"refresh_lease"},
            "td_auth_flows": {"browser_hash"},
            "td_preferences": {"notification_email", "email_digest_enabled"},
        }
        for table in store_module.metadata.sorted_tables:
            if table.name in v3_tables:
                continue
            drop = drop_cols.get(table.name, set())
            columns = [c._copy() for c in table.columns if c.name not in drop]
            sa.Table(table.name, legacy, *columns)
        legacy.create_all(conn)
    assert store.migrate() == store_module.SCHEMA_VERSION == 3
    with store.tx() as conn:
        insp = sa.inspect(conn)
        assert "refresh_lease" in {c["name"] for c in insp.get_columns("td_research")}
        assert "browser_hash" in {c["name"] for c in insp.get_columns("td_auth_flows")}
        pref_cols = {c["name"] for c in insp.get_columns("td_preferences")}
        assert {"notification_email", "email_digest_enabled"} <= pref_cols
        assert {"saas_subscriptions", "saas_billing_events"} <= set(insp.get_table_names())
    assert store.migrate() == 3  # idempotent


# ---------------------------------------------------------------------- scheduled refresh + inbox


def test_scheduled_refresh_inbox_pause_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = {"t": 1_800_000_000}
    clock = lambda: now["t"]
    desk = make_desk(tmp_path, monkeypatch, store=Store(db_url(tmp_path, "clock"), clock=clock))
    store: Store = desk.app.state.saas.store
    client, headers = desk.signed_in("alice")
    record = save(client, headers, name="Daily RELIANCE").json()["record"]
    assert research.refresh_due(store) == 0  # nothing is scheduled without opt-in

    scheduled = client.post(f"/api/research/{record['id']}/schedule", json={"every_hours": 24}, headers=headers)
    assert scheduled.json()["record"]["refresh"]["enabled"] is True
    assert research.refresh_due(store) == 0  # not due yet
    now["t"] += 24 * 3600 + 1
    assert research.refresh_due(store) == 1
    client, headers = desk.signed_in("alice")  # sessions expire after 12 h; sign in again
    inbox = client.get("/api/inbox").json()["items"]
    assert inbox[0]["kind"] == "refresh_ok" and "Net" in inbox[0]["body"] and "drawdown" in inbox[0]["body"]
    assert client.get("/api/account").json()["unread"] == 1

    def down(params: lab.LabParams) -> dict[str, Any]:
        raise lab.LabDataUnavailable(params.symbol)

    for attempt in range(3):
        now["t"] += 24 * 3600 + 1
        assert research.refresh_due(store, down) == 1, attempt
    client, headers = desk.signed_in("alice")
    items = client.get("/api/inbox").json()["items"]
    assert [i["kind"] for i in items[:3]] == ["paused", "refresh_failed", "refresh_failed"]
    detail = client.get(f"/api/research/{record['id']}").json()["record"]
    assert detail["refresh"]["paused"] is True and detail["refresh"]["failures"] == 3
    assert [r["status"] for r in detail["runs"][:3]] == ["failed"] * 3
    assert all(r["summary"] is None for r in detail["runs"][:3])
    now["t"] += 30 * 24 * 3600
    assert research.refresh_due(store) == 0  # paused records never run
    client, headers = desk.signed_in("alice")

    resumed = client.post(f"/api/research/{record['id']}/schedule", json={"every_hours": 24, "paused": False},
                          headers=headers).json()["record"]["refresh"]
    assert resumed["paused"] is False and resumed["failures"] == 0 and resumed["next_at"]
    assert client.post("/api/inbox/read", json={"id": None}, headers=headers).status_code == 200
    assert client.get("/api/account").json()["unread"] == 0
    off = client.post(f"/api/research/{record['id']}/schedule", json={"every_hours": None}, headers=headers)
    assert off.json()["record"]["refresh"]["enabled"] is False
    assert client.post(f"/api/research/{record['id']}/schedule", json={"every_hours": 1},
                       headers=headers).status_code == 400


def test_session_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = {"t": 1_800_000_000}
    desk = make_desk(tmp_path, monkeypatch, store=Store(db_url(tmp_path, "s"), clock=lambda: now["t"]))
    client, _ = desk.signed_in("alice")
    now["t"] += 12 * 3600 + 1
    assert client.get("/api/account").json()["authenticated"] is False
    assert client.get("/api/research").status_code == 401


# ---------------------------------------------------------------------- logout, export, deletion, metrics, feedback


def test_logout_revokes_server_session(desk: Desk) -> None:
    client, headers = desk.signed_in("alice")
    token = client.cookies.get("__Host-td_session")
    assert client.post("/auth/logout", headers={"Origin": "https://evil.example"}).status_code == 403
    out = client.post("/auth/logout", headers=headers)
    assert out.status_code == 200 and out.headers["clear-site-data"] == '"cache"'
    assert "__Host-td_session=" in out.headers["set-cookie"] and "max-age=0" in out.headers["set-cookie"].lower()
    assert client.get("/api/account").json()["authenticated"] is False
    replay = desk.client()
    replay.cookies.set("__Host-td_session", token or "", domain="desk.test")
    assert replay.get("/api/account").json()["authenticated"] is False
    assert replay.get("/api/research").status_code == 401


def test_export_and_confirmed_deletion(desk: Desk) -> None:
    alice, ah = desk.signed_in("alice")
    bob, bh = desk.signed_in("bob")
    save(alice, ah, name="Keep me?")
    save(bob, bh, name="Bob keeps")
    assert alice.post("/api/feedback", json={"category": "idea", "message": "Add weekly digest"},
                      headers=ah).status_code == 200
    export = alice.get("/api/account/export")
    assert export.headers["content-disposition"].startswith("attachment;")
    data = export.json()
    assert data["research"][0]["name"] == "Keep me?" and data["research"][0]["runs"][0]["result"]["ok"] is True
    assert data["feedback"][0]["message"] == "Add weekly digest" and "Holdings" in data["not_included"]

    assert alice.post("/api/account/delete", json={"confirm": "yes"}, headers=ah).status_code == 400
    assert alice.get("/api/research").json()["records"]
    gone = alice.post("/api/account/delete", json={"confirm": "DELETE"}, headers=ah)
    assert gone.status_code == 200 and "max-age=0" in gone.headers["set-cookie"].lower()
    assert alice.get("/api/account").json()["authenticated"] is False
    again, _ = desk.signed_in("alice")
    assert again.get("/api/research").json()["records"] == []
    assert again.get("/api/account/export").json()["feedback"] == []
    assert [r["name"] for r in bob.get("/api/research").json()["records"]] == ["Bob keeps"]


def test_metrics_are_opt_in_aggregate_and_content_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = {"t": 1_800_000_000}
    desk = make_desk(tmp_path, monkeypatch, store=Store(db_url(tmp_path, "m"), clock=lambda: now["t"]))
    store: Store = desk.app.state.saas.store
    alice, ah = desk.signed_in("alice")
    save(alice, ah)
    assert store.metrics_summary()["active_accounts"] == 0  # default off
    prefs = alice.post("/api/account/preferences", json={"metrics_opt_in": True, "onboarded": True}, headers=ah)
    assert prefs.json()["preferences"]["metrics_opt_in"] is True
    save(alice, ah, name="second")
    now["t"] += 86400
    alice, ah = desk.signed_in("alice")
    record = alice.get("/api/research").json()["records"][0]
    alice.post(f"/api/research/{record['id']}/rerun", json={}, headers=ah)
    bob, bh = desk.signed_in("bob")
    bob.post("/api/account/preferences", json={"metrics_opt_in": True}, headers=bh)
    bob.post("/api/feedback", json={"category": "bug", "message": "RELIANCE chart"}, headers=bh)
    summary = store.metrics_summary()
    assert summary["active_accounts"] == 2 and summary["returning_accounts"] == 1
    assert summary["accounts_by_action"] == {"feedback": 1, "rerun": 1, "save_research": 1, "sign_in": 1}
    text = json.dumps(summary)
    assert "RELIANCE" not in text and "dev|" not in text and "Alice" not in text
    alice.post("/api/account/preferences", json={"metrics_opt_in": False}, headers=ah)
    assert store.metrics_summary()["active_accounts"] == 1
    assert alice.post("/api/account/preferences", json={"default_market": "XX"}, headers=ah).status_code == 400
    assert bob.post("/api/feedback", json={"category": "spam", "message": "x"}, headers=bh).status_code == 400
    assert bob.post("/api/feedback", json={"category": "bug", "message": "x" * 1001}, headers=bh).status_code == 400


def test_opt_out_clears_activity_even_during_simultaneous_writes(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(db_url(tmp_path, "race"))
    store.migrate()
    alice = store.upsert_account("https://idp.example", "alice")
    store.set_preferences(alice, {"metrics_opt_in": True})
    assert store.record_activity(alice, "rerun") is True
    store.set_preferences(alice, {"metrics_opt_in": False})
    # A writer that read "opted in" just before the opt-out committed must still not insert.
    monkeypatch.setattr(store, "get_preferences", lambda _a: {"metrics_opt_in": True})
    assert store.record_activity(alice, "compare") is False
    monkeypatch.undo()
    assert store.export(alice)["activity_days"] == []

    stop = threading.Event()

    def hammer() -> None:
        while not stop.is_set():
            for action in ("sign_in", "rerun", "compare", "export"):
                try:
                    store.record_activity(alice, action)
                except sa.exc.OperationalError:
                    pass  # SQLite busy under contention; the metric is simply not recorded

    workers = [threading.Thread(target=hammer) for _ in range(4)]
    for w in workers:
        w.start()
    for _ in range(15):
        store.set_preferences(alice, {"metrics_opt_in": True})
        store.set_preferences(alice, {"metrics_opt_in": False})
        assert store.export(alice)["activity_days"] == []
    stop.set()
    for w in workers:
        w.join(timeout=30)
    assert store.export(alice)["activity_days"] == []


def test_workspace_page_and_lab_hooks_render_when_enabled(desk: Desk) -> None:
    client = desk.client()
    page = client.get("/workspace")
    assert page.status_code == 200 and 'id="ws-signed-out"' in page.text and "/static/workspace.js" in page.text
    assert page.headers["cache-control"] == "no-store"
    lab_html = client.get("/lab").text
    assert lab_html.index("/static/account.js") < lab_html.index("/static/lab.js")
    assert 'id="account-slot"' in lab_html and 'href="/workspace"' in lab_html
    assert "account-slot" in client.get("/").text


def test_cli_migrate_and_metrics(desk: Desk, capsys: pytest.CaptureFixture[str]) -> None:
    from trading_system.saas.__main__ import main

    assert main(["migrate"]) == 0
    assert main(["metrics", "--days", "7"]) == 0
    assert '"active_accounts": 0' in capsys.readouterr().out
    assert main(["refresh-due"]) == 0


def test_account_layer_never_imports_broker_or_ledger() -> None:
    forbidden = ("trading_system.broker", "trading_system.oms", "trading_system.live_guard", "trading_system.app")
    for path in (ROOT / "trading_system" / "saas").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [("trading_system." if node.level else "") + (node.module or "")]
            assert not any(n.startswith(forbidden) or n in (".broker", ".oms") for n in names), (path, names)
