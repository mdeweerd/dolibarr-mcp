"""Tests for FR-13: get_user_rights (403 rights diagnostic tool)."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as srv
from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import DolibarrClient
from dolibarr_mcp.dolibarr_mcp_server import handle_call_tool, is_tool_allowed


def _mock_client(MockClient, **methods):
    instance = MockClient.return_value
    instance.__aenter__.return_value = instance
    for name, value in methods.items():
        setattr(instance, name, AsyncMock(return_value=value))
    return instance


def _tool(name):
    return next(t for t in srv._all_tools() if t.name == name)


# --- Client tests: endpoint choice + exact params ---


@pytest.fixture
def client():
    return DolibarrClient(Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="test_key"))


@pytest.mark.asyncio
async def test_get_user_rights_no_user_id_uses_users_info(client):
    with patch.object(client, "request", new_callable=AsyncMock) as mock_request:
        mock_request.return_value = {"id": 1, "rights": {}}
        result = await client.get_user_rights()
    mock_request.assert_awaited_once_with("GET", "users/info", params={"includepermissions": 1})
    assert result == {"id": 1, "rights": {}}


@pytest.mark.asyncio
async def test_get_user_rights_with_user_id_uses_users_by_id(client):
    with patch.object(client, "request", new_callable=AsyncMock) as mock_request:
        mock_request.return_value = {"id": 42, "rights": {}}
        result = await client.get_user_rights(user_id=42)
    mock_request.assert_awaited_once_with("GET", "users/42", params={"includepermissions": 1})
    assert result == {"id": 42, "rights": {}}


# --- Dispatch tests: omitted and explicit user_id ---


@pytest.mark.asyncio
async def test_dispatch_get_user_rights_omitted_user_id():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_user_rights={"id": 1, "rights": {"read": True}})
        result = await handle_call_tool("get_user_rights", {})
    payload = json.loads(result[0].text)
    assert payload == {"id": 1, "rights": {"read": True}}
    client.get_user_rights.assert_awaited_once_with(None)


@pytest.mark.asyncio
async def test_dispatch_get_user_rights_explicit_user_id():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_user_rights={"id": 7, "rights": {}})
        result = await handle_call_tool("get_user_rights", {"user_id": 7})
    payload = json.loads(result[0].text)
    assert payload == {"id": 7, "rights": {}}
    client.get_user_rights.assert_awaited_once_with(7)


# --- Schema test ---


def test_get_user_rights_schema_user_id_optional():
    schema = _tool("get_user_rights").inputSchema
    assert schema["type"] == "object"
    assert "required" not in schema or "user_id" not in schema.get("required", [])
    assert schema["properties"]["user_id"]["type"] == "integer"
    assert schema["additionalProperties"] is False


# --- Read-only policy: tool is available by default ---


def test_get_user_rights_is_not_a_write_tool():
    assert not srv.is_write_tool("get_user_rights")


def test_get_user_rights_allowed_in_read_only_mode():
    config = Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="test_key", mcp_read_only=True)
    assert is_tool_allowed("get_user_rights", config)


def test_get_user_rights_in_server_docs():
    assert "get_user_rights" in srv._SERVER_DOCS["wrapped_endpoints"]["users"]
