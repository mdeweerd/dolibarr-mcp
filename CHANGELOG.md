# Changelog

All notable changes to the Dolibarr MCP Server are documented here. The project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) and adopts the
[Keep a Changelog](https://keepachangelog.com/en/1.0.0/) format.

## [Unreleased]

### Changed

- FIX (FR-16): the upstream Dolibarr `mode=0` + `category` join on `GET /thirdparties` is broken on
  21.0.0/24.0.4/24.0.5 (it cross-joins BOTH thirdparty category tables: an empty supplier table 404s, a
  non-empty one multiplies rows). `mode=0` + `category_id` is therefore no longer sent upstream (R1): it
  is resolved CLIENT-SIDE as an exact membership union — member IDs are read with raw GETs to
  `categories/{id}/objects?type=customer&onlyids=1` and `type=supplier&onlyids=1` (an unknown category
  404 propagates as an error; an existing empty category answers `[]`), unioned, deduped, sorted by
  rowid, sliced by the 1-based `page`, and the page rows are fetched with ONE rowid-chain
  `GET /thirdparties` call. WARNING: the two ID reads transfer every matching ID unbounded (upstream
  exposes no limit/offset). This fixes `get_thirdparties_by_category({category_id})` wrongly returning
  `[]` on instances with no supplier categories. Modes 1..4 + `category_id` stay native passthrough; on
  an empty native result with `category_id` set, a raw `GET /categories/{id}` disambiguates an unknown
  category (clear error) from a legitimately empty one (`[]`).
- (FR-16) the `mode` enum extends to `[0,1,2,3,4]` on `get_customers`/`get_thirdparties_by_category`
  (validated client-side: int in 0..4 else `ValueError`): 0 = exact membership in either category table
  (client-side union), 1 = current customers, 2 = prospects, 3 = neither (customer category table), 4 =
  current suppliers (supplier category table). `search_customers`/`search_thirdparties` gain an optional
  `mode` (default 0): with `category_id` + mode 1..4 the native `category`+`mode` filter is used; with
  mode=0 the union path is used with the search `sqlfilters` ANDed into every upstream row fetch (the
  page slice is taken from the filtered rows, so matches beyond the first `limit` member IDs are not
  missed); without `category_id` the mode passes through natively.
- (FR-16) new `include_total` (default false) on `get_customers`, `get_thirdparties_by_category` and
  `get_suppliers`: returns `{"total", "page", "limit", "items"}` instead of a bare list (native paths
  unwrap the upstream `pagination_data` block; the union path counts candidate IDs after local filters).
  `include_total` cannot be combined with `town_contains` (`ValueError`: total unknown without a full
  scan).
- BREAKING (FR-15.3): `get_thirdparties_by_category` is refactored to `GET /thirdparties` with the native
  `category`/`mode`/`limit`/`page` parameters and returns ONE page instead of all rows — callers that
  relied on receiving every row must now page until a short page or `[]`. The per-ID fetch loop over
  `categories/{id}/objects` (and the `onlyids=1` workaround it carried) is removed; the tool keeps its
  name and `category_id` argument and gains optional `limit` (default 100), `page` (default 1) and `mode`
  (default 0; see the FR-16 entry above — mode=0 is now a client-side union, modes 1..4 native).
- BREAKING (FR-15.4): `limit=0` is now rejected on every new or changed category-aware list path
  (`get_members`, `get_suppliers`, `get_customers`, `get_products`, `get_contacts`, `get_projects`,
  `get_thirdparties_by_category` and the search variants `search_customers`, `search_thirdparties`,
  `search_products_by_ref`, `search_products_by_label`, `search_projects`) — validation enforces
  `1 <= limit <= 200` and `page >= 1` with a clear `ValueError`. Upstream reads `limit=0` as "no LIMIT
  clause", so it was an unbounded read.
- (FR-15.9) one shared escaping helper for `sqlfilters` values now lives in `dolibarr_client`
  (`escape_sqlfilter_value`) and the server imports it — single implementation, unchanged behavior:
  apostrophes (straight/typographic) and parentheses become the LIKE wildcard `_`; `%` and `_` remain
  wildcards (no literal preservation is claimed).
- BREAKING: `dolibarr_raw_api` is no longer exposed by default. Clients that relied on the raw
  passthrough tool must now set `MCP_ENABLE_RAW_API=true` to list and call it (it is also hidden in
  `MCP_READ_ONLY` mode).

### Added

- (FR-17): extrafield tools — definitions CRUD over `/setup/extrafields` (`get_extrafields` with
  client-side flattening of the upstream nested map into records carrying `elementtype` + `name`,
  optional `elementtype` filter and raw `sqlfilters` passthrough; `get_extrafield`; `create_extrafield`;
  `update_extrafield` with a client-side GET-merge-PUT full record because upstream PUT requires `label`
  and NULLs unmentioned keys — GET key `langs` maps to PUT key `langfile`; `delete_extrafield`) and
  values on objects via `array_options` (`get_object_extrafields` strips one leading `options_` prefix;
  `set_object_extrafields` prefixes keys, validates them against `^[a-zA-Z0-9_]+$`, PUTs a partial
  `array_options` body — safe since PR #29237 / Dolibarr >= 20.0.4 — and re-reads the object). All five
  definition endpoints are ADMIN-only upstream (surfaced as structured 403 errors and documented; no
  preflight check); the `thirdparty`→`societe` / `contact`→`socpeople` aliases are normalized client-side
  everywhere (upstream maps them only on GET). Values tools use a curated 14-type `object_type` enum;
  `intervention` is refused on set (upstream PUT exists only since Dolibarr 22.0.0). Write-prefix gating
  under `MCP_READ_ONLY` (4 write tools hidden/refused, 3 read tools stay); no version-based endpoint
  gating (all endpoints exist in Dolibarr 21). Tests in `tests/test_extrafields.py`;
  docs/api-reference.md + README.md updated; version `20261225.1`.

- Native category filters and bounded pagination on category-to-object read paths (FR-15): the MCP
  argument `category_id` maps to the upstream `category` request parameter on the list endpoints that
  natively support it. New tools: `get_members(limit=100, page=1, category_id=None)` (`GET /members`),
  `get_suppliers(limit=100, page=1, category_id=None)` (`GET /thirdparties` with `mode=4` fixed) and
  `category_has_objects(category_id, type)` (existence-only boolean wrapper around
  `GET /categories/{id}/objects` with `onlyids=1`; its description warns that Dolibarr still transfers
  every matching ID — prefer the related list tool with `category_id`, `limit=1`, `page=1`). Extended
  tools: `get_customers` gains `category_id` and `mode` (default 0, so existing calls keep their meaning;
  1 = current customers, 4 = current suppliers — category membership is not current status),
  `get_products` gains `page` and `category_id`, `get_contacts` gains `page`, `category_id` and
  `thirdparty_ids`, `get_projects` gains `category_id`. The same `category_id` argument applies to the
  search variants sharing those endpoints: `search_customers` / `search_thirdparties` (`/thirdparties`),
  `search_products_by_ref` / `search_products_by_label` (`/products`) and `search_projects`
  (`/projects`), ANDed with their search conditions. `get_tickets` gets NO native `category_id` (the
  endpoint has no category argument). Empty filtered lists (upstream 404) answer `[]` on these paths.
  Deliberately NOT implemented: contacts `parent_category_id` (contact categories use `categorie_contact`
  and do not inherit parent thirdparty categories) and ticket `category_id` — the two-step recipes and
  their limits are documented in the new `get_docs` topic `category_filters` (routing table, mode
  semantics, existence-check guidance, pagination rules, contact/ticket limitations, `sqlfilters` usage
  rules).

- API request throttling (FR-14): a module-level fair wait-queue at the `DolibarrClient._make_request`
  choke point caps concurrent Dolibarr API requests at `MCP_API_MAX_CONCURRENT` (default `50`, `0`
  disables throttling). A slot is held only during each HTTP attempt — released during retry backoff, on
  any error and on cancellation. Waiting requests are scheduled by CFS-style per-user virtual runtime
  (OAuth `sub` claim; a single `anonymous` bucket in token/STDIO mode), per-tool dynamic cost weight (EMA
  of the tool's recent share of arrivals) and aging, so no user or tool starves.

- `get_user_rights`: read-only diagnostic tool for Dolibarr 403 rights errors. Omits `user_id` to query
  `users/info` (the authenticated API user) or provides a numeric `user_id` to query `users/{id}`; both
  send `includepermissions=1` and return the Dolibarr response unchanged.

- Commercial proposals (quotes): `get_proposals` (compact list filtered by customer and status, sorted
  and paginated), `get_proposal_by_id`, `create_proposal` (header and optional lines), `update_proposal`,
  `delete_proposal`, `add_proposal_line`, `update_proposal_line`, `delete_proposal_line` and
  `validate_proposal`. Dates are given as `YYYY-MM-DD`; `update_proposal` keeps the validity period,
  which Dolibarr otherwise resets to its default on every header update.

- Supplier proposals (price requests, `/supplierproposals`): `get_supplier_proposals` (compact list
  filtered by supplier via `thirdparty_ids` and status, sorted and paginated),
  `get_supplier_proposal_by_id`, `create_supplier_proposal` (draft with its `PROVn` reference, notes,
  `delivery_date` - price requests have no validity date; never sends lines, since a `lines` array in the
  POST inserts empty lines on Dolibarr \<= 24.0.x, fixed in develop only), `update_supplier_proposal`,
  `delete_supplier_proposal` (draft only: non-drafts are refused so the trace of sent price requests is
  preserved) and `add_supplier_proposal_line` (Dolibarr 25.0.0+ only: `POST /supplierproposals/{id}/line`
  was added in 25.0.0 with no 24.0.x backport; the tool reads the instance version from the status
  endpoint and refuses with an explicit error below 25). No tool for validate, line update/delete or
  document upload: those REST endpoints do not exist on any released Dolibarr (`POST /documents/upload`
  refuses `modulepart=supplier_proposal`).

- Supplier orders (purchase orders, `/supplierorders`): `get_supplier_orders` (compact list filtered by
  supplier via `thirdparty_ids` and by a native status keyword - draft, validated, approved, running,
  received_start, received_end, cancelled, refused), `get_supplier_order_by_id`, `create_supplier_order`
  (draft with its `PROVn` reference; the REST POST ignores a lines array, so lines are never sent at
  creation), `update_supplier_order`, `delete_supplier_order` (draft only), `add_supplier_order_line`
  (Dolibarr 23.0.0+ only: `POST /supplierorders/{id}/lines` was added in 23.0.0 with no 21.x backport),
  `validate_supplier_order`, `approve_supplier_order` (a JSON body is sent: Dolibarr answers 403 on an
  empty body), `send_supplier_order` (approved orders only: the route does not check the status on 24.0.x
  and older) and `receive_supplier_order` (sent orders only, dispatches products into warehouses).

- Emailing tools (email templates & mass mailings, Dolibarr >= 23, both endpoints probed and hidden when
  absent): `get_email_templates`, `get_email_template` (by id or exact label), `create_email_template`
  (Dolibarr requires `label`, `topic`, `type_template`), `update_email_template`
  (`PUT /emailtemplates/{id}` merges the given fields server side; `id` and `datec` are refused),
  `delete_email_template` (`DELETE /emailtemplates/{id}`; a non-admin user only updates/deletes own
  templates), `get_mailings`, `get_mailing`, `get_mailing_targets` (status 0=not sent, 1=sent, 2=read,
  3=read and unsubscribed, -1=error), `create_mailing` (Dolibarr requires `title`, `sujet`, `body` AND
  `email_from` - `Mailing::create()` answers `ErrorFieldRequired MailFrom` without a sender),
  `update_mailing` (`PUT /mailings/{id}`, `subject` sent as `sujet`; a campaign already sent, status 2 or
  3, is refused), `delete_mailing` (`DELETE /mailings/{id}`, which in Dolibarr also removes the
  recipients: `Mailing::delete_targets`; the client protects the sending traces and refuses the deletion
  when the campaign status is 2 or 3 or any target was sent, target status 1, 2 or 3, all pages scanned,
  so already-sent traces are never deleted) and `add_mailing_target` (`POST /mailings/{id}/createTarget`,
  `fk_mailing` injected to match the URL; `lastname`/`firstname` feed `__LASTNAME__`/`__FIRSTNAME__`,
  `other` is one `;`-separated string feeding `__OTHER1__`..`__OTHER5__`) and
  `get_emailing_substitution_fields` (static reference of the substitution tags with a short description
  of each: `mailing` context covers `__EMAIL__`, `__LASTNAME__`, `__FIRSTNAME__`, `__MAILTOEMAIL__`,
  `__OTHER1__`..`__OTHER5__`, `__ID__`, `__THIRDPARTY_CUSTOMER_CODE__`, the
  `__UNSUBSCRIBE__`/`__UNSUBSCRIBE_URL__` links, the `__CHECK_READ__` pixel and the sending user/company
  tags; `email_template` context covers the sending user, company, object, thirdparty and module tags; no
  Dolibarr call, always listed). Dolibarr exposes no REST endpoint to send a mailing: the campaign is
  validated and sent from the Dolibarr Mailing UI with explicit human confirmation. The create/add/update
  tool descriptions carry a compliance reminder (GDPR (EU) 2016/679 art. 6(1)(f)/13/21(2); French CPCE
  art. L. 34-5, Legifrance LEGIARTI000042155961; CNIL prospection-commerciale doctrine): B2B email
  prospecting is tolerated only toward generic professional addresses, personal mailboxes require prior
  consent, and every opt-out must be honored immediately and durably. Integration tests skip on Dolibarr
  21 (no API classes).

- New `pay_vat` tool: records a VAT (CA3) payment via the REST API only,
  `POST /vatpayments/{declaration_id}/payments` (Dolibarr >= 25, PR #39088 + #40767). The tool is only
  listed when the server actually exposes the `/vatpayments` route (probed once and cached); on Dolibarr
  24 it is not proposed at all. Single server-side transaction writing the payment (`llx_payment_vat`)
  and its bank line (`llx_bank`); the declaration is marked paid when fully settled. Arguments:
  `declaration_id`, `amount`, `datepaye`, `payment_type_id`, `accountid`, optional `num_payment`, `note`,
  `closepaidvat`. Dolibarr error bodies (400/404) are relayed verbatim; on Dolibarr 24 the missing route
  surfaces as Dolibarr's own 404. Treated as a write tool (hidden when `MCP_READ_ONLY`). See
  `docs/tva-payment-without-ui.md`.

- Pre-commit configuration (`.pre-commit-config.yaml`): mdformat, pre-commit-hooks, yamllint, codespell,
  pyupgrade, bandit, autoflake, black, isort, flake8, pylint and mypy, every hook pinned by commit SHA.
  Enable locally with `pre-commit install`. Contributed by mdeweerd (#15 to #28).

- GitHub Actions `pre-commit` workflow (`.github/workflows/pre-commit.yml`): runs all hooks on every pull
  request and on `main`, plus a `test` job running the test suite.

- `search_invoice_lines`: search invoice lines (customer and/or supplier invoices) by description text,
  e.g. to find purchases. `match='contains'` (default) is a case-insensitive substring match,
  `match='exact'` a full-description match. Dolibarr has no global line search, so the most recent
  invoices (up to `max_invoices` per type) are scanned; results carry `invoice_ref`/`invoice_id`/`socid`.

- `get_projects`, `get_orders` and `get_interventions` accept a `ref` filter (prefix match on the object
  number, sent as `sqlfilters=(t.ref:like:'X%')`); `get_documents` accepts `filename_contains` to filter
  listed files by name (applied locally).

- OAuth2 authentication for the HTTP listener, now the default access mode (`MCP_AUTH_MODE=oauth`):
  clients authenticate with an access token issued by the
  [SmartAuth](https://github.com/dolismartmaker/smartauth) module on the Dolibarr instance (authorization
  code + PKCE or client credentials) and send it as `Authorization: Bearer <token>`. Tokens are RS256
  JWTs validated against the issuer JWKS (`OAUTH_ISSUER` derived from `DOLIBARR_URL`, `OAUTH_JWKS_URI`,
  optional `OAUTH_AUDIENCE` / `OAUTH_REQUIRED_SCOPES` checks) in `src/dolibarr_mcp/oauth.py`; RFC 9728
  `/.well-known/oauth-protected-resource` metadata is published. The legacy static bearer remains
  available with `MCP_AUTH_MODE=token` + `MCP_HTTP_TOKEN`. After OAuth validation the server resolves the
  authenticated user's own `llx_user.api_key` (bootstrap `DOLIBARR_API_KEY` on `GET /users/{id}`, cached
  per user) and runs Dolibarr API calls with that per-user key.

- `get_customers` accepts an optional `client` filter (0=Other, 1=Customer, 2=Prospect,
  3=Customer+Prospect), sent to Dolibarr as `sqlfilters=(t.client:=:N)` on `GET /thirdparties`.

- `get_customers` accepts new optional filters, all combinable with `client` (FR-9.1):
  `idprof2_empty=true` keeps only rows whose SIRET (`idprof2`) is NULL or '' (`sqlfilters`
  `(t.idprof2:is:null) OR (t.idprof2:='')`); `sort_by` (`id`|`name`|`client`) with `sort_order`
  (`asc`|`desc`) is sent server-side as `sortfield`/`sortorder`; `fields` is an allowlist (`id`, `ref`,
  `name`, `address`, `zip`, `town`, `client`, `status`, `email`, `phone`, `code_client`, `idprof1`,
  `idprof2`) projected locally to keep responses small. All new parameters are optional — existing calls
  are unchanged.

- `update_customer` description now documents the explicit allowlist of correctable fields (FR-9.3):
  `name`, `email`, `phone`, `address`, `zip`, `town`, `status`, `client`, `idprof1`-`idprof6` — enforced
  by `additionalProperties: false` — and notes that the call returns the full updated third party for
  verification without a second call. CRM data errors (wrong zip/town, misspelled name) can now be fixed
  without the raw API.

- `batch_update_customers(items)` updates several third parties in one call (FR-9.5): each item is
  `{customer_id, ...allowlisted fields}` (same allowlist as `update_customer`), all items are validated
  before any HTTP call, and the result is one entry per record — `{customer_id, ok, result|error}` —
  where `result` is the full updated third party (verification without a second call). A failing item
  does not stop the batch. Registered as a write tool (`batch_` prefix), hidden in `MCP_READ_ONLY`.

- `search_thirdparties` accepts optional `siren` and `siret` exact-match criteria (FR-9.2), sent as
  escaped `sqlfilters` on `t.idprof1`/`t.idprof2` and ANDed with `query`/`kind`. At least one of `query`,
  `siren`, `siret` is required — the SIREN/SIRET lookup is the deduplication step before creating any
  record. `query`-only calls are unchanged.

- Category tagging (FR-9.4): `get_categories(type=thirdparty, query?)` lists tags (optional local label
  filter) and `set_thirdparty_category(customer_id, category_id, action=add|remove)` links/unlinks a tag
  on a third party via `POST|DELETE /categories/{id}/objects/thirdparty/{customer_id}`. Status
  information (e.g. "closed in Sirene") now lives on the record itself instead of in local files.
  `set_thirdparty_category` is a write tool, hidden in `MCP_READ_ONLY`.

- Third-party category tools (FR-9.11): new `get_thirdparties_by_category(category_id)` lists any third
  party linked to a category/tag (customers, prospects, suppliers, others). It resolves the category's
  object type from `GET /categories/{id}` (`1`/`'1'`/`'supplier'` → `supplier`, `2`/`'2'`/`'customer'` →
  `customer`) then GETs `/categories/{id}/objects?type={resolved}`; unsupported types raise `ValueError`
  before the objects call. `set_thirdparty_category` now uses the same resolution and calls
  `POST|DELETE /categories/{id}/objects/{customer|supplier}/{thirdparty_id}` instead of the invalid
  literal `thirdparty` object type that stock Dolibarr 21/24/develop reject. The `customer_id` argument
  name is preserved for compatibility but accepts any third-party ID; `action` is validated before any
  HTTP request. `get_thirdparties_by_category` is a read tool; `set_thirdparty_category` remains a write
  tool hidden in `MCP_READ_ONLY`. `get_categories(type='thirdparty')` (the default) now fans out to both
  valid third-party category families — `GET /categories?type=customer` and `?type=supplier`, rows merged
  and capped at `limit` — because stock Dolibarr maps the unknown literal `thirdparty` type to -1 and
  returns an empty list; explicit `customer`/`supplier`/other types keep the single-request behavior.

- Server-served knowledge (FR-9.8): `get_docs` returns the Dolibarr version, the table of wrapped
  endpoints, pagination limits and known quirks (update_customer returns the full third party;
  SIREN/SIRET go as idprof1/idprof2); `feedback(message, tool?)` journals one JSON line per client
  difficulty — only the two declared fields are logged, message truncated at 2000 chars.

- `dolibarr_raw_api` (FR-9.9/9.10): every call is journaled server-side with method + endpoint path only
  — `params`/`data` payloads are never logged — plus an optional `confirmation_reason` (max 500 chars)
  that is logged with the call. The description now documents the raw API as the fallback for operations
  without a typed tool; a recurrent raw endpoint becomes the next typed tool. Required arguments
  unchanged.

- sqlfilters hardening (client feedback "sqlfilters refuse les parenthèses"): `_escape_sqlfilter` now
  also maps parentheses to the LIKE wildcard `_`. Dolibarr's parser (identical on 21.0.0 and 24.0.4)
  accepts grouping parentheses and AND/OR, but forbids a parenthesis inside a criterion value — a search
  like "ACME (SARL)" made the whole filter fail with HTTP 400, pushing clients to raw-API pagination.
  Typed pagination via `get_customers` (`sort_by`/`sort_order`/`fields`/`limit`/`page`) covers the review
  workflow.

- sqlfilters fixes verified against the real parser on Dolibarr 21.0.0 (CI): criterion syntax is
  `(field:op:'value')` with TWO colons — the `idprof2_empty` filter used `(t.idprof2:='')` and made the
  whole combined filter fail with 400 "Bad syntax of the search string"; grouping parentheses and OR are
  accepted, only a parenthesis inside a value is refused. `idprof2_empty` now uses
  `((t.siret:is:null) OR (t.siret:=:''))` and `search_thirdparties` siren/siret filter on
  `t.siren`/`t.siret` (real `llx_societe` columns on 21.0.0 and 24.0.4; `idprof1`/`idprof2` are API
  property names only and returned 503 "Unknown column").

- `get_customers` accepts `town_contains` (FR-9.1): a LOCAL case-insensitive substring filter on the
  town, with internal auto-pagination (max 50 upstream pages, `page` ignored). This is the answer to
  "find all towns containing '('": SQL LIKE cannot match a literal '(' (400 in sqlfilters) or '%'
  (wildcard), while `,` and `"` pass through safely — verified against Dolibarr 21.0.0's parser. A
  literal '(', '%', quote or comma in a town is found exactly. `get_docs` now also documents the
  pagination contract: `limit` + 1-based `page` (offset = (page-1)\*limit), no has_more flag — page until
  a page returns fewer rows than `limit` or a 404.

- Test guard against the client report "get_docs is not exposed": every tool registered in `_all_tools()`
  must be listed by `tools/list` under the default config (only `dolibarr_raw_api` is intentionally
  hidden unless `MCP_ENABLE_RAW_API=true`), the FR-9 tools must be in that listing, and every registered
  tool must have a dispatch branch in `handle_call_tool` (no "Unknown tool" answer).

- `update_customer` accepts `client` (integer: 0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect),
  which maps to `llx_societe.client`. Send it as `client`, not `type`: on update, `type` is mapped to the
  customer/supplier flags (`client`/`fournisseur`), a different semantic.

- `update_customer` accepts `idprof1` to `idprof6` (strings, e.g. SIREN/SIRET/APE for France). Verified
  against Dolibarr 24.0: `PUT /thirdparties/{id}` writes `llx_societe.siren`/`siret`/`ape` from the
  `idprof1`/`idprof2`/`idprof3` properties, so the `idprof*` keys (as returned by GET) must be used —
  `siren`/`siret` in the payload are a silent no-op.

- GitHub Actions integration workflow (`.github/workflows/integration.yml`): runs `pytest -m integration`
  against a real Dolibarr instance (MariaDB service + demo dump + PHP built-in server). The Dolibarr
  tarball and demo dump are cached with `actions/cache` keyed on `DOLIBARR_TEST_REF`, so no Docker image
  is built and nothing is re-downloaded per pipeline. Setup scripts in `.github/scripts/`.

## [1.4.0] - 2026-11-25

### Added

- Ticket management tools: `get_tickets` (open tickets by default, optional status filter),
  `get_ticket_by_ref`, `search_tickets`, `create_ticket`, `add_ticket_message` and `update_ticket`.
  Tickets are addressed by their `ref`; `add_ticket_message` and `update_ticket` resolve it to the
  `track_id` / numeric id. Contributed by Guenter Lukas (latinogino/dolibarr-mcp#28).

### Fixed

- `get_projects` returned an empty list and `get_users` / `get_customers` skipped the second page:
  Dolibarr pages start at 0, tool pages start at 1. Reported by Guenter Lukas
  (latinogino/dolibarr-mcp#30).

## [1.3.0] - 2026-11-25

### Added

- `get_documents` tool: list the files attached to an object (invoice, order, proposal, third party...)
  by ref or id, with the `original_file` path expected by `download_document`.
- `download_document` tool: return a file as an embedded resource (10 MB limit) and extract the files
  embedded in a PDF, such as the Factur-X `factur-x.xml`, as text. `include_file: false` returns only
  metadata and the extracted files. Adds the `pypdf` dependency.
- `get_invoices`: `customer_id` filter, `page`, `sort_by` (`date` / `ref` / `id`) and `sort_order`.
  Newest first by default; `limit` defaults to 20 and is capped at 200.
- `update_invoice`: `cond_reglement_id` (payment terms) and `mode_reglement_id` (payment method).

### Changed

- `get_invoices` returns a compact summary per invoice (ref, dates, totals, status, remaining amount,
  project) instead of the raw Dolibarr objects; `full: true` restores the raw output. Dates are reported
  in local time, as stored by Dolibarr. An empty filtered list returns `[]` instead of an error.
- 5xx errors now carry Dolibarr's own error message and the real HTTP status.

### Fixed

- Invoice lines were booked at 0% VAT: the `vat` field of `add_invoice_line`, `update_invoice_line` and
  `create_invoice` is now sent as Dolibarr's `tva_tx`.
- `update_invoice_line` no longer resets the fields that are not given (Dolibarr's PUT overwrites the
  whole line): the current line is read and merged before the update.
- `add_invoice_line` returns the new line id when Dolibarr answers 5xx although the line was inserted, so
  that callers do not retry and create duplicates.
- Search tools now find names containing an apostrophe (straight or typographic): Dolibarr's `sqlfilters`
  cannot match a literal apostrophe, so it is replaced by the `_` wildcard.
- `create_customer` no longer fails when a third-party code numbering module is enabled: `code_client` /
  `code_fournisseur` are sent as `-1` (generated by Dolibarr) unless given explicitly.
- Replaced the deprecated `datetime.utcnow()`.
- `test_config_from_dotenv` failed when a `.env` file existed in the working directory.

## [1.2.0] - Security hardening

### Security

- Bearer token authentication for the HTTP transport (`MCP_HTTP_TOKEN`); refuses to listen on a
  non-loopback interface without it.
- HTTP listener binds `127.0.0.1` by default; Docker Compose publishes on `127.0.0.1` and requires
  `MCP_HTTP_TOKEN`.
- CORS wildcard removed; origins must be allow-listed via `MCP_CORS_ORIGINS`.
- `MCP_READ_ONLY` mode hiding and rejecting every write tool.
- `dolibarr_raw_api` disabled by default (`MCP_ENABLE_RAW_API`).

### Fixed

- Pinned dependencies: `mcp>=1.0.0` now resolves to mcp 2.x, which breaks the server; constrained to
  `mcp<2` and pinned tested versions in `requirements.txt`. Minimum Python is now 3.10.
- `get_status` / `test_connection` called `/api/status` (404) instead of `/api/index.php/status`.
- Tool errors (policy refusals, Dolibarr API errors, internal errors) are now returned with
  `isError: true`.
- Single version source (`dolibarr_mcp.__version__`) reported over both stdio and HTTP transports;
  removed unused `MCP_SERVER_NAME` / `MCP_SERVER_VERSION` from Docker Compose.

### Added

- Restored README.md and CHANGELOG.md after merge conflicts while preserving the streamlined structure
  shared with `prestashop-mcp`.
- Documented platform-specific setup covering Linux/macOS shells, Windows Visual Studio `vsenv`, and the
  Docker workflow.

### Changed

- Reconciled feature and tool descriptions so they capture both the detailed ERP coverage and the new
  documentation bundle layout.
- Clarified configuration guidance around `pydantic-settings`, environment variables, and `.env` files.

### Removed

- Obsolete references to legacy helper scripts and superseded documentation variants that were dropped
  during the repository cleanup.

## [1.1.0]

### Removed

- Legacy helper scripts, installers, and manual test programs that duplicated the automated test-suite.
- Alternative server implementations (`simple_client`, `standalone_server`, `ultra_simple_server`) in
  favour of the single `dolibarr_mcp_server`.
- Redundant documentation fragments and variant requirements files that no longer reflected the current
  project layout.

### Changed

- Rewrote the README to highlight the streamlined structure and provide concise installation/run
  instructions.
- Clarified that `dolibarr_mcp_server.py` is the definitive MCP entry point.

## [1.0.0]

### 🎯 Major Restructuring

This release represents a complete restructuring of the Dolibarr MCP Server to match the clean
architecture of prestashop-mcp.

### Added

- Professional README.md with comprehensive documentation.
- Structured test suite in `tests/` directory.
- Clean configuration management.
- Docker support for easy deployment.
- Comprehensive CRUD operations for all Dolibarr entities.

### Changed

- Complete repository restructuring to match prestashop-mcp pattern.
- Simplified dependencies in requirements.txt.
- Cleaned up package structure in `src/dolibarr_mcp/`.
- Updated pyproject.toml with proper metadata.
- Streamlined .gitignore file.

### Removed

- Outdated prototype assets from the first public release.

### Technical Improvements

- Single, focused MCP server implementation.
- Clean separation of concerns.
- Better error handling.
- Improved logging.
- Async/await architecture throughout.

## [0.5.0]

### Added

- Initial Dolibarr API integration.
- Basic CRUD operations for customers, products, invoices.
- MCP server implementation.
- Docker configuration.

## [0.1.0]

### Added

- Initial project setup.
- Basic repository structure.
- License and documentation.

______________________________________________________________________

**Note**: Entries prior to v1.0.0 summarise the historical evolution of the project and are retained for
context.
