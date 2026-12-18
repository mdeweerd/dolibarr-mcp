"""Unit tests for supplier order (purchase order) tools.

Verified API contract (Dolibarr source, htdocs/fourn/class/api_supplier_orders.class.php and
fournisseur.commande.class.php at tags 21.0.0 and 24.0.4, and develop):

- ``GET /supplierorders`` (index) accepts ``thirdparty_ids`` and a NATIVE ``status``
  keyword (draft, validated, approved, running, received_start, received_end,
  cancelled, refused) - unlike most supplier endpoints, no sqlfilters condition
  is needed. The same signature exists on 21.0.0 and 24.0.x.
- ``POST /supplierorders`` requires ``socid`` ($FIELDS) and ignores a ``lines``
  array (the handler code that would read it is commented out upstream).
- ``POST /supplierorders/{id}/lines`` (postLine) exists only on Dolibarr >= 23.0.0:
  the dispatch reads the instance version and refuses with an explicit error on
  older instances. CommandeFournisseur::addline() itself refuses non-draft orders.
- Neither ``POST {id}/makeorder`` nor CommandeFournisseur::commande() checks the
  status on Dolibarr 24.0.x and older (fixed upstream in develop only): the client
  refuses to send anything but an approved order (status 2), and to receive
  anything but a sent (3) or partially received (4) order.
- ``POST {id}/approve`` answers 403 on an empty body (upstream FIXME): a JSON body
  is always sent. No line update/delete, settodraft, refuse, cancel or invoiced
  flag route exists before 25.0, so no tool wraps them.
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as server_mod
from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import DolibarrClient, DolibarrValidationError

BASE = "https://test.dolibarr.com/api/index.php"


def _client() -> DolibarrClient:
    config = Config(dolibarr_url=BASE, api_key="test_key")
    return DolibarrClient(config)


def _mock_client(**kwargs) -> AsyncMock:
    client = AsyncMock(**kwargs)
    client.__aenter__.return_value = client
    return client


def _response(*bodies):
    response = AsyncMock()
    response.status = 200
    response.text.side_effect = list(bodies)
    return response


@pytest.fixture
def client():
    return _client()


@pytest.fixture(autouse=True)
def _clear_cache():
    server_mod._capability_cache.clear()
    yield
    server_mod._capability_cache.clear()


@pytest.mark.asyncio
class TestSupplierOrderClient:
    @patch("aiohttp.ClientSession.request")
    async def test_get_supplier_orders_filters(self, mock_request, client):
        """supplier_id travels as thirdparty_ids; status is the native keyword filter."""
        mock_request.return_value.__aenter__.return_value = _response("[]")

        async with client:
            await client.get_supplier_orders(
                limit=10, supplier_id=7, status="approved", page=2, sortfield="t.date_commande", sortorder="DESC"
            )

        assert mock_request.call_args.kwargs["params"] == {
            "limit": 10,
            "thirdparty_ids": "7",
            "status": "approved",
            "page": 2,
            "sortfield": "t.date_commande",
            "sortorder": "DESC",
        }

    @patch("aiohttp.ClientSession.request")
    async def test_get_supplier_orders_empty_404(self, mock_request, client):
        response = _response('{"error": {"code": 404, "message": "Not found"}}')
        response.status = 404
        mock_request.return_value.__aenter__.return_value = response

        async with client:
            assert await client.get_supplier_orders(supplier_id=7) == []

    @patch("aiohttp.ClientSession.request")
    async def test_create_supplier_order_maps_fields_and_returns_ref(self, mock_request, client):
        """POST returns the id; a second GET reads the draft (PROV) reference."""
        mock_request.return_value.__aenter__.return_value = _response("5", '{"id": 5, "ref": "PROV5"}')

        async with client:
            result = await client.create_supplier_order(
                supplier_id=7, delivery_date="2026-12-20", project_id=3, note_public="Please ship"
            )

        assert result == {"id": 5, "ref": "PROV5"}
        calls = mock_request.call_args_list
        assert calls[0].args[:2] == ("POST", f"{BASE}/supplierorders")
        expected_ts = int(datetime.strptime("2026-12-20", "%Y-%m-%d").timestamp())
        # CommandeFournisseur reads fk_project (not fk_projet) in create()/update().
        assert calls[0].kwargs["json"] == {
            "socid": 7,
            "delivery_date": expected_ts,
            "fk_project": 3,
            "note_public": "Please ship",
        }
        assert calls[1].args[:2] == ("GET", f"{BASE}/supplierorders/5")

    @patch("aiohttp.ClientSession.request")
    async def test_create_supplier_order_drops_lines(self, mock_request, client):
        """A lines array is ignored by the REST POST: never sent."""
        mock_request.return_value.__aenter__.return_value = _response("5", '{"id": 5, "ref": "PROV5"}')

        async with client:
            await client.create_supplier_order(supplier_id=7, lines=[{"desc": "X", "qty": 1, "subprice": 5}])

        payload = mock_request.call_args_list[0].kwargs["json"]
        assert "lines" not in payload

    @patch("aiohttp.ClientSession.request")
    async def test_create_supplier_order_requires_socid(self, mock_request, client):
        async with client:
            with pytest.raises(DolibarrValidationError):
                await client.create_supplier_order(note_public="no supplier")
        mock_request.assert_not_called()

    @patch("aiohttp.ClientSession.request")
    async def test_update_supplier_order_maps_fields(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5}')

        async with client:
            await client.update_supplier_order(5, note_private="internal", delivery_date="2026-12-01")

        args, kwargs = mock_request.call_args
        assert args[:2] == ("PUT", f"{BASE}/supplierorders/5")
        expected_ts = int(datetime.strptime("2026-12-01", "%Y-%m-%d").timestamp())
        assert kwargs["json"] == {"note_private": "internal", "delivery_date": expected_ts}

    @patch("aiohttp.ClientSession.request")
    async def test_delete_supplier_order_draft(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response(
            '{"id": 5, "status": 0}', '{"success": {"code": 200, "message": "Supplier order deleted"}}'
        )

        async with client:
            result = await client.delete_supplier_order(5)

        calls = mock_request.call_args_list
        assert calls[0].args[:2] == ("GET", f"{BASE}/supplierorders/5")
        assert calls[1].args[:2] == ("DELETE", f"{BASE}/supplierorders/5")
        assert result["success"]["code"] == 200

    @patch("aiohttp.ClientSession.request")
    async def test_delete_supplier_order_refuses_non_draft(self, mock_request, client):
        """Dolibarr's REST delete has no status guard: the client refuses non-drafts."""
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5, "statut": 1}')

        async with client:
            with pytest.raises(DolibarrValidationError) as exc_info:
                await client.delete_supplier_order(5)

        assert exc_info.value.status_code == 409
        mock_request.assert_called_once()  # only the GET: no DELETE reached Dolibarr

    @patch("aiohttp.ClientSession.request")
    async def test_add_supplier_order_line(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response("15")

        async with client:
            result = await client.add_supplier_order_line(
                5, desc="Option", qty=1, subprice=200, remise_percent=5, vat=20, product_id=4, product_type=1
            )

        assert result == 15
        args, kwargs = mock_request.call_args
        assert args[:2] == ("POST", f"{BASE}/supplierorders/5/lines")
        assert kwargs["json"] == {
            "desc": "Option",
            "qty": 1,
            "subprice": 200,
            "remise_percent": 5,
            "tva_tx": 20,
            "fk_product": 4,
            "product_type": 1,
        }

    @patch("aiohttp.ClientSession.request")
    async def test_validate_supplier_order(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response('{"success": {"code": 200}}')

        async with client:
            await client.validate_supplier_order(5, warehouse_id=2)

        args, kwargs = mock_request.call_args
        assert args[:2] == ("POST", f"{BASE}/supplierorders/5/validate")
        assert kwargs["json"] == {"idwarehouse": 2, "not_trigger": 0}

    @patch("aiohttp.ClientSession.request")
    async def test_approve_supplier_order_sends_json_body(self, mock_request, client):
        """Dolibarr answers 403 on an empty body (upstream FIXME): a JSON body always travels."""
        mock_request.return_value.__aenter__.return_value = _response('{"success": {"code": 200}}')

        async with client:
            await client.approve_supplier_order(5)

        args, kwargs = mock_request.call_args
        assert args[:2] == ("POST", f"{BASE}/supplierorders/5/approve")
        assert kwargs["json"] == {"idwarehouse": 0, "secondlevel": 0}

    @patch("aiohttp.ClientSession.request")
    async def test_send_supplier_order(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5, "status": 2}', '{"success": {"code": 200}}')

        async with client:
            await client.send_supplier_order(5, "2026-12-20", method=1, comment="by email")

        calls = mock_request.call_args_list
        assert calls[0].args[:2] == ("GET", f"{BASE}/supplierorders/5")
        assert calls[1].args[:2] == ("POST", f"{BASE}/supplierorders/5/makeorder")
        expected_ts = int(datetime.strptime("2026-12-20", "%Y-%m-%d").timestamp())
        assert calls[1].kwargs["json"] == {"date": expected_ts, "method": 1, "comment": "by email"}

    @patch("aiohttp.ClientSession.request")
    async def test_send_supplier_order_refuses_non_approved(self, mock_request, client):
        """The makeorder route has no status check on 24.0.x and older: the client guards."""
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5, "statut": 1}')

        async with client:
            with pytest.raises(DolibarrValidationError) as exc_info:
                await client.send_supplier_order(5, "2026-12-20")

        assert exc_info.value.status_code == 409
        mock_request.assert_called_once()  # only the GET: nothing was sent

    @patch("aiohttp.ClientSession.request")
    async def test_receive_supplier_order(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5, "status": 3}', '{"success": {"code": 200}}')
        lines = [{"fk_product": 4, "qty": 18, "warehouse": 1}]

        async with client:
            await client.receive_supplier_order(5, lines, comment="partial")

        calls = mock_request.call_args_list
        assert calls[0].args[:2] == ("GET", f"{BASE}/supplierorders/5")
        assert calls[1].args[:2] == ("POST", f"{BASE}/supplierorders/5/receive")
        assert calls[1].kwargs["json"] == {"closeopenorder": 1, "comment": "partial", "lines": lines}

    @patch("aiohttp.ClientSession.request")
    async def test_receive_supplier_order_refuses_draft(self, mock_request, client):
        """Receiving a draft would dispatch stock from an order that was never placed."""
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5, "status": 0}')

        async with client:
            with pytest.raises(DolibarrValidationError) as exc_info:
                await client.receive_supplier_order(5, [{"fk_product": 4, "qty": 1, "warehouse": 1}])

        assert exc_info.value.status_code == 409
        mock_request.assert_called_once()


def test_summarize_supplier_order():
    summary = server_mod._summarize_supplier_order(
        {
            "id": "5",
            "ref": "CF2505-005",
            "ref_supplier": "SO-2026-42",
            "socid": "7",
            "date_commande": 1796860800,
            "delivery_date": 1797724800,
            "total_ht": "700.00000000",
            "total_tva": "140.00000000",
            "total_ttc": "840.00000000",
            "statut": "3",
            "fk_project": "2",
            "lines": [{"id": 1}],
        }
    )
    assert summary["id"] == 5
    assert summary["ref"] == "CF2505-005"
    assert summary["ref_supplier"] == "SO-2026-42"
    assert summary["socid"] == 7
    assert summary["status"] == "sent_to_supplier"
    assert summary["date"] == "2026-12-10"
    assert summary["delivery_date"] == "2026-12-20"
    assert summary["project_id"] == 2
    assert "lines" not in summary


def test_supplier_order_tools_registered():
    names = {tool.name for tool in server_mod._all_tools()}
    assert {
        "get_supplier_orders",
        "get_supplier_order_by_id",
        "create_supplier_order",
        "update_supplier_order",
        "delete_supplier_order",
        "add_supplier_order_line",
        "validate_supplier_order",
        "approve_supplier_order",
        "send_supplier_order",
        "receive_supplier_order",
    } <= names


def test_supplier_order_write_tools_in_is_write_tool():
    """Lifecycle verbs are write tools too: approve_/send_/receive_ extend the prefixes."""
    for name in (
        "create_supplier_order",
        "update_supplier_order",
        "delete_supplier_order",
        "add_supplier_order_line",
        "validate_supplier_order",
        "approve_supplier_order",
        "send_supplier_order",
        "receive_supplier_order",
    ):
        assert server_mod.is_write_tool(name), name
        config = Config(dolibarr_url="https://erp.example.com", dolibarr_api_key="k", mcp_read_only=True)
        assert not server_mod.is_tool_allowed(name, config), name
    for name in ("get_supplier_orders", "get_supplier_order_by_id"):
        assert not server_mod.is_write_tool(name), name


def test_no_rest_only_tools_registered():
    """No tool wraps endpoints that do not exist before Dolibarr 25.0.0."""
    names = {tool.name for tool in server_mod._all_tools()}
    assert "update_supplier_order_line" not in names
    assert "delete_supplier_order_line" not in names
    assert "get_supplier_order_line" not in names
    assert "cancel_supplier_order" not in names
    assert "refuse_supplier_order" not in names
    assert "set_supplier_order_to_draft" not in names
    assert "set_supplier_order_invoiced" not in names


class TestSupplierOrderGating:
    """add_supplier_order_line reads the instance version and refuses below 23.0.0."""

    @pytest.mark.asyncio
    async def test_refused_on_dolibarr_21(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_status.return_value = {"success": {"dolibarr_version": "21.0.0"}}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(
                "add_supplier_order_line", {"supplier_order_id": 5, "qty": 1, "subprice": 10}
            )
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        payload = json.loads(text)
        assert payload["error"] == "Unsupported Dolibarr version"
        assert payload["status"] == 501
        assert "23.0.0" in payload["message"]
        instance.add_supplier_order_line.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_refused_when_version_unreadable(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_status.return_value = {"success": {"dolibarr_version": "Connected"}}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(
                "add_supplier_order_line", {"supplier_order_id": 5, "qty": 1, "subprice": 10}
            )
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        payload = json.loads(text)
        assert payload["error"] == "Unsupported Dolibarr version"
        instance.add_supplier_order_line.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_allowed_on_dolibarr_24(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_status.return_value = {"success": {"dolibarr_version": "24.0.4"}}
        instance.add_supplier_order_line.return_value = 15
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(
                "add_supplier_order_line", {"supplier_order_id": 5, "qty": 1, "subprice": 10}
            )
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        assert json.loads(text) == 15
        instance.add_supplier_order_line.assert_awaited_once_with(5, qty=1, subprice=10)


class TestSupplierOrderDispatch:
    """Every supplier order tool has a dispatch branch and forwards the right arguments."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name,arguments,method",
        [
            ("get_supplier_order_by_id", {"supplier_order_id": 5}, "get_supplier_order_by_id"),
            ("create_supplier_order", {"supplier_id": 7}, "create_supplier_order"),
            ("delete_supplier_order", {"supplier_order_id": 5}, "delete_supplier_order"),
            ("validate_supplier_order", {"supplier_order_id": 5}, "validate_supplier_order"),
            ("approve_supplier_order", {"supplier_order_id": 5}, "approve_supplier_order"),
            ("receive_supplier_order", {"supplier_order_id": 5, "lines": []}, "receive_supplier_order"),
        ],
    )
    async def test_dispatch_calls_the_client_method(self, monkeypatch, name, arguments, method):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        getattr(instance, method).return_value = {}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(name, arguments)
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        assert "Unknown tool" not in text
        getattr(instance, method).assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_supplier_orders_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_supplier_orders.return_value = []
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("get_supplier_orders", {"supplier_id": 7, "status": "approved"})
        instance.get_supplier_orders.assert_awaited_once_with(
            limit=20, supplier_id=7, status="approved", page=0, sortfield="t.date_commande", sortorder="DESC"
        )

    @pytest.mark.asyncio
    async def test_get_supplier_orders_rejects_unknown_status(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("get_supplier_orders", {"status": "wrong"})
        instance.get_supplier_orders.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_supplier_order_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.update_supplier_order.return_value = {}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("update_supplier_order", {"supplier_order_id": 5, "note_public": "N"})
        instance.update_supplier_order.assert_awaited_once_with(5, note_public="N")

    @pytest.mark.asyncio
    async def test_send_supplier_order_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.send_supplier_order.return_value = {}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("send_supplier_order", {"supplier_order_id": 5, "date": "2026-12-20", "method": 1})
        instance.send_supplier_order.assert_awaited_once_with(5, "2026-12-20", method=1, comment="")
