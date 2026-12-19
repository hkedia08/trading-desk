"""Isolated account fixtures: in-process dev OIDC provider, disposable database, two customers."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

pytest.importorskip("authlib")
pytest.importorskip("sqlalchemy")

from starlette.testclient import TestClient

from trading_system.saas.oidc import http
from trading_system.ui.production import UiConfig

ROOT = Path(__file__).resolve().parents[2]
ISSUER = "https://idp.test"
ORIGIN = "https://desk.test"
CLIENT_ID = "trading-desk"
SECRET = "test-only-secret"
# Optional disposable PostgreSQL server for the contract run (CI service container; never a shared database).
PG_URL = (os.environ.get("SAAS_TEST_DATABASE_URL") or os.environ.get("SAAS_TEST_POSTGRES_URL") or "").strip()
_PG_SCHEMAS: set[str] = set()


def db_url(root: Path, name: str = "accounts") -> str:
    """A disposable database for this test: a SQLite file, or a fresh PostgreSQL schema when PG_URL is set.

    The same (root, name) always maps to the same database, so a "restarted" app sees the same data.
    """
    if not PG_URL:
        return f"sqlite:///{(root / f'{name}.sqlite').as_posix()}"
    import sqlalchemy as sa

    schema = "t_" + hashlib.sha256(f"{root}|{name}".encode()).hexdigest()[:24]
    if schema not in _PG_SCHEMAS:
        engine = sa.create_engine(PG_URL)
        with engine.begin() as conn:
            conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        engine.dispose()
        _PG_SCHEMAS.add(schema)
    joiner = "&" if "?" in PG_URL else "?"
    return f"{PG_URL}{joiner}options=-csearch_path%3D{schema}"


@pytest.fixture(scope="session", autouse=True)
def _drop_pg_schemas() -> Iterator[None]:
    yield
    if PG_URL and _PG_SCHEMAS:
        import sqlalchemy as sa

        engine = sa.create_engine(PG_URL)
        with engine.begin() as conn:
            for schema in sorted(_PG_SCHEMAS):
                conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()



def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


devidp = _load("dev_oidc_provider", ROOT / "scripts" / "dev_oidc_provider.py")
_ui_fixtures = _load("_ui_state_fixtures", ROOT / "tests" / "ui" / "conftest.py")
build_state, build_research = _ui_fixtures.build_state, _ui_fixtures.build_research


class Bridge(http.BaseTransport):
    """Routes the app's back-channel OIDC calls to the in-process provider."""

    def __init__(self, provider_client: TestClient) -> None:
        self.provider_client = provider_client
        self.calls: list[str] = []

    def handle_request(self, request: Any) -> Any:
        self.calls.append(f"{request.method} {request.url.path}")
        r = self.provider_client.request(request.method, str(request.url), headers=dict(request.headers),
                                         content=request.read(), follow_redirects=False)
        return http.Response(r.status_code, headers=r.headers.multi_items(), content=r.content)


@dataclass
class Desk:
    app: Any
    provider: Any
    idp: TestClient
    bridge: Bridge
    db_url: str
    root: Path
    origin: str = ORIGIN
    issuer: str = ISSUER

    def client(self) -> TestClient:
        return TestClient(self.app, base_url=self.origin)

    def login(self, client: TestClient, user: str, next_path: str = "/workspace") -> Any:
        start = client.get(f"/auth/login?next={next_path}", follow_redirects=False)
        assert start.status_code == 303, start.text
        location = urlsplit(start.headers["location"])
        assert f"{location.scheme}://{location.netloc}" == self.issuer.rstrip("/")
        params = dict(parse_qsl(location.query))
        approved = self.idp.post("/authorize", data={**params, "user": user}, follow_redirects=False)
        assert approved.status_code == 303, approved.text
        back = urlsplit(approved.headers["location"])
        return client.get(f"{back.path}?{back.query}", follow_redirects=False)

    def signed_in(self, user: str) -> tuple[TestClient, dict[str, str]]:
        client = self.client()
        done = self.login(client, user)
        assert done.status_code == 303, done.text
        account = client.get("/api/account").json()
        assert account["authenticated"] is True
        return client, {"Origin": self.origin, "X-CSRF-Token": account["csrf"]}


def saas_env(monkeypatch: pytest.MonkeyPatch, db_url: str, issuer: str = ISSUER, origin: str = ORIGIN) -> None:
    for key, value in {
        "SAAS_ENABLED": "1", "SAAS_OIDC_ISSUER": issuer, "SAAS_OIDC_CLIENT_ID": CLIENT_ID,
        "SAAS_OIDC_CLIENT_SECRET": SECRET, "SAAS_PUBLIC_ORIGIN": origin, "SAAS_DATABASE_URL": db_url,
        "SAAS_REFRESH_WORKER": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("TRADING_DESK_AI_BASE_URL", raising=False)


def make_desk(root: Path, monkeypatch: pytest.MonkeyPatch, db_name: str = "accounts", *,
              issuer: str = ISSUER, origin: str = ORIGIN, **saas_options: Any) -> Desk:
    from trading_system.ui.app import create_app

    url = db_url(root, db_name)
    saas_env(monkeypatch, url, issuer, origin)
    provider = devidp.Provider(issuer, {CLIENT_ID: (SECRET, f"{origin}/auth/callback")})
    idp = TestClient(devidp.build_app(provider), base_url=issuer)
    bridge = Bridge(idp)
    state = root / "var" / "paper" / "state"
    if not state.exists():
        state = build_state(root)
        build_research(root)
    cfg = UiConfig(environment="paper", mode="PAPER", state_dir=state, report_dir=state.parent / "reports",
                   research_dir=root / "honest-test", heartbeat_file=state / "heartbeat.json")
    host = urlsplit(origin).hostname or "desk.test"
    app = create_app(cfg, allowed_hosts=[host], saas_options={"transport": bridge, **saas_options})
    return Desk(app, provider, idp, bridge, url, root, origin, issuer)


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Desk]:
    yield make_desk(tmp_path, monkeypatch)


OFFLINE_PLAN = {"symbol": "RELIANCE.NS", "strategy": "mtf_regime_momentum", "range": "1y", "offline": True}
