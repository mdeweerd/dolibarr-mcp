"""Tests for OAuth2 (SmartAuth) authentication of the MCP HTTP listener."""

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from starlette.testclient import TestClient

from dolibarr_mcp import dolibarr_mcp_server as srv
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


def test_legacy_token_fallback_when_no_issuer():
    cfg = _cfg(dolibarr_url="https://your-dolibarr-instance.com/api/index.php", mcp_http_token="s3cret")  # nosec B106
    assert cfg.effective_auth_mode == "token"
    assert not cfg.oauth_enabled
    assert cfg.http_auth_active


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
    app = srv._build_http_app(_DummySessionManager(), _cfg(oauth_audience="dolibarr-mcp"))
    token = _sign(key, _claims())
    with TestClient(app) as client:
        assert client.post("/mcp").status_code == 401
        wrong = client.post("/mcp", headers={"Authorization": "Bearer wrong"})
        assert wrong.status_code == 401
        assert wrong.headers["www-authenticate"].startswith('Bearer error="invalid_token"')
        ok = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
        assert ok.status_code == 200 and ok.text == "ok"


def test_protected_resource_metadata_is_public(patched_jwks):
    app = srv._build_http_app(_DummySessionManager(), _cfg())
    with TestClient(app) as client:
        r = client.get("/.well-known/oauth-protected-resource")
        assert r.status_code == 200
        body = r.json()
        assert body["authorization_servers"] == [ISSUER]
        assert body["bearer_methods_supported"] == ["header"]


def test_legacy_token_mode_still_works():
    app = srv._build_http_app(_DummySessionManager(), _cfg(mcp_auth_mode="token", mcp_http_token="s3cret"))  # nosec B106
    with TestClient(app) as client:
        assert client.post("/mcp").status_code == 401
        ok = client.post("/mcp", headers={"Authorization": "Bearer s3cret"})
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_refuses_public_bind_without_any_auth():
    with pytest.raises(RuntimeError):
        await srv._run_http_server(_cfg(mcp_auth_mode="token", mcp_http_host="0.0.0.0", mcp_http_token=""))  # nosec B106
    with pytest.raises(RuntimeError):
        await srv._run_http_server(_cfg(dolibarr_url="https://your-dolibarr-instance.com/api/index.php", mcp_http_host="0.0.0.0"))


@pytest.mark.asyncio
async def test_public_bind_allowed_with_oauth():
    # Must not raise: OAuth issuer is derived from DOLIBARR_URL.
    cfg = _cfg(mcp_http_host="0.0.0.0")
    assert cfg.http_auth_active
    assert cfg.oauth_enabled


def test_middleware_passes_options_and_wellknown(patched_jwks):
    app = srv._build_http_app(_DummySessionManager(), _cfg())
    with TestClient(app) as client:
        # OPTIONS passes the auth middleware (no 401); without CORS configured the
        # router itself answers 405, which is fine.
        assert client.options("/mcp").status_code != 401
        assert client.get("/.well-known/anything").status_code == 200
        # well-known paths bypass auth even when they hit the catch-all route
