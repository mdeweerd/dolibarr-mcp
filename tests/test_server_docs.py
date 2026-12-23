"""Tests for the server-served knowledge tools: get_docs and feedback (FR-9.8)."""

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as srv
from dolibarr_mcp.config import Config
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


def test_get_docs_schema_has_optional_topic():
    # FR-11: topic is optional, default "overview" (backward compatible with the no-argument call).
    schema = _tool("get_docs").inputSchema
    assert "topic" in schema["properties"]
    assert schema["properties"]["topic"]["default"] == "overview"
    assert "topic" not in schema.get("required", [])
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


@pytest.mark.asyncio
async def test_raw_api_call_logged_with_identifiers_only(monkeypatch, caplog):
    # FR-9.9: the journal carries method + endpoint (+ reason) — never params/data payloads.
    monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
    monkeypatch.setenv("DOLIBARR_API_KEY", "k")
    monkeypatch.setenv("MCP_ENABLE_RAW_API", "true")
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.dolibarr_raw_api = AsyncMock(return_value={"ok": True})

        with caplog.at_level(logging.WARNING, logger="dolibarr_mcp.dolibarr_mcp_server"):
            await handle_call_tool(
                "dolibarr_raw_api",
                {
                    "method": "PUT",
                    "endpoint": "thirdparties/42",
                    "params": {"api_key_hint": "s3cret-value"},
                    "data": {"name": "ACME"},
                    "confirmation_reason": "fix zip on record 42",
                },
            )

        # the API call itself still receives params/data, but not confirmation_reason
        call_kwargs = mock_instance.dolibarr_raw_api.call_args.kwargs
        assert call_kwargs["params"] == {"api_key_hint": "s3cret-value"}
        assert "confirmation_reason" not in call_kwargs

        raw_lines = [r for r in caplog.records if "raw_api_call" in r.getMessage()]
        assert len(raw_lines) == 1
        message = raw_lines[0].getMessage()
        assert "s3cret-value" not in message
        logged = json.loads(message.split("raw_api_call ", 1)[1])
        assert logged == {
            "method": "PUT",
            "endpoint": "thirdparties/42",
            "confirmation_reason": "fix zip on record 42",
        }
        assert set(logged) == {"method", "endpoint", "confirmation_reason"}


def test_raw_api_schema_adds_optional_confirmation_reason_only():
    # FR-9.7/FR-9.10: required list unchanged; confirmation_reason is optional.
    schema = _tool("dolibarr_raw_api").inputSchema
    assert schema["required"] == ["method", "endpoint"]
    assert schema["additionalProperties"] is False
    assert "confirmation_reason" in schema["properties"]


class _AnyClient:
    """Dummy client: any method is an AsyncMock returning {} (enough to prove dispatch)."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __getattr__(self, name):
        mock = AsyncMock(return_value={})
        setattr(self, name, mock)
        return mock


def _cfg(**kw):
    base = {"dolibarr_url": "https://erp.example.com", "dolibarr_api_key": "k"}
    base.update(kw)
    return Config(**base)


def test_every_registered_tool_is_exposed_by_default():
    # Client report: "get_docs is not exposed". Guard: with the default config,
    # every registered tool must be listed — except the raw API, disabled on purpose.
    registered = {t.name for t in srv._all_tools()}
    allowed = {t.name for t in srv._all_tools() if srv.is_tool_allowed(t.name, _cfg())}
    assert len(registered) > 90
    assert registered - allowed == {srv.RAW_API_TOOL}
    # the FR-9 tools reported missing by the client must be in the default listing
    for name in (
        "get_docs",
        "feedback",
        "batch_update_customers",
        "get_categories",
        "get_thirdparties_by_category",
        "set_thirdparty_category",
    ):
        assert name in allowed, name


def test_raw_api_exposed_only_when_enabled():
    names = {t.name for t in srv._all_tools() if srv.is_tool_allowed(t.name, _cfg(mcp_enable_raw_api=True))}
    assert srv.RAW_API_TOOL in names


@pytest.mark.asyncio
async def test_every_registered_tool_has_a_dispatch_branch(monkeypatch):
    # A listed tool without a dispatch branch would answer {"error": "Unknown tool: ..."}.
    monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
    monkeypatch.setenv("DOLIBARR_API_KEY", "k")
    monkeypatch.setenv("MCP_ENABLE_RAW_API", "true")  # include the raw API in the sweep
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        MockClient.return_value = _AnyClient()
        for tool in srv._all_tools():
            result = await handle_call_tool(tool.name, {})
            text = result.content[0].text if hasattr(result, "content") else result[0].text
            assert "Unknown tool" not in text, f"{tool.name} is listed but has no dispatch branch"
