# Recording VAT payments in Dolibarr without the web UI

Mission: determine and document every possible way to record the payment of a declared VAT balance (CA3
form) other than through the web UI (Accounting > VAT > "VAT payment"), with a ranked recommendation.

- Server: Dolibarr 24, htdocs `/var/www/dolibarr24/`, public URL `https://dolibarr.example.com/...`,
  authentication via the `DOLAPIKEY` header (a user with full rights).
- No production writes were made during this investigation.

## 1. Server capabilities (exact sources)

### 1.1 Actual Swagger (340 endpoints)

`GET /api/index.php/explorer/swagger.json` (read through the MCP server,
`basePath: /dolibarr/api/index.php`) returns **340 routes**. Verified: **no VAT route** — no `/tva`, no
`/vatpayments`, no `/variouspayments`, no `/localtaxes`.

Payment routes present on this server:

| Route                                | Methods        | Usage                                             |
| ------------------------------------ | -------------- | ------------------------------------------------- |
| `/invoices/{id}/payments`            | GET, POST      | customer invoice payments                         |
| `/supplierinvoices/{id}/payments`    | GET, POST      | supplier invoice payments                         |
| `/socialcontributions/{id}/payments` | GET, POST      | contribution payments (closest contract analogue) |
| `/salaries/{id}/payments`            | GET, POST, PUT | salary payments (hidden `chid` field required)    |
| `/expensereports/{id}/payments`      | GET, POST      | expense reports                                   |

Bank routes present:

| Route                                      | Methods                  | Contract (swagger)                                                                                                                                                                       |
| ------------------------------------------ | ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `/bankaccounts`, `/bankaccounts/{id}`      | GET/POST, GET/PUT/DELETE | bank accounts                                                                                                                                                                            |
| `/bankaccounts/{id}/lines`                 | GET, **POST**            | required body: **date, type, label, amount**; optional: category, cheque_number, cheque_writer, cheque_bank, accountancycode, datev, num_releve → returns the created `llx_bank` line id |
| `/bankaccounts/{id}/lines/{line_id}/links` | GET, **POST**            | required body: **url_id, url, label, type** → writes an `llx_bank_url` row                                                                                                               |
| `/bankaccounts/lines/{line_id}`            | GET                      | line detail                                                                                                                                                                              |
| `/bankaccounts/{id}/balance`               | GET                      | balance                                                                                                                                                                                  |

Other useful routes: `/paiements` (GET, `llx_paiement` table only), `/setup/dictionary/vat` (GET, VAT
**rates**, not declarations), `/setup/dictionary/payment_types` (GET; values observed on the server:
**VIR=2, PRE=3, CB=6, CHQ=7, LIQ=4, PAL=12, VAD=5**).

Bank account concerned: `id=1`, ref `CCP`, `rappro=1`, observed balance 354,293.30 EUR.

**Key consequence**: on Dolibarr 24, the REST API can create a bank line
(`POST /bankaccounts/{id}/lines`) and an `llx_bank_url` link, but **no route creates an `llx_payment_vat`
row or sets `llx_tva.paye` to 1**. A "UI-equivalent" VAT payment is therefore not reachable in pure REST
on this version.

### 1.2 Dolibarr upstream: PR #40767 and the `/vatpayments` route

- **PR #39088** "NEW Add REST API endpoints for financial payments" — merged into `develop` on
  2026-09-16. Adds in particular `/vatpayments` (VAT declaration CRUD) and
  `POST /vatpayments/{id}/payments`.
- **PR #40767** "FIX API vatpayments: record a payment with its bank line, or not at all" — **merged into
  `develop` on 2026-10-13** (base `develop`, branch `fix/api-vatpayments-addpayment`). Fixes: wrapping
  transaction (rollback + 400 `Payment error : …` / `Add payment to bank error : …` on failure),
  `accountid` required when the Bank module is active (400 `accountid field missing`), 404
  `VAT declaration not found` for an unknown id, `datepaye` accepts timestamp / `YYYY-MM-DD` (taken at
  noon like the form) / `YYYY-MM-DD HH:MM:SS` / RFC 3339, new optional `closepaidvat` field (default 1,
  like the form) which marks the declaration as `paye=1` when fully settled.
- **Version**: `develop` = **Dolibarr 25.0.0-beta** (`htdocs/version.inc.php` on `develop`). The file
  `htdocs/tax/class/api_vatpayments.class.php` **does not exist in the `24.0` branch** (GitHub API 404
  confirmed) → the route will arrive in **Dolibarr 25**, not in any 24.x.
- **Exact contract of `POST /vatpayments/{id}/payments` (develop, after #40767)** — read from
  `htdocs/tax/class/api_vatpayments.class.php` (develop) and the PR's hurl test:
  - JSON body: `datepaye`, `amount`, `paiementtype` (**required**, `PAYMENT_FIELDS`; 400
    "`X field missing`" otherwise), `accountid` (required when the bank module is active), optional
    `num_payment`, `note`, `closepaidvat` (default 1); `{id}` = `llx_tva.rowid` of the declaration (the
    form's `chid` is filled internally from the URL — **no hidden `chid` field to provide here**, unlike
    `/salaries/{id}/payments`);
  - success: 200, returns the `llx_payment_vat` payment id; the declaration is set `paye=1` when fully
    settled; the bank line is written in the same transaction;
  - errors: 400 `Bad Request: accountid field missing`, 400
    `datepaye must be a timestamp or a date YYYY-MM-DD`, 400 `Payment error : …`, 400
    `Add payment to bank error : …`, 404 `VAT declaration not found`.
  - associated routes (develop): `GET /vatpayments`, `POST /vatpayments`,
    `GET/PUT/DELETE /vatpayments/{id}`, `GET /vatpayments/payments`, `GET /vatpayments/{id}/payments`,
    `GET/DELETE /vatpayments/payments/{pid}`. Required right: `tax` → `charges` (`lire`/`creer`).

## 2. What the Dolibarr 24 UI does (source 24.0.4, same server family)

Form `htdocs/compta/paiement_vat.php` (paying a VAT declaration): fields `chid` (declaration id),
`amounts[chid]` (amount), date (`reyear/remonth/reday`, taken at **12:00**), `paiementtype` (id
`llx_c_paiement`), `num_payment`, `note`, `accountid`, `closepaidvat`.

Exact writes, in **a single transaction** (`$db->begin()` … `commit()`/`rollback()`):

1. `PaymentVAT::create($user, $closepaidvat)` (`htdocs/compta/tva/class/paymentvat.class.php`):
   - `INSERT INTO llx_payment_vat (fk_tva, datec, datep, amount, fk_typepaiement, num_paiement, note, fk_user_creat, fk_bank) VALUES (chid, now, datepaye, total, paiementtype, num_payment, note, user_id, 0)`
   - if `closepaidvat` and remaining amount == 0: `Tva::setPaid()` →
     `UPDATE llx_tva SET paye = 1 WHERE rowid = chid` (in 24.0.4, `setPaid` only touches `paye`;
     `llx_tva.datep/fk_typepayment/num_payment/fk_account` are not updated through this path).
2. `PaymentVAT::addPaymentToBank($user, 'payment_vat', '(VATPayment)', accountid, '', '')`:
   - signed amount: for `payment_vat`, `total = -amount`;
   - `Account::addline(datepaye, paiementtype, '(VATPayment)', -amount, num_payment, 0, $user, '', '')` →
     `INSERT INTO llx_bank (datec, dateo, datev, label, amount, amount_main_currency, fk_user_author, num_chq, fk_account, fk_type, emetteur, banque, rappro, numero_compte, num_releve, note)`
     (`llx_bank` schema: `fk_type` = payment mode **code**, e.g. `PRE`; `rappro` taken from the account;
     `num_chq` = `num_payment` here);
   - `UPDATE llx_payment_vat SET fk_bank = <bank_line_id> WHERE rowid = <payment_id>`;
   - 2 `llx_bank_url (fk_bank, url_id, url, label, type)` rows via `Account::add_url_line`:
     - `(bank_line_id, payment_id, '/compta/payment_vat/card.php?id=', '(paiement)', 'payment_vat')`
     - `(bank_line_id, tva_id, '/compta/tva/card.php?id=', '(<declaration label>)', 'vat')`.

Table schemas (source `htdocs/install/mysql/tables/`):

- `llx_tva`: rowid, datec, **datep** (payment date), **datev**, **amount**, fk_typepayment, num_payment,
  **label**, entity, note, **paye** (0/1), fk_account, fk_user_creat, fk_user_modif.
- `llx_payment_vat`: rowid, **fk_tva**, datec, tms, **datep**, **amount**, **fk_typepaiement** (NOT
  NULL), num_paiement, note, **fk_bank** (NOT NULL), fk_user_creat, fk_user_modif.
- `llx_bank`: rowid, datec, datev, dateo, amount, label, fk_account, fk_user_author, fk_type (varchar(6),
  code), num_chq, num_releve, rappro, emetteur, banque, numero_compte, note, origin_id, origin_type, …
- `llx_bank_url`: rowid, fk_bank, url_id, url, label, type (varchar(24)).

## 3. Actual database state — not verifiable from the API alone

Not verifiable here: no `/tva` route; `GET /bankaccounts/1/lines` returns objects too large for the MCP
server and every tested `sqlfilters` returns a 500 **masked by the MCP server** (real message only
readable with direct curl, e.g. `Bad Request: chid field missing`). **To validate server-side**
(read-only, no writes):

```sql
SELECT rowid, datev, datep, amount, label, paye, fk_account, num_payment FROM llx_tva ORDER BY rowid DESC LIMIT 20;
SELECT p.rowid, p.fk_tva, p.datep, p.amount, p.fk_typepaiement, p.num_paiement, p.fk_bank, t.label AS decl_label
  FROM llx_payment_vat p LEFT JOIN llx_tva t ON t.rowid = p.fk_tva ORDER BY p.rowid DESC LIMIT 20;
SELECT b.rowid, b.dateo, b.datev, b.label, b.amount, b.fk_type, b.num_chq, b.rappro, b.fk_account
  FROM llx_bank b WHERE b.fk_account = 1 AND (b.label LIKE '%TVA%' OR b.label LIKE '%DGFIP%') ORDER BY b.rowid DESC;
SELECT * FROM llx_bank_url WHERE type IN ('vat','payment_vat') ORDER BY rowid DESC LIMIT 20;
```

## 4. Ranked solutions (best to worst)

| Rank  | Solution                                                                                                                                                          | Effort                                   | Reliability                                                                    | Reversibility                                                               | Bank/accounting inconsistency risk                   |
| ----- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------- | ---------------------------------------------------- |
| **1** | **b) Dedicated `pay_vat` command in the in-house MCP server** (same writes as the UI, one transaction, no free-form SQL for the LLM)                              | medium (1 command + tests)               | high (same writes as the UI, transaction, rollback)                            | high (transaction rollback; otherwise DELETE the rows in reverse order, §6) | low (single wrapping transaction)                    |
| **2** | **a) Upgrade to Dolibarr 25** (contains `POST /vatpayments/{id}/payments`, PR #39088 + #40767 merged into develop = 25.0.0-beta; **absent from the 24.0 branch**) | high (prod upgrade + acceptance window)  | high (official API, hurl-tested upstream)                                      | medium (downgrade is costly)                                                | low                                                  |
| **3** | **c) Documented direct SQL script**, run manually                                                                                                                 | low to write, high to execute rigorously | medium (depends on the operator; no `PAYMENTVAT_CREATE` triggers with raw SQL) | medium (manual DELETE of the 4 rows in reverse order)                       | medium (missing one of the 4 writes = inconsistency) |
| **4** | **d) Manual UI entry** (Accounting > VAT > "VAT payment", `paiement_vat.php`)                                                                                     | none                                     | very high (reference)                                                          | high (delete the payment via the UI)                                        | none                                                 |

**Recommendation**: **(b) `pay_vat` now**, migrating to the official API
`POST /vatpayments/{id}/payments` as soon as stable Dolibarr 25 is deployed (rank 2 then becomes the
default mode). Rank 4 remains the control reference. Rank 3 is only acceptable as documented manual
troubleshooting.

REST 24 note: `POST /bankaccounts/1/lines` + `POST .../links` can create the bank line and a `vat`
`llx_bank_url` link, but **not** the `llx_payment_vat` row or `paye=1` — this is not equivalent to the UI
and is not retained as a standalone solution.

## 5. Full contract of the chosen solution: `pay_vat`

Dedicated MCP command (the LLM only provides named arguments; no free-form SQL possible):

| Argument            | Type                              | Required      | Description                                                                          | Example (October 2026 case)   |
| ------------------- | --------------------------------- | ------------- | ------------------------------------------------------------------------------------ | ----------------------------- |
| `declaration_id`    | int                               | yes           | `llx_tva.rowid` of the CA3 declaration concerned (resolved by period, never guessed) | id of the 10/2026 declaration |
| `amount`            | number > 0                        | yes           | payment amount (positive value; the bank line is signed negatively internally)       | `673.00`                      |
| `datepaye`          | integer timestamp or `YYYY-MM-DD` | yes           | debit date (day-only taken at 12:00 like the UI)                                     | `2026-11-26`                  |
| `payment_type_id`   | int                               | yes           | `llx_c_paiement` id (VIR=2, **PRE=3**, CB=6 on this server)                          | `3`                           |
| `accountid`         | int                               | yes           | bank account (`1` = CCP)                                                             | `1`                           |
| `num_payment`       | string                            | no            | payment reference (`num_chq` of the bank line)                                       | `TVA1-112026-3310CA3`         |
| `note`              | string                            | no            | payment note                                                                         | `VAT payment 10/2026 (CA3)`   |
| `closepaidvat`      | 0/1                               | no, default 1 | marks the declaration `paye=1` when settled (default = UI behavior)                  | `1`                           |
| `executing_user_id` | int                               | yes           | executing Dolibarr user (`fk_user_creat` / `fk_user_author`)                         | id of the admin user          |

Execution order (one transaction; rollback if a step fails, error messages relayed verbatim):

1. Check that declaration `llx_tva.rowid = declaration_id` exists (otherwise 404
   `VAT declaration not found`).
2. `INSERT INTO llx_payment_vat (fk_tva, datec, datep, amount, fk_typepaiement, num_paiement, note, fk_user_creat, fk_bank) VALUES (…)`
   → `payment_id`.
3. If `closepaidvat=1` and remaining amount == 0: `UPDATE llx_tva SET paye=1 WHERE rowid=declaration_id`.
4. `INSERT INTO llx_bank (datec, dateo, datev, label, amount, fk_user_author, num_chq, fk_account, fk_type, rappro, …) VALUES (…)`
   with `amount = -amount`, `label='(VATPayment)'`, `fk_type` = mode code (`PRE`),
   `num_chq = num_payment` → `bank_line_id`.
5. `UPDATE llx_payment_vat SET fk_bank = bank_line_id WHERE rowid = payment_id`.
6. `INSERT INTO llx_bank_url` × 2:
   `(bank_line_id, payment_id, '/compta/payment_vat/card.php?id=', '(paiement)', 'payment_vat')` and
   `(bank_line_id, declaration_id, '/compta/tva/card.php?id=', '(<label>)', 'vat')`.
7. `COMMIT`. Response: `{payment_id, bank_line_id}`. On failure: `ROLLBACK` + raw message.

Chosen implementation variant (**API only**, decision of 2026-12-07): the MCP server exposes `pay_vat`,
which calls `POST /vatpayments/{declaration_id}/payments` — a Dolibarr ≥ 25 endpoint (PR #39088 + #40767)
performing exactly the writes above in one transaction, with triggers. No free-form SQL on the LLM side,
no PHP/SSH/DB wrapper. On the current server 24, the route not existing, the tool returns Dolibarr's own
404 relayed verbatim; the first real payment (VAT 10/2026) will therefore happen after the upgrade to
Dolibarr 25.

## 6. Verification plan without polluting production

1. **No production tests during the investigation** (respected).
2. **First real case = October 2026 VAT** (673.00 EUR, tax-authority debit 26/11/2026, ref
   `TVA1-112026-3310CA3`, account 1/CCP, PRE=3): this is the write still to be entered, used as
   end-to-end validation. November 2026 VAT (1,030.40 EUR, mid-December) will follow the same proven
   path.
3. **Dry-run**: run `pay_vat` in an explicitly rolled-back transaction (`ROLLBACK`) or on a database
   copy, then check with the read-only SELECTs of §3 that nothing was written.
4. **Post-write checks** (read-only): `llx_payment_vat` (1 row, `fk_bank` set), `llx_tva.paye=1`,
   `llx_bank` (1 negative row, `fk_type='PRE'`, `num_chq` = reference), `llx_bank_url` (2 rows), account
   1 balance decreased by 673.00.
5. **Exact rollback** (if needed): in one transaction, in reverse order:
   `DELETE FROM llx_bank_url WHERE fk_bank = <bank_line_id>;` →
   `DELETE FROM llx_bank WHERE rowid = <bank_line_id>;` →
   `DELETE FROM llx_payment_vat WHERE rowid = <payment_id>;` →
   `UPDATE llx_tva SET paye = 0 WHERE rowid = <declaration_id>;` then COMMIT.
6. **MCP server side**: until the bridge correction is deployed, all API tests are done with direct curl
   to read Dolibarr's raw error message (e.g. `Bad Request: chid field missing`), the bridge currently
   masking 400s.

## 7. Unverifiable points / assumptions

- The existence and `llx_tva.rowid` of the October 2026 CA3 declaration: not readable via the API 24 (no
  VAT route) — to be read with the §3 SELECT.
- The exact content of the 500 errors masked by the bridge on `/bankaccounts/1/lines` with `sqlfilters`:
  not readable without direct curl.
- The presence of a possible `/vatpayments` backport on the 24.0 branch: ruled out (file absent from
  `refs/heads/24.0` on 2026-12-07); to be re-checked at each 24.0.x release.
