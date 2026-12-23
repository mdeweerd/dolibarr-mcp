# TODO — steps currently in progress

Only active work lives here. Update after each completed step; purge when done (completed work is
recorded in git history and CHANGELOG.md).

## In progress

- [x] IN PROGRESS — docs English translation on branch `feat/docs-english` (stacked on
  `feat/category-filters` @ `37836df`): translate the remaining French content introduced by commit
  `434d9d7` (FR-10/FR-11 get_docs topics) to English — French keys AND values in `_SERVER_DOCS` /
  `_DOCS_TOPICS` (`documents` topic: `ref_subdir_exclusif`, `mapping_modulepart`, `montants`,
  `erreurs`, `nommmage` [sic]; `recurring_templates` topic: `tables`, `semantique_revision`,
  `lien_ui`; overview notes). KEEP: the CNIL URL, the deliberate bilingual trigger words (FR-12.2),
  typographic apostrophes in escaping tests, historical CHANGELOG quotes. Update tests asserting old
  French strings (tests/test_fr10_fr11.py). SPEC/PLAN/TODO/CHANGELOG wording handled separately.

- [x] FR-15 — native category filters + bounded pagination on branch `feat/category-filters`
  (stacked on `feat/api-throttling` @ `ee25213`): `get_members`, `get_suppliers`, `category_id`/
  `mode` on `get_customers`, `page`/`category_id` on `get_products`, `page`/`category_id`/
  `thirdparty_ids` on `get_contacts`, `category_id` on `get_projects`; refactor
  `get_thirdparties_by_category` to `/thirdparties` (one page, breaking); validation
  `1<=limit<=200`, `page>=1` (breaking: `limit=0`); existence-only `category_has_objects`; new
  `get_docs` topic `category_filters`; contacts `parent_category_id` and ticket `category_id`
  deliberately omitted (documented). Version `20261223.3`. Do NOT push or open a PR. Spec: FR-15
  in `SPECIFICATION.md`.

- [x] FR-14 — API request throttling with a fair wait-queue on branch `feat/api-throttling`:
  `mcp_api_max_concurrent` (env `MCP_API_MAX_CONCURRENT`, default `50`, `0` disables); module-level
  queue at the `DolibarrClient._make_request` choke point; CFS-style per-user `vruntime` (OAuth `sub`
  claim, `anonymous` bucket in token/STDIO); per-tool dynamic cost weight (EMA of usage share);
  aging (bounded wait); slot released on error/cancellation/backoff. Tests in
  `tests/test_throttling.py`; bump version to next `YYYYMMDD.<idx>`; CHANGELOG entry. Spec: FR-14 in
  `SPECIFICATION.md`. PRs and issues are handled separately afterwards.

- [ ] FR-9.11 — third-party category feature: `get_thirdparties_by_category` tool + `set_thirdparty_category`
  fix (resolve category object type `customer`/`supplier` instead of invalid literal `thirdparty`).
  Mocked unit tests for type resolution, read/write endpoints, invalid type/action guards, dispatch.

- [ ] FR-12 — `list_unpaid_invoices` (customer+supplier, typed filters incl. date range, minimal output),
  English trigger vocabulary in back-office tool descriptions, `fk_soc`→`socid` fallback in all
  summarize helpers. Selftests for each. One commit + one PR per FR (12.1, 12.2, 12.3).
- [ ] Bump server version to next `YYYYMMDD.<idx>` on the last FR commit.

- [ ] FR-10 — dispatcher validation for `upload_document`: ref/subdir exclusivity, modulepart mapping
  (tax→subdir, bank→subdir, supplier_invoice→ref), original Dolibarr errors surfaced as-is. Selftests for
  each refusal case.

- [ ] FR-11 — `get_docs(topic?)` topics: `overview` (default), `documents`, `recurring_templates`,
  `conventions`, French content. Selftests: unknown topic falls back to overview.

- [ ] Bump server version to `YYYYMMDD.<idx>` format (client caches the schema at connector registration;
  a deploy does not refresh it).

- [x] Upstream PR review OAuth hardening (fail closed, mandatory `OAUTH_AUDIENCE`, exclusive auth modes,
  API-key cache TTL + renew on 401/403) — done on `feat/supplier-recurring-invoice-templates` (`b113775`
  red tests, `15aa1f8` fixes). Spec: FR-5.8–FR-5.11 in `SPECIFICATION.md`.

- [x] FR-9 customer enrichment workflow (client feedback), one commit per function: 9.1 get_customers
  filters (00863e9), 9.3 update_customer allowlist doc (21ff9b8), 9.5 batch_update_customers (c618c3d),
  9.2 search_thirdparties SIREN/SIRET (66e894c), 9.4 category tagging (777bfe2), 9.8 get_docs/feedback
  (3d7037e), 9.9/9.10 raw-API logging + confirmation_reason (0bd3495). Spec: FR-9 in `SPECIFICATION.md`.

- [x] Commit `SPECIFICATION.md`, `PLAN.md` and `TODO.md` to the repository (this change).

- [x] Keep `backups/` copies of the three planning docs in sync when they are edited.

- [x] Issue #37 sub-issues on branch `feat/issue-37`, one dedicated agent + one commit each, test-first
  (integration test red, then fix, then green). Done: 5, 8, 12, 13, 2, 1, 3, 4, 6, 7. Remaining: 9 (agent
  running), 10 (fichinter), 11 (agenda events).

- [x] Every sub-issue agent loads this project's skill first (dedicated first turn), then receives the
  task on the next turn so the skill stays cached. Standing consigne in
  `.agents/skills/dolibarr-mcp-dev/docs.md`.

- [x] Every sub-issue agent PUSHES `feat/issue-37` after committing and verifies the GitHub `integration`
  run for its commit (gh run list/watch); on CI failure caused by its change, it fixes within its own
  commit and re-pushes. Consigne in the skill docs.md.

- [x] Done: local PHP+Docker integration instance documented in the project skill (`test.md`) and shared
  across agents (one instance, fixed env vars) — commit 91f000d.

- [x] Resolve the failing GitHub `integration` runs on `feat/issue-37` (runs 45912087672 and 45915075361:
  `/socialcontributions` returns 501 on the pinned Dolibarr 21.0.0) with a dedicated agent BEFORE
  treating CI-green as a completion condition. Done for sub-issue 3 tests (commit 654872c); STILL OPEN:
  test_issue37_07_document_moduleparts.py::test_tax_social_charge\_\* also hits /socialcontributions and
  fails on 21.0.0 (runs 45917159343, 45918300539) — a dedicated agent must add the same skip guard INSIDE
  the causing commit 2599928 (rebase + amend + force-push).

- [x] Every commit must be green on its own: fix each problem in the commit that introduced it.

- [x] GitHub integration workflow green is a completion condition for every sub-issue task.

- [x] `.github/workflows/integration.yml`: run the matrix on two Dolibarr versions (21.0.0 and 24.0.4)
  with a per-version cache key, one PHP install pinned to 8.3 (max of the smallest version, also
  supported by 24.0.4), both versions on the same runner when possible. GitHub-side only.

- [x] Matrix CI: DONE — integration.yml runs 21.0.0 + 24.0.4, per-version cache keys, PHP 8.3 pin, run
  45921870201 green on both legs. Finding: `/socialcontributions` exists only on upstream `develop`, in
  NO release ≤ 24.0.4, so the 4 social-contribution tests SKIP (not fail) on both legs; they activate
  automatically once a release carrying the endpoint is pinned. No separate 24.0.4 verification agent
  needed for released versions.

- [x] When all sub-issues are done: refresh the local skill and `SPECIFICATION.md`, then commit
  `.gitignore`, `SPECIFICATION.md`, `.agents/` (and the planning docs) and push `feat/issue-37`.

- [x] MCP tools for supplier recurring invoice templates (`llx_facture_fourn_rec` /
  `llx_facture_fourn_det_rec`, classes `FactureFournisseurRec` / `FactureFournisseurLigneRec`): list per
  supplier, read, and update (template title/label, `ref_supplier`, line unit prices and quantities).
  Dolibarr 21 exposes no REST endpoint for these objects (only customer templates via
  `/invoices/templates`); each generated draft copies title/label, `ref_supplier` and line
  prices/quantities from the template, and the template is editable only via the UI
  (`fourn/facture/card-rec.php`). Use case: annual rent revision (ILAT, 1 December) — the December draft
  is generated with the pre-revision amount and the template cannot be updated via the API. DONE (FR-8):
  tools call the would-be `supplierinvoices/templates` route and degrade with an actionable error where
  the endpoint is absent; no DB layer added.

- [x] OAuth2 authentication for the HTTP listener via the SmartAuth module (dolismartmaker/smartauth):
  `MCP_AUTH_MODE=oauth` is now the default access mode; access tokens (RS256 JWT) are validated against
  the issuer JWKS derived from `DOLIBARR_URL` (FR-5.4); legacy `MCP_AUTH_MODE=token` + `MCP_HTTP_TOKEN`
  kept as fallback (FR-5.5). Module `src/dolibarr_mcp/oauth.py`, tests in `tests/test_oauth.py`. Also:
  after OAuth validation the authenticated user's own `llx_user.api_key` is resolved (`GET /users/{id}`
  from the `usr:<id>` sub claim, cached) and used for API calls via the `current_oauth_api_key` context
  var (FR-5.6); `DOLIBARR_API_KEY` is then only the bootstrap key.

## Notes

- Anything not yet actionable goes to the GitHub issue tracker, not here.
- Reference FR numbers from SPECIFICATION.md when picking up work.
