"""Tests for commercial proposal (quote) tools."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import DolibarrClient
from dolibarr_mcp.dolibarr_mcp_server import _all_tools, _summarize_proposal

BASE = "https://test.dolibarr.com/api/index.php"


def _response(*bodies):
    response = AsyncMock()
    response.status = 200
    response.text.side_effect = list(bodies)
    return response


@pytest.fixture
def client():
    return DolibarrClient(Config(dolibarr_url=BASE, api_key="test_key"))


@pytest.mark.asyncio
class TestProposalClient:
    @patch("aiohttp.ClientSession.request")
    async def test_create_proposal_maps_fields(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response("42")

        async with client:
            result = await client.create_proposal(
                customer_id=7,
                date="2024-03-15",
                validity_days=30,
                project_id=3,
                note_public="Thanks",
                lines=[{"desc": "Setup", "qty": 1, "subprice": 500, "vat": 20, "product_id": 9}],
            )

        assert result == 42
        args, kwargs = mock_request.call_args
        assert args[:2] == ("POST", f"{BASE}/proposals")
        expected_date = int(datetime(2024, 3, 15, 12, tzinfo=timezone.utc).timestamp())
        assert kwargs["json"] == {
            "socid": 7,
            "date": expected_date,
            "duree_validite": 30,
            "fk_project": 3,
            "note_public": "Thanks",
            "lines": [{"desc": "Setup", "qty": 1, "subprice": 500, "tva_tx": 20, "fk_product": 9}],
        }

    @patch("aiohttp.ClientSession.request")
    async def test_create_proposal_defaults_date_to_now(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response("1")

        async with client:
            await client.create_proposal(customer_id=7)

        payload = mock_request.call_args.kwargs["json"]
        assert isinstance(payload["date"], int)
        assert abs(payload["date"] - datetime.now(timezone.utc).timestamp()) < 60

    @patch("aiohttp.ClientSession.request")
    async def test_add_proposal_line(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response("15")

        async with client:
            result = await client.add_proposal_line(
                5, desc="Option", qty=1, subprice=200, remise_percent=100, vat=20, product_id=4, product_type=1
            )

        assert result == 15
        args, kwargs = mock_request.call_args
        assert args[:2] == ("POST", f"{BASE}/proposals/5/line")
        assert kwargs["json"] == {
            "desc": "Option",
            "qty": 1,
            "subprice": 200,
            "remise_percent": 100,
            "tva_tx": 20,
            "fk_product": 4,
            "product_type": 1,
        }

    @patch("aiohttp.ClientSession.request")
    async def test_update_proposal_line_sends_only_changes(self, mock_request, client):
        """Dolibarr keeps the proposal line fields that are not sent."""
        mock_request.return_value.__aenter__.return_value = _response('{"id": 15}')

        async with client:
            await client.update_proposal_line(5, 15, qty=6, vat=20)

        args, kwargs = mock_request.call_args
        assert args[:2] == ("PUT", f"{BASE}/proposals/5/lines/15")
        assert kwargs["json"] == {"qty": 6, "tva_tx": 20}

    @patch("aiohttp.ClientSession.request")
    async def test_update_proposal_keeps_validity_period(self, mock_request, client):
        """Dolibarr resets the end of validity on update unless the period is sent."""
        current = json.dumps({"id": 5, "date": 1710457200, "fin_validite": 1710457200 + 30 * 86400})
        mock_request.return_value.__aenter__.return_value = _response(current, '{"id": 5}')

        async with client:
            await client.update_proposal(5, ref_client="PO-123")

        args, kwargs = mock_request.call_args
        assert args[:2] == ("PUT", f"{BASE}/proposals/5")
        assert kwargs["json"] == {"ref_client": "PO-123", "duree_validite": 30}

    @patch("aiohttp.ClientSession.request")
    async def test_update_proposal_with_validity_period(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response('{"id": 5}')

        async with client:
            await client.update_proposal(5, validity_days=45)

        assert mock_request.call_count == 1
        assert mock_request.call_args.kwargs["json"] == {"duree_validite": 45}

    @patch("aiohttp.ClientSession.request")
    async def test_get_proposals_filters(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response("[]")

        async with client:
            await client.get_proposals(limit=10, customer_id=7, status=0, page=2, sortfield="t.datep", sortorder="DESC")

        assert mock_request.call_args.kwargs["params"] == {
            "limit": 10,
            "thirdparty_ids": "7",
            "sqlfilters": "(t.fk_statut:=:0)",
            "page": 2,
            "sortfield": "t.datep",
            "sortorder": "DESC",
        }

    @patch("aiohttp.ClientSession.request")
    async def test_get_proposals_empty_404(self, mock_request, client):
        response = _response('{"error": {"code": 404, "message": "Not Found: No proposal found"}}')
        response.status = 404
        mock_request.return_value.__aenter__.return_value = response

        async with client:
            assert await client.get_proposals(customer_id=7) == []

    @patch("aiohttp.ClientSession.request")
    async def test_validate_proposal(self, mock_request, client):
        mock_request.return_value.__aenter__.return_value = _response(json.dumps({"id": 5, "ref": "PR2403-0001"}))

        async with client:
            await client.validate_proposal(5)

        args, kwargs = mock_request.call_args
        assert args[:2] == ("POST", f"{BASE}/proposals/5/validate")
        assert kwargs["json"] == {"notrigger": 0}


def test_summarize_proposal():
    summary = _summarize_proposal(
        {
            "id": "5",
            "ref": "PR2403-0001",
            "socid": "7",
            "date": 1710457200,
            "fin_validite": 1713049200,
            "total_ht": "700.00000000",
            "statut": "1",
            "fk_project": None,
            "lines": [{"id": 1}],
        }
    )
    assert summary["id"] == 5
    assert summary["status"] == "validated"
    assert summary["socid"] == 7
    assert "lines" not in summary


def test_proposal_tools_registered():
    names = {tool.name for tool in _all_tools()}
    assert {
        "get_proposals",
        "get_proposal_by_id",
        "create_proposal",
        "update_proposal",
        "delete_proposal",
        "add_proposal_line",
        "update_proposal_line",
        "delete_proposal_line",
        "validate_proposal",
    } <= names
