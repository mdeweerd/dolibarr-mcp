# Dolibarr MCP Server

Dolibarr MCP delivers a Model Context Protocol (MCP) interface for the Dolibarr ERP/CRM. The project
mirrors the project structure of [`prestashop-mcp`](https://github.com/latinogino/prestashop-mcp): an
async API client, a production-ready STDIO server, and focused documentation.

**Design Note:** While sharing the same architecture, this server implements **specialized search tools**
(e.g., `search_products_by_ref`, `resolve_product_ref`) instead of a single unified `get_` tool. This
design choice ensures efficient server-side filtering via Dolibarr's SQL API, preventing the agent from
accidentally loading thousands of records and exceeding context limits.

Claude Desktop and other MCP-aware tools can use the server to manage customers, products, invoices,
orders, and contacts in a Dolibarr instance.

Consult the bundled [documentation index](docs/README.md) for deep dives into configuration, API
coverage, and contributor workflows.

## ✨ Features

- **Full ERP coverage** – CRUD tools for users, customers, products, invoices, proposals, orders,
  contacts, projects, and raw API access.
- **Emailing** – Email template tools and mass-mailing (campaign) tools (Dolibarr >= 23), with a
  GDPR/CNIL compliance reminder in the tool descriptions. Sending a campaign stays in the Dolibarr UI
  with explicit human confirmation, and the sending traces are protected: `update_mailing` refuses a
  campaign already sent (status 2 or 3) and `delete_mailing` refuses to delete a campaign when any target
  was sent (target status 1, 2 or 3). `get_emailing_substitution_fields` lists the substitution tags
  (`__EMAIL__`, `__LASTNAME__`, `__OTHER1__`..`__OTHER5__`, `__UNSUBSCRIBE__`, ...) usable in mailings
  and templates, with a short description of each.
- **Extrafields** – definition CRUD over `/setup/extrafields` (`get_extrafields`, `get_extrafield`,
  `create_extrafield`, `update_extrafield` with a client-side GET-merge-PUT full record — upstream PUT
  would otherwise NULL unmentioned fields — `delete_extrafield`; ADMIN-only upstream, with
  `thirdparty`→`societe`/`contact`→`socpeople` normalized client-side) plus values on objects via
  `array_options` (`get_object_extrafields`, `set_object_extrafields` over a curated 14-type enum;
  partial PUTs safe on Dolibarr >= 20.0.4, `intervention` refused on set).
- **Supplier proposals (price requests)** – CRUD tools on `/supplierproposals`, scoped to what the REST
  API actually offers: no tool for validate, line update/delete or document upload (no endpoint exists on
  any released Dolibarr). `add_supplier_proposal_line` reads the instance version and refuses with an
  explicit error below Dolibarr 25.0.0, and `delete_supplier_proposal` refuses non-drafts so the trace of
  sent price requests is preserved.
- **Supplier orders (purchase orders)** – lifecycle tools on `/supplierorders`: list (native status
  keyword filter), CRUD, lines from Dolibarr 23, then `validate_supplier_order`,
  `approve_supplier_order`, `send_supplier_order` and `receive_supplier_order`. Guards mirror the
  Dolibarr UI where the REST API has none: only drafts are deleted, only approved orders are sent (no
  status check in the API on 24.0.x and older), only sent orders are received.
- **Advanced Search** – Server-side filtering for products, customers, and projects to minimize token
  usage and costs.
- **Category filters (tags)** – `category_id` filtering on the list tools that support it upstream:
  `get_members`, `get_customers` (+ `mode` 0-4: exact category membership vs current
  customer/prospect/supplier status), `get_suppliers` (`mode=4` fixed), `get_products`, `get_contacts` (+
  `thirdparty_ids`) and `get_projects`, the search variants on those endpoints (`search_customers`,
  `search_thirdparties` — also with `mode` —, `search_products_by_ref`, `search_products_by_label`,
  `search_projects`), plus `get_thirdparties_by_category` (one page, optional `include_total`) and the
  existence-only `category_has_objects`. On `/thirdparties`, `mode=0` + `category_id` is resolved
  client-side as an exact membership union over both category tables (the native upstream mode=0 category
  join is broken on Dolibarr 21/24); modes 1-4 stay native. Bounded pagination (`1 <= limit <= 200`,
  `page >= 1`) on these paths; see the `get_docs` topic `category_filters` for the routing table, the
  mode table and the contact / ticket limitations.
- **Async/await HTTP client** – Efficient Dolibarr API wrapper with structured error handling.
- **Ready for MCP hosts** – STDIO transport compatible with Claude Desktop out of the box.
- **Shared workflow with prestashop-mcp** – Identical developer ergonomics and documentation structure
  across both repositories.

## ✅ Prerequisites

- Python 3.8 or newer.
- Access to a Dolibarr installation with the REST API enabled and a personal API token.

## 📦 Installation

### Linux / macOS

```bash
git clone https://github.com/latinogino/dolibarr-mcp.git
cd dolibarr-mcp
python3 -m venv venv_dolibarr
source venv_dolibarr/bin/activate
pip install -e .
# Optional development extras
pip install -e '.[dev]'
```

While the virtual environment is active record the Python executable path with `which python`. Claude
Desktop must launch the MCP server using this interpreter.

### Windows (PowerShell)

```powershell
git clone https://github.com/latinogino/dolibarr-mcp.git
Set-Location dolibarr-mcp
py -3 -m venv venv_dolibarr
./venv_dolibarr/Scripts/Activate.ps1
pip install -e .
# Optional development extras (escape brackets in PowerShell)
pip install -e .`[dev`]
```

Run `Get-Command python` (or `Get-Command python.exe`) while the environment is activated and note the
absolute path. Claude Desktop should use this interpreter inside the virtual environment, for example
`C:\\path\\to\\dolibarr-mcp\\venv_dolibarr\\Scripts\\python.exe`.

### Docker (optional)

```bash
# Copy the template and update credentials (file is gitignored)
cp .env.example .env

# Start the HTTP listener for MCP clients (Open WebUI, MCPO, etc.)
docker compose up -d
# or
docker build -t dolibarr-mcp .
docker run -d \
    -e DOLIBARR_URL=https://your-dolibarr.example.com/api/index.php \
    -e DOLIBARR_API_KEY=YOUR_API_KEY \
    dolibarr-mcp
```

## ⚙️ Configuration

### Environment variables

The server reads configuration from the environment or a `.env` file. Both `DOLIBARR_URL` and
`DOLIBARR_SHOP_URL` are accepted for the base API address. The repository `.gitignore` excludes `.env`,
so a local `.env` file will not be overwritten by `git pull` on your server.

| Variable                             | Description                                                                                                                                |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `DOLIBARR_URL` / `DOLIBARR_SHOP_URL` | Base Dolibarr API endpoint, e.g. `https://example.com/api/index.php`. Trailing slashes are handled automatically.                          |
| `DOLIBARR_API_KEY`                   | Personal Dolibarr API token.                                                                                                               |
| `LOG_LEVEL`                          | Optional logging verbosity (`INFO`, `DEBUG`, `WARNING`, …).                                                                                |
| `MCP_TRANSPORT`                      | Transport to use: `stdio` (default) or `http` for streamable HTTP.                                                                         |
| `MCP_HTTP_HOST`                      | Host/interface to bind when using HTTP transport (default `127.0.0.1`).                                                                    |
| `MCP_AUTH_MODE`                      | HTTP authentication mode: `token` (**default**, legacy static bearer) or `oauth` (opt-in, SmartAuth OAuth2 access tokens).                 |
| `OAUTH_ISSUER`                       | SmartAuth OAuth2 issuer. Empty = derived from `DOLIBARR_URL` (the Dolibarr root URL).                                                      |
| `OAUTH_AUDIENCE`                     | Expected `aud` claim of access tokens (the OAuth `client_id` registered for the MCP server in SmartAuth admin). Empty = no audience check. |
| `OAUTH_REQUIRED_SCOPES`              | Comma-separated scopes every access token must carry. Empty = none required.                                                               |
| `MCP_HTTP_TOKEN`                     | Legacy static bearer token, used with `MCP_AUTH_MODE=token`. **Mandatory** in that mode when `MCP_HTTP_HOST` is not a loopback address.    |
| `MCP_CORS_ORIGINS`                   | Comma-separated list of allowed browser origins. Empty (default) disables CORS.                                                            |
| `MCP_READ_ONLY`                      | `true` exposes only read tools (no create/update/delete/validate). Default `false`.                                                        |
| `MCP_ENABLE_RAW_API`                 | `true` exposes the `dolibarr_raw_api` tool (arbitrary API calls). Default `false`.                                                         |
| `MCP_BIND_ADDRESS`                   | Host interface published by Docker Compose (default `127.0.0.1`).                                                                          |
| `MCP_HTTP_PORT`                      | Port to bind when using HTTP transport (default `8080`).                                                                                   |
| `MCP_HOST_PORT`                      | Optional host port to publish in Docker Compose (default `18004`).                                                                         |
| `MCP_CONTAINER_NAME`                 | Optional Docker Compose container name (default `dolibarr-mcp-server`).                                                                    |
| `MCP_NETWORK_NAME`                   | Optional Docker Compose network name (default `dolibarr-mcp-net`).                                                                         |
| `MCP_NETWORK_EXTERNAL`               | Set to `true` to reuse an existing Docker network (default `false`).                                                                       |

Example `.env`:

```env
DOLIBARR_URL=https://your-dolibarr.example.com/api/index.php
DOLIBARR_API_KEY=YOUR_API_KEY
LOG_LEVEL=INFO
MCP_CONTAINER_NAME=dolibarr-mcp-server
MCP_NETWORK_NAME=dolibarr-mcp-net
MCP_NETWORK_EXTERNAL=false
```

### Claude Desktop configuration

Add the following block to `claude_desktop_config.json`, replacing the paths and credentials with your
own values:

```json
{
  "mcpServers": {
    "dolibarr": {
      "command": "C:\\path\\to\\dolibarr-mcp\\venv_dolibarr\\Scripts\\python.exe",
      "args": [
        "-m",
        "dolibarr_mcp.dolibarr_mcp_server"
      ],
      "cwd": "C:\\path\\to\\dolibarr-mcp",
      "env": {
        "DOLIBARR_SHOP_URL": "https://your-dolibarr.example.com",
        "DOLIBARR_API_KEY": "YOUR_API_KEY"
      }
    }
  }
}
```

Restart Claude Desktop after saving the configuration. The MCP server reads the same environment
variables when launched from Linux or macOS hosts.

### Open WebUI configuration

Open WebUI connects to the Dolibarr MCP server over Streamable HTTP, so start the server with
`MCP_TRANSPORT=http` (locally or via Docker Compose) and then add a new MCP server in **Settings → Admin
→ MCP Servers**.

Example configuration (URL + optional headers):

```json
{
  "name": "dolibarr",
  "url": "http://localhost:8080/",
  "headers": {
    "mcp-protocol-version": "2024-11-05",
    "Authorization": "Bearer <SMARTAUTH_ACCESS_TOKEN>"
  }
}
```

`<SMARTAUTH_ACCESS_TOKEN>` is an OAuth2 access token issued by the
[SmartAuth](https://github.com/dolismartmaker/smartauth) module on your Dolibarr instance (authorization
code + PKCE, or client credentials). The MCP server validates it against the issuer's JWKS — see
[HTTP authentication](#-http-authentication-oauth2-smartauth). With the legacy mode
(`MCP_AUTH_MODE=token`), use `Bearer <MCP_HTTP_TOKEN>` instead.

If you are running Docker Compose, point the URL at `http://<host>:${MCP_HOST_PORT:-18004}/` instead.

### LM Studio configuration

LM Studio also connects over Streamable HTTP. Ensure the server is running with `MCP_TRANSPORT=http` and
then open **Settings → MCP Servers → Add Server**.

Example entry:

```text
Name: dolibarr
URL:  http://localhost:8080/
Header: Authorization: Bearer <SMARTAUTH_ACCESS_TOKEN>
```

If you are using Docker, substitute the host port published by `docker-compose.yml`, for example
`http://localhost:18004/`.

### 🔒 Security

#### HTTP authentication (OAuth2 / SmartAuth)

By default (`MCP_AUTH_MODE=token`) the HTTP listener authenticates clients with a **legacy static bearer
token** (`MCP_HTTP_TOKEN`). To use **OAuth2 access tokens issued by the SmartAuth module** on your
Dolibarr instance ([dolismartmaker/smartauth](https://github.com/dolismartmaker/smartauth)), set
`MCP_AUTH_MODE=oauth`. Enable SmartAuth in Dolibarr, register an OAuth2 client for the MCP server (Setup
→ SmartAuth → OAuth2 clients), then obtain a token via authorization code + PKCE or client credentials
and send it as `Authorization: Bearer <token>`.

The server validates each token offline against the issuer's JWKS (`<issuer>/.well-known/jwks.json`,
derived from `DOLIBARR_URL` unless `OAUTH_ISSUER` is set): RS256 signature, `iss`, `exp`/`nbf`/`iat`,
optional `aud` (`OAUTH_AUDIENCE`) and scopes (`OAUTH_REQUIRED_SCOPES`). It also publishes
`/.well-known/oauth-protected-resource` (RFC 9728) so MCP clients can discover the authorization server;
behind a reverse proxy set `MCP_PUBLIC_URL` so the published `resource` matches the public origin. See
the dedicated [OAuth2 with SmartAuth guide](docs/oauth-smartauth.md) for a full deployment walk-through.
The listener still refuses to bind a non-loopback interface without any authentication configured.

After validation, the server resolves the authenticated user's own `DOLIBARR_API_KEY`
(`llx_user.api_key`, read via `GET /users/{id}` from the `usr:<id>` sub claim with the bootstrap key,
then cached) and runs all Dolibarr API calls with that per-user key — so tool calls carry the rights of
the OAuth-authenticated user, not of the shared bootstrap account.

The legacy static token remains available with `MCP_AUTH_MODE=token` + `MCP_HTTP_TOKEN` (e.g.
`openssl rand -hex 32`).

- **Network exposure**: the listener binds `127.0.0.1` by default and Docker Compose publishes the port
  on `127.0.0.1` only. Expose it further only behind a VPN or an authenticated reverse proxy
  (`MCP_BIND_ADDRESS`).
- **CORS** is disabled unless origins are listed in `MCP_CORS_ORIGINS`.
- **Least privilege**: create a dedicated Dolibarr user with minimal rights for the API key, use
  `MCP_READ_ONLY=true` when write access is not needed, and keep `dolibarr_raw_api` disabled
  (`MCP_ENABLE_RAW_API=false`) unless required.

## ▶️ Usage

### Start the MCP server

The server communicates over STDIO by default, so run it in the foreground from the virtual environment:

```bash
python -m dolibarr_mcp.dolibarr_mcp_server
```

Logs are written to stderr to avoid interfering with the MCP protocol. Keep the process running while
Claude Desktop is active.

### HTTP streaming mode (for Open WebUI or remote MCP clients)

Enable the HTTP transport by setting `MCP_TRANSPORT=http` (and optionally `MCP_HTTP_HOST` /
`MCP_HTTP_PORT`). This keeps the server running without STDIO and exposes the Streamable HTTP transport
compatible with Open WebUI:

```bash
MCP_TRANSPORT=http MCP_HTTP_PORT=8080 python -m dolibarr_mcp.dolibarr_mcp_server
```

Then point Open WebUI’s MCP configuration at `http://<host>:8080/`. The MCP protocol headers (including
`mcp-protocol-version`) are handled automatically by Open WebUI’s MCP client.

### Docker Compose listener (recommended for MCP clients)

The bundled `docker-compose.yml` starts the HTTP listener by default so MCP clients such as Open WebUI or
MCPO can connect to `http://<host>:${MCP_HOST_PORT:-18004}/` right away.

### Test the Dolibarr credentials

Use the standalone connectivity check before wiring the server into an MCP host:

```bash
python -m dolibarr_mcp.test_connection --url https://your-dolibarr.example.com/api/index.php --api-key YOUR_API_KEY
```

When the environment variables are already set, omit the overrides and run
`python -m dolibarr_mcp.test_connection`.

## 🧪 Development

- Run the test-suite with `pytest` (see [`docs/development.md`](docs/development.md) for coverage options
  and Docker helpers).
- Editable installs rely on the `src/` layout and expose the `dolibarr-mcp` console entry point for
  backwards compatibility.
- The repository structure, tooling, and docs intentionally mirror
  [`prestashop-mcp`](https://github.com/latinogino/prestashop-mcp) to keep the companion projects
  aligned.

## 📄 License

Released under the [MIT License](LICENSE).
