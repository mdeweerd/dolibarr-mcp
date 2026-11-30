r"""Integration tests for FR-9 sqlfilters hardening.

Client feedback: "sqlfilters refuse les parenthèses". Reading Dolibarr's parser
(``forgeSQLFromUniversalSearchCriteria`` in ``htdocs/core/lib/functions.lib.php``,
identical on 21.0.0 and 24.0.4): grouping parentheses and AND/OR are fine, but a
parenthesis INSIDE a criterion value is rejected (regex ``[^\(\)]+`` on the value)
with HTTP 400 "Bad syntax of the search string". ``_escape_sqlfilter`` now maps
apostrophes AND parentheses to the LIKE wildcard ``_``.

Acceptance criteria (run against a real instance):
- a search query containing parentheses does not error (no 400);
- ``get_customers`` with combined filters (client + idprof2_empty + sort + fields,
  i.e. nested parentheses and OR in one sqlfilters) is accepted and the field
  projection is applied;
- ``search_thirdparties`` by siren/siret is accepted (exact match on idprof1/idprof2).

Marked ``integration``: needs ``DOLIBARR_URL`` and ``DOLIBARR_API_KEY``.
"""

import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Tuple

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from dolibarr_mcp import Config  # noqa: E402

pytestmark = pytest.mark.integration


def _config() -> Config:
    try:
        config = Config.from_env()
        config.validate_config()
    except ValueError:
        pytest.skip("No valid Dolibarr configuration available")
    return config


@asynccontextmanager
async def mcp_session() -> AsyncGenerator[Tuple[ClientSession, Any], None]:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "dolibarr_mcp.dolibarr_mcp_server"],
        env={key: value for key, value in os.environ.items() if value is not None},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session, None


def _tool_payload(result) -> Any:
    assert not result.isError, f"tool call failed: {result.content}"
    content = result.content[0]
    assert isinstance(content, TextContent)
    return json.loads(content.text)


@pytest.mark.asyncio
async def test_search_query_with_parentheses_does_not_400():
    """A query containing parentheses must not make Dolibarr reject the sqlfilters.

    A 404 ("not found" = empty result set) is acceptable; a 400 "Bad syntax of the
    search string" is not.
    """
    _config()
    async with mcp_session() as (session, _):
        result = await session.call_tool("search_thirdparties", {"query": "ACME (SARL)"})
        if result.isError:
            content = result.content[0]
            assert isinstance(content, TextContent)
            payload = json.loads(content.text)
            assert payload.get("code") == 404, f"unexpected error: {payload}"
        else:
            assert isinstance(_tool_payload(result), list)


@pytest.mark.asyncio
async def test_get_customers_combined_filters_accepted():
    """client + idprof2_empty + sort_by + fields: nested parens + OR in one sqlfilters."""
    _config()
    async with mcp_session() as (session, _):
        result = await session.call_tool(
            "get_customers",
            {
                "client": 0,
                "idprof2_empty": True,
                "sort_by": "id",
                "sort_order": "asc",
                "fields": ["id", "name", "idprof2"],
                "limit": 10,
            },
        )
        rows = _tool_payload(result)
        assert isinstance(rows, list)
        for row in rows:
            assert set(row) <= {"id", "name", "idprof2"}
            assert not row.get("idprof2")  # empty or missing SIRET


@pytest.mark.asyncio
async def test_search_thirdparties_by_siren_accepted():
    """Exact SIREN lookup on the t.siren column must be accepted.

    A 404 ("not found" = empty result set) is fine; 400 bad syntax or 503
    "Unknown column" would mean the filter itself was rejected.
    """
    _config()
    async with mcp_session() as (session, _):
        result = await session.call_tool("search_thirdparties", {"siren": "000000000"})
        if result.isError:
            content = result.content[0]
            assert isinstance(content, TextContent)
            payload = json.loads(content.text)
            assert payload.get("code") == 404, f"unexpected error: {payload}"
        else:
            assert isinstance(_tool_payload(result), list)


@pytest.mark.asyncio
async def test_get_customers_town_contains_finds_literal_paren_and_percent():
    """The concrete case: find towns containing a literal '(' or '%'.

    SQL LIKE cannot match those literally (and '(' in a value makes sqlfilters
    400), so get_customers filters the town LOCALLY. Creates a third party with
    a special-character town, finds it via town_contains, and cleans up.
    """
    import uuid

    _config()
    tag = uuid.uuid4().hex[:8]
    async with mcp_session() as (session, _):
        soc_id = int(
            _tool_payload(
                await session.call_tool("create_customer", {"name": f"FR9TOWN-{tag}", "town": f"Ville (Test) 100% {tag}"})
            )
        )
        try:
            found = _tool_payload(await session.call_tool("get_customers", {"town_contains": "(", "limit": 100}))
            assert any(int(tp["id"]) == soc_id for tp in found), f"town with '(' not found: {found}"

            found = _tool_payload(await session.call_tool("get_customers", {"town_contains": "%", "limit": 100}))
            assert any(int(tp["id"]) == soc_id for tp in found), f"town with '%' not found: {found}"
        finally:
            await session.call_tool("delete_customer", {"customer_id": soc_id})
