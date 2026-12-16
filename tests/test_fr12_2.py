"""Tests for FR-12.2: English trigger vocabulary in back-office tool descriptions."""

from dolibarr_mcp import dolibarr_mcp_server as srv


def _tool(name):
    return next(t for t in srv._all_tools() if t.name == name)


def test_trigger_vocabulary_in_backoffice_descriptions():
    expected = {
        "get_supplier_invoices": ["unpaid supplier invoices", "accounts payable"],
        "get_invoice_payments": ["payment history", "payments on an invoice"],
        "get_social_contributions": ["URSSAF", "CFE", "social charges"],
        "get_bank_lines": ["bank statement", "reconciliation"],
        "get_bank_line_links": ["reconciliation", "rapprochement"],
        "download_document": ["supporting document", "justificatif"],
        "list_unpaid_invoices": ["unpaid", "outstanding", "due date"],
    }
    for tool_name, words in expected.items():
        desc = _tool(tool_name).description
        for word in words:
            assert word in desc, f"{tool_name} description missing trigger word: {word}"
