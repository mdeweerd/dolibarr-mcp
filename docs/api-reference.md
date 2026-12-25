# Dolibarr API Coverage

This server wraps the Dolibarr REST API v21.0.1 that is exposed by an instance at
`https://db.ginos.cloud/api/index.php`. The MCP tools use the following REST resources, mirroring the
scope that the sibling `prestashop-mcp` project implements for PrestaShop.

## Authentication and Conventions

- **Header** – send the `DOLAPIKEY` header with the personal access token that is configured for your
  Dolibarr user.
- **Content Type** – every request uses `application/json` payloads and responses.
- **Pagination** – list endpoints accept the `limit`, `sortfield`, `sortorder` and `sqlfilters` query
  parameters.
- **Identifiers** – Dolibarr returns both `id` (numeric) and `ref` (business reference) for most
  entities. The MCP tools expose both values to the client.

## Supported Resources

| Resource                             | Endpoint(s)                                                                                                           | Tool group                                                                                                                                                                                                                                                                                                                                                                                          |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Status                               | `GET /status`                                                                                                         | `get_status`, `test_connection`                                                                                                                                                                                                                                                                                                                                                                     |
| Search                               | `/products`, `/thirdparties`, `/projects`                                                                             | `search_products_by_ref`, `search_products_by_label`, `search_customers`, `search_thirdparties` (name/alias, exact `siren`/`siret` via idprof1/idprof2), `search_projects`, `resolve_product_ref` — all accept an optional `category_id` (native tag filter, ANDed with the search conditions) |                                                                                                                                                                                                                                                  |
| Users                                | `/users`, `/users/info`, `/users/{id}`                                                                                | CRUD helpers under the *Users* group; `get_user_rights` (diagnose 403 rights errors via `users/info` or `users/{id}` with `includepermissions=1`)                                                                                                                                                                                                                                                   |
| Third parties                        | `/thirdparties`                                                                                                       | Customer CRUD operations; `get_customers` also filters server-side by `client` (0-3), `idprof2_empty` (missing SIRET), `ids` (batch re-read), `sort_by`/`sort_order`, `category_id` + `mode` 0-4 (0=exact membership union resolved client-side — the native upstream mode=0 category join is broken on Dolibarr 21/24; 1=current customers, 2=prospects, 3=neither, 4=current suppliers), optional `include_total`, and projects rows onto a `fields` allowlist; `get_suppliers` lists current suppliers (`mode=4` fixed) with optional `category_id` and `include_total`; `update_customer`/`batch_update_customers` accept `note_private`/`note_public`; category tagging via `get_categories`, `get_thirdparties_by_category`, `set_thirdparty_category` |
| Categories (tags)                    | `/categories`, `/categories/{id}/objects`, `/thirdparties` (native `category` filter)                                   | `get_categories` (list tags), `get_thirdparties_by_category` (ONE page of third parties linked to a tag: mode=0 resolves an exact client-side membership union over both category tables via `categories/{id}/objects?onlyids=1` + one rowid-chain `GET /thirdparties`; modes 1-4 use the native `category`+`mode` filter; optional `include_total`), `set_thirdparty_category` (link/unlink a tag on any third party), `category_has_objects` (existence-only boolean via `onlyids=1` — upstream transfers every matching ID, no limit/offset) |
| Products                             | `/products`                                                                                                           | Product CRUD operations; `get_products` accepts `page` and `category_id` (native tag filter) |
| Members                              | `/members`                                                                                                            | `get_members` (paginated list with optional `category_id` native tag filter) |
| Invoices                             | `/invoices`                                                                                                           | Invoice CRUD operations |
| Orders                               | `/orders`                                                                                                             | Order CRUD operations |
| Projects                             | `/projects`                                                                                                           | Project CRUD operations & Search; `get_projects` accepts `category_id` (native tag filter) |
| Contacts                             | `/contacts`                                                                                                           | Contact CRUD operations; `get_contacts` accepts `page`, `category_id` (contact tags only — no parent-thirdparty inheritance) and `thirdparty_ids` |
| Documents                            | `/documents`, `/documents/download`                                                                                   | `get_documents` (list attached files), `download_document` (file as embedded resource + embedded Factur-X XML as text) |
| Tickets                              | `/tickets`                                                                                                            | `get_tickets`, `get_ticket_by_ref`, `search_tickets`, `create_ticket`, `add_ticket_message`, `update_ticket` — NO native category filter (endpoint has no category argument; see `get_docs` topic `category_filters`) |
| Supplier recurring invoice templates | `supplierinvoices/templates` (would-be route; absent in stock Dolibarr — structured error with UI pointer on 404/501) | `get_supplier_invoice_templates`, `get_supplier_invoice_template`, `update_supplier_invoice_template`, `update_supplier_invoice_template_line`                                                                                                                                                                                                                                                      |
| Raw passthrough                      | Any relative path                                                                                                     | `dolibarr_raw_api` tool for quick tests (disabled unless `MCP_ENABLE_RAW_API=true`)                                                                                                                                                                                                                                                                                                                 |
| Proposals                            | `/proposals`                                                                                                          | `get_proposals`, `create_proposal`, `add_proposal_line`, `update_proposal_line`, `validate_proposal` and CRUD helpers                                                                                                                                                                                                                                                                               |
| Supplier proposals                   | /supplierproposals                                                                                                    | `get_supplier_proposals`, `get_supplier_proposal_by_id`, `create_supplier_proposal` (draft, no lines), `update_supplier_proposal`, `delete_supplier_proposal` (draft only), `add_supplier_proposal_line` (Dolibarr 25.0.0+; no REST endpoint for validate/line update-delete/document upload)                                                                                                       |
| Supplier orders                      | /supplierorders                                                                                                       | `get_supplier_orders`, `get_supplier_order_by_id`, `create_supplier_order`, `update_supplier_order`, `delete_supplier_order` (draft only), `add_supplier_order_line` (23.0+), `validate_supplier_order`, `approve_supplier_order`, `send_supplier_order`, `receive_supplier_order`                                                                                                                  |
| Emailing (Dolibarr >= 23)            | `/emailtemplates`, `/mailings`                                                                                        | `get_email_templates`, `get_email_template`, `create_email_template`, `get_mailings`, `get_mailing`, `get_mailing_targets`, `create_mailing`, `add_mailing_target`, `update_email_template`, `delete_email_template`, `update_mailing`, `delete_mailing`, `get_emailing_substitution_fields`                                                                                                        |
| Extrafields (FR-17)                  | `/setup/extrafields` (+ `/{elementtype}/{attrname}`), object `array_options` on `{route}/{id}`                       | Definitions (ADMIN-only upstream): `get_extrafields`, `get_extrafield`, `create_extrafield`, `update_extrafield` (client-side GET-merge-PUT), `delete_extrafield`; values on objects (14-type enum): `get_object_extrafields`, `set_object_extrafields`           |

Every endpoint supports create, read, update and delete operations unless noted otherwise. The Dolibarr
instance that informed this reference currently contains live data for users, third parties and contacts;
other modules respond with empty lists until records are created.

## Category filters (FR-15, FR-16)

The MCP argument `category_id` maps to the upstream `category` query parameter on the list endpoints
that natively support it: `get_members` (`/members`), `get_customers` + `get_suppliers`
(`/thirdparties`, with `mode` 0-4), `get_products` (`/products`), `get_contacts` (`/contacts`,
contact tags only) and `get_projects` (`/projects`), as well as the search variants on those
endpoints (`search_customers`, `search_thirdparties` — both also with `mode` —,
`search_products_by_ref`, `search_products_by_label`, `search_projects`).

On `/thirdparties` the mode routing is (FR-16): `mode=0` + `category_id` is resolved CLIENT-SIDE as
an exact membership union over both thirdparty category tables (member IDs from
`categories/{id}/objects?type=customer|supplier&onlyids=1`, raw GETs — unknown category 404
propagates; unioned, deduped, sorted by rowid, sliced by page, fetched with one rowid-chain
`GET /thirdparties`) because the native upstream mode=0 category join is broken on Dolibarr
21.0.0/24.0.4/24.0.5 (cross-join of both tables: 404 when the supplier table is empty, row
multiplication otherwise) and is never sent. Modes 1-4 + `category_id` stay native; an empty native
result with `category_id` set is disambiguated with a raw `GET /categories/{id}` (unknown category →
error, existing → `[]`). Mode semantics: 0 = exact membership in either category table, 1 = current
customers, 2 = prospects, 3 = neither (customer category table), 4 = current suppliers (supplier
category table) — membership is not current status. The union's two ID reads transfer every matching
ID unbounded (upstream exposes no limit/offset).

`get_thirdparties_by_category` returns ONE page. `get_customers`, `get_thirdparties_by_category` and
`get_suppliers` accept `include_total` (returns `{"total", "page", "limit", "items"}`; not combinable
with `town_contains`). `get_tickets` has no native category filter. Category-aware list paths enforce
`1 <= limit <= 200` and `page >= 1` (pages are 1-based, translated to Dolibarr's 0-based `page`);
callers page until a short page or `[]`. See the `get_docs` topic `category_filters` for the routing
table, the mode table, the mode-0 join bug explanation, existence-check guidance and the
contact/ticket limitations.

## Response Examples

### Status

```json
{
  "success": {
    "code": 200,
    "dolibarr_version": "21.0.1",
    "access_locked": "0"
  }
}
```

### Third Party

```json
{
  "id": "1",
  "ref": "1",
  "name": "Test Customer MCP",
  "status": "1",
  "address": "123 Test Street",
  "zip": "12345",
  "town": "Test City",
  "email": "test@mcp-dolibarr.com",
  "phone": "+1-555-0123",
  "date_creation": 1752005684,
  "user_creation_id": "4",
  "array_options": {}
}
```

### Structured Error Shapes

The MCP server and wrapper normalize Dolibarr errors into predictable JSON so callers can surface
actionable messages and debugging breadcrumbs.

#### Validation errors (`400`)

```json
{
  "error": "Bad Request",
  "status": 400,
  "message": "Validation failed",
  "missing_fields": [
    "ref",
    "socid"
  ],
  "invalid_fields": [
    {
      "field": "price",
      "message": "must be a positive number"
    }
  ],
  "endpoint": "/api/index.php/products",
  "timestamp": "2026-01-02T12:34:56Z"
}
```

#### Unexpected errors (`500`)

```json
{
  "error": "Internal Server Error",
  "status": 500,
  "message": "An unexpected error occurred while creating project",
  "correlation_id": "abc123-uuid",
  "endpoint": "/api/index.php/projects",
  "timestamp": "2026-01-02T12:35:06Z"
}
```

#### Successful create

```json
{
  "status": 201,
  "id": 42,
  "ref": "FREELANCE_HOUR_TEST",
  "message": "Product created"
}
```

Include the `correlation_id` from a 500 response when opening support tickets so logs can be located
quickly.

### Create Endpoint Requirements & Examples

The wrapper validates payloads before sending them to Dolibarr. Required fields:

| Endpoint                  | Required fields                            | Notes                                          |
| ------------------------- | ------------------------------------------ | ---------------------------------------------- |
| `POST /products`          | `ref`, `label`, `type`, `price`            | `type` accepts `product`/`0` or `service`/`1`. |
| `POST /projects`          | `ref`, `name`, `socid`                     | `title` is accepted as an alias for `name`.    |
| `POST /invoices`          | `socid`                                    | Provide `lines` for invoice content.           |
| `POST /time` (timesheets) | `ref`, `task_id`, `duration`, `fk_project` | Provide `ref` or enable auto-generation.       |

#### Example: product create without `ref` (expected 400)

```bash
curl -X POST "https://dolibarr.example/api/index.php/products" \
    -H "DOLAPIKEY: <REDACTED>" \
    -H "Content-Type: application/json" \
    -d '{"label":"Freelance hourly rate test — Gino test","type":"service","price":110.00,"tva_tx":19.0}'
```

#### Example: corrected product payload

```bash
curl -X POST "https://dolibarr.example/api/index.php/products" \
    -H "DOLAPIKEY: <REDACTED>" \
    -H "Content-Type: application/json" \
    -d '{"ref":"FREELANCE_HOUR_TEST","label":"Freelance hourly rate test — Gino test","type":"service","price":110.00,"tva_tx":19.0}'
```

#### Example: project create (minimal payload)

```bash
curl -X POST "https://dolibarr.example/api/index.php/projects" \
    -H "DOLAPIKEY: <REDACTED>" \
    -H "Content-Type: application/json" \
    -d '{"ref":"PERCISION_TEST_PROJECT","name":"Precision test — Project test","socid":8}'
```

If server-side reference auto-generation is enabled, omitting `ref` results in a predictable
`AUTO_<timestamp>` reference. Otherwise, the wrapper will raise a client-side validation error before
sending the request.

## Tickets

The ticket tools work with the business reference (the `ref` column, e.g. `TI1046`) rather than the
internal numeric row id. Note these endpoint specifics:

- **List / search** – `GET /tickets`. The Dolibarr `status` query parameter is unreliable for tickets, so
  `get_tickets` filters via `sqlfilters` on `t.fk_statut`. Without a status filter it returns open
  tickets only (excludes `8`=closed and `9`=cancelled). Status codes: `0`=unread, `1`=read, `3`=assigned,
  `4`=in progress, `5`=waiting for customer, `7`=waiting for helpdesk, `8`=closed, `9`=cancelled.
- **Read by reference** – `get_ticket_by_ref` calls `GET /tickets/ref/{ref}`. The response includes the
  `messages` array and the `track_id`.
- **Create** – `create_ticket` calls `POST /tickets` and requires `subject` and `message`. `socid` links
  a thirdparty (the `fk_soc` alias is accepted).
- **Add message** – `add_ticket_message` calls `POST /tickets/messages`. The Dolibarr endpoint requires
  `track_id` (not the ref). For convenience the tool accepts either `track_id` or `ref`; when only `ref`
  is given it is resolved to the `track_id` via `GET /tickets/ref/{ref}` first.
- **Update** – `update_ticket` calls `PUT /tickets/{id}`. This endpoint only accepts the numeric id, so
  when only a `ref` is supplied the tool resolves it to the internal id first.

## Emailing

Email templates and mass mailings (Dolibarr >= 23; both endpoints are probed and the tools are hidden
when the instance does not expose them, e.g. on Dolibarr 21):

- **Templates** – `create_email_template` calls `POST /emailtemplates`; Dolibarr requires `label`,
  `topic` and `type_template`. `get_email_template` fetches by id (`GET /emailtemplates/{id}`) or by
  exact label (`GET /emailtemplates/label/{label}`). `get_email_templates` lists, with client-side
  `type_template`/`active` filters.
- **Mailings** – `create_mailing` calls `POST /mailings`; Dolibarr requires `title`, `sujet` (the tool
  takes `subject`), `body` AND `email_from` (`Mailing::create()` answers `ErrorFieldRequired MailFrom`
  without a sender). `add_mailing_target` calls `POST /mailings/{id}/createTarget` and injects
  `fk_mailing` from the URL id; `lastname`/`firstname` feed `__LASTNAME__`/`__FIRSTNAME__`, `other` is
  one `;`-separated string feeding `__OTHER1__`..`__OTHER5__`. `get_mailing_targets` lists the
  recipients; target status: `0`=not sent, `1`=sent, `2`=read, `3`=read and unsubscribed, `-1`=error.
- **Update & delete** – `update_email_template` calls `PUT /emailtemplates/{id}` (the server merges the
  given fields into the fetched template; `id` and `datec` are refused) and `delete_email_template` calls
  `DELETE /emailtemplates/{id}` (a non-admin user only updates/deletes own templates). `update_mailing`
  calls `PUT /mailings/{id}` (the tool takes `subject`, sent as `sujet`) and refuses a campaign already
  sent (campaign status 2 or 3). `delete_mailing` calls `DELETE /mailings/{id}`: Dolibarr removes the
  campaign AND its recipients (`Mailing::delete_targets`) with no server-side guard, so the client
  protects the sending traces and refuses the deletion when the campaign status is 2 or 3 or when any
  target was sent (target status 1, 2 or 3, all pages scanned). Already-sent traces are never deleted
  through the tools.
- **Substitution fields** – `get_emailing_substitution_fields` is a static reference (no Dolibarr call,
  always listed): it returns the substitution tags with a short description of each. `context=mailing`
  covers the per-recipient tags resolved when the campaign is sent from the Dolibarr UI (`__EMAIL__`,
  `__LASTNAME__`, `__FIRSTNAME__`, `__MAILTOEMAIL__`, `__OTHER1__`..`__OTHER5__` fed by the `other`
  parameter of `add_mailing_target`, `__ID__`, `__THIRDPARTY_CUSTOMER_CODE__`, the
  `__UNSUBSCRIBE__`/`__UNSUBSCRIBE_URL__` links and the `__CHECK_READ__` pixel) plus the sending user and
  company tags; `context=email_template` covers the tags resolved when Dolibarr sends a template (sending
  user, company, object, thirdparty and module tags). Without `context` both catalogues are returned. The
  catalogue is built from the Dolibarr source: the enabled modules and the instance version decide which
  tags are actually resolved.
- **Sending** – Dolibarr exposes no REST endpoint to send a mailing. A campaign created via
  `create_mailing` stays a draft; it must be validated and sent from the Dolibarr Mailing UI, which
  requires an explicit human confirmation. Use `get_mailing_targets` to review the recipient list before
  sending and to build the post-send report (sent / failed / unsubscribed / invalid).
- **Compliance** – email prospecting is regulated. Under French law (CPCE art. L. 34-5), direct marketing
  email to a personal mailbox requires prior consent; B2B prospecting is tolerated only toward generic
  professional addresses (a shared or role-based company address) after informing the recipient, and
  every message must identify the sender and offer a working opt-out. Under GDPR (Regulation (EU)
  2016/679) the sending needs a lawful basis (art. 6(1)(f)), recipients must be informed (art. 13), and
  every objection must be honored immediately and durably (art. 21(2)). Never build a recipient list from
  personal mailboxes (`prenom.nom@...`): the CNIL treats them as personal data regardless of the domain —
  a gmail, hotmail or orange address is not indicative of a personal mailbox, many companies use such
  domains for their company address. The tool descriptions carry this reminder.

## Extrafields

Extrafield **definitions** live under `/setup/extrafields` (upstream
`htdocs/api/class/api_setup.class.php`; all five endpoints exist in the supported Dolibarr >= 21) and
are **ADMIN-only upstream** — the GET list also allows the logins listed in the
`API_LOGINS_ALLOWED_FOR_GET_EXTRAFIELDS` constant. A 403 surfaces through the standard structured
error; there is no preflight check. Extrafield **values** travel on the objects themselves via
`array_options` (`options_`-prefixed keys) in GET responses and PUT payloads.

- **Definitions** – `get_extrafields` calls `GET /setup/extrafields` (optional `elementtype` filter
  and raw `sqlfilters` passthrough — same trust level as `extra_sqlfilters` elsewhere, the string is
  NOT escaped) and flattens the upstream nested map `{elementtype: {attrname: {...}}}` into a list of
  records, each carrying `elementtype` + `name` + the definition fields (`[]` upstream yields `[]`).
  `get_extrafield` fetches one definition via `GET /setup/extrafields/{elementtype}/{attrname}`
  (flattened the same way; upstream 404 "Extrafield not found from attrname and elementtype"
  propagates). `create_extrafield` calls `POST /setup/extrafields/{elementtype}/{attrname}` —
  upstream requires `label` (400 if absent) and answers 409 on a duplicate; `label` and `type` are
  required by the tool schema; optional body fields: `size`, `pos`, `unique`, `required`, `default`,
  `param`, `alwayseditable`, `perms`, `list`, `help`, `computed`, `totalizable`, `printable`,
  `langfile`; the raw int id upstream returns is wrapped as `{"id": ...}`. `delete_extrafield` calls
  `DELETE /setup/extrafields/{elementtype}/{attrname}` (404 propagates).
- **Elementtype aliases** – upstream maps `thirdparty`→`societe` and `contact`→`socpeople` ONLY on
  the GET endpoints, so ALL five definition tools normalize these aliases client-side (any other
  elementtype, e.g. `product`, `facture`, `projet`, passes through unchanged). Path segments are
  URL-quoted.
- **Update merge behavior** – upstream PUT requires `label` and reads ~16 keys directly, so a partial
  body would NULL the unmentioned fields. `update_extrafield` therefore GETs the current definition
  first (404 propagates), merges the provided fields over it (GET key `langs` maps to PUT key
  `langfile`) and PUTs the full merged record built from exactly the keys upstream reads: `label`,
  `type`, `pos`, `size`, `unique`, `required`, `default`, `param`, `alwayseditable`, `perms`, `list`,
  `help`, `computed`, `langfile`, `totalizable`, `printable`; a field you don't pass keeps its
  current value). Only the fields you pass change.
- **Values on objects** – `get_object_extrafields(object_type, object_id)` calls `GET {route}/{id}`
  for a curated 14-value `object_type` enum (`thirdparty`→`thirdparties`, `contact`→`contacts`,
  `product`→`products`, `project`→`projects`, `invoice`→`invoices`, `order`→`orders`,
  `proposal`→`proposals`, `member`→`members`, `ticket`→`tickets`, `supplier_invoice`→`supplierinvoices`,
  `supplier_order`→`supplierorders`, `contract`→`contracts`, `shipment`→`shipments`,
  `intervention`→`interventions`), extracts the `array_options` dict (missing/None → `{}`) and strips
  ONE leading `options_` prefix from each key, returning `{attrname: value}`. An invalid `object_type`
  is a client-side validation error. `set_object_extrafields(object_type, object_id, values)` calls
  `PUT {route}/{id}` with body `{"array_options": {"options_<attrname>": value, ...}}` (keys prefixed
  with `options_` unless already prefixed; every key validated against `^[a-zA-Z0-9_]+$` client-side)
  and re-reads the object on success, returning the fresh `{attrname: value}` map.
- **Partial-PUT safety** – upstream fetches the object first and applies only the provided
  `array_options` keys (unmentioned extrafields survive), safe since the PR #29237 fix backported to
  18.0.7/20.0.4 — destructive on 17.0–18.0.6/20.0.0–20.0.3, hence the supported Dolibarr >= 21.
- **Caveats** – `set_object_extrafields` REFUSES `intervention` (upstream `PUT /interventions/{id}`
  exists only since Dolibarr 22.0.0; the GET works). Upstream errors surface as structured errors:
  ticket PUT answers 409 on closed/canceled tickets; invoice/supplier-invoice PUTs protect some
  fields. Deleting a definition does not delete the values already stored on objects.
