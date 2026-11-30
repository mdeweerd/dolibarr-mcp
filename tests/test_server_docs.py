"""Tests for the server-served knowledge tools: get_docs and feedback (FR-9.8)."""

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as srv
from dolibarr_mcp.dolibarr_mcp_server import handle_call_tool


def _tool(name):
    return next(t for t in srv._all_tools() if t.name == name)


@pytest.mark.asyncio
async def test_get_docs_returns_version_endpoints_limits_quirks():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.get_status = AsyncMock(return_value={"success": {"dolibarr_version": "21.0.1"}})

        result = await handle_call_tool("get_docs", {})

        payload = json.loads(result[0].text)
        assert payload["dolibarr_version"] == "21.0.1"
        assert "thirdparties" in payload["wrapped_endpoints"]
        assert "batch_update_customers" in payload["wrapped_endpoints"]["thirdparties"]
        assert payload["pagination"]["batch_update_max_items"] == 200
        assert any("idprof1/idprof2" in q for q in payload["quirks"])


def test_get_docs_schema_takes_no_arguments():
    schema = _tool("get_docs").inputSchema
    assert schema["properties"] == {}
    assert schema["additionalProperties"] is False


@pytest.mark.asyncio
async def test_feedback_logs_one_json_line_with_declared_fields_only(caplog):
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        with caplog.at_level(logging.INFO, logger="dolibarr_mcp.dolibarr_mcp_server"):
            await handle_call_tool("feedback", {"tool": "get_customers", "message": "needed a filter for records without SIRET"})

        feedback_lines = [r for r in caplog.records if "client_feedback" in r.getMessage()]
        assert len(feedback_lines) == 1
        logged = json.loads(feedback_lines[0].getMessage().split("client_feedback ", 1)[1])
        assert logged == {"tool": "get_customers", "message": "needed a filter for records without SIRET"}
        assert set(logged) == {"tool", "message"}


@pytest.mark.asyncio
async def test_feedback_truncates_long_messages(caplog):
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        with caplog.at_level(logging.INFO, logger="dolibarr_mcp.dolibarr_mcp_server"):
            await handle_call_tool("feedback", {"message": "x" * 5000})

        logged = json.loads(
            [r for r in caplog.records if "client_feedback" in r.getMessage()][0].getMessage().split("client_feedback ", 1)[1]
        )
        assert len(logged["message"]) == 2000


def test_feedback_schema_allows_only_tool_and_message():
    schema = _tool("feedback").inputSchema
    assert schema["required"] == ["message"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"message", "tool"}


def test_feedback_and_get_docs_are_read_tools():
    # They never modify Dolibarr: visible even in MCP_READ_ONLY.
    assert not srv.is_write_tool("feedback")
    assert not srv.is_write_tool("get_docs")
