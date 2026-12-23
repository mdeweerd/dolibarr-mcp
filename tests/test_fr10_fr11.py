"""Tests for FR-10 (upload_document server-side validation) and FR-11 (get_docs topics)."""

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from mcp.types import CallToolResult, TextContent

from dolibarr_mcp import dolibarr_mcp_server as srv
from dolibarr_mcp.dolibarr_mcp_server import handle_call_tool


def _error_text(result: Any) -> str:
    """Extract the text of the first content block of an error result."""
    assert isinstance(result, CallToolResult) and result.isError
    first = result.content[0]
    assert isinstance(first, TextContent)
    return first.text


def _mock_client(MockClient, **methods):
    instance = MockClient.return_value
    instance.__aenter__.return_value = instance
    for name, value in methods.items():
        setattr(instance, name, AsyncMock(return_value=value))
    return instance


def _tool(name):
    return next(t for t in srv._all_tools() if t.name == name)


# ---------------------------------------------------------------------------
# FR-10: upload_document validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_rejects_ref_and_subdir_together():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.upload_document = AsyncMock()
        result = await handle_call_tool(
            "upload_document",
            {
                "modulepart": "invoice",
                "ref": "FA2601-0001",
                "subdir": "some/dir",
                "filename": "scan.pdf",
                "filecontent": "AAAA",
            },
        )
    assert isinstance(result, CallToolResult) and result.isError
    assert "mutually exclusive" in _error_text(result)
    client.upload_document.assert_not_called()


@pytest.mark.asyncio
async def test_upload_tax_requires_subdir_not_ref():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.upload_document = AsyncMock()
        result = await handle_call_tool(
            "upload_document",
            {
                "modulepart": "tax",
                "ref": "SOME-REF",
                "filename": "scan.pdf",
                "filecontent": "AAAA",
            },
        )
    assert isinstance(result, CallToolResult) and result.isError
    text = _error_text(result)
    assert "subdir" in text and "tax" in text
    client.upload_document.assert_not_called()


@pytest.mark.asyncio
async def test_upload_bank_requires_subdir_not_ref():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.upload_document = AsyncMock()
        result = await handle_call_tool(
            "upload_document",
            {
                "modulepart": "bank",
                "ref": "SOME-REF",
                "filename": "releve.pdf",
                "filecontent": "AAAA",
            },
        )
    assert isinstance(result, CallToolResult) and result.isError
    text = _error_text(result)
    assert "subdir" in text and "bank" in text
    client.upload_document.assert_not_called()


@pytest.mark.asyncio
async def test_upload_supplier_invoice_rejects_subdir():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.upload_document = AsyncMock()
        result = await handle_call_tool(
            "upload_document",
            {
                "modulepart": "supplier_invoice",
                "subdir": "123",
                "filename": "scan.pdf",
                "filecontent": "AAAA",
            },
        )
    assert isinstance(result, CallToolResult) and result.isError
    text = _error_text(result)
    assert "supplier_invoice" in text and "ref" in text
    client.upload_document.assert_not_called()


@pytest.mark.asyncio
async def test_upload_tax_with_subdir_passes_validation():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.upload_document = AsyncMock(return_value={"filename": "scan.pdf", "original_file": "123/scan.pdf"})
        result = await handle_call_tool(
            "upload_document",
            {
                "modulepart": "tax",
                "subdir": "123",
                "filename": "scan.pdf",
                "filecontent": "AAAA",
            },
        )
    assert not (isinstance(result, CallToolResult) and result.isError)
    client.upload_document.assert_awaited_once()


# ---------------------------------------------------------------------------
# FR-11: get_docs topics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_docs_default_returns_overview_with_topic_list():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.get_status = AsyncMock(return_value={"success": {"dolibarr_version": "24.0.0"}})
        result = await handle_call_tool("get_docs", {})
    payload = json.loads(result[0].text)
    assert payload["topic"] == "overview"
    assert payload["available_topics"] == ["overview", "documents", "recurring_templates", "conventions", "category_filters"]
    assert "topic_content" not in payload
    assert payload["dolibarr_version"] == "24.0.0"


@pytest.mark.asyncio
async def test_get_docs_documents_topic():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.get_status = AsyncMock(return_value={"success": {"dolibarr_version": "24.0.0"}})
        result = await handle_call_tool("get_docs", {"topic": "documents"})
    payload = json.loads(result[0].text)
    assert payload["topic"] == "documents"
    tc = payload["topic_content"]
    assert "mutually exclusive" in tc["ref_subdir_exclusive"]
    assert tc["mapping_modulepart"]["tax"].startswith("social contribution/tax form")
    assert tc["mapping_modulepart"]["supplier_invoice"].startswith("ref = the document reference")
    assert tc["mapping_modulepart"]["bank"].startswith("bank line")
    assert "euros" in tc["amounts"]
    assert "Validation failed" in tc["errors"]
    assert "original_file" in tc["naming"]


@pytest.mark.asyncio
async def test_get_docs_recurring_templates_topic():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.get_status = AsyncMock(return_value={"success": {"dolibarr_version": "24.0.0"}})
        result = await handle_call_tool("get_docs", {"topic": "recurring_templates"})
    payload = json.loads(result[0].text)
    assert payload["topic"] == "recurring_templates"
    tc = payload["topic_content"]
    assert "llx_facture_fourn_rec" in tc["tables"]
    assert "card-rec.php" in tc["ui_link"]
    assert "generation" in tc["revision_semantics"]


@pytest.mark.asyncio
async def test_get_docs_conventions_topic():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.get_status = AsyncMock(return_value={"success": {"dolibarr_version": "24.0.0"}})
        result = await handle_call_tool("get_docs", {"topic": "conventions"})
    payload = json.loads(result[0].text)
    assert payload["topic"] == "conventions"
    assert "4111" in payload["topic_content"]["social_contribution"]
    assert payload["topic_content"]["supplier_invoice_link"] == "fourn/facture/card.php?facid={id}"


@pytest.mark.asyncio
async def test_get_docs_unknown_topic_falls_back_to_overview():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.get_status = AsyncMock(return_value={"success": {"dolibarr_version": "24.0.0"}})
        result = await handle_call_tool("get_docs", {"topic": "nonexistent"})
    payload = json.loads(result[0].text)
    assert payload["topic"] == "overview"
    assert "topic_content" not in payload


def test_get_docs_schema_has_optional_topic():
    schema = _tool("get_docs").inputSchema
    assert "topic" in schema["properties"]
    assert schema["properties"]["topic"]["default"] == "overview"
    assert "topic" not in schema.get("required", [])
    assert schema["additionalProperties"] is False


def test_server_version_is_date_based():
    # The client caches the schema at connector registration; a deploy does not refresh it,
    # so the version must be bumped on every deploy in YYYYMMDD.<idx> format.
    import re

    from dolibarr_mcp import __version__

    assert re.fullmatch(r"\d{8}\.\d+", __version__), f"version {__version__} is not YYYYMMDD.<idx>"
