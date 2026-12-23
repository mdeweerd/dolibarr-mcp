"""Tests for FR-12.1: list_unpaid_invoices (unified customer+supplier, typed filters)."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as srv
from dolibarr_mcp.dolibarr_mcp_server import handle_call_tool


def _mock_client(MockClient, **methods):
    instance = MockClient.return_value
    instance.__aenter__.return_value = instance
    for name, value in methods.items():
        setattr(instance, name, AsyncMock(return_value=value))
    return instance


def _tool(name):
    return next(t for t in srv._all_tools() if t.name == name)


@pytest.mark.asyncio
async def test_list_unpaid_invoices_both_directions():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(
            MockClient,
            list_unpaid_invoices={
                "customer": [
                    {"id": "1", "ref": "FA2601-0001", "socid": "5", "paye": "0", "total_ttc": "1200.00", "remaintopay": "1200.00"}
                ],
                "supplier": [
                    {
                        "id": "9",
                        "ref": "FSI2601-1",
                        "ref_supplier": "FR-1",
                        "socid": "7",
                        "paye": "0",
                        "total_ttc": "645.38",
                        "remaintopay": "645.38",
                    }
                ],
            },
        )
        result = await handle_call_tool("list_unpaid_invoices", {"direction": "both", "paid": False})
    payload = json.loads(result[0].text)
    assert set(payload.keys()) == {"customer", "supplier"}
    assert payload["customer"][0]["direction"] == "customer"
    assert payload["customer"][0]["socid"] == 5
    assert payload["supplier"][0]["direction"] == "supplier"
    assert payload["supplier"][0]["ref_supplier"] == "FR-1"
    client.list_unpaid_invoices.assert_awaited_once_with(
        direction="both", socid=None, date_from=None, date_to=None, paid=False, limit=100, page=0
    )


@pytest.mark.asyncio
async def test_list_unpaid_invoices_supplier_only_with_date_range():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, list_unpaid_invoices={"supplier": []})
        result = await handle_call_tool(
            "list_unpaid_invoices",
            {"direction": "supplier", "date_from": "2026-01-01", "date_to": "2026-12-31", "socid": 7},
        )
    payload = json.loads(result[0].text)
    assert "customer" not in payload
    assert payload["supplier"] == []
    client.list_unpaid_invoices.assert_awaited_once_with(
        direction="supplier", socid=7, date_from="2026-01-01", date_to="2026-12-31", paid=None, limit=100, page=0
    )


def test_list_unpaid_invoices_is_a_read_tool():
    assert not srv.is_write_tool("list_unpaid_invoices")


def test_list_unpaid_invoices_schema_has_typed_filters_no_sqlfilters():
    schema = _tool("list_unpaid_invoices").inputSchema
    props = schema["properties"]
    assert props["direction"]["enum"] == ["customer", "supplier", "both"]
    assert "date_from" in props and "date_to" in props
    assert "paid" in props and "socid" in props
    assert "sqlfilters" not in props
    assert schema["additionalProperties"] is False


def test_list_unpaid_invoices_description_has_trigger_vocabulary():
    desc = _tool("list_unpaid_invoices").description
    for word in ("unpaid", "outstanding", "due date", "accounts receivable", "accounts payable"):
        assert word in desc, f"missing trigger word: {word}"
