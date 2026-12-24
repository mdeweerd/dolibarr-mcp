"""
CRUD Operations Integration Tests for Dolibarr MCP Server.

These tests verify complete CRUD operations for all Dolibarr entities.
Run with: pytest tests/test_crud_operations.py -v
"""

# pylint: disable=duplicate-code,import-error,import-outside-toplevel,missing-function-docstring,unused-import,wrong-import-order,wrong-import-position

import os

# Add src to path for imports
import sys
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from dolibarr_mcp import Config, DolibarrClient  # noqa: E402
from dolibarr_mcp.dolibarr_client import (  # noqa: E402
    DolibarrAPIError,
    DolibarrValidationError,
)


class TestCRUDOperations:
    """Test complete CRUD operations for all Dolibarr entities."""

    @pytest.fixture
    def config(self):
        """Create a test configuration."""
        return Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="test_api_key", log_level="INFO")

    @pytest.fixture
    def client(self, config):
        """Create a test client instance."""
        return DolibarrClient(config)

    # Customer (Third Party) CRUD Tests

    @pytest.mark.asyncio
    async def test_customer_crud_lifecycle(self, client):
        """Test complete customer CRUD lifecycle."""
        # Mock responses for each operation
        with patch.object(client, "request") as mock_request:
            # Create
            mock_request.return_value = {"id": 1}
            customer_id = await client.create_customer({"name": "Test Company", "email": "test@company.com"})
            assert customer_id == 1

            # Read
            mock_request.return_value = {"id": 1, "name": "Test Company", "email": "test@company.com"}
            customer = await client.get_customer_by_id(1)
            assert customer["name"] == "Test Company"

            # Update
            mock_request.return_value = {"id": 1, "name": "Updated Company"}
            result = await client.update_customer(1, {"name": "Updated Company"})
            assert result["name"] == "Updated Company"

            # Delete
            mock_request.return_value = {"success": True}
            result = await client.delete_customer(1)
            assert result["success"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "type_value, expected",
        [
            (1, {"client": 1, "fournisseur": 0, "code_client": "-1"}),
            (2, {"client": 0, "fournisseur": 1, "code_fournisseur": "-1"}),
            (3, {"client": 1, "fournisseur": 1, "code_client": "-1", "code_fournisseur": "-1"}),
        ],
    )
    async def test_create_thirdparty_requests_auto_codes(self, client, type_value, expected):
        """Numbering modules need code_client/code_fournisseur='-1' to generate codes."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = 5
            await client.create_customer(name="ACME SARL", type=type_value)
        payload = mock_request.call_args.kwargs["data"]
        for key, value in expected.items():
            assert payload[key] == value
        if type_value == 1:
            assert "code_fournisseur" not in payload
        if type_value == 2:
            assert "code_client" not in payload

    @pytest.mark.asyncio
    async def test_create_thirdparty_keeps_explicit_code(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = 5
            await client.create_customer(name="X", type=2, code_fournisseur="SU-MANUAL")
        assert mock_request.call_args.kwargs["data"]["code_fournisseur"] == "SU-MANUAL"

    @pytest.mark.asyncio
    async def test_update_customer_passes_idprof_fields_to_put(self, client):
        """Dolibarr's PUT /thirdparties/{id} writes siren/siret from the idprof1/idprof2
        properties (siren/siret keys are a silent no-op), so they must reach the payload."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"id": 1}
            await client.update_customer(1, idprof1="123456789", idprof2="12345678900012", idprof3="4711Z")
        call = mock_request.call_args
        assert call.args[0] == "PUT"
        assert call.args[1] == "thirdparties/1"
        payload = call.kwargs["data"]
        assert payload["idprof1"] == "123456789"
        assert payload["idprof2"] == "12345678900012"
        assert payload["idprof3"] == "4711Z"

    @pytest.mark.asyncio
    async def test_get_customers_without_filter_sends_no_sqlfilters(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = []
            await client.get_customers(limit=50, page=2)
        params = mock_request.call_args.kwargs["params"]
        assert params["limit"] == 50
        assert "sqlfilters" not in params

    @pytest.mark.asyncio
    async def test_get_customers_filters_on_client_type(self, client):
        """client=N must translate to sqlfilters (t.client:=:N) on GET /thirdparties."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [{"id": 7, "client": 2}]
            rows = await client.get_customers(client=2)
        assert mock_request.call_args.args[1] == "thirdparties"
        assert mock_request.call_args.kwargs["params"]["sqlfilters"] == "(t.client:=:2)"
        assert rows == [{"id": 7, "client": 2}]

    @pytest.mark.asyncio
    async def test_get_customers_idprof2_empty_filter(self, client):
        """idprof2_empty=True keeps rows whose SIRET (t.siret) is NULL or ''."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = []
            await client.get_customers(idprof2_empty=True)
        sqlfilters = mock_request.call_args.kwargs["params"]["sqlfilters"]
        assert "(t.siret:is:null)" in sqlfilters
        assert "(t.siret:=:'')" in sqlfilters

    @pytest.mark.asyncio
    async def test_get_customers_combines_client_and_idprof2_empty(self, client):
        """client and idprof2_empty filters are ANDed in one sqlfilters parameter."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = []
            await client.get_customers(client=0, idprof2_empty=True)
        sqlfilters = mock_request.call_args.kwargs["params"]["sqlfilters"]
        assert sqlfilters == "(t.client:=:0) AND ((t.siret:is:null) OR (t.siret:=:''))"

    @pytest.mark.asyncio
    async def test_get_customers_ids_filter(self, client):
        """ids=[...] re-reads a batch in ONE call via sqlfilters on t.rowid."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [{"id": 12}, {"id": 42}]
            rows = await client.get_customers(ids=[12, 42])
        params = mock_request.call_args.kwargs["params"]
        assert params["sqlfilters"] == "((t.rowid:=:12) OR (t.rowid:=:42))"
        assert params["limit"] >= 2
        assert rows == [{"id": 12}, {"id": 42}]

    @pytest.mark.asyncio
    async def test_get_customers_empty_ids_returns_empty_without_http(self, client):
        with patch.object(client, "request") as mock_request:
            rows = await client.get_customers(ids=[])
        assert rows == []
        mock_request.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "sort_by, sort_order, field, order",
        [
            ("id", "asc", "t.rowid", "ASC"),
            ("id", "desc", "t.rowid", "DESC"),
            ("name", None, "t.nom", "ASC"),
            ("client", "desc", "t.client", "DESC"),
        ],
    )
    async def test_get_customers_sort_params(self, client, sort_by, sort_order, field, order):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = []
            await client.get_customers(sort_by=sort_by, sort_order=sort_order)
        params = mock_request.call_args.kwargs["params"]
        assert params["sortfield"] == field
        assert params["sortorder"] == order

    @pytest.mark.asyncio
    async def test_get_customers_rejects_unknown_sort_by(self, client):
        with pytest.raises(ValueError, match="sort_by"):
            await client.get_customers(sort_by="rowid; DROP TABLE llx_societe")  # must never reach the API

    @pytest.mark.asyncio
    async def test_get_customers_fields_projection(self, client):
        """fields projects each row locally onto the allowlist; extra keys are dropped."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [
                {"id": 1, "name": "ACME", "address": "1 rue de la Paix", "idprof2": "12345678900012", "internal_note": "x"}
            ]
            rows = await client.get_customers(fields=["id", "name", "idprof2"])
        assert rows == [{"id": 1, "name": "ACME", "idprof2": "12345678900012"}]

    @pytest.mark.asyncio
    async def test_get_customers_rejects_unknown_field(self, client):
        with pytest.raises(ValueError, match="Unknown fields"):
            await client.get_customers(fields=["id", "password"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "method, kwargs, endpoint",
        [
            ("get_orders", {"ref": "CO26"}, "orders"),
            ("get_projects", {"ref": "PJ26"}, "projects"),
            ("get_interventions", {"ref": "FI26"}, "interventions"),
        ],
    )
    async def test_list_tools_filter_on_ref_prefix(self, client, method, kwargs, endpoint):
        """ref='X' must translate to sqlfilters (t.ref:like:'X%') on the list endpoint."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = []
            await getattr(client, method)(**kwargs)
        assert mock_request.call_args.args[1] == endpoint
        assert mock_request.call_args.kwargs["params"]["sqlfilters"] == "(t.ref:like:'" + kwargs["ref"] + "%')"

    @pytest.mark.asyncio
    async def test_list_tools_without_ref_send_no_sqlfilters(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = []
            await client.get_orders()
            await client.get_projects()
            await client.get_interventions()
        for call in mock_request.call_args_list:
            assert "sqlfilters" not in call.kwargs["params"]

    @pytest.mark.asyncio
    async def test_get_documents_filters_on_filename(self, client):
        """filename_contains filters the listed files locally (case-insensitive)."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [
                {"name": "FA2601-0001.pdf", "fullname": "/srv/documents/facture/FA2601-0001/FA2601-0001.pdf"},
                {"name": "factur-x.xml", "fullname": "/srv/documents/facture/FA2601-0001/factur-x.xml"},
            ]
            rows = await client.get_documents("invoice", ref="FA2601-0001", filename_contains="FACTUR-X")
        assert mock_request.call_args.kwargs["params"]["ref"] == "FA2601-0001"
        assert [r["name"] for r in rows] == ["factur-x.xml"]

    @pytest.mark.asyncio
    async def test_update_customer_passes_client_type_to_put(self, client):
        """The thirdparty type is llx_societe.client (0=Other, 1=Customer, 2=Prospect,
        3=Customer+Prospect); 'client' must reach the PUT payload unmodified (unlike
        'type', which update_customer maps to the customer/supplier flags)."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"id": 1}
            await client.update_customer(1, client=2)
        call = mock_request.call_args
        assert call.args[0] == "PUT"
        assert call.args[1] == "thirdparties/1"
        assert call.kwargs["data"] == {"client": 2}

    @pytest.mark.asyncio
    async def test_batch_update_customers_returns_result_per_item(self, client):
        """Each item gets its own entry; success carries the full updated third party."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                {"id": 12, "idprof1": "123456789", "idprof2": "12345678900012"},
                {"id": 13, "client": 1},
            ]
            results = await client.batch_update_customers(
                [
                    {"customer_id": 12, "idprof1": "123456789", "idprof2": "12345678900012"},
                    {"customer_id": 13, "client": 1},
                ]
            )
        assert [r["customer_id"] for r in results] == [12, 13]
        assert all(r["ok"] for r in results)
        assert results[0]["result"]["idprof1"] == "123456789"
        # one PUT per item, with only the sent fields in the payload
        assert mock_request.call_count == 2
        payloads = [c.kwargs["data"] for c in mock_request.call_args_list]
        assert payloads[0] == {"idprof1": "123456789", "idprof2": "12345678900012"}
        assert payloads[1] == {"client": 1}

    @pytest.mark.asyncio
    async def test_batch_update_customers_continues_after_item_error(self, client):
        """A failing item yields ok=False with the error and does not stop the batch."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                {"id": 1, "name": "A"},
                DolibarrAPIError("Not found", status_code=404),
                {"id": 3, "name": "C"},
            ]
            results = await client.batch_update_customers(
                [{"customer_id": 1, "name": "A"}, {"customer_id": 2, "name": "B"}, {"customer_id": 3, "name": "C"}]
            )
        assert [r["ok"] for r in results] == [True, False, True]
        assert results[1]["error"]["status_code"] == 404
        assert results[2]["result"]["name"] == "C"

    @pytest.mark.asyncio
    async def test_batch_update_customers_rejects_unknown_field_before_http(self, client):
        """Allowlist enforced on ALL items before any HTTP call (no partial batch)."""
        with patch.object(client, "request") as mock_request:
            with pytest.raises(ValueError, match="Unknown fields"):
                await client.batch_update_customers([{"customer_id": 1, "name": "A"}, {"customer_id": 2, "admin": 1}])
            mock_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_update_customers_requires_customer_id(self, client):
        with patch.object(client, "request") as mock_request:
            with pytest.raises(ValueError, match="customer_id"):
                await client.batch_update_customers([{"name": "no id"}])
            mock_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_update_customers_accepts_notes(self, client):
        """note_private/note_public are in the batch allowlist and reach the PUT payload."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"id": 5, "note_private": "np", "note_public": "pub"}
            results = await client.batch_update_customers([{"customer_id": 5, "note_private": "np", "note_public": "pub"}])
        assert results[0]["ok"] is True
        assert mock_request.call_args.kwargs["data"] == {"note_private": "np", "note_public": "pub"}

    @pytest.mark.asyncio
    async def test_get_categories_sends_type_param(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [{"id": 7, "label": "Closed in Sirene", "type": 2}]
            rows = await client.get_categories(type="customer", limit=50)
        mock_request.assert_called_once()
        assert mock_request.call_args.args[1] == "categories"
        params = mock_request.call_args.kwargs["params"]
        assert params["type"] == "customer"
        assert params["limit"] == 50
        assert rows[0]["label"] == "Closed in Sirene"

    @pytest.mark.asyncio
    async def test_get_categories_thirdparty_alias_queries_both_families(self, client):
        """Default 'thirdparty' fans out to customer + supplier; Dolibarr rejects the literal type."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                [{"id": 7, "label": "Closed in Sirene", "type": 2}],  # customer family
                [{"id": 9, "label": "Vendor tag", "type": 1}],  # supplier family
            ]
            rows = await client.get_categories(limit=50)
        calls = mock_request.call_args_list
        assert len(calls) == 2
        assert calls[0].args == ("GET", "categories")
        assert calls[0].kwargs["params"] == {"limit": 50, "type": "customer"}
        assert calls[1].kwargs["params"] == {"limit": 50, "type": "supplier"}
        assert [r["id"] for r in rows] == [7, 9]

    @pytest.mark.asyncio
    async def test_get_categories_thirdparty_alias_caps_combined_limit(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                [{"id": 1}, {"id": 2}, {"id": 3}],
                [{"id": 4}, {"id": 5}],
            ]
            rows = await client.get_categories(limit=4)
        assert [r["id"] for r in rows] == [1, 2, 3, 4]

    @pytest.mark.asyncio
    async def test_get_categories_thirdparty_alias_limit_zero_returns_all(self, client):
        """limit=0 means no cap (as for explicit types): both family calls happen, all rows returned."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                [{"id": 1}, {"id": 2}],
                [{"id": 3}],
            ]
            rows = await client.get_categories(limit=0)
        calls = mock_request.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs["params"] == {"limit": 0, "type": "customer"}
        assert calls[1].kwargs["params"] == {"limit": 0, "type": "supplier"}
        assert [r["id"] for r in rows] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_get_categories_empty_list_returns_empty(self, client):
        """Dolibarr answers 404 when a filtered list is empty; _get_list maps it to []."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = DolibarrAPIError("No list found", status_code=404)
            rows = await client.get_categories()
        assert rows == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "action, method",
        [("add", "POST"), ("remove", "DELETE")],
    )
    async def test_set_thirdparty_category_endpoint(self, client, action, method):
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                {"id": 7, "type": 2},  # _resolve_category_type: GET categories/7
                {"success": True},  # POST|DELETE objects call
            ]
            await client.set_thirdparty_category(42, 7, action=action)
        calls = mock_request.call_args_list
        assert calls[0].args == ("GET", "categories/7")
        assert calls[1].args[0] == method
        assert calls[1].args[1] == "categories/7/objects/customer/42"

    @pytest.mark.asyncio
    async def test_set_thirdparty_category_rejects_bad_action(self, client):
        with patch.object(client, "request") as mock_request:
            with pytest.raises(ValueError, match="action"):
                await client.set_thirdparty_category(42, 7, action="drop")
            mock_request.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw_type, expected",
        [
            (1, "supplier"),
            ("1", "supplier"),
            ("supplier", "supplier"),
            (2, "customer"),
            ("2", "customer"),
            ("customer", "customer"),
        ],
    )
    async def test_resolve_category_type(self, client, raw_type, expected):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"id": 7, "type": raw_type}
            result = await client._resolve_category_type(7)
        assert result == expected
        mock_request.assert_called_once_with("GET", "categories/7")

    @pytest.mark.asyncio
    async def test_resolve_category_type_rejects_unsupported(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"id": 7, "type": 3}
            with pytest.raises(ValueError, match="unsupported type"):
                await client._resolve_category_type(7)

    @pytest.mark.asyncio
    async def test_get_thirdparties_by_category_mode0_uses_client_side_union(self, client):
        """FR-16 R2: mode=0 reads both category tables (raw GETs) then ONE rowid-chain page fetch."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                [42],  # customer table member IDs
                [],  # supplier table member IDs
                [{"id": 42, "name": "ACME"}],  # rowid-chain page fetch
            ]
            result = await client.get_thirdparties_by_category(7)
        calls = mock_request.call_args_list
        assert calls[0].args == ("GET", "categories/7/objects")
        assert calls[0].kwargs["params"] == {"type": "customer", "onlyids": 1}
        assert calls[1].args == ("GET", "categories/7/objects")
        assert calls[1].kwargs["params"] == {"type": "supplier", "onlyids": 1}
        assert calls[2].args == ("GET", "thirdparties")
        assert calls[2].kwargs["params"]["sqlfilters"] == "((t.rowid:=:42))"
        assert result == [{"id": 42, "name": "ACME"}]

    @pytest.mark.asyncio
    async def test_get_thirdparties_by_category_mode_and_page(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [{"id": 99, "name": "Supplier Corp"}]
            result = await client.get_thirdparties_by_category(7, limit=50, page=2, mode=4)
        params = mock_request.call_args.kwargs["params"]
        assert params == {"limit": 50, "category": 7, "mode": 4, "page": 1}
        assert result == [{"id": 99, "name": "Supplier Corp"}]

    @pytest.mark.asyncio
    async def test_get_thirdparties_by_category_unknown_category_404_propagates(self, client):
        """FR-16 R2: mode=0 union — an unknown category 404 is an error, never []."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = DolibarrAPIError("category not found", 404)
            with pytest.raises(DolibarrAPIError, match="category not found"):
                await client.get_thirdparties_by_category(7)

    @pytest.mark.asyncio
    async def test_get_thirdparties_by_category_native_empty_existing_category_returns_empty(self, client):
        """FR-16 R3: native mode + empty result + existing category → [] (after the existence guard)."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                DolibarrAPIError("No customers found", 404),  # native list read
                {"id": 7, "type": 2},  # existence guard: category exists
            ]
            result = await client.get_thirdparties_by_category(7, mode=1)
        assert result == []

    @pytest.mark.asyncio
    async def test_get_thirdparties_by_category_native_empty_unknown_category_raises(self, client):
        """FR-16 R3: native mode + empty result + unknown category → clear error."""
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [
                DolibarrAPIError("No customers found", 404),  # native list read
                DolibarrAPIError("category not found", 404),  # existence guard
            ]
            with pytest.raises(DolibarrAPIError, match="Unknown category_id 7"):
                await client.get_thirdparties_by_category(7, mode=1)

    @pytest.mark.asyncio
    async def test_get_thirdparties_by_category_non_list_returns_empty(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"error": "not a list"}
            result = await client.get_thirdparties_by_category(7)
        assert result == []

    @pytest.mark.asyncio
    async def test_get_thirdparties_by_category_rejects_limit_zero_without_http(self, client):
        with patch.object(client, "request") as mock_request:
            with pytest.raises(ValueError, match="limit"):
                await client.get_thirdparties_by_category(7, limit=0)
        mock_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_thirdparty_category_invalid_type_prevents_write(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"id": 7, "type": "product"}
            with pytest.raises(ValueError, match="unsupported type"):
                await client.set_thirdparty_category(42, 7, action="add")
        assert mock_request.call_count == 1
        assert mock_request.call_args.args == ("GET", "categories/7")

    # Product CRUD Tests

    @pytest.mark.asyncio
    async def test_product_crud_lifecycle(self, client):
        """Test complete product CRUD lifecycle."""
        with patch.object(client, "request") as mock_request:
            # Create
            mock_request.return_value = {"id": 10}
            product_id = await client.create_product(
                {
                    "ref": "TEST-PROD",
                    "label": "Test Product",
                    "type": "service",
                    "price": 99.99,
                    "description": "Test product description",
                }
            )
            assert product_id == 10

            # Read
            mock_request.return_value = {"id": 10, "label": "Test Product", "price": "99.99"}
            product = await client.get_product_by_id(10)
            assert product["label"] == "Test Product"

            # Update
            mock_request.return_value = {"id": 10, "price": "149.99"}
            result = await client.update_product(10, {"price": 149.99})
            assert result["price"] == "149.99"

            # Delete
            mock_request.return_value = {"success": True}
            result = await client.delete_product(10)
            assert result["success"] is True

    # Invoice CRUD Tests

    @pytest.mark.asyncio
    async def test_invoice_crud_lifecycle(self, client):
        """Test complete invoice CRUD lifecycle."""
        with patch.object(client, "request") as mock_request:
            # Create
            mock_request.return_value = {"id": 100}
            invoice_id = await client.create_invoice(
                {
                    "socid": 1,  # Customer ID
                    "date": datetime.now().isoformat(),
                    "lines": [{"desc": "Service", "qty": 1, "subprice": 100}],
                }
            )
            assert invoice_id == 100

            # Read
            mock_request.return_value = {"id": 100, "ref": "INV-2024-100", "total_ttc": "100.00"}
            invoice = await client.get_invoice_by_id(100)
            assert invoice["ref"] == "INV-2024-100"

            # Update
            mock_request.return_value = {"id": 100, "date_lim_reglement": "2024-02-01"}
            result = await client.update_invoice(100, {"date_lim_reglement": "2024-02-01"})
            assert result["date_lim_reglement"] == "2024-02-01"

            # Delete
            mock_request.return_value = {"success": True}
            result = await client.delete_invoice(100)
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_invoice_creation_with_product_lines(self, client):
        """Test invoice creation with linked product lines."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = {"id": 101}

            # Create invoice with product link and service type
            await client.create_invoice(
                {
                    "socid": 1,
                    "lines": [
                        {"desc": "Linked Product", "qty": 1, "subprice": 50, "product_id": 10, "product_type": 0},
                        {"desc": "Service Line", "qty": 2, "subprice": 100, "product_type": 1},
                    ],
                }
            )

            # Verify payload transformation
            call_args = mock_request.call_args
            assert call_args is not None
            method, endpoint = call_args[0]
            kwargs = call_args[1]

            assert method == "POST"
            assert endpoint == "invoices"

            payload = kwargs["data"]
            lines = payload["lines"]

            # Check first line (Product)
            assert lines[0]["fk_product"] == 10
            assert "product_id" not in lines[0]
            assert lines[0]["product_type"] == 0

            # Check second line (Service)
            assert lines[1]["product_type"] == 1

    # Order CRUD Tests

    @pytest.mark.asyncio
    async def test_order_crud_lifecycle(self, client):
        """Test complete order CRUD lifecycle."""
        with patch.object(client, "request") as mock_request:
            # Create
            mock_request.return_value = {"id": 50}
            order_id = await client.create_order({"socid": 1, "date": datetime.now().isoformat()})
            assert order_id == 50

            # Read
            mock_request.return_value = {"id": 50, "ref": "ORD-2024-50", "socid": 1}
            order = await client.get_order_by_id(50)
            assert order["ref"] == "ORD-2024-50"

            # Update
            mock_request.return_value = {"id": 50, "note_public": "Updated note"}
            result = await client.update_order(50, {"note_public": "Updated note"})
            assert result["note_public"] == "Updated note"

            # Delete
            mock_request.return_value = {"success": True}
            result = await client.delete_order(50)
            assert result["success"] is True

    # Contact CRUD Tests

    @pytest.mark.asyncio
    async def test_contact_crud_lifecycle(self, client):
        """Test complete contact CRUD lifecycle."""
        with patch.object(client, "request") as mock_request:
            # Create
            mock_request.return_value = {"id": 20}
            contact_id = await client.create_contact({"firstname": "John", "lastname": "Doe", "email": "john.doe@example.com"})
            assert contact_id == 20

            # Read
            mock_request.return_value = {"id": 20, "firstname": "John", "lastname": "Doe", "email": "john.doe@example.com"}
            contact = await client.get_contact_by_id(20)
            assert contact["firstname"] == "John"

            # Update
            mock_request.return_value = {"id": 20, "phone": "+1234567890"}
            result = await client.update_contact(20, {"phone": "+1234567890"})
            assert result["phone"] == "+1234567890"

            # Delete
            mock_request.return_value = {"success": True}
            result = await client.delete_contact(20)
            assert result["success"] is True

    # User Management Tests

    @pytest.mark.asyncio
    async def test_user_crud_lifecycle(self, client):
        """Test complete user CRUD lifecycle."""
        with patch.object(client, "request") as mock_request:
            # Create
            mock_request.return_value = {"id": 5}
            user_id = await client.create_user(
                {"login": "testuser", "lastname": "User", "firstname": "Test", "email": "testuser@example.com"}
            )
            assert user_id == 5

            # Read
            mock_request.return_value = {"id": 5, "login": "testuser", "email": "testuser@example.com"}
            user = await client.get_user_by_id(5)
            assert user["login"] == "testuser"

            # Update
            mock_request.return_value = {"id": 5, "admin": 1}
            result = await client.update_user(5, {"admin": 1})
            assert result["admin"] == 1

            # Delete
            mock_request.return_value = {"success": True}
            result = await client.delete_user(5)
            assert result["success"] is True

    # Batch Operations Tests

    @pytest.mark.asyncio
    async def test_batch_operations(self, client):
        """Test batch operations for multiple entities."""
        with patch.object(client, "request") as mock_request:
            # Get multiple customers
            mock_request.return_value = [
                {"id": 1, "name": "Company A"},
                {"id": 2, "name": "Company B"},
                {"id": 3, "name": "Company C"},
            ]
            customers = await client.get_customers(limit=3)
            assert len(customers) == 3

            # Get multiple products
            mock_request.return_value = [{"id": 10, "label": "Product A"}, {"id": 11, "label": "Product B"}]
            products = await client.get_products(limit=2)
            assert len(products) == 2

    # Error Handling Tests

    @pytest.mark.asyncio
    async def test_error_handling(self, client):
        """Test error handling in CRUD operations."""
        with patch.object(client, "request") as mock_request:
            # Test 404 Not Found
            mock_request.side_effect = Exception("404 Not Found")
            with pytest.raises(Exception, match="404"):
                await client.get_customer_by_id(999)

            # Test validation error
            mock_request.side_effect = Exception("Validation Error: Missing required field")
            with pytest.raises(DolibarrValidationError):
                await client.create_product({})

            # Test connection error
            mock_request.side_effect = Exception("Connection refused")
            with pytest.raises(Exception, match="Connection"):
                await client.test_connection()


class TestMCPServerIntegration:
    """Test MCP Server integration with Dolibarr API."""

    @pytest.mark.asyncio
    async def test_server_initialization(self):
        """Test server initialization and configuration."""
        with patch("dolibarr_mcp.config.Config") as mock_config_class:
            mock_config_class.return_value = Config(dolibarr_url="https://test.com", dolibarr_api_key="key", log_level="INFO")

            # Import the server module to test initialization
            from dolibarr_mcp import dolibarr_mcp_server

            assert dolibarr_mcp_server.server is not None

    @pytest.mark.asyncio
    async def test_server_tool_execution(self):
        """Test server tool execution via client."""
        config = Config(dolibarr_url="https://test.com", dolibarr_api_key="key", log_level="INFO")

        with patch("dolibarr_mcp.dolibarr_client.DolibarrClient") as mock_client_class:
            mock_client = mock_client_class.return_value
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.get_customers = AsyncMock(return_value=[{"id": 1, "name": "Test Company"}])

            # Create real client
            async with DolibarrClient(config) as client:
                # Mock the request
                client.get_customers = mock_client.get_customers
                result = await client.get_customers()
                assert len(result) == 1
                assert result[0]["name"] == "Test Company"


if __name__ == "__main__":
    # Run tests with coverage
    pytest.main([__file__, "-v", "--cov=dolibarr_mcp", "--cov-report=term-missing"])

    @pytest.mark.asyncio
    async def test_get_customers_town_contains_filters_locally_across_pages(self, client):
        """town_contains is a LOCAL substring filter: it finds literal '(', '%', quotes,
        which SQL LIKE cannot match, and paginates internally until limit matches."""
        with patch.object(client, "request") as mock_request:
            page0 = [{"id": i, "town": "Ville (Test)" if i % 2 == 0 else "Plain"} for i in range(100)]
            page1 = [{"id": 100, "town": 'Weird "%" Town'}]
            mock_request.side_effect = [page0, page1, DolibarrAPIError("not found", status_code=404)]
            rows = await client.get_customers(limit=10, town_contains="(")
        assert len(rows) == 10  # limit of matches, not of scanned rows
        assert all("(" in r["town"] for r in rows)
        # auto-pagination used 0-based pages internally
        pages_sent = [c.kwargs["params"]["page"] for c in mock_request.call_args_list]
        assert pages_sent == [0, 1, 2]
        # no sqlfilters involved in the local filter
        assert all("sqlfilters" not in c.kwargs["params"] for c in mock_request.call_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("needle", ["(", "%", '"', ",", "'"])
    async def test_get_customers_town_contains_matches_special_chars_literally(self, client, needle):
        """Literal special characters are matched in Python, not through SQL LIKE."""
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [
                {"id": 1, "town": "A (B)"},
                {"id": 2, "town": "100% certain"},
                {"id": 3, "town": 'Say "hi", ok'},
                {"id": 4, "town": "O'Brien"},
                {"id": 5, "town": "Plain"},
            ]
            rows = await client.get_customers(limit=100, town_contains=needle)
        expected = {"(": [1], "%": [2], '"': [3], ",": [3], "'": [4]}[needle]
        assert [r["id"] for r in rows] == expected

    @pytest.mark.asyncio
    async def test_get_customers_town_contains_stops_on_empty_page(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.side_effect = [[{"id": 1, "town": "X (Y)"}], []]
            rows = await client.get_customers(limit=50, town_contains="(")
        assert [r["id"] for r in rows] == [1]
        assert mock_request.call_count == 2

    @pytest.mark.asyncio
    async def test_get_customers_town_contains_combines_with_server_filters(self, client):
        with patch.object(client, "request") as mock_request:
            mock_request.return_value = [{"id": 1, "town": "Bastia (20)"}]
            rows = await client.get_customers(client=0, town_contains="(", sort_by="id")
        params = mock_request.call_args.kwargs["params"]
        assert params["sqlfilters"] == "(t.client:=:0)"
        assert params["sortfield"] == "t.rowid"
        assert [r["id"] for r in rows] == [1]
