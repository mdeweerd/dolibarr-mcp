"""Tests for search tools (thirdparty, product, invoice search)."""

import re

# pylint: disable=duplicate-code,import-error,invalid-name,missing-function-docstring,missing-module-docstring,unused-import,unused-variable,wrong-import-order
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp.dolibarr_mcp_server import handle_call_tool


@pytest.mark.asyncio
async def test_search_products_by_ref():
    # Mock DolibarrClient
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        # Mock search_products response
        mock_instance.search_products = AsyncMock(return_value=[{"id": 1, "ref": "PRJ-123", "label": "Project 123"}])

        # Call the tool
        result = await handle_call_tool("search_products_by_ref", {"ref_prefix": "PRJ"})

        # Verify the call
        mock_instance.search_products.assert_called_once()
        call_args = mock_instance.search_products.call_args
        assert "sqlfilters" in call_args.kwargs
        assert call_args.kwargs["sqlfilters"] == "(t.ref:like:'PRJ%')"

        # Verify result
        assert "PRJ-123" in result[0].text


@pytest.mark.asyncio
async def test_resolve_product_ref_exact():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        # Mock search_products response (exact match)
        mock_instance.search_products = AsyncMock(return_value=[{"id": 1, "ref": "PRJ-123", "label": "Project 123"}])

        result = await handle_call_tool("resolve_product_ref", {"ref": "PRJ-123"})

        mock_instance.search_products.assert_called_once()
        assert "ok" in result[0].text
        assert "PRJ-123" in result[0].text


@pytest.mark.asyncio
async def test_resolve_product_ref_ambiguous():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        # Mock search_products response (multiple matches, none exact)
        mock_instance.search_products = AsyncMock(
            return_value=[
                {"id": 1, "ref": "PRJ-123-A", "label": "Project 123 A"},
                {"id": 2, "ref": "PRJ-123-B", "label": "Project 123 B"},
            ]
        )

        # Search for "PRJ-123" which matches both partially (hypothetically) but neither exactly
        result = await handle_call_tool("resolve_product_ref", {"ref": "PRJ-123"})

        assert "ambiguous" in result[0].text


@pytest.mark.asyncio
async def test_search_customers():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        mock_instance.search_customers = AsyncMock(return_value=[{"id": 1, "nom": "Acme Corp"}])

        _ = await handle_call_tool("search_customers", {"query": "Acme"})

        mock_instance.search_customers.assert_called_once()
        call_args = mock_instance.search_customers.call_args
        assert "sqlfilters" in call_args.kwargs
        assert "Acme" in call_args.kwargs["sqlfilters"]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["O'BRIEN", "O’BRIEN"])
async def test_search_customers_apostrophe_becomes_like_wildcard(query):
    # Dolibarr sqlfilters cannot match a literal apostrophe, whatever the escaping.
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_customers = AsyncMock(return_value=[{"id": 42, "name": "O'BRIEN"}])

        await handle_call_tool("search_customers", {"query": query})

        assert mock_instance.search_customers.call_args.kwargs["sqlfilters"] == (
            "((t.nom:like:'%O_BRIEN%') OR (t.name_alias:like:'%O_BRIEN%'))"
        )


@pytest.mark.asyncio
async def test_search_thirdparties_by_siren():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_thirdparties = AsyncMock(return_value=[{"id": 7, "idprof1": "123456789"}])

        result = await handle_call_tool("search_thirdparties", {"siren": "123456789"})

        sqlfilters = mock_instance.search_thirdparties.call_args.kwargs["sqlfilters"]
        assert sqlfilters == "(t.siren:=:'123456789')"
        assert "123456789" in result[0].text


@pytest.mark.asyncio
async def test_search_thirdparties_by_siret_with_kind():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_thirdparties = AsyncMock(return_value=[])

        await handle_call_tool("search_thirdparties", {"siret": "12345678900012", "kind": "customer"})

        sqlfilters = mock_instance.search_thirdparties.call_args.kwargs["sqlfilters"]
        assert sqlfilters == "(t.siret:=:'12345678900012') AND (t.client:!=:0)"


@pytest.mark.asyncio
async def test_search_thirdparties_combines_query_siren_siret():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_thirdparties = AsyncMock(return_value=[])

        await handle_call_tool("search_thirdparties", {"query": "Acme", "siren": "123456789"})

        sqlfilters = mock_instance.search_thirdparties.call_args.kwargs["sqlfilters"]
        assert "(t.siren:=:'123456789')" in sqlfilters
        assert "t.nom:like:'%Acme%'" in sqlfilters
        assert " AND " in sqlfilters


@pytest.mark.asyncio
async def test_search_thirdparties_escapes_injection_in_siren():
    # A quote in siren/siret must not close the sqlfilters string.
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_thirdparties = AsyncMock(return_value=[])

        await handle_call_tool("search_thirdparties", {"siren": "123' OR '1'='1"})

        sqlfilters = mock_instance.search_thirdparties.call_args.kwargs["sqlfilters"]
        assert "'1'='1" not in sqlfilters
        assert "(t.siren:=:'123_ OR _1_=_1')" == sqlfilters


@pytest.mark.asyncio
async def test_search_thirdparties_requires_a_criterion():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        result = await handle_call_tool("search_thirdparties", {"kind": "any"})

        assert result.isError is True
        assert "query, siren or siret" in result.content[0].text


@pytest.mark.asyncio
async def test_search_thirdparties_query_still_works_backward_compatible():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_thirdparties = AsyncMock(return_value=[{"id": 1, "nom": "Acme"}])

        await handle_call_tool("search_thirdparties", {"query": "Acme"})

        assert mock_instance.search_thirdparties.call_args.kwargs["sqlfilters"] == (
            "((t.nom:like:'%Acme%') OR (t.name_alias:like:'%Acme%'))"
        )


@pytest.mark.asyncio
async def test_get_categories_query_filters_labels_locally():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.get_categories = AsyncMock(
            return_value=[
                {"id": 7, "label": "Closed in Sirene"},
                {"id": 8, "label": "VIP"},
            ]
        )

        result = await handle_call_tool("get_categories", {"type": "thirdparty", "query": "sirene"})

        assert mock_instance.get_categories.call_args.kwargs["type"] == "thirdparty"
        assert "Closed in Sirene" in result[0].text
        assert "VIP" not in result[0].text


@pytest.mark.asyncio
async def test_set_thirdparty_category_dispatch():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.set_thirdparty_category = AsyncMock(return_value={"success": True})

        await handle_call_tool("set_thirdparty_category", {"customer_id": 42, "category_id": 7, "action": "add"})

        mock_instance.set_thirdparty_category.assert_called_once_with(42, 7, action="add")


@pytest.mark.asyncio
async def test_set_thirdparty_category_rejects_bad_action():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance

        result = await handle_call_tool("set_thirdparty_category", {"customer_id": 42, "category_id": 7, "action": "drop"})

        assert result.isError is True
        mock_instance.set_thirdparty_category.assert_not_called()


@pytest.mark.asyncio
async def test_get_thirdparties_by_category_dispatch():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.get_thirdparties_by_category = AsyncMock(return_value=[{"id": 42, "name": "ACME"}])

        await handle_call_tool("get_thirdparties_by_category", {"category_id": 7})

        mock_instance.get_thirdparties_by_category.assert_called_once_with(7, limit=100, page=1, mode=0, include_total=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["ACME (SARL)", "ACME (SARL", "ACME) SARL"])
async def test_search_customers_parens_become_like_wildcard(query):
    # Dolibarr's sqlfilters parser forbids parentheses inside criterion values:
    # a raw '(' would make the whole filter fail with 400 "Bad syntax".
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_customers = AsyncMock(return_value=[])

        await handle_call_tool("search_customers", {"query": query})

        sqlfilters = mock_instance.search_customers.call_args.kwargs["sqlfilters"]
        assert "_" in sqlfilters
        # no parenthesis may remain inside a quoted value
        for value in re.findall(r"'([^']*)'", sqlfilters):
            assert "(" not in value and ")" not in value


@pytest.mark.asyncio
async def test_search_thirdparties_siren_with_parens_is_neutralized():
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_thirdparties = AsyncMock(return_value=[])

        await handle_call_tool("search_thirdparties", {"siren": "123) OR (1=1"})

        sqlfilters = mock_instance.search_thirdparties.call_args.kwargs["sqlfilters"]
        assert sqlfilters == "(t.siren:=:'123_ OR _1=1')"


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["ACME, Inc", 'ACME "SARL"'])
async def test_search_comma_and_double_quote_pass_through_safely(query):
    # ',' and '"' are legal inside a sqlfilters LIKE value (verified against
    # Dolibarr 21.0.0's parser); only '(' ')' and "'" need the wildcard mapping.
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_customers = AsyncMock(return_value=[])

        await handle_call_tool("search_customers", {"query": query})

        sqlfilters = mock_instance.search_customers.call_args.kwargs["sqlfilters"]
        for value in re.findall(r"'([^']*)'", sqlfilters):
            assert "(" not in value and ")" not in value
        assert query.split()[0] in sqlfilters  # the term itself is preserved


@pytest.mark.asyncio
async def test_search_percent_is_a_like_wildcard_server_side():
    # '%' is forwarded as-is: it stays a SQL LIKE wildcard server-side, so a
    # literal '%' cannot be found via search — use get_customers town_contains.
    with patch("dolibarr_mcp.dolibarr_mcp_server.DolibarrClient") as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.search_customers = AsyncMock(return_value=[])

        await handle_call_tool("search_customers", {"query": "100%"})

        sqlfilters = mock_instance.search_customers.call_args.kwargs["sqlfilters"]
        assert "'%100%%'" in sqlfilters
