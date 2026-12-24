"""Tests for FR-15: native category filters + bounded pagination on category-to-object read paths.

Covers: exact upstream params (category/mode/limit/page after _apply_page translation),
limit/page validation, combined filters, empty 404 -> [], no /categories/{id}/objects
read on native paths, customer/supplier mode semantics, category_has_objects boolean,
the deliberately omitted contact parent_category_id / ticket category_id, the
get_docs 'category_filters' topic, and the shared escaping helper (FR-15.9).
"""

# pylint: disable=duplicate-code,import-error,missing-function-docstring,redefined-outer-name,too-many-public-methods


import inspect
import json
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as srv
from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import (
    DolibarrAPIError,
    DolibarrClient,
    escape_sqlfilter_value,
)
from dolibarr_mcp.dolibarr_mcp_server import handle_call_tool


@pytest.fixture
def client():
    return DolibarrClient(Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="k"))


def _tool(name):
    return next(t for t in srv._all_tools() if t.name == name)


def _mock_client(MockClient, **methods):
    instance = MockClient.return_value
    instance.__aenter__.return_value = instance
    for name, value in methods.items():
        setattr(instance, name, AsyncMock(return_value=value))
    return instance


# ---------------------------------------------------------------------------
# Exact upstream params for every native category filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs, endpoint, expected",
    [
        ("get_members", {"category_id": 3}, "members", {"limit": 100, "category": 3}),
        ("get_members", {"category_id": 3, "limit": 50, "page": 2}, "members", {"limit": 50, "category": 3, "page": 1}),
        ("get_suppliers", {"category_id": 7}, "thirdparties", {"limit": 100, "mode": 4, "category": 7}),
        ("get_suppliers", {}, "thirdparties", {"limit": 100, "mode": 4}),
        ("get_products", {"category_id": 5}, "products", {"limit": 100, "category": 5}),
        ("get_products", {"category_id": 5, "page": 3}, "products", {"limit": 100, "category": 5, "page": 2}),
        ("get_contacts", {"category_id": 9}, "contacts", {"limit": 100, "category": 9}),
        ("get_contacts", {"thirdparty_ids": [42, 43]}, "contacts", {"limit": 100, "thirdparty_ids": "42,43"}),
        (
            "get_contacts",
            {"category_id": 9, "thirdparty_ids": [42], "page": 2},
            "contacts",
            {"limit": 100, "category": 9, "thirdparty_ids": "42", "page": 1},
        ),
        ("get_projects", {"category_id": 4}, "projects", {"limit": 100, "category": 4}),
        ("get_customers", {}, "thirdparties", {"limit": 100, "mode": 0}),
        ("get_customers", {"category_id": 7, "mode": 1}, "thirdparties", {"limit": 100, "mode": 1, "category": 7}),
        ("get_customers", {"category_id": 7, "mode": 2}, "thirdparties", {"limit": 100, "mode": 2, "category": 7}),
        ("get_customers", {"category_id": 7, "mode": 3}, "thirdparties", {"limit": 100, "mode": 3, "category": 7}),
        (
            "get_thirdparties_by_category",
            {"category_id": 7, "limit": 50, "page": 2, "mode": 4},
            "thirdparties",
            {"limit": 50, "category": 7, "mode": 4, "page": 1},
        ),
    ],
)
async def test_native_category_filter_sends_exact_upstream_params(client, method, kwargs, endpoint, expected):
    """Native paths only: mode=0 + category_id is NEVER sent upstream (FR-16 R1) — see the union tests."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(**kwargs)
    mock_request.assert_called_once()
    call = mock_request.call_args
    assert call.args == ("GET", endpoint)
    assert call.kwargs["params"] == expected


# ---------------------------------------------------------------------------
# Search variants on the same endpoints take the same category_id argument
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, endpoint",
    [
        ("search_customers", "thirdparties"),
        ("search_thirdparties", "thirdparties"),
    ],
)
async def test_search_variants_native_mode_sends_category_mode_sqlfilters(client, method, endpoint):
    """FR-16 R6: category_id + mode 1..4 → native category+mode+sqlfilters in ONE request."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(sqlfilters="(t.nom:like:'%ACME%')", category_id=7, mode=1)
    call = mock_request.call_args
    assert call.args == ("GET", endpoint)
    assert call.kwargs["params"] == {"limit": 20, "sqlfilters": "(t.nom:like:'%ACME%')", "mode": 1, "category": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, endpoint",
    [
        ("search_customers", "thirdparties"),
        ("search_thirdparties", "thirdparties"),
    ],
)
async def test_search_variants_without_category_pass_mode_natively(client, method, endpoint):
    """FR-16 R6/R4: no category_id → mode passes through natively (mode=0 is safe upstream)."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(sqlfilters="(t.nom:like:'%ACME%')")
    call = mock_request.call_args
    assert call.args == ("GET", endpoint)
    params = call.kwargs["params"]
    assert params["mode"] == 0
    assert "category" not in params
    assert params["sqlfilters"] == "(t.nom:like:'%ACME%')"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, endpoint",
    [
        ("search_products", "products"),
        ("search_projects", "projects"),
    ],
)
async def test_product_project_search_variants_unchanged_without_category(client, method, endpoint):
    """R12/R6: search_products/search_projects keep their exact request shape (no mode param)."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(sqlfilters="(t.nom:like:'%ACME%')")
    call = mock_request.call_args
    assert call.args == ("GET", endpoint)
    assert call.kwargs["params"] == {"limit": 20, "sqlfilters": "(t.nom:like:'%ACME%')"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, endpoint",
    [
        ("search_products", "products"),
        ("search_projects", "projects"),
    ],
)
async def test_product_project_search_variants_category_stays_native(client, method, endpoint):
    """R12: /products and /projects category filters are not affected by the thirdparties mode-0 bug."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(sqlfilters="(t.nom:like:'%ACME%')", category_id=7)
    call = mock_request.call_args
    assert call.args == ("GET", endpoint)
    assert call.kwargs["params"] == {"limit": 20, "sqlfilters": "(t.nom:like:'%ACME%')", "category": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method",
    ["search_customers", "search_thirdparties", "search_products", "search_projects"],
)
@pytest.mark.parametrize("bad_limit", [0, -1, 201])
async def test_search_variants_validate_limit(client, method, bad_limit):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        with pytest.raises(ValueError, match="limit"):
            await getattr(client, method)(sqlfilters="(t.ref:like:'%X%')", limit=bad_limit)
    mock_request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method",
    ["search_customers", "search_thirdparties", "search_products", "search_projects"],
)
async def test_search_variants_empty_404_becomes_empty_list(client, method):
    """Without category_id the native search path maps an empty 404 to []."""
    with patch.object(client, "request", new=AsyncMock(side_effect=DolibarrAPIError("none found", 404))):
        result = await getattr(client, method)(sqlfilters="(t.ref:like:'%X%')")
    assert result == []


@pytest.mark.asyncio
async def test_search_customers_dispatch_passes_category_id():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, search_customers=[])
        await handle_call_tool("search_customers", {"query": "ACME", "category_id": 7})
        kwargs = client.search_customers.call_args.kwargs
        assert kwargs["category_id"] == 7
        assert "ACME" in kwargs["sqlfilters"]


@pytest.mark.asyncio
async def test_search_projects_dispatch_passes_category_id():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, search_projects=[])
        await handle_call_tool("search_projects", {"query": "PJ", "category_id": 4})
        assert client.search_projects.call_args.kwargs["category_id"] == 4


# ---------------------------------------------------------------------------
# Page translation and limit/page validation (FR-15.4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_members", {}),
        ("get_suppliers", {}),
        ("get_products", {}),
        ("get_contacts", {}),
        ("get_projects", {}),
        ("get_customers", {}),
        ("get_thirdparties_by_category", {"category_id": 7, "mode": 1}),
    ],
)
@pytest.mark.parametrize("page, expected", [(1, None), (2, 1), (3, 2)])
async def test_page_is_translated_to_zero_based(client, method, kwargs, page, expected):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(page=page, **kwargs)
    params = mock_request.call_args.kwargs["params"]
    assert params.get("page") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_members", {}),
        ("get_suppliers", {}),
        ("get_products", {}),
        ("get_contacts", {}),
        ("get_projects", {}),
        ("get_customers", {}),
        ("get_thirdparties_by_category", {"category_id": 7}),
    ],
)
@pytest.mark.parametrize("bad_limit", [0, -1, 201, 1000])
async def test_limit_validation_rejects_out_of_range(client, method, kwargs, bad_limit):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        with pytest.raises(ValueError, match="limit"):
            await getattr(client, method)(limit=bad_limit, **kwargs)
    mock_request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_members", {}),
        ("get_suppliers", {}),
        ("get_products", {}),
        ("get_contacts", {}),
        ("get_projects", {}),
        ("get_customers", {}),
        ("get_thirdparties_by_category", {"category_id": 7, "mode": 1}),
    ],
)
@pytest.mark.parametrize("good_limit", [1, 200])
async def test_limit_validation_accepts_bounds(client, method, kwargs, good_limit):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(limit=good_limit, **kwargs)
    assert mock_request.call_args.kwargs["params"]["limit"] == good_limit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_members", {}),
        ("get_suppliers", {}),
        ("get_products", {}),
        ("get_contacts", {}),
        ("get_projects", {}),
        ("get_customers", {}),
        ("get_thirdparties_by_category", {"category_id": 7}),
    ],
)
@pytest.mark.parametrize("bad_page", [0, -1])
async def test_page_validation_rejects_below_one(client, method, kwargs, bad_page):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        with pytest.raises(ValueError, match="page"):
            await getattr(client, method)(page=bad_page, **kwargs)
    mock_request.assert_not_called()


# ---------------------------------------------------------------------------
# Combined filters, empty 404 -> [], non-list -> []
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_combined_category_and_status_conditions_native_mode(client):
    """FR-16 R3: modes 1..4 + category_id stay native — category+mode+sqlfilters in ONE request."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_customers(category_id=7, mode=1, client=1, idprof2_empty=True)
    params = mock_request.call_args.kwargs["params"]
    assert params["category"] == 7
    assert params["mode"] == 1
    assert params["sqlfilters"] == "(t.client:=:1) AND ((t.siret:is:null) OR (t.siret:=:''))"


@pytest.mark.asyncio
async def test_combined_category_status_and_ref_on_projects(client):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_projects(category_id=4, status=1, ref="PJ26")
    params = mock_request.call_args.kwargs["params"]
    assert params["category"] == 4
    assert params["status"] == 1
    assert params["sqlfilters"] == "(t.ref:like:'PJ26%')"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs, endpoint",
    [
        ("get_members", {"category_id": 3}, "members"),
        ("get_products", {"category_id": 5}, "products"),
        ("get_contacts", {"category_id": 9}, "contacts"),
        ("get_projects", {"category_id": 4}, "projects"),
        ("get_customers", {}, "thirdparties"),
        ("get_suppliers", {}, "thirdparties"),
    ],
)
async def test_empty_404_becomes_empty_list(client, method, kwargs, endpoint):
    """Native paths without category_id (or with a native mode) map an empty 404 to [].

    Note: get_suppliers/get_customers WITH category_id hit the FR-16 R3 existence
    guard on 404 (see the guard tests); mode=0 + category_id is the union path
    where an objects-GET 404 propagates (unknown category is an error).
    """
    with patch.object(client, "request", new=AsyncMock(side_effect=DolibarrAPIError("none found", 404))):
        result = await getattr(client, method)(**kwargs)
    assert result == []


@pytest.mark.asyncio
async def test_native_empty_404_with_category_existing_category_returns_empty(client):
    """FR-16 R3 guard: native mode + category_id + 404 + existing category → []."""
    with patch.object(client, "request") as mock_request:
        mock_request.side_effect = [
            DolibarrAPIError("No suppliers found", 404),
            {"id": 7, "type": 1},  # existence guard: category exists
        ]
        result = await client.get_suppliers(category_id=7)
    assert result == []
    assert mock_request.call_args_list[1].args == ("GET", "categories/7")


@pytest.mark.asyncio
async def test_native_empty_404_with_category_unknown_category_raises(client):
    """FR-16 R3 guard: native mode + category_id + 404 + unknown category → clear error."""
    with patch.object(client, "request") as mock_request:
        mock_request.side_effect = [
            DolibarrAPIError("No suppliers found", 404),
            DolibarrAPIError("category not found", 404),
        ]
        with pytest.raises(DolibarrAPIError, match="Unknown category_id 7"):
            await client.get_suppliers(category_id=7)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_members", {"category_id": 3}),
        ("get_products", {"category_id": 5}),
        ("get_contacts", {"category_id": 9}),
        ("get_projects", {"category_id": 4}),
        ("get_customers", {}),
        ("get_suppliers", {}),
        ("get_customers", {"category_id": 7, "mode": 1}),
    ],
)
async def test_non_list_response_becomes_empty_list(client, method, kwargs):
    with patch.object(client, "request", new=AsyncMock(return_value={"error": "not a list"})):
        result = await getattr(client, method)(**kwargs)
    assert result == []


@pytest.mark.asyncio
async def test_contacts_empty_thirdparty_ids_returns_empty_without_http(client):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        result = await client.get_contacts(thirdparty_ids=[])
    assert result == []
    mock_request.assert_not_called()


# ---------------------------------------------------------------------------
# Request shapes: native reads never touch /categories/{id}/objects; the
# mode=0 union reads ONLY the two objects GETs + rowid-chain fetches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_members", {"category_id": 3}),
        ("get_suppliers", {"category_id": 7}),
        ("get_products", {"category_id": 5}),
        ("get_contacts", {"category_id": 9}),
        ("get_projects", {"category_id": 4}),
        ("get_customers", {"category_id": 7, "mode": 1}),
        ("get_thirdparties_by_category", {"category_id": 7, "mode": 4}),
    ],
)
async def test_native_category_reads_make_no_objects_or_per_id_request(client, method, kwargs):
    """Native paths (incl. modes 1..4 + category) never read /categories/{id}/objects."""
    with patch.object(client, "request", new=AsyncMock(return_value=[{"id": 1}])) as mock_request:
        await getattr(client, method)(**kwargs)
    for call in mock_request.call_args_list:
        endpoint = call.args[1]
        assert not endpoint.startswith("categories/"), f"unexpected objects read: {endpoint}"
        assert endpoint.count("/") == 0, f"unexpected per-ID fetch: {endpoint}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_customers", {"category_id": 7}),
        ("get_thirdparties_by_category", {"category_id": 7}),
    ],
)
async def test_mode0_union_reads_only_objects_gets_and_rowid_chain(client, method, kwargs):
    """FR-16 R1/R2: mode=0 + category NEVER hits the native list with category; only the
    two objects GETs (onlyids=1) and rowid-chain /thirdparties fetches (no per-ID fetch)."""
    with patch.object(client, "request", new=AsyncMock(return_value=[{"id": 1}])) as mock_request:
        await getattr(client, method)(**kwargs)
    endpoints = [call.args[1] for call in mock_request.call_args_list]
    assert endpoints[:2] == ["categories/7/objects", "categories/7/objects"]
    for call in mock_request.call_args_list[2:]:
        endpoint = call.args[1]
        assert endpoint == "thirdparties", f"unexpected endpoint: {endpoint}"
        params = call.kwargs["params"]
        assert "category" not in params, "mode=0 + category must never be sent upstream (R1)"
        assert "mode" not in params or params.get("mode") != 0
        assert "t.rowid:=:" in params["sqlfilters"]


# ---------------------------------------------------------------------------
# Customer / supplier mode semantics (FR-15.2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_customers_defaults_mode_zero(client):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_customers()
    assert mock_request.call_args.kwargs["params"]["mode"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [0, 1, 2, 3, 4])
async def test_get_customers_sends_explicit_mode(client, mode):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_customers(mode=mode)
    assert mock_request.call_args.kwargs["params"]["mode"] == mode


@pytest.mark.asyncio
async def test_get_suppliers_fixes_mode_four(client):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_suppliers(category_id=7)
    params = mock_request.call_args.kwargs["params"]
    assert params["mode"] == 4
    assert params["category"] == 7


@pytest.mark.asyncio
async def test_get_thirdparties_by_category_mode0_union_one_page(client):
    """FR-16 R2: mode=0 returns ONE page via the client-side union (2 objects GETs + 1 rowid-chain fetch)."""
    with patch.object(client, "request") as mock_request:
        mock_request.side_effect = [
            [42, 43],  # customer table IDs
            [43, 44],  # supplier table IDs (43 in both → deduped)
            [{"id": 42}, {"id": 43}],  # page fetch (limit=2 slices [42, 43, 44])
        ]
        result = await client.get_thirdparties_by_category(7, limit=2, page=1, mode=0)
    assert mock_request.call_count == 3
    page_call = mock_request.call_args_list[2]
    assert page_call.args == ("GET", "thirdparties")
    assert page_call.kwargs["params"]["sqlfilters"] == "((t.rowid:=:42) OR (t.rowid:=:43))"
    assert page_call.kwargs["params"]["limit"] == 2
    assert result == [{"id": 42}, {"id": 43}]


# ---------------------------------------------------------------------------
# category_has_objects (FR-15.5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_category_has_objects_sends_onlyids_and_returns_true(client):
    with patch.object(client, "request", new=AsyncMock(return_value=[42, 43])) as mock_request:
        result = await client.category_has_objects(7, "product")
    assert result is True
    mock_request.assert_called_once()
    call = mock_request.call_args
    assert call.args == ("GET", "categories/7/objects")
    assert call.kwargs["params"] == {"type": "product", "onlyids": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream", [[], {"error": "not a list"}, None])
async def test_category_has_objects_returns_false_on_empty_or_non_list(client, upstream):
    with patch.object(client, "request", new=AsyncMock(return_value=upstream)):
        assert await client.category_has_objects(7, "product") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_type", ["thirdparty", "invoice", "'; DROP TABLE llx_categorie; --", ""])
async def test_category_has_objects_rejects_type_outside_allowlist(client, bad_type):
    with patch.object(client, "request", new=AsyncMock(return_value=[1])) as mock_request:
        with pytest.raises(ValueError, match="type"):
            await client.category_has_objects(7, bad_type)
    mock_request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("good_type", ["customer", "supplier", "product", "contact", "project", "member", "ticket"])
async def test_category_has_objects_accepts_allowlisted_types(client, good_type):
    with patch.object(client, "request", new=AsyncMock(return_value=[1])):
        assert await client.category_has_objects(7, good_type) is True


# ---------------------------------------------------------------------------
# Deliberate omissions: contact parent_category_id, ticket category_id (FR-15.6/15.7)
# ---------------------------------------------------------------------------


def test_contact_parent_category_id_argument_does_not_exist():
    assert "parent_category_id" not in inspect.signature(DolibarrClient.get_contacts).parameters
    assert "parent_category_id" not in _tool("get_contacts").inputSchema["properties"]


def test_ticket_category_id_argument_does_not_exist():
    assert "category_id" not in inspect.signature(DolibarrClient.get_tickets).parameters
    schema = _tool("get_tickets").inputSchema
    assert "category_id" not in schema["properties"]
    assert schema["additionalProperties"] is False


def test_get_tickets_description_documents_the_category_limitation():
    assert "NO category/tag filter" in _tool("get_tickets").description


@pytest.mark.asyncio
async def test_get_docs_category_filters_topic_documents_routing_and_limitations():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        _mock_client(MockClient, get_status={"success": {"dolibarr_version": "24.0.0"}})
        result = await handle_call_tool("get_docs", {"topic": "category_filters"})
    payload = json.loads(result[0].text)
    assert payload["topic"] == "category_filters"
    assert "category_filters" in payload["available_topics"]
    content = payload["topic_content"]
    # routing table: which tool/endpoint takes category_id
    routing = content["routing"]
    for tool in (
        "get_members",
        "get_customers",
        "get_suppliers",
        "get_products",
        "get_contacts",
        "get_projects",
        "get_thirdparties_by_category",
        "search_customers",
        "search_thirdparties",
        "search_products_by_ref",
        "search_products_by_label",
        "search_projects",
    ):
        assert tool in routing, f"{tool} missing from the routing table"
    assert "/members" in routing and "/thirdparties" in routing and "/products" in routing
    assert "/contacts" in routing and "/projects" in routing
    assert "get_tickets" in routing  # documented as NOT having a native filter
    # existence-check guidance and pagination rules
    assert "limit=1" in content["existence"]
    assert "onlyids=1" in content["existence"]
    assert "BOOLEAN" in content["existence"]
    assert "200" in content["pagination"] and "page" in content["pagination"]
    # contact and ticket limitations
    assert "categorie_contact" in content["contacts_limitation"]
    assert "thirdparty_ids" in content["contacts_limitation"]
    assert "subquer" in content["tickets_limitation"]
    # sqlfilters statement: typed filters only where supported, raw SQL out of the public API
    assert "sqlfilters" in content["sqlfilters"]
    assert "raw SQL" in content["sqlfilters"]


@pytest.mark.asyncio
async def test_get_docs_unknown_topic_falls_back_to_overview():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        _mock_client(MockClient, get_status={"success": {"dolibarr_version": "24.0.0"}})
        result = await handle_call_tool("get_docs", {"topic": "category_filters_typo"})
    payload = json.loads(result[0].text)
    assert payload["topic"] == "overview"


def test_get_docs_schema_enum_includes_category_filters():
    assert "category_filters" in _tool("get_docs").inputSchema["properties"]["topic"]["enum"]


# ---------------------------------------------------------------------------
# Dispatch of the new/changed tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_members_dispatch():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_members=[])
        await handle_call_tool("get_members", {"category_id": 3, "limit": 50, "page": 2})
        client.get_members.assert_called_once_with(limit=50, page=2, category_id=3)


@pytest.mark.asyncio
async def test_get_suppliers_dispatch():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_suppliers=[])
        await handle_call_tool("get_suppliers", {"category_id": 7})
        client.get_suppliers.assert_called_once_with(limit=100, page=1, category_id=7, include_total=False)


@pytest.mark.asyncio
async def test_category_has_objects_dispatch():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, category_has_objects=True)
        result = await handle_call_tool("category_has_objects", {"category_id": 7, "type": "product"})
        client.category_has_objects.assert_called_once_with(7, "product")
        assert json.loads(result[0].text) is True


@pytest.mark.asyncio
async def test_get_customers_dispatch_passes_category_and_mode():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_customers=[])
        await handle_call_tool("get_customers", {"category_id": 7, "mode": 1})
        kwargs = client.get_customers.call_args.kwargs
        assert kwargs["category_id"] == 7
        assert kwargs["mode"] == 1


@pytest.mark.asyncio
async def test_get_contacts_dispatch_passes_new_arguments():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_contacts=[])
        await handle_call_tool("get_contacts", {"page": 2, "category_id": 9, "thirdparty_ids": [42]})
        client.get_contacts.assert_called_once_with(limit=100, page=2, category_id=9, thirdparty_ids=[42])


@pytest.mark.asyncio
async def test_get_projects_dispatch_passes_category_id():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_projects=[])
        await handle_call_tool("get_projects", {"category_id": 4})
        assert client.get_projects.call_args.kwargs["category_id"] == 4


@pytest.mark.asyncio
async def test_get_products_dispatch_passes_page_and_category_id():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient, get_products=[])
        await handle_call_tool("get_products", {"page": 2, "category_id": 5})
        client.get_products.assert_called_once_with(limit=100, page=2, category_id=5)


@pytest.mark.asyncio
async def test_validation_error_surfaces_as_structured_tool_error():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        client = _mock_client(MockClient)
        client.get_members = AsyncMock(side_effect=ValueError("limit must be between 1 and 200 (got 0)"))
        result = await handle_call_tool("get_members", {"limit": 0})
    text = result.content[0].text if hasattr(result, "content") else result[0].text
    payload = json.loads(text)
    assert "limit" in payload["message"]


# ---------------------------------------------------------------------------
# Shared escaping helper (FR-15.9)
# ---------------------------------------------------------------------------


def test_escape_sqlfilter_value_straight_apostrophe():
    assert escape_sqlfilter_value("O'BRIEN") == "O_BRIEN"


def test_escape_sqlfilter_value_typographic_apostrophe():
    assert escape_sqlfilter_value("L’Hôtel") == "L_Hôtel"
    assert escape_sqlfilter_value("L‘Hôtel") == "L_Hôtel"


def test_escape_sqlfilter_value_parentheses():
    assert escape_sqlfilter_value("ACME (SARL)") == "ACME _SARL_"


def test_escape_sqlfilter_value_keeps_like_wildcards():
    # NOT literal escaping: % and _ remain wildcards (no claim of literal preservation).
    assert escape_sqlfilter_value("100%") == "100%"
    assert escape_sqlfilter_value("a_b") == "a_b"


def test_escape_sqlfilter_value_is_the_server_helper():
    # ONE shared implementation: the server's _escape_sqlfilter IS the client helper.
    assert srv._escape_sqlfilter is escape_sqlfilter_value
    assert srv._escape_sqlfilter("O'Brien (SARL)") == "O_Brien _SARL_"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs, key",
    [
        ("get_members", {"category_id": "3"}, "category"),
        ("get_suppliers", {"category_id": "7"}, "category"),
        ("get_products", {"category_id": "5"}, "category"),
        ("get_contacts", {"category_id": "9"}, "category"),
        ("get_projects", {"category_id": "4"}, "category"),
        ("get_customers", {"category_id": "7", "mode": 1}, "category"),
        ("get_thirdparties_by_category", {"category_id": "7", "mode": 1}, "category"),
    ],
)
async def test_numeric_ids_are_cast_to_int(client, method, kwargs, key):
    """Native paths cast category_id to int (mode=0 union paths cast in the objects-GET URL — see FR-16 tests)."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(**kwargs)
    value = mock_request.call_args.kwargs["params"][key]
    assert isinstance(value, int)


@pytest.mark.asyncio
async def test_contact_thirdparty_ids_are_cast_to_int(client):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_contacts(thirdparty_ids=["42", 43])
    assert mock_request.call_args.kwargs["params"]["thirdparty_ids"] == "42,43"


@pytest.mark.asyncio
async def test_category_has_objects_casts_category_id_to_int(client):
    with patch.object(client, "request", new=AsyncMock(return_value=[1])) as mock_request:
        await client.category_has_objects("7", "product")
    assert mock_request.call_args.args == ("GET", "categories/7/objects")
