"""Tests for OAuth2 (SmartAuth) authentication of the MCP HTTP listener."""

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from starlette.testclient import TestClient

from dolibarr_mcp import dolibarr_mcp_server as srv
from dolibarr_mcp import oauth
from dolibarr_mcp.config import Config
from dolibarr_mcp.oauth import InvalidTokenError, SmartAuthTokenValidator

ISSUER = "https://erp.example.com"
KID = "test-key-1"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@pytest.fixture
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks(public_key, kid=KID) -> dict:
    numbers = public_key.public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": kid,
                "n": _b64url(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
                "e": _b64url(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
            }
        ]
    }


def _sign(private_key, claims: dict, kid=KID, alg="RS256") -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    signature = private_key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


def _claims(**overrides) -> dict:
    claims = {
        "iss": ISSUER,
        "sub": "usr:42",
        "aud": "dolibarr-mcp",
        "exp": int(time.time()) + 600,
        "iat": int(time.time()),
        "jti": "abc123",
        "scope": "openid profile",
        "tok": "access",
    }
    claims.update(overrides)
    return claims


def _validator(rsa_key, jwks=None, **kw) -> SmartAuthTokenValidator:
    jwks = jwks if jwks is not None else _jwks(rsa_key.public_key())

    async def fetcher():
        return jwks

    return SmartAuthTokenValidator(issuer=ISSUER, jwks_fetcher=fetcher, **kw)


def _cfg(**kw):
    base = {"dolibarr_url": "https://erp.example.com", "dolibarr_api_key": "k"}
    base.update(kw)
    return Config(**base)


# --- Config ---------------------------------------------------------------


def test_oauth_is_the_default_auth_mode():
    cfg = _cfg()
    assert cfg.mcp_auth_mode == "oauth"
    assert cfg.effective_auth_mode == "oauth"
    assert cfg.effective_oauth_issuer == ISSUER
    assert cfg.effective_oauth_jwks_uri == f"{ISSUER}/.well-known/jwks.json"
    assert cfg.oauth_enabled
    assert cfg.http_auth_active


def test_issuer_not_derived_from_placeholder_url():
    cfg = _cfg(dolibarr_url="https://your-dolibarr-instance.com/api/index.php")
    assert cfg.derived_oauth_issuer == ""
    assert not cfg.oauth_enabled


def test_no_silent_fallback_to_token_when_issuer_underivable():
    # PR #30 review: the oauth->token fallback in effective_auth_mode is removed.
    cfg = _cfg(dolibarr_url="https://your-dolibarr-instance.com/api/index.php")
    assert cfg.effective_auth_mode == "oauth"
    assert not cfg.oauth_enabled
    assert not cfg.http_auth_active


def test_config_rejects_oauth_mode_with_http_token():
    # DECIDED (PR #30 review): MCP_AUTH_MODE=oauth and MCP_HTTP_TOKEN are mutually exclusive.
    with pytest.raises(ValueError, match="mutually exclusive"):
        _cfg(mcp_http_token="s3cret")  # nosec B106  # mcp_auth_mode defaults to oauth


def test_config_rejects_token_mode_without_http_token():
    with pytest.raises(ValueError, match="MCP_HTTP_TOKEN"):
        _cfg(mcp_auth_mode="token", mcp_http_token="")  # nosec B106


def test_explicit_issuer_wins():
    cfg = _cfg(oauth_issuer="https://sso.example.com")
    assert cfg.effective_oauth_issuer == "https://sso.example.com"
    assert cfg.effective_oauth_jwks_uri == "https://sso.example.com/.well-known/jwks.json"


def test_invalid_auth_mode_defaults_to_oauth():
    cfg = _cfg(mcp_auth_mode="bogus")
    assert cfg.mcp_auth_mode == "oauth"


# --- Token validation ------------------------------------------------------


@pytest.mark.asyncio
async def test_valid_token_returns_claims(rsa_key):
    validator = _validator(rsa_key)
    token = _sign(rsa_key, _claims())
    claims = await validator.validate(token)
    assert claims["sub"] == "usr:42"
    assert claims["iss"] == ISSUER


@pytest.mark.asyncio
async def test_expired_token_rejected(rsa_key):
    validator = _validator(rsa_key)
    token = _sign(rsa_key, _claims(exp=int(time.time()) - 3600))
    with pytest.raises(InvalidTokenError, match="expired"):
        await validator.validate(token)


@pytest.mark.asyncio
async def test_wrong_issuer_rejected(rsa_key):
    validator = _validator(rsa_key)
    token = _sign(rsa_key, _claims(iss="https://evil.example.com"))
    with pytest.raises(InvalidTokenError, match="issuer"):
        await validator.validate(token)


@pytest.mark.asyncio
async def test_wrong_audience_rejected(rsa_key):
    validator = _validator(rsa_key, audience="dolibarr-mcp")
    token = _sign(rsa_key, _claims(aud="other-client"))
    with pytest.raises(InvalidTokenError, match="Audience"):
        await validator.validate(token)


@pytest.mark.asyncio
async def test_matching_audience_accepted(rsa_key):
    validator = _validator(rsa_key, audience="dolibarr-mcp")
    token = _sign(rsa_key, _claims(aud=["dolibarr-mcp", "extra"]))
    claims = await validator.validate(token)
    assert claims["aud"] == ["dolibarr-mcp", "extra"]


@pytest.mark.asyncio
async def test_missing_required_scope_is_403(rsa_key):
    validator = _validator(rsa_key, required_scopes=["openid", "mcp"])
    token = _sign(rsa_key, _claims(scope="openid profile"))
    with pytest.raises(InvalidTokenError) as exc_info:
        await validator.validate(token)
    assert exc_info.value.error == "insufficient_scope"
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_bad_signature_rejected(rsa_key):
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    validator = _validator(rsa_key)
    token = _sign(other_key, _claims())
    with pytest.raises(InvalidTokenError, match="signature"):
        await validator.validate(token)


@pytest.mark.asyncio
async def test_non_rs256_alg_rejected(rsa_key):
    validator = _validator(rsa_key)
    token = _sign(rsa_key, _claims(), alg="HS256")
    with pytest.raises(InvalidTokenError, match="alg"):
        await validator.validate(token)


@pytest.mark.asyncio
async def test_unknown_kid_triggers_jwks_refresh(rsa_key):
    calls = {"n": 0}

    async def fetcher():
        calls["n"] += 1
        # First fetch has no matching key (simulates pre-rotation cache),
        # the forced refresh returns the current JWKS.
        if calls["n"] == 1:
            return {"keys": []}
        return _jwks(rsa_key.public_key())

    validator = SmartAuthTokenValidator(issuer=ISSUER, jwks_fetcher=fetcher)
    with pytest.raises(InvalidTokenError, match="no usable RSA keys"):
        await validator.validate(_sign(rsa_key, _claims(), kid="old-key"))

    calls["n"] = 0
    validator2 = SmartAuthTokenValidator(issuer=ISSUER, jwks_fetcher=fetcher)

    async def rotating_fetcher():
        calls["n"] += 1
        if calls["n"] == 1:
            return _jwks(rsa_key.public_key(), kid="old-key")
        return _jwks(rsa_key.public_key(), kid=KID)

    validator2 = SmartAuthTokenValidator(issuer=ISSUER, jwks_fetcher=rotating_fetcher)
    token = _sign(rsa_key, _claims(), kid=KID)
    claims = await validator2.validate(token)
    assert claims["sub"] == "usr:42"
    assert calls["n"] == 2  # initial fetch + one forced refresh on unknown kid


@pytest.mark.asyncio
async def test_malformed_token_rejected(rsa_key):
    validator = _validator(rsa_key)
    with pytest.raises(InvalidTokenError, match="Malformed"):
        await validator.validate("not-a-jwt")
    with pytest.raises(InvalidTokenError, match="Missing"):
        await validator.validate("  ")


@pytest.mark.asyncio
async def test_refresh_token_type_rejected(rsa_key):
    validator = _validator(rsa_key)
    token = _sign(rsa_key, _claims(tok="refresh"))
    with pytest.raises(InvalidTokenError, match="access token"):
        await validator.validate(token)


# --- HTTP middleware wiring -------------------------------------------------


class _DummySessionManager:
    def run(self):
        class _Ctx:
            async def __aenter__(self_inner):
                return None

            async def __aexit__(self_inner, *exc):
                return False

        return _Ctx()

    async def handle_request(self, scope, receive, send):
        from starlette.responses import PlainTextResponse

        await PlainTextResponse("ok")(scope, receive, send)


@pytest.fixture
def patched_jwks(monkeypatch, rsa_key):
    jwks = _jwks(rsa_key.public_key())

    async def fake_fetch(self):
        return jwks

    monkeypatch.setattr(SmartAuthTokenValidator, "_fetch_jwks", fake_fetch)
    return rsa_key


def test_http_app_uses_oauth_by_default(patched_jwks):
    key = patched_jwks
    # Server-key fallback opted in: the per-user key cannot be resolved in this
    # test (no userinfo/bootstrap reachable), so forwarding needs the opt-in.
    app = srv._build_http_app(_DummySessionManager(), _cfg(oauth_audience="dolibarr-mcp", oauth_allow_server_key_fallback=True))
    token = _sign(key, _claims())
    with TestClient(app) as client:
        assert client.post("/mcp").status_code == 401
        wrong = client.post("/mcp", headers={"Authorization": "Bearer wrong"})
        assert wrong.status_code == 401
        assert wrong.headers["www-authenticate"].startswith('Bearer error="invalid_token"')
        ok = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
        assert ok.status_code == 200 and ok.text == "ok"


def test_protected_resource_metadata_is_public(patched_jwks):
    app = srv._build_http_app(_DummySessionManager(), _cfg(oauth_audience="dolibarr-mcp"))
    with TestClient(app) as client:
        r = client.get("/.well-known/oauth-protected-resource")
        assert r.status_code == 200
        body = r.json()
        assert body["authorization_servers"] == [ISSUER]
        assert body["bearer_methods_supported"] == ["header"]
        assert body["resource"].startswith("http://")


def test_protected_resource_metadata_uses_public_url(patched_jwks):
    app = srv._build_http_app(
        _DummySessionManager(), _cfg(mcp_public_url="https://mcp.example.com", oauth_audience="dolibarr-mcp")
    )
    with TestClient(app) as client:
        r = client.get("/.well-known/oauth-protected-resource")
        assert r.status_code == 200
        assert r.json()["resource"] == "https://mcp.example.com/"


def test_legacy_token_mode_still_works():
    app = srv._build_http_app(_DummySessionManager(), _cfg(mcp_auth_mode="token", mcp_http_token="s3cret"))  # nosec B106
    with TestClient(app) as client:
        assert client.post("/mcp").status_code == 401
        ok = client.post("/mcp", headers={"Authorization": "Bearer s3cret"})
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_refuses_public_bind_without_any_auth():
    # token mode without MCP_HTTP_TOKEN is a configuration error (fail fast)
    with pytest.raises(ValueError, match="MCP_HTTP_TOKEN"):
        _cfg(mcp_auth_mode="token", mcp_http_host="0.0.0.0", mcp_http_token="")  # nosec B106
    # oauth mode with no derivable issuer no longer falls back to a token
    with pytest.raises(RuntimeError):
        await srv._run_http_server(_cfg(dolibarr_url="https://your-dolibarr-instance.com/api/index.php", mcp_http_host="0.0.0.0"))


@pytest.mark.asyncio
async def test_public_bind_with_oauth_requires_audience(patched_jwks):
    # PR #30 review: OAUTH_AUDIENCE is mandatory in OAuth mode (no audience check by default).
    with pytest.raises(RuntimeError, match="OAUTH_AUDIENCE"):
        await srv._run_http_server(_cfg(mcp_http_host="0.0.0.0"))


def test_http_app_requires_audience_in_oauth_mode(patched_jwks):
    with pytest.raises(RuntimeError, match="OAUTH_AUDIENCE"):
        srv._build_http_app(_DummySessionManager(), _cfg())


@pytest.mark.asyncio
async def test_public_bind_allowed_with_oauth():
    # Must not raise: OAuth issuer is derived from DOLIBARR_URL.
    cfg = _cfg(mcp_http_host="0.0.0.0")
    assert cfg.http_auth_active
    assert cfg.oauth_enabled


def test_middleware_passes_options_and_wellknown(patched_jwks):
    app = srv._build_http_app(_DummySessionManager(), _cfg(oauth_audience="dolibarr-mcp"))
    with TestClient(app) as client:
        # OPTIONS passes the auth middleware (no 401); without CORS configured the
        # router itself answers 405, which is fine.
        assert client.options("/mcp").status_code != 401
        assert client.get("/.well-known/anything").status_code == 200
        # well-known paths bypass auth even when they hit the catch-all route


# --- Per-user DOLIBARR_API_KEY after OAuth ----------------------------------


def test_subject_user_id():
    from dolibarr_mcp.oauth import subject_user_id

    assert subject_user_id({"sub": "usr:42"}) == 42
    assert subject_user_id({"sub": "acc:7"}) is None
    assert subject_user_id({"sub": "usr:abc"}) is None
    assert subject_user_id({}) is None


class _StubResp:
    status = 200

    async def json(self):
        return {"api_key": "user-key-123"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _StubSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None):
        assert url.endswith("/users/42")
        assert headers["DOLAPIKEY"] == "bootstrap-key"
        return _StubResp()


@pytest.mark.asyncio
async def test_resolve_dolibarr_api_key(monkeypatch):
    monkeypatch.setattr(oauth.aiohttp, "ClientSession", _StubSession)
    cache: dict[int, str] = {}
    key = await oauth.resolve_dolibarr_api_key("https://erp.example.com/api/index.php", "bootstrap-key", 42, cache)
    assert key == "user-key-123"
    assert cache[42][0] == "user-key-123"
    # Cached: second call does not hit the network again.
    cached = await oauth.resolve_dolibarr_api_key("https://erp.example.com/api/index.php", "bootstrap-key", 42, cache)
    assert cached == "user-key-123"


class _StubUserinfoResp:
    status = 200

    async def json(self):
        return {"sub": "usr:42", "dolibarr_api_key": "userinfo-key-456"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _StubUserinfoSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None):
        assert url == "https://smartauth.example.com/oauth/userinfo"
        assert headers["Authorization"] == "Bearer tok-abc"
        return _StubUserinfoResp()


@pytest.mark.asyncio
async def test_fetch_userinfo_api_key(monkeypatch):
    monkeypatch.setattr(oauth.aiohttp, "ClientSession", _StubUserinfoSession)
    cache: dict[str, str] = {}
    key = await oauth.fetch_userinfo_api_key("https://smartauth.example.com/oauth/userinfo", "tok-abc", "usr:42", cache)
    assert key == "userinfo-key-456"
    assert cache["usr:42"][0] == "userinfo-key-456"
    # Cached: second call does not hit the network again.
    cached = await oauth.fetch_userinfo_api_key("https://smartauth.example.com/oauth/userinfo", "tok-abc", "usr:42", cache)
    assert cached == "userinfo-key-456"


@pytest.mark.asyncio
async def test_fetch_userinfo_api_key_missing_claim(monkeypatch):
    class _NoKeyResp(_StubUserinfoResp):
        async def json(self):
            return {"sub": "usr:42"}

    class _NoKeySession(_StubUserinfoSession):
        def get(self, url, headers=None):
            return _NoKeyResp()

    monkeypatch.setattr(oauth.aiohttp, "ClientSession", _NoKeySession)
    cache: dict[str, str] = {}
    key = await oauth.fetch_userinfo_api_key("https://smartauth.example.com/oauth/userinfo", "tok-abc", "usr:42", cache)
    assert key is None
    assert not cache


def test_middleware_sets_contextvar_with_resolved_key(patched_jwks, monkeypatch):
    from dolibarr_mcp.oauth import current_oauth_api_key

    key = patched_jwks
    seen = {}

    class RecordingSM(_DummySessionManager):
        async def handle_request(self, scope, receive, send):
            from starlette.responses import PlainTextResponse

            seen["key"] = current_oauth_api_key.get()
            await PlainTextResponse("ok")(scope, receive, send)

    async def resolver(claims, token):
        assert claims["sub"] == "usr:42"
        return "user-key-xyz"

    # Inject the resolver by building the middleware stack manually.
    from dolibarr_mcp.oauth import OAuthAuthMiddleware

    async def fetcher():
        return _jwks(key.public_key())

    validator = SmartAuthTokenValidator(issuer=ISSUER, jwks_fetcher=fetcher)
    inner = RecordingSM()
    from starlette.applications import Starlette
    from starlette.routing import Route

    class EP:
        async def __call__(self, scope, receive, send):
            await inner.handle_request(scope, receive, send)

    app = Starlette(routes=[Route("/{path:path}", EP(), methods=["POST"])])
    app = OAuthAuthMiddleware(app, validator=validator, api_key_resolver=resolver)
    token = _sign(key, _claims(sub="usr:42"))
    with TestClient(app) as client:
        r = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert seen["key"] == "user-key-xyz"
    # Context var is reset after the request.
    assert current_oauth_api_key.get() is None


@pytest.mark.asyncio
async def test_handle_call_tool_uses_oauth_api_key(monkeypatch):
    from dolibarr_mcp.oauth import current_oauth_api_key

    monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
    monkeypatch.setenv("DOLIBARR_API_KEY", "bootstrap-key")
    captured = {}

    class DummyClient:
        def __init__(self, config):
            captured["api_key"] = config.api_key

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_status(self):
            return {"success": {"dolibarr_version": "21.0.0"}}

    monkeypatch.setattr(srv, "DolibarrClient", DummyClient)
    ctx = current_oauth_api_key.set("user-key-xyz")
    try:
        result = await srv.handle_call_tool("test_connection", {})
    finally:
        current_oauth_api_key.reset(ctx)
    assert captured["api_key"] == "user-key-xyz"
    assert result  # tool executed (success path returns a list of results)


# --- PR #30 review: fail-closed, cache TTL, renew on API failure ------------


def _middleware_app(rsa_key, resolver, **mw_kwargs):
    from starlette.applications import Starlette
    from starlette.routing import Route

    from dolibarr_mcp.oauth import OAuthAuthMiddleware

    async def fetcher():
        return _jwks(rsa_key.public_key())

    validator = SmartAuthTokenValidator(issuer=ISSUER, jwks_fetcher=fetcher, audience="dolibarr-mcp")
    reached = {}

    class EP:
        async def __call__(self, scope, receive, send):
            from starlette.responses import PlainTextResponse

            reached["hit"] = True
            await PlainTextResponse("ok")(scope, receive, send)

    app = Starlette(routes=[Route("/{path:path}", EP(), methods=["POST"])])
    app = OAuthAuthMiddleware(app, validator=validator, api_key_resolver=resolver, **mw_kwargs)
    return app, reached


def test_middleware_fails_closed_when_per_user_key_unresolvable(patched_jwks):
    # PR #30 review item 1: never forward with the server key when the
    # per-user key cannot be resolved - reject 401/403 instead.
    async def resolver(claims, token):
        return None

    app, reached = _middleware_app(patched_jwks, resolver)
    token = _sign(patched_jwks, _claims())
    with TestClient(app) as client:
        r = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code in (401, 403)
    assert not reached.get("hit")


def test_middleware_server_key_fallback_only_when_opted_in(patched_jwks):
    # The DOLIBARR_API_KEY fallback stays available only behind an explicit
    # opt-in flag (OAUTH_ALLOW_SERVER_KEY_FALLBACK=true).
    async def resolver(claims, token):
        return None

    app, reached = _middleware_app(patched_jwks, resolver, allow_server_key_fallback=True)
    token = _sign(patched_jwks, _claims())
    with TestClient(app) as client:
        r = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
    assert reached.get("hit")


@pytest.mark.asyncio
async def test_api_key_cache_entry_expires_after_ttl(monkeypatch):
    # PR #30 review item 4: the per-user API key cache must have a TTL.
    monkeypatch.setattr(oauth.aiohttp, "ClientSession", _StubUserinfoSession)
    cache: dict = {"usr:42": ("stale-key", time.monotonic() - 9999)}
    key = await oauth.fetch_userinfo_api_key(
        "https://smartauth.example.com/oauth/userinfo", "tok-abc", "usr:42", cache, cache_ttl_seconds=300
    )
    assert key == "userinfo-key-456"  # re-fetched instead of serving the stale entry
    assert cache["usr:42"][0] == "userinfo-key-456"


def test_invalidate_cached_api_key():
    # PR #30 review item 4: a 401/403 from Dolibarr drops the cached key so it
    # is re-resolved (renew on API failure).
    cache: dict = {"usr:42": ("user-key", time.time()), 42: ("user-key", time.time())}
    oauth.invalidate_cached_api_key(cache, "usr:42")
    oauth.invalidate_cached_api_key(cache, 42)
    assert not cache
