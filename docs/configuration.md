# Configuration

The Dolibarr MCP server reads configuration from environment variables. Use a `.env` file during
development or configure the variables directly in the MCP host application that will launch the server.

| Variable                             | Description                                                                                                                                                                                                      |
| ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `DOLIBARR_URL` / `DOLIBARR_SHOP_URL` | Base API URL, e.g. `https://your-dolibarr.example.com/api/index.php` (legacy configs that still export `DOLIBARR_BASE_URL` are also honoured).                                                                   |
| `DOLIBARR_API_KEY`                   | Personal Dolibarr API token assigned to your user.                                                                                                                                                               |
| `LOG_LEVEL`                          | Optional logging level (`INFO`, `DEBUG`, `WARNING`, …).                                                                                                                                                          |
| `ALLOW_REF_AUTOGEN`                  | When `true`, the wrapper auto-generates missing `ref` values for create operations.                                                                                                                              |
| `REF_AUTOGEN_PREFIX`                 | Prefix used for generated references (default `AUTO`).                                                                                                                                                           |
| `DEBUG_MODE`                         | When `true`, request/response bodies are logged without secrets.                                                                                                                                                 |
| `MAX_RETRIES`                        | Retries for transient HTTP errors (default `2`).                                                                                                                                                                 |
| `RETRY_BACKOFF_SECONDS`              | Base backoff for retries (default `0.5`).                                                                                                                                                                        |
| `MCP_TRANSPORT`                      | `stdio` (default) or `http` for the Streamable HTTP listener.                                                                                                                                                    |
| `MCP_HTTP_HOST` / `MCP_HTTP_PORT`    | Bind address and port of the HTTP listener (default `127.0.0.1:8080`).                                                                                                                                           |
| `MCP_AUTH_MODE`                      | HTTP authentication: `token` (default, legacy static bearer) or `oauth` (opt-in, SmartAuth OAuth2 tokens). Mutually exclusive with `MCP_HTTP_TOKEN`; setting both (or `token` without a token) fails at startup. |
| `OAUTH_ISSUER`                       | SmartAuth issuer URL; empty = derived from `DOLIBARR_URL` (Dolibarr root URL).                                                                                                                                   |
| `OAUTH_JWKS_URI`                     | JWKS endpoint; empty = `<OAUTH_ISSUER>/.well-known/jwks.json`.                                                                                                                                                   |
| `OAUTH_AUDIENCE`                     | Expected `aud` claim (OAuth client_id of the MCP server in SmartAuth admin). **Mandatory in OAuth mode** — startup fails without it.                                                                             |
| `OAUTH_REQUIRED_SCOPES`              | Comma-separated scopes required on access tokens (empty = none); also advertised as `scopes_supported` in the RFC 9728 resource metadata (default `openid` when empty).                                          |
| `OAUTH_API_KEY_CACHE_TTL_SECONDS`    | TTL of the cached per-user `DOLIBARR_API_KEY` (default `300`); a 401/403 from Dolibarr also drops the cached key so it is re-resolved.                                                                           |
| `OAUTH_ALLOW_SERVER_KEY_FALLBACK`    | `true` allows tool calls to fall back to `DOLIBARR_API_KEY` when the OAuth user's own key cannot be resolved; default `false` rejects the request with 403 (fail closed).                                        |
| `MCP_PUBLIC_URL`                     | Public URL of the server as clients reach it; published as the RFC 9728 `resource` on `/.well-known/oauth-protected-resource`. Set it behind a reverse proxy (default: raw `http://host:port` binding).          |
| `MCP_HTTP_TOKEN`                     | Legacy static bearer token (`MCP_AUTH_MODE=token` only); mandatory on non-loopback binds in that mode. Must not be set in OAuth mode.                                                                            |
| `MCP_CORS_ORIGINS`                   | Comma-separated allowed browser origins; empty disables CORS.                                                                                                                                                    |
| `MCP_READ_ONLY`                      | `true` exposes only read tools.                                                                                                                                                                                  |
| `MCP_ENABLE_RAW_API`                 | `true` exposes the `dolibarr_raw_api` escape-hatch tool.                                                                                                                                                         |
| `MCP_API_MAX_CONCURRENT`             | Maximum concurrent Dolibarr API requests (default `50`; `0` disables throttling). Excess requests wait in a fair per-user/per-tool queue (FR-14).                                                                 |

## Example `.env`

```env
DOLIBARR_URL=https://your-dolibarr.example.com/api/index.php
DOLIBARR_API_KEY=your_api_key
LOG_LEVEL=INFO
ALLOW_REF_AUTOGEN=true
REF_AUTOGEN_PREFIX=AUTO
DEBUG_MODE=false
```

The [`Config` class](../src/dolibarr_mcp/config.py) is built with `pydantic-settings`. It validates the
values on load, applies alias support for legacy variable names and raises a descriptive error if
placeholder credentials are detected.

## Testing credentials

Use the standalone helper to verify that the credentials are accepted by Dolibarr before wiring the
server into your MCP host:

```bash
python -m dolibarr_mcp.test_connection --url https://your-dolibarr.example.com/api/index.php --api-key YOUR_KEY
```
