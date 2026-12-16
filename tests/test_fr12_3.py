"""Tests for FR-12.3: fk_soc -> socid fallback normalization in summarize helpers."""

from dolibarr_mcp.dolibarr_mcp_server import (
    _summarize_invoice,
    _summarize_supplier_invoice,
)


def test_summarize_invoice_falls_back_to_fk_soc():
    assert _summarize_invoice({"id": "1", "fk_soc": "42"})["socid"] == 42


def test_summarize_supplier_invoice_falls_back_to_fk_soc():
    assert _summarize_supplier_invoice({"id": "2", "fk_soc": "99"})["socid"] == 99


def test_summarize_invoice_prefers_socid_over_fk_soc():
    assert _summarize_invoice({"id": "3", "socid": "10", "fk_soc": "20"})["socid"] == 10
