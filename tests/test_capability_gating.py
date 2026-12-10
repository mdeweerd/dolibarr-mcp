"""Unit tests for endpoint-probe capability gating in tools/list (6h cache, no-cache)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as server_mod
from dolibarr_mcp.dolibarr_client import DolibarrAPIError


def _request(no_cache: bool = False) -> SimpleNamespace:
    meta = SimpleNamespace(model_extra={"no-cache": True}) if no_cache else None
    return SimpleNamespace(params=SimpleNamespace(meta=meta))


def _mock_client(**kwargs) -> AsyncMock:
    client = AsyncMock(**kwargs)
    client.__aenter__.return_value = client
    return client


@pytest.fixture(autouse=True)
def _clear_cache():
    server_mod._capability_cache.clear()
    yield
    server_mod._capability_cache.clear()


async def _listed_names(request=None) -> set[str]:
    tools = await server_mod.handle_list_tools(request or _request())
    return {tool.name for tool in tools}


@pytest.mark.asyncio
async def test_social_tools_listed_when_endpoint_available():
    client = _mock_client()
    client.request.return_value = []
    with patch.object(server_mod, "DolibarrClient", return_value=client):
        names = await _listed_names()
    assert server_mod.SOCIAL_CONTRIBUTION_TOOLS <= names


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 501])
async def test_social_tools_hidden_when_endpoint_absent(status):
    client = _mock_client()
    client.request.side_effect = DolibarrAPIError("not found", status_code=status)
    with patch.object(server_mod, "DolibarrClient", return_value=client):
        names = await _listed_names()
    assert not server_mod.SOCIAL_CONTRIBUTION_TOOLS & names
    assert "get_customers" in names  # unrelated tools stay listed


@pytest.mark.asyncio
async def test_probe_result_is_cached():
    client = _mock_client()
    client.request.return_value = []
    with patch.object(server_mod, "DolibarrClient", return_value=client):
        await _listed_names()
        first_count = client.request.await_count
        await _listed_names()
    assert client.request.await_count == first_count


@pytest.mark.asyncio
async def test_no_cache_meta_refreshes_probe():
    client = _mock_client()
    client.request.return_value = []
    with patch.object(server_mod, "DolibarrClient", return_value=client):
        await _listed_names()
        first_count = client.request.await_count
        await _listed_names(_request(no_cache=True))
    assert client.request.await_count == 2 * first_count


@pytest.mark.asyncio
async def test_fail_open_on_transient_error():
    """A 500 must not hide the tools (only 404/501 mean 'endpoint absent')."""
    client = _mock_client()
    client.request.side_effect = DolibarrAPIError("boom", status_code=500)
    with patch.object(server_mod, "DolibarrClient", return_value=client):
        names = await _listed_names()
    assert server_mod.SOCIAL_CONTRIBUTION_TOOLS <= names


@pytest.mark.asyncio
async def test_cache_expires_after_ttl():
    client = _mock_client()
    client.request.return_value = []
    with patch.object(server_mod, "DolibarrClient", return_value=client):
        await _listed_names()
        first_count = client.request.await_count
        # age the cache entry beyond the TTL
        ts, value = server_mod._capability_cache["socialcontributions"]
        server_mod._capability_cache["socialcontributions"] = (
            ts - server_mod.CAPABILITY_CACHE_TTL_SECONDS - 1,
            value,
        )
        await _listed_names()
    # only the expired endpoint is re-probed
    assert client.request.await_count == first_count + 1
