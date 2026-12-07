"""Tests for MCP server connection checks."""

# pylint: disable=duplicate-code,import-error,missing-function-docstring

import pytest

from dolibarr_mcp import dolibarr_mcp_server
from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import DolibarrAPIError


class _DummyClient:
    """Simple dummy client for test_api_connection success path."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def get_status(self):
        return {"success": {"dolibarr_version": "1.0.0"}}


class _ErrorClient:
    """Dummy client that raises for test_api_connection error path."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def get_status(self):
        raise DolibarrAPIError("boom")


@pytest.mark.asyncio
async def test_api_connection_success(monkeypatch):
    """Yields True when the Dolibarr API status call succeeds."""
    monkeypatch.setattr(dolibarr_mcp_server, "DolibarrClient", lambda config: _DummyClient())
    config = Config(
        dolibarr_url="https://example.com/api/index.php",
        dolibarr_api_key="test_key",
    )

    async with dolibarr_mcp_server.test_api_connection(config) as api_ok:
        assert api_ok is True


@pytest.mark.asyncio
async def test_api_connection_missing_configuration():
    """Yields False when the configuration is incomplete."""
    config = Config(
        dolibarr_url="https://your-dolibarr-instance.com/api/index.php",
        dolibarr_api_key="placeholder_api_key",
    )

    async with dolibarr_mcp_server.test_api_connection(config) as api_ok:
        assert api_ok is False


@pytest.mark.asyncio
async def test_api_connection_with_client_error(monkeypatch):
    """Yields False when the Dolibarr client raises errors."""
    monkeypatch.setattr(dolibarr_mcp_server, "DolibarrClient", lambda config: _ErrorClient())
    config = Config(
        dolibarr_url="https://example.com/api/index.php",
        dolibarr_api_key="test_key",
    )

    async with dolibarr_mcp_server.test_api_connection(config) as api_ok:
        assert api_ok is False


def test_pay_vat_is_a_write_tool_hidden_in_read_only_mode():
    """pay_vat modifies data: it must be blocked when MCP_READ_ONLY is set."""
    assert dolibarr_mcp_server.is_write_tool("pay_vat")

    names = [t.name for t in dolibarr_mcp_server._all_tools()]
    assert "pay_vat" in names

    config_rw = Config(
        dolibarr_url="https://example.com/api/index.php",
        dolibarr_api_key="test_key",
        mcp_read_only=False,
    )
    config_ro = Config(
        dolibarr_url="https://example.com/api/index.php",
        dolibarr_api_key="test_key",
        mcp_read_only=True,
    )
    assert dolibarr_mcp_server.is_tool_allowed("pay_vat", config_rw)
    assert not dolibarr_mcp_server.is_tool_allowed("pay_vat", config_ro)


def _cfg_with_url() -> Config:
    return Config(
        dolibarr_url="https://example.com/api/index.php",
        dolibarr_api_key="test_key",
        mcp_read_only=False,
    )


class _ProbeClient404:
    def __init__(self, config):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, *a, **k):
        raise DolibarrAPIError("Not found", status_code=404, response_data={"error": {"code": 404, "message": "Not found"}})


class _ProbeClient200:
    def __init__(self, config):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, *a, **k):
        return []


@pytest.mark.asyncio
async def test_pay_vat_hidden_when_vatpayments_route_absent(monkeypatch):
    """On Dolibarr 24 (no /vatpayments route, 404) pay_vat is not proposed as a tool."""
    dolibarr_mcp_server._vatpayments_api_cache.clear()
    monkeypatch.setattr(dolibarr_mcp_server, "Config", lambda: _cfg_with_url())
    monkeypatch.setattr(dolibarr_mcp_server, "DolibarrClient", _ProbeClient404)
    names = [t.name for t in await dolibarr_mcp_server.handle_list_tools()]
    assert "pay_vat" not in names


@pytest.mark.asyncio
async def test_pay_vat_listed_when_vatpayments_route_present(monkeypatch):
    """On Dolibarr >= 25 the route answers 200 and pay_vat is listed."""
    dolibarr_mcp_server._vatpayments_api_cache.clear()
    monkeypatch.setattr(dolibarr_mcp_server, "Config", lambda: _cfg_with_url())
    monkeypatch.setattr(dolibarr_mcp_server, "DolibarrClient", _ProbeClient200)
    names = [t.name for t in await dolibarr_mcp_server.handle_list_tools()]
    assert "pay_vat" in names
