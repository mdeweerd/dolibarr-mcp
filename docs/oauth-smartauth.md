# OAuth2 with SmartAuth (HTTP transport)

By default (`MCP_AUTH_MODE=oauth`) the HTTP listener authenticates clients with OAuth2 access tokens
issued by the [SmartAuth](https://github.com/dolismartmaker/smartauth) module (OAuth2/OIDC server) on
your Dolibarr instance. This guide covers a production deployment behind a reverse proxy with three
reusable hosts:

- `https://dolibarr.example.com` — Dolibarr and its REST API (module *Web services API (REST)* enabled)
- `https://auth.example.com` — SmartAuth public portal (`/.well-known/*`, `/oauth/*`, consent screen)
- `https://mcp.example.com` — dolibarr-mcp in streamable HTTP behind the reverse proxy

Flow: MCP client → SmartAuth token (RS256 JWT, `Authorization: Bearer`) → dolibarr-mcp → Dolibarr API
(`DOLAPIKEY`).

> Note: the OAuth2 support currently lives on the `feat/supplier-recurring-invoice-templates` branch of
> this fork; upstream integration is pending.

## SmartAuth prerequisites

- SmartAuth installed on the Dolibarr instance with its OAuth server enabled (module setup, *Serveur
  OAuth* tab).
- The OIDC endpoints are served by the module's public portal (`htdocs/custom/smartauth/public`),
  designed as the DocumentRoot of a dedicated host. The Dolibarr root does **not** expose them.
- No dynamic client registration (RFC 7591): OAuth clients are created in the Dolibarr administration
  only.
- Per-client scopes: `openid` (required for OIDC) and `dolibarr_api` ("Access your Dolibarr API key")
  when the installed version exposes it — it enables per-user delegation.

## Server configuration

With distinct hosts, `DOLIBARR_URL` points at the Dolibarr REST API and `OAUTH_ISSUER` at the SmartAuth
portal. When `OAUTH_ISSUER` is empty it is derived from `DOLIBARR_URL` (the Dolibarr root), which does
not serve the OIDC endpoints — always set it explicitly in a dedicated-portal setup.

```env
MCP_TRANSPORT=http
MCP_HTTP_HOST=127.0.0.1
MCP_HTTP_PORT=8080
MCP_AUTH_MODE=oauth
DOLIBARR_URL=https://dolibarr.example.com/api/index.php
DOLIBARR_API_KEY=<bootstrap key, optional>
OAUTH_ISSUER=https://auth.example.com
OAUTH_REQUIRED_SCOPES=openid dolibarr_api
MCP_PUBLIC_URL=https://mcp.example.com
```

Key variables (see [configuration.md](configuration.md) for the full list):

| Variable                | Role                                                                                               |
| ----------------------- | -------------------------------------------------------------------------------------------------- |
| `DOLIBARR_URL`          | Dolibarr REST API endpoint used for tool calls (`DOLAPIKEY`).                                      |
| `OAUTH_ISSUER`          | SmartAuth issuer; validates `iss` and locates the JWKS.                                            |
| `OAUTH_AUDIENCE`        | Expected `aud` claim (the OAuth client_id). **Mandatory in OAuth mode**: startup fails without it. |
| `OAUTH_REQUIRED_SCOPES` | Scopes required on access tokens; also advertised as `scopes_supported` in the resource metadata.  |
| `MCP_PUBLIC_URL`        | Public URL of this server as clients reach it; published as the RFC 9728 `resource`.               |

`DOLIBARR_API_KEY` is the bootstrap key in oauth mode: it is only used to resolve each user's own
`llx_user.api_key` (`GET /users/{id}`). When a user's key cannot be resolved the request is rejected with
403 (fail closed); set `OAUTH_ALLOW_SERVER_KEY_FALLBACK=true` to let tool calls fall back to the
bootstrap key instead. Without `DOLIBARR_API_KEY`, every OAuth user must carry an API key on their
Dolibarr user card (exposed via the `dolibarr_api` scope userinfo claim). Cached per-user keys expire
after `OAUTH_API_KEY_CACHE_TTL_SECONDS` (default 300) and are dropped on a 401/403 from Dolibarr.

`OAUTH_REQUIRED_SCOPES=openid dolibarr_api` (verified with LM Studio) is the recommended setting when the
installed SmartAuth exposes the `dolibarr_api` scope: it is advertised as `scopes_supported`, so
interactive clients request both scopes, and the token then carries `dolibarr_api` which enables the
per-user delegation via the userinfo claim. Caveat: the list is also enforced on every access token, so
machine-to-machine tokens issued without these scopes are rejected — leave the variable empty while using
scope-less `client_credentials` clients.

`OAUTH_REQUIRED_SCOPES=openid dolibarr_api` (verified with LM Studio) is the recommended setting when the
installed SmartAuth exposes the `dolibarr_api` scope: it is advertised as `scopes_supported`, so
interactive clients request both scopes, and the token then carries `dolibarr_api` which enables the
per-user delegation via the userinfo claim. Caveat: the list is also enforced on every access token, so
machine-to-machine tokens issued without these scopes are rejected — leave the variable empty while using
scope-less `client_credentials` clients.

`OAUTH_REQUIRED_SCOPES=openid dolibarr_api` (verified with LM Studio) is the recommended setting when the
installed SmartAuth exposes the `dolibarr_api` scope: it is advertised as `scopes_supported`, so
interactive clients request both scopes, and the token then carries `dolibarr_api` which enables the
per-user delegation via the userinfo claim. Caveat: the list is also enforced on every access token, so
machine-to-machine tokens issued without these scopes are rejected — leave the variable empty while using
scope-less `client_credentials` clients.

## OAuth clients

Interactive clients (LM Studio, Claude Desktop, …):

- Public client with PKCE (required), grants `authorization_code` + `refresh_token`.
- Scopes: `openid`, `dolibarr_api`, `offline_access`.
- Redirect URI: the client's exact callback (strict match on the SmartAuth side, port included). LM
  Studio uses `http://127.0.0.1:33389/mcp-oauth-callback` and takes its client id from the `auth` object
  of its `mcp.json`:

```json
{
  "mcpServers": {
    "dolibarr": {
      "url": "https://mcp.example.com",
      "auth": {
        "CLIENT_ID": "<client_id>"
      }
    }
  }
}
```

Machine-to-machine clients:

- Confidential client (generated secret), grant `client_credentials` only, dedicated service user (that
  user's permissions apply), no personal scopes.
- The redirect URI is unused in this flow.

Token test:

```bash
curl -s -u <client_id>:<client_secret> \
    -d grant_type=client_credentials \
    https://auth.example.com/oauth/token | jq .
```

## Client flow and observed pitfalls

1. The client discovers the protected resource metadata (`/.well-known/oauth-protected-resource`:
   `resource`, `authorization_servers`, `scopes_supported`), then the issuer metadata
   (`/.well-known/openid-configuration`).
2. Authorization request (code + PKCE S256). SmartAuth requires at least one scope: an empty scope is
   rejected (`invalid_scope`, "At least one scope is required.").
3. Login on the portal, then a consent screen the first time (per client and scope set); afterwards the
   redirect is immediate.
4. Redirect to the client callback with the code; token exchange on `/oauth/token`.

After the first flow, verify the delegation claim:

```bash
curl -s -H "Authorization: Bearer <access_token>" \
    https://auth.example.com/oauth/userinfo | jq .
```

If `dolibarr_api_key` is present, per-user delegation is complete and the bootstrap key is a plain
fallback. Otherwise stay on the fallback: an API key on every calling user's card.

LM Studio specifics (verified): it builds its authorization request from `scopes_supported` (an absent
field means an empty scope sent to the authorize endpoint), validates `resource` against the origin it
connected to (`MCP_PUBLIC_URL` must be published), and registers a fixed callback port.

## Per-user delegation

After validating a token, the server resolves the authenticated user's own `llx_user.api_key`: preferably
from the SmartAuth userinfo (`dolibarr_api_key` claim, `dolibarr_api` scope), otherwise via
`GET /users/{id}` with the bootstrap key, then caches it. Tool calls run with the OAuth user's rights,
not the bootstrap account's.

## Troubleshooting

| Symptom                                                          | Cause                                                                                                                                |
| ---------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| JWKS probe 404 at startup                                        | `OAUTH_ISSUER` empty: issuer derived from `DOLIBARR_URL`, which does not serve OIDC endpoints                                        |
| "Protected resource ... does not match expected ... (or origin)" | RFC 9728 `resource` not at the public URL: `MCP_PUBLIC_URL` missing or server not restarted                                          |
| `invalid_scope` "At least one scope is required."                | Client sent an empty scope: `scopes_supported` missing from the resource metadata, or `openid` not allowed on the client             |
| Logged in on the portal but no return to the app                 | Consent screen (first time: approve), or the client's callback listener already closed (timeout): restart the connection client-side |
| Tool calls fail with 401 from Dolibarr                           | User has no API key and no bootstrap key was configured                                                                              |

## References

- [SmartAuth module](https://github.com/dolismartmaker/smartauth) —
  [rendered documentation](https://doc.cap-rel.fr/smartauth/oauth) —
  [Dolistore 2509](https://www.dolistore.com/product.php?id=2509&l=fr)
- [RFC 9728 — Protected Resource Metadata](https://www.rfc-editor.org/rfc/rfc9728.html)
- [MCP Authorization specification](https://modelcontextprotocol.io/specification/2025-06-18/basic/authorization)
