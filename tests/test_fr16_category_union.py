"""FR-16 tests: thirdparty category filtering fix (upstream mode=0 + category join is broken).

Covers R1-R8 of the FR-16 spec: the client-side exact membership union for
mode=0 + category_id (call sequence, dedup, sort, slice, chunking, local
filters, include_total), the native passthrough for modes 1..4, the R3
existence guard, mode validation (R5), search-variant mode routing (R6),
get_suppliers include_total (R7) and the include_total return shape (R8).
"""

# pylint: disable=duplicate-code,import-error,missing-function-docstring,redefined-outer-name,too-many-public-methods


from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import DolibarrAPIError, DolibarrClient


@pytest.fixture
def client():
    return DolibarrClient(Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="k"))


def _objects_then_rows(client, customer_ids, supplier_ids, rows):
    """Patch client.request with the union call sequence: 2 objects GETs + row fetches."""
    side_effect = [list(customer_ids), list(supplier_ids)] + list(rows)
    return patch.object(client, "request", new=AsyncMock(side_effect=side_effect))


# ---------------------------------------------------------------------------
# R1: mode=0 + category is never sent upstream
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_customers", {"category_id": 7}),
        ("get_thirdparties_by_category", {"category_id": 7}),
        ("search_customers", {"sqlfilters": "(t.nom:like:'%A%')", "category_id": 7}),
        ("search_thirdparties", {"sqlfilters": "(t.nom:like:'%A%')", "category_id": 7}),
    ],
)
async def test_mode0_category_never_sent_upstream(client, method, kwargs):
    """R1: no GET /thirdparties call may carry category together with mode=0/absent."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await getattr(client, method)(**kwargs)
    for call in mock_request.call_args_list:
        if call.args[1] != "thirdparties":
            continue
        params = call.kwargs["params"]
        assert not ("category" in params and params.get("mode", 0) == 0), f"broken join sent: {params}"


# ---------------------------------------------------------------------------
# R2: union path call sequence, dedup, sort, slice, reorder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_union_call_sequence_and_rowid_chain(client):
    """2 raw objects GETs (onlyids=1) then ONE rowid-chain page fetch with exact params."""
    with _objects_then_rows(client, [3, 1, 2], [2, 4], [[{"id": 2}, {"id": 1}]]) as mock_request:
        result = await client.get_thirdparties_by_category(7, limit=2, page=1)
    calls = mock_request.call_args_list
    assert calls[0].args == ("GET", "categories/7/objects")
    assert calls[0].kwargs["params"] == {"type": "customer", "onlyids": 1}
    assert calls[1].args == ("GET", "categories/7/objects")
    assert calls[1].kwargs["params"] == {"type": "supplier", "onlyids": 1}
    assert calls[2].args == ("GET", "thirdparties")
    params = calls[2].kwargs["params"]
    # union of {3,1,2} and {2,4} = {1,2,3,4} sorted; page 1 limit 2 slices [1, 2]
    assert params["sqlfilters"] == "((t.rowid:=:1) OR (t.rowid:=:2))"
    assert params["limit"] == 2
    assert params["page"] == 0
    assert params["sortfield"] == "t.rowid"
    assert params["sortorder"] == "ASC"
    # rows came back out of order → reordered locally to the sliced ID order
    assert [row["id"] for row in result] == [1, 2]


@pytest.mark.asyncio
async def test_union_dedupes_ids_present_in_both_tables(client):
    with _objects_then_rows(client, [5, 5, 9], [5, 9], [[{"id": 5}, {"id": 9}]]) as mock_request:
        result = await client.get_thirdparties_by_category(7, limit=100)
    params = mock_request.call_args_list[2].kwargs["params"]
    assert params["sqlfilters"] == "((t.rowid:=:5) OR (t.rowid:=:9))"
    assert len(result) == 2


@pytest.mark.asyncio
async def test_union_page_slicing(client):
    """MCP page (1-based) slices the sorted ID list: page 2 limit 2 of [1,2,3,4] → [3,4]."""
    with _objects_then_rows(client, [1, 2, 3, 4], [], [[{"id": 3}, {"id": 4}]]) as mock_request:
        result = await client.get_thirdparties_by_category(7, limit=2, page=2)
    params = mock_request.call_args_list[2].kwargs["params"]
    assert params["sqlfilters"] == "((t.rowid:=:3) OR (t.rowid:=:4))"
    assert [row["id"] for row in result] == [3, 4]


@pytest.mark.asyncio
async def test_union_page_beyond_end_returns_empty(client):
    with _objects_then_rows(client, [1, 2], [], []) as mock_request:
        result = await client.get_thirdparties_by_category(7, limit=100, page=5)
    assert result == []
    # no row fetch at all when the slice is empty
    assert mock_request.call_count == 2


@pytest.mark.asyncio
async def test_union_empty_category_returns_empty(client):
    """Existing category with no members in either table → [] (not an error)."""
    with _objects_then_rows(client, [], [], []) as mock_request:
        result = await client.get_thirdparties_by_category(7)
    assert result == []
    assert mock_request.call_count == 2


@pytest.mark.asyncio
async def test_union_unknown_category_404_propagates(client):
    """R2: the objects GETs are RAW — an unknown category 404 is an error, never []."""
    with patch.object(client, "request", new=AsyncMock(side_effect=DolibarrAPIError("category not found", 404))):
        with pytest.raises(DolibarrAPIError, match="category not found"):
            await client.get_thirdparties_by_category(7)
        with pytest.raises(DolibarrAPIError, match="category not found"):
            await client.get_customers(category_id=7)


@pytest.mark.asyncio
async def test_union_include_total_shape(client):
    """R2/R8: include_total returns {total, page, limit, items}; total = union size."""
    with _objects_then_rows(client, [3, 1, 2], [2, 4], [[{"id": 1}, {"id": 2}]]):
        result = await client.get_thirdparties_by_category(7, limit=2, page=1, include_total=True)
    assert result == {"total": 4, "page": 1, "limit": 2, "items": [{"id": 1}, {"id": 2}]}


@pytest.mark.asyncio
async def test_union_include_total_empty_category(client):
    with _objects_then_rows(client, [], [], []):
        result = await client.get_thirdparties_by_category(7, include_total=True)
    assert result == {"total": 0, "page": 1, "limit": 100, "items": []}


# ---------------------------------------------------------------------------
# R2: local filters before slicing, slim chunking, local sort
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_union_ids_intersect_without_row_fetch(client):
    """ids intersects the ID sets directly — the page fetch only carries intersected IDs."""
    with _objects_then_rows(client, [1, 2, 3, 4], [], [[{"id": 2}, {"id": 4}]]) as mock_request:
        result = await client.get_customers(category_id=7, ids=[2, 4, 99])
    params = mock_request.call_args_list[2].kwargs["params"]
    assert params["sqlfilters"] == "((t.rowid:=:2) OR (t.rowid:=:4))"
    assert [row["id"] for row in result] == [2, 4]


@pytest.mark.asyncio
async def test_union_client_filter_is_local_and_pre_slicing(client):
    """client filters rows locally before slicing; slim fetches carry properties=id,name,client,town."""
    slim_rows = [
        {"id": 1, "name": "A", "client": 1, "town": "X"},
        {"id": 2, "name": "B", "client": 2, "town": "Y"},
        {"id": 3, "name": "C", "client": 1, "town": "Z"},
    ]
    with _objects_then_rows(client, [1, 2, 3], [], [slim_rows, [{"id": 1}, {"id": 3}]]) as mock_request:
        result = await client.get_customers(category_id=7, client=1, limit=100)
    calls = mock_request.call_args_list
    # slim fetch (all member rows) then the page fetch of the filtered slice
    assert calls[2].kwargs["params"]["properties"] == "id,name,client,town"
    assert calls[2].kwargs["params"]["sqlfilters"] == "((t.rowid:=:1) OR (t.rowid:=:2) OR (t.rowid:=:3))"
    assert calls[3].kwargs["params"]["sqlfilters"] == "((t.rowid:=:1) OR (t.rowid:=:3))"
    assert [row["id"] for row in result] == [1, 3]


@pytest.mark.asyncio
async def test_union_slim_fetch_chunks_over_200_ids(client):
    """R2: slim fetches chunk at <=200 IDs (201 members → 2 chunk calls + 1 page fetch)."""
    member_ids = list(range(1, 202))  # 201 IDs
    slim_rows = [{"id": i, "name": f"N{i}", "client": 1, "town": "T"} for i in member_ids]
    with _objects_then_rows(client, member_ids, [], [slim_rows[:200], slim_rows[200:], slim_rows]) as mock_request:
        result = await client.get_customers(category_id=7, sort_by="name", limit=200)
    calls = mock_request.call_args_list
    assert calls[2].kwargs["params"]["limit"] == 200
    assert calls[3].kwargs["params"]["limit"] == 1
    assert calls[3].kwargs["params"]["properties"] == "id,name,client,town"
    assert len(result) == 200


@pytest.mark.asyncio
async def test_union_sort_by_name_local_with_tiebreak_and_desc(client):
    """sort_by=name sorts locally (stable, tie-break by id); desc reverses."""
    slim_rows = [
        {"id": 3, "name": "beta", "client": 1, "town": "T"},
        {"id": 1, "name": "Alpha", "client": 1, "town": "T"},
        {"id": 2, "name": "alpha", "client": 1, "town": "T"},
    ]
    with _objects_then_rows(client, [1, 2, 3], [], [slim_rows, [slim_rows[1], slim_rows[2], slim_rows[0]]]) as mock_request:
        result = await client.get_customers(category_id=7, sort_by="name", limit=100)
    # case-insensitive name sort, tie-break by id: Alpha(1), alpha(2), beta(3)
    assert [row["id"] for row in result] == [1, 2, 3]
    page_params = mock_request.call_args_list[3].kwargs["params"]
    assert page_params["sqlfilters"] == "((t.rowid:=:1) OR (t.rowid:=:2) OR (t.rowid:=:3))"

    with _objects_then_rows(client, [1, 2, 3], [], [slim_rows, [slim_rows[0], slim_rows[2], slim_rows[1]]]):
        result = await client.get_customers(category_id=7, sort_by="name", sort_order="desc", limit=100)
    assert [row["id"] for row in result] == [3, 2, 1]


@pytest.mark.asyncio
async def test_union_town_contains_local_filter(client):
    slim_rows = [
        {"id": 1, "name": "A", "client": 1, "town": "Paris"},
        {"id": 2, "name": "B", "client": 1, "town": "Lyon"},
    ]
    with _objects_then_rows(client, [1, 2], [], [slim_rows, [slim_rows[0]]]) as mock_request:
        result = await client.get_customers(category_id=7, town_contains="par")
    assert [row["id"] for row in result] == [1]
    assert mock_request.call_args_list[3].kwargs["params"]["sqlfilters"] == "((t.rowid:=:1))"


@pytest.mark.asyncio
async def test_union_town_contains_with_include_total_raises(client):
    """R2: town_contains + include_total → ValueError (total unknown without a full scan)."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        with pytest.raises(ValueError, match="include_total"):
            await client.get_customers(category_id=7, town_contains="x", include_total=True)
        with pytest.raises(ValueError, match="include_total"):
            await client.get_customers(town_contains="x", include_total=True)
    mock_request.assert_not_called()


@pytest.mark.asyncio
async def test_union_fields_projection_after_page_fetch(client):
    with _objects_then_rows(client, [1], [], [[{"id": 1, "name": "ACME", "address": "1 rue", "internal_note": "x"}]]):
        result = await client.get_customers(category_id=7, fields=["id", "name"])
    assert result == [{"id": 1, "name": "ACME"}]


@pytest.mark.asyncio
async def test_union_idprof2_empty_anded_into_row_fetches(client):
    """idprof2_empty rides as extra sqlfilters ANDed into the union row fetches (slim scan + page fetch)."""
    slim_rows = [{"id": 1, "name": "a", "client": 0, "town": "x"}]
    with _objects_then_rows(client, [1, 2], [], [slim_rows, [{"id": 1}]]) as mock_request:
        await client.get_customers(category_id=7, idprof2_empty=True, limit=1)
    calls = mock_request.call_args_list
    scan = calls[2].kwargs["params"]
    assert scan["sqlfilters"].startswith("((t.rowid:=:1) OR (t.rowid:=:2)) AND (")
    assert "t.siret:is:null" in scan["sqlfilters"]
    assert scan["properties"] == "id,name,client,town"
    page = calls[3].kwargs["params"]
    assert page["sqlfilters"].startswith("((t.rowid:=:1)) AND (")
    assert "t.siret:is:null" in page["sqlfilters"]


# ---------------------------------------------------------------------------
# R3/R4: native modes 1..4, include_total unwrap, existence guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [1, 2, 3, 4])
async def test_native_modes_send_exact_params(client, mode):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_thirdparties_by_category(7, limit=50, page=3, mode=mode)
    mock_request.assert_called_once()
    call = mock_request.call_args
    assert call.args == ("GET", "thirdparties")
    assert call.kwargs["params"] == {"limit": 50, "category": 7, "mode": mode, "page": 2}


@pytest.mark.asyncio
async def test_native_include_total_unwraps_pagination_data(client):
    """R3/R8: pagination_data=1 is sent and {data, pagination} is unwrapped."""
    upstream = {"data": [{"id": 1}, {"id": 2}], "pagination": {"total": 42, "page": 0, "page_count": 21, "limit": 2}}
    with patch.object(client, "request", new=AsyncMock(return_value=upstream)) as mock_request:
        result = await client.get_thirdparties_by_category(7, limit=2, page=1, mode=1, include_total=True)
    params = mock_request.call_args.kwargs["params"]
    assert params["pagination_data"] == 1
    assert result == {"total": 42, "page": 1, "limit": 2, "items": [{"id": 1}, {"id": 2}]}


@pytest.mark.asyncio
async def test_native_include_total_without_category(client):
    """R4/R8: include_total works without category_id (mode passes through natively)."""
    upstream = {"data": [{"id": 1}], "pagination": {"total": 7}}
    with patch.object(client, "request", new=AsyncMock(return_value=upstream)) as mock_request:
        result = await client.get_customers(limit=1, include_total=True)
    params = mock_request.call_args.kwargs["params"]
    assert params["pagination_data"] == 1
    assert params["mode"] == 0
    assert "category" not in params
    assert result["total"] == 7
    assert result["items"] == [{"id": 1}]


@pytest.mark.asyncio
async def test_native_include_total_empty_existing_category(client):
    """R3: empty 404 + category exists → total 0 shape (after the existence guard)."""
    with patch.object(client, "request") as mock_request:
        mock_request.side_effect = [
            DolibarrAPIError("No customers found", 404),
            {"id": 7, "type": 2},
        ]
        result = await client.get_customers(category_id=7, mode=1, include_total=True)
    assert result == {"total": 0, "page": 1, "limit": 100, "items": []}


@pytest.mark.asyncio
async def test_native_include_total_empty_unknown_category_raises(client):
    with patch.object(client, "request") as mock_request:
        mock_request.side_effect = [
            DolibarrAPIError("No customers found", 404),
            DolibarrAPIError("category not found", 404),
        ]
        with pytest.raises(DolibarrAPIError, match="Unknown category_id 7"):
            await client.get_customers(category_id=7, mode=1, include_total=True)


@pytest.mark.asyncio
async def test_get_suppliers_include_total(client):
    """R7: get_suppliers unwraps pagination_data like the other native paths."""
    upstream = {"data": [{"id": 9}], "pagination": {"total": 3}}
    with patch.object(client, "request", new=AsyncMock(return_value=upstream)) as mock_request:
        result = await client.get_suppliers(category_id=7, include_total=True)
    params = mock_request.call_args.kwargs["params"]
    assert params == {"limit": 100, "mode": 4, "category": 7, "pagination_data": 1}
    assert result == {"total": 3, "page": 1, "limit": 100, "items": [{"id": 9}]}


# ---------------------------------------------------------------------------
# R5: mode validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_mode", [5, -1, "x", 1.5, None])
@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("get_customers", {}),
        ("get_thirdparties_by_category", {"category_id": 7}),
        ("search_customers", {"sqlfilters": "(t.nom:like:'%A%')"}),
        ("search_thirdparties", {"sqlfilters": "(t.nom:like:'%A%')"}),
    ],
)
async def test_mode_validation_rejects_invalid(client, method, kwargs, bad_mode):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        with pytest.raises(ValueError, match="mode"):
            await getattr(client, method)(mode=bad_mode, **kwargs)
    mock_request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("good_mode", [0, 1, 2, 3, 4, "2"])
async def test_mode_validation_accepts_ints_in_range(client, good_mode):
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.get_customers(mode=good_mode)
    assert mock_request.call_args.kwargs["params"]["mode"] == int(good_mode)


# ---------------------------------------------------------------------------
# R6: search variants mode routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_union_path_slices_from_filtered_rows(client):
    """R6: category_id + mode=0 → slim full scan with sqlfilters ANDed upstream, slice from FILTERED rows."""
    slim_rows = [{"id": 2, "name": "ACME", "client": 2, "town": "x"}]
    with _objects_then_rows(client, [1, 2], [], [slim_rows, [{"id": 2}]]) as mock_request:
        result = await client.search_customers(sqlfilters="(t.nom:like:'%ACME%')", category_id=7, limit=1)
    calls = mock_request.call_args_list
    assert calls[0].kwargs["params"] == {"type": "customer", "onlyids": 1}
    assert calls[1].kwargs["params"] == {"type": "supplier", "onlyids": 1}
    # slim scan over ALL member IDs, sqlfilters ANDed, slim properties
    scan = calls[2].kwargs["params"]
    assert scan["sqlfilters"] == "((t.rowid:=:1) OR (t.rowid:=:2)) AND ((t.nom:like:'%ACME%'))"
    assert scan["properties"] == "id,name,client,town"
    assert scan["limit"] == 2
    assert "category" not in scan
    # page fetch re-fetches only the sliced (filtered) IDs
    page = calls[3].kwargs["params"]
    assert page["sqlfilters"] == "((t.rowid:=:2)) AND ((t.nom:like:'%ACME%'))"
    assert page["limit"] == 1
    assert result == [{"id": 2}]


@pytest.mark.asyncio
async def test_search_union_finds_match_beyond_first_limit_ids(client):
    """Regression: a match beyond the first `limit` member IDs must not be missed."""
    slim_rows = [{"id": 5, "name": "ACME", "client": 2, "town": "x"}]
    with _objects_then_rows(client, [1, 2, 3, 4, 5], [], [slim_rows, [{"id": 5}]]) as mock_request:
        result = await client.search_customers(sqlfilters="(t.nom:like:'%ACME%')", category_id=7, limit=2)
    calls = mock_request.call_args_list
    assert calls[3].kwargs["params"]["sqlfilters"] == "((t.rowid:=:5)) AND ((t.nom:like:'%ACME%'))"
    assert result == [{"id": 5}]


@pytest.mark.asyncio
async def test_search_native_mode_with_category(client):
    """R6: category_id + mode 1..4 → native category+mode+sqlfilters."""
    with patch.object(client, "request", new=AsyncMock(return_value=[])) as mock_request:
        await client.search_thirdparties(sqlfilters="(t.nom:like:'%A%')", category_id=7, mode=4, limit=5)
    params = mock_request.call_args.kwargs["params"]
    assert params == {"limit": 5, "sqlfilters": "(t.nom:like:'%A%')", "mode": 4, "category": 7}


@pytest.mark.asyncio
async def test_search_union_unknown_category_propagates(client):
    with patch.object(client, "request", new=AsyncMock(side_effect=DolibarrAPIError("category not found", 404))):
        with pytest.raises(DolibarrAPIError, match="category not found"):
            await client.search_customers(sqlfilters="(t.nom:like:'%A%')", category_id=7)
