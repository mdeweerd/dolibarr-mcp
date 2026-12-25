"""Professional Dolibarr MCP Server with comprehensive CRUD operations."""

# pylint: disable=duplicate-code,broad-exception-caught,import-outside-toplevel,too-few-public-methods,too-many-branches,too-many-lines,too-many-locals,too-many-statements,unused-argument,wrong-import-order

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import uvicorn
from mcp.server import NotificationOptions, Server

# Import MCP components
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ListToolsRequest,
    TextContent,
    Tool,
)

# HTTP transport imports
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

# Import our Dolibarr components
from . import __version__
from . import oauth as oauth_module
from .config import Config
from .dolibarr_client import DolibarrAPIError, DolibarrClient
from .dolibarr_client import escape_sqlfilter_value as _escape_sqlfilter
from .oauth import (
    OAuthAuthMiddleware,
    SmartAuthTokenValidator,
    current_oauth_api_key,
    current_oauth_cache_key,
    fetch_userinfo_api_key,
    invalidate_cached_api_key,
    resolve_dolibarr_api_key,
    subject_user_id,
)
from .throttle import current_tool_name

# Configure logging to stderr so it doesn't interfere with MCP protocol
logging.basicConfig(
    level=logging.WARNING,  # Reduce noise in MCP communication
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)

# Create server instance
server = Server("dolibarr-mcp", version=__version__)


def _error_result(payload: dict) -> CallToolResult:
    """Wrap an error payload so MCP clients see it as a failed tool call."""
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, indent=2))],
        isError=True,
    )


INVOICE_LIST_MAX_LIMIT = 200
# Static knowledge served by the ``get_docs`` tool (FR-9.8): wrapped endpoints, pagination limits, quirks.
_SERVER_DOCS = {
    "wrapped_endpoints": {
        "status": "get_status, test_connection, get_docs",
        "thirdparties": (
            "get_customers (client/idprof2_empty/sort/fields filters, category_id + mode), get_suppliers "
            "(mode=4 fixed, category_id), get_customer_by_id, create_customer, "
            "update_customer, batch_update_customers, delete_customer, search_customers, search_thirdparties "
            "(query/siren/siret), get_categories, get_thirdparties_by_category (one page), set_thirdparty_category"
        ),
        "products": "get_products (page + category_id), get_product_by_id, create_product, update_product, delete_product, search_products_by_ref, search_products_by_label, resolve_product_ref",
        "invoices": "get_invoices, get_invoice_by_id, create_invoice, create_invoice_draft, update_invoice, delete_invoice, add_invoice_line, update_invoice_line, delete_invoice_line, search_invoice_lines, get_invoice_payments, pay_invoice",
        "orders": "get_orders (ref filter), get_order_by_id, create_order, update_order, delete_order",
        "projects": "get_projects (ref + category_id filters), get_project_by_id, create_project, update_project, delete_project, search_projects, create_task, task timespent tools",
        "contacts": "get_contacts (page + category_id + thirdparty_ids), get_contact_by_id, create_contact, update_contact, delete_contact",
        "members": "get_members (page + category_id)",
        "users": "get_users, get_user_by_id, get_user_rights, create_user, update_user, delete_user",
        "documents": "get_documents (filename_contains filter), download_document, upload_document, delete_document",
        "tickets": "get_tickets, get_ticket_by_ref, search_tickets, create_ticket, add_ticket_message, update_ticket",
        "categories": "get_categories, get_thirdparties_by_category (one page via /thirdparties), set_thirdparty_category, category_has_objects (existence-only boolean)",
        "supplier_invoices": "get_supplier_invoices, create_supplier_invoice, supplier invoice lines/validate/pay, supplier invoice templates",
        "supplier_proposals": (
            "get_supplier_proposals, get_supplier_proposal_by_id, create_supplier_proposal, "
            "update_supplier_proposal, delete_supplier_proposal (draft only), add_supplier_proposal_line "
            "(Dolibarr 25.0.0+ only, refused with an explicit error on older instances)"
        ),
        "supplier_orders": (
            "get_supplier_orders (native status keyword filter), get_supplier_order_by_id, "
            "create_supplier_order, update_supplier_order, delete_supplier_order (draft only), "
            "add_supplier_order_line (Dolibarr 23.0.0+ only, refused with an explicit error on older "
            "instances), validate_supplier_order, approve_supplier_order, send_supplier_order "
            "(approved orders only), receive_supplier_order (sent orders only)"
        ),
        "bank": "get_bank_accounts, get_bank_lines, get_bank_line_links, create_bank_line",
        "social_contributions": "get_social_contributions, create/update_social_contribution, add_social_contribution_payment (skipped when the instance lacks the endpoint)",
        "emailing": (
            "get_email_templates, get_email_template, create_email_template, update_email_template, "
            "delete_email_template, get_mailings, get_mailing, get_mailing_targets, create_mailing, "
            "add_mailing_target, update_mailing, delete_mailing (skipped when the instance lacks the "
            "endpoints, Dolibarr >= 23), get_emailing_substitution_fields (static, no Dolibarr call)"
        ),
        "interventions": "get_interventions (ref filter), get_intervention, create_intervention, add_intervention_line",
        "agenda": "create_agenda_event, get_agenda_event",
        "dictionaries": "get_dictionary (payment_types, event_types, ...)",
        "raw_passthrough": "dolibarr_raw_api (disabled unless MCP_ENABLE_RAW_API=true)",
    },
    "pagination": {
        "default_limit": 100,
        "search_default_limit": 20,
        "invoice_list_max_limit": INVOICE_LIST_MAX_LIMIT,
        "batch_update_max_items": 200,
        "page_parameter_starts_at": 1,
        "offset": "implicit: offset = (page-1) * limit — Dolibarr takes 'page' (0-based), the tools translate the 1-based page",
        "has_more": (
            "no flag is returned; page until a page returns fewer rows than 'limit' (or a 404 empty result) "
            "— that means no more values"
        ),
        "note": "Dolibarr list endpoints number pages from 0; the tools' page parameter starts at 1 and is translated.",
    },
    "quirks": [
        "update_customer returns the FULL updated third party — verify the write without a second call; "
        "get_customer_by_id is slower than update_customer.",
        "Send SIREN/SIRET as idprof1/idprof2, never as 'siren'/'siret': the API writes llx_societe.siren/siret "
        "from the idprof properties only.",
        "Thirdparty type is 'client': 0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect (on create/update, "
        "'type' maps to customer/supplier flags instead).",
        "get_customers filters (client, idprof2_empty, sort_by/sort_order, fields) are server-side or local "
        "projections — prefer them over loading full lists.",
        "dolibarr_raw_api stays available as a fallback for operations without a typed tool; every call is "
        "logged (method + endpoint only) and a recurrent endpoint becomes the next typed tool.",
        "Search values are sanitized before going into sqlfilters: apostrophes AND parentheses become the "
        "LIKE wildcard _ — Dolibarr's parser rejects a parenthesis inside a criterion value with HTTP 400, "
        'so a query like "ACME (SARL)" must never reach it raw.',
        "To review all third parties page by page, use get_customers with sort_by='id', sort_order='asc', "
        "limit/page and a fields projection — no raw API pagination needed.",
        "Emailing: Dolibarr exposes no REST endpoint to send a mass mailing — a mailing created via "
        "create_mailing stays a draft; validate and send it from the Dolibarr Mailing UI with explicit "
        "human confirmation. Email prospecting is regulated: see the compliance note in the emailing tool "
        "descriptions (GDPR art. 6(1)(f)/13/21(2), French CPCE art. L. 34-5, CNIL rules).",
        "delete_mailing refuses a campaign with a sending trace (status 2/3 or any target status 1/2/3): "
        "traces of already-sent mailings are never deleted; update_mailing refuses an already-sent "
        "campaign too, so the record of what was sent stays authentic.",
        "get_emailing_substitution_fields documents the substitution tags (__EMAIL__, __LASTNAME__, "
        "__OTHER1__..__OTHER5__, __UNSUBSCRIBE__, ...) usable in mailings and email templates: static "
        "catalogue built from the Dolibarr source, no instance call.",
        "Supplier proposals (price requests) have no REST endpoint to validate, update or delete a line "
        "on ANY released Dolibarr, and POST /documents/upload refuses modulepart=supplier_proposal: "
        "validate, edit lines and attach files from the Dolibarr UI (or modulepart=societe on the third "
        "party). A lines array in POST /supplierproposals inserts empty lines on Dolibarr <= 24.0.x "
        "(fixed in develop only), so create_supplier_proposal never sends lines; price requests also "
        "have no validity date (expose delivery_date instead).",
        "Supplier orders: the REST POST ignores a lines array (create_supplier_order never sends "
        "lines), and neither POST {id}/makeorder nor CommandeFournisseur::commande() checks the "
        "status on Dolibarr 24.0.x and older (fixed upstream in develop only), so send_supplier_order "
        "refuses anything but an approved order and receive_supplier_order anything but a sent one; "
        "line update/delete, settodraft, refuse, cancel and the invoiced flags are 25.0+ routes with "
        "no tool here.",
    ],
}

# Topic documents served by get_docs(topic=...) (FR-11). All topic content is
# written in English (project convention).
_DOCS_TOPICS: dict[str, Any] = {
    "documents": {
        "ref_subdir_exclusive": (
            "ref and subdir are mutually exclusive: Dolibarr returns a silent HTTP 500 error when both "
            "are provided (swagger createDocumentsModel: 'subdir Only if $ref is not provided'). "
            "The MCP server validates this in the dispatcher and refuses the call with a message naming "
            "the field to remove."
        ),
        "mapping_modulepart": {
            "tax": "social contribution/tax form: subdir = the form's rowid, never ref",
            "bank": "bank line: subdir = the line id, never ref",
            "supplier_invoice": "ref = the document reference, never subdir",
        },
        "amounts": "Amounts are in euros (float), never in cents.",
        "errors": (
            "The original Dolibarr error messages (message + HTTP code) are surfaced as-is in the tool "
            "error, never replaced by a generic 'Validation failed'."
        ),
        "naming": (
            "Attached files keep their original name in Dolibarr; the original_file returned by "
            "upload_document / get_documents is used for download_document and delete_document."
        ),
    },
    "recurring_templates": {
        "tables": (
            "llx_facture_fourn_rec / llx_facture_fourn_det_rec are not exposed by any Dolibarr REST "
            "endpoint (checked on released versions: swagger without route, SupplierInvoices API class "
            "without a templates method). The MCP tools get_supplier_invoice_templates / "
            "get_supplier_invoice_template / update_supplier_invoice_template / "
            "update_supplier_invoice_template_line are the official path; they call the would-be "
            "supplierinvoices/templates route and return a structured error pointing to the UI when "
            "the endpoint is absent."
        ),
        "revision_semantics": (
            "Each generated draft copies the template's amounts at generation time; the line must be "
            "updated before generation (monthly cron)."
        ),
        "ui_link": "fourn/facture/card-rec.php?id={id} for visual verification.",
    },
    "conventions": {
        "social_contribution": (
            "One 'Cotisation/taxe sociale' (social contribution/tax) charge (account 4111) per direct "
            "debit, due at the end of the quarter, unpaid at creation."
        ),
        "supplier_invoice_link": "fourn/facture/card.php?facid={id}",
    },
    "category_filters": {
        "routing": (
            "Filter by category/tag (MCP argument category_id -> upstream 'category' parameter): "
            "get_members -> GET /members ; get_customers (category_id + mode) and get_suppliers (mode=4 "
            "fixed) -> GET /thirdparties (mode=0 + category_id is resolved client-side as an exact membership "
            "union — see mode0_join_bug / mode0_union_implementation; modes 1-4 go native) ; get_products -> "
            "GET /products ; get_contacts -> GET /contacts ; "
            "get_projects -> GET /projects ; get_thirdparties_by_category -> mode=0 union / modes 1-4 native "
            "GET /thirdparties (ONE page). The same category_id argument applies to the search variants "
            "on those endpoints: search_customers / search_thirdparties (GET /thirdparties, same mode "
            "routing), search_products_by_ref / search_products_by_label (GET /products), search_projects "
            "(GET /projects) — ANDed with their search conditions. get_tickets and search_tickets have "
            "NO native category filter. Resolve a tag label to its category_id with get_categories."
        ),
        "mode_thirdparties": (
            "Mode table for the thirdparty list tools (get_customers, get_suppliers, "
            "get_thirdparties_by_category, search_customers, search_thirdparties): mode=0 = exact membership "
            "in either thirdparty category table; mode=1 = current customers (t.client IN 1,3), mode=2 = "
            "prospects (t.client IN 2,3), mode=3 = neither (t.client=0) — modes 1-3 filter the CUSTOMER "
            "category table; mode=4 = current suppliers (t.fournisseur=1) — the SUPPLIER category table. "
            "Category membership does not imply current customer/supplier status, and vice versa."
        ),
        "mode0_join_bug": (
            "UPSTREAM BUG (Dolibarr 21.0.0/24.0.4/24.0.5, api_thirdparties.class.php::index): sending "
            "mode=0 (or omitting mode) together with category to GET /thirdparties cross-joins BOTH "
            "llx_categorie_societe and llx_categorie_fournisseur. If the supplier table is empty the query "
            "returns 0 rows (HTTP 404); if it is non-empty, rows are multiplied (pagination totals inflate, "
            "duplicate IDs). The MCP server therefore NEVER sends mode=0 + category upstream (FR-16)."
        ),
        "mode0_union_implementation": (
            "mode=0 + category_id is resolved CLIENT-SIDE as an exact membership union: member IDs are read "
            "with raw GETs to categories/{id}/objects?type=customer&onlyids=1 and type=supplier&onlyids=1 "
            "(an unknown category 404 propagates as an error; an existing empty category answers []), unioned, "
            "deduped and sorted by rowid; the requested page slices that ID list and the page rows are fetched "
            "with ONE rowid-chain GET /thirdparties call. WARNING: the two ID reads transfer EVERY matching ID "
            "unbounded (upstream exposes no limit/offset) — same warning as category_has_objects; prefer "
            "mode 1-4 (native, bounded) when the status filter is acceptable. include_total on the union path "
            "counts the candidate IDs after local filters (client/town_contains/ids), not upstream sqlfilters "
            "conditions. On native modes 1-4, an empty result with category_id set is disambiguated with a raw "
            "GET /categories/{id}: unknown category → clear error, existing category → []."
        ),
        "existence": (
            "Check that a category contains objects: prefer the related list tool with category_id, "
            "limit=1, page=1 (a single row transferred). category_has_objects(category_id, type) wraps "
            "GET /categories/{id}/objects with onlyids=1 and returns a BOOLEAN, but Dolibarr still "
            "transfers every matching ID (no limit/offset upstream): reserve it for sparsely filled "
            "categories. type = 'customer', 'supplier', 'product', 'contact', 'project', 'member' or "
            "'ticket' (thirdparty tags are the 'customer'/'supplier' families)."
        ),
        "pagination": (
            "MCP pages start at 1 and are translated to Dolibarr's 0-based page; 1 <= limit <= 200 and "
            "page >= 1 (limit=0 is rejected on these paths). Page until a short page or []. New "
            "conditions combine with the existing status/search conditions (AND)."
        ),
        "contacts_limitation": (
            "No parent_category_id on get_contacts: contact categories use the categorie_contact table "
            "and do NOT inherit the parent thirdparty's categories. Two-step recipe: 1) "
            "get_customers(category_id=...) to resolve the third parties of the category, 2) "
            "get_contacts(thirdparty_ids=[...]) with those IDs. Limits: the ID list from step 1 is "
            "unbounded (global limit/page semantics cannot be preserved without silent truncation); "
            "for contacts themselves tagged, get_contacts(category_id=...) remains native."
        ),
        "tickets_limitation": (
            "No category_id on get_tickets: the ticket list has no category join, the filter parser "
            "forbids parentheses/subqueries in criterion values, and a two-step ID list would leave the "
            "first ID read unbounded (URL length limits). Custom SQL or a custom endpoint is needed; "
            "never convert category_id into a SQL subquery."
        ),
        "sqlfilters": (
            "Further typed filters may use sqlfilters ONLY on the endpoints that support them; raw SQL "
            "stays out of the public tool API (no dolibarr_raw_api by default). Values escaped by the "
            "shared helper replace apostrophes and parentheses with the LIKE wildcard '_': this is NOT "
            "literal text preservation ('%' and '_' remain wildcards)."
        ),
    },
}

INVOICE_SORT_FIELDS = {"date": "t.datef", "ref": "t.ref", "id": "t.rowid"}
INVOICE_STATUS_LABELS = {0: "draft", 1: "unpaid", 2: "paid", 3: "cancelled"}
INVOICE_TYPE_LABELS = {0: "standard", 1: "replacement", 2: "credit_note", 3: "deposit"}
PROPOSAL_SORT_FIELDS = {"date": "t.datep", "ref": "t.ref", "id": "t.rowid"}
PROPOSAL_STATUS_LABELS = {0: "draft", 1: "validated", 2: "signed", 3: "not_signed", 4: "billed"}
PROPOSAL_STATUS_CODES = {label: code for code, label in PROPOSAL_STATUS_LABELS.items()}
# Supplier proposals have no proposal date or end-of-validity column (llx_supplier_proposal),
# so the list sorts on the creation date.
SUPPLIER_PROPOSAL_SORT_FIELDS = {"date": "t.datec", "ref": "t.ref", "id": "t.rowid"}
SUPPLIER_PROPOSAL_STATUS_LABELS = {0: "draft", 1: "validated", 2: "signed", 3: "not_signed", 4: "closed"}
SUPPLIER_PROPOSAL_STATUS_CODES = {label: code for code, label in SUPPLIER_PROPOSAL_STATUS_LABELS.items()}

# Supplier orders cover the full purchase lifecycle: the statuses are CommandeFournisseur's
# (fk_statut 0-9), and the index endpoint takes the status filter as a native keyword (draft,
# validated, approved, running, received_start, received_end, cancelled, refused) instead of the
# sqlfilters condition the other supplier endpoints need.
SUPPLIER_ORDER_SORT_FIELDS = {"date": "t.date_commande", "ref": "t.ref", "id": "t.rowid"}
SUPPLIER_ORDER_STATUS_LABELS = {
    0: "draft",
    1: "validated",
    2: "approved",
    3: "sent_to_supplier",
    4: "received_partially",
    5: "received_completely",
    6: "cancelled",
    7: "cancelled_after_order",
    9: "refused",
}
SUPPLIER_ORDER_STATUS_FILTERS = (
    "draft",
    "validated",
    "approved",
    "running",
    "received_start",
    "received_end",
    "cancelled",
    "refused",
)


def _to_iso_date(value: Any) -> str | None:
    """Convert a Dolibarr timestamp (int or numeric string) to YYYY-MM-DD.

    Dolibarr stores invoice dates as local midnight, so convert in local time:
    converting to UTC would shift dates one day back in Europe.
    """
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value)).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _summarize_invoice(invoice: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields useful to list invoices (raw objects are ~10 KB each)."""
    status = _to_int(invoice.get("status", invoice.get("statut")))
    inv_type = _to_int(invoice.get("type"))
    return {
        "id": _to_int(invoice.get("id")),
        "ref": invoice.get("ref"),
        "ref_client": invoice.get("ref_client") or None,
        "socid": _to_int(invoice.get("socid", invoice.get("fk_soc"))),
        "type": INVOICE_TYPE_LABELS.get(inv_type, inv_type) if inv_type is not None else None,
        "date": _to_iso_date(invoice.get("date")),
        "due_date": _to_iso_date(invoice.get("date_lim_reglement")),
        "total_ht": invoice.get("total_ht"),
        "total_tva": invoice.get("total_tva"),
        "total_ttc": invoice.get("total_ttc"),
        "status": INVOICE_STATUS_LABELS.get(status, status) if status is not None else None,
        "paid": str(invoice.get("paye")) == "1",
        "remain_to_pay": invoice.get("remaintopay"),
        "project_id": _to_int(invoice.get("fk_project")),
    }


def _summarize_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields useful to list commercial proposals."""
    status = _to_int(proposal.get("status", proposal.get("statut")))
    return {
        "id": _to_int(proposal.get("id")),
        "ref": proposal.get("ref"),
        "ref_client": proposal.get("ref_client") or None,
        "socid": _to_int(proposal.get("socid", proposal.get("fk_soc"))),
        "date": _to_iso_date(proposal.get("date") or proposal.get("datep")),
        "end_of_validity": _to_iso_date(proposal.get("fin_validite")),
        "total_ht": proposal.get("total_ht"),
        "total_tva": proposal.get("total_tva"),
        "total_ttc": proposal.get("total_ttc"),
        "status": PROPOSAL_STATUS_LABELS.get(status, status) if status is not None else None,
        "project_id": _to_int(proposal.get("fk_project")),
    }


def _summarize_supplier_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
    """Compact summary of a supplier proposal (price request)."""
    status = _to_int(proposal.get("status", proposal.get("statut")))
    return {
        "id": _to_int(proposal.get("id")),
        "ref": proposal.get("ref"),
        "socid": _to_int(proposal.get("socid", proposal.get("fk_soc"))),
        "date": _to_iso_date(proposal.get("date") or proposal.get("datep") or proposal.get("datec")),
        "delivery_date": _to_iso_date(proposal.get("delivery_date") or proposal.get("date_livraison")),
        "total_ht": proposal.get("total_ht"),
        "total_tva": proposal.get("total_tva"),
        "total_ttc": proposal.get("total_ttc"),
        "status": SUPPLIER_PROPOSAL_STATUS_LABELS.get(status, status) if status is not None else None,
        "project_id": _to_int(proposal.get("fk_projet") or proposal.get("fk_project")),
    }


def _summarize_supplier_order(order: dict[str, Any]) -> dict[str, Any]:
    """Compact summary of a supplier order (purchase order)."""
    status = _to_int(order.get("status", order.get("statut")))
    return {
        "id": _to_int(order.get("id")),
        "ref": order.get("ref"),
        "ref_supplier": order.get("ref_supplier") or None,
        "socid": _to_int(order.get("socid", order.get("fk_soc"))),
        "date": _to_iso_date(order.get("date_commande") or order.get("date")),
        "delivery_date": _to_iso_date(order.get("delivery_date") or order.get("date_livraison")),
        "total_ht": order.get("total_ht"),
        "total_tva": order.get("total_tva"),
        "total_ttc": order.get("total_ttc"),
        "status": SUPPLIER_ORDER_STATUS_LABELS.get(status, status) if status is not None else None,
        "project_id": _to_int(order.get("fk_project") or order.get("fk_projet")),
    }


def _summarize_supplier_invoice(invoice: dict[str, Any]) -> dict[str, Any]:
    """Compact summary of a supplier invoice, including the supplier's own ref."""
    status = _to_int(invoice.get("status", invoice.get("statut")))
    inv_type = _to_int(invoice.get("type"))
    return {
        "id": _to_int(invoice.get("id")),
        "ref": invoice.get("ref"),
        "ref_supplier": invoice.get("ref_supplier") or None,
        "socid": _to_int(invoice.get("socid", invoice.get("fk_soc"))),
        "type": INVOICE_TYPE_LABELS.get(inv_type, inv_type) if inv_type is not None else None,
        "date": _to_iso_date(invoice.get("date")),
        "due_date": _to_iso_date(invoice.get("date_lim_reglement")),
        "total_ht": invoice.get("total_ht"),
        "total_tva": invoice.get("total_tva"),
        "total_ttc": invoice.get("total_ttc"),
        "status": INVOICE_STATUS_LABELS.get(status, status) if status is not None else None,
        "paid": str(invoice.get("paye")) == "1",
        "remain_to_pay": invoice.get("remaintopay"),
    }


def _summarize_supplier_invoice_template(template: dict[str, Any]) -> dict[str, Any]:
    """Compact summary of a supplier recurring invoice template (raw objects are large)."""
    return {
        "id": _to_int(template.get("id", template.get("rowid"))),
        "ref": template.get("ref"),
        "title": template.get("title", template.get("titre")),
        "ref_supplier": template.get("ref_supplier") or None,
        "socid": _to_int(template.get("socid", template.get("fk_soc"))),
    }


def _summarize_supplier_invoice_template_line(line: dict[str, Any]) -> dict[str, Any]:
    """Compact view of a supplier recurring invoice template line."""
    return {
        "id": _to_int(line.get("id", line.get("rowid"))),
        "description": line.get("description", line.get("desc")),
        "pu_ht": line.get("pu_ht"),
        "qty": line.get("qty"),
        "tva_tx": line.get("tva_tx"),
    }


def _summarize_bank_account(account: dict[str, Any]) -> dict[str, Any]:
    """Keep only id/label/bank of a bank account (raw objects are ~10 KB each)."""
    return {
        "id": _to_int(account.get("id")),
        "label": account.get("label"),
        "bank": account.get("bank"),
    }


def _summarize_bank_line(line: dict[str, Any]) -> dict[str, Any]:
    """Compact view of a bank line for statement reconciliation (dates as YYYY-MM-DD)."""
    return {
        "rowid": line.get("rowid"),
        "datev": _to_iso_date(line.get("datev")),
        "dateo": _to_iso_date(line.get("dateo")),
        "label": line.get("label"),
        "amount": line.get("amount"),
        "num_releve": line.get("num_releve"),
        "rappro": bool(line.get("rappro")),
    }


def _summarize_social_contribution(contrib: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields useful to list social contributions (raw objects are ~10 KB each)."""
    return {
        "id": _to_int(contrib.get("id")),
        "label": contrib.get("label"),
        "type": _to_int(contrib.get("type", contrib.get("fk_type"))),
        "amount": contrib.get("amount"),
        "period": _to_int(contrib.get("period", contrib.get("perio" "de"))),
        "paid": str(contrib.get("paye")) == "1",
    }


MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
_TEXT_MIME_PREFIXES = ("text/",)
_TEXT_MIME_TYPES = ("application/xml", "application/json")


def _summarize_document(doc: dict, original_file: str | None = None) -> dict:
    """Compact view of a /documents entry, with the path download_document expects."""
    name = doc.get("relativename") or doc.get("name")
    level1 = doc.get("level1name")
    timestamp = doc.get("date")
    date_iso = None
    if isinstance(timestamp, (int, float)) or (isinstance(timestamp, str) and timestamp.isdigit()):
        date_iso = datetime.fromtimestamp(int(timestamp), timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "name": name,
        "original_file": original_file or (f"{level1}/{name}" if level1 else name),
        "size": doc.get("size"),
        "date": date_iso,
        "type": doc.get("type"),
    }


def _document_path_convention(modulepart: str) -> str:
    """How ``original_file`` paths are built for a modulepart (upload/download)."""
    if modulepart == "supplier_invoice":
        return "{id mod 10}/{floor(id/10) mod 10}/{ref}/{filename} (pass both ref and id)"
    if modulepart == "tax":
        return "{charge rowid}/{filename} (pass the social-charge rowid as 'id' or 'subdir')"
    if modulepart == "bank":
        return "{account_id}/statement/{num}/{filename} (num = statement number YYYYMM, pass as 'subdir')"
    return "{ref}/{filename}"


async def _resolve_supplier_invoice_ref_id(client: DolibarrClient, ref: str | None, obj_id: int | None):
    """Resolve the (ref, id) pair of a supplier invoice.

    The stored document path embeds the numeric id, so both are needed.
    """
    if not ref and obj_id is not None:
        invoice = await client.request("GET", f"supplierinvoices/{obj_id}")
        ref = invoice.get("ref")
    elif ref and obj_id is None:
        found = await client.get_supplier_invoices(sqlfilters=f"(t.ref:=:'{_escape_sqlfilter(ref)}')", limit=1)
        if found:
            obj_id = int(found[0]["id"])
    return ref, obj_id


def _extract_pdf_attachments(data: bytes) -> list[dict]:
    """Return files embedded in a PDF (e.g. Factur-X 'factur-x.xml')."""
    try:
        from io import BytesIO

        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - pypdf is a declared dependency
        return []
    try:
        reader = PdfReader(BytesIO(data))
        attachments = reader.attachments
    except Exception as exc:  # malformed PDF: still return the file itself
        logging.getLogger(__name__).warning("Cannot read PDF attachments: %s", exc)
        return []
    extracted = []
    for filename, contents in attachments.items():
        for blob in contents:
            entry = {"name": filename, "size": len(blob)}
            try:
                entry["text"] = blob.decode("utf-8")
            except UnicodeDecodeError:
                entry["text"] = None
                entry["note"] = "binary attachment, not returned"
            extracted.append(entry)
    return extracted


def _document_contents(downloaded: dict, modulepart: str, original_file: str, include_file: bool = True):
    """Turn a /documents/download response into MCP content blocks."""
    content_b64 = downloaded.get("content") or ""
    encoding = downloaded.get("encoding")
    mime = downloaded.get("content-type") or "application/octet-stream"
    filename = downloaded.get("filename") or original_file.rsplit("/", 1)[-1]

    raw = base64.b64decode(content_b64) if encoding == "base64" else content_b64.encode("utf-8")
    if len(raw) > MAX_DOCUMENT_BYTES:
        return _error_result(
            {
                "error": "Payload Too Large",
                "status": 413,
                "message": f"'{original_file}' is {len(raw)} bytes (limit {MAX_DOCUMENT_BYTES}).",
            }
        )

    is_pdf = mime == "application/pdf" or filename.lower().endswith(".pdf")
    is_text = mime.startswith(_TEXT_MIME_PREFIXES) or mime in _TEXT_MIME_TYPES
    embedded = _extract_pdf_attachments(raw) if is_pdf else []

    meta = {
        "filename": filename,
        "original_file": original_file,
        "content_type": mime,
        "size": len(raw),
        "embedded_files": [{k: v for k, v in e.items() if k != "text"} for e in embedded],
    }
    blocks: list = [TextContent(type="text", text=json.dumps(meta, indent=2))]
    for entry in embedded:
        if entry.get("text") is not None:
            blocks.append(
                TextContent(
                    type="text",
                    text=f"--- embedded file: {entry['name']} ---\n{entry['text']}",
                )
            )

    if include_file:
        if is_text:
            blocks.append(TextContent(type="text", text=raw.decode("utf-8", errors="replace")))
        else:
            blocks.append(
                EmbeddedResource(
                    type="resource",
                    resource=BlobResourceContents(
                        uri=f"dolibarr://documents/{modulepart}/{original_file}",  # type: ignore[arg-type]
                        mimeType=mime,
                        blob=base64.b64encode(raw).decode("ascii"),
                    ),
                )
            )
    return blocks


RAW_API_TOOL = "dolibarr_raw_api"
_WRITE_PREFIXES = (
    "create_",
    "update_",
    "delete_",
    "add_",
    "set_",
    "validate_",
    "approve_",
    "send_",
    "receive_",
    "pay_",
    "upload_",
    "batch_",
)


def is_write_tool(name: str) -> bool:
    """Return True for tools that modify data in Dolibarr."""
    return name == RAW_API_TOOL or name.startswith(_WRITE_PREFIXES)


def is_tool_allowed(name: str, config: Config) -> bool:
    """Apply read-only and raw-API policies to a tool name."""
    if name == RAW_API_TOOL and not config.mcp_enable_raw_api:
        return False
    if config.mcp_read_only and is_write_tool(name):
        return False
    return True


VAT_PAYMENT_TOOLS = frozenset({"pay_vat"})

SOCIAL_CONTRIBUTION_TOOLS = frozenset(
    {
        "get_social_contributions",
        "create_social_contribution",
        "update_social_contribution",
        "add_social_contribution_payment",
    }
)

EMAIL_TEMPLATE_TOOLS = frozenset(
    {
        "get_email_templates",
        "get_email_template",
        "create_email_template",
        "update_email_template",
        "delete_email_template",
    }
)

MAILING_TOOLS = frozenset(
    {
        "get_mailings",
        "get_mailing",
        "get_mailing_targets",
        "create_mailing",
        "add_mailing_target",
        "update_mailing",
        "delete_mailing",
    }
)

# FR-17.8: curated object_type enum of the extrafield values tools (the object_type ->
# route map lives in dolibarr_client._OBJECT_EXTRAFIELD_ROUTES). "intervention" is
# accepted on get_object_extrafields but refused by set_object_extrafields (upstream
# PUT /interventions/{id} exists only since Dolibarr 22.0.0).
EXTRAFIELD_OBJECT_TYPES = [
    "thirdparty",
    "contact",
    "product",
    "project",
    "invoice",
    "order",
    "proposal",
    "member",
    "ticket",
    "supplier_invoice",
    "supplier_order",
    "contract",
    "shipment",
    "intervention",
]

# Short compliance pointer used in the read-only emailing tool descriptions.
_EMAILING_COMPLIANCE_SHORT = (
    "Compliance: email prospecting is regulated (GDPR (EU) 2016/679 art. 6(1)(f)/13/21(2); French CPCE "
    "art. L. 34-5; CNIL B2B rules) — see the full note in create_mailing/add_mailing_target before "
    "building a recipient list."
)

# Compliance reminder appended to the emailing tool descriptions. Verified references:
# - CPCE art. L. 34-5 (Legifrance LEGIARTI000042155961): opt-in for direct marketing
#   to a personal mailbox, prior information + opt-out tolerated toward generic
#   professional (B2B) addresses.
# - GDPR (Regulation (EU) 2016/679): lawful basis art. 6(1)(f) (legitimate interest,
#   B2B), information of the data subject art. 13, right to object art. 21(2)
#   (opt-out honored immediately and durably).
# - CNIL doctrine on email prospecting (B2C vs B2B).
_EMAILING_COMPLIANCE = (
    "COMPLIANCE (email prospecting is regulated): under French law (CPCE art. L. 34-5, "
    "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000042155961), direct marketing email to a "
    "personal mailbox requires prior consent; B2B prospecting is tolerated only toward generic "
    "professional addresses (a shared or role-based company address) after informing the recipient, and "
    "every message must identify the sender and offer a working opt-out. Under GDPR (Regulation (EU) "
    "2016/679) the sending must rest on a lawful basis (art. 6(1)(f) legitimate interest for B2B), "
    "recipients must be informed of the processing and their rights (art. 13), and every objection must "
    "be honored immediately and durably (art. 21(2)). Never build a recipient list from personal "
    "mailboxes (prenom.nom@...): the CNIL treats them as personal data regardless of the domain "
    "(https://www.cnil.fr/fr/la-prospection-commerciale-par-courrier-electronique-sms-mms-et-automate-dappel). "
    "Sending is NOT exposed via this API: Dolibarr has no REST endpoint to send a mailing, so the campaign "
    "is sent from the Dolibarr UI, which requires explicit human confirmation."
)

# Static catalogue of the substitution tags usable in the emailing tools, built from the
# Dolibarr 24.0.4 source. The "mailing" recipient and tracking tags are resolved per target
# by htdocs/comm/mailing/card.php when the campaign is sent from the Dolibarr UI
# (mailing-send.php manages the same tags); every other tag comes from
# getCommonSubstitutionArray() (htdocs/core/lib/functions.lib.php). The email_template
# "object" tags depend on the record the template is sent with (its type_template) and on
# the enabled modules: a tag that does not apply stays unreplaced in the sent message.
# get_emailing_substitution_fields returns this catalogue without calling Dolibarr.
_SUBSTITUTION_USER_FIELDS = [
    {
        "tag": "__SENDEREMAIL_SIGNATURE__",
        "description": "Signature of the sender profile (falls back to the sending user signature)",
    },
    {"tag": "__USER_SIGNATURE__", "description": "Signature of the sending user"},
    {"tag": "__USER_ID__", "description": "Id of the sending user"},
    {"tag": "__USER_LOGIN__", "description": "Login of the sending user"},
    {"tag": "__USER_EMAIL__", "description": "Email of the sending user"},
    {"tag": "__USER_PHONE__", "description": "Office phone of the sending user"},
    {"tag": "__USER_PHONEPRO__", "description": "Mobile phone of the sending user (user_mobile)"},
    {"tag": "__USER_PHONEMOBILE__", "description": "Personal mobile phone of the sending user"},
    {"tag": "__USER_FAX__", "description": "Fax of the sending user"},
    {"tag": "__USER_LASTNAME__", "description": "Last name of the sending user"},
    {"tag": "__USER_FIRSTNAME__", "description": "First name of the sending user"},
    {"tag": "__USER_FULLNAME__", "description": "Full name of the sending user"},
    {"tag": "__USER_SUPERVISOR_ID__", "description": "Id of the supervisor of the sending user (0 when none)"},
    {"tag": "__USER_JOB__", "description": "Job position of the sending user"},
    {"tag": "__USER_REMOTE_IP__", "description": "IP address the sending user connects from"},
    {"tag": "__USER_VCARD_URL__", "description": "Link to the vCard of the sending user"},
]
_SUBSTITUTION_MYCOMPANY_FIELDS = [
    {"tag": "__MYCOMPANY_NAME__", "description": "Name of the company"},
    {"tag": "__MYCOMPANY_EMAIL__", "description": "Email of the company"},
    {"tag": "__MYCOMPANY_URL__", "description": "Website of the company"},
    {"tag": "__MYCOMPANY_PHONE__", "description": "Phone of the company"},
    {"tag": "__MYCOMPANY_PHONEMOBILE__", "description": "Mobile phone of the company"},
    {"tag": "__MYCOMPANY_FAX__", "description": "Fax of the company"},
    {"tag": "__MYCOMPANY_PROFID1__", "description": "First professional id of the company (idprof1)"},
    {"tag": "__MYCOMPANY_PROFID2__", "description": "Second professional id of the company (idprof2)"},
    {"tag": "__MYCOMPANY_PROFID3__", "description": "Third professional id of the company (idprof3)"},
    {"tag": "__MYCOMPANY_PROFID4__", "description": "Fourth professional id of the company (idprof4)"},
    {"tag": "__MYCOMPANY_PROFID5__", "description": "Fifth professional id of the company (idprof5)"},
    {"tag": "__MYCOMPANY_PROFID6__", "description": "Sixth professional id of the company (idprof6)"},
    {"tag": "__MYCOMPANY_PROFID7__", "description": "Seventh professional id of the company (idprof7)"},
    {"tag": "__MYCOMPANY_PROFID8__", "description": "Eighth professional id of the company (idprof8)"},
    {"tag": "__MYCOMPANY_PROFID9__", "description": "Ninth professional id of the company (idprof9)"},
    {"tag": "__MYCOMPANY_PROFID10__", "description": "Tenth professional id of the company (idprof10)"},
    {"tag": "__MYCOMPANY_CAPITAL__", "description": "Capital of the company"},
    {"tag": "__MYCOMPANY_FULLADDRESS__", "description": "Full postal address of the company"},
    {"tag": "__MYCOMPANY_ADDRESS__", "description": "Street address of the company"},
    {"tag": "__MYCOMPANY_VATNUMBER__", "description": "VAT number of the company"},
    {"tag": "__MYCOMPANY_ZIP__", "description": "Zip of the company"},
    {"tag": "__MYCOMPANY_TOWN__", "description": "Town of the company"},
    {"tag": "__MYCOMPANY_STATE__", "description": "State of the company"},
    {"tag": "__MYCOMPANY_COUNTRY__", "description": "Country label of the company"},
    {"tag": "__MYCOMPANY_COUNTRY_ID__", "description": "Country id of the company"},
    {"tag": "__MYCOMPANY_COUNTRY_CODE__", "description": "Country code of the company"},
    {"tag": "__MYCOMPANY_CURRENCY_CODE__", "description": "Currency code of the company"},
]
_EMAILING_SUBSTITUTION_CATALOG = {
    "mailing": {
        "summary": (
            "Tags resolved in the subject and body of a mass mailing when the campaign is sent from "
            "the Dolibarr Mailing UI. Recipient tags are resolved for each target at sending time; "
            "a tag that does not apply stays unreplaced in the sent message."
        ),
        "groups": [
            {
                "group": "recipient",
                "description": "Resolved from each target of the campaign.",
                "fields": [
                    {"tag": "__EMAIL__", "description": "Email of the target", "value_source": "add_mailing_target email"},
                    {
                        "tag": "__LASTNAME__",
                        "description": "Last name of the target",
                        "value_source": "add_mailing_target lastname",
                    },
                    {
                        "tag": "__FIRSTNAME__",
                        "description": "First name of the target",
                        "value_source": "add_mailing_target firstname",
                    },
                    {"tag": "__MAILTOEMAIL__", "description": "mailto: HTML link built from the target email"},
                    {
                        "tag": "__OTHER1__",
                        "description": "First extra value of the target (other split on ';', KEY=VALUE keeps VALUE)",
                        "value_source": "add_mailing_target other",
                    },
                    {
                        "tag": "__OTHER2__",
                        "description": "Second extra value of the target (other split on ';', KEY=VALUE keeps VALUE)",
                        "value_source": "add_mailing_target other",
                    },
                    {
                        "tag": "__OTHER3__",
                        "description": "Third extra value of the target (other split on ';', KEY=VALUE keeps VALUE)",
                        "value_source": "add_mailing_target other",
                    },
                    {
                        "tag": "__OTHER4__",
                        "description": "Fourth extra value of the target (other split on ';', KEY=VALUE keeps VALUE)",
                        "value_source": "add_mailing_target other",
                    },
                    {
                        "tag": "__OTHER5__",
                        "description": "Fifth extra value of the target (other split on ';', KEY=VALUE keeps VALUE)",
                        "value_source": "add_mailing_target other",
                    },
                    {
                        "tag": "__ID__",
                        "description": "Id of the record the target was created from (thirdparty, contact, member), empty without source",
                    },
                    {
                        "tag": "__THIRDPARTY_CUSTOMER_CODE__",
                        "description": "Customer code when the target was created from a thirdparty, empty otherwise",
                    },
                ],
            },
            {
                "group": "tracking",
                "description": "Links and pixel appended by Dolibarr at sending time.",
                "fields": [
                    {"tag": "__UNSUBSCRIBE__", "description": "Unsubscribe HTML link of the target (public emailing page)"},
                    {
                        "tag": "__UNSUBSCRIBE_URL__",
                        "description": "Raw unsubscribe URL of the target (also added to the List-Unsubscribe header)",
                    },
                    {"tag": "__CHECK_READ__", "description": "Invisible 1x1 pixel counting the opens of the message"},
                ],
            },
            {
                "group": "sending user",
                "description": "Resolved from the Dolibarr user who sends the campaign.",
                "fields": _SUBSTITUTION_USER_FIELDS,
            },
            {
                "group": "company",
                "description": "Resolved from the Dolibarr company record (MyCompany setup).",
                "fields": _SUBSTITUTION_MYCOMPANY_FIELDS,
            },
        ],
    },
    "email_template": {
        "summary": (
            "Tags resolved in the topic and content of an email template (c_email_templates) when "
            "Dolibarr sends it, for example when sending a document by email. The sending user and "
            "company groups are always resolved; the object tags depend on the record the template "
            "is sent with (its type_template) and on the enabled modules, so a tag that does not "
            "apply stays unreplaced in the sent message."
        ),
        "groups": [
            {
                "group": "sending user",
                "description": "Resolved from the Dolibarr user who sends the message.",
                "fields": _SUBSTITUTION_USER_FIELDS,
            },
            {
                "group": "company",
                "description": "Resolved from the Dolibarr company record (MyCompany setup).",
                "fields": _SUBSTITUTION_MYCOMPANY_FIELDS,
            },
            {
                "group": "object",
                "description": "Resolved from the record the template is sent with (its type_template).",
                "fields": [
                    {"tag": "__ID__", "description": "Id of the record"},
                    {"tag": "__REF__", "description": "Reference of the record"},
                    {"tag": "__NEWREF__", "description": "New reference of the record (when renumbering)"},
                    {"tag": "__LABEL__", "description": "Label (or title) of the record"},
                    {"tag": "__REF_CLIENT__", "description": "Customer reference of the record"},
                    {"tag": "__REF_SUPPLIER__", "description": "Supplier reference of the record"},
                    {"tag": "__NOTE_PUBLIC__", "description": "Public note of the record"},
                    {"tag": "__NOTE_PRIVATE__", "description": "Private note of the record"},
                    {
                        "tag": "__EXTRAFIELD_XXX__",
                        "description": "Extrafield value of the record, XXX replaced with the extrafield name",
                    },
                ],
            },
            {
                "group": "thirdparty",
                "description": "Resolved from the thirdparty linked to the record.",
                "fields": [
                    {"tag": "__THIRDPARTY_ID__", "description": "Id of the thirdparty"},
                    {"tag": "__THIRDPARTY_NAME__", "description": "Name of the thirdparty"},
                    {"tag": "__THIRDPARTY_NAME_ALIAS__", "description": "Name alias of the thirdparty"},
                    {"tag": "__THIRDPARTY_CODE_CLIENT__", "description": "Customer code of the thirdparty"},
                    {"tag": "__THIRDPARTY_CODE_FOURNISSEUR__", "description": "Supplier code of the thirdparty"},
                    {"tag": "__THIRDPARTY_EMAIL__", "description": "Email of the thirdparty"},
                    {"tag": "__THIRDPARTY_EMAIL_URLENCODED__", "description": "Email of the thirdparty, URL encoded"},
                    {"tag": "__THIRDPARTY_URL__", "description": "Website of the thirdparty"},
                    {"tag": "__THIRDPARTY_URL_URLENCODED__", "description": "Website of the thirdparty, URL encoded"},
                    {"tag": "__THIRDPARTY_PHONE__", "description": "Phone of the thirdparty"},
                    {"tag": "__THIRDPARTY_FAX__", "description": "Fax of the thirdparty"},
                    {"tag": "__THIRDPARTY_ADDRESS__", "description": "Street address of the thirdparty"},
                    {"tag": "__THIRDPARTY_ZIP__", "description": "Zip of the thirdparty"},
                    {"tag": "__THIRDPARTY_TOWN__", "description": "Town of the thirdparty"},
                    {"tag": "__THIRDPARTY_STATE__", "description": "State of the thirdparty"},
                    {"tag": "__THIRDPARTY_IDPROF1__", "description": "First professional id of the thirdparty (idprof1)"},
                    {"tag": "__THIRDPARTY_IDPROF2__", "description": "Second professional id of the thirdparty (idprof2)"},
                    {"tag": "__THIRDPARTY_IDPROF3__", "description": "Third professional id of the thirdparty (idprof3)"},
                    {"tag": "__THIRDPARTY_IDPROF4__", "description": "Fourth professional id of the thirdparty (idprof4)"},
                    {"tag": "__THIRDPARTY_IDPROF5__", "description": "Fifth professional id of the thirdparty (idprof5)"},
                    {"tag": "__THIRDPARTY_IDPROF6__", "description": "Sixth professional id of the thirdparty (idprof6)"},
                    {"tag": "__THIRDPARTY_IDPROF7__", "description": "Seventh professional id of the thirdparty (idprof7)"},
                    {"tag": "__THIRDPARTY_IDPROF8__", "description": "Eighth professional id of the thirdparty (idprof8)"},
                    {"tag": "__THIRDPARTY_IDPROF9__", "description": "Ninth professional id of the thirdparty (idprof9)"},
                    {"tag": "__THIRDPARTY_IDPROF10__", "description": "Tenth professional id of the thirdparty (idprof10)"},
                    {"tag": "__THIRDPARTY_TVAINTRA__", "description": "Intracom VAT number of the thirdparty"},
                    {"tag": "__THIRDPARTY_NOTE_PUBLIC__", "description": "Public note of the thirdparty"},
                    {"tag": "__THIRDPARTY_NOTE_PRIVATE__", "description": "Private note of the thirdparty"},
                ],
            },
            {
                "group": "module",
                "description": "Resolved only when the module is enabled and the record type matches (other module tags exist in the Dolibarr source).",
                "fields": [
                    {"tag": "__PROJECT_ID__", "description": "Id of the project linked to the record (module Project)"},
                    {"tag": "__PROJECT_REF__", "description": "Reference of the project linked to the record (module Project)"},
                    {"tag": "__PROJECT_NAME__", "description": "Name of the project linked to the record (module Project)"},
                    {"tag": "__MEMBER_ID__", "description": "Id of the member (module Membership)"},
                    {"tag": "__MEMBER_TITLE__", "description": "Civility of the member (module Membership)"},
                    {"tag": "__MEMBER_FIRSTNAME__", "description": "First name of the member (module Membership)"},
                    {"tag": "__MEMBER_LASTNAME__", "description": "Last name of the member (module Membership)"},
                    {"tag": "__MEMBER_FULLNAME__", "description": "Full name of the member (module Membership)"},
                    {"tag": "__MEMBER_COMPANY__", "description": "Company of the member (module Membership)"},
                    {"tag": "__MEMBER_ADDRESS__", "description": "Address of the member (module Membership)"},
                    {
                        "tag": "__MEMBER_USER_LOGIN_INFORMATION__",
                        "description": "Login and password of the member portal account (module Membership)",
                    },
                    {"tag": "__ONLINE_PAYMENT_URL__", "description": "URL to pay the record online (module OnlinePayment)"},
                    {
                        "tag": "__ONLINE_PAYMENT_TEXT_AND_URL__",
                        "description": "Text and URL to pay the record online (module OnlinePayment)",
                    },
                    {
                        "tag": "__DIRECTDOWNLOAD_URL_PROPOSAL__",
                        "description": "Direct download link of the proposal (module DocumentGeneration)",
                    },
                    {
                        "tag": "__DIRECTDOWNLOAD_URL_ORDER__",
                        "description": "Direct download link of the customer order (module DocumentGeneration)",
                    },
                    {
                        "tag": "__DIRECTDOWNLOAD_URL_INVOICE__",
                        "description": "Direct download link of the invoice (module DocumentGeneration)",
                    },
                    {
                        "tag": "__DIRECTDOWNLOAD_URL_CONTRACT__",
                        "description": "Direct download link of the contract (module DocumentGeneration)",
                    },
                    {
                        "tag": "__DIRECTDOWNLOAD_URL_SUPPLIER_PROPOSAL__",
                        "description": "Direct download link of the supplier proposal (module DocumentGeneration)",
                    },
                    {
                        "tag": "__DIRECTDOWNLOAD_URL_SUPPLIER_ORDER__",
                        "description": "Direct download link of the supplier order (module DocumentGeneration)",
                    },
                    {
                        "tag": "__DIRECTDOWNLOAD_URL_SUPPLIER_INVOICE__",
                        "description": "Direct download link of the supplier invoice (module DocumentGeneration)",
                    },
                ],
            },
        ],
    },
}

# Probe results are cached for 6 hours: endpoint -> (monotonic timestamp, available).
CAPABILITY_CACHE_TTL_SECONDS = 6 * 3600
_capability_cache: dict[str, tuple[float, bool]] = {}


async def _endpoint_available(endpoint: str, *, no_cache: bool = False) -> bool:
    """Probe whether a Dolibarr endpoint exists on the configured instance.

    A 404 or 501 means the API class is not shipped/active (e.g. /socialcontributions
    before Dolibarr 25) and the endpoint is reported unavailable. Any other error is
    treated as available (fail open) so transient failures never hide tools. Results
    are cached for CAPABILITY_CACHE_TTL_SECONDS unless ``no_cache`` is set.
    """
    now = time.monotonic()
    if not no_cache:
        cached = _capability_cache.get(endpoint)
        if cached is not None and now - cached[0] < CAPABILITY_CACHE_TTL_SECONDS:
            return cached[1]
    available = True
    try:
        async with DolibarrClient(Config()) as client:
            await client.request("GET", endpoint, params={"limit": 1})
    except DolibarrAPIError as exc:
        if exc.status_code in (404, 501):
            available = False
    _capability_cache[endpoint] = (now, available)
    return available


_DOLIBARR_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


async def _dolibarr_version(client: DolibarrClient) -> tuple[int, ...] | None:
    """Parse the instance's Dolibarr version as an int tuple, None when unreadable."""
    try:
        status = await client.get_status()
    except DolibarrAPIError:
        return None
    raw = None
    if isinstance(status, dict):
        success = status.get("success")
        if isinstance(success, dict):
            raw = success.get("dolibarr_version")
        if raw is None:
            raw = status.get("dolibarr_version")
    if not isinstance(raw, str):
        return None
    match = _DOLIBARR_VERSION_RE.match(raw.strip())
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


@server.list_tools()
async def handle_list_tools(request: ListToolsRequest):
    """List the tools allowed by the current configuration.

    Tools whose Dolibarr endpoint does not exist on the instance (probed once, cached
    6 hours) are hidden. The MCP spec only defines ``cursor`` on ``tools/list``, but
    ``_meta`` accepts arbitrary keys: pass ``_meta: {"no-cache": true}`` to bypass the
    capability cache and re-probe.
    """
    config = Config()
    meta = request.params.meta if request is not None and request.params else None
    no_cache = bool((meta.model_extra or {}).get("no-cache", False)) if meta else False
    tools = [tool for tool in _all_tools() if is_tool_allowed(tool.name, config)]
    if not await _endpoint_available("socialcontributions", no_cache=no_cache):
        tools = [tool for tool in tools if tool.name not in SOCIAL_CONTRIBUTION_TOOLS]
    if not await _endpoint_available("vatpayments", no_cache=no_cache):
        tools = [tool for tool in tools if tool.name not in VAT_PAYMENT_TOOLS]
    if not await _endpoint_available("emailtemplates", no_cache=no_cache):
        tools = [tool for tool in tools if tool.name not in EMAIL_TEMPLATE_TOOLS]
    if not await _endpoint_available("mailings", no_cache=no_cache):
        tools = [tool for tool in tools if tool.name not in MAILING_TOOLS]
    return tools


def _all_tools():
    """Full catalogue of tools, before policy filtering."""
    return [
        # System & Info
        Tool(
            name="test_connection",
            description="Test Dolibarr API connection",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        Tool(
            name="get_status",
            description="Get Dolibarr system status and version information",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        Tool(
            name="get_dictionary",
            description=(
                "Get a Dolibarr setup dictionary (e.g. 'payment_types' for payment modes, "
                "'event_types' for agenda event types). Returns one row per entry with its "
                "instance-specific numeric 'id', its stable 'code' and its 'label'. Use this to "
                "resolve codes like 'VIR' or 'AC_TEL' to the numeric ids this instance uses, "
                "instead of hardcoding ids."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Dictionary name, e.g. 'payment_types' or 'event_types'",
                    },
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_docs",
            description=(
                "Server-served knowledge: Dolibarr version, the table of wrapped endpoints, pagination limits and "
                "known quirks (e.g. update_customer returns the full updated third party; send SIREN/SIRET as "
                "idprof1/idprof2, not 'siren'/'siret'). Optional 'topic' selects a focused document: "
                "'overview' (default, lists all topics), 'documents' (upload contract: ref/subdir exclusivity, "
                "modulepart mapping), 'recurring_templates' (supplier recurring invoice templates semantics), "
                "'conventions' (business conventions), 'category_filters' (category/tag routing table, mode "
                "semantics, existence checks, pagination rules, contact and ticket limitations). Call this "
                "to understand the tool surface instead of exploring the raw API."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "enum": ["overview", "documents", "recurring_templates", "conventions", "category_filters"],
                        "description": "Topic to return (default: 'overview'). Unknown values fall back to 'overview'.",
                        "default": "overview",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="feedback",
            description=(
                "Report a difficulty, a missing tool or an unclear parameter. Journaled server-side as ONE JSON "
                "line; only 'tool' and 'message' are kept, no other field is logged. Example: {\"tool\": "
                '"get_customers", "message": "needed a filter for records without SIRET"}. Recurrent raw-API '
                "usage reported here becomes the next typed tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "What was hard, missing or unclear (max 2000 characters)",
                        "maxLength": 2000,
                    },
                    "tool": {"type": "string", "description": "Tool concerned, if any"},
                },
                "required": ["message"],
                "additionalProperties": False,
            },
        ),
        # Search Tools
        Tool(
            name="search_products_by_ref",
            description=(
                "Search products by (partial) reference. Use this when a product reference appears in the text "
                "but may be incomplete or slightly uncertain. This tool returns a small, filtered list and should "
                "be preferred over get_products for any kind of lookup by reference. Optional category_id "
                "restricts the search to a product category/tag (native upstream 'category' filter, ANDed with "
                "the reference condition)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ref_prefix": {
                        "type": "string",
                        "description": "Prefix of the product reference",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results, 1-200",
                        "default": 20,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — native upstream 'category' filter on GET /products; see get_categories",
                    },
                },
                "required": ["ref_prefix"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="search_customers",
            description=(
                "Search customers/third parties by name or alias. Use this whenever you need to find a customer "
                "from a name in text instead of loading a full list. Pay attention to legal suffixes and exact matches "
                "(e.g. 'GmbH' vs 'OG', 'Inc', etc.). Do not use get_customers for name-based search. Optional "
                "category_id restricts the search to a category/tag, ANDed with the name condition: with mode 1-4 "
                "the native upstream category+mode filter is used; with mode=0 (default) the exact membership "
                "union is resolved client-side (the native upstream mode=0 category join is broken) and the name "
                "condition is ANDed into every upstream row fetch. 'mode' without category_id passes through "
                "natively (0=no status filter, 1=current customers, 2=prospects, 3=neither, 4=suppliers)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search term for name or alias",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results, 1-200",
                        "default": 20,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — see get_categories; combined with mode (see description)",
                    },
                    "mode": {
                        "type": "integer",
                        "enum": [0, 1, 2, 3, 4],
                        "description": (
                            "Thirdparty list mode (default: 0): 0=exact category membership (client-side union when "
                            "category_id is set), 1=current customers, 2=prospects, 3=neither, 4=current suppliers"
                        ),
                        "default": 0,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="search_thirdparties",
            description=(
                "Search third parties by name/alias, SIREN or SIRET — including supplier-only companies that "
                "search_customers may not reach. At least one of query/siren/siret is required. Example for "
                'deduplication before creating a record: {"siren": "123456789"} or {"siret": '
                '"12345678900012"} match exactly on idprof1/idprof2. Use kind to restrict the classification: '
                "'customer', 'supplier' or 'any' (default). Apostrophes in the query are matched "
                'via a single-character wildcard, so "O\'BRIEN" matches "O\'BRIEN". Optional category_id '
                "restricts the search to a category/tag, ANDed with the other conditions: with mode 1-4 the "
                "native upstream category+mode filter is used; with mode=0 (default) the exact membership union "
                "is resolved client-side (the native upstream mode=0 category join is broken). 'mode' without "
                "category_id passes through natively (0=no status filter, 1=current customers, 2=prospects, "
                "3=neither, 4=suppliers)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search term for name or alias",
                    },
                    "siren": {
                        "type": "string",
                        "description": "Exact SIREN (9 digits) to look up — sent as sqlfilters on the t.siren column (the DB column behind the idprof1 API property)",
                    },
                    "siret": {
                        "type": "string",
                        "description": "Exact SIRET (14 digits) to look up — sent as sqlfilters on the t.siret column (the DB column behind the idprof2 API property)",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["customer", "supplier", "any"],
                        "description": "Third-party classification to search (default: any)",
                        "default": "any",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results, 1-200",
                        "default": 20,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — see get_categories; combined with mode (see description)",
                    },
                    "mode": {
                        "type": "integer",
                        "enum": [0, 1, 2, 3, 4],
                        "description": (
                            "Thirdparty list mode (default: 0): 0=exact category membership (client-side union when "
                            "category_id is set), 1=current customers, 2=prospects, 3=neither, 4=current suppliers"
                        ),
                        "default": 0,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="search_products_by_label",
            description=(
                "Search products by label/description text. Use this when you only know the human-readable product "
                "name or part of it. Prefer this over get_products for any label-based lookup to keep result sets small. "
                "Optional category_id restricts the search to a product category/tag (native upstream 'category' "
                "filter, ANDed with the label condition)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "label_search": {
                        "type": "string",
                        "description": "Search term in product label",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results, 1-200",
                        "default": 20,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — native upstream 'category' filter on GET /products; see get_categories",
                    },
                },
                "required": ["label_search"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="search_invoice_lines",
            description=(
                "Search invoice LINES (customer and/or supplier invoices) by description text, e.g. to find "
                "purchases. match='contains' (default) is a case-insensitive substring match on the line "
                "description, match='exact' requires the full description to equal the query. Dolibarr has no "
                "global line search: the most recent invoices (up to max_invoices per type) are scanned and the "
                "scan stops after 'limit' matches. Each result carries invoice_ref/invoice_id/socid to trace "
                "the purchase back."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Text to look for in the invoice line description"},
                    "match": {
                        "type": "string",
                        "enum": ["contains", "exact"],
                        "description": "'contains' = substring match (approximate), 'exact' = full description match",
                        "default": "contains",
                    },
                    "invoice_type": {
                        "type": "string",
                        "enum": ["customer", "supplier", "any"],
                        "description": "Which invoices to scan (default: any = both)",
                        "default": "any",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of matching lines returned (default: 20)",
                        "default": 20,
                    },
                    "max_invoices": {
                        "type": "integer",
                        "description": "Maximum number of invoices scanned per type (default: 100)",
                        "default": 100,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="resolve_product_ref",
            description=(
                "Resolve an exact product reference (ref) to a single product. Use this only when the exact reference "
                "string is known and you need a deterministic mapping to a product ID before creating orders or invoices. "
                "Returns a structured result with status 'ok', 'not_found', or 'ambiguous'. Do not use this for fuzzy search."
            ),
            inputSchema={
                "type": "object",
                "properties": {"ref": {"type": "string", "description": "Exact product reference"}},
                "required": ["ref"],
                "additionalProperties": False,
            },
        ),
        # User Management CRUD
        Tool(
            name="get_users",
            description=(
                "Get an unfiltered paginated list of users from Dolibarr. "
                "Use this only when you explicitly need a page of users for inspection or debugging. "
                "Do not use this tool to search by name, login or email (there is no server-side filter here)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of users to return (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_user_by_id",
            description=(
                "Get the details of exactly one user by numeric ID. "
                "Use this only when you already know the internal Dolibarr user_id. "
                "Do not pass login, email or name here."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {
                        "type": "integer",
                        "description": "Exact numeric Dolibarr user ID (not login, not email).",
                    }
                },
                "required": ["user_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_user_rights",
            description=(
                "Diagnose Dolibarr 403 rights errors by inspecting user permissions. "
                "Omit user_id to check the authenticated API user via users/info; "
                "provide a numeric user_id to check a specific user via users/{id}. "
                "Permissions are included with includepermissions=1. "
                "A 403 means the API user lacks the required Dolibarr read right."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {
                        "type": "integer",
                        "description": "Optional numeric Dolibarr user ID. Omit to check the authenticated API user.",
                    }
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_user",
            description="Create a new user",
            inputSchema={
                "type": "object",
                "properties": {
                    "login": {"type": "string", "description": "User login"},
                    "lastname": {"type": "string", "description": "Last name"},
                    "firstname": {"type": "string", "description": "First name"},
                    "email": {"type": "string", "description": "Email address"},
                    "password": {"type": "string", "description": "Password"},
                    "admin": {
                        "type": "integer",
                        "description": "Admin level (0=No, 1=Yes)",
                        "default": 0,
                    },
                },
                "required": ["login", "lastname"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_user",
            description="Update an existing user",
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "integer", "description": "User ID to update"},
                    "login": {"type": "string", "description": "User login"},
                    "lastname": {"type": "string", "description": "Last name"},
                    "firstname": {"type": "string", "description": "First name"},
                    "email": {"type": "string", "description": "Email address"},
                    "admin": {
                        "type": "integer",
                        "description": "Admin level (0=No, 1=Yes)",
                    },
                },
                "required": ["user_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_user",
            description="Delete a user",
            inputSchema={
                "type": "object",
                "properties": {"user_id": {"type": "integer", "description": "User ID to delete"}},
                "required": ["user_id"],
                "additionalProperties": False,
            },
        ),
        # Customer/Third Party Management CRUD
        Tool(
            name="get_customers",
            description=(
                "Get a paginated list of customers/third parties from Dolibarr with server-side filters. "
                "All parameters are optional (defaults: limit=100, page=1, mode=0); page until a short page "
                'or [] means no more rows. Example: {"client": 0, "idprof2_empty": true, "sort_by": "id", '
                '"fields": ["id", "name", "idprof2"]} lists type-0 records still missing their SIRET, '
                "smallest id first, returning only id/name/idprof2. 'client' is the thirdparty type: 0=Other, "
                "1=Customer, 2=Prospect, 3=Customer+Prospect. 'idprof2_empty' keeps rows whose SIRET (idprof2) "
                "is empty. Use category_id when the user asks for customers/third parties of a category or tag "
                "(resolve the tag label with get_categories). 'mode' qualifies the list: 0=exact membership in "
                "either thirdparty category table (default; resolved CLIENT-SIDE as a union over both category "
                "tables because the native upstream mode=0 category join is broken on Dolibarr 21/24 — the two "
                "ID reads transfer every matching ID unbounded), 1=current customers (customer table), "
                "2=prospects (customer table), 3=neither customer nor prospect (customer table), 4=current "
                "suppliers (supplier table) — modes 1-3 filter the CUSTOMER category table, mode 4 the SUPPLIER "
                "table, and membership is NOT current status. With category_id, an empty result distinguishes "
                "an unknown category (error) from an empty one ([]). 'include_total=true' returns "
                '{"total", "page", "limit", "items"} instead of a bare list; it cannot be combined with '
                "town_contains (total unknown without a full scan). "
                "DO NOT use this tool to search by name or SIREN/SIRET (use search_customers / search_thirdparties)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of customers to return (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "client": {
                        "type": "integer",
                        "enum": [0, 1, 2, 3],
                        "description": "Filter on thirdparty type (llx_societe.client): 0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect",
                    },
                    "idprof2_empty": {
                        "type": "boolean",
                        "description": "If true, only return third parties whose SIRET (idprof2) is empty (NULL or '') — records still missing their SIRET",
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["id", "name", "client"],
                        "description": "Sort field, sent server-side: id=t.rowid, name=t.nom, client=t.client",
                    },
                    "sort_order": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "description": "Sort order (default: asc)",
                        "default": "asc",
                    },
                    "fields": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": [
                                "id",
                                "ref",
                                "name",
                                "address",
                                "zip",
                                "town",
                                "client",
                                "status",
                                "email",
                                "phone",
                                "code_client",
                                "idprof1",
                                "idprof2",
                            ],
                        },
                        "description": "Optional allowlist of fields to return per row (applied locally after fetching, to keep responses small)",
                    },
                    "town_contains": {
                        "type": "string",
                        "description": (
                            "Local case-insensitive substring filter on the town/city — the only way to find "
                            "literal special characters ('(', '%', quotes) that SQL LIKE cannot match. When set, "
                            "the tool paginates internally until 'limit' matches are found; 'page' is ignored. "
                            'Example: {"town_contains": "("} lists all third parties whose town contains a parenthesis.'
                        ),
                    },
                    "ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": (
                            "Optional list of customer IDs to re-read in ONE call (server-side filter on t.rowid). "
                            'Example: {"ids": [12, 13, 42]} — use this instead of one get_customer_by_id per record.'
                        ),
                    },
                    "category_id": {
                        "type": "integer",
                        "description": (
                            "Optional category (tag) ID — see get_categories to resolve a tag label. With mode=0 "
                            "the membership union is resolved client-side; with modes 1-4 the native upstream "
                            "'category' filter is used. Combines with the other filters (AND)."
                        ),
                    },
                    "mode": {
                        "type": "integer",
                        "enum": [0, 1, 2, 3, 4],
                        "description": (
                            "Thirdparty list mode (default: 0): 0=exact membership in either thirdparty category "
                            "table (client-side union — the native upstream mode=0 category join is broken), "
                            "1=current customers (t.client IN 1,3, customer table), 2=prospects (t.client IN 2,3, "
                            "customer table), 3=neither (t.client=0, customer table), 4=current suppliers "
                            "(t.fournisseur=1, supplier table). Membership is not current customer/supplier status."
                        ),
                        "default": 0,
                    },
                    "include_total": {
                        "type": "boolean",
                        "description": (
                            'If true, return {"total", "page", "limit", "items"} instead of a bare list. '
                            "Cannot be combined with town_contains (total unknown without a full scan)."
                        ),
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_suppliers",
            description=(
                "Get a paginated list of suppliers from Dolibarr (GET /thirdparties with mode=4 FIXED: current "
                "suppliers only, t.fournisseur=1). All parameters are optional (defaults: limit=100, page=1); "
                "page until a short page or [] means no more rows. Use category_id when the user asks for "
                "suppliers of a category or tag (resolve the tag label with get_categories): with mode=4 the "
                "category is matched in the supplier category table only — category membership is not the same "
                "as current supplier status; an empty result distinguishes an unknown category (error) from an "
                'empty one ([]). \'include_total=true\' returns {"total", "page", "limit", "items"}. '
                'Example: {"category_id": 7, "limit": 50}.'
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of suppliers to return, 1-200 (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — native upstream 'category' filter; see get_categories",
                    },
                    "include_total": {
                        "type": "boolean",
                        "description": 'If true, return {"total", "page", "limit", "items"} instead of a bare list.',
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_members",
            description=(
                "Get a paginated list of members (adherents) from Dolibarr (GET /members). All parameters are "
                "optional (defaults: limit=100, page=1); page until a short page or [] means no more rows. Use "
                "category_id when the user asks for members of a category or tag (resolve the tag label with "
                'get_categories type=\'member\'). Example: {"category_id": 3, "limit": 50}.'
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of members to return, 1-200 (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — native upstream 'category' filter on GET /members; see get_categories",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_customer_by_id",
            description=(
                "Get the details of exactly one customer by numeric ID. "
                "Use this only when you already know the internal Dolibarr customer_id. "
                "Do not pass name or email here."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Exact numeric Dolibarr customer ID (not name).",
                    }
                },
                "required": ["customer_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_customer",
            description="Create a new customer/third party",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Customer name"},
                    "email": {"type": "string", "description": "Email address"},
                    "phone": {"type": "string", "description": "Phone number"},
                    "address": {"type": "string", "description": "Customer address"},
                    "town": {"type": "string", "description": "City/Town"},
                    "zip": {"type": "string", "description": "Postal code"},
                    "country_id": {
                        "type": "integer",
                        "description": "Country ID (default: 1)",
                        "default": 1,
                    },
                    "type": {
                        "type": "integer",
                        "description": "Customer type (1=Customer, 2=Supplier, 3=Both)",
                        "default": 1,
                    },
                    "status": {
                        "type": "integer",
                        "description": "Status (1=Active, 0=Inactive)",
                        "default": 1,
                    },
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_customer",
            description=(
                "Update an existing customer/third party. Only customer_id is required; every other argument is "
                'optional and only the sent fields are updated. Example: {"customer_id": 42, "zip": "20200", '
                '"town": "Bastia"} fixes a postal code/city. Correctable fields: name, email, phone, address, '
                "zip, town, status (1=Active, 0=Inactive), client (thirdparty type: 0=Other, 1=Customer, 2=Prospect, "
                "3=Customer+Prospect), idprof1 (SIREN), idprof2 (SIRET), idprof3 (APE/NAF), idprof4-6, note_private, "
                "note_public. The call returns the FULL updated third party, so the result can be verified without a second call."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Customer ID to update",
                    },
                    "name": {"type": "string", "description": "Customer name"},
                    "email": {"type": "string", "description": "Email address"},
                    "phone": {"type": "string", "description": "Phone number"},
                    "address": {"type": "string", "description": "Customer address"},
                    "town": {"type": "string", "description": "City/Town"},
                    "zip": {"type": "string", "description": "Postal code"},
                    "status": {
                        "type": "integer",
                        "description": "Status (1=Active, 0=Inactive)",
                    },
                    "idprof1": {
                        "type": "string",
                        "description": "Professional ID 1 (e.g. SIREN in France). Must be sent as idprof1, not 'siren': the API writes llx_societe.siren from the idprof1 property only",
                    },
                    "idprof2": {
                        "type": "string",
                        "description": "Professional ID 2 (e.g. SIRET in France). Must be sent as idprof2, not 'siret'",
                    },
                    "idprof3": {
                        "type": "string",
                        "description": "Professional ID 3 (e.g. APE/NAF code in France)",
                    },
                    "idprof4": {"type": "string", "description": "Professional ID 4"},
                    "idprof5": {"type": "string", "description": "Professional ID 5"},
                    "idprof6": {"type": "string", "description": "Professional ID 6"},
                    "client": {
                        "type": "integer",
                        "description": "Thirdparty type: 0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect (llx_societe.client). Send as 'client', not 'type': 'type' maps to customer/supplier.",
                    },
                    "note_private": {
                        "type": "string",
                        "description": "Private/internal note (llx_societe.note_private)",
                    },
                    "note_public": {
                        "type": "string",
                        "description": "Public note (llx_societe.note_public), printed on documents",
                    },
                },
                "required": ["customer_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="batch_update_customers",
            description=(
                "Update several customers in ONE call; returns one result entry per record. "
                'Input: items = list of {customer_id, ...fields to update}. Example: {"items": '
                '[{"customer_id": 12, "idprof1": "123456789", "idprof2": "12345678900012"}, '
                '{"customer_id": 13, "client": 1}]}. Allowed fields per item (same allowlist as '
                "update_customer): name, email, phone, address, zip, town, status, client (0=Other, "
                "1=Customer, 2=Prospect, 3=Customer+Prospect), idprof1 (SIREN), idprof2 (SIRET), idprof3-6, "
                "note_private, note_public. "
                "Unknown fields are rejected before any call is made. Each result entry is "
                "{customer_id, ok, result|error}; on success 'result' is the FULL updated third party, so "
                "verification needs no extra call. A failing item does not stop the batch."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "maxItems": 200,
                        "description": "Updates to apply (max 200 items), one entry per customer",
                        "items": {
                            "type": "object",
                            "properties": {
                                "customer_id": {
                                    "type": "integer",
                                    "description": "Customer ID to update (required per item)",
                                },
                                "name": {"type": "string", "description": "Customer name"},
                                "email": {"type": "string", "description": "Email address"},
                                "phone": {"type": "string", "description": "Phone number"},
                                "address": {"type": "string", "description": "Customer address"},
                                "town": {"type": "string", "description": "City/Town"},
                                "zip": {"type": "string", "description": "Postal code"},
                                "status": {
                                    "type": "integer",
                                    "description": "Status (1=Active, 0=Inactive)",
                                },
                                "idprof1": {"type": "string", "description": "SIREN (sent as idprof1, not 'siren')"},
                                "idprof2": {"type": "string", "description": "SIRET (sent as idprof2, not 'siret')"},
                                "idprof3": {"type": "string", "description": "APE/NAF code"},
                                "idprof4": {"type": "string", "description": "Professional ID 4"},
                                "idprof5": {"type": "string", "description": "Professional ID 5"},
                                "idprof6": {"type": "string", "description": "Professional ID 6"},
                                "client": {
                                    "type": "integer",
                                    "enum": [0, 1, 2, 3],
                                    "description": "Thirdparty type: 0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect",
                                },
                                "note_private": {
                                    "type": "string",
                                    "description": "Private/internal note (llx_societe.note_private)",
                                },
                                "note_public": {
                                    "type": "string",
                                    "description": "Public note (llx_societe.note_public), printed on documents",
                                },
                            },
                            "required": ["customer_id"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["items"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_customer",
            description="Delete a customer",
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Customer ID to delete",
                    }
                },
                "required": ["customer_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_categories",
            description=(
                "List category tags (Dolibarr 'categories'), e.g. to find the id of a status tag such as "
                "'closed in Sirene' before applying it with set_thirdparty_category, or to resolve a tag label "
                "to the category_id accepted by the category-aware list tools (get_customers, get_suppliers, "
                "get_members, get_products, get_contacts, get_projects, get_thirdparties_by_category). "
                "Parameters: type selects the "
                "object family; the default 'thirdparty' queries both the 'customer' and 'supplier' tag families "
                "(Dolibarr rejects the literal 'thirdparty'), while an explicit 'customer' or 'supplier' queries a "
                "single family; query optionally filters labels locally "
                '(case-insensitive substring). Example: {"type": "thirdparty", "query": "Sirene"}.'
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "description": (
                            "Object family the tags apply to (default: thirdparty, which queries both the "
                            "'customer' and 'supplier' families; use 'customer' or 'supplier' for a single family)"
                        ),
                        "default": "thirdparty",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional label filter (case-insensitive substring, applied locally)",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of categories to return (default: 100)",
                        "default": 100,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_thirdparties_by_category",
            description=(
                "List ONE page of third parties linked to a category/tag (customers, prospects, suppliers, "
                "and other third parties). Required: category_id (see get_categories). Optional: limit "
                "(default 100, 1-200), page (default 1), mode (default 0), include_total (default false). "
                "mode=0 resolves EXACT membership client-side as a union over both thirdparty category tables "
                "(the native upstream mode=0 category join is broken on Dolibarr 21/24 and is never sent; the "
                "two categories/{id}/objects ID reads transfer every matching ID unbounded — upstream exposes "
                "no limit/offset). Modes 1-4 use the native upstream category+mode filter (1=current customers, "
                "2=prospects, 3=neither — customer category table; 4=suppliers — supplier table). An unknown "
                "category is an error, an existing empty category answers []. Page until a short page or []: "
                "this tool returns ONE page, not all rows. 'include_total=true' returns "
                '{"total", "page", "limit", "items"}. Example: {"category_id": 7, "limit": 50, "page": 2}.'
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "category_id": {
                        "type": "integer",
                        "description": "Category (tag) ID — see get_categories",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of third parties to return, 1-200 (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "mode": {
                        "type": "integer",
                        "enum": [0, 1, 2, 3, 4],
                        "description": (
                            "List mode (default: 0): 0=exact membership in either category table (client-side "
                            "union — native upstream mode=0 join is broken), 1=current customers, 2=prospects, "
                            "3=neither (customer table), 4=current suppliers (supplier table)"
                        ),
                        "default": 0,
                    },
                    "include_total": {
                        "type": "boolean",
                        "description": 'If true, return {"total", "page", "limit", "items"} instead of a bare list.',
                        "default": False,
                    },
                },
                "required": ["category_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="category_has_objects",
            description=(
                "Existence check only: return true/false for 'does this category/tag link at least one object "
                "of the given type'. Required: category_id (see get_categories) and type (Dolibarr object type "
                "string: 'customer', 'supplier', 'product', 'contact', 'project', 'member' or 'ticket' — "
                "thirdparty tags are the 'customer'/'supplier' families). Wraps GET /categories/{id}/objects "
                "with onlyids=1 and returns a BOOLEAN, never the objects or ID list. WARNING: Dolibarr still "
                "transfers every matching ID (the upstream method exposes no limit/offset) — prefer the "
                "related list tool with category_id, limit=1, page=1 when only existence matters. "
                'Example: {"category_id": 7, "type": "product"}.'
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "category_id": {
                        "type": "integer",
                        "description": "Category (tag) ID — see get_categories",
                    },
                    "type": {
                        "type": "string",
                        "enum": ["customer", "supplier", "product", "contact", "project", "member", "ticket"],
                        "description": "Dolibarr object type string (thirdparty tags: 'customer' or 'supplier')",
                    },
                },
                "required": ["category_id", "type"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="set_thirdparty_category",
            description=(
                "Apply or remove a category tag on any third party (customer, prospect, supplier, or other) — "
                "stores status information (e.g. 'closed in Sirene') on the record itself instead of in local "
                "files. Example: "
                '{"customer_id": 42, "category_id": 7, "action": "add"}. action=\'add\' links the tag, '
                "'remove' unlinks it (default: add). Use get_categories to resolve a tag label to its category_id. "
                "Use get_thirdparties_by_category to list the third parties carrying a tag (one page at a time)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Third party ID to tag (legacy argument name; accepts any third-party ID)",
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Category (tag) ID — see get_categories",
                    },
                    "action": {
                        "type": "string",
                        "enum": ["add", "remove"],
                        "description": "'add' links the tag, 'remove' unlinks it (default: add)",
                        "default": "add",
                    },
                },
                "required": ["customer_id", "category_id"],
                "additionalProperties": False,
            },
        ),
        # Product Management CRUD
        Tool(
            name="get_products",
            description=(
                "Get a paginated list of products from Dolibarr. All parameters are optional (defaults: "
                "limit=100, page=1); page until a short page or [] means no more rows. Use category_id when "
                "the user asks for products of a category or tag (resolve the tag label with get_categories "
                'type=\'product\'). Example: {"category_id": 5, "limit": 50}. '
                "Intended for debugging, bulk inspection or category-filtered listing only. DO NOT use this "
                "tool to search by reference or label (use search_products_by_ref or search_products_by_label "
                "instead)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of products to return, 1-200 (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — native upstream 'category' filter on GET /products; see get_categories",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_product_by_id",
            description=(
                "Get the details of exactly one product by numeric ID. "
                "Use this only when you already know the internal Dolibarr product_id. "
                "Do not pass reference or label here."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "product_id": {
                        "type": "integer",
                        "description": "Exact numeric Dolibarr product ID (not ref).",
                    }
                },
                "required": ["product_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_product",
            description="Create a new product",
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Product name/label"},
                    "price": {"type": "number", "description": "Product price"},
                    "description": {"type": "string", "description": "Product description"},
                    "stock": {
                        "type": "integer",
                        "description": "Initial stock quantity",
                    },
                },
                "required": ["label", "price"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_product",
            description="Update an existing product",
            inputSchema={
                "type": "object",
                "properties": {
                    "product_id": {
                        "type": "integer",
                        "description": "Product ID to update",
                    },
                    "label": {"type": "string", "description": "Product name/label"},
                    "price": {"type": "number", "description": "Product price"},
                    "description": {
                        "type": "string",
                        "description": "Product description",
                    },
                },
                "required": ["product_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_product",
            description="Delete a product",
            inputSchema={
                "type": "object",
                "properties": {
                    "product_id": {
                        "type": "integer",
                        "description": "Product ID to delete",
                    }
                },
                "required": ["product_id"],
                "additionalProperties": False,
            },
        ),
        # Invoice Management CRUD
        Tool(
            name="get_invoices",
            description=(
                "List invoices, newest first by default, optionally filtered by customer and/or status. "
                "To get a customer's latest invoices, resolve the customer's socid first (search_customers) "
                "and pass it as customer_id. Returns a compact summary per invoice (ref, dates, totals, "
                "status, remaining amount); use get_invoice_by_id for lines and full details. "
                "Use page to walk through larger result sets."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Only invoices of this third party (Dolibarr socid).",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["draft", "unpaid", "paid", "cancelled"],
                        "description": "Invoice status filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of invoices per page (default: 20, max: 200).",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Zero-based page number (default: 0).",
                        "default": 0,
                        "minimum": 0,
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["date", "ref", "id"],
                        "description": "Sort field (default: date).",
                        "default": "date",
                    },
                    "sort_order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "description": "Sort order (default: desc, newest first).",
                        "default": "desc",
                    },
                    "full": {
                        "type": "boolean",
                        "description": "Return the raw Dolibarr objects instead of the compact summary (much larger).",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_invoice_by_id",
            description=(
                "Get the details of exactly one invoice by numeric ID. "
                "Use this only when you already know the internal Dolibarr invoice_id. "
                "Do not pass invoice reference here."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Exact numeric Dolibarr invoice ID.",
                    }
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_invoice",
            description=(
                "ALWAYS creates a new invoice. Do not use this tool to modify an existing invoice. "
                "Before calling this, resolve the correct customer and product IDs using the appropriate search_* tools "
                "(e.g. search_customers, search_products_by_ref, resolve_product_ref). "
                "For lines: Use product_id for existing products whenever possible and set product_type=0 for goods "
                "and product_type=1 for services. Use free-text lines only if no matching product exists in Dolibarr."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Customer ID (Dolibarr socid of the third party to invoice)",
                    },
                    "date": {
                        "type": "string",
                        "description": "Invoice date (YYYY-MM-DD)",
                    },
                    "due_date": {
                        "type": "string",
                        "description": "Due date (YYYY-MM-DD)",
                    },
                    "lines": {
                        "type": "array",
                        "description": "Invoice lines",
                        "items": {
                            "type": "object",
                            "properties": {
                                "desc": {
                                    "type": "string",
                                    "description": "Line description",
                                },
                                "qty": {"type": "number", "description": "Quantity"},
                                "subprice": {
                                    "type": "number",
                                    "description": "Unit price",
                                },
                                "total_ht": {
                                    "type": "number",
                                    "description": "Total excluding tax",
                                },
                                "total_ttc": {
                                    "type": "number",
                                    "description": "Total including tax",
                                },
                                "vat": {"type": "number", "description": "VAT rate"},
                                "product_id": {
                                    "type": "integer",
                                    "description": "Product ID to link (optional)",
                                },
                                "product_type": {
                                    "type": "integer",
                                    "description": "Type of line (0=Product, 1=Service)",
                                },
                            },
                            "required": ["desc", "qty", "subprice"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["customer_id", "lines"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_invoice",
            description="Update an existing invoice",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Invoice ID to update",
                    },
                    "date": {
                        "type": "string",
                        "description": "Invoice date (YYYY-MM-DD)",
                    },
                    "due_date": {
                        "type": "string",
                        "description": "Due date (YYYY-MM-DD)",
                    },
                    "cond_reglement_id": {
                        "type": "integer",
                        "description": "Payment terms ID (Dolibarr c_payment_term rowid, e.g. the value used on the customer's previous invoices)",
                    },
                    "mode_reglement_id": {
                        "type": "integer",
                        "description": "Payment method ID (Dolibarr c_paiement id, e.g. the value used on the customer's previous invoices)",
                    },
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_invoice",
            description="Delete an invoice",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Invoice ID to delete",
                    }
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_invoice_draft",
            description=(
                "Create a new invoice draft (header only). "
                "Use this to start a new invoice, then use add_invoice_line to add items. "
                "Returns the new invoice_id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Customer ID (Dolibarr socid)",
                    },
                    "date": {
                        "type": "string",
                        "description": "Invoice date (YYYY-MM-DD)",
                    },
                    "project_id": {
                        "type": "integer",
                        "description": "Linked project ID (optional)",
                    },
                },
                "required": ["customer_id", "date"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_invoice_line",
            description="Add a line item to an existing draft invoice.",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Invoice ID",
                    },
                    "desc": {
                        "type": "string",
                        "description": "Line description",
                    },
                    "qty": {
                        "type": "number",
                        "description": "Quantity",
                    },
                    "subprice": {
                        "type": "number",
                        "description": "Unit price (net)",
                    },
                    "product_id": {
                        "type": "integer",
                        "description": "Product ID (optional)",
                    },
                    "product_type": {
                        "type": "integer",
                        "description": "Type (0=Product, 1=Service)",
                        "default": 0,
                    },
                    "vat": {
                        "type": "number",
                        "description": "VAT rate (optional)",
                    },
                },
                "required": ["invoice_id", "desc", "qty", "subprice"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_invoice_line",
            description="Update an existing line in a draft invoice. Only the given fields change; the others keep their current values.",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Invoice ID",
                    },
                    "line_id": {
                        "type": "integer",
                        "description": "Line ID to update",
                    },
                    "desc": {
                        "type": "string",
                        "description": "New description",
                    },
                    "qty": {
                        "type": "number",
                        "description": "New quantity",
                    },
                    "subprice": {
                        "type": "number",
                        "description": "New unit price",
                    },
                    "vat": {
                        "type": "number",
                        "description": "New VAT rate",
                    },
                },
                "required": ["invoice_id", "line_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_invoice_line",
            description="Delete a line from a draft invoice.",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Invoice ID",
                    },
                    "line_id": {
                        "type": "integer",
                        "description": "Line ID to delete",
                    },
                },
                "required": ["invoice_id", "line_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="set_invoice_project",
            description="Link an invoice to a project.",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Invoice ID",
                    },
                    "project_id": {
                        "type": "integer",
                        "description": "Project ID",
                    },
                },
                "required": ["invoice_id", "project_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="validate_invoice",
            description="Validate a draft invoice (change status to unpaid).",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {
                        "type": "integer",
                        "description": "Invoice ID",
                    },
                    "warehouse_id": {
                        "type": "integer",
                        "description": "Warehouse ID for stock decrease (optional)",
                        "default": 0,
                    },
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="pay_invoice",
            description=(
                "Record a payment on a CUSTOMER invoice (POST /invoices/{id}/payments pays the full "
                "remaining amount). payment_mode accepts a dictionary code (e.g. VIR) or a numeric "
                "payment_mode_id (resolve codes with get_dictionary('payment_types')). accountid is a "
                "bank account id from GET /bankaccounts. closepaidinvoices=true marks the invoice paid "
                "when the payment balances it. Supplier invoices are rejected with an error pointing to "
                "pay_supplier_invoice; pass direction='supplier' (with amount) to pay one through this tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Invoice ID"},
                    "payment_mode": {
                        "type": ["string", "integer"],
                        "description": "Payment mode code (e.g. 'VIR') or numeric payment_mode_id",
                    },
                    "accountid": {"type": "integer", "description": "Bank account ID (from /bankaccounts)"},
                    "direction": {
                        "type": "string",
                        "enum": ["customer", "supplier"],
                        "description": "Invoice direction (default: customer). 'supplier' delegates to pay_supplier_invoice.",
                        "default": "customer",
                    },
                    "payment_date": {
                        "type": "string",
                        "description": "Payment date (YYYY-MM-DD, default: today)",
                    },
                    "closepaidinvoices": {
                        "type": "boolean",
                        "description": "Close the invoice when the payment balances it (default: true)",
                        "default": True,
                    },
                    "num_payment": {"type": "string", "description": "Payment number (optional)"},
                    "comment": {"type": "string", "description": "Private note (optional)"},
                    "amount": {
                        "type": "number",
                        "description": "Amount to pay (required when direction='supplier'; customer invoices are paid in full)",
                    },
                },
                "required": ["invoice_id", "payment_mode"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_invoice_payments",
            description=(
                "List the payments recorded on an invoice — the payment history, real dates and amounts. "
                "Use for 'payments on an invoice', 'payment history', 'règlement', 'was this invoice paid'. "
                "Returns date, amount, payment mode, num_payment and bank account per payment. "
                "direction selects the customer (GET /invoices/{id}/payments) or supplier "
                "(GET /supplierinvoices/{id}/payments) side."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Invoice ID"},
                    "direction": {
                        "type": "string",
                        "enum": ["customer", "supplier"],
                        "description": "Invoice direction (default: customer)",
                        "default": "customer",
                    },
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        # Supplier Invoice Management
        Tool(
            name="get_supplier_invoices",
            description=(
                "List supplier invoices — 'unpaid supplier invoices', 'accounts payable', 'AP', "
                "'factures fournisseurs impayées'. Newest first by default. Returns a compact summary "
                "per invoice (ref, supplier ref, dates, totals, status, remaining amount) — never the "
                "raw objects. Accepts a single filter condition per call (Dolibarr sqlfilters return 0 "
                "rows for combined conditions): filter by supplier_id, ref_supplier or status, one at a "
                "time. Use page to walk through larger result sets. For a combined customer+supplier "
                "unpaid view with date range, use list_unpaid_invoices."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {
                        "type": "integer",
                        "description": "Only invoices of this supplier (Dolibarr socid).",
                    },
                    "ref_supplier": {
                        "type": "string",
                        "description": "Only invoices with this supplier invoice number (exact match).",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["draft", "unpaid", "paid", "cancelled"],
                        "description": "Supplier invoice status filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of invoices per page (default: 20, max: 200).",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Zero-based page number (default: 0).",
                        "default": 0,
                        "minimum": 0,
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["date", "ref", "id"],
                        "description": "Sort field (default: date).",
                        "default": "date",
                    },
                    "sort_order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "description": "Sort order (default: desc, newest first).",
                        "default": "desc",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="list_unpaid_invoices",
            description=(
                "List unpaid / outstanding invoices — customer (accounts receivable) and supplier "
                "(accounts payable) — with typed filters, never raw sqlfilters. Use for 'unpaid invoices', "
                "'outstanding', 'due date', 'overdue', 'impayés', 'échéance', 'AR/AP aging'. "
                "Filters: direction (customer|supplier|both, default both), socid (third party id), "
                "date_from/date_to (invoice date range YYYY-MM-DD), paid (bool: false = unpaid only). "
                "Returns minimal fields per invoice: id, ref, ref_supplier (supplier only), direction, "
                "socid, date, due_date, total_ttc, remain_to_pay, status, paid. "
                'Example: {"direction": "both", "paid": false, "date_to": "2026-12-31"}.'
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["customer", "supplier", "both"],
                        "description": "Which invoices to list (default: both).",
                        "default": "both",
                    },
                    "socid": {
                        "type": "integer",
                        "description": "Only invoices of this third party (Dolibarr socid).",
                    },
                    "date_from": {
                        "type": "string",
                        "description": "Invoice date >= this date (YYYY-MM-DD).",
                    },
                    "date_to": {
                        "type": "string",
                        "description": "Invoice date <= this date (YYYY-MM-DD).",
                    },
                    "paid": {
                        "type": "boolean",
                        "description": "false = unpaid only, true = paid only, omitted = all.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max invoices per direction (default: 100, max: 200).",
                        "default": 100,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Zero-based page number (default: 0).",
                        "default": 0,
                        "minimum": 0,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_supplier_invoice",
            description=(
                "Create a new supplier invoice draft for a supplier (socid), optionally with lines, then "
                "add more lines with add_supplier_invoice_line. Use type=2 for a credit note (SA... ref, "
                "negative amounts). Line fields are description/pu_ht/qty/tva_tx — desc/subprice do NOT "
                "work on supplier invoice lines. Returns the new invoice_id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {
                        "type": "integer",
                        "description": "Supplier ID (Dolibarr socid of the third party)",
                    },
                    "ref_supplier": {
                        "type": "string",
                        "description": "The supplier's own invoice number (optional)",
                    },
                    "label": {
                        "type": "string",
                        "description": "Invoice label (optional)",
                    },
                    "date": {
                        "type": "string",
                        "description": "Invoice date (YYYY-MM-DD)",
                    },
                    "due_date": {
                        "type": "string",
                        "description": "Due date (YYYY-MM-DD, optional)",
                    },
                    "type": {
                        "type": "integer",
                        "enum": [0, 2],
                        "description": "0 = standard invoice (default), 2 = credit note",
                        "default": 0,
                    },
                    "lines": {
                        "type": "array",
                        "description": "Lines to add to the new draft",
                        "items": {
                            "type": "object",
                            "properties": {
                                "description": {"type": "string", "description": "Line description"},
                                "pu_ht": {"type": "number", "description": "Unit price (net)"},
                                "qty": {"type": "number", "description": "Quantity"},
                                "tva_tx": {"type": "number", "description": "VAT rate (optional)"},
                                "product_id": {"type": "integer", "description": "Product ID to link (optional)"},
                                "product_type": {
                                    "type": "integer",
                                    "description": "Type of line (0=Product, 1=Service)",
                                    "default": 0,
                                },
                            },
                            "required": ["description", "pu_ht", "qty"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["supplier_id", "date"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_supplier_invoice_line",
            description=(
                "Add a line to a draft supplier invoice. Only description/pu_ht/qty/tva_tx are honored by "
                "Dolibarr (desc/subprice are rejected). Adding a line to a validated invoice is an error."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Supplier invoice ID"},
                    "description": {"type": "string", "description": "Line description"},
                    "pu_ht": {"type": "number", "description": "Unit price (net)"},
                    "qty": {"type": "number", "description": "Quantity"},
                    "tva_tx": {"type": "number", "description": "VAT rate (optional)"},
                    "product_id": {"type": "integer", "description": "Product ID (optional)"},
                    "product_type": {"type": "integer", "description": "Type (0=Product, 1=Service)", "default": 0},
                },
                "required": ["invoice_id", "description", "pu_ht", "qty"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_supplier_invoice_line",
            description=(
                "Update an existing line of a draft supplier invoice. Only the given fields change; the "
                "others keep their current values. Only description/pu_ht/qty/tva_tx are supported."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Supplier invoice ID"},
                    "line_id": {"type": "integer", "description": "Line ID to update"},
                    "description": {"type": "string", "description": "New description"},
                    "pu_ht": {"type": "number", "description": "New unit price (net)"},
                    "qty": {"type": "number", "description": "New quantity"},
                    "tva_tx": {"type": "number", "description": "New VAT rate"},
                },
                "required": ["invoice_id", "line_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="validate_supplier_invoice",
            description="Validate a draft supplier invoice (returns the final SI... ref; SA... for credit notes).",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Supplier invoice ID"},
                    "warehouse_id": {
                        "type": "integer",
                        "description": "Warehouse ID for stock increase (optional)",
                        "default": 0,
                    },
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="set_supplier_invoice_to_draft",
            description="Set a validated supplier invoice back to draft (the ref and payments are kept).",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Supplier invoice ID"},
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="set_supplier_invoice_paid",
            description="Mark a validated supplier invoice as paid.",
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Supplier invoice ID"},
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_supplier_invoice",
            description=(
                "Update a supplier invoice: label and/or ref_supplier (the supplier's own invoice number). "
                "Works on validated and paid invoices."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Supplier invoice ID"},
                    "label": {"type": "string", "description": "New label"},
                    "ref_supplier": {"type": "string", "description": "New supplier invoice number"},
                },
                "required": ["invoice_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="pay_supplier_invoice",
            description=(
                "Record a payment on a SUPPLIER invoice (POST /supplierinvoices/{id}/payments; the raw "
                "endpoint takes its fields only as query parameters, handled here). payment_mode accepts a "
                "dictionary code (e.g. VIR) or a numeric payment_mode_id (resolve codes with "
                "get_dictionary('payment_types')). accountid is a bank account id from GET /bankaccounts. "
                "closepaidinvoices=true closes the invoice when the amount balances it. Returns the new "
                "payment id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "description": "Supplier invoice ID"},
                    "amount": {"type": "number", "description": "Amount to pay"},
                    "payment_mode": {
                        "type": ["string", "integer"],
                        "description": "Payment mode code (e.g. 'VIR') or numeric payment_mode_id",
                    },
                    "accountid": {"type": "integer", "description": "Bank account ID (from /bankaccounts)"},
                    "payment_date": {
                        "type": "string",
                        "description": "Payment date (YYYY-MM-DD, default: today)",
                    },
                    "closepaidinvoices": {
                        "type": "boolean",
                        "description": "Close the invoice when the payment balances it (default: true)",
                        "default": True,
                    },
                    "num_payment": {"type": "string", "description": "Payment number (optional)"},
                    "comment": {"type": "string", "description": "Private note (optional)"},
                },
                "required": ["invoice_id", "amount", "payment_mode"],
                "additionalProperties": False,
            },
        ),
        # Supplier Recurring Invoice Templates
        Tool(
            name="get_supplier_invoice_templates",
            description=(
                "List supplier recurring invoice templates (llx_facture_fourn_rec), optionally of one "
                "supplier, as compact rows. Stock Dolibarr exposes no REST endpoint for these objects: "
                "on instances without it the call returns an explicit error pointing at the UI "
                "(fourn/facture/card-rec.php), and it starts working automatically once a Dolibarr "
                "release ships the endpoint."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {
                        "type": "integer",
                        "description": "Only templates of this supplier (Dolibarr socid).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of templates per page (default: 100, max: 200).",
                        "default": 100,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Zero-based page number (default: 0).",
                        "default": 0,
                        "minimum": 0,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_supplier_invoice_template",
            description=(
                "Get one supplier recurring invoice template with its lines (description, pu_ht, qty, "
                "tva_tx). Generated drafts copy title, ref_supplier and the line prices/quantities from "
                "the template. Same endpoint-availability caveat as get_supplier_invoice_templates."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "template_id": {"type": "integer", "description": "Supplier recurring invoice template ID"},
                },
                "required": ["template_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_supplier_invoice_template",
            description=(
                "Update a supplier recurring invoice template: title (label) and/or ref_supplier (the "
                "supplier's own reference on generated drafts). Same endpoint-availability caveat as "
                "get_supplier_invoice_templates."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "template_id": {"type": "integer", "description": "Supplier recurring invoice template ID"},
                    "title": {"type": "string", "description": "New template title (label)"},
                    "label": {"type": "string", "description": "Alias for title"},
                    "ref_supplier": {"type": "string", "description": "New supplier reference"},
                },
                "required": ["template_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_supplier_invoice_template_line",
            description=(
                "Update a line of a supplier recurring invoice template: pu_ht (unit price net) and/or "
                "qty. Only the given fields change; the others keep their current values. Same "
                "endpoint-availability caveat as get_supplier_invoice_templates."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "template_id": {"type": "integer", "description": "Supplier recurring invoice template ID"},
                    "line_id": {"type": "integer", "description": "Template line ID to update"},
                    "pu_ht": {"type": "number", "description": "New unit price (net)"},
                    "qty": {"type": "number", "description": "New quantity"},
                },
                "required": ["template_id", "line_id"],
                "additionalProperties": False,
            },
        ),
        # Bank Management (statement reconciliation)
        Tool(
            name="get_bank_accounts",
            description=(
                "List the bank accounts as compact rows (id, label, bank). The raw API objects are "
                "~10 KB each; this returns only what is needed to pick an account for get_bank_lines."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of accounts to return (default: 100)",
                        "default": 100,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_bank_lines",
            description=(
                "List the bank lines of an account as compact rows (rowid, datev, dateo, label, amount, "
                "num_releve, rappro flag) for statement reconciliation — 'bank statement lines', "
                "'relevé bancaire', 'bank reconciliation'. The raw objects are ~10 KB each. "
                "Filters: from/to (YYYY-MM-DD, on the value date datev), label_contains, num_releve "
                "(bank statement number, e.g. '2026/02'), amount (exact). Filtering is done server-side "
                "with one single-condition sqlfilters call per filter, merged locally: this endpoint "
                "rejects the 't.' prefix and multi-condition filters, so they are never sent. Fetch one "
                "month with e.g. from='2026-02-01', to='2026-02-28'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "account_id": {"type": "integer", "description": "Bank account id (from get_bank_accounts)"},
                    "from": {"type": "string", "description": "Only lines with datev on/after this date (YYYY-MM-DD)"},
                    "to": {"type": "string", "description": "Only lines with datev on/before this date (YYYY-MM-DD)"},
                    "label_contains": {"type": "string", "description": "Only lines whose label contains this text"},
                    "num_releve": {"type": "string", "description": "Only lines of this bank statement (e.g. '2026/02')"},
                    "amount": {"type": "number", "description": "Only lines with exactly this amount"},
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of lines returned (default: 100)",
                        "default": 100,
                    },
                },
                "required": ["account_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_bank_line_links",
            description=(
                "Resolve the objects linked to a batch of bank lines in ONE call (each lookup costs ~1s "
                "server-side): GET /bankaccounts/{id}/lines/{line_id}/links per line. Use this to match a "
                "bank line to the invoice or social charge it settled — 'reconciliation', 'rapprochement', "
                "'which invoice does this payment pay'. Payment-generated "
                "lines carry labels like '(SocialContributionPayment)' or '(SupplierInvoicePayment)'; "
                "the links tell which charge/invoice/payment was settled (type, label, url_id). "
                "Returns {line_id: [links]}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "account_id": {"type": "integer", "description": "Bank account id (from get_bank_accounts)"},
                    "line_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Bank line ids (rowid from get_bank_lines) to resolve in one batch",
                    },
                },
                "required": ["account_id", "line_ids"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_bank_line",
            description=(
                "Create a manual bank line on an account (POST /bankaccounts/{id}/lines). This is the "
                "only place num_releve (bank statement number) can be set through the API, for "
                "a-posteriori reconciliation. date/datev accept YYYY-MM-DD or a Unix timestamp; type is "
                "a payment mode code (VIR, LIQ, CHQ, CB, PRE...). Returns the new line id (rowid)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "account_id": {"type": "integer", "description": "Bank account id (from get_bank_accounts)"},
                    "date": {"type": ["string", "integer"], "description": "Operation date (YYYY-MM-DD or Unix timestamp)"},
                    "type": {"type": "string", "description": "Payment mode code (VIR, LIQ, CHQ, CB, PRE...)"},
                    "label": {"type": "string", "description": "Label of the line"},
                    "amount": {"type": "number", "description": "Amount (negative for debits)"},
                    "datev": {
                        "type": ["string", "integer"],
                        "description": "Value date (YYYY-MM-DD or Unix timestamp, default: same as date)",
                    },
                    "num_releve": {"type": "string", "description": "Bank statement number (e.g. '2026/02')"},
                },
                "required": ["account_id", "date", "type", "label", "amount"],
                "additionalProperties": False,
            },
        ),
        # Social Contributions (charges and taxes)
        Tool(
            name="get_social_contributions",
            description=(
                "List social contributions (URSSAF, CFE, apprenticeship tax, insurance contributions...) "
                "as a compact summary (id, label, type, amount, period, paid flag) — use for 'cotisations', "
                "'URSSAF', 'CFE', 'social charges', 'levy', 'prélèvements sociaux'. The raw objects are "
                "~10 KB each. Optional filters: period (YYYY-MM-DD or timestamp), type (contribution type "
                "id, e.g. 1), paid (true/false)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of charges to return (default: 100)",
                        "default": 100,
                    },
                    "page": {"type": "integer", "description": "Page number, starts at 1 (default: 1)", "default": 1},
                    "period": {
                        "type": ["string", "integer"],
                        "description": "Only charges of this period (YYYY-MM-DD or Unix timestamp)",
                    },
                    "type": {"type": "integer", "description": "Only charges of this contribution type id (fk_type)"},
                    "paid": {"type": "boolean", "description": "Only paid (true) or unpaid (false) charges"},
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_social_contribution",
            description=(
                "Create a social contribution (charge/tax). Accepts the friendly names 'type' and 'period' "
                "(YYYY-MM-DD or Unix timestamp), translated to the server-side 'fk_type'/'period' - the raw "
                "the raw 'type'/French-period fields are never sent. The charge is created unpaid: 'paye' follows the "
                "payments recorded with add_social_contribution_payment. A charge that has a supporting "
                "document (e.g. a tax notice received before the direct debit) is created unpaid and the "
                "payment is recorded in the month of the debit."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Label of the charge"},
                    "type": {"type": "integer", "description": "Contribution type id (fk_type, e.g. 1)"},
                    "amount": {"type": "number", "description": "Amount of the charge"},
                    "date_ech": {"type": ["string", "integer"], "description": "Due date (YYYY-MM-DD or Unix timestamp)"},
                    "period": {
                        "type": ["string", "integer"],
                        "description": "Period of the charge (YYYY-MM-DD or Unix timestamp)",
                    },
                },
                "required": ["label", "type", "amount", "date_ech", "period"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_social_contribution",
            description=(
                "Update a social contribution (label, amount, type, date_ech, period). Same friendly-name "
                "translation as create_social_contribution: 'type'/'period' are sent as 'fk_type'/'period', "
                "never as the raw 'type'/French-period fields."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "contribution_id": {"type": "integer", "description": "Social contribution ID"},
                    "label": {"type": "string", "description": "New label"},
                    "type": {"type": "integer", "description": "New contribution type id (fk_type)"},
                    "amount": {"type": "number", "description": "New amount"},
                    "date_ech": {"type": ["string", "integer"], "description": "New due date (YYYY-MM-DD or Unix timestamp)"},
                    "period": {"type": ["string", "integer"], "description": "New period (YYYY-MM-DD or Unix timestamp)"},
                },
                "required": ["contribution_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_social_contribution_payment",
            description=(
                "Record a payment on a social contribution (POST /socialcontributions/{id}/payments). "
                "payment_mode accepts a dictionary code (e.g. VIR) or a numeric payment_mode_id (resolve "
                "codes with get_dictionary('payment_types')). accountid is a bank account id from "
                "GET /bankaccounts and creates the linked bank line. The charge's paid flag ('paye') "
                "follows these payments; closepaidcontrib=true (default) closes it when fully paid. "
                "Returns the new payment id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "contribution_id": {"type": "integer", "description": "Social contribution ID"},
                    "amount": {"type": "number", "description": "Amount to pay"},
                    "payment_mode": {
                        "type": ["string", "integer"],
                        "description": "Payment mode code (e.g. 'VIR') or numeric payment_mode_id",
                    },
                    "accountid": {"type": "integer", "description": "Bank account ID (from /bankaccounts)"},
                    "payment_date": {"type": "string", "description": "Payment date (YYYY-MM-DD, default: today)"},
                    "num_payment": {"type": "string", "description": "Payment number (optional)"},
                    "note": {"type": "string", "description": "Note on the payment (optional)"},
                    "closepaidcontrib": {
                        "type": "boolean",
                        "description": "Close the charge when the payment balances it (default: true)",
                        "default": True,
                    },
                },
                "required": ["contribution_id", "amount", "payment_mode"],
                "additionalProperties": False,
            },
        ),
        # Order Management CRUD
        Tool(
            name="get_orders",
            description=(
                "Get a paginated list of orders from Dolibarr, optionally filtered by status or by "
                "order number (ref prefix). "
                "Use this for overviews or reporting. Not suitable for searching specific orders by customer "
                "or project (there is no server-side search here)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of orders to return (default: 100)",
                        "default": 100,
                    },
                    "status": {
                        "type": "string",
                        "description": "Order status filter",
                    },
                    "ref": {
                        "type": "string",
                        "description": "Filter on the order number by prefix (e.g. 'CO26' matches 'CO2601-0007')",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_order_by_id",
            description=(
                "Get the details of exactly one order by numeric ID. "
                "Use this only when you already know the internal Dolibarr order_id. "
                "Do not pass order reference here."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "integer",
                        "description": "Exact numeric Dolibarr order ID.",
                    }
                },
                "required": ["order_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_order",
            description=(
                "Create a new customer order. Use this only when you have already resolved the correct customer "
                "ID (socid) using search_customers or related tools. This tool does not update existing orders."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {
                        "type": "integer",
                        "description": "Customer ID (socid)",
                    },
                    "date": {
                        "type": "string",
                        "description": "Order date (YYYY-MM-DD)",
                    },
                },
                "required": ["customer_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_order",
            description="Update an existing order",
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "integer",
                        "description": "Order ID to update",
                    },
                    "date": {
                        "type": "string",
                        "description": "Order date (YYYY-MM-DD)",
                    },
                },
                "required": ["order_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_order",
            description="Delete an order",
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "integer",
                        "description": "Order ID to delete",
                    }
                },
                "required": ["order_id"],
                "additionalProperties": False,
            },
        ),
        # Proposal (quote) Management
        Tool(
            name="get_proposals",
            description=(
                "List commercial proposals (quotes), newest first by default, optionally filtered by customer "
                "and/or status. Resolve the customer's socid first (search_customers) and pass it as customer_id. "
                "Returns a compact summary per proposal; use get_proposal_by_id for lines and full details."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {"type": "integer", "description": "Only proposals of this third party (socid)."},
                    "status": {
                        "type": "string",
                        "enum": list(PROPOSAL_STATUS_CODES),
                        "description": "Proposal status filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of proposals per page (default: 20, max: 200).",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Zero-based page number (default: 0).",
                        "default": 0,
                        "minimum": 0,
                    },
                    "sort_by": {"type": "string", "enum": ["date", "ref", "id"], "default": "date"},
                    "sort_order": {"type": "string", "enum": ["desc", "asc"], "default": "desc"},
                    "full": {
                        "type": "boolean",
                        "description": "Return the raw Dolibarr objects instead of the compact summary.",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_proposal_by_id",
            description="Get one commercial proposal (quote), lines included, by its numeric Dolibarr ID.",
            inputSchema={
                "type": "object",
                "properties": {"proposal_id": {"type": "integer", "description": "Numeric Dolibarr proposal ID."}},
                "required": ["proposal_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_proposal",
            description=(
                "ALWAYS creates a new draft commercial proposal (quote). Resolve the customer ID and product IDs "
                "first (search_customers, search_products_by_ref, resolve_product_ref). Lines can be given here "
                "or added afterwards with add_proposal_line. Returns the new proposal_id; the proposal stays a "
                "draft (PROV reference) until validate_proposal."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_id": {"type": "integer", "description": "Customer ID (socid)"},
                    "date": {"type": "string", "description": "Proposal date (YYYY-MM-DD, default: today)"},
                    "validity_days": {"type": "integer", "description": "Validity period in days (Dolibarr default if omitted)"},
                    "ref_client": {"type": "string", "description": "Customer's own reference"},
                    "project_id": {"type": "integer", "description": "Linked project ID"},
                    "payment_terms_id": {"type": "integer", "description": "Payment terms ID (c_payment_term rowid)"},
                    "payment_mode_id": {"type": "integer", "description": "Payment method ID (c_paiement id)"},
                    "note_public": {"type": "string", "description": "Public note, printed on the PDF"},
                    "note_private": {"type": "string", "description": "Private note, internal only"},
                    "lines": {
                        "type": "array",
                        "description": "Proposal lines (optional)",
                        "items": {
                            "type": "object",
                            "properties": {
                                "desc": {
                                    "type": "string",
                                    "description": "Line description (HTML allowed). For a product line, extra text shown under the product label.",
                                },
                                "qty": {"type": "number", "description": "Quantity"},
                                "subprice": {"type": "number", "description": "Unit price excluding tax"},
                                "vat": {"type": "number", "description": "VAT rate in percent (e.g. 20)"},
                                "remise_percent": {
                                    "type": "number",
                                    "description": "Line discount in percent (100 = free of charge)",
                                },
                                "product_id": {"type": "integer", "description": "Product or service ID to link (optional)"},
                                "product_type": {"type": "integer", "description": "Type of line (0=Product, 1=Service)"},
                            },
                            "required": ["qty", "subprice"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["customer_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_proposal",
            description="Update the header of an existing commercial proposal (dates, notes, references...).",
            inputSchema={
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "integer", "description": "Proposal ID to update"},
                    "date": {"type": "string", "description": "Proposal date (YYYY-MM-DD, default: today)"},
                    "validity_days": {"type": "integer", "description": "Validity period in days (Dolibarr default if omitted)"},
                    "ref_client": {"type": "string", "description": "Customer's own reference"},
                    "project_id": {"type": "integer", "description": "Linked project ID"},
                    "payment_terms_id": {"type": "integer", "description": "Payment terms ID (c_payment_term rowid)"},
                    "payment_mode_id": {"type": "integer", "description": "Payment method ID (c_paiement id)"},
                    "note_public": {"type": "string", "description": "Public note, printed on the PDF"},
                    "note_private": {"type": "string", "description": "Private note, internal only"},
                },
                "required": ["proposal_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_proposal",
            description="Delete a commercial proposal",
            inputSchema={
                "type": "object",
                "properties": {"proposal_id": {"type": "integer", "description": "Proposal ID to delete"}},
                "required": ["proposal_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_proposal_line",
            description="Add a line to a draft commercial proposal. Returns the new line ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "integer", "description": "Proposal ID"},
                    "desc": {
                        "type": "string",
                        "description": "Line description (HTML allowed). For a product line, extra text shown under the product label.",
                    },
                    "qty": {"type": "number", "description": "Quantity"},
                    "subprice": {"type": "number", "description": "Unit price excluding tax"},
                    "vat": {"type": "number", "description": "VAT rate in percent (e.g. 20)"},
                    "remise_percent": {"type": "number", "description": "Line discount in percent (100 = free of charge)"},
                    "product_id": {"type": "integer", "description": "Product or service ID to link (optional)"},
                    "product_type": {"type": "integer", "description": "Type of line (0=Product, 1=Service)"},
                },
                "required": ["proposal_id", "qty", "subprice"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_proposal_line",
            description="Update a line of a draft commercial proposal. Only the given fields change.",
            inputSchema={
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "integer", "description": "Proposal ID"},
                    "line_id": {"type": "integer", "description": "Line ID to update"},
                    "desc": {
                        "type": "string",
                        "description": "Line description (HTML allowed). For a product line, extra text shown under the product label.",
                    },
                    "qty": {"type": "number", "description": "Quantity"},
                    "subprice": {"type": "number", "description": "Unit price excluding tax"},
                    "vat": {"type": "number", "description": "VAT rate in percent (e.g. 20)"},
                    "remise_percent": {"type": "number", "description": "Line discount in percent (100 = free of charge)"},
                    "product_id": {"type": "integer", "description": "Product or service ID to link (optional)"},
                    "product_type": {"type": "integer", "description": "Type of line (0=Product, 1=Service)"},
                },
                "required": ["proposal_id", "line_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_proposal_line",
            description="Delete a line from a draft commercial proposal.",
            inputSchema={
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "integer", "description": "Proposal ID"},
                    "line_id": {"type": "integer", "description": "Line ID to delete"},
                },
                "required": ["proposal_id", "line_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="validate_proposal",
            description="Validate a draft commercial proposal: it gets its final reference and can be sent.",
            inputSchema={
                "type": "object",
                "properties": {"proposal_id": {"type": "integer", "description": "Proposal ID"}},
                "required": ["proposal_id"],
                "additionalProperties": False,
            },
        ),
        # Supplier Proposals (Price Requests)
        Tool(
            name="get_supplier_proposals",
            description=(
                "List supplier proposals (price requests sent TO suppliers), newest first by default, "
                "optionally filtered by supplier and/or status. Resolve the supplier's socid first "
                "(search_thirdparties) and pass it as supplier_id. Returns a compact summary per proposal; "
                "use get_supplier_proposal_by_id for lines and full details."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {
                        "type": "integer",
                        "description": "Only price requests of this supplier third party (socid).",
                    },
                    "status": {
                        "type": "string",
                        "enum": list(SUPPLIER_PROPOSAL_STATUS_CODES),
                        "description": "Price request status filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of price requests per page (default: 20, max: 200).",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Zero-based page number (default: 0).",
                        "default": 0,
                        "minimum": 0,
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["date", "ref", "id"],
                        "description": "Sort field (default: date, the creation date).",
                        "default": "date",
                    },
                    "sort_order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "description": "Sort order (default: desc, newest first).",
                        "default": "desc",
                    },
                    "full": {
                        "type": "boolean",
                        "description": "Return the raw Dolibarr objects instead of the compact summary.",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_supplier_proposal_by_id",
            description=("Get one supplier proposal (price request), lines included, by its numeric Dolibarr ID."),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_proposal_id": {
                        "type": "integer",
                        "description": "Numeric Dolibarr supplier proposal ID.",
                    }
                },
                "required": ["supplier_proposal_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_supplier_proposal",
            description=(
                "ALWAYS creates a new draft supplier proposal (price request) with a (PROVn) reference; "
                "it stays a draft until it is validated from the Dolibarr UI. Resolve the supplier ID "
                "first (search_thirdparties). NO lines can be passed here: on Dolibarr <= 24.0.x a lines "
                "array inserts empty lines (fixed upstream in 25 only), and lines are added afterwards "
                "with add_supplier_proposal_line (Dolibarr 25+). Returns the new supplier_proposal_id "
                "and the draft ref."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {
                        "type": "integer",
                        "description": "Supplier third party ID (socid)",
                    },
                    "delivery_date": {
                        "type": "string",
                        "description": "Delivery date (YYYY-MM-DD, optional; price requests have no validity date)",
                    },
                    "payment_terms_id": {
                        "type": "integer",
                        "description": "Payment terms ID (c_payment_term rowid)",
                    },
                    "payment_mode_id": {
                        "type": "integer",
                        "description": "Payment method ID (c_paiement id)",
                    },
                    "project_id": {
                        "type": "integer",
                        "description": "Linked project ID",
                    },
                    "note_public": {
                        "type": "string",
                        "description": "Public note, printed on the PDF",
                    },
                    "note_private": {
                        "type": "string",
                        "description": "Private note, internal only",
                    },
                },
                "required": ["supplier_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_supplier_proposal",
            description=(
                "Update the header of an existing supplier proposal (price request): notes, delivery "
                "date, payment terms/mode, project. Lines are not touched."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_proposal_id": {
                        "type": "integer",
                        "description": "Supplier proposal ID to update",
                    },
                    "delivery_date": {
                        "type": "string",
                        "description": "Delivery date (YYYY-MM-DD)",
                    },
                    "payment_terms_id": {
                        "type": "integer",
                        "description": "Payment terms ID (c_payment_term rowid)",
                    },
                    "payment_mode_id": {
                        "type": "integer",
                        "description": "Payment method ID (c_paiement id)",
                    },
                    "project_id": {
                        "type": "integer",
                        "description": "Linked project ID",
                    },
                    "note_public": {
                        "type": "string",
                        "description": "Public note, printed on the PDF",
                    },
                    "note_private": {
                        "type": "string",
                        "description": "Private note, internal only",
                    },
                },
                "required": ["supplier_proposal_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_supplier_proposal",
            description=(
                "Delete a supplier proposal (price request). DRAFT ONLY: a proposal that was answered, "
                "signed, refused or closed is refused, so the trace of sent price requests is preserved."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_proposal_id": {
                        "type": "integer",
                        "description": "Supplier proposal ID to delete",
                    }
                },
                "required": ["supplier_proposal_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_supplier_proposal_line",
            description=(
                "Add a line to a draft supplier proposal (price request). Dolibarr 25.0.0+ ONLY: the "
                "underlying POST /supplierproposals/{id}/line route does not exist on 24.0.x and older "
                "(the call is refused with an explicit error on those instances); there is no REST "
                "endpoint to update or delete a line on any released version, and no validate endpoint "
                "either - validate from the Dolibarr UI. Returns the new line ID."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_proposal_id": {
                        "type": "integer",
                        "description": "Supplier proposal ID",
                    },
                    "desc": {
                        "type": "string",
                        "description": "Line description (HTML allowed). For a product line, extra text under the label.",
                    },
                    "qty": {"type": "number", "description": "Quantity"},
                    "subprice": {"type": "number", "description": "Unit price excluding tax"},
                    "vat": {"type": "number", "description": "VAT rate in percent (e.g. 20)"},
                    "remise_percent": {
                        "type": "number",
                        "description": "Line discount in percent (100 = free of charge)",
                    },
                    "product_id": {
                        "type": "integer",
                        "description": "Product or service ID to link (optional)",
                    },
                    "product_type": {
                        "type": "integer",
                        "description": "Type of line (0=Product, 1=Service)",
                    },
                },
                "required": ["supplier_proposal_id", "qty", "subprice"],
                "additionalProperties": False,
            },
        ),
        # Supplier Orders (Purchase Orders)
        Tool(
            name="get_supplier_orders",
            description=(
                "List supplier orders (purchase orders), newest first by default, optionally filtered "
                "by supplier and/or a native status keyword. Resolve the supplier's socid first "
                "(search_thirdparties) and pass it as supplier_id. Returns a compact summary per order; "
                "use get_supplier_order_by_id for lines and full details."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {
                        "type": "integer",
                        "description": "Only purchase orders of this supplier third party (socid).",
                    },
                    "status": {
                        "type": "string",
                        "enum": list(SUPPLIER_ORDER_STATUS_FILTERS),
                        "description": "Native status keyword filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of orders per page (default: 20, max: 200).",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Zero-based page number (default: 0).",
                        "default": 0,
                        "minimum": 0,
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["date", "ref", "id"],
                        "description": "Sort field (default: date, the order date).",
                        "default": "date",
                    },
                    "sort_order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "description": "Sort order (default: desc, newest first).",
                        "default": "desc",
                    },
                    "full": {
                        "type": "boolean",
                        "description": "Return the raw Dolibarr objects instead of the compact summary.",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_supplier_order_by_id",
            description=("Get one supplier order (purchase order), lines included, by its numeric Dolibarr ID."),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Numeric Dolibarr supplier order ID.",
                    }
                },
                "required": ["supplier_order_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_supplier_order",
            description=(
                "ALWAYS creates a new draft supplier order (purchase order); it stays a draft until "
                "validated. Resolve the supplier ID first (search_thirdparties). NO lines can be "
                "passed here: the REST POST ignores a lines array, and lines are added afterwards "
                "with add_supplier_order_line (Dolibarr 23+). Returns the new supplier_order_id "
                "and the draft ref."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {
                        "type": "integer",
                        "description": "Supplier third party ID (socid)",
                    },
                    "delivery_date": {
                        "type": "string",
                        "description": "Expected delivery date (YYYY-MM-DD, optional)",
                    },
                    "payment_terms_id": {
                        "type": "integer",
                        "description": "Payment terms ID (c_payment_term rowid)",
                    },
                    "payment_mode_id": {
                        "type": "integer",
                        "description": "Payment method ID (c_paiement id)",
                    },
                    "project_id": {
                        "type": "integer",
                        "description": "Linked project ID",
                    },
                    "note_public": {
                        "type": "string",
                        "description": "Public note, printed on the PDF",
                    },
                    "note_private": {
                        "type": "string",
                        "description": "Private note, internal only",
                    },
                },
                "required": ["supplier_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_supplier_order",
            description=(
                "Update the header of an existing supplier order (purchase order): notes, delivery "
                "date, payment terms/mode, project. Lines are not touched."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Supplier order ID to update",
                    },
                    "delivery_date": {
                        "type": "string",
                        "description": "Expected delivery date (YYYY-MM-DD)",
                    },
                    "payment_terms_id": {
                        "type": "integer",
                        "description": "Payment terms ID (c_payment_term rowid)",
                    },
                    "payment_mode_id": {
                        "type": "integer",
                        "description": "Payment method ID (c_paiement id)",
                    },
                    "project_id": {
                        "type": "integer",
                        "description": "Linked project ID",
                    },
                    "note_public": {
                        "type": "string",
                        "description": "Public note, printed on the PDF",
                    },
                    "note_private": {
                        "type": "string",
                        "description": "Private note, internal only",
                    },
                },
                "required": ["supplier_order_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_supplier_order",
            description=(
                "Delete a supplier order (purchase order). DRAFT ONLY: an order that was validated, "
                "approved, sent or received is refused, so the trace of placed orders is preserved."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Supplier order ID to delete",
                    }
                },
                "required": ["supplier_order_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_supplier_order_line",
            description=(
                "Add a line to a draft supplier order (purchase order). Dolibarr 23.0.0+ ONLY: the "
                "underlying POST /supplierorders/{id}/lines route does not exist on older instances "
                "(the call is refused with an explicit error there). Returns the new line ID."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Supplier order ID",
                    },
                    "desc": {
                        "type": "string",
                        "description": "Line description (HTML allowed). For a product line, extra text under the label.",
                    },
                    "qty": {"type": "number", "description": "Quantity"},
                    "subprice": {"type": "number", "description": "Unit price excluding tax"},
                    "vat": {"type": "number", "description": "VAT rate in percent (e.g. 20)"},
                    "remise_percent": {
                        "type": "number",
                        "description": "Line discount in percent (100 = free of charge)",
                    },
                    "product_id": {
                        "type": "integer",
                        "description": "Product or service ID to link (optional)",
                    },
                    "product_type": {
                        "type": "integer",
                        "description": "Type of line (0=Product, 1=Service)",
                    },
                },
                "required": ["supplier_order_id", "qty", "subprice"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="validate_supplier_order",
            description="Validate a draft supplier order (purchase order), optionally into a warehouse.",
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Supplier order ID to validate",
                    },
                    "warehouse_id": {
                        "type": "integer",
                        "description": "Warehouse ID to use (default: 0)",
                        "default": 0,
                    },
                },
                "required": ["supplier_order_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="approve_supplier_order",
            description="Approve a validated supplier order (purchase order).",
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Supplier order ID to approve",
                    },
                    "warehouse_id": {
                        "type": "integer",
                        "description": "Warehouse ID to use (default: 0)",
                        "default": 0,
                    },
                },
                "required": ["supplier_order_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="send_supplier_order",
            description=(
                "Send an approved supplier order to the supplier (makeorder). APPROVED ORDERS ONLY: "
                "the makeorder route has no status guard on Dolibarr 24.0.x and older, so anything "
                "but an approved order is refused."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Supplier order ID to send",
                    },
                    "date": {
                        "type": "string",
                        "description": "Send date (YYYY-MM-DD)",
                    },
                    "method": {
                        "type": "integer",
                        "description": "Send method (0=manual, 1=email, 2=fax, 3=portal, default: 0)",
                        "default": 0,
                    },
                    "comment": {
                        "type": "string",
                        "description": "Comment attached to the send action",
                        "default": "",
                    },
                },
                "required": ["supplier_order_id", "date"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="receive_supplier_order",
            description=(
                "Receive a sent supplier order (partial or complete delivery). SENT OR PARTIALLY "
                "RECEIVED ORDERS ONLY: the receive route has no status guard on Dolibarr 24.0.x "
                "and older, so anything but a sent (3) or partially received (4) order is refused."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_order_id": {
                        "type": "integer",
                        "description": "Supplier order ID to receive",
                    },
                    "lines": {
                        "type": "array",
                        "description": "Lines received: [{fk_product, qty, warehouse}]",
                        "items": {"type": "object"},
                    },
                    "comment": {
                        "type": "string",
                        "description": "Comment attached to the reception",
                        "default": "",
                    },
                },
                "required": ["supplier_order_id", "lines"],
                "additionalProperties": False,
            },
        ),
        # Contact Management CRUD
        Tool(
            name="get_contacts",
            description=(
                "Get a paginated list of contacts from Dolibarr. All parameters are optional (defaults: "
                "limit=100, page=1); page until a short page or [] means no more rows. Use category_id when "
                "the user asks for contacts of a category or tag (contact tags only — they do NOT inherit "
                "the parent thirdparty's categories; see get_docs topic 'category_filters' for the two-step "
                "parent-category recipe and its limits), or thirdparty_ids to list the contacts of given "
                'third parties. Example: {"thirdparty_ids": [42], "limit": 50}. '
                "Do not treat this as a name search; if you need search-by-name, a dedicated search tool "
                "should be used."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of contacts to return, 1-200 (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional contact category (tag) ID — native upstream 'category' filter on GET /contacts; see get_categories type='contact'",
                    },
                    "thirdparty_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Optional list of third party IDs whose contacts to list (upstream 'thirdparty_ids' parameter)",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_contact_by_id",
            description=(
                "Get the details of exactly one contact by numeric ID. "
                "Use this only when you already know the internal Dolibarr contact_id. "
                "Do not pass name or email here. "
                "Note: phone can be filled in the database yet be returned as null; "
                "trust a sqlfilters match on t.phone over a null read."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "contact_id": {
                        "type": "integer",
                        "description": "Exact numeric Dolibarr contact ID.",
                    }
                },
                "required": ["contact_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_contact",
            description="Create a new contact",
            inputSchema={
                "type": "object",
                "properties": {
                    "firstname": {"type": "string", "description": "First name"},
                    "lastname": {"type": "string", "description": "Last name"},
                    "email": {"type": "string", "description": "Email address"},
                    "phone": {"type": "string", "description": "Phone number"},
                    "socid": {
                        "type": "integer",
                        "description": "Associated company ID (thirdparty socid)",
                    },
                },
                "required": ["firstname", "lastname"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_contact",
            description="Update an existing contact",
            inputSchema={
                "type": "object",
                "properties": {
                    "contact_id": {
                        "type": "integer",
                        "description": "Contact ID to update",
                    },
                    "firstname": {"type": "string", "description": "First name"},
                    "lastname": {"type": "string", "description": "Last name"},
                    "email": {"type": "string", "description": "Email address"},
                    "phone": {"type": "string", "description": "Phone number"},
                    "socid": {
                        "type": "integer",
                        "description": "Move the contact to this third party (company) ID",
                    },
                    "fk_soc": {
                        "type": "integer",
                        "description": "Alias of socid; either one moves the contact, both are sent to Dolibarr",
                    },
                },
                "required": ["contact_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_contact",
            description="Delete a contact",
            inputSchema={
                "type": "object",
                "properties": {
                    "contact_id": {
                        "type": "integer",
                        "description": "Contact ID to delete",
                    }
                },
                "required": ["contact_id"],
                "additionalProperties": False,
            },
        ),
        # Project Management CRUD
        Tool(
            name="get_projects",
            description=(
                "Get a paginated list of projects from Dolibarr, optionally filtered by status, by project "
                "number (ref prefix) or by category/tag. All parameters are optional (defaults: limit=100, "
                "page=1); page until a short page or [] means no more rows. Use category_id when the user "
                "asks for projects of a category or tag (resolve the tag label with get_categories "
                "type='project'); it combines with the status/ref conditions (AND). "
                'Example: {"category_id": 4, "status": 1}. '
                "Use this for overviews or when you need to iterate through project pages. "
                "Do not use this to search for a project by name (use search_projects instead)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of projects to return, 1-200 (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "status": {
                        "type": "integer",
                        "description": "Project status filter (e.g. 0=draft, 1=open, 2=closed)",
                        "default": 1,
                    },
                    "ref": {
                        "type": "string",
                        "description": "Filter on the project number by prefix (e.g. 'PJ26' matches 'PJ2601-0001')",
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — native upstream 'category' filter on GET /projects; see get_categories",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_project_by_id",
            description=(
                "Get the details of exactly one project by numeric ID. "
                "Use this only when you already know the internal Dolibarr project_id. "
                "Do not pass project reference here."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "integer",
                        "description": "Exact numeric Dolibarr project ID.",
                    }
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="search_projects",
            description=(
                "Search projects by reference or title. Use this when you have a partial or full project ref/title "
                "and need to find matching projects without loading full project lists. Optional category_id "
                "restricts the search to a project category/tag (native upstream 'category' filter, ANDed with "
                "the ref/title condition)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search term for project ref or title",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results, 1-200",
                        "default": 20,
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "Optional category (tag) ID — native upstream 'category' filter on GET /projects; see get_categories",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_project",
            description="Create a new project",
            inputSchema={
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "Project reference (optional, if Dolibarr auto-generates)",
                    },
                    "title": {"type": "string", "description": "Project title"},
                    "description": {
                        "type": "string",
                        "description": "Project description",
                    },
                    "socid": {
                        "type": "integer",
                        "description": "Linked customer ID (thirdparty)",
                    },
                    "status": {
                        "type": "integer",
                        "description": "Project status (e.g. 1=open)",
                        "default": 1,
                    },
                },
                "required": ["title"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_project",
            description="Update an existing project",
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "integer",
                        "description": "Project ID to update",
                    },
                    "title": {"type": "string", "description": "Project title"},
                    "description": {
                        "type": "string",
                        "description": "Project description",
                    },
                    "status": {
                        "type": "integer",
                        "description": "Project status",
                    },
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_project",
            description="Delete a project",
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "integer",
                        "description": "Project ID to delete",
                    }
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        ),
        # Project tasks & consumed time
        Tool(
            name="create_task",
            description=(
                "Create a task on a project. The given 'ref' is required by the API and becomes the "
                "final task reference (no automatic TK number is generated); 'label' is the task title."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "integer", "description": "Project ID the task belongs to"},
                    "ref": {"type": "string", "description": "Task reference (used as-is, required)"},
                    "label": {"type": "string", "description": "Task label/title (required)"},
                },
                "required": ["project_id", "ref", "label"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_task_time",
            description=(
                "Add a consumed-time entry to a task. 'date' is stored as UTC: pass "
                "'YYYY-MM-DD HH:MM:SS' (interpreted as UTC), a Unix timestamp, or an explicitly-zoned "
                "ISO string. 'duration' is in seconds (3600 = 1h); 'user_id' 0 = connected user."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "description": "Task ID"},
                    "date": {
                        "type": ["string", "integer"],
                        "description": "Entry date (UTC; 'YYYY-MM-DD HH:MM:SS', epoch, or zoned ISO string)",
                    },
                    "duration": {"type": "integer", "description": "Duration in seconds"},
                    "user_id": {"type": "integer", "description": "User ID (0 = connected user)", "default": 0},
                    "note": {"type": "string", "description": "Note", "default": ""},
                },
                "required": ["task_id", "date", "duration"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_task_time",
            description=(
                "Correct a consumed-time entry of a task (same fields as add_task_time); "
                "'timespent_id' is the entry id returned by get_task_timespent."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "description": "Task ID"},
                    "timespent_id": {"type": "integer", "description": "Consumed-time entry ID"},
                    "date": {
                        "type": ["string", "integer"],
                        "description": "Entry date (UTC; 'YYYY-MM-DD HH:MM:SS', epoch, or zoned ISO string)",
                    },
                    "duration": {"type": "integer", "description": "Duration in seconds"},
                    "user_id": {"type": "integer", "description": "User ID (0 = connected user)", "default": 0},
                    "note": {"type": "string", "description": "Note", "default": ""},
                },
                "required": ["task_id", "timespent_id", "date", "duration"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_task_time",
            description="Delete a consumed-time entry of a task; 'timespent_id' is the entry id returned by get_task_timespent.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "description": "Task ID"},
                    "timespent_id": {"type": "integer", "description": "Consumed-time entry ID"},
                },
                "required": ["task_id", "timespent_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_task_timespent",
            description=(
                "Consumed-time entries of one task. Raw API rows prefix every field with "
                "'timespent_line_'; this tool maps them to clean names (id, date, datehour, duration, "
                "fk_user, note, ...) and surfaces 'total_duration' in seconds."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "description": "Task ID"},
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_project_timespent",
            description=(
                "Consolidated consumed time of a project: surfaces 'total_duration' in seconds and the "
                "individual entries (each tagged with its task_id). Project-scoped list endpoints can "
                "wrongly return empty, so the tool falls back to direct per-task reads."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "integer", "description": "Project ID"},
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        ),
        # Interventions (fichinter)
        Tool(
            name="get_interventions",
            description=(
                "List intervention sheets (fichinter) as compact summaries with the fields "
                "'id', 'ref', 'socid', 'fk_project', 'status', 'description'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Max rows (default 100)", "default": 100},
                    "page": {"type": "integer", "description": "Page, starts at 1 (default 1)", "default": 1},
                    "ref": {
                        "type": "string",
                        "description": "Filter on the sheet number by prefix (e.g. 'FI26' matches 'FI2601-0042')",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_intervention",
            description=(
                "One intervention sheet by ID. Lines are compact: 'id', 'desc', 'date' " "(Unix timestamp), 'duration' (seconds)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "intervention_id": {"type": "integer", "description": "Intervention (fichinter) ID"},
                },
                "required": ["intervention_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_intervention",
            description=(
                "Create a project-linked intervention sheet. Requires 'project_id' (fk_project), "
                "'socid' (thirdparty) and 'description'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "integer", "description": "Project ID the sheet belongs to (fk_project, required)"},
                    "socid": {"type": "integer", "description": "Thirdparty ID (required)"},
                    "description": {"type": "string", "description": "Sheet description (required)"},
                },
                "required": ["project_id", "socid", "description"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_intervention_line",
            description=(
                "Add a line to an intervention sheet. 'description' (the write side rejects 'desc'), "
                "'date' (Unix timestamp; a 'YYYY-MM-DD HH:MM:SS' string is read as UTC) and 'duration' "
                "in seconds (3600 = 1h). An open sheet accepts lines dated on other days."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "intervention_id": {"type": "integer", "description": "Intervention (fichinter) ID"},
                    "description": {"type": "string", "description": "Line description"},
                    "date": {
                        "type": ["string", "integer"],
                        "description": "Line date (Unix timestamp, or 'YYYY-MM-DD HH:MM:SS' read as UTC)",
                    },
                    "duration": {"type": "integer", "description": "Duration in seconds"},
                },
                "required": ["intervention_id", "description", "date", "duration"],
                "additionalProperties": False,
            },
        ),
        # Agenda events
        Tool(
            name="create_agenda_event",
            description=(
                "Create an agenda event (POST /agendaevents). Requires 'label', 'datep' and 'datef' "
                "(Unix timestamps, or 'YYYY-MM-DD HH:MM:SS' read as UTC), 'userownerid' and the event "
                "type as 'type_code' (a code like 'AC_TEL' listed by get_dictionary('event_types')) or "
                "'type' (its numeric dictionary id; both are resolved through the dictionary). Optional: "
                "'socid' (third party to link), 'percentage' (0-100, 100 = completed), 'note' (stored as "
                "note_private), 'contact_id' (accepted by the API but NOT persisted by upstream Dolibarr)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "type_code": {
                        "type": "string",
                        "description": "Event type code, e.g. 'AC_TEL' (see get_dictionary('event_types')); a numeric id string also works",
                    },
                    "type": {
                        "type": "integer",
                        "description": "Numeric event type id from get_dictionary('event_types') (alternative to type_code)",
                    },
                    "label": {"type": "string", "description": "Event label/title"},
                    "datep": {
                        "type": ["integer", "string"],
                        "description": "Start (Unix timestamp, or 'YYYY-MM-DD HH:MM:SS' read as UTC)",
                    },
                    "datef": {
                        "type": ["integer", "string"],
                        "description": "End (Unix timestamp, or 'YYYY-MM-DD HH:MM:SS' read as UTC)",
                    },
                    "socid": {"type": "integer", "description": "Third party ID to link the event to"},
                    "userownerid": {"type": "integer", "description": "User ID owning the event (required by the API)"},
                    "percentage": {"type": "integer", "description": "Completion percentage (0-100, 100 = completed)"},
                    "note": {"type": "string", "description": "Private note (stored as note_private)"},
                    "contact_id": {
                        "type": "integer",
                        "description": "Contact ID: accepted by the API but NOT persisted by upstream Dolibarr",
                    },
                },
                "required": ["label", "datep", "datef", "userownerid"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_agenda_event",
            description="Get one agenda event by id (GET /agendaevents/{id}), including type_code, label, datep/datef, socid, percentage and note_private.",
            inputSchema={
                "type": "object",
                "properties": {
                    "event_id": {"type": "integer", "description": "Agenda event ID"},
                },
                "required": ["event_id"],
                "additionalProperties": False,
            },
        ),
        # Documents
        Tool(
            name="get_documents",
            description=(
                "List the files attached to a Dolibarr object (generated PDFs, Factur-X PDFs, uploaded files). "
                "Identify the object by its ref (e.g. 'FA2024-0001') or numeric id. Each entry includes "
                "'original_file', to pass to download_document. If the instance cannot list a modulepart "
                "(tax, bank, ...), the result degrades explicitly: it returns the modulepart, the path "
                "convention and the object refs so files can still be located with download_document."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "modulepart": {
                        "type": "string",
                        "description": (
                            "Object type: invoice, supplier_invoice, order, supplier_order, propal, "
                            "shipment, contract, thirdparty, product, expensereport, member, user, tax "
                            "(social charges), bank (statements) (Dolibarr also accepts its French names: "
                            "facture, commande, societe...)."
                        ),
                    },
                    "ref": {"type": "string", "description": "Object reference (e.g. 'FA2024-0001')."},
                    "id": {
                        "type": "integer",
                        "description": "Object numeric id (alternative to ref). For 'tax' this is the "
                        "social-charge rowid; for 'bank' the bank account id.",
                    },
                    "subdir": {
                        "type": "string",
                        "description": "Subdirectory identifying the files when no ref applies: "
                        "'{account_id}/statement/{num}' for 'bank' (statement number YYYYMM).",
                    },
                    "filename_contains": {
                        "type": "string",
                        "description": "Only files whose name/label contains this text (case-insensitive)",
                    },
                },
                "required": ["modulepart"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="download_document",
            description=(
                "Download one attached file — the supporting document (avis, relevé, scan). Use for "
                "'download an attachment', 'justificatif', 'supporting document', 'get the PDF'. "
                "PDFs are returned as an embedded resource; files embedded in "
                "the PDF (e.g. the Factur-X 'factur-x.xml') are extracted and returned as text. Text files "
                "are returned as text. Use get_documents first to obtain 'original_file'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "modulepart": {
                        "type": "string",
                        "description": "Same object type as used with get_documents (e.g. 'invoice', "
                        "'supplier_invoice', 'tax', 'bank'). 'supplier_invoice' is normalized to the "
                        "endpoint's 'invoice_supplier' internally.",
                    },
                    "original_file": {
                        "type": "string",
                        "description": "Relative path from get_documents (e.g. 'FA2024-0001/FA2024-0001_facturx.pdf', "
                        "or '0/0/SI2601-0009/scan.pdf' for supplier_invoice, '{rowid}/scan.pdf' for tax, "
                        "'{account_id}/statement/{num}/releve.pdf' for bank).",
                    },
                    "include_file": {
                        "type": "boolean",
                        "default": True,
                        "description": "Return the binary file itself (default true). Set false to get only "
                        "metadata and extracted embedded files (smaller response).",
                    },
                },
                "required": ["modulepart", "original_file"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="upload_document",
            description=(
                "Attach a file to a Dolibarr object (POST /documents/upload). The file content is "
                "base64 and is sent in the JSON body, so large files (tested with a 1 MB PDF) work. "
                "Returns the stored file name and its 'original_file' path (use it with "
                "download_document / delete_document). Path conventions computed internally: "
                "supplier_invoice -> '{id mod 10}/{floor(id/10) mod 10}/{ref}/{filename}' (pass both "
                "ref and id), tax -> subdir = social-charge rowid, bank -> subdir = "
                "'{account_id}/statement/{num}' (statement number YYYYMM), other moduleparts -> "
                "'{ref}/{filename}'. ref and subdir are mutually exclusive (the server rejects the "
                "call when both are sent). modulepart=tax and modulepart=bank require subdir, never "
                "ref; modulepart=supplier_invoice requires ref, never subdir. Amounts elsewhere in "
                "the API are in euros (float), never in cents. With overwrite=true (default) an "
                "existing file is replaced instead of being left untouched."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "modulepart": {
                        "type": "string",
                        "description": (
                            "Object type, same names as get_documents: invoice/facture, supplier_invoice, "
                            "order, supplier_order, propal, contract, thirdparty, product, expensereport, "
                            "tax (social charges), bank (statements), ..."
                        ),
                    },
                    "ref": {"type": "string", "description": "Object reference (e.g. 'FA2024-0001', 'SI2601-0009')."},
                    "id": {
                        "type": "integer",
                        "description": "Object numeric id. Required (with ref) for supplier_invoice, "
                        "whose path embeds the id; resolved from ref when omitted.",
                    },
                    "subdir": {
                        "type": "string",
                        "description": "Subdirectory when no ref applies: social-charge rowid for 'tax', "
                        "'{account_id}/statement/{num}' for 'bank'.",
                    },
                    "filename": {"type": "string", "description": "Name of the file to create (e.g. 'scan.pdf')."},
                    "filecontent": {"type": "string", "description": "File content, base64-encoded."},
                    "overwrite": {
                        "type": "boolean",
                        "default": True,
                        "description": "Replace the file if it already exists (default true).",
                    },
                },
                "required": ["modulepart", "filename", "filecontent"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_document",
            description=(
                "Delete an attached file (DELETE /documents with modulepart + original_file, e.g. "
                "from get_documents or upload_document). Deleting an already-deleted file (404 "
                "'File not found') counts as success."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "modulepart": {
                        "type": "string",
                        "description": "Same object type as used with upload_document (e.g. 'supplier_invoice').",
                    },
                    "original_file": {
                        "type": "string",
                        "description": "Relative path as returned by upload_document / get_documents "
                        "(e.g. '0/0/SI2601-0009/scan.pdf').",
                    },
                },
                "required": ["modulepart", "original_file"],
                "additionalProperties": False,
            },
        ),
        # Ticket Management
        Tool(
            name="get_tickets",
            description=(
                "Get a list of tickets from Dolibarr. By default only open tickets are returned "
                "(closed and cancelled tickets are excluded). Optionally filter by a specific status. "
                "Status codes: 0=unread, 1=read, 3=assigned, 4=in progress, 5=waiting for customer, "
                "7=waiting for helpdesk, 8=closed, 9=cancelled. "
                "There is NO category/tag filter on tickets (the endpoint has no category argument — see "
                "get_docs topic 'category_filters' for the limitation and alternatives). "
                "Do not use this to look up a single ticket by reference (use get_ticket_by_ref) "
                "or to search by subject/reference (use search_tickets)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of tickets to return (default: 100)",
                        "default": 100,
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number, starting at 1 (default: 1)",
                        "default": 1,
                    },
                    "status": {
                        "type": "integer",
                        "description": (
                            "Optional exact status filter (fk_statut). Omit to return all open "
                            "tickets. E.g. 4=in progress, 5=waiting for customer, 8=closed."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_ticket_by_ref",
            description=(
                "Get the full details of exactly one ticket by its business reference (e.g. 'TI1046'). "
                "This is the column 'ref' in Dolibarr, NOT the internal numeric row id. "
                "The response includes the messages array and the track_id required for add_ticket_message."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "Ticket reference, e.g. 'TI1046'.",
                    }
                },
                "required": ["ref"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="search_tickets",
            description=(
                "Search tickets by reference, subject or track_id. Use this when you have a partial or "
                "full term and need to find matching tickets without loading the full ticket list."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search term matched against ticket ref, subject and track_id.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results",
                        "default": 20,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_ticket",
            description="Create a new ticket. Requires a subject and an initial message.",
            inputSchema={
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "description": "Ticket subject/title"},
                    "message": {
                        "type": "string",
                        "description": "Initial ticket message body",
                    },
                    "socid": {
                        "type": "integer",
                        "description": "Linked thirdparty/customer ID (optional)",
                    },
                    "type_code": {
                        "type": "string",
                        "description": "Ticket type code, e.g. 'REQUEST', 'ISSUE' (optional)",
                    },
                    "category_code": {
                        "type": "string",
                        "description": "Ticket category code (optional)",
                    },
                    "severity_code": {
                        "type": "string",
                        "description": "Ticket severity code, e.g. 'NORMAL' (optional)",
                    },
                    "fk_user_assign": {
                        "type": "integer",
                        "description": "ID of the user the ticket is assigned to (optional)",
                    },
                },
                "required": ["subject", "message"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_ticket_message",
            description=(
                "Add a message to an existing ticket. Provide the ticket reference 'ref' (e.g. 'TI1046') "
                "OR the 'track_id'. If only 'ref' is given the track_id is resolved automatically. "
                "Prefer 'ref' unless you already know the track_id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "Ticket reference, e.g. 'TI1046' (alternative to track_id).",
                    },
                    "track_id": {
                        "type": "string",
                        "description": "Ticket track_id (alternative to ref).",
                    },
                    "message": {
                        "type": "string",
                        "description": "Message body to add to the ticket",
                    },
                    "private": {
                        "type": "integer",
                        "description": "1 for an internal/private message, 0 for public (optional)",
                    },
                },
                "required": ["message"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_ticket",
            description=(
                "Update an existing ticket (e.g. change status, subject or assignment). "
                "Provide the ticket reference 'ref' (e.g. 'TI1046') OR the numeric 'ticket_id'. "
                "If only 'ref' is given the internal id is resolved automatically."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "Ticket reference, e.g. 'TI1046' (alternative to ticket_id).",
                    },
                    "ticket_id": {
                        "type": "integer",
                        "description": "Internal numeric ticket id (alternative to ref).",
                    },
                    "subject": {"type": "string", "description": "Updated subject"},
                    "message": {"type": "string", "description": "Updated message"},
                    "fk_statut": {
                        "type": "integer",
                        "description": (
                            "New status. 0=unread, 1=read, 3=assigned, 4=in progress, "
                            "5=waiting for customer, 7=waiting for helpdesk, 8=closed, 9=cancelled."
                        ),
                    },
                    "fk_user_assign": {
                        "type": "integer",
                        "description": "ID of the user the ticket is assigned to",
                    },
                    "severity_code": {
                        "type": "string",
                        "description": "Ticket severity code, e.g. 'NORMAL'",
                    },
                },
                "additionalProperties": False,
            },
        ),
        # VAT Payments (API only: POST /vatpayments/{id}/payments, requires Dolibarr >= 25)
        Tool(
            name="pay_vat",
            description=(
                "Record a payment on a VAT declaration (CA3) via the REST API only: "
                "POST /vatpayments/{declaration_id}/payments. The payment and its bank line are "
                "written in a single transaction server-side; the declaration is marked paid "
                "(paye=1) when fully settled. Requires Dolibarr >= 25 (endpoint added by "
                "Dolibarr PR #39088, fixed by PR #40767); on older versions Dolibarr's error "
                "(e.g. 404) is returned verbatim. payment_type_id uses llx_c_paiement ids "
                "(VIR=2, PRE=3, CB=6 on this instance)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "declaration_id": {
                        "type": "integer",
                        "description": "llx_tva.rowid of the VAT declaration to pay (the {id} of the URL)",
                    },
                    "amount": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "description": "Payment amount in EUR, positive (e.g. 673.00). The bank line is signed negative server-side.",
                    },
                    "datepaye": {
                        "anyOf": [{"type": "integer"}, {"type": "string"}],
                        "description": "Payment date: unix timestamp, or 'YYYY-MM-DD' (taken at noon, as the UI form)",
                    },
                    "payment_type_id": {
                        "type": "integer",
                        "description": "llx_c_paiement id of the payment mode (VIR=2, PRE=3, CB=6)",
                    },
                    "accountid": {
                        "type": "integer",
                        "description": "Bank account id (llx_bank_account.rowid), e.g. 1 for the CCP account",
                    },
                    "num_payment": {
                        "type": "string",
                        "description": "Payment reference, e.g. 'TVA1-112026-3310CA3' (stored as num_chq on the bank line)",
                    },
                    "note": {"type": "string", "description": "Optional note on the payment"},
                    "closepaidvat": {
                        "type": "integer",
                        "enum": [0, 1],
                        "default": 1,
                        "description": "1 (default) to mark the declaration paid when fully settled, 0 otherwise",
                    },
                },
                "required": ["declaration_id", "amount", "datepaye", "payment_type_id", "accountid"],
                "additionalProperties": False,
            },
        ),
        # Emailing (email templates & mass mailings, Dolibarr >= 23)
        Tool(
            name="get_email_templates",
            description=(
                "List email templates (GET /emailtemplates, Dolibarr >= 23). Optional client-side filters: "
                "type_template (e.g. 'facture_send', 'propal_send'), active (0/1). Inventory existing templates "
                "before creating a new one. " + _EMAILING_COMPLIANCE_SHORT
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 100, "description": "Page size"},
                    "page": {"type": "integer", "default": 1, "description": "Page number, starts at 1"},
                    "type_template": {"type": "string", "description": "Filter by template type, e.g. 'facture_send'"},
                    "active": {"type": "integer", "enum": [0, 1], "description": "Filter by active flag"},
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_email_template",
            description=(
                "Fetch one email template by id (GET /emailtemplates/{id}) or by exact label "
                "(GET /emailtemplates/label/{label}). Read an existing template before reusing or updating it. "
                "Compliance reminder: see create_email_template before using a template for marketing emails."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "template_id": {"type": "integer", "description": "Template id (rowid)"},
                    "label": {"type": "string", "description": "Exact template label (mutually exclusive with template_id)"},
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_email_template",
            description=(
                "Create a reusable email template (POST /emailtemplates, Dolibarr >= 23). Required by Dolibarr: "
                "label, topic, type_template. Optional: content (HTML allowed), lang, active, private, fk_user, "
                "joinfiles, position, enabled, module. Substitution variables like __MYCOMPANY_NAME__ or "
                "__USER_FULLNAME__ are resolved at send time by Dolibarr — verify the rendering before use. "
            )
            + _EMAILING_COMPLIANCE,  # noqa: W503
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Unique template label"},
                    "topic": {"type": "string", "description": "Email subject (supports substitution variables)"},
                    "type_template": {"type": "string", "description": "Template type, e.g. 'facture_send', 'propal_send'"},
                    "content": {"type": "string", "description": "Email body, HTML allowed (supports substitution variables)"},
                    "lang": {"type": "string", "description": "Language code, e.g. 'fr_FR' or 'fr_FR:UTF-8'"},
                    "active": {"type": "integer", "enum": [0, 1], "default": 1, "description": "1 = template usable"},
                    "private": {"type": "integer", "enum": [0, 1], "default": 0, "description": "1 = visible by its owner only"},
                    "joinfiles": {
                        "type": "integer",
                        "enum": [0, 1],
                        "default": 0,
                        "description": "1 = attach joined files when sending",
                    },
                    "position": {"type": "integer", "description": "Display position (x01..x99 as integer)"},
                    "enabled": {"type": "string", "description": "Condition expression for when the template is offered"},
                    "module": {"type": "string", "description": "Module that owns the template, e.g. 'facture'"},
                },
                "required": ["label", "topic", "type_template"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_mailings",
            description=(
                "List mass mailings (email campaigns, GET /mailings, Dolibarr >= 23). Mailing status: "
                "0=draft, 1=validated, 2=sent partially, 3=sent completely. Inventory existing campaigns "
                "before creating a new one. " + _EMAILING_COMPLIANCE_SHORT
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 100, "description": "Page size"},
                    "page": {"type": "integer", "default": 1, "description": "Page number, starts at 1"},
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_mailing",
            description=(
                "Fetch one mass mailing (GET /mailings/{id}, Dolibarr >= 23): subject, body, sender, status. "
                "Compliance reminder: see create_mailing before building a recipient list."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "mailing_id": {"type": "integer", "description": "Mailing id (rowid)"},
                },
                "required": ["mailing_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_mailing_targets",
            description=(
                "List the recipients of a mass mailing (GET /mailings/{id}/targets, Dolibarr >= 23). Target "
                "status: 0=not sent, 1=sent, 2=read, 3=read and unsubscribed, -1=error. 'other' holds the "
                "';'-separated values substituted as __OTHER1__..__OTHER5__ in the body. Use it to review a "
                "recipient list, log opt-outs and build the post-send report (sent / failed / unsubscribed / "
                "invalid). " + _EMAILING_COMPLIANCE_SHORT
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "mailing_id": {"type": "integer", "description": "Mailing id (rowid)"},
                    "limit": {"type": "integer", "default": 100, "description": "Page size"},
                    "page": {"type": "integer", "default": 1, "description": "Page number, starts at 1"},
                },
                "required": ["mailing_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_mailing",
            description=(
                "Create a mass mailing (email campaign, POST /mailings, Dolibarr >= 23). Required: title, "
                "subject (sent as 'sujet'), body, email_from — Dolibarr refuses to save a mailing without a "
                "sender ('ErrorFieldRequired MailFrom'). The campaign is created as a DRAFT: Dolibarr exposes "
                "no REST endpoint to send it, so it must be validated and sent from the Dolibarr Mailing UI "
                "with explicit human confirmation. Before sending, review the recipient list and honor every "
                "opt-out. "
            )
            + _EMAILING_COMPLIANCE,  # noqa: W503
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Internal campaign name"},
                    "subject": {"type": "string", "description": "Email subject (sent as 'sujet')"},
                    "body": {
                        "type": "string",
                        "description": "Email body, HTML allowed; supports __EMAIL__, __LASTNAME__, __FIRSTNAME__, __OTHER1__..__OTHER5__",
                    },
                    "email_from": {
                        "type": "string",
                        "description": "Sender address shown to recipients, e.g. 'My Company <contact@mycompany.example>'",
                    },
                },
                "required": ["title", "subject", "body", "email_from"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="add_mailing_target",
            description=(
                "Add one recipient to a mass mailing (POST /mailings/{id}/createTarget, Dolibarr >= 23). "
                "lastname/firstname feed __LASTNAME__/__FIRSTNAME__; other is one ';'-separated string feeding "
                "__OTHER1__..__OTHER5__. Target only generic professional addresses (a shared or role-based "
                "company address), never personal mailboxes (prenom.nom@...): the address format, not its "
                "domain, tells a personal mailbox — when in doubt, exclude the address and log the reason "
                "in the campaign report. "
            )
            + _EMAILING_COMPLIANCE,  # noqa: W503
            inputSchema={
                "type": "object",
                "properties": {
                    "mailing_id": {"type": "integer", "description": "Mailing id (rowid)"},
                    "email": {"type": "string", "description": "Recipient email address (generic professional address only)"},
                    "lastname": {"type": "string", "description": "Recipient last name (feeds __LASTNAME__)"},
                    "firstname": {"type": "string", "description": "Recipient first name (feeds __FIRSTNAME__)"},
                    "other": {"type": "string", "description": "';'-separated values feeding __OTHER1__..__OTHER5__"},
                },
                "required": ["mailing_id", "email"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_email_template",
            description=(
                "Update an email template (PUT /emailtemplates/{id}, Dolibarr >= 23). Only the given fields "
                "change: Dolibarr merges them into the fetched template. 'id' and 'datec' are refused by "
                "Dolibarr, and a non-admin user can only update templates they own (fk_user). Returns the "
                "updated template; to retire a template without breaking references, use active=0 instead "
                "of deleting it. "
            )
            + _EMAILING_COMPLIANCE,  # noqa: W503
            inputSchema={
                "type": "object",
                "properties": {
                    "template_id": {"type": "integer", "description": "Template id (rowid)"},
                    "label": {"type": "string", "description": "Unique template label"},
                    "topic": {"type": "string", "description": "Email subject (supports substitution variables)"},
                    "type_template": {"type": "string", "description": "Template type, e.g. 'facture_send', 'propal_send'"},
                    "content": {"type": "string", "description": "Email body, HTML allowed (supports substitution variables)"},
                    "lang": {"type": "string", "description": "Language code, e.g. 'fr_FR' or 'fr_FR:UTF-8'"},
                    "active": {"type": "integer", "enum": [0, 1], "description": "1 = template usable"},
                    "private": {"type": "integer", "enum": [0, 1], "description": "1 = visible by its owner only"},
                    "joinfiles": {
                        "type": "integer",
                        "enum": [0, 1],
                        "description": "1 = attach joined files when sending",
                    },
                    "position": {"type": "integer", "description": "Display position (x01..x99 as integer)"},
                    "enabled": {"type": "string", "description": "Condition expression for when the template is offered"},
                    "module": {"type": "string", "description": "Module that owns the template, e.g. 'facture'"},
                },
                "required": ["template_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_email_template",
            description=(
                "Delete an email template (DELETE /emailtemplates/{id}, Dolibarr >= 23). A non-admin user "
                "can only delete templates they own (fk_user check). Deleting a template never touches the "
                "traces of already-sent mailings: their campaigns and the recipient statuses stay in "
                "Dolibarr. Prefer active=0 via update_email_template when the template must stay "
                "referenced. Compliance reminder (GDPR (EU) 2016/679): deleting a template is not a way to "
                "erase the record of a past campaign — sent campaigns and their opt-out traces are kept."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "template_id": {"type": "integer", "description": "Template id (rowid)"},
                },
                "required": ["template_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_mailing",
            description=(
                "Update a mass mailing (PUT /mailings/{id}, Dolibarr >= 23). Only the given fields change: "
                "Dolibarr merges them into the fetched campaign ('subject' is sent as 'sujet'). Refuses a "
                "campaign that was already sent (status 2=sent partially, 3=sent completely): the record "
                "of what was sent must stay authentic. Review the content and the recipient list before "
                "validating and sending from the Dolibarr Mailing UI. "
            )
            + _EMAILING_COMPLIANCE,  # noqa: W503
            inputSchema={
                "type": "object",
                "properties": {
                    "mailing_id": {"type": "integer", "description": "Mailing id (rowid)"},
                    "title": {"type": "string", "description": "Internal campaign name"},
                    "subject": {"type": "string", "description": "Email subject (sent as 'sujet')"},
                    "body": {
                        "type": "string",
                        "description": "Email body, HTML allowed; supports __EMAIL__, __LASTNAME__, __FIRSTNAME__, __OTHER1__..__OTHER5__",
                    },
                    "email_from": {
                        "type": "string",
                        "description": "Sender address shown to recipients, e.g. 'My Company <contact@mycompany.example>'",
                    },
                },
                "required": ["mailing_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_mailing",
            description=(
                "Delete a mass mailing (DELETE /mailings/{id}, Dolibarr >= 23), only when it carries no "
                "sending trace: a campaign already sent (status 2 or 3) or with any recipient whose target "
                "status is 1=sent, 2=read, 3=read and unsubscribed is refused — Dolibarr would delete the "
                "recipients along with the campaign, and traces of already-sent mailings are never deleted. "
                "A draft or validated campaign whose recipients were all unsent (0=not sent, -1=error) can "
                "be deleted; archive a sent campaign from the Dolibarr Mailing UI instead. Compliance "
                "reminder (GDPR (EU) 2016/679, accountability): the refusal protects the record of past "
                "communications and the opt-out traces; erasing a recipient list to hide a past campaign "
                "is not supported."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "mailing_id": {"type": "integer", "description": "Mailing id (rowid)"},
                },
                "required": ["mailing_id"],
                "additionalProperties": False,
            },
        ),
        # Emailing substitution tags reference (static, no Dolibarr call)
        Tool(
            name="get_emailing_substitution_fields",
            description=(
                "Reference catalogue of the substitution tags (fields) usable in the emailing tools, "
                "with a short description and, for the mailing recipient tags, the add_mailing_target "
                "parameter they come from. Pass context=mailing for the tags resolved per recipient "
                "when a mass mailing is sent from the Dolibarr Mailing UI (__EMAIL__, __LASTNAME__, "
                "__FIRSTNAME__, __OTHER1__..__OTHER5__, __UNSUBSCRIBE__, __CHECK_READ__), or "
                "context=email_template for the tags resolved when Dolibarr sends an email template "
                "(__REF__, __THIRDPARTY_NAME__, __USER_SIGNATURE__, __MYCOMPANY_NAME__); without "
                "context both catalogues are returned. Static reference built from the Dolibarr "
                "source: no Dolibarr instance is called, and the enabled modules and version decide "
                "which tags are actually resolved at sending time. " + _EMAILING_COMPLIANCE_SHORT
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "context": {
                        "type": "string",
                        "enum": ["mailing", "email_template"],
                        "description": "Restrict the catalogue to one context; omit to return both",
                    },
                },
                "additionalProperties": False,
            },
        ),
        # Extrafields (definitions + values on objects, FR-17)
        Tool(
            name="get_extrafields",
            description=(
                "List extrafield DEFINITIONS (GET /setup/extrafields). ADMIN-ONLY upstream (the GET list also "
                "allows the logins listed in the API_LOGINS_ALLOWED_FOR_GET_EXTRAFIELDS constant); a 403 is "
                "returned as a structured error. Optional elementtype filter — aliases 'thirdparty'→'societe' "
                "and 'contact'→'socpeople' are normalized client-side, any other value passes through — and "
                "raw sqlfilters passthrough (same trust level as extra_sqlfilters: the string is NOT escaped). "
                "The upstream nested map {elementtype: {name: {...}}} is flattened into a list of records, "
                "each carrying elementtype + name + the definition fields; an empty result yields []."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "elementtype": {
                        "type": "string",
                        "description": (
                            "Filter by element type, e.g. 'societe', 'product', 'facture', 'projet', 'member' "
                            "(aliases 'thirdparty'→'societe', 'contact'→'socpeople' normalized)"
                        ),
                    },
                    "sqlfilters": {
                        "type": "string",
                        "description": "Raw Dolibarr sqlfilters string, passed through unchanged",
                    },
                },
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_extrafield",
            description=(
                "Fetch one extrafield DEFINITION (GET /setup/extrafields/{elementtype}/{attrname}). ADMIN-ONLY "
                "upstream; a 403 or 404 ('Extrafield not found from attrname and elementtype') is returned as "
                "a structured error. Aliases 'thirdparty'→'societe' and 'contact'→'socpeople' are normalized "
                "client-side. The single-record nested map is flattened to one record with elementtype + name "
                "+ the definition fields."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "elementtype": {
                        "type": "string",
                        "description": "Element type, e.g. 'societe', 'product', 'facture' (aliases normalized)",
                    },
                    "attrname": {
                        "type": "string",
                        "description": "Attribute name (code) of the extrafield, e.g. 'my_field'",
                    },
                },
                "required": ["elementtype", "attrname"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="create_extrafield",
            description=(
                "Create an extrafield DEFINITION (POST /setup/extrafields/{elementtype}/{attrname}). ADMIN-ONLY "
                "upstream. Required: label (upstream answers 400 if absent) and type; upstream answers 409 on "
                "a duplicate attrname. Optional: size, pos, unique, required, default, param, alwayseditable, "
                "perms, list, help, computed, totalizable, printable, langfile. Aliases 'thirdparty'→'societe' "
                "and 'contact'→'socpeople' are normalized client-side (upstream maps them only on GET). "
                'Returns {"id": <new definition id>}.'
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "elementtype": {
                        "type": "string",
                        "description": "Element type, e.g. 'societe', 'product', 'facture', 'projet', 'member' (aliases normalized)",
                    },
                    "attrname": {
                        "type": "string",
                        "description": "Attribute name (code) of the extrafield; object payloads use it as options_<attrname>",
                    },
                    "label": {"type": "string", "description": "Human-readable label (REQUIRED upstream: 400 if absent)"},
                    "type": {
                        "type": "string",
                        "description": (
                            "Field type, e.g. 'varchar', 'text', 'int', 'double', 'boolean', 'date', 'datetime', "
                            "'select', 'sellist', 'chbox', 'radio', 'link', 'mail', 'phone', 'url', 'price', 'numeric'"
                        ),
                    },
                    "size": {"type": ["string", "integer"], "description": "Field size, e.g. 255 for a varchar"},
                    "pos": {"type": "integer", "description": "Display position"},
                    "unique": {"type": "integer", "enum": [0, 1], "description": "1 = value must be unique"},
                    "required": {"type": "integer", "enum": [0, 1], "description": "1 = field is mandatory"},
                    "default": {"type": ["string", "number"], "description": "Default value"},
                    "param": {
                        "type": "string",
                        "description": "Additional parameters, e.g. 'table:key:label' options for sellist/select types",
                    },
                    "alwayseditable": {
                        "type": "integer",
                        "enum": [0, 1],
                        "description": "1 = editable even when the object is locked",
                    },
                    "perms": {"type": "string", "description": "Permission string required to view/edit the field"},
                    "list": {"type": "integer", "enum": [0, 1], "description": "1 = shown in object lists"},
                    "help": {"type": "string", "description": "Help text shown on the field"},
                    "computed": {"type": "string", "description": "Computed expression (for computed fields)"},
                    "totalizable": {"type": "integer", "enum": [0, 1], "description": "1 = field can be totalized on lists"},
                    "printable": {"type": "integer", "enum": [0, 1], "description": "1 = field is printable on documents"},
                    "langfile": {
                        "type": "string",
                        "description": "Language file holding the label translations, e.g. 'mymodule@mymodule' (returned as 'langs' by the GET endpoints)",
                    },
                },
                "required": ["elementtype", "attrname", "label", "type"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="update_extrafield",
            description=(
                "Update an extrafield DEFINITION (PUT /setup/extrafields/{elementtype}/{attrname}). ADMIN-ONLY "
                "upstream. Upstream quirk: PUT requires label and reads ~16 keys directly, so a partial body "
                "would NULL the unmentioned fields — the tool therefore GETs the current definition first "
                "(404 propagates), merges the provided fields over it ('langs' maps to 'langfile') and PUTs "
                "the full merged record; only the fields you pass change. Aliases 'thirdparty'→'societe' and "
                "'contact'→'socpeople' are normalized client-side. Returns {\"id\": <definition id>}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "elementtype": {
                        "type": "string",
                        "description": "Element type, e.g. 'societe', 'product', 'facture', 'projet', 'member' (aliases normalized)",
                    },
                    "attrname": {
                        "type": "string",
                        "description": "Attribute name (code) of the extrafield",
                    },
                    "label": {"type": "string", "description": "Human-readable label"},
                    "type": {
                        "type": "string",
                        "description": (
                            "Field type, e.g. 'varchar', 'text', 'int', 'double', 'boolean', 'date', 'datetime', "
                            "'select', 'sellist', 'chbox', 'radio', 'link', 'mail', 'phone', 'url', 'price', 'numeric'"
                        ),
                    },
                    "size": {"type": ["string", "integer"], "description": "Field size, e.g. 255 for a varchar"},
                    "pos": {"type": "integer", "description": "Display position"},
                    "unique": {"type": "integer", "enum": [0, 1], "description": "1 = value must be unique"},
                    "required": {"type": "integer", "enum": [0, 1], "description": "1 = field is mandatory"},
                    "default": {"type": ["string", "number"], "description": "Default value"},
                    "param": {
                        "type": "string",
                        "description": "Additional parameters, e.g. 'table:key:label' options for sellist/select types",
                    },
                    "alwayseditable": {
                        "type": "integer",
                        "enum": [0, 1],
                        "description": "1 = editable even when the object is locked",
                    },
                    "perms": {"type": "string", "description": "Permission string required to view/edit the field"},
                    "list": {"type": "integer", "enum": [0, 1], "description": "1 = shown in object lists"},
                    "help": {"type": "string", "description": "Help text shown on the field"},
                    "computed": {"type": "string", "description": "Computed expression (for computed fields)"},
                    "totalizable": {"type": "integer", "enum": [0, 1], "description": "1 = field can be totalized on lists"},
                    "printable": {"type": "integer", "enum": [0, 1], "description": "1 = field is printable on documents"},
                    "langfile": {
                        "type": "string",
                        "description": "Language file holding the label translations, e.g. 'mymodule@mymodule' (returned as 'langs' by the GET endpoints)",
                    },
                },
                "required": ["elementtype", "attrname"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="delete_extrafield",
            description=(
                "Delete an extrafield DEFINITION (DELETE /setup/extrafields/{elementtype}/{attrname}). "
                "ADMIN-ONLY upstream; a 404 is returned as a structured error. Aliases 'thirdparty'→'societe' "
                "and 'contact'→'socpeople' are normalized client-side (upstream maps them only on GET). "
                "Deleting a definition does not delete the values already stored on objects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "elementtype": {
                        "type": "string",
                        "description": "Element type, e.g. 'societe', 'product', 'facture' (aliases normalized)",
                    },
                    "attrname": {
                        "type": "string",
                        "description": "Attribute name (code) of the extrafield",
                    },
                },
                "required": ["elementtype", "attrname"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_object_extrafields",
            description=(
                "Read the extrafield VALUES of one object (GET {route}/{id} for the curated object_type enum: "
                "thirdparty→thirdparties, contact→contacts, product→products, project→projects, "
                "invoice→invoices, order→orders, proposal→proposals, member→members, ticket→tickets, "
                "supplier_invoice→supplierinvoices, supplier_order→supplierorders, contract→contracts, "
                "shipment→shipments, intervention→interventions). Extracts the 'array_options' dict of the "
                "object response and strips one leading 'options_' prefix from each key, returning "
                "{attrname: value}. Related write: set_object_extrafields — partial array_options PUTs are "
                "safe only on Dolibarr >= 20.0.4 (PR #29237; destructive on 17.0–18.0.6/20.0.0–20.0.3)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "object_type": {
                        "type": "string",
                        "enum": EXTRAFIELD_OBJECT_TYPES,
                        "description": "Object type (curated enum mapped to its Dolibarr REST route)",
                    },
                    "object_id": {"type": "integer", "description": "Object id (rowid)"},
                },
                "required": ["object_type", "object_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="set_object_extrafields",
            description=(
                "Set extrafield VALUES on one object (PUT {route}/{id} with body "
                '{"array_options": {"options_<attrname>": value, ...}}; keys are prefixed with \'options_\' '
                "unless already prefixed, and validated against ^[a-zA-Z0-9_]+$ client-side). Partial updates "
                "are SAFE on Dolibarr >= 20.0.4 (PR #29237: upstream fetches the object first and applies only "
                "the provided keys — destructive on 17.0–18.0.6/20.0.0–20.0.3, hence the supported >= 21). "
                "'intervention' is REFUSED (upstream PUT /interventions/{id} exists only since Dolibarr "
                "22.0.0). Upstream caveats surface as structured errors: ticket PUT 409 on closed/canceled "
                "tickets, invoice/supplier-invoice protected fields. On success the object is re-read and the "
                "fresh {attrname: value} map is returned."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "object_type": {
                        "type": "string",
                        "enum": EXTRAFIELD_OBJECT_TYPES,
                        "description": "Object type (curated enum mapped to its Dolibarr REST route; 'intervention' refused)",
                    },
                    "object_id": {"type": "integer", "description": "Object id (rowid)"},
                    "values": {
                        "type": "object",
                        "description": (
                            'Map of extrafield attrname → value, e.g. {"my_field": "abc"}; keys must match '
                            "^[a-zA-Z0-9_]+$ and are sent as options_<attrname>"
                        ),
                        "additionalProperties": True,
                    },
                },
                "required": ["object_type", "object_id", "values"],
                "additionalProperties": False,
            },
        ),
        # Raw API Access
        Tool(
            name="dolibarr_raw_api",
            description=(
                "Documented fallback: low-level escape hatch to call any Dolibarr REST endpoint directly, for "
                "operations no typed tool covers yet (uncovered modules, extrafields, one-offs). Prefer the typed "
                "tools first — every call here is journaled server-side (method + endpoint only) and a recurrent "
                "endpoint becomes the next typed tool. Pass confirmation_reason with a short human-readable "
                "justification; it is logged with the call. You must pass a valid Dolibarr API path and parameters "
                "yourself; the server does not validate them. Incorrect usage can cause errors or side effects "
                "(such as creating or deleting unexpected data). Disabled unless MCP_ENABLE_RAW_API=true."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "description": "HTTP method",
                        "enum": ["GET", "POST", "PUT", "DELETE"],
                    },
                    "endpoint": {
                        "type": "string",
                        "description": "Dolibarr API endpoint path (e.g. '/thirdparties', '/invoices/123'). Must be a valid existing endpoint.",
                    },
                    "params": {
                        "type": "object",
                        "description": "Query parameters",
                    },
                    "data": {
                        "type": "object",
                        "description": "Request payload for POST/PUT requests",
                    },
                    "confirmation_reason": {
                        "type": "string",
                        "description": "Short human-readable justification for this raw call (logged server-side, max 500 chars)",
                        "maxLength": 500,
                    },
                },
                "required": ["method", "endpoint"],
                "additionalProperties": False,
            },
        ),
    ]


@server.call_tool()
async def handle_call_tool(name: str, arguments: dict):
    """Handle all tool calls using the DolibarrClient."""
    current_tool_name.set(name)

    try:
        # Initialize the config and client
        config = Config()

        # In OAuth mode the request carries the authenticated user's own
        # DOLIBARR_API_KEY (resolved by OAuthAuthMiddleware); use it so API
        # calls run with that user's rights instead of the bootstrap key.
        oauth_api_key = current_oauth_api_key.get()
        if oauth_api_key:
            config.dolibarr_api_key = oauth_api_key

        if not is_tool_allowed(name, config):
            denied = {
                "error": "Forbidden",
                "status": 403,
                "message": f"Tool '{name}' is disabled by server policy " "(MCP_READ_ONLY / MCP_ENABLE_RAW_API).",
            }
            return _error_result(denied)

        async with DolibarrClient(config) as client:

            # System & Info
            if name == "test_connection":
                result = await client.get_status()
                if "success" not in result:
                    result = {"status": "success", "message": "API connection working", "data": result}

            elif name == "get_status":
                result = await client.get_status()

            elif name == "get_dictionary":
                result = await client.get_dictionary(arguments["name"])

            elif name == "get_docs":
                status = await client.get_status()
                version = None
                if isinstance(status, dict):
                    success = status.get("success")
                    if isinstance(success, dict):
                        version = success.get("dolibarr_version")
                    if version is None:
                        version = status.get("dolibarr_version")
                topic = arguments.get("topic", "overview")
                if topic not in ("overview", "documents", "recurring_templates", "conventions", "category_filters"):
                    topic = "overview"
                result = {
                    "dolibarr_version": version,
                    "server_version": __version__,
                    "topic": topic,
                    "available_topics": ["overview", "documents", "recurring_templates", "conventions", "category_filters"],
                    **_SERVER_DOCS,
                }
                if topic != "overview":
                    result["topic_content"] = _DOCS_TOPICS[topic]

            elif name == "feedback":
                # Only the two declared fields are journaled; anything else in arguments is ignored.
                message = str(arguments["message"])[:2000]
                tool = arguments.get("tool")
                logging.getLogger(__name__).info("client_feedback %s", json.dumps({"tool": tool, "message": message}))
                result = {"status": "logged", "note": "One JSON line journaled server-side (tool + message only)."}

            # Search Tools
            elif name == "search_products_by_ref":
                ref_prefix = _escape_sqlfilter(arguments["ref_prefix"])
                limit = arguments.get("limit", 20)
                sqlfilters = f"(t.ref:like:'{ref_prefix}%')"
                result = await client.search_products(
                    sqlfilters=sqlfilters, limit=limit, category_id=arguments.get("category_id")
                )

            elif name == "search_customers":
                query = _escape_sqlfilter(arguments["query"])
                limit = arguments.get("limit", 20)
                sqlfilters = f"((t.nom:like:'%{query}%') OR (t.name_alias:like:'%{query}%'))"
                result = await client.search_customers(
                    sqlfilters=sqlfilters,
                    limit=limit,
                    category_id=arguments.get("category_id"),
                    mode=arguments.get("mode", 0),
                )

            elif name == "search_invoice_lines":
                result = await client.search_invoice_lines(
                    query=arguments["query"],
                    invoice_type=arguments.get("invoice_type", "any"),
                    match=arguments.get("match", "contains"),
                    limit=arguments.get("limit", 20),
                    max_invoices=arguments.get("max_invoices", 100),
                )

            elif name == "search_thirdparties":
                query_text = arguments.get("query")
                siren = arguments.get("siren")
                siret = arguments.get("siret")
                if not (query_text or siren or siret):
                    raise ValueError("Provide at least one of query, siren or siret")
                kind = arguments.get("kind", "any")
                limit = arguments.get("limit", 20)
                if kind not in ("customer", "supplier", "any"):
                    raise ValueError(f"Invalid kind: {kind!r} (expected customer, supplier or any)")
                conditions = []
                if query_text:
                    escaped = _escape_sqlfilter(str(query_text))
                    conditions.append(f"((t.nom:like:'%{escaped}%') OR (t.name_alias:like:'%{escaped}%'))")
                if siren:
                    conditions.append(f"(t.siren:=:'{_escape_sqlfilter(str(siren))}')")
                if siret:
                    conditions.append(f"(t.siret:=:'{_escape_sqlfilter(str(siret))}')")
                sqlfilters = " AND ".join(conditions)
                if kind == "customer":
                    sqlfilters += " AND (t.client:!=:0)"
                elif kind == "supplier":
                    sqlfilters += " AND (t.fournisseur:=:1)"
                result = await client.search_thirdparties(
                    sqlfilters=sqlfilters,
                    limit=limit,
                    category_id=arguments.get("category_id"),
                    mode=arguments.get("mode", 0),
                )

            elif name == "search_products_by_label":
                label_search = _escape_sqlfilter(arguments["label_search"])
                limit = arguments.get("limit", 20)
                sqlfilters = f"(t.label:like:'%{label_search}%')"
                result = await client.search_products(
                    sqlfilters=sqlfilters, limit=limit, category_id=arguments.get("category_id")
                )

            elif name == "resolve_product_ref":
                ref = arguments["ref"]
                ref_esc = _escape_sqlfilter(ref)
                sqlfilters = f"(t.ref:like:'{ref_esc}')"
                products = await client.search_products(sqlfilters=sqlfilters, limit=2)

                if not products:
                    result = {"status": "not_found", "message": f"Product with ref '{ref}' not found"}
                elif len(products) == 1:
                    result = {"status": "ok", "product": products[0]}
                else:
                    # Check if one is exact match
                    exact_matches = [p for p in products if p.get("ref") == ref]
                    if len(exact_matches) == 1:
                        result = {"status": "ok", "product": exact_matches[0]}
                    else:
                        result = {
                            "status": "ambiguous",
                            "message": f"Multiple products found for ref '{ref}'",
                            "products": products,
                        }

            # User Management
            elif name == "get_users":
                result = await client.get_users(limit=arguments.get("limit", 100), page=arguments.get("page", 1))

            elif name == "get_user_by_id":
                result = await client.get_user_by_id(arguments["user_id"])

            elif name == "get_user_rights":
                result = await client.get_user_rights(arguments.get("user_id"))

            elif name == "create_user":
                result = await client.create_user(**arguments)

            elif name == "update_user":
                user_id = arguments.pop("user_id")
                result = await client.update_user(user_id, **arguments)

            elif name == "delete_user":
                result = await client.delete_user(arguments["user_id"])

            # Customer Management
            elif name == "get_customers":
                client_type = arguments.get("client")
                if client_type is not None and client_type not in (0, 1, 2, 3):
                    raise ValueError(f"Invalid client: {client_type!r} (expected 0, 1, 2 or 3)")
                sort_by = arguments.get("sort_by")
                if sort_by is not None and sort_by not in ("id", "name", "client"):
                    raise ValueError(f"Invalid sort_by: {sort_by!r} (expected id, name or client)")
                sort_order = arguments.get("sort_order", "asc")
                if sort_order not in ("asc", "desc"):
                    raise ValueError(f"Invalid sort_order: {sort_order!r} (expected asc or desc)")
                result = await client.get_customers(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    client=client_type,
                    idprof2_empty=arguments.get("idprof2_empty"),
                    sort_by=sort_by,
                    sort_order=sort_order,
                    fields=arguments.get("fields"),
                    town_contains=arguments.get("town_contains"),
                    ids=arguments.get("ids"),
                    category_id=arguments.get("category_id"),
                    mode=arguments.get("mode", 0),
                    include_total=arguments.get("include_total", False),
                )

            elif name == "get_customer_by_id":
                result = await client.get_customer_by_id(arguments["customer_id"])

            elif name == "create_customer":
                result = await client.create_customer(**arguments)

            elif name == "update_customer":
                customer_id = arguments.pop("customer_id")
                result = await client.update_customer(customer_id, **arguments)

            elif name == "batch_update_customers":
                result = await client.batch_update_customers(arguments["items"])

            elif name == "delete_customer":
                result = await client.delete_customer(arguments["customer_id"])

            elif name == "get_categories":
                categories = await client.get_categories(
                    type=arguments.get("type", "thirdparty"), limit=arguments.get("limit", 100)
                )
                label_query = arguments.get("query")
                if label_query:
                    needle = str(label_query).lower()
                    categories = [c for c in categories if needle in str(c.get("label", "")).lower()]
                result = categories

            elif name == "get_thirdparties_by_category":
                result = await client.get_thirdparties_by_category(
                    arguments["category_id"],
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    mode=arguments.get("mode", 0),
                    include_total=arguments.get("include_total", False),
                )

            elif name == "category_has_objects":
                result = await client.category_has_objects(arguments["category_id"], arguments["type"])

            elif name == "get_suppliers":
                result = await client.get_suppliers(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    category_id=arguments.get("category_id"),
                    include_total=arguments.get("include_total", False),
                )

            elif name == "get_members":
                result = await client.get_members(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    category_id=arguments.get("category_id"),
                )

            elif name == "set_thirdparty_category":
                action = arguments.get("action", "add")
                if action not in ("add", "remove"):
                    raise ValueError(f"Invalid action: {action!r} (expected add or remove)")
                result = await client.set_thirdparty_category(arguments["customer_id"], arguments["category_id"], action=action)

            # Product Management
            elif name == "get_products":
                result = await client.get_products(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    category_id=arguments.get("category_id"),
                )

            elif name == "get_product_by_id":
                result = await client.get_product_by_id(arguments["product_id"])

            elif name == "create_product":
                result = await client.create_product(**arguments)

            elif name == "update_product":
                product_id = arguments.pop("product_id")
                result = await client.update_product(product_id, **arguments)

            elif name == "delete_product":
                result = await client.delete_product(arguments["product_id"])

            # Invoice Management
            elif name == "get_invoices":
                limit = max(1, min(int(arguments.get("limit", 20)), INVOICE_LIST_MAX_LIMIT))
                sort_by = arguments.get("sort_by", "date")
                sort_order = arguments.get("sort_order", "desc")
                if sort_by not in INVOICE_SORT_FIELDS:
                    raise ValueError(f"sort_by must be one of {sorted(INVOICE_SORT_FIELDS)}")
                if sort_order not in ("asc", "desc"):
                    raise ValueError("sort_order must be 'asc' or 'desc'")
                invoices = await client.get_invoices(
                    limit=limit,
                    status=arguments.get("status"),
                    customer_id=arguments.get("customer_id"),
                    page=max(0, int(arguments.get("page", 0))),
                    sortfield=INVOICE_SORT_FIELDS[sort_by],
                    sortorder=sort_order.upper(),
                )
                if arguments.get("full"):
                    result = invoices
                else:
                    result = [_summarize_invoice(inv) for inv in invoices]

            elif name == "get_invoice_by_id":
                result = await client.get_invoice_by_id(arguments["invoice_id"])

            elif name == "create_invoice":
                result = await client.create_invoice(**arguments)

            elif name == "update_invoice":
                invoice_id = arguments.pop("invoice_id")
                result = await client.update_invoice(invoice_id, **arguments)

            elif name == "delete_invoice":
                result = await client.delete_invoice(arguments["invoice_id"])

            elif name == "create_invoice_draft":
                # Map customer_id to socid for the API
                if "customer_id" in arguments:
                    arguments["socid"] = arguments.pop("customer_id")

                # Map project_id to fk_project if present
                if "project_id" in arguments:
                    arguments["fk_project"] = arguments.pop("project_id")

                result = await client.create_invoice(**arguments)

            elif name == "add_invoice_line":
                invoice_id = arguments.pop("invoice_id")
                result = await client.add_invoice_line(invoice_id, **arguments)

            elif name == "update_invoice_line":
                invoice_id = arguments.pop("invoice_id")
                line_id = arguments.pop("line_id")
                result = await client.update_invoice_line(invoice_id, line_id, **arguments)

            elif name == "delete_invoice_line":
                invoice_id = arguments.pop("invoice_id")
                line_id = arguments.pop("line_id")
                result = await client.delete_invoice_line(invoice_id, line_id)

            elif name == "set_invoice_project":
                invoice_id = arguments.pop("invoice_id")
                project_id = arguments.pop("project_id")
                result = await client.update_invoice(invoice_id, fk_project=project_id)

            elif name == "validate_invoice":
                invoice_id = arguments.pop("invoice_id")
                result = await client.validate_invoice(invoice_id, **arguments)

            elif name == "pay_invoice":
                invoice_id = arguments.pop("invoice_id")
                result = await client.pay_invoice(invoice_id, **arguments)

            elif name == "get_invoice_payments":
                result = await client.get_invoice_payments(
                    arguments["invoice_id"], direction=arguments.get("direction", "customer")
                )

            # Supplier Invoice Management
            elif name == "get_supplier_invoices":
                limit = max(1, min(int(arguments.get("limit", 20)), INVOICE_LIST_MAX_LIMIT))
                sort_by = arguments.get("sort_by", "date")
                sort_order = arguments.get("sort_order", "desc")
                if sort_by not in INVOICE_SORT_FIELDS:
                    raise ValueError(f"sort_by must be one of {sorted(INVOICE_SORT_FIELDS)}")
                if sort_order not in ("asc", "desc"):
                    raise ValueError("sort_order must be 'asc' or 'desc'")
                # Dolibarr sqlfilters on /supplierinvoices need the t. prefix and only
                # honor one condition per call, so map at most one filter here.
                conditions = []
                if arguments.get("supplier_id") is not None:
                    conditions.append(f"(t.fk_soc:=:{int(arguments['supplier_id'])})")
                if arguments.get("ref_supplier"):
                    ref_supplier = _escape_sqlfilter(str(arguments["ref_supplier"]))
                    conditions.append(f"(t.ref_supplier:=:'{ref_supplier}')")
                if arguments.get("status"):
                    status_ids = {label: code for code, label in INVOICE_STATUS_LABELS.items()}
                    if arguments["status"] not in status_ids:
                        raise ValueError(f"status must be one of {sorted(status_ids)}")
                    conditions.append(f"(t.fk_statut:=:{status_ids[arguments['status']]})")
                if len(conditions) > 1:
                    raise ValueError(
                        "get_supplier_invoices accepts a single filter condition per call "
                        "(combined sqlfilters return 0 rows); call it once per condition"
                    )
                invoices = await client.get_supplier_invoices(
                    limit=limit,
                    sqlfilters=conditions[0] if conditions else None,
                    page=max(0, int(arguments.get("page", 0))),
                    sortfield=INVOICE_SORT_FIELDS[sort_by],
                    sortorder=sort_order.upper(),
                )
                result = [_summarize_supplier_invoice(inv) for inv in invoices]

            elif name == "list_unpaid_invoices":
                # FR-12.1: unified customer+supplier listing, typed filters only.
                raw = await client.list_unpaid_invoices(
                    direction=arguments.get("direction", "both"),
                    socid=arguments.get("socid"),
                    date_from=arguments.get("date_from"),
                    date_to=arguments.get("date_to"),
                    paid=arguments.get("paid"),
                    limit=max(1, min(int(arguments.get("limit", 100)), 200)),
                    page=max(0, int(arguments.get("page", 0))),
                )
                result = {}
                if "customer" in raw:
                    result["customer"] = [{**_summarize_invoice(inv), "direction": "customer"} for inv in raw["customer"]]
                if "supplier" in raw:
                    result["supplier"] = [
                        {**_summarize_supplier_invoice(inv), "direction": "supplier"} for inv in raw["supplier"]
                    ]

            elif name == "create_supplier_invoice":
                result = await client.create_supplier_invoice(**arguments)

            elif name == "add_supplier_invoice_line":
                invoice_id = arguments.pop("invoice_id")
                result = await client.add_supplier_invoice_line(invoice_id, **arguments)

            elif name == "update_supplier_invoice_line":
                invoice_id = arguments.pop("invoice_id")
                line_id = arguments.pop("line_id")
                result = await client.update_supplier_invoice_line(invoice_id, line_id, **arguments)

            elif name == "validate_supplier_invoice":
                invoice_id = arguments.pop("invoice_id")
                result = await client.validate_supplier_invoice(invoice_id, **arguments)

            elif name == "set_supplier_invoice_to_draft":
                result = await client.set_supplier_invoice_to_draft(arguments["invoice_id"])

            elif name == "set_supplier_invoice_paid":
                result = await client.set_supplier_invoice_paid(arguments["invoice_id"])

            elif name == "update_supplier_invoice":
                invoice_id = arguments.pop("invoice_id")
                result = await client.update_supplier_invoice(invoice_id, **arguments)

            elif name == "pay_supplier_invoice":
                invoice_id = arguments.pop("invoice_id")
                result = await client.pay_supplier_invoice(invoice_id, **arguments)

            # Supplier Recurring Invoice Templates
            elif name == "get_supplier_invoice_templates":
                templates = await client.get_supplier_invoice_templates(
                    limit=max(1, min(int(arguments.get("limit", 100)), 200)),
                    supplier_id=arguments.get("supplier_id"),
                    page=max(0, int(arguments.get("page", 0))),
                )
                result = [_summarize_supplier_invoice_template(t) for t in templates]

            elif name == "get_supplier_invoice_template":
                template = await client.get_supplier_invoice_template(arguments["template_id"])
                result = _summarize_supplier_invoice_template(template)
                result["lines"] = [_summarize_supplier_invoice_template_line(line) for line in template.get("lines", [])]

            elif name == "update_supplier_invoice_template":
                template_id = arguments.pop("template_id")
                result = await client.update_supplier_invoice_template(template_id, **arguments)

            elif name == "update_supplier_invoice_template_line":
                template_id = arguments.pop("template_id")
                line_id = arguments.pop("line_id")
                result = await client.update_supplier_invoice_template_line(template_id, line_id, **arguments)

            # Bank Management
            elif name == "get_bank_accounts":
                accounts = await client.get_bank_accounts(limit=max(1, min(int(arguments.get("limit", 100)), 200)))
                result = [_summarize_bank_account(a) for a in accounts]

            elif name == "get_bank_lines":
                account_id = arguments.pop("account_id")
                lines = await client.get_bank_lines(
                    account_id,
                    from_date=arguments.get("from"),
                    to_date=arguments.get("to"),
                    label_contains=arguments.get("label_contains"),
                    num_releve=arguments.get("num_releve"),
                    amount=arguments.get("amount"),
                    limit=max(1, min(int(arguments.get("limit", 100)), 1000)),
                )
                result = [_summarize_bank_line(line) for line in lines]

            elif name == "get_bank_line_links":
                result = await client.get_bank_line_links(
                    arguments["account_id"], [int(line_id) for line_id in arguments["line_ids"]]
                )

            elif name == "create_bank_line":
                account_id = arguments.pop("account_id")
                result = await client.create_bank_line(account_id, **arguments)

            # Social Contributions
            elif name == "get_social_contributions":
                contributions = await client.get_social_contributions(
                    limit=max(1, min(int(arguments.get("limit", 100)), 200)),
                    page=max(1, int(arguments.get("page", 1))),
                    period=arguments.get("period"),
                    type=arguments.get("type"),
                    paid=arguments.get("paid"),
                )
                result = [_summarize_social_contribution(c) for c in contributions]

            elif name == "create_social_contribution":
                result = await client.create_social_contribution(**arguments)

            elif name == "update_social_contribution":
                contribution_id = arguments.pop("contribution_id")
                result = await client.update_social_contribution(contribution_id, **arguments)

            elif name == "add_social_contribution_payment":
                contribution_id = arguments.pop("contribution_id")
                result = await client.add_social_contribution_payment(contribution_id, **arguments)

            # Order Management
            elif name == "get_orders":
                result = await client.get_orders(
                    limit=arguments.get("limit", 100), status=arguments.get("status"), ref=arguments.get("ref")
                )

            elif name == "get_order_by_id":
                result = await client.get_order_by_id(arguments["order_id"])

            elif name == "create_order":
                result = await client.create_order(**arguments)

            elif name == "update_order":
                order_id = arguments.pop("order_id")
                result = await client.update_order(order_id, **arguments)

            elif name == "delete_order":
                result = await client.delete_order(arguments["order_id"])

            # Proposal Management
            elif name == "get_proposals":
                limit = max(1, min(int(arguments.get("limit", 20)), INVOICE_LIST_MAX_LIMIT))
                sort_by = arguments.get("sort_by", "date")
                sort_order = arguments.get("sort_order", "desc")
                if sort_by not in PROPOSAL_SORT_FIELDS:
                    raise ValueError(f"sort_by must be one of {sorted(PROPOSAL_SORT_FIELDS)}")
                if sort_order not in ("asc", "desc"):
                    raise ValueError("sort_order must be 'asc' or 'desc'")
                status = arguments.get("status")
                if status is not None and status not in PROPOSAL_STATUS_CODES:
                    raise ValueError(f"status must be one of {list(PROPOSAL_STATUS_CODES)}")
                proposals = await client.get_proposals(
                    limit=limit,
                    customer_id=arguments.get("customer_id"),
                    status=PROPOSAL_STATUS_CODES[status] if status is not None else None,
                    page=max(0, int(arguments.get("page", 0))),
                    sortfield=PROPOSAL_SORT_FIELDS[sort_by],
                    sortorder=sort_order.upper(),
                )
                if arguments.get("full"):
                    result = proposals
                else:
                    result = [_summarize_proposal(p) for p in proposals]

            elif name == "get_proposal_by_id":
                result = await client.get_proposal_by_id(arguments["proposal_id"])

            elif name == "create_proposal":
                result = await client.create_proposal(**arguments)

            elif name == "update_proposal":
                proposal_id = arguments.pop("proposal_id")
                result = await client.update_proposal(proposal_id, **arguments)

            elif name == "delete_proposal":
                result = await client.delete_proposal(arguments["proposal_id"])

            elif name == "add_proposal_line":
                proposal_id = arguments.pop("proposal_id")
                result = await client.add_proposal_line(proposal_id, **arguments)

            elif name == "update_proposal_line":
                proposal_id = arguments.pop("proposal_id")
                line_id = arguments.pop("line_id")
                result = await client.update_proposal_line(proposal_id, line_id, **arguments)

            elif name == "delete_proposal_line":
                result = await client.delete_proposal_line(arguments["proposal_id"], arguments["line_id"])

            elif name == "validate_proposal":
                result = await client.validate_proposal(arguments["proposal_id"])

            # Supplier Proposals (Price Requests)
            elif name == "get_supplier_proposals":
                limit = max(1, min(int(arguments.get("limit", 20)), INVOICE_LIST_MAX_LIMIT))
                sort_by = arguments.get("sort_by", "date")
                sort_order = arguments.get("sort_order", "desc")
                if sort_by not in SUPPLIER_PROPOSAL_SORT_FIELDS:
                    raise ValueError(f"sort_by must be one of {sorted(SUPPLIER_PROPOSAL_SORT_FIELDS)}")
                if sort_order not in ("asc", "desc"):
                    raise ValueError("sort_order must be 'asc' or 'desc'")
                status = arguments.get("status")
                if status is not None and status not in SUPPLIER_PROPOSAL_STATUS_CODES:
                    raise ValueError(f"status must be one of {list(SUPPLIER_PROPOSAL_STATUS_CODES)}")
                proposals = await client.get_supplier_proposals(
                    limit=limit,
                    supplier_id=arguments.get("supplier_id"),
                    status=SUPPLIER_PROPOSAL_STATUS_CODES[status] if status is not None else None,
                    page=max(0, int(arguments.get("page", 0))),
                    sortfield=SUPPLIER_PROPOSAL_SORT_FIELDS[sort_by],
                    sortorder=sort_order.upper(),
                )
                if arguments.get("full"):
                    result = proposals
                else:
                    result = [_summarize_supplier_proposal(p) for p in proposals]

            elif name == "get_supplier_proposal_by_id":
                result = await client.get_supplier_proposal_by_id(arguments["supplier_proposal_id"])

            elif name == "create_supplier_proposal":
                result = await client.create_supplier_proposal(**arguments)

            elif name == "update_supplier_proposal":
                supplier_proposal_id = arguments.pop("supplier_proposal_id")
                result = await client.update_supplier_proposal(supplier_proposal_id, **arguments)

            elif name == "delete_supplier_proposal":
                result = await client.delete_supplier_proposal(arguments["supplier_proposal_id"])

            elif name == "add_supplier_proposal_line":
                # POST /supplierproposals/{id}/line exists only on Dolibarr >= 25.0.0
                # (no 24.0.x backport): read the instance version and refuse on older
                # versions instead of letting the call hit a missing route.
                version = await _dolibarr_version(client)
                if version is None or version < (25, 0, 0):
                    result = {
                        "error": "Unsupported Dolibarr version",
                        "status": 501,
                        "message": (
                            "add_supplier_proposal_line requires Dolibarr 25.0.0 or newer: the REST route "
                            "POST /supplierproposals/{id}/line was added in 25.0.0 and has no 24.0.x "
                            "backport, and this instance does not report a compatible version. On older "
                            "versions a price request has no line endpoint at all: add lines from the "
                            "Dolibarr UI."
                        ),
                    }
                else:
                    supplier_proposal_id = arguments.pop("supplier_proposal_id")
                    result = await client.add_supplier_proposal_line(supplier_proposal_id, **arguments)

            elif name == "get_supplier_orders":
                limit = max(1, min(int(arguments.get("limit", 20)), INVOICE_LIST_MAX_LIMIT))
                sort_by = arguments.get("sort_by", "date")
                sort_order = arguments.get("sort_order", "desc")
                if sort_by not in SUPPLIER_ORDER_SORT_FIELDS:
                    raise ValueError(f"sort_by must be one of {sorted(SUPPLIER_ORDER_SORT_FIELDS)}")
                if sort_order not in ("asc", "desc"):
                    raise ValueError("sort_order must be 'asc' or 'desc'")
                status = arguments.get("status")
                if status is not None and status not in SUPPLIER_ORDER_STATUS_FILTERS:
                    raise ValueError(f"status must be one of {list(SUPPLIER_ORDER_STATUS_FILTERS)}")
                orders = await client.get_supplier_orders(
                    limit=limit,
                    supplier_id=arguments.get("supplier_id"),
                    status=status,
                    page=max(0, int(arguments.get("page", 0))),
                    sortfield=SUPPLIER_ORDER_SORT_FIELDS[sort_by],
                    sortorder=sort_order.upper(),
                )
                if arguments.get("full"):
                    result = orders
                else:
                    result = [_summarize_supplier_order(o) for o in orders]

            elif name == "get_supplier_order_by_id":
                result = await client.get_supplier_order_by_id(arguments["supplier_order_id"])

            elif name == "create_supplier_order":
                result = await client.create_supplier_order(**arguments)

            elif name == "update_supplier_order":
                supplier_order_id = arguments.pop("supplier_order_id")
                result = await client.update_supplier_order(supplier_order_id, **arguments)

            elif name == "delete_supplier_order":
                result = await client.delete_supplier_order(arguments["supplier_order_id"])

            elif name == "add_supplier_order_line":
                # POST /supplierorders/{id}/lines exists only on Dolibarr >= 23.0.0:
                # read the instance version and refuse on older versions.
                version = await _dolibarr_version(client)
                if version is None or version < (23, 0, 0):
                    result = {
                        "error": "Unsupported Dolibarr version",
                        "status": 501,
                        "message": (
                            "add_supplier_order_line requires Dolibarr 23.0.0 or newer: the REST route "
                            "POST /supplierorders/{id}/lines was added in 23.0.0 and this instance "
                            "does not report a compatible version. On older versions add lines from "
                            "the Dolibarr UI."
                        ),
                    }
                else:
                    supplier_order_id = arguments.pop("supplier_order_id")
                    result = await client.add_supplier_order_line(supplier_order_id, **arguments)

            elif name == "validate_supplier_order":
                result = await client.validate_supplier_order(
                    arguments["supplier_order_id"],
                    warehouse_id=int(arguments.get("warehouse_id", 0)),
                )

            elif name == "approve_supplier_order":
                result = await client.approve_supplier_order(
                    arguments["supplier_order_id"],
                    warehouse_id=int(arguments.get("warehouse_id", 0)),
                )

            elif name == "send_supplier_order":
                result = await client.send_supplier_order(
                    arguments["supplier_order_id"],
                    arguments["date"],
                    method=int(arguments.get("method", 0)),
                    comment=arguments.get("comment", ""),
                )

            elif name == "receive_supplier_order":
                result = await client.receive_supplier_order(
                    arguments["supplier_order_id"],
                    lines=arguments["lines"],
                    comment=arguments.get("comment", ""),
                )

            # Contact Management
            elif name == "get_contacts":
                result = await client.get_contacts(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    category_id=arguments.get("category_id"),
                    thirdparty_ids=arguments.get("thirdparty_ids"),
                )

            elif name == "get_contact_by_id":
                result = await client.get_contact_by_id(arguments["contact_id"])

            elif name == "create_contact":
                result = await client.create_contact(**arguments)

            elif name == "update_contact":
                contact_id = arguments.pop("contact_id")
                result = await client.update_contact(contact_id, **arguments)

            elif name == "delete_contact":
                result = await client.delete_contact(arguments["contact_id"])

            # Project Management
            elif name == "get_projects":
                result = await client.get_projects(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    status=arguments.get("status"),
                    ref=arguments.get("ref"),
                    category_id=arguments.get("category_id"),
                )

            elif name == "get_project_by_id":
                result = await client.get_project_by_id(arguments["project_id"])

            elif name == "search_projects":
                query = _escape_sqlfilter(arguments["query"])
                limit = arguments.get("limit", 20)
                sqlfilters = f"((t.ref:like:'%{query}%') OR (t.title:like:'%{query}%'))"
                result = await client.search_projects(
                    sqlfilters=sqlfilters, limit=limit, category_id=arguments.get("category_id")
                )

            elif name == "create_project":
                result = await client.create_project(**arguments)

            elif name == "update_project":
                project_id = arguments.pop("project_id")
                result = await client.update_project(project_id, **arguments)

            elif name == "delete_project":
                result = await client.delete_project(arguments["project_id"])

            # Project tasks & consumed time
            elif name == "create_task":
                result = await client.create_task(
                    project_id=arguments["project_id"],
                    ref=arguments["ref"],
                    label=arguments["label"],
                )

            elif name == "add_task_time":
                result = await client.add_task_time(
                    task_id=arguments["task_id"],
                    date=arguments["date"],
                    duration=arguments["duration"],
                    user_id=arguments.get("user_id", 0),
                    note=arguments.get("note", ""),
                )

            elif name == "update_task_time":
                result = await client.update_task_time(
                    task_id=arguments["task_id"],
                    timespent_id=arguments["timespent_id"],
                    date=arguments["date"],
                    duration=arguments["duration"],
                    user_id=arguments.get("user_id", 0),
                    note=arguments.get("note", ""),
                )

            elif name == "delete_task_time":
                result = await client.delete_task_time(
                    task_id=arguments["task_id"],
                    timespent_id=arguments["timespent_id"],
                )

            elif name == "get_task_timespent":
                result = await client.get_task_timespent(arguments["task_id"])

            elif name == "get_project_timespent":
                result = await client.get_project_timespent(arguments["project_id"])

            # Interventions (fichinter)
            elif name == "get_interventions":
                result = await client.get_interventions(
                    limit=arguments.get("limit", 100), page=arguments.get("page", 1), ref=arguments.get("ref")
                )

            elif name == "get_intervention":
                result = await client.get_intervention(arguments["intervention_id"])

            elif name == "create_intervention":
                result = await client.create_intervention(
                    project_id=arguments["project_id"],
                    socid=arguments["socid"],
                    description=arguments["description"],
                )

            elif name == "add_intervention_line":
                result = await client.add_intervention_line(
                    intervention_id=arguments["intervention_id"],
                    description=arguments["description"],
                    date=arguments["date"],
                    duration=arguments["duration"],
                )

            # Agenda events
            elif name == "create_agenda_event":
                result = await client.create_agenda_event(
                    label=arguments["label"],
                    datep=arguments["datep"],
                    datef=arguments["datef"],
                    userownerid=arguments["userownerid"],
                    type_code=arguments.get("type_code"),
                    type=arguments.get("type"),
                    socid=arguments.get("socid"),
                    percentage=arguments.get("percentage"),
                    note=arguments.get("note"),
                    contact_id=arguments.get("contact_id"),
                )

            elif name == "get_agenda_event":
                result = await client.get_agenda_event(arguments["event_id"])

            # Documents
            elif name == "get_documents":
                modulepart = arguments["modulepart"]
                ref = arguments.get("ref")
                obj_id = arguments.get("id")
                if not ref and obj_id is None:
                    return _error_result(
                        {
                            "error": "Bad Request",
                            "status": 400,
                            "message": "Provide either 'ref' or 'id'.",
                        }
                    )
                if modulepart == "supplier_invoice":
                    # The stored path embeds the numeric id: resolve whichever of ref/id is missing.
                    ref, obj_id = await _resolve_supplier_invoice_ref_id(client, ref, obj_id)
                extra = {"subdir": arguments["subdir"]} if arguments.get("subdir") else {}
                if arguments.get("filename_contains"):
                    extra["filename_contains"] = arguments["filename_contains"]
                try:
                    docs = await client.get_documents(modulepart, ref=ref, id=obj_id, **extra)
                except DolibarrAPIError as exc:
                    # The listing endpoint does not implement this modulepart (tax, bank, ...):
                    # degrade explicitly with the path convention and object refs.
                    result = {
                        "modulepart": modulepart,
                        "ref": ref,
                        "id": obj_id,
                        "subdir": arguments.get("subdir"),
                        "listing": "unavailable",
                        "reason": exc.message,
                        "path_convention": _document_path_convention(modulepart),
                        "hint": "Build 'original_file' from path_convention (upload_document returns the "
                        "exact path) and pass it to download_document.",
                    }
                else:
                    result = [
                        _summarize_document(
                            d,
                            original_file=(
                                DolibarrClient._document_original_file(
                                    "supplier_invoice", d.get("relativename") or d.get("name") or "", ref=ref, id=obj_id
                                )
                                if modulepart == "supplier_invoice"
                                else None
                            ),
                        )
                        for d in docs
                    ]

            elif name == "download_document":
                downloaded = await client.download_document(arguments["modulepart"], arguments["original_file"])
                return _document_contents(
                    downloaded,
                    arguments["modulepart"],
                    arguments["original_file"],
                    include_file=arguments.get("include_file", True),
                )

            elif name == "upload_document":
                modulepart = arguments["modulepart"]
                ref = arguments.get("ref")
                obj_id = arguments.get("id")
                subdir = arguments.get("subdir")
                # FR-10.1: ref and subdir are mutually exclusive (Dolibarr answers a silent
                # HTTP 500 when both are sent — swagger: "subdir Only if $ref is not provided").
                if ref and subdir:
                    field_to_remove = "'subdir'" if modulepart in ("tax", "bank") else "'ref'"
                    raise ValueError(
                        f"ref and subdir are mutually exclusive: remove {field_to_remove} " f"for modulepart={modulepart!r}."
                    )
                # FR-10.2: imposed modulepart mapping.
                if modulepart == "tax" and ref:
                    raise ValueError("modulepart='tax' requires subdir = the social-charge rowid, never ref.")
                if modulepart == "bank" and ref:
                    raise ValueError("modulepart='bank' requires subdir = the bank line id, never ref.")
                if modulepart == "supplier_invoice" and subdir:
                    raise ValueError("modulepart='supplier_invoice' requires ref = the document reference, never subdir.")
                if modulepart == "supplier_invoice":
                    ref, obj_id = await _resolve_supplier_invoice_ref_id(client, ref, obj_id)
                result = await client.upload_document(
                    modulepart,
                    filename=arguments["filename"],
                    filecontent=arguments["filecontent"],
                    ref=ref,
                    id=obj_id,
                    subdir=subdir,
                    overwrite=arguments.get("overwrite", True),
                )

            elif name == "delete_document":
                result = await client.delete_document(arguments["modulepart"], arguments["original_file"])

            # Ticket Management
            elif name == "get_tickets":
                result = await client.get_tickets(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    status=arguments.get("status"),
                )

            elif name == "get_ticket_by_ref":
                result = await client.get_ticket_by_ref(arguments["ref"])

            elif name == "search_tickets":
                query = _escape_sqlfilter(arguments["query"])
                limit = arguments.get("limit", 20)
                sqlfilters = f"((t.ref:like:'%{query}%') OR (t.subject:like:'%{query}%') " f"OR (t.track_id:like:'%{query}%'))"
                result = await client.search_tickets(sqlfilters=sqlfilters, limit=limit)

            elif name == "create_ticket":
                result = await client.create_ticket(**arguments)

            elif name == "add_ticket_message":
                result = await client.add_ticket_message(**arguments)

            elif name == "update_ticket":
                ticket_id = arguments.pop("ticket_id", None)
                ref = arguments.pop("ref", None)
                result = await client.update_ticket(ticket_id=ticket_id, ref=ref, **arguments)

            elif name == "get_emailing_substitution_fields":
                context = arguments.get("context")
                if context is None:
                    result = _EMAILING_SUBSTITUTION_CATALOG
                elif context in _EMAILING_SUBSTITUTION_CATALOG:
                    result = _EMAILING_SUBSTITUTION_CATALOG[context]
                else:
                    valid = ", ".join(sorted(_EMAILING_SUBSTITUTION_CATALOG))
                    result = {
                        "error": "Invalid context",
                        "status": 400,
                        "message": f"Unknown context '{context}'. Valid values: {valid}.",
                    }

            # Raw API Access
            elif name == "pay_vat":
                result = await client.pay_vat(
                    declaration_id=arguments["declaration_id"],
                    amount=arguments["amount"],
                    datepaye=arguments["datepaye"],
                    payment_type_id=arguments["payment_type_id"],
                    accountid=arguments["accountid"],
                    num_payment=arguments.get("num_payment"),
                    note=arguments.get("note"),
                    closepaidvat=arguments.get("closepaidvat", 1),
                )

            # Emailing (email templates & mass mailings)
            elif name == "get_email_templates":
                result = await client.get_email_templates(
                    limit=arguments.get("limit", 100),
                    page=arguments.get("page", 1),
                    type_template=arguments.get("type_template"),
                    active=arguments.get("active"),
                )

            elif name == "get_email_template":
                result = await client.get_email_template(
                    template_id=arguments.get("template_id"),
                    label=arguments.get("label"),
                )

            elif name == "create_email_template":
                result = await client.create_email_template(data=arguments)

            elif name == "get_mailings":
                result = await client.get_mailings(limit=arguments.get("limit", 100), page=arguments.get("page", 1))

            elif name == "get_mailing":
                result = await client.get_mailing(arguments["mailing_id"])

            elif name == "get_mailing_targets":
                result = await client.get_mailing_targets(
                    arguments["mailing_id"], limit=arguments.get("limit", 100), page=arguments.get("page", 1)
                )

            elif name == "create_mailing":
                result = await client.create_mailing(**arguments)

            elif name == "add_mailing_target":
                result = await client.add_mailing_target(**arguments)

            elif name == "update_email_template":
                template_id = arguments.pop("template_id")
                result = await client.update_email_template(template_id, data=arguments)

            elif name == "delete_email_template":
                result = await client.delete_email_template(arguments["template_id"])

            elif name == "update_mailing":
                result = await client.update_mailing(**arguments)

            elif name == "delete_mailing":
                result = await client.delete_mailing(arguments["mailing_id"])

            # Extrafields (definitions + values on objects)
            elif name == "get_extrafields":
                result = await client.get_extrafields(
                    elementtype=arguments.get("elementtype"),
                    sqlfilters=arguments.get("sqlfilters"),
                )

            elif name == "get_extrafield":
                result = await client.get_extrafield(arguments["elementtype"], arguments["attrname"])

            elif name == "create_extrafield":
                elementtype = arguments.pop("elementtype")
                attrname = arguments.pop("attrname")
                result = await client.create_extrafield(elementtype, attrname, data=arguments)

            elif name == "update_extrafield":
                elementtype = arguments.pop("elementtype")
                attrname = arguments.pop("attrname")
                result = await client.update_extrafield(elementtype, attrname, data=arguments)

            elif name == "delete_extrafield":
                result = await client.delete_extrafield(arguments["elementtype"], arguments["attrname"])

            elif name == "get_object_extrafields":
                result = await client.get_object_extrafields(arguments["object_type"], arguments["object_id"])

            elif name == "set_object_extrafields":
                result = await client.set_object_extrafields(
                    arguments["object_type"], arguments["object_id"], arguments["values"]
                )

            elif name == "dolibarr_raw_api":
                confirmation_reason = arguments.pop("confirmation_reason", None)
                # FR-9.9: journal identifiers only — method + endpoint path (+ reason), never params/data payloads.
                logging.getLogger(__name__).warning(
                    "raw_api_call %s",
                    json.dumps(
                        {
                            "method": arguments.get("method"),
                            "endpoint": arguments.get("endpoint"),
                            "confirmation_reason": str(confirmation_reason)[:500] if confirmation_reason else None,
                        }
                    ),
                )
                result = await client.dolibarr_raw_api(**arguments)

            else:
                result = {"error": f"Unknown tool: {name}"}

        return [TextContent(type="text", text=json.dumps(result, indent=2))]

    except DolibarrAPIError as e:
        # Renew on API failure: a 401/403 means the cached per-user key was
        # revoked/rotated - drop it so the next request re-resolves it.
        if e.status_code in (401, 403) and current_oauth_api_key.get():
            invalidate_cached_api_key(oauth_module.active_api_key_cache, current_oauth_cache_key.get())
        error_payload = e.response_data or {
            "error": "Dolibarr API Error",
            "status": e.status_code or 500,
            "message": str(e),
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        return _error_result(error_payload)

    except Exception as e:
        correlation_id = str(uuid.uuid4())
        error_result = {
            "error": "Internal Server Error",
            "status": 500,
            "message": f"Tool execution failed: {str(e)}",
            "correlation_id": correlation_id,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        print(f"🔥 Tool execution error ({correlation_id}): {e}", file=sys.stderr)  # Debug logging
        return _error_result(error_result)


@asynccontextmanager
async def test_api_connection(config: Config | None = None):
    """Test API connection and yield client if successful."""
    created_config = False
    api_ok = False
    try:
        if config is None:
            config = Config()
            created_config = True

        # Check if environment variables are set
        if not config.dolibarr_url or config.dolibarr_url == "https://your-dolibarr-instance.com/api/index.php":
            print("⚠️  Warning: DOLIBARR_URL not configured in .env file", file=sys.stderr)
            print("⚠️  Using placeholder URL - API calls will fail", file=sys.stderr)
            print("📝 Please configure your .env file with valid Dolibarr credentials", file=sys.stderr)
            yield False  # Configuration incomplete
            return

        if not config.api_key or config.api_key == "your_dolibarr_api_key_here":
            print("⚠️  Warning: DOLIBARR_API_KEY not configured in .env file", file=sys.stderr)
            print("⚠️  API authentication will fail", file=sys.stderr)
            print("📝 Please configure your .env file with valid Dolibarr credentials", file=sys.stderr)
            yield False  # Configuration incomplete
            return

        async with DolibarrClient(config) as client:
            print("🧪 Testing Dolibarr API connection...", file=sys.stderr)
            result = await client.get_status()
            if "success" in result or "dolibarr_version" in str(result):
                print("✅ Dolibarr API connection successful", file=sys.stderr)
                print("🎯 Full CRUD operations available for all Dolibarr modules", file=sys.stderr)
                api_ok = True
            else:
                print(f"⚠️  API test returned unexpected result: {result}", file=sys.stderr)
                print("⚠️  Server will start but API calls may fail", file=sys.stderr)
                api_ok = False
    except Exception as e:
        print(f"⚠️  API test error: {e}", file=sys.stderr)
        if config is None or created_config:
            print("💡 Check your .env file configuration", file=sys.stderr)
        print("⚠️  Server will start but API calls may fail", file=sys.stderr)
        api_ok = False

    yield api_ok


async def _run_stdio_server(_config: Config) -> None:
    """Run the MCP server over STDIO (default)."""
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="dolibarr-mcp",
                server_version=__version__,
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


class BearerAuthMiddleware:
    """Pure ASGI middleware enforcing `Authorization: Bearer <token>`."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return
        provided = b""
        for key, value in scope.get("headers", []):
            if key == b"authorization":
                provided = value
                break
        if not hmac.compare_digest(provided, self.expected):
            response = Response(
                '{"error": "Unauthorized"}',
                status_code=401,
                media_type="application/json",
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _build_http_app(session_manager: StreamableHTTPSessionManager, config: Config | None = None) -> Starlette:
    """Create Starlette app that forwards to the StreamableHTTP session manager."""
    config = config or Config()

    class ASGIEndpoint:
        """Lightweight adapter so Route treats our handler as an ASGI app."""

        def __init__(self, handler):
            self.handler = handler

        async def __call__(self, scope: Scope, receive: Receive, send: Send):
            await self.handler(scope, receive, send)

    token_validator: SmartAuthTokenValidator | None = None
    api_key_resolver = None
    if config.oauth_enabled:
        if not config.oauth_audience:
            raise RuntimeError(
                "OAUTH_AUDIENCE is required in OAuth mode (MCP_AUTH_MODE=oauth): without it, "
                "tokens issued for another OAuth client would be accepted."
            )
        token_validator = SmartAuthTokenValidator(
            issuer=config.effective_oauth_issuer,
            jwks_uri=config.effective_oauth_jwks_uri,
            audience=config.oauth_audience,
            required_scopes=config.oauth_required_scope_list,
            leeway_seconds=config.oauth_leeway_seconds,
            jwks_cache_seconds=config.oauth_jwks_cache_seconds,
        )
        # After OAuth validation, resolve the authenticated user's own
        # DOLIBARR_API_KEY so API calls run with that user's rights.
        api_key_cache = oauth_module.active_api_key_cache

        userinfo_url = f"{config.effective_oauth_issuer}/oauth/userinfo"

        async def resolve_user_api_key(claims, token):
            # Prefer the user's own key exposed by SmartAuth userinfo (scope
            # "dolibarr_api"): no bootstrap key needed. Fall back to resolving
            # llx_user.api_key through the Dolibarr API with the bootstrap key.
            sub = str(claims.get("sub", ""))
            key = await fetch_userinfo_api_key(
                userinfo_url, token, sub, api_key_cache, cache_ttl_seconds=config.oauth_api_key_cache_ttl_seconds
            )
            if key:
                return key
            user_id = subject_user_id(claims)
            if user_id is None:
                return None
            return await resolve_dolibarr_api_key(
                config.dolibarr_url,
                config.dolibarr_api_key,
                user_id,
                api_key_cache,
                cache_ttl_seconds=config.oauth_api_key_cache_ttl_seconds,
                cache_key=sub,
            )

        api_key_resolver = resolve_user_api_key

    @asynccontextmanager
    async def lifespan(app):
        async with session_manager.run():
            try:
                yield
            finally:
                if token_validator is not None:
                    await token_validator.close()

    async def asgi_handler(scope, receive, send):
        """Adapter to call the StreamableHTTPSessionManager with ASGI signature."""
        await session_manager.handle_request(scope, receive, send)

    async def protected_resource_metadata(scope, receive, send):
        """RFC 9728 Protected Resource Metadata, served without authentication."""
        from starlette.responses import JSONResponse

        await JSONResponse(
            {
                "resource": config.effective_public_url,
                "authorization_servers": [config.effective_oauth_issuer],
                "bearer_methods_supported": ["header"],
                "scopes_supported": config.oauth_required_scope_list or ["openid"],
            }
        )(scope, receive, send)

    asgi_endpoint = ASGIEndpoint(asgi_handler)

    middleware = []
    origins = config.cors_origins
    if origins:
        # CORS only for explicitly allowed origins (MCP_CORS_ORIGINS).
        middleware.append(
            Middleware(
                CORSMiddleware,
                allow_origins=origins,
                allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                allow_headers=["Authorization", "Content-Type", "Accept", "Mcp-Session-Id", "Mcp-Protocol-Version"],
                expose_headers=["Mcp-Session-Id"],
                allow_credentials=False,
            )
        )
    if token_validator is not None:
        # OAuth2 (SmartAuth) is the default authentication for the HTTP listener.
        # Added after CORS so preflight requests are answered before auth.
        middleware.append(
            Middleware(
                OAuthAuthMiddleware,
                validator=token_validator,
                api_key_resolver=api_key_resolver,
                allow_server_key_fallback=config.oauth_allow_server_key_fallback,
            )
        )
    elif config.mcp_http_token:
        # Legacy static bearer token (MCP_AUTH_MODE=token).
        # Added after CORS so preflight requests are answered before auth.
        middleware.append(Middleware(BearerAuthMiddleware, token=config.mcp_http_token))

    routes = []
    if token_validator is not None:
        routes.append(Route("/.well-known/oauth-protected-resource", ASGIEndpoint(protected_resource_metadata), methods=["GET"]))
    routes.extend(
        [
            Route("/", asgi_endpoint, methods=["GET", "POST", "DELETE"]),
            Route("/{path:path}", asgi_endpoint, methods=["GET", "POST", "DELETE"]),
        ]
    )

    return Starlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
    )


async def _run_http_server(config: Config) -> None:
    """Run the MCP server over HTTP (StreamableHTTP)."""
    if not config.http_auth_active and not config.http_host_is_loopback:
        raise RuntimeError(
            f"Refusing to listen on {config.mcp_http_host} without authentication: "
            "configure OAuth2 (SmartAuth, default) or set MCP_HTTP_TOKEN with "
            "MCP_AUTH_MODE=token (or bind MCP_HTTP_HOST to 127.0.0.1)."
        )
    if not config.http_auth_active:
        print("⚠️  No authentication configured - HTTP listener is unauthenticated (loopback only)", file=sys.stderr)
    elif config.oauth_enabled:
        print(f"🔐 OAuth2 authentication via SmartAuth issuer {config.effective_oauth_issuer}", file=sys.stderr)

    session_manager = StreamableHTTPSessionManager(server, json_response=False, stateless=False, session_idle_timeout=86400)
    app = _build_http_app(session_manager, config)
    print(
        f"🌐 Starting MCP HTTP server on {config.mcp_http_host}:{config.mcp_http_port}",
        file=sys.stderr,
    )
    uvicorn_config = uvicorn.Config(
        app,
        host=config.mcp_http_host,
        port=config.mcp_http_port,
        log_level=config.log_level.lower(),
        loop="asyncio",
        access_log=False,
    )
    uvicorn_server = uvicorn.Server(uvicorn_config)
    await uvicorn_server.serve()


async def main():
    """Run the Dolibarr MCP server."""
    config = Config()

    # Test API connection but don't fail if it's not working
    async with test_api_connection(config) as api_ok:
        if not api_ok:
            print("⚠️  Starting server without valid API connection", file=sys.stderr)
            print("📝 Configure your .env file to enable API functionality", file=sys.stderr)
        else:
            print("✅ API connection validated", file=sys.stderr)

    # Run server regardless of API status
    print("🚀 Starting Professional Dolibarr MCP server...", file=sys.stderr)
    print("✅ Server ready with comprehensive ERP management capabilities", file=sys.stderr)
    print("📝 Tools will attempt to connect when called", file=sys.stderr)

    try:
        if config.mcp_transport == "http":
            await _run_http_server(config)
        else:
            await _run_stdio_server(config)
    except Exception as e:
        print(f"💥 Server error: {e}", file=sys.stderr)
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n👋 Server stopped by user", file=sys.stderr)
        sys.exit(0)
    except Exception as e:
        print(f"❌ Server startup error: {e}", file=sys.stderr)
        sys.exit(1)
