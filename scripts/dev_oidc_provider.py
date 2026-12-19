"""Local development OpenID Connect provider for testing sign-in end to end. NEVER use in production.

Binds 127.0.0.1 only, keeps everything in memory, signs ID tokens with a throwaway RSA key and offers
fixed test users for standalone Trading Desk local testing. It enforces the parts of the protocol
Trading Desk relies on: a registered client, exact redirect URI, client secret, one-use codes, PKCE
S256 and nonce echo. It needs only the ``ui`` and ``saas`` extras (Starlette, uvicorn, joserfc).

    python scripts/dev_oidc_provider.py --port 9400 \\
        --client trading-desk:dev-secret:http://desk.localhost:8787/auth/callback
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode

from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

DEFAULT_USERS = {"alice": "Alice Example", "bob": "Bob Example"}


@dataclass
class Provider:
    issuer: str
    clients: dict[str, tuple[str, str]]  # client_id -> (secret, redirect_uri)
    users: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_USERS))
    clock: Callable[[], float] = time.time
    key: RSAKey = field(default_factory=lambda: RSAKey.generate_key(2048, parameters={"kid": "dev-1"}))
    codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    sessions: dict[str, str] = field(default_factory=dict)  # provider session cookie -> user
    # Test hooks: override ID token claims (e.g. {"aud": "other"}) or headers.
    claim_overrides: dict[str, Any] = field(default_factory=dict)
    token_requests: int = 0

    def jwks(self) -> dict[str, Any]:
        return dict(KeySet([self.key]).as_dict(private=False))

    def issue_code(self, params: dict[str, str], user: str) -> str:
        code = secrets.token_urlsafe(24)
        self.codes[code] = {**params, "user": user, "exp": self.clock() + 120}
        return code


def _error(message: str, status: int = 400) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><title>Dev provider error</title><p>{html.escape(message)}</p>",
                        status_code=status)


def _authorize_params(provider: Provider, source: Any) -> dict[str, str] | str:
    params = {k: str(source.get(k, "")) for k in ("response_type", "client_id", "redirect_uri", "scope", "state",
                                                     "nonce", "code_challenge", "code_challenge_method")}
    client = provider.clients.get(params["client_id"])
    if client is None:
        return "Unknown client."
    if params["redirect_uri"] != client[1]:
        return "Redirect URI is not registered for this client."
    if params["response_type"] != "code" or "openid" not in params["scope"].split():
        return "Only the authorization code flow with the openid scope is supported."
    if params["code_challenge_method"] != "S256" or not params["code_challenge"]:
        return "PKCE S256 is required."
    if not params["state"] or not params["nonce"]:
        return "state and nonce are required."
    return params


async def _form(request: Request) -> dict[str, str]:
    """URL-encoded form fields, parsed with the standard library (no python-multipart dependency)."""
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        return {}
    body = await request.body()
    return dict(parse_qsl(body.decode("utf-8", "replace")[:16384], keep_blank_values=True))


def build_app(provider: Provider) -> Starlette:
    async def discovery(request: Request) -> Response:
        base = provider.issuer.rstrip("/")  # endpoints never get a double slash; "issuer" stays exact
        return JSONResponse({
            "issuer": provider.issuer, "authorization_endpoint": f"{base}/authorize", "token_endpoint": f"{base}/token",
            "jwks_uri": f"{base}/jwks", "response_types_supported": ["code"],
            "subject_types_supported": ["public"], "id_token_signing_alg_values_supported": ["RS256"],
            "code_challenge_methods_supported": ["S256"], "scopes_supported": ["openid", "profile"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
        })

    async def jwks(request: Request) -> Response:
        return JSONResponse(provider.jwks())

    async def authorize(request: Request) -> Response:
        source = await _form(request) if request.method == "POST" else request.query_params
        params = _authorize_params(provider, source)
        if isinstance(params, str):
            return _error(params)
        remembered_user = provider.sessions.get(request.cookies.get("dev_idp", ""))
        user = str(source.get("user", "")) if request.method == "POST" else (remembered_user or "")
        if user not in provider.users:
            hidden = "".join(f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
                             for k, v in params.items())
            buttons = "".join(f'<button name="user" value="{html.escape(u)}">Continue as {html.escape(n)}</button>'
                              for u, n in provider.users.items())
            return HTMLResponse(
                "<!doctype html><meta name=viewport content='width=device-width'><title>Dev sign-in</title>"
                "<h1>Local development sign-in</h1><p>Test users only. Not a real identity provider.</p>"
                f'<form method="post" action="/authorize">{hidden}{buttons}</form>')
        code = provider.issue_code(params, user)
        target = params["redirect_uri"] + "?" + urlencode({"code": code, "state": params["state"]})
        response = RedirectResponse(target, status_code=303)
        if not remembered_user:
            sid = secrets.token_urlsafe(16)
            provider.sessions[sid] = user
            response.set_cookie("dev_idp", sid, httponly=True, samesite="lax")
        return response

    async def token(request: Request) -> Response:
        provider.token_requests += 1
        form = await _form(request)
        client_id, secret = str(form.get("client_id", "")), str(form.get("client_secret", ""))
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            decoded = base64.b64decode(auth[6:]).decode()
            client_id, _, secret = decoded.partition(":")
            client_id, secret = unquote(client_id), unquote(secret)
        client = provider.clients.get(client_id)
        if client is None or not secrets.compare_digest(client[0], secret):
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        record = provider.codes.pop(str(form.get("code", "")), None)  # one use
        if (form.get("grant_type") != "authorization_code" or record is None or record["client_id"] != client_id
                or record["redirect_uri"] != form.get("redirect_uri") or record["exp"] < provider.clock()):
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        verifier = str(form.get("code_verifier", ""))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if not secrets.compare_digest(challenge, record["code_challenge"]):
            return JSONResponse({"error": "invalid_grant", "error_description": "PKCE failed"}, status_code=400)
        now = int(provider.clock())
        claims = {"iss": provider.issuer, "sub": f"dev|{record['user']}", "aud": client_id, "iat": now,
                  "exp": now + 300, "nonce": record["nonce"], "name": provider.users[record["user"]],
                  **provider.claim_overrides}
        id_token = jwt.encode({"alg": "RS256", "kid": provider.key.kid}, claims, provider.key)
        return JSONResponse({"access_token": secrets.token_urlsafe(16), "token_type": "Bearer", "expires_in": 300,
                             "id_token": id_token})

    return Starlette(routes=[
        Route("/.well-known/openid-configuration", discovery),
        Route("/jwks", jwks),
        Route("/authorize", authorize, methods=["GET", "POST"]),
        Route("/token", token, methods=["POST"]),
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=9400)
    parser.add_argument("--trailing-slash", action="store_true",
                        help="advertise the issuer as http://127.0.0.1:PORT/ (tests exact issuer matching)")
    parser.add_argument("--client", action="append", required=True, metavar="ID:SECRET:REDIRECT_URI",
                        help="register a client as CLIENT_ID:SECRET:REDIRECT_URI")
    args = parser.parse_args(argv)
    clients = {}
    for spec in args.client:
        client_id, secret, redirect = spec.split(":", 2)
        clients[client_id] = (secret, redirect)
    issuer = f"http://127.0.0.1:{args.port}" + ("/" if args.trailing_slash else "")
    import uvicorn

    print(f"DEV OIDC provider (not for production) issuer={issuer} clients={', '.join(clients)}")
    uvicorn.run(build_app(Provider(issuer, clients)), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
