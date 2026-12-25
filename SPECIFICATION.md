# Dolibarr MCP Server — Specification

## Purpose and context

`dolibarr-mcp` is a Model Context Protocol (MCP) server that exposes a Dolibarr ERP/CRM instance to
MCP-aware AI clients (Claude Desktop, Open WebUI, LM Studio, MCPO). It wraps the Dolibarr REST API behind
a curated set of typed tools so an agent can manage customers, products, invoices, orders, contacts,
projects, users, documents and tickets without loading raw API payloads into its context window.

This project is self-contained: its architecture and documentation layout are defined in this repository
itself (see `docs/`).

### Hard constraints

- Target platform: Dolibarr REST API (developed against v21.x, tested against instances exposing
  `/api/index.php`).
- Runtime: Python >= 3.10. Async/await throughout (`aiohttp` for HTTP, `mcp` SDK for the protocol).
- Deployment models: STDIO (default, for Claude Desktop), Streamable HTTP (for Open WebUI and remote
  clients), and Docker Compose for the HTTP listener.
- No modification of the Dolibarr server itself; the MCP server is a pure API client.
- Security floor: the HTTP listener must refuse to bind a non-loopback interface without authentication;
  by default this is OAuth2 via the SmartAuth module (`MCP_AUTH_MODE=oauth`), with the legacy static
  bearer token (`MCP_HTTP_TOKEN`, `MCP_AUTH_MODE=token`) as fallback.

## Roles

| Role                | What they may do                                                                  |
| ------------------- | --------------------------------------------------------------------------------- |
| MCP host / AI agent | Call any exposed tool; subject to `MCP_READ_ONLY` and `MCP_ENABLE_RAW_API` policy |
| Dolibarr admin      | Configure the instance, issue API keys, grant least-privilege rights              |
| Developer           | Run tests, extend tool coverage, maintain docs and CI                             |

## Functional requirements

### FR-1 — Connectivity

- FR-1.1: `get_status` returns the Dolibarr version and access-lock state.
- FR-1.2: `test_connection` / `python -m dolibarr_mcp.test_connection` validates URL + API key standalone
  before wiring into an MCP host.

### FR-2 — CRUD tool groups

Each resource group exposes list, get-by-id/ref, create, update, delete (where the API allows):

- FR-2.1 Users: `get_users`, `get_user_by_id`, `create_user`, `update_user`, `delete_user`
- FR-2.2 Customers (third parties): `get_customers`, `get_customer_by_id`, `create_customer`,
  `update_customer`, `delete_customer`. `get_customers` accepts an optional `client` filter (thirdparty
  type: 0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect) sent via `sqlfilters`; `update_customer`
  accepts `client` and `idprof1`-`idprof6` (the API maps `idprof1`/`idprof2`/ `idprof3` to
  siren/siret/ape — `siren`/`siret` property names are not written).
- FR-2.3 Products: `get_products`, `get_product_by_id`, `create_product`, `update_product`,
  `delete_product`
- FR-2.4 Invoices: `get_invoices`, `get_invoice_by_id`, `create_invoice`, `create_invoice_draft`,
  `update_invoice`, `delete_invoice`, `add_invoice_line`, `update_invoice_line`, `delete_invoice_line`
- FR-2.5 Orders: `get_orders`, `get_order_by_id`, `create_order`, `update_order`, `delete_order`;
  `get_orders` accepts a `ref` filter (prefix match on the order number via `sqlfilters`).
- FR-2.6 Projects: `get_projects`, `get_project_by_id`, `create_project`, `update_project`,
  `delete_project`; `get_projects` accepts a `ref` filter (prefix match via `sqlfilters`).
- FR-2.7 Contacts: `get_contacts`, `get_contact_by_id`, `create_contact`, `update_contact`,
  `delete_contact`
- FR-2.8 Tickets: `get_tickets`, `get_ticket_by_ref`, `create_ticket`, `add_ticket_message`,
  `update_ticket`

Acceptance: every tool returns structured JSON; errors are returned as structured error results, never as
unhandled exceptions.

### FR-3 — Server-side search (token efficiency)

- FR-3.1: `search_products_by_ref`, `search_products_by_label`, `resolve_product_ref`,
  `search_customers`, `search_projects`, `search_tickets` filter server-side via Dolibarr `sqlfilters` so
  the agent never paginates thousands of records.
- FR-3.2: SQL filter values are escaped (`_escape_sqlfilter`) to prevent injection through tool
  arguments; apostrophes and parentheses are mapped to the LIKE wildcard `_` because Dolibarr's
  sqlfilters parser rejects a parenthesis inside a criterion value (HTTP 400 on the whole filter).
- FR-3.3:
  `search_invoice_lines(query, match=contains|exact, invoice_type=customer|supplier|any, max_invoices)`
  scans the most recent invoices (up to `max_invoices` per type) and matches line descriptions
  case-insensitively (`exact` requires the full description). Results carry `invoice_ref` / `invoice_id`
  / `socid` to trace the purchase back.

### FR-4 — Documents

- FR-4.1: `get_documents` lists files attached to an object by ref or id, with an optional local
  `filename_contains` filter on file names.
- FR-4.2: `download_document` returns a file as an embedded MCP resource (10 MB limit) and extracts files
  embedded in a PDF (e.g. Factur-X `factur-x.xml`) as text.

### FR-5 — Transports

- FR-5.1: STDIO transport by default (`python -m dolibarr_mcp.dolibarr_mcp_server`).
- FR-5.2: Streamable HTTP transport when `MCP_TRANSPORT=http`, with OAuth2 (SmartAuth) auth by default,
  optional CORS (`MCP_CORS_ORIGINS`), and loopback-only default binding.
- FR-5.3: Docker Compose service publishes the HTTP listener on `127.0.0.1` only by default.
- FR-5.4: HTTP authentication defaults to OAuth2 access tokens issued by the SmartAuth module on the
  Dolibarr instance (`MCP_AUTH_MODE=oauth`): RS256 JWTs validated against the issuer JWKS (`OAUTH_ISSUER`
  derived from `DOLIBARR_URL`, `OAUTH_JWKS_URI`, optional `OAUTH_AUDIENCE` and `OAUTH_REQUIRED_SCOPES`
  checks); `/.well-known/oauth-protected-resource` (RFC 9728) is published with `MCP_PUBLIC_URL` (when
  set) as the resource identifier so clients behind a reverse proxy validate the origin correctly, and
  with `scopes_supported` advertised (default `openid`, plus the `OAUTH_REQUIRED_SCOPES` values).
- FR-5.5: `MCP_AUTH_MODE=token` keeps the legacy static bearer (`MCP_HTTP_TOKEN`), used automatically as
  fallback when no OAuth issuer can be derived but a token is set.
- FR-5.6: after OAuth validation, the server resolves the authenticated user's own `llx_user.api_key`
  (`GET /users/{id}` from the `usr:<id>` sub claim, bootstrap key, cached per user) and runs Dolibarr API
  calls with it via the `current_oauth_api_key` context var; `DOLIBARR_API_KEY` is then only the
  bootstrap key.
- FR-5.7: the per-user API key is preferably read from the `dolibarr_api_key` claim of the SmartAuth
  userinfo endpoint (access token sent as `Authorization: Bearer`, cached per token `sub`), so tool calls
  run with the OAuth-authenticated user's own key without any bootstrap call; this requires the
  `dolibarr_api` scope (recommended `OAUTH_REQUIRED_SCOPES=openid dolibarr_api`). The FR-5.6 bootstrap
  read remains the fallback.
- FR-5.8: fail closed — when the OAuth-authenticated user's own API key cannot be resolved, the HTTP
  request is rejected with 401/403 and MUST NOT be forwarded; the server never silently falls back to the
  configured `DOLIBARR_API_KEY` (usually an admin key). A server-key fallback is allowed only behind the
  explicit opt-in `OAUTH_ALLOW_SERVER_KEY_FALLBACK=true` (default `false`); `DOLIBARR_API_KEY` then
  serves solely as the bootstrap key for `GET /users/{id}`.
- FR-5.9: `OAUTH_AUDIENCE` is mandatory in OAuth mode — the HTTP listener refuses to start without it, so
  tokens issued for another OAuth client are never accepted.
- FR-5.10: auth modes are exclusive — `MCP_AUTH_MODE=oauth` together with `MCP_HTTP_TOKEN` fails at
  startup, `MCP_AUTH_MODE=token` without `MCP_HTTP_TOKEN` fails at startup, and there is no silent
  fallback in `Config.effective_auth_mode` in either direction. `docker-compose.yml` requires
  `OAUTH_AUDIENCE` in OAuth mode and keeps `MCP_HTTP_TOKEN` mandatory in token mode.
- FR-5.11: the per-user API key cache entries carry a TTL (`OAUTH_API_KEY_CACHE_TTL_SECONDS`, default
  300s) and are dropped on a 401/403 from Dolibarr so a rotated/revoked key is re-resolved on the next
  request; cached keys are held in memory only (nothing persisted, no at-rest encryption needed).

### FR-6 — Tool policy

- FR-6.1: `MCP_READ_ONLY=true` exposes only read tools (no create/update/delete/validate).
- FR-6.2: `dolibarr_raw_api` is disabled unless `MCP_ENABLE_RAW_API=true`.

### FR-7 — Accounting and back-office toolset (issue #37)

- FR-7.1 Error surfacing: every 4xx/5xx tool result carries the Dolibarr raw error body plus HTTP status,
  `correlation_id` and endpoint (sub-issue 5).
- FR-7.2 Dictionaries: `get_dictionary(name)` reads setup dictionaries, incl. `payment_types` and
  `event_types` (8).
- FR-7.3 Contacts: `update_contact` sends `socid` and `fk_soc` together; the phone null-read quirk is
  documented (12).
- FR-7.4 Third-party search: `search_thirdparties(query, kind=customer|supplier|any)` with apostrophe
  wildcard (13).
- FR-7.5 Supplier invoices: `get_supplier_invoices` (compact, single-condition filters, `ref_supplier`),
  `create_supplier_invoice` (`type=2` for credit note), `add_supplier_invoice_line` /
  `update_supplier_invoice_line` (description/pu_ht only), `validate_supplier_invoice`,
  `set_supplier_invoice_to_draft`, `set_supplier_invoice_paid`, `update_supplier_invoice`; adding a line
  to a validated invoice returns an explicit error (2).
- FR-7.6 Payments: `pay_supplier_invoice` (query-param contract, VIR code via dictionary,
  `closepaidinvoices` yes/no), `pay_invoice` guards supplier ids to `pay_supplier_invoice`,
  `get_invoice_payments(invoice_id, direction)` (1).
- FR-7.7 Social contributions: `get_social_contributions` (compact), `create_social_contribution` /
  `update_social_contribution` (`fk_type`/period server names), `add_social_contribution_payment`;
  version-aware skip when the instance lacks `/socialcontributions` (3).
- FR-7.8 Bank: `get_bank_accounts`, `get_bank_lines` (single-condition no-prefix filters, merged
  locally), `get_bank_line_links` (batch), `create_bank_line` (4).
- FR-7.9 Documents: `upload_document` / `delete_document` (JSON body, modulepart path conventions incl.
  supplier_invoice numeric prefix, tax, bank; a 404 delete counts as success); `get_documents` /
  `download_document` extended to supplier_invoice/tax/bank with explicit degradation when listing
  endpoints fail (6, 7).
- FR-7.10 Tasks/time: `create_task`, `add_task_time` / `update_task_time` / `delete_task_time`,
  `get_task_timespent`, `get_project_timespent` (timespent_line\_\* mapping, `total_duration`, fallback
  reads) (9).
- FR-7.11 Fichinter: `get_interventions` (optional `ref` prefix filter via `sqlfilters`),
  `get_intervention`, `create_intervention`, `add_intervention_line` (description/date/duration) (10).
- FR-7.12 Agenda: `create_agenda_event` (`type_code` via dictionary, e.g. AC_TEL), `get_agenda_event`;
  `contact_id` is not persisted upstream (11).

### FR-8 — Supplier recurring invoice templates

- FR-8.1: `get_supplier_invoice_templates` lists templates (llx_facture_fourn_rec), optionally per
  supplier (`supplier_id` → `sqlfilters (t.fk_soc:=:N)`), as compact rows (id, ref, title, ref_supplier,
  socid).
- FR-8.2: `get_supplier_invoice_template` returns one template with its lines (llx_facture_fourn_det_rec)
  as compact rows (id, description, pu_ht, qty, tva_tx).
- FR-8.3: `update_supplier_invoice_template` updates title (label alias) and `ref_supplier`;
  `update_supplier_invoice_template_line` updates a line's `pu_ht`/`qty` with read-merge-PUT (a PUT
  resets unsent fields).
- FR-8.4 Endpoint availability: stock Dolibarr (21.0.0, 24.0.4, upstream develop) exposes no REST route
  for these objects (only customer templates via `/invoices/templates`). The tools call the would-be
  `supplierinvoices/templates` route; when it is absent — HTTP 404/501, or 400 "invalid value specified
  for `id`" because the router falls through to `supplierinvoices/{id}` (verified on 21.0.0 and 24.0.4) —
  they return a structured error naming the missing endpoint and the UI path
  (`fourn/facture/card-rec.php`), and start working automatically once a release ships the endpoint. No
  DB access layer is added — the server stays a pure REST client. Integration tests skip on those
  statuses (same guard pattern as FR-7.7).

### FR-9 — Customer enrichment workflow (client feedback)

Driven by real client usage: every `dolibarr_raw_api` call in the enrichment session corresponded to a
missing typed tool. The evolution rule is: turn recurrent operations into typed tools, keep the raw API
as a documented fallback. Priorities 1/3/5 cover ~90% of the session's calls; 2/4 close the workflow
(dedup + marking); 6-10 are server quality of service.

- FR-9.1: `get_customers` gains optional server-side filters and projection: `idprof2_empty` (bool →
  `sqlfilters` matching NULL or empty `t.siret` — the DB column behind the idprof2 API property),
  `sort_by` (`id`|`name`|`client`) + `sort_order` (`asc`|`desc`) mapped to `sortfield`/`sortorder`, and
  `fields` (comma-separated list projected locally from an allowlist: `id`, `name`, `address`, `zip`,
  `town`, `client`, `idprof1`, `idprof2`, plus `email`, `phone`, `status`, `code_client`, `ref`). The
  existing `client` filter is unchanged. `town_contains` filters the town LOCALLY (case-insensitive
  substring) with internal auto-pagination (max 50 upstream pages, `page` ignored) — the only way to find
  literal '(', '%', quotes that SQL LIKE cannot match (a parenthesis in a sqlfilters value is a 400; '%'
  stays a wildcard).
- FR-9.2: `search_thirdparties` gains optional `siren` and `siret` exact-match filters sent as
  `sqlfilters` on the real DB columns `t.siren`/`t.siret` (NOT `t.idprof1`/`t.idprof2`, which are API
  property names only and raise 503 "Unknown column" on 21.0.0 and 24.0.4); values escaped with
  `_escape_sqlfilter`; at least one of `query`, `siren`, `siret` is required. Used for deduplication
  before any record creation.
- FR-9.3: `update_customer` keeps an explicit allowlist of correctable fields — `name`, `email`, `phone`,
  `address`, `zip`, `town`, `status`, `client`, `idprof1`-`idprof6` — enforced by
  `additionalProperties: false`; the description names the correctable CRM data fields so data errors
  (wrong postal code, misspelled name) can be fixed without the raw API.
- FR-9.4: status marking inside the record itself: `get_categories(type=thirdparty, query?)` lists tags
  (optional local label filter) and
  `set_thirdparty_category(customer_id, category_id, action=add|remove)` links/unlinks via
  `POST|DELETE /categories/{id}/objects/thirdparty/{customer_id}` (e.g. a "closed in Sirene" tag).
- FR-9.5: `batch_update_customers(items)` where each item is `{customer_id, ...allowlisted fields}`;
  returns one result entry per item (`{customer_id, ok, result|error}`), each successful update carrying
  the full updated third party so verification needs no second call. Registered as a write tool (`batch_`
  prefix added to the write-tool prefixes), hidden in `MCP_READ_ONLY`.
- FR-9.6: self-contained tool descriptions: required arguments, a minimal call example, value semantics
  (`client`: 0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect) and trigger vocabulary (SIREN, SIRET,
  prospect, idprof) — no parameter should require the raw API to be understood.
- FR-9.7: pagination contract served by `get_docs`: list tools expose `limit` and a 1-based `page`
  (translated to Dolibarr's 0-based page; offset = (page-1)\*limit, implicit); there is NO has_more flag
  — page until a page returns fewer rows than `limit` or a 404 empty result. Strict backward
  compatibility: the client caches the schema at connector registration, so all additions are optional
  parameters; no existing argument changes semantics; legacy arguments are converted, never rejected.
- FR-9.8: server-served knowledge: `get_docs` returns the Dolibarr version, the table of wrapped
  endpoints, pagination limits and known quirks (e.g. `update_customer` returns the full third party;
  `get_customer_by_id` is slower than `update_customer`); `feedback(message, tool?)` journals one JSON
  line per client difficulty (only the two declared fields are logged — never arbitrary payloads).
- FR-9.9: every `dolibarr_raw_api` call is logged with method + endpoint path only (identifiers, never
  `params`/`data` payloads); a recurrent raw endpoint is the signal for the next typed tool.
- FR-9.10: the raw API stays available as a documented fallback (uncovered modules, extrafields, one-off
  operations) with an optional `confirmation_reason` argument that is logged with the call; the goal is a
  zero usage rate in steady state, not its removal.
- FR-9.11: category/tag tools work on any third-party object type. `get_thirdparties_by_category(category_id)`
  lists every third party linked to a category (customers, prospects, suppliers, others): it GETs
  `categories/{id}` to resolve the category's object type (`1`/`'1'`/`'supplier'` → `supplier`,
  `2`/`'2'`/`'customer'` → `customer`, anything else → `ValueError` before the objects call) then GETs
  `categories/{id}/objects?type={resolved}`. `set_thirdparty_category` uses the same resolution and calls
  `POST|DELETE /categories/{id}/objects/{customer|supplier}/{thirdparty_id}` instead of the invalid literal
  `thirdparty` object type (stock Dolibarr 21/24/develop reject it). The `customer_id` argument name is
  preserved for backward compatibility but accepts any third-party ID; `action` is validated before any
  HTTP request. `get_categories(type='thirdparty')` (the default) is an alias: Dolibarr maps unknown type
  names to -1 and returns an empty list, so the client queries both the `customer` and `supplier` families
  (`GET categories?type=customer` + `?type=supplier`) and merges the rows capped at `limit`; explicit
  `type='customer'`/`'supplier'` (or any other explicit type) keeps the single-request behavior.

### FR-10 — Server-side validation for `upload_document`

The contract rules of `POST /documents/upload` move from agent skill knowledge into the server, so every
agent gets them from the served schema and the dispatcher.

- FR-10.1: `ref` and `subdir` are mutually exclusive — Dolibarr returns a silent HTTP 500 when both are
  sent (swagger `createDocumentsModel`: "subdir Only if $ref is not provided"). The dispatcher rejects
  the call with an explicit error naming the field to remove.
- FR-10.2: imposed `modulepart` mapping, validated in the dispatcher:
  - `modulepart=tax` (social charge sheet): `subdir` = charge rowid, never `ref`;
  - `modulepart=bank` (bank statement line): `subdir` = statement line id, never `ref`;
  - `modulepart=supplier_invoice`: `ref` = document reference, never `subdir`.
- FR-10.3: original Dolibarr error messages (message + HTTP code) are surfaced as-is in the tool error —
  never replaced by a generic "Validation failed".
- FR-10.4: amounts are in euros (float), never in cents — documented in tool descriptions.

### FR-11 — `get_docs` topics

- FR-11.1: `get_docs` gains an optional `topic` argument: `overview` (default) | `documents` |
  `recurring_templates` | `conventions` | `category_filters` (FR-15.8).
- FR-11.2: topic `documents` documents the `ref`/`subdir` exclusivity and the `modulepart` mapping
  (FR-10), plus the attachment naming convention.
- FR-11.3: topic `recurring_templates` documents that `llx_facture_fourn_rec` /
  `llx_facture_fourn_det_rec` are covered by no stock REST endpoint (verified against the swagger of
  released Dolibarr versions), that the FR-8 tools are the official MCP path, the semantics of the
  recurring revision (each generated draft copies the template amounts at generation time; update the
  template line before the monthly generation), and the UI verification link
  `fourn/facture/card-rec.php?id={id}`.
- FR-11.4: topic `conventions` documents business conventions: one social charge (account 4111) per levy
  with end-of-quarter due date, unpaid at creation; supplier invoice link
  `fourn/facture/card.php?facid={id}`.
- FR-11.5: content is served in English (project documentation convention); the `overview` topic lists
  the available topics.
- FR-11.6: strict backward compatibility — `topic` is optional, default `overview` returns the same
  payload as before plus the topic list.

### FR-12 — Unpaid-invoice overview, trigger vocabulary and field normalization

- FR-12.1: `list_unpaid_invoices` — one tool covering customer AND supplier invoices, with typed filters
  (no raw `sqlfilters` exposed): `direction` (`customer`|`supplier`|`both`, default `both`), `socid`,
  `date_from`/`date_to` (invoice date range, YYYY-MM-DD), `paid` (bool), `limit`/`page`. Output is a
  minimal per-invoice mapping: `id`, `ref`, `ref_supplier` (supplier only), `direction`, `socid`,
  `date`, `due_date`, `total_ttc`, `remain_to_pay`, `status`, `paid`. Trigger vocabulary in the
  description: "unpaid", "outstanding", "due date", "accounts receivable", "accounts payable".
- FR-12.2: English trigger vocabulary added to the descriptions of the back-office tools so the client
  selects the typed tool instead of falling back to `dolibarr_raw_api`: `get_supplier_invoices`
  ("unpaid supplier invoices", "accounts payable"), `get_invoice_payments` ("payments on an invoice",
  "payment history"), social contributions ("URSSAF", "CFE", "social charges", "levy"),
  `get_bank_lines` ("bank statement lines", "reconciliation"), `get_bank_line_links`
  ("match a bank line to its invoice or charge", "reconciliation"), `download_document`
  ("download an attachment", "supporting document").
- FR-12.3: field normalization — every compact summary maps `fk_soc` → `socid` with the fallback
  `get("socid", get("fk_soc"))` (the field name varies across Dolibarr responses); applied uniformly
  in `_summarize_invoice`, `_summarize_supplier_invoice` and all other summarize helpers.

### FR-13 — Rights diagnostic tool

- FR-13.1: `get_user_rights` — read-only tool for diagnosing Dolibarr 403 rights errors. Omits
  `user_id` to query `users/info` (the authenticated API user) or provides a numeric `user_id` to
  query `users/{id}`; both send `includepermissions=1` and return the Dolibarr response unchanged.

### FR-14 — API request throttling with a fair wait-queue

The Dolibarr instance accepts a limited number of simultaneous API connections; the MCP server must
never exceed a configurable share of them, and must share that share fairly between users and tools.

- FR-14.1: configurable cap `mcp_api_max_concurrent` (env `MCP_API_MAX_CONCURRENT`, default `50`,
  `0` disables throttling), defined like the other `Config` parameters (pydantic `Field`, env + `.env`).
- FR-14.2: every tool-call API request passes through a module-level wait-queue hooked at the
  `DolibarrClient._make_request` choke point (the client and its `aiohttp.ClientSession` are created
  per call, so throttle state must be shared at module level). At most `mcp_api_max_concurrent`
  requests are in flight; excess requests wait in the queue — none are rejected. A slot is held only
  during the HTTP attempt itself: released during retry backoff, on any error, and on cancellation
  (`try/finally`). This covers all client traffic including `dolibarr_raw_api` and the status-endpoint
  fallback GET.
- FR-14.3: per-user fairness with a CFS-style virtual runtime (`vruntime`) per authenticated user:
  each served request advances the user's `vruntime` by the request cost, and the scheduler grants the
  waiter with the lowest effective key. The user key is the OAuth `sub` claim
  (`current_oauth_cache_key`, e.g. `usr:<id>`); in token/STDIO mode there is no identity, so all
  requests share a single `anonymous` bucket. A user first seen starts at the current minimum
  `vruntime`.
- FR-14.4: per-tool dynamic cost weight — the request cost is `base_cost × tool_weight`, where
  `tool_weight` grows with the tool's recent share of queue arrivals (exponential moving average).
  The more frequent a tool, the more its requests are stalled; the mechanism is self-balancing because
  a stalled tool's share decays.
- FR-14.5: aging — the effective key is `vruntime − aging_rate × waited_seconds`, so the longer a
  request waits, the higher its priority; wait time is bounded and no request starves. Ties break
  FIFO by enqueue time.
- FR-14.6: scope — the direct `aiohttp` calls in `oauth.py` (JWKS fetch, userinfo, per-user API-key
  resolution) are authentication infrastructure, cached and low-volume, and do not pass through the
  queue.

### FR-15 — Native category filters and bounded pagination on category-to-object read paths

Additive only: no existing argument is removed or renamed. The MCP argument `category_id` maps to the
upstream `category` request parameter on list endpoints that natively support it, and the same argument
is applied to search variants that use the same endpoint.

- FR-15.1: native category filters — new `get_members(limit=100, page=1, category_id=None)` (`GET
  /members`); `get_customers` gains `category_id` and optional `mode` (`GET /thirdparties`); new
  `get_suppliers(limit=100, page=1, category_id=None)` (`GET /thirdparties` with `mode=4` fixed);
  `get_products` gains `page` and `category_id` (`GET /products`); `get_contacts` gains `page`,
  `category_id` and `thirdparty_ids` (`GET /contacts`); `get_projects` gains `category_id` (`GET
  /projects`). `get_tickets` gets NO native `category_id` (the endpoint has no category argument).
- FR-15.2: `mode` semantics on thirdparty lists — `mode=1` current customers, `mode=4` current
  suppliers, `mode=0` pure category membership matching either thirdparty category table.
  `get_customers` defaults `mode` to `0` so existing calls keep their meaning; `get_suppliers` fixes
  `mode=4`. Tool descriptions document the difference between category membership and current
  customer/supplier status.
- FR-15.3: `get_thirdparties_by_category` is refactored to `GET /thirdparties` with `category`,
  `mode`, `limit` and `page` — it keeps its name and `category_id` argument but returns ONE page
  instead of all rows, and the per-ID fetch loop over `categories/{id}/objects` is removed. The
  "list all third parties" wording is removed from the category tool descriptions. BREAKING: callers
  that relied on receiving every row must now page.
- FR-15.4: validation `1 <= limit <= 200` and `page >= 1` on every new or changed category-aware list
  path; one-based MCP pages are translated with `_apply_page()`; `_get_list()` is used where an empty
  404 response must become `[]`. BREAKING: `limit=0` is now rejected on these paths.
- FR-15.5: existence checks prefer the related list tool with `category_id`, `limit=1`, `page=1`. No
  generic full-object retrieval tool is added. The only generic wrapper around
  `GET /categories/{id}/objects` is the existence-only `category_has_objects(category_id, type)`,
  which uses `onlyids=1` and returns a boolean; its description warns that Dolibarr still transfers
  every matching ID (the upstream method exposes no limit or offset).
- FR-15.6: contacts `parent_category_id` is NOT implemented — contact categories use
  `categorie_contact` and do not inherit parent thirdparty categories, so a correct filter needs a
  two-step resolve-then-query that cannot preserve global limit/page semantics with explicit caps
  without silent truncation. The two-step recipe and its limits are documented in `get_docs` instead.
- FR-15.7: ticket `category_id` is NOT implemented — the ticket list has no category join and the
  filter parser forbids parentheses/subqueries in criterion values; a two-step ID-list filter would
  leave the first ID read unbounded and hit URL length limits. `get_docs` documents the limitation
  and the need for custom SQL or a custom endpoint.
- FR-15.8: new `get_docs` topic `category_filters` — routing table, existence-check guidance,
  pagination rules, contact and ticket limitations; states that further typed filters may use
  `sqlfilters` only on endpoints that support them, that raw SQL stays out of the public tool API,
  and that new conditions combine with existing status/search conditions.
- FR-15.9: one shared escaping helper is used for every new `sqlfilters` value (the existing client
  `_escape_like_value` and server `_escape_sqlfilter` are LIKE wildcard substitution, not literal
  escaping — `%` and `_` remain wildcards; descriptions must not claim literal preservation).
  Numeric IDs are cast to `int`. Tests cover straight and typographic apostrophes, parentheses, `%`,
  `_` and numeric IDs.
- FR-15.10: tool schemas, handlers, client methods, `docs/api-reference.md`, `README.md` and
  `CHANGELOG.md` are updated; each changed tool description states required arguments, defaults, a
  minimal example and category-related trigger words, and carries the response hint to page until a
  short page or `[]`. Long guidance lives in `get_docs`.

### FR-16 — Fix thirdparty category filtering (upstream mode-0 + category join is broken)

Verified root cause (Dolibarr `api_thirdparties.class.php::index()`, identical on 21.0.0/24.0.4/24.0.5):
sending `mode=0` (or omitting `mode`) together with `category` to `GET /thirdparties` cross-joins BOTH
`llx_categorie_societe` and `llx_categorie_fournisseur` — an empty supplier category table yields 0 rows
(HTTP 404), a non-empty one multiplies rows (inflated totals, duplicate IDs). FR-15's default mode=0 hit
this bug, and `_get_list`'s 404→`[]` mapping silently converted it into "empty category".

- FR-16.1: `mode=0` + `category_id` is NEVER sent upstream. It is resolved client-side in
  `dolibarr_client.py` (shared private helper `_get_thirdparties_category_union`) as an exact membership
  union: member IDs are read with RAW GETs (404 propagates — an unknown category is an error, never `[]`)
  to `categories/{id}/objects?type=customer&onlyids=1` and `type=supplier&onlyids=1`, unioned, deduped and
  sorted by rowid; the 1-based MCP `page` slices that ID list and the page rows are fetched with ONE
  rowid-chain `GET /thirdparties` call (`sqlfilters` = `((t.rowid:=:i) OR ...)`, `limit=len(page_ids)`,
  `page=0`, `sortfield=t.rowid`, `sortorder=ASC`), then reordered locally. WARNING: the two ID reads
  transfer every matching ID unbounded (upstream exposes no limit/offset).
- FR-16.2: local filters apply BEFORE slicing on the union path: `client` (exact match on row `client`),
  `town_contains` (case-insensitive substring on `town`) and `ids` (ID-set intersect, no fetch); the first
  two, `sort_by=name|client` and any `extra_sqlfilters` (search variants, `idprof2_empty`) slim-fetch ALL
  member rows in chunks of ≤200 IDs
  (`properties=id,name,client,town`), sort locally (stable, tie-break by id; `desc` reverses), slice, then
  page-fetch full rows. `fields` projects locally after the page fetch. `town_contains` +
  `include_total` is refused (`ValueError`: total unknown without a full scan).
- FR-16.3: modes 1..4 + `category_id` stay native passthrough (`category`+`mode`+`limit`, page via
  `_apply_page`); on an EMPTY result (404) with `category_id` set, a raw `GET /categories/{id}`
  disambiguates an unknown category (clear error) from a legitimately empty one (`[]`). Mode without
  `category_id` passes through natively for all modes 0..4 (no category join upstream).
- FR-16.4: `mode` is validated as an int in 0..4 (else `ValueError`); the server schema enum becomes
  `[0,1,2,3,4]` on `get_customers`/`get_thirdparties_by_category`. Semantics: 0 = exact membership in
  either category table (client-side union), 1 = current customers, 2 = prospects, 3 = neither (customer
  category table), 4 = current suppliers (supplier category table); membership ≠ current status.
- FR-16.5: `search_customers`/`search_thirdparties` gain an optional `mode` (0..4, default 0):
  `category_id` + mode 1..4 → native; `category_id` + mode=0 → the union path with the user `sqlfilters`
  ANDed into every upstream row fetch; without `category_id` the mode passes through natively.
- FR-16.6: `include_total` (default false) on `get_customers`, `get_thirdparties_by_category` and
  `get_suppliers` returns `{"total", "page", "limit", "items"}` instead of a bare list (native paths add
  `pagination_data=1` and unwrap the upstream `{"data", "pagination"}` response; the union path counts
  candidate IDs after local filters).
- FR-16.7: unchanged: `get_members`/`get_products`/`get_contacts`/`get_projects` category handling,
  `category_has_objects`, `set_thirdparty_category`, the throttle, `_apply_page`,
  `_validate_list_window`. Tool descriptions/schemas, the `get_docs` topic `category_filters` (mode
  table, bug explanation, union note), `docs/api-reference.md`, `README.md`, `CHANGELOG.md` and this
  section are updated; version bumped to `20261224.1`.

### FR-17 — Extrafield tools (definitions + values)

Dolibarr exposes extrafield **definitions** under `/setup/extrafields` (admin-only upstream) and
extrafield **values** on objects via `array_options` (`options_`-prefixed keys) in object GET
responses and POST/PUT payloads. FR-17 wraps both.

Definitions (upstream: `htdocs/api/class/api_setup.class.php`; POST/PUT/DELETE added in Dolibarr
20.0.0, GET list earlier — all present in the CI-pinned 21.0.0 and 24.0.4):

- FR-17.1: `get_extrafields(elementtype?, sqlfilters?)` → `GET /setup/extrafields`. Optional
  `elementtype` filter and raw `sqlfilters` passthrough (same trust level as `extra_sqlfilters`
  elsewhere; do NOT run the whole filter string through `escape_sqlfilter_value`).
  The upstream nested map `{elementtype: {name: {...}}}` is flattened client-side into a list of
  records, each carrying `elementtype` + `name` + the definition fields; an empty upstream `[]` yields
  `[]`.
- FR-17.2: `get_extrafield(elementtype, attrname)` → `GET /setup/extrafields/{elementtype}/{attrname}`;
  the nested single-record map is flattened to one record; upstream 404 propagates as a structured
  error.
- FR-17.3: `create_extrafield(elementtype, attrname, label, type, ...)` →
  `POST /setup/extrafields/{elementtype}/{attrname}`. `label` and `type` are required by the tool
  schema (upstream enforces only `label`, 400 if absent; 409 on duplicate). Optional body fields:
  `size`, `pos`, `unique`, `required`, `default`, `param`, `alwayseditable`, `perms`, `list`, `help`,
  `computed`, `totalizable`, `printable`, `langfile`. Returns the new definition id.
- FR-17.4: `update_extrafield(elementtype, attrname, ...)` → `PUT /setup/extrafields/{elementtype}/{attrname}`.
  Upstream quirk: PUT requires `label` in the body and reads ~16 keys directly (`$request_data['type']`
  etc.), so a partial PUT would null out unmentioned fields. The client therefore GETs the current
  definition first (404 → structured error), merges the provided fields over it (GET key `langs` maps
  to PUT key `langfile`) and PUTs the full merged record.
- FR-17.5: `delete_extrafield(elementtype, attrname)` →
  `DELETE /setup/extrafields/{elementtype}/{attrname}`; upstream 404 propagates.
- FR-17.6: elementtype aliases are normalized client-side in ALL definition tools:
  `thirdparty`→`societe`, `contact`→`socpeople` (upstream maps these only on the GET endpoints, not
  on POST/PUT/DELETE). Any other elementtype (e.g. `product`, `facture`, `projet`) is passed through
  unchanged.
- FR-17.7: all five definition endpoints are admin-only upstream (GET list also allows logins listed
  in the `API_LOGINS_ALLOWED_FOR_GET_EXTRAFIELDS` constant). The tools surface the upstream 403
  through the standard structured error and document the admin requirement in the tool descriptions
  and `docs/api-reference.md`; no preflight check.

Values on objects (upstream: object API classes; partial-`array_options` PUT is safe since the
PR #29237 fix, backported to 18.0.7/20.0.4 — destructive on 17.0–18.0.6/20.0.0–20.0.3, so the tools
require Dolibarr >= 20.0.4, satisfied by the supported >= 21):

- FR-17.8: `get_object_extrafields(object_type, object_id)` → `GET {route}/{id}` for a curated
  `object_type` enum, extracts `array_options` and strips the `options_` prefix, returning
  `{attrname: value}`. Enum mapping (route ← object_type): `thirdparty`→`thirdparties`,
  `contact`→`contacts`, `product`→`products`, `project`→`projects`, `invoice`→`invoices`,
  `order`→`orders`, `proposal`→`proposals`, `member`→`members`, `ticket`→`tickets`,
  `supplier_invoice`→`supplierinvoices`, `supplier_order`→`supplierorders`, `contract`→`contracts`,
  `shipment`→`shipments`, `intervention`→`interventions`.
- FR-17.9: `set_object_extrafields(object_type, object_id, values)` → `PUT {route}/{id}` with body
  `{"array_options": {"options_<attrname>": value, ...}}` (keys prefixed with `options_` unless
  already prefixed; canonical form, matches upstream GET output and upstream phpunit tests).
  Partial updates are safe: upstream fetches the object first and applies only provided keys
  (unmentioned extrafields survive). `values` keys are validated against `^[a-zA-Z0-9_]+$`
  client-side. `intervention` is refused with a clear error (upstream PUT exists only since
  Dolibarr 22.0.0); all other enum types are accepted. Upstream caveats surfaced as structured
  errors: ticket PUT 409 on closed/canceled tickets, invoice/supplier-invoice protected fields.
- FR-17.10: write gating: `create_extrafield`/`update_extrafield`/`delete_extrafield`/
  `set_object_extrafields` carry write prefixes and are hidden/refused under `MCP_READ_ONLY=true`;
  the read tools stay available. No version-based endpoint gating (all endpoints exist in the
  minimum supported Dolibarr 21).
- FR-17.11: tests in `tests/test_extrafields.py` mock the HTTP layer (client-level `AsyncMock` on
  `request`, dispatch-level patched `DolibarrClient`): alias normalization, list flattening,
  update merge-over-current (incl. `langs`→`langfile`), 404 propagation, `options_` prefixing and
  stripping, key validation, intervention refusal, read-only gating, dispatch wiring.
  `docs/api-reference.md` (coverage row + section), `README.md`, `CHANGELOG.md` (`[Unreleased]`)
  and this section are updated; version bumped to `20261225.1`.

## Data model

The server is stateless; it holds only:

- `Config` (pydantic-settings): `DOLIBARR_URL`, `DOLIBARR_API_KEY`, transport/security/logging options
  loaded from environment and `.env`.
- An `aiohttp.ClientSession` per run, authenticated with the `DOLAPIKEY` header.
- MCP tool registry: a static dict of tool name → handler, filtered by policy at list time.
- A module-level API throttle (FR-14): shared wait-queue state — in-flight count, per-user
  `vruntime`, per-tool usage EMAs — held outside the per-call client instances.

All business data lives in the Dolibarr instance; the server never persists it.

## Non-functional requirements

- NFR-1 Security: some authentication mandatory for non-loopback HTTP (OAuth2/SmartAuth by default,
  legacy bearer token optional); `DOLAPIKEY` never logged; raw API tool off by default; read-only mode
  available. In OAuth mode the effective rights of a request are exactly those of the OAuth-authenticated
  user (or an explicit, opted-in server-key fallback) — never more (FR-5.8).
- NFR-2 Reliability: HTTP client retries with backoff (`max_retries`, `retry_backoff_seconds`).
- NFR-3 Observability: logs to stderr (STDIO) with configurable `LOG_LEVEL`; structured error results
  include correlation ids.
- NFR-4 Testability: unit tests mock the HTTP layer; `integration`-marked tests hit a real instance and
  are skipped without credentials.
- NFR-5 Packaging: `pip install -e .` with a `dolibarr-mcp` console entry point; Docker image via
  `docker/Dockerfile`.

## Acceptance criteria summary

- `pytest` passes (unit suite) without a live Dolibarr instance.
- `pytest -m integration` passes against a real instance when credentials are provided.
- STDIO server starts and answers `tools/list` with the policy-filtered tool set.
- HTTP server refuses non-loopback bind without authentication (OAuth2 issuer or `MCP_HTTP_TOKEN`).
- Pre-commit hooks (`.pre-commit-config.yaml`) pass on all files.
- Throttle unit tests (FR-14) cover: the concurrency cap is never exceeded, per-user fairness,
  per-tool dynamic weighting, aging (bounded wait), slot release on error/cancellation, and the
  disabled mode (`mcp_api_max_concurrent=0`).

## Out of scope

- Modifying or proxying the Dolibarr core; this is a client only.
- Row-level permissions beyond what the Dolibarr API key grants.
- A web UI of its own; MCP hosts provide the interface.
- Support for Dolibarr versions older than the REST API surface used here.
