"""Unit tests for supplier proposal (price request) tools.

Verified API contract (Dolibarr source, htdocs/supplier_proposal/class/api_supplier_proposals.class.php
at tags 21.0.0 and 24.0.4, and develop):

- ``GET /supplierproposals`` (index) accepts ``thirdparty_ids`` and ``sqlfilters``.
- ``POST /supplierproposals`` requires ``socid`` ($FIELDS). A ``lines`` array inserts
  EMPTY lines on Dolibarr <= 24.0.x (fixed in develop only, Dolibarr/dolibarr#41007),
  so the client never sends lines at creation.
- ``POST /supplierproposals/{id}/line`` (singular) exists only on Dolibarr >= 25.0.0
  (@since 25.0.0, postLine): the dispatch reads the instance version via the status
  endpoint and refuses with an explicit error on older instances.
- No REST endpoint validates a supplier proposal or updates/deletes a line on ANY
  released Dolibarr, and POST /documents/upload refuses modulepart=supplier_proposal.
- llx_supplier_proposal has no validity-date column: create/update expose
  ``delivery_date`` instead, and the list sorts on the creation date.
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
class TestSupplierProposalClient:
    @patch("aiohttp.ClientSession.request")
    async def test_get_supplier_proposals_filters(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response("[]")

        async with client:
            await client.get_supplier_proposals(limit=10, supplier_id=7, status=0, page=2, sortfield="t.datec", sortorder="DESC")

        assert mock_request.call_args.kwargs["params"] == {
            "limit": 10,
            "thirdparty_ids": "7",
            "sqlfilters": "(t.fk_statut:=:0)",
            "page": 2,
            "sortfield": "t.datec",
            "sortorder": "DESC",
        }

    @patch("aiohttp.ClientSession.request")
    async def test_get_supplier_proposals_empty_404(self, mock_request, client):
        response = _response('{"error": {"code": 404, "message": "Not found"}}')
        response.status = 404
        mock_request.return_value.__aenter__.return_value = response

        async with client:
            assert await client.get_supplier_proposals(supplier_id=7) == []

    @patch("aiohttp.ClientSession.request")
    async def test_create_supplier_proposal_maps_fields_and_returns_ref(self, mock_request, client):
        """POST returns the id; a second GET reads the draft (PROV) reference."""
        mock_request.return_value.__aenter__.return_value = _response("5", '{"id": 5, "ref": "PROV5"}')

        async with client:
            result = await client.create_supplier_proposal(
                supplier_id=7, delivery_date="2026-12-20", project_id=3, note_public="Please quote"
            )

        assert result == {"id": 5, "ref": "PROV5"}
        calls = mock_request.call_args_list
        assert calls[0].args[:2] == ("POST", f"{BASE}/supplierproposals")
        expected_ts = int(datetime.strptime("2026-12-20", "%Y-%m-%d").timestamp())
        assert calls[0].kwargs["json"] == {
            "socid": 7,
            "delivery_date": expected_ts,
            "fk_projet": 3,
            "note_public": "Please quote",
        }
        assert calls[1].args[:2] == ("GET", f"{BASE}/supplierproposals/5")

    @patch("aiohttp.ClientSession.request")
    async def test_create_supplier_proposal_drops_lines(self, mock_request, client):
        """A lines array inserts empty lines on Dolibarr <= 24.0.x: never sent."""
        mock_request.return_value.__aenter__.return_value = _response("5", '{"id": 5, "ref": "PROV5"}')

        async with client:
            await client.create_supplier_proposal(supplier_id=7, lines=[{"desc": "X", "qty": 1, "subprice": 5}])

        payload = mock_request.call_args_list[0].kwargs["json"]
        assert "lines" not in payload

    @patch("aiohttp.ClientSession.request")
    async def test_create_supplier_proposal_requires_socid(self, mock_request, client):
        async with client:
            with pytest.raises(DolibarrValidationError):
                await client.create_supplier_proposal(note_public="no supplier")
        mock_request.assert_not_called()

    @patch("aiohttp.ClientSession.request")
    async def test_update_supplier_proposal_maps_fields(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5}')

        async with client:
            await client.update_supplier_proposal(5, note_private="internal", delivery_date="2026-12-01")

        args, kwargs = mock_request.call_args
        assert args[:2] == ("PUT", f"{BASE}/supplierproposals/5")
        expected_ts = int(datetime.strptime("2026-12-01", "%Y-%m-%d").timestamp())
        assert kwargs["json"] == {"note_private": "internal", "delivery_date": expected_ts}

    @patch("aiohttp.ClientSession.request")
    async def test_delete_supplier_proposal_draft(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response(
            '{"id": 5, "status": 0}', '{"success": {"code": 200, "message": "deleted"}}'
        )

        async with client:
            result = await client.delete_supplier_proposal(5)

        calls = mock_request.call_args_list
        assert calls[0].args[:2] == ("GET", f"{BASE}/supplierproposals/5")
        assert calls[1].args[:2] == ("DELETE", f"{BASE}/supplierproposals/5")
        assert result["success"]["code"] == 200

    @patch("aiohttp.ClientSession.request")
    async def test_delete_supplier_proposal_refuses_non_draft(self, mock_request, client):
        """Dolibarr's REST delete has no status guard: the client refuses non-drafts."""
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5, "statut": 1}')

        async with client:
            with pytest.raises(DolibarrValidationError) as exc_info:
                await client.delete_supplier_proposal(5)

        assert exc_info.value.status_code == 409
        mock_request.assert_called_once()  # only the GET: no DELETE reached Dolibarr

    @patch("aiohttp.ClientSession.request")
    async def test_add_supplier_proposal_line(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response("15")

        async with client:
            result = await client.add_supplier_proposal_line(
                5, desc="Option", qty=1, subprice=200, remise_percent=5, vat=20, product_id=4, product_type=1
            )

        assert result == 15
        args, kwargs = mock_request.call_args
        assert args[:2] == ("POST", f"{BASE}/supplierproposals/5/line")
        assert kwargs["json"] == {
            "desc": "Option",
            "qty": 1,
            "subprice": 200,
            "remise_percent": 5,
            "tva_tx": 20,
            "fk_product": 4,
            "product_type": 1,
        }


def test_summarize_supplier_proposal():
    summary = server_mod._summarize_supplier_proposal(
        {
            "id": "5",
            "ref": "PROV5",
            "socid": "7",
            "datec": 1765900800,
            "delivery_date": 1797724800,
            "total_ht": "700.00000000",
            "total_tva": "140.00000000",
            "total_ttc": "840.00000000",
            "statut": "1",
            "fk_projet": "3",
            "lines": [{"id": 1}],
        }
    )
    assert summary["id"] == 5
    assert summary["ref"] == "PROV5"
    assert summary["socid"] == 7
    assert summary["status"] == "validated"
    assert summary["delivery_date"] == "2026-12-20"
    assert summary["project_id"] == 3
    assert "lines" not in summary


def test_supplier_proposal_tools_registered():
    names = {tool.name for tool in server_mod._all_tools()}
    assert {
        "get_supplier_proposals",
        "get_supplier_proposal_by_id",
        "create_supplier_proposal",
        "update_supplier_proposal",
        "delete_supplier_proposal",
        "add_supplier_proposal_line",
    } <= names


def test_supplier_proposal_write_tools_in_is_write_tool():
    for name in ("create_supplier_proposal", "update_supplier_proposal", "delete_supplier_proposal"):
        assert server_mod.is_write_tool(name), name
        config = Config(dolibarr_url="https://erp.example.com", dolibarr_api_key="k", mcp_read_only=True)
        assert not server_mod.is_tool_allowed(name, config), name
    for name in ("get_supplier_proposals", "get_supplier_proposal_by_id"):
        assert not server_mod.is_write_tool(name), name
    # add_ is a write prefix too
    assert server_mod.is_write_tool("add_supplier_proposal_line")


def test_no_rest_only_tools_registered():
    """No tool wraps endpoints that do not exist on any released Dolibarr."""
    names = {tool.name for tool in server_mod._all_tools()}
    assert "validate_supplier_proposal" not in names
    assert "update_supplier_proposal_line" not in names
    assert "delete_supplier_proposal_line" not in names
    assert "upload_supplier_proposal_document" not in names


class TestSupplierProposalGating:
    """add_supplier_proposal_line reads the instance version and refuses below 25.0.0."""

    @pytest.mark.asyncio
    async def test_refused_on_dolibarr_24(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_status.return_value = {"success": {"dolibarr_version": "24.0.4"}}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(
                "add_supplier_proposal_line", {"supplier_proposal_id": 5, "qty": 1, "subprice": 10}
            )
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        payload = json.loads(text)
        assert payload["error"] == "Unsupported Dolibarr version"
        assert payload["status"] == 501
        assert "25.0.0" in payload["message"]
        instance.add_supplier_proposal_line.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_refused_when_version_unreadable(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_status.return_value = {"success": {"dolibarr_version": "Connected"}}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(
                "add_supplier_proposal_line", {"supplier_proposal_id": 5, "qty": 1, "subprice": 10}
            )
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        payload = json.loads(text)
        assert payload["error"] == "Unsupported Dolibarr version"
        instance.add_supplier_proposal_line.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_allowed_on_dolibarr_25(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_status.return_value = {"success": {"dolibarr_version": "25.0.0"}}
        instance.add_supplier_proposal_line.return_value = 15
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(
                "add_supplier_proposal_line", {"supplier_proposal_id": 5, "qty": 1, "subprice": 10}
            )
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        assert json.loads(text) == 15
        instance.add_supplier_proposal_line.assert_awaited_once_with(5, qty=1, subprice=10)


class TestSupplierProposalDispatch:
    """Every supplier proposal tool has a dispatch branch and forwards the right arguments."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name,arguments,method",
        [
            ("get_supplier_proposal_by_id", {"supplier_proposal_id": 5}, "get_supplier_proposal_by_id"),
            ("create_supplier_proposal", {"supplier_id": 7}, "create_supplier_proposal"),
            ("delete_supplier_proposal", {"supplier_proposal_id": 5}, "delete_supplier_proposal"),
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
    async def test_get_supplier_proposals_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.get_supplier_proposals.return_value = []
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("get_supplier_proposals", {"supplier_id": 7, "status": "draft"})
        instance.get_supplier_proposals.assert_awaited_once_with(
            limit=20, supplier_id=7, status=0, page=0, sortfield="t.datec", sortorder="DESC"
        )

    @pytest.mark.asyncio
    async def test_get_supplier_proposals_rejects_unknown_status(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("get_supplier_proposals", {"status": "wrong"})
        instance.get_supplier_proposals.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_supplier_proposal_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.update_supplier_proposal.return_value = {}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("update_supplier_proposal", {"supplier_proposal_id": 5, "note_public": "N"})
        instance.update_supplier_proposal.assert_awaited_once_with(5, note_public="N")
