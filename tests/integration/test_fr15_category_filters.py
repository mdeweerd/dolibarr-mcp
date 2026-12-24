"""Integration tests for FR-15: native category filters + bounded pagination.

Verified API contract (Dolibarr source, ``htdocs/societe/class/api_thirdparties.class.php``
and siblings): the list endpoints accept a native ``category`` query parameter
(``GET /thirdparties`` also takes ``mode``: 0=either category table, 1=current
customers, 4=current suppliers; ``GET /members``, ``/products``, ``/contacts``,
``/projects`` take ``category``; ``GET /tickets`` has none). ``category_id`` maps to
that parameter; pages are 1-based on the tool side and translated to Dolibarr's
0-based ``page``.

Acceptance criteria (run against a real instance):
- a third party tagged with an existing thirdparty tag is found through
  ``get_customers(category_id=...)`` and ``get_thirdparties_by_category`` (one page),
  and ``category_has_objects`` answers true;
- ``get_suppliers(category_id=...)`` (mode=4 fixed) does NOT return a third party
  tagged in the customer category table — membership is not current status;
- ``limit=0`` is refused on the category-aware list paths (breaking FR-15.4);
- ``category_has_objects`` refuses a type outside its allowlist before any HTTP call.

Marked ``integration``: needs ``DOLIBARR_URL`` and ``DOLIBARR_API_KEY``
pointing at a reachable instance. Fixtures are uniquely named and cleaned up
(untag + delete) so sequential runs on a shared instance do not collide. No
category is created (no tool exists for that): the test reuses an existing
customer-family tag and skips when the instance has none.

FR-16 (``test_fr16_mode0_union_exact_membership_and_mode_subsets``) is the
regression coverage for the upstream mode=0+category join bug: the old native
code fails it on any instance where the supplier category table is empty or
non-empty (404 / row multiplication); the client-side union passes.
"""

import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Tuple

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import InitializeResult, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from dolibarr_mcp import Config  # noqa: E402

pytestmark = pytest.mark.integration


def _config() -> Config:
    """Build the config from the environment, skipping when incomplete."""
    try:
        config = Config.from_env()
        config.validate_config()
    except ValueError:
        pytest.skip("No valid Dolibarr configuration available")
    return config


@asynccontextmanager
async def mcp_session() -> AsyncGenerator[Tuple[ClientSession, InitializeResult], None]:
    """Start the MCP server over STDIO and yield an initialized session.

    Same pattern as tests/integration/test_mcp_server.py.
    """
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "dolibarr_mcp.dolibarr_mcp_server"],
        env={key: value for key, value in os.environ.items() if value is not None},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init_result = await session.initialize()
            yield session, init_result


def _tool_payload(result) -> Any:
    """Extract the JSON payload from a successful MCP tool result."""
    assert not result.isError, f"tool call failed: {result.content}"
    content = result.content[0]
    assert isinstance(content, TextContent)
    return json.loads(content.text)


async def _first_thirdparty_category_id(session: ClientSession) -> int:
    """Return the id of an existing CUSTOMER-family tag, or skip when there is none.

    The customer family is required: the mode=4 assertion below relies on the tag
    living in the customer category table (llx_categorie_societe).
    """
    categories = _tool_payload(await session.call_tool("get_categories", {"type": "customer", "limit": 100}))
    if not categories:
        pytest.skip("No customer-family category on this instance — nothing to filter on")
    return int(categories[0]["id"])


@pytest.mark.asyncio
async def test_native_category_filter_roundtrip():
    """A tagged third party is found via the category filter (mode=0 union), one page at a time."""
    _config()  # skip early when no instance is configured
    tag = uuid.uuid4().hex[:8]
    async with mcp_session() as (session, _init_result):
        category_id = await _first_thirdparty_category_id(session)
        soc_id = int(_tool_payload(await session.call_tool("create_customer", {"name": f"FR15-{tag}-Customer"})))
        try:
            await session.call_tool(
                "set_thirdparty_category", {"customer_id": soc_id, "category_id": category_id, "action": "add"}
            )

            # get_customers with the native category filter finds the tagged third party.
            found = _tool_payload(await session.call_tool("get_customers", {"category_id": category_id, "limit": 200}))
            assert any(
                int(tp["id"]) == soc_id for tp in found
            ), f"tagged third party {soc_id} not found via get_customers(category_id={category_id})"

            # get_thirdparties_by_category returns ONE page containing it.
            page = _tool_payload(
                await session.call_tool("get_thirdparties_by_category", {"category_id": category_id, "limit": 200})
            )
            assert isinstance(page, list)
            assert any(
                int(tp["id"]) == soc_id for tp in page
            ), f"tagged third party {soc_id} not found via get_thirdparties_by_category"

            # Existence check answers a boolean true.
            has = _tool_payload(await session.call_tool("category_has_objects", {"category_id": category_id, "type": "customer"}))
            assert has is True

            # mode=4 (get_suppliers) matches the supplier category table only: a third
            # party tagged in the customer table is NOT a current supplier by tag.
            suppliers = _tool_payload(await session.call_tool("get_suppliers", {"category_id": category_id, "limit": 200}))
            assert not any(
                int(tp["id"]) == soc_id for tp in suppliers
            ), "customer-table tag must not appear via get_suppliers (mode=4)"
        finally:
            await session.call_tool(
                "set_thirdparty_category", {"customer_id": soc_id, "category_id": category_id, "action": "remove"}
            )
            await session.call_tool("delete_customer", {"customer_id": soc_id})


@pytest.mark.asyncio
async def test_limit_zero_rejected_on_category_aware_paths():
    """BREAKING FR-15.4: limit=0 is refused on the new/changed category-aware list paths."""
    _config()
    async with mcp_session() as (session, _init_result):
        for tool, args in (
            ("get_members", {"limit": 0}),
            ("get_suppliers", {"limit": 0}),
            ("get_customers", {"limit": 0}),
            ("get_products", {"limit": 0}),
            ("get_contacts", {"limit": 0}),
            ("get_projects", {"limit": 0}),
            ("get_thirdparties_by_category", {"category_id": 1, "limit": 0}),
        ):
            result = await session.call_tool(tool, args)
            assert result.isError, f"{tool} accepted limit=0: {result.content}"
            content = result.content[0]
            assert isinstance(content, TextContent)
            assert "limit" in content.text, f"{tool} error does not name the limit: {content.text}"


@pytest.mark.asyncio
async def test_category_has_objects_refuses_type_outside_allowlist():
    """The type allowlist is validated before any HTTP call (no silent empty answer)."""
    _config()
    async with mcp_session() as (session, _init_result):
        result = await session.call_tool("category_has_objects", {"category_id": 1, "type": "thirdparty"})
        assert result.isError, f"type outside the allowlist was accepted: {result.content}"
        content = result.content[0]
        assert isinstance(content, TextContent)
        # the MCP SDK schema enum rejects the value before dispatch
        assert "not one of" in content.text


@pytest.mark.asyncio
async def test_category_aware_lists_answer_a_list():
    """Smoke: the new/changed list tools answer a JSON list (empty included) without error."""
    _config()
    async with mcp_session() as (session, _init_result):
        for tool, args in (
            ("get_members", {"limit": 1}),
            ("get_suppliers", {"limit": 1}),
            ("get_products", {"limit": 1, "page": 1}),
            ("get_contacts", {"limit": 1, "page": 1}),
            ("get_projects", {"limit": 1, "page": 1}),
        ):
            payload = _tool_payload(await session.call_tool(tool, args))
            assert isinstance(payload, list), f"{tool} did not answer a list: {payload!r}"


@pytest.mark.asyncio
async def test_fr16_mode0_union_exact_membership_and_mode_subsets():
    """FR-16 regression coverage (the OLD native mode=0 code fails this on CI):

    Tag three third parties of different client statuses (1=customer, 2=prospect,
    3=customer+prospect) with an existing customer-family category, then assert:
    - mode=0 (client-side union) returns EXACT membership, deduped across pages,
      with an accurate include_total (the client=3 member appears exactly once);
    - modes 1..4 return the correct status subsets (native passthrough);
    - an unknown category is an error while an existing empty category answers [].
    """
    _config()
    tag = uuid.uuid4().hex[:8]
    async with mcp_session() as (session, _init_result):
        category_id = await _first_thirdparty_category_id(session)
        # client statuses: 1=customer, 2=prospect, 3=customer+prospect
        # (create_customer has no client field; set it via update_customer)
        soc_ids = {}
        for status in (1, 2, 3):
            soc_id = int(_tool_payload(await session.call_tool("create_customer", {"name": f"FR16-{tag}-C{status}"})))
            await session.call_tool("update_customer", {"customer_id": soc_id, "client": status})
            soc_ids[status] = soc_id
        try:
            for soc_id in soc_ids.values():
                await session.call_tool(
                    "set_thirdparty_category", {"customer_id": soc_id, "category_id": category_id, "action": "add"}
                )

            # --- mode=0 union: exact membership, deduped across pages, accurate total ---
            first = _tool_payload(
                await session.call_tool(
                    "get_thirdparties_by_category",
                    {"category_id": category_id, "limit": 200, "page": 1, "include_total": True},
                )
            )
            assert isinstance(first, dict) and set(first) == {"total", "page", "limit", "items"}
            total = int(first["total"])
            assert total >= 3, f"union total {total} < 3 tagged third parties"

            collected = [int(tp["id"]) for tp in first["items"]]
            reached_end = len(first["items"]) < 200
            for page in range(2, 27):  # safety cap: 25 pages of 200
                if reached_end:
                    break
                payload = _tool_payload(
                    await session.call_tool(
                        "get_thirdparties_by_category", {"category_id": category_id, "limit": 200, "page": page}
                    )
                )
                collected.extend(int(tp["id"]) for tp in payload)
                reached_end = len(payload) < 200
            for status, soc_id in soc_ids.items():
                count = collected.count(soc_id)
                assert count == 1, f"client={status} third party {soc_id} appears {count}x in the union (dedup broken)"
            if reached_end:
                assert len(set(collected)) == total, f"dedup/total mismatch: {len(set(collected))} unique vs total {total}"

            # --- modes 1..4: native status subsets (only our fixtures asserted) ---
            def our_ids(payload):
                return {int(tp["id"]) for tp in payload} & set(soc_ids.values())

            mode1 = our_ids(
                _tool_payload(await session.call_tool("get_customers", {"category_id": category_id, "mode": 1, "limit": 200}))
            )
            assert soc_ids[1] in mode1 and soc_ids[3] in mode1 and soc_ids[2] not in mode1, f"mode=1 subset wrong: {mode1}"
            mode2 = our_ids(
                _tool_payload(await session.call_tool("get_customers", {"category_id": category_id, "mode": 2, "limit": 200}))
            )
            assert soc_ids[2] in mode2 and soc_ids[3] in mode2 and soc_ids[1] not in mode2, f"mode=2 subset wrong: {mode2}"
            mode3 = our_ids(
                _tool_payload(await session.call_tool("get_customers", {"category_id": category_id, "mode": 3, "limit": 200}))
            )
            assert not (mode3 & set(soc_ids.values())), f"mode=3 must exclude our tagged third parties: {mode3}"
            mode4 = our_ids(
                _tool_payload(await session.call_tool("get_customers", {"category_id": category_id, "mode": 4, "limit": 200}))
            )
            assert not (mode4 & set(soc_ids.values())), f"mode=4 (supplier table) must exclude our customer-table tags: {mode4}"

            # --- unknown category is an error (union path AND native guard) ---
            for args in ({"category_id": 999999999}, {"category_id": 999999999, "mode": 1}):
                result = await session.call_tool("get_thirdparties_by_category", args)
                assert result.isError, f"unknown category accepted: {args} -> {result.content}"

            # --- existing EMPTY category answers [] (not an error) ---
            categories = _tool_payload(await session.call_tool("get_categories", {"type": "customer", "limit": 100}))
            empty_id = None
            for category in categories:
                cid = int(category["id"])
                has_customer = _tool_payload(
                    await session.call_tool("category_has_objects", {"category_id": cid, "type": "customer"})
                )
                has_supplier = _tool_payload(
                    await session.call_tool("category_has_objects", {"category_id": cid, "type": "supplier"})
                )
                if not has_customer and not has_supplier:
                    empty_id = cid
                    break
            if empty_id is None:
                pytest.skip("No empty customer-family category on this instance")
            for empty_args in ({"category_id": empty_id}, {"category_id": empty_id, "mode": 1}):
                payload = _tool_payload(await session.call_tool("get_thirdparties_by_category", empty_args))
                assert payload == [], f"empty category must answer []: {empty_args} -> {payload!r}"
        finally:
            for soc_id in soc_ids.values():
                await session.call_tool(
                    "set_thirdparty_category", {"customer_id": soc_id, "category_id": category_id, "action": "remove"}
                )
                await session.call_tool("delete_customer", {"customer_id": soc_id})
