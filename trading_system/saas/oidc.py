"""OpenID Connect authorization code + PKCE relying party built on Authlib and joserfc.

The issuer's discovery document must name exactly the configured issuer (byte for byte, including any
trailing slash). ID tokens are verified for signature (issuer JWKS), ``iss``, ``aud``/``azp``,
``exp``/``iat`` and the one-use ``nonce``. No tokens, codes or claims are logged.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from authlib.integrations.httpx_client import OAuth2Client
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from .config import SaasConfig, _is_loopback

if TYPE_CHECKING:  # type-check against httpx so mypy agrees whether or not httpx2 is installed
    import httpx as http
else:  # the same HTTP client library Authlib's integration uses (httpx2, falling back to httpx)
    try:
        import httpx2 as http
    except ImportError:  # pragma: no cover - depends on the installed client library
        import httpx as http

CACHE_S = 3600
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]


class OidcError(Exception):
    """Sign-in could not be verified. The message is safe to show and never contains token material."""


@dataclass(frozen=True)
class Identity:
    issuer: str
    subject: str
    display_name: str | None


def _endpoint_ok(url: Any, issuer: str) -> bool:
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    if parts.scheme == "https":
        return bool(parts.hostname)
    return parts.scheme == "http" and issuer.startswith("http://") and _is_loopback(parts.hostname or "")


class OidcClient:
    def __init__(self, cfg: SaasConfig, *, transport: http.BaseTransport | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.transport = transport
        self.clock = clock
        self._lock = threading.Lock()
        self._meta: tuple[float, dict[str, Any]] | None = None
        self._jwks: tuple[float, KeySet] | None = None

    def _client(self) -> http.Client:
        return http.Client(transport=self.transport, timeout=10.0, follow_redirects=False)

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            with self._client() as client:
                response = client.get(url, headers={"Accept": "application/json"})
                response.raise_for_status()
                data = response.json()
        except (http.HTTPError, ValueError) as exc:
            raise OidcError("The sign-in provider is unavailable. Try again shortly.") from exc
        if not isinstance(data, dict):
            raise OidcError("The sign-in provider returned an unexpected response.")
        return data

    def metadata(self) -> dict[str, Any]:
        with self._lock:
            if self._meta and self.clock() - self._meta[0] < CACHE_S:
                return self._meta[1]
        # OIDC Discovery 1.0 section 4: drop one trailing "/" before appending; the issuer itself stays exact.
        base = self.cfg.issuer[:-1] if self.cfg.issuer.endswith("/") else self.cfg.issuer
        meta = self._get_json(base + "/.well-known/openid-configuration")
        if meta.get("issuer") != self.cfg.issuer:
            raise OidcError("The sign-in provider's issuer does not match this deployment's configuration.")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not _endpoint_ok(meta.get(key), self.cfg.issuer):
                raise OidcError("The sign-in provider's configuration is incomplete.")
        if "S256" not in meta.get("code_challenge_methods_supported", ["S256"]):
            raise OidcError("The sign-in provider does not support PKCE S256.")
        with self._lock:
            self._meta = (self.clock(), meta)
        return meta

    def _keys(self, *, force: bool = False) -> KeySet:
        with self._lock:
            if not force and self._jwks and self.clock() - self._jwks[0] < CACHE_S:
                return self._jwks[1]
        data = self._get_json(self.metadata()["jwks_uri"])
        try:
            keys = KeySet.import_key_set(data)  # type: ignore[arg-type]
        except (JoseError, ValueError, TypeError, KeyError) as exc:
            raise OidcError("The sign-in provider's signing keys could not be read.") from exc
        with self._lock:
            self._jwks = (self.clock(), keys)
        return keys

    def _oauth(self) -> OAuth2Client:
        return OAuth2Client(
            client_id=self.cfg.client_id, client_secret=self.cfg.client_secret, scope="openid profile",
            redirect_uri=self.cfg.redirect_uri, code_challenge_method="S256", transport=self.transport,
            timeout=10.0, follow_redirects=False,
        )

    def authorization_url(self, *, state: str, code_verifier: str, nonce: str) -> str:
        endpoint = self.metadata()["authorization_endpoint"]
        with self._oauth() as oauth:
            url, _ = oauth.create_authorization_url(endpoint, state=state, code_verifier=code_verifier, nonce=nonce)
        return str(url)

    def exchange(self, *, code: str, code_verifier: str, nonce: str) -> Identity:
        meta = self.metadata()
        try:
            with self._oauth() as oauth:
                token = oauth.fetch_token(meta["token_endpoint"], grant_type="authorization_code", code=code,
                                          code_verifier=code_verifier)
        except Exception as exc:  # authlib raises several error types; none are shown or logged verbatim
            raise OidcError("Sign-in could not be completed. Start again.") from exc
        id_token = token.get("id_token") if isinstance(token, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise OidcError("The sign-in provider did not return an ID token.")
        claims = self._verify(id_token, nonce)
        name = claims.get("name") or claims.get("preferred_username")
        return Identity(self.cfg.issuer, str(claims["sub"]), name[:120] if isinstance(name, str) else None)

    def _verify(self, id_token: str, nonce: str) -> dict[str, Any]:
        decoded = None
        for force in (False, True):
            try:
                decoded = jwt.decode(id_token, self._keys(force=force), algorithms=ALGORITHMS)
                break
            except (JoseError, ValueError) as exc:
                if force:
                    raise OidcError("The ID token signature could not be verified.") from exc
        if decoded is None:
            raise OidcError("The ID token signature could not be verified.")
        claims = dict(decoded.claims)
        registry = jwt.JWTClaimsRegistry(
            now=lambda: int(self.clock()), leeway=60,
            iss={"essential": True, "value": self.cfg.issuer},
            aud={"essential": True, "value": self.cfg.client_id},
            sub={"essential": True},
            exp={"essential": True},
            iat={"essential": True},
            nonce={"essential": True, "value": nonce},
        )
        try:
            registry.validate(claims)
        except JoseError as exc:
            raise OidcError("The ID token is not valid for this app.") from exc
        audience = claims.get("aud")
        multiple = isinstance(audience, list) and len(audience) > 1
        # OIDC Core 3.1.3.7: azp is required with several audiences and, when present, must be this client.
        if (multiple or "azp" in claims) and claims.get("azp") != self.cfg.client_id:
            raise OidcError("The ID token is not valid for this app.")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not 0 < len(sub) <= 255:
            raise OidcError("The ID token has no usable subject.")
        return claims
