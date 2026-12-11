"""OAuth2 authentication for the MCP HTTP listener, issued by SmartAuth.

SmartAuth (https://github.com/dolismartmaker/smartauth) is a Dolibarr module that
turns the ERP into an OAuth2 / OpenID Connect provider:

- discovery document: ``<issuer>/.well-known/openid-configuration``
- JSON Web Key Set:   ``<issuer>/.well-known/jwks.json``
- authorization:      ``<issuer>/oauth/authorize`` (code + PKCE S256)
- token:              ``<issuer>/oauth/token`` (authorization_code, refresh_token,
  client_credentials)

Access tokens are RS256-signed JWTs whose claims include ``iss`` (the Dolibarr root
URL, i.e. the issuer), ``sub``, ``aud`` (the OAuth ``client_id``), ``exp``, ``iat``,
``jti``, ``scope`` and ``tok="access"``.

The MCP server validates incoming ``Authorization: Bearer <jwt>`` tokens against the
issuer's JWKS, so MCP clients authenticate with their Dolibarr account through OAuth2
instead of a shared static token.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import time
from typing import Any, Awaitable, Callable, Sequence

import aiohttp
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

# DOLIBARR_API_KEY of the OAuth-authenticated user, set by OAuthAuthMiddleware
# for the duration of the HTTP request so tool calls use the per-user key.
current_oauth_api_key: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_oauth_api_key", default=None)

# Cache key (token ``sub`` claim) of the current request, so a 401/403 from the
# Dolibarr API can drop the cached per-user key and force re-resolution.
current_oauth_cache_key: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_oauth_cache_key", default=None)

# Cache of per-user API keys shared by the HTTP app resolver; entries are
# ``(api_key, fetched_at_monotonic)`` tuples so they expire after a TTL.
active_api_key_cache: dict = {}


def invalidate_cached_api_key(cache: dict, cache_key) -> None:
    """Drop a cached per-user API key (e.g. after a 401/403 from Dolibarr)."""
    cache.pop(cache_key, None)


def subject_user_id(claims: dict) -> int | None:
    """Extract the Dolibarr user rowid from a SmartAuth ``sub`` claim (``usr:<id>``)."""
    sub = str(claims.get("sub", ""))
    if not sub.startswith("usr:"):
        return None
    try:
        return int(sub[4:])
    except ValueError:
        return None


async def resolve_dolibarr_api_key(
    dolibarr_url: str,
    bootstrap_api_key: str,
    user_id: int,
    cache: dict,
    cache_ttl_seconds: float = 300.0,
    cache_key=None,
) -> str | None:
    """Fetch the DOLIBARR_API_KEY (``llx_user.api_key``) of a Dolibarr user.

    Uses the server's bootstrap key on ``GET /users/{id}`` (the REST API returns
    the decrypted ``api_key`` field). Results are cached in ``cache`` as
    ``(api_key, fetched_at)`` tuples and re-fetched once the TTL expires.
    ``cache_key`` overrides the cache key (defaults to ``user_id``) so callers
    can index by the token ``sub`` claim.
    """
    if cache_key is None:
        cache_key = user_id
    cached = cache.get(cache_key)
    if cached is not None and (time.monotonic() - cached[1]) < cache_ttl_seconds:
        return cached[0]
    url = f"{dolibarr_url.rstrip('/')}/users/{user_id}"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get(url, headers={"DOLAPIKEY": bootstrap_api_key}) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
    except Exception:
        return None
    api_key = data.get("api_key") or None
    if api_key:
        cache[cache_key] = (api_key, time.monotonic())
    return api_key


async def fetch_userinfo_api_key(
    userinfo_url: str,
    token: str,
    cache_key: str,
    cache: dict,
    cache_ttl_seconds: float = 300.0,
) -> str | None:
    """Fetch the ``dolibarr_api_key`` claim from the SmartAuth userinfo endpoint.

    Lets tool calls use the OAuth-authenticated user's own DOLIBARR_API_KEY
    without any bootstrap key. Results are cached per ``cache_key`` (the token
    ``sub`` claim) as ``(api_key, fetched_at)`` tuples and re-fetched once the
    TTL expires.
    """
    cached = cache.get(cache_key)
    if cached is not None and (time.monotonic() - cached[1]) < cache_ttl_seconds:
        return cached[0]
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get(userinfo_url, headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
    except Exception:
        return None
    api_key = data.get("dolibarr_api_key") or None
    if api_key:
        cache[cache_key] = (api_key, time.monotonic())
    return api_key


class InvalidTokenError(Exception):
    """Raised when a bearer token fails validation (RFC 6750 ``invalid_token``)."""

    def __init__(self, description: str, error: str = "invalid_token", status_code: int = 401):
        super().__init__(description, error, status_code)
        self.description = description
        self.error = error
        self.status_code = status_code


def _b64url_decode(data: str) -> bytes:
    padding_needed = (-len(data)) % 4
    return base64.urlsafe_b64decode(data + "=" * padding_needed)


def _b64url_uint(data: str) -> int:
    return int.from_bytes(_b64url_decode(data), "big")


class SmartAuthTokenValidator:
    """Validates SmartAuth RS256 access tokens against the issuer JWKS.

    The JWKS is fetched over HTTPS and cached; an unknown ``kid`` triggers one
    forced refresh (key rotation) before rejecting the token.
    """

    def __init__(
        self,
        issuer: str,
        jwks_uri: str | None = None,
        audience: str | None = None,
        required_scopes: Sequence[str] = (),
        leeway_seconds: int = 30,
        jwks_cache_seconds: int = 300,
        request_timeout_seconds: float = 10.0,
        jwks_fetcher: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ):
        self.issuer = issuer.rstrip("/")
        self.jwks_uri = jwks_uri or f"{self.issuer}/.well-known/jwks.json"
        self.audience = audience or None
        self.required_scopes = tuple(required_scopes)
        self.leeway = leeway_seconds
        self.cache_ttl = jwks_cache_seconds
        self.timeout = aiohttp.ClientTimeout(total=request_timeout_seconds)
        self._jwks_fetcher = jwks_fetcher
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        self._keys: dict[str, Any] = {}
        self._fetched_at: float = 0.0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _fetch_jwks(self) -> dict[str, Any]:
        if self._jwks_fetcher is not None:
            return await self._jwks_fetcher()
        session = await self._get_session()
        async with session.get(self.jwks_uri) as resp:
            if resp.status != 200:
                raise InvalidTokenError(f"JWKS endpoint returned HTTP {resp.status}")
            return await resp.json()

    async def _get_keys(self, force_refresh: bool = False) -> dict[str, Any]:
        async with self._lock:
            fresh = (time.monotonic() - self._fetched_at) < self.cache_ttl
            if force_refresh or not fresh or not self._keys:
                jwks = await self._fetch_jwks()
                keys: dict[str, Any] = {}
                for jwk in jwks.get("keys", []):
                    if jwk.get("kty") != "RSA" or "kid" not in jwk:
                        continue
                    try:
                        pub = rsa.RSAPublicNumbers(_b64url_uint(jwk["e"]), _b64url_uint(jwk["n"])).public_key()
                    except (KeyError, ValueError):
                        continue
                    keys[jwk["kid"]] = pub
                if not keys:
                    raise InvalidTokenError("JWKS contains no usable RSA keys")
                self._keys = keys
                self._fetched_at = time.monotonic()
            return self._keys

    def _decode_segments(self, token: str):
        try:
            header_b64, payload_b64, signature_b64 = token.split(".")
            header = json.loads(_b64url_decode(header_b64))
            payload = json.loads(_b64url_decode(payload_b64))
            signature = _b64url_decode(signature_b64)
        except (ValueError, json.JSONDecodeError) as exc:
            raise InvalidTokenError(f"Malformed JWT: {exc}") from exc
        return header, payload, signature, f"{header_b64}.{payload_b64}".encode()

    async def _verify_signature(self, token: str) -> dict[str, Any]:
        header, payload, signature, signing_input = self._decode_segments(token)
        if header.get("alg") != "RS256":
            raise InvalidTokenError(f"Unsupported JWT alg '{header.get('alg')}' (RS256 required)")
        kid = header.get("kid")
        keys = await self._get_keys()
        key = keys.get(kid) if kid else None
        if key is None and kid:
            # Key rotation: refresh the JWKS once before rejecting.
            keys = await self._get_keys(force_refresh=True)
            key = keys.get(kid)
        if key is None:
            raise InvalidTokenError(f"Unknown signing key kid '{kid}'")
        try:
            key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except Exception as exc:
            raise InvalidTokenError("Invalid token signature") from exc
        return payload

    def _check_claims(self, payload: dict[str, Any]) -> None:
        now = time.time()
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)) or exp < now - self.leeway:
            raise InvalidTokenError("Token has expired")
        nbf = payload.get("nbf")
        if isinstance(nbf, (int, float)) and nbf > now + self.leeway:
            raise InvalidTokenError("Token not yet valid")
        iat = payload.get("iat")
        if isinstance(iat, (int, float)) and iat > now + self.leeway:
            raise InvalidTokenError("Token issued in the future")
        if payload.get("iss") != self.issuer:
            raise InvalidTokenError(f"Invalid issuer '{payload.get('iss')}'")
        if self.audience is not None:
            aud = payload.get("aud")
            aud_values = aud if isinstance(aud, list) else [aud]
            if self.audience not in aud_values:
                raise InvalidTokenError(f"Audience '{self.audience}' not present in token")
        tok = payload.get("tok")
        if tok is not None and tok != "access":
            raise InvalidTokenError(f"Token is not an access token (tok='{tok}')")
        if self.required_scopes:
            granted = set(str(payload.get("scope", "")).split())
            missing = [s for s in self.required_scopes if s not in granted]
            if missing:
                raise InvalidTokenError(
                    f"Missing required scope(s): {' '.join(missing)}",
                    error="insufficient_scope",
                    status_code=403,
                )

    async def validate(self, token: str) -> dict[str, Any]:
        """Validate a bearer token and return its claims.

        Raises :class:`InvalidTokenError` when the token is rejected.
        """
        if not token or not token.strip():
            raise InvalidTokenError("Missing bearer token")
        payload = await self._verify_signature(token)
        self._check_claims(payload)
        return payload


class OAuthAuthMiddleware:
    """Pure ASGI middleware enforcing ``Authorization: Bearer <SmartAuth JWT>``.

    Well-known discovery paths (``/.well-known/*``) and CORS preflights pass
    through unauthenticated so clients can discover the protection metadata.
    """

    def __init__(self, app, validator: SmartAuthTokenValidator, api_key_resolver=None, allow_server_key_fallback: bool = False):
        self.app = app
        self.validator = validator
        # Optional async callable (claims, token) -> per-user DOLIBARR_API_KEY (or None).
        self.api_key_resolver = api_key_resolver
        # Fail closed by default: when the per-user key cannot be resolved the
        # request is rejected instead of running with the server's
        # DOLIBARR_API_KEY. The fallback is only honored behind this explicit
        # opt-in (OAUTH_ALLOW_SERVER_KEY_FALLBACK=true).
        self.allow_server_key_fallback = allow_server_key_fallback

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path.startswith("/.well-known/"):
            await self.app(scope, receive, send)
            return
        provided = ""
        for key, value in scope.get("headers", []):
            if key == b"authorization":
                provided = value.decode("latin-1")
                break
        token = ""  # nosec B105
        if provided.lower().startswith("bearer "):
            token = provided[7:].strip()
        try:
            if not token:
                raise InvalidTokenError("Missing bearer token")
            claims = await self.validator.validate(token)
        except InvalidTokenError as exc:
            response = Response(
                json.dumps({"error": exc.error, "error_description": exc.description}),
                status_code=exc.status_code,
                media_type="application/json",
                headers={"WWW-Authenticate": f'Bearer error="{exc.error}", error_description="{exc.description}"'},
            )
            await response(scope, receive, send)
            return
        scope["oauth_claims"] = claims
        if self.api_key_resolver is not None:
            api_key = await self.api_key_resolver(claims, token)
            if api_key:
                ctx_token = current_oauth_api_key.set(api_key)
                ctx_key = current_oauth_cache_key.set(str(claims.get("sub", "")))
                try:
                    await self.app(scope, receive, send)
                finally:
                    current_oauth_api_key.reset(ctx_token)
                    current_oauth_cache_key.reset(ctx_key)
                return
            if not self.allow_server_key_fallback:
                # Fail closed: never forward with the server's DOLIBARR_API_KEY
                # (usually an admin key) when the per-user key is unresolvable.
                response = Response(
                    json.dumps(
                        {
                            "error": "forbidden",
                            "error_description": (
                                "Per-user Dolibarr API key could not be resolved and the server-key "
                                "fallback is disabled (set OAUTH_ALLOW_SERVER_KEY_FALLBACK=true to allow it)."
                            ),
                        }
                    ),
                    status_code=403,
                    media_type="application/json",
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
