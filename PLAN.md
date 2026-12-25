# Dolibarr MCP Server — Plan

## Phase 0 — Environment and scaffolding (done)

Dev environment, packaging and CI baseline. Exists so nothing else lands on sand.

- Python `src/` layout with `pyproject.toml`, console entry point `dolibarr-mcp`.
- `.env.example`, `docker/Dockerfile`, `docker-compose.yml`.
- Pre-commit hooks + GitHub Actions workflow (`.pre-commit-config.yaml`,
  `.github/workflows/pre-commit.yml`).
- Unit test suite under `tests/` with `pytest`, integration tests marked and skipped by default.

Acceptance: `pip install -e .` works; `pytest` green; pre-commit CI green. FR-5, NFR-5.

## Phase 1 — Core client and STDIO server (done)

Async Dolibarr REST client + MCP STDIO server with the base tool set.

- `dolibarr_client.py` (aiohttp wrapper, auth, retries, pagination).
- `dolibarr_mcp_server.py` (MCP tool registry, STDIO transport, `get_status`, `test_connection`).
- `config.py` (pydantic-settings, env + `.env`).

Acceptance: STDIO server answers `tools/list`; `test_connection` validates credentials. FR-1, FR-5.1.

## Phase 2 — CRUD tool groups (done)

Full CRUD across users, customers, products, invoices, orders, projects, contacts.

Done — see SPECIFICATION FR-2.1–FR-2.7. Invoices additionally support draft creation and line management
(`add_invoice_line`, `update_invoice_line`, `delete_invoice_line`).

## Phase 3 — Search and token efficiency (done)

Server-side filtering tools so agents avoid loading full tables.

Done — `search_products_by_ref`, `search_products_by_label`, `resolve_product_ref`, `search_customers`,
`search_projects`, SQL-filter escaping. FR-3.

## Phase 4 — Documents and tickets (done)

- `get_documents` / `download_document` with PDF embedded-file extraction (Factur-X). FR-4.
- Ticket tools: `get_tickets`, `get_ticket_by_ref`, `search_tickets`, `create_ticket`,
  `add_ticket_message`, `update_ticket`. FR-2.8.

## Phase 5 — HTTP transport and security hardening (done)

- Streamable HTTP transport, bearer-token auth, loopback-only default bind, optional CORS.
- `MCP_READ_ONLY` and `MCP_ENABLE_RAW_API` policy filters. FR-5.2, FR-5.3, FR-6, NFR-1.

## Phase 6 — Supplier recurring invoice templates (done)

- `get_supplier_invoice_templates` / `get_supplier_invoice_template` / `update_supplier_invoice_template`
  / `update_supplier_invoice_template_line` against the would-be `supplierinvoices/templates` REST route,
  with an actionable structured error on instances without the endpoint (stock Dolibarr ships none;
  UI-only via `fourn/facture/card-rec.php`). FR-8. Use case: annual rent revision (ILAT, 1 December).

## Phase 7 — OAuth2 authentication via SmartAuth (done)

- `MCP_AUTH_MODE=oauth` (default): the HTTP listener validates SmartAuth (Dolibarr module
  dolismartmaker/smartauth) RS256 access tokens against the issuer JWKS;
  `/.well-known/oauth-protected-resource` metadata published; legacy `MCP_AUTH_MODE=token` +
  `MCP_HTTP_TOKEN` kept as fallback; after OAuth validation the authenticated user's own
  `llx_user.api_key` is resolved and used for API calls (FR-5.6). FR-5.4, FR-5.5, NFR-1.

## Phase 8 — Customer enrichment workflow (FR-9, in progress)

Client-feedback driven: turn recurrent raw-API operations into typed tools.

- `get_customers` server-side filters + field projection (FR-9.1); `update_customer` documented allowlist
  (FR-9.3); `batch_update_customers` with per-item results (FR-9.5).
- `search_thirdparties` by SIREN/SIRET (FR-9.2); category tagging `get_categories` /
  `set_thirdparty_category` (FR-9.4).
- Self-contained descriptions (FR-9.6), strict backward compatibility (FR-9.7), `get_docs` + `feedback`
  (FR-9.8), raw-API call logging + `confirmation_reason` (FR-9.9/9.10).
- FR-9.11: `get_thirdparties_by_category` lists any third party linked to a category/tag;
  `set_thirdparty_category` resolves the category's object type (`customer`/`supplier`) instead of the
  invalid literal `thirdparty` object type rejected by stock Dolibarr 21/24/develop.

## Phase 9 — OAuth hardening for the upstream PR review (done)

Landed on `feat/supplier-recurring-invoice-templates` (PR #31): red tests `b113775`, fixes `15aa1f8`.
Implements FR-5.8–FR-5.11: fail closed on unresolvable per-user key (server-key fallback only behind
`OAUTH_ALLOW_SERVER_KEY_FALLBACK=true`), mandatory `OAUTH_AUDIENCE` in OAuth mode, mutually exclusive
auth modes with no silent switch (`MCP_AUTH_MODE` + `MCP_HTTP_TOKEN` both set → startup error), per-user
API key cache TTL (`OAUTH_API_KEY_CACHE_TTL_SECONDS`) with drop on Dolibarr 401/403. Tests first (red),
then fix, then green; reviewer's RS256 scenarios re-verified; pre-commit + unit suite green.

## Later / on demand

- Additional Dolibarr resources not yet wrapped (e.g. proposals, bank accounts, stock).
- Caching layer.
- Multi-instance support (several Dolibarr backends behind one server).

These are deliberately not in the current phases; promote them by updating SPECIFICATION.md first, in the
same commit as the code.

## Phase 10 — Server-side upload validation and get_docs topics (FR-10, FR-11)

- Dispatcher validation for `upload_document`: `ref`/`subdir` exclusivity (FR-10.1), imposed `modulepart`
  mapping tax/bank/supplier_invoice (FR-10.2), original Dolibarr errors surfaced as-is (FR-10.3).
- `get_docs(topic?)` with topics `overview` (default, backward compatible), `documents`,
  `recurring_templates`, `conventions` — English content (FR-11).
- Selftests: dispatch of each refusal case (ref+subdir together, wrong modulepart mapping, unknown topic
  falls back to overview). FR-10, FR-11.

## Phase 11 — Unpaid-invoice overview, trigger vocabulary, field normalization (FR-12)

- `list_unpaid_invoices`: one tool for customer + supplier unpaid invoices, typed filters (direction,
  socid, date_from/date_to, paid), minimal output (FR-12.1). No raw sqlfilters exposed.
- English trigger vocabulary in back-office tool descriptions (FR-12.2): unpaid/outstanding/due date,
  URSSAF/CFE/social charges, bank statement/reconciliation, supporting document.
- `fk_soc` → `socid` fallback normalization in all summarize helpers (FR-12.3).
- Selftests: list_unpaid_invoices dispatch + filters, vocabulary present in descriptions, socid
  fallback when only fk_soc is present. FR-12.

## Phase 12 — Rights diagnostic tool (FR-13, done)

- `get_user_rights`: read-only tool for diagnosing Dolibarr 403 rights errors. Omits `user_id` to
  query `users/info` (authenticated API user) or provides a numeric `user_id` to query `users/{id}`;
  both send `includepermissions=1` and return the Dolibarr response unchanged (FR-13.1).
- Selftests: client endpoint choice + exact params, dispatch with omitted/explicit user_id, schema
  (user_id optional, additionalProperties=false), read-only policy availability. FR-13.
- Done FR-13.1: client, tool registration, dispatch, documentation and tests delivered.

## Phase 13 — API request throttling with a fair wait-queue (FR-14, done)

The Dolibarr instance accepts a limited number of simultaneous API connections; cap the MCP server's
share and share it fairly.

- `mcp_api_max_concurrent` config (env `MCP_API_MAX_CONCURRENT`, default `50`, `0` disables) (FR-14.1).
- Module-level wait-queue hooked at the `DolibarrClient._make_request` choke point; slot held only
  during the HTTP attempt (FR-14.2).
- Fairness: CFS-style per-user `vruntime` keyed on the OAuth `sub` claim (single `anonymous` bucket in
  token/STDIO mode) (FR-14.3); per-tool dynamic cost weight from recent usage share, frequent tools
  stalled more, self-balancing (FR-14.4); aging so wait time is bounded and nothing starves (FR-14.5).
- `oauth.py` direct calls (JWKS, userinfo, key resolution) out of scope (FR-14.6).
- Selftests in `tests/test_throttling.py`: cap never exceeded, per-user fairness, tool weighting,
  aging, slot release on error/cancellation, disabled mode. FR-14.
- Done FR-14: `src/dolibarr_mcp/throttle.py` (module-level singleton, per-waiter `asyncio.Event`,
  injectable clock), config field + validator, client hook with slot held only per HTTP attempt,
  `current_tool_name` set in `handle_call_tool`, 12 tests, docs + CHANGELOG, version `20261223.2`.

## Phase 14 — Native category filters and bounded pagination (FR-15, done)

Stacked on `feat/api-throttling` (branch `feat/category-filters`). Additive only.

- Native `category_id` (upstream `category`) on members (new `get_members`), thirdparties
  (`get_customers` + `mode`, new `get_suppliers` with `mode=4`), products, contacts (+ `page`,
  `thirdparty_ids`), projects; same argument on search variants using those endpoints (FR-15.1/15.2).
- `get_thirdparties_by_category` refactored to `/thirdparties` with `category`/`mode`/`limit`/`page`,
  one page, no per-ID fetch loop (FR-15.3, breaking).
- Validation `1 <= limit <= 200`, `page >= 1` on new/changed category-aware list paths;
  `_apply_page()` translation; `_get_list()` for empty 404 (FR-15.4, breaking: `limit=0` rejected).
- Existence-only `category_has_objects(category_id, type)` (`onlyids=1`, boolean, transfer warning);
  existence checks prefer list tools with `limit=1` (FR-15.5).
- Contacts `parent_category_id` and ticket `category_id` deliberately NOT implemented; recipes and
  limits documented in the new `get_docs` topic `category_filters` (FR-15.6/15.7/15.8).
- One shared escaping helper for new `sqlfilters` values, honest LIKE-substitution wording, `int`
  casts for numeric IDs (FR-15.9); schemas, descriptions (required args, defaults, example, trigger
  words, page-until-short-page hint), `docs/api-reference.md`, `README.md`, `CHANGELOG.md`
  (FR-15.10). Version `20261223.3`.
- Done FR-15: shared `escape_sqlfilter_value()` + `_validate_list_window()` in the client; new
  `get_members`/`get_suppliers`/`category_has_objects` (type allowlist per upstream
  `MAP_OBJ_CLASS`, no `thirdparty`); `category_id`/`mode` on `get_customers` (mode always sent,
  upstream `empty(0)` = absent), `page`/`category_id` on `get_products`, `page`/`category_id`/
  `thirdparty_ids` on `get_contacts`, `category_id` on `get_projects` + search variants;
  `get_thirdparties_by_category` refactored to one native page; `category_filters` get_docs topic
  in English in all 4 places; ~90 unit tests + 4 integration tests; codespell ignore `+categorie`.

## Phase 15 — Extrafield tools (FR-17, in progress)

Stacked on `feat/category-filters` (branch `feat/extrafield-tools`). Additive only.

- Definitions CRUD over `/setup/extrafields` (admin-only upstream, surfaced + documented):
  `get_extrafields` (flattened list), `get_extrafield`, `create_extrafield`, `update_extrafield`
  (client-side GET-merge-PUT full record: upstream PUT requires `label` and nulls unmentioned keys),
  `delete_extrafield`; `thirdparty`→`societe` / `contact`→`socpeople` normalized client-side
  everywhere (FR-17.1–FR-17.7).
- Values on objects via `array_options`: `get_object_extrafields` (strip `options_` prefix) and
  `set_object_extrafields` (prefix + partial PUT, safe since PR #29237 / Dolibarr >= 20.0.4) over a
  curated 14-type enum; `intervention` refused on set (PUT `@since 22.0.0`) (FR-17.8/FR-17.9).
- Write-prefix gating under `MCP_READ_ONLY`; no version gating (all endpoints exist in Dolibarr 21)
  (FR-17.10). Tests `tests/test_extrafields.py`, docs, CHANGELOG, version `20261225.1` (FR-17.11).
