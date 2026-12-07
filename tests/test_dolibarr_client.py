"""Tests for Dolibarr client functionality."""

# pylint: disable=duplicate-code,import-error,protected-access,too-few-public-methods,wrong-import-order

from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import (
    DolibarrAPIError,
    DolibarrClient,
    DolibarrValidationError,
)


class TestDolibarrClient:
    """Test cases for the DolibarrClient."""

    def test_config_validation(self):
        """Test configuration validation."""
        # Test valid configuration
        config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")
        assert config.dolibarr_url == "https://test.dolibarr.com/api/index.php"
        assert config.api_key == "test_key"

        # Test validation
        config.validate_config()  # Should not raise

        # Test invalid URL
        with pytest.raises(ValueError, match="must start with http"):
            invalid_config = Config(dolibarr_url="invalid-url", api_key="test_key")
            invalid_config.validate_config()

    @pytest.mark.asyncio
    async def test_client_session_management(self):
        """Test client session management."""
        config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")

        client = DolibarrClient(config)

        # Test session starts as None
        assert client.session is None

        # Test session creation
        await client.start_session()
        assert client.session is not None

        # Test session cleanup
        await client.close_session()
        assert client.session is None

    @pytest.mark.asyncio
    async def test_context_manager(self):
        """Test async context manager functionality."""
        config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")

        async with DolibarrClient(config) as client:
            assert client.session is not None

        # Session should be closed after context exit
        assert client.session is None

    @pytest.mark.asyncio
    @patch("aiohttp.ClientSession.request")
    async def test_successful_api_request(self, mock_request):
        """Test successful API request."""
        # Mock response
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.text.return_value = '{"success": {"code": 200, "dolibarr_version": "21.0.1"}}'
        mock_request.return_value.__aenter__.return_value = mock_response

        config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")

        async with DolibarrClient(config) as client:
            result = await client.get_status()

            assert "success" in result
            assert result["success"]["code"] == 200
            assert result["success"]["dolibarr_version"] == "21.0.1"

    @pytest.mark.asyncio
    @patch("aiohttp.ClientSession.request")
    async def test_api_error_handling(self, mock_request):
        """Test API error handling."""
        # Mock error response
        mock_response = AsyncMock()
        mock_response.status = 404
        mock_response.reason = "Not Found"
        mock_response.text.return_value = '{"error": "Object not found"}'
        mock_request.return_value.__aenter__.return_value = mock_response

        config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")

        async with DolibarrClient(config) as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.get_customer_by_id(999)

            assert exc_info.value.status_code == 404
            assert "Object not found" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_validation_error_on_missing_ref(self):
        """Ensure client-side validation catches missing product ref."""
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
            allow_ref_autogen=False,
        )

        client = DolibarrClient(config)
        client.request = AsyncMock(return_value={"id": 1})  # Should not be called

        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.create_product({"label": "No Ref", "type": "service", "price": 12.5})

        assert exc_info.value.response_data["missing_fields"] == ["ref"]
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_autogen_ref_when_enabled(self):
        """Auto-generate refs when allowed by configuration."""
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
            allow_ref_autogen=True,
            ref_autogen_prefix="AUTOREF",
        )

        client = DolibarrClient(config)
        client.request = AsyncMock(return_value={"id": 42, "ref": "AUTOREF_123"})

        await client.create_product({"label": "Generated Ref Product", "type": "service", "price": 10})

        assert client.request.await_count == 1
        sent_payload = client.request.call_args.kwargs["data"]
        assert "ref" in sent_payload
        assert sent_payload["ref"].startswith("AUTOREF_")

    @pytest.mark.asyncio
    async def test_product_validation_requires_price_field(self):
        """Ensure products require at least one pricing field."""
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
        )

        client = DolibarrClient(config)
        client.request = AsyncMock(return_value={"id": 99})  # Should not be called

        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.create_product({"ref": "SKU-1", "label": "Widget", "type": "product"})

        assert exc_info.value.response_data["missing_fields"] == ["price or price_ttc"]
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_product_validation_allows_price_ttc(self):
        """Validate products using price_ttc instead of price."""
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
        )

        client = DolibarrClient(config)
        client.request = AsyncMock(return_value={"id": 101})

        await client.create_product({"ref": "SKU-2", "label": "Widget TTC", "type": "product", "price_ttc": 12.5})

        sent_payload = client.request.call_args.kwargs["data"]
        assert sent_payload["price_ttc"] == 12.5
        assert "price" not in sent_payload

    @pytest.mark.asyncio
    async def test_project_validation_missing_socid(self):
        """Ensure projects require ref and socid (name/title also required)."""
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
        )

        client = DolibarrClient(config)
        client.request = AsyncMock(return_value={"id": 33})  # Should not be called

        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.create_project({"ref": "PRJ-1", "title": "Missing Soc"})

        assert "socid" in exc_info.value.response_data["missing_fields"]
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_project_autogen_ref_when_enabled(self):
        """Auto-generate project references when allowed and missing."""
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
            allow_ref_autogen=True,
            ref_autogen_prefix="PROJ",
        )

        client = DolibarrClient(config)
        client.request = AsyncMock(return_value={"id": 77})

        await client.create_project({"title": "Generated Ref Project", "socid": 5})

        sent_payload = client.request.call_args.kwargs["data"]
        assert "ref" in sent_payload
        assert sent_payload["ref"].startswith("PROJ_")

    @pytest.mark.asyncio
    @patch("aiohttp.ClientSession.request")
    async def test_internal_error_correlation_id(self, mock_request):
        """Include correlation IDs for unexpected server errors."""
        mock_response = AsyncMock()
        mock_response.status = 500
        mock_response.reason = "Internal Server Error"
        mock_response.text.return_value = '{"message": "Database unavailable"}'
        mock_request.return_value.__aenter__.return_value = mock_response

        config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")

        async with DolibarrClient(config) as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.get_project_by_id(1)

            assert exc_info.value.status_code == 500
            assert "correlation_id" in exc_info.value.response_data

    def test_url_building(self):
        """Test URL building functionality."""
        config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")

        client = DolibarrClient(config)

        # Test with leading slash
        url = client._build_url("/users")
        assert url == "https://test.dolibarr.com/api/index.php/users"

        # Test without leading slash
        url = client._build_url("users")
        assert url == "https://test.dolibarr.com/api/index.php/users"

        # Test with trailing slash in base URL
        client.base_url = "https://test.dolibarr.com/api/index.php/"
        url = client._build_url("users")
        assert url == "https://test.dolibarr.com/api/index.php/users"


class TestDolibarrAPIError:
    """Test cases for DolibarrAPIError."""

    def test_error_creation(self):
        """Test error object creation."""
        error = DolibarrAPIError(message="Test error", status_code=400, response_data={"error": "Bad request"})

        assert str(error) == "Test error"
        assert error.status_code == 400
        assert error.response_data == {"error": "Bad request"}

    def test_error_without_optional_params(self):
        """Test error creation without optional parameters."""
        error = DolibarrAPIError("Simple error")

        assert str(error) == "Simple error"
        assert error.status_code is None
        assert error.response_data is None


# Example of how to add integration tests
@pytest.mark.integration
class TestDolibarrIntegration:
    """Integration tests (require real Dolibarr instance)."""

    @pytest.mark.asyncio
    async def test_real_connection(self):
        """Test connection to real Dolibarr instance."""
        # Skip if no real credentials available
        try:
            config = Config.from_env()
            config.validate_config()
        except ValueError:
            pytest.skip("No valid Dolibarr configuration available")

        async with DolibarrClient(config) as client:
            try:
                result = await client.get_status()
                assert "success" in result or "dolibarr_version" in str(result)
            except DolibarrAPIError as e:
                pytest.fail(f"API connection failed: {e}")


class TestDolibarrErrorTransmission:
    """Transmission rules: a Dolibarr error must never be masked or rewritten by the bridge."""

    @staticmethod
    def _client() -> DolibarrClient:
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
        )
        return DolibarrClient(config)

    @staticmethod
    def _mock_400(mock_request, body: str):
        mock_response = AsyncMock()
        mock_response.status = 400
        mock_response.reason = "Bad Request"
        mock_response.text.return_value = body
        mock_request.return_value.__aenter__.return_value = mock_response

    @pytest.mark.asyncio
    @patch('aiohttp.ClientSession.request')
    async def test_400_preserves_dolibarr_error_body_verbatim(self, mock_request):
        """Rules 1 & 6: error.code / error.message and the exact received text are returned as-is."""
        body = '{"error": {"code": 400, "message": "datepaye field missing"}}'
        self._mock_400(mock_request, body)

        async with self._client() as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.dolibarr_raw_api(
                    method="POST",
                    endpoint="supplierinvoices/5/payments",
                    data={"amount": 100},
                )

        err = exc_info.value
        assert err.status_code == 400
        # Original Dolibarr body preserved, not replaced by a generic message
        assert err.response_data["error"] == {"code": 400, "message": "datepaye field missing"}
        assert err.response_data["message"] == "datepaye field missing"
        assert str(err) == "datepaye field missing"
        # Rule 6: exact text received from Dolibarr is always attached
        assert err.response_data["dolibarr_raw_response"] == body

    @pytest.mark.asyncio
    @patch('aiohttp.ClientSession.request')
    async def test_400_field_missing_fills_missing_fields_from_real_message(self, mock_request):
        """Rules 3 & 5: 'X field missing' names the missing field, relayed without interpretation."""
        self._mock_400(mock_request, '{"error": {"code": 400, "message": "chid field missing"}}')

        async with self._client() as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.dolibarr_raw_api(
                    method="POST",
                    endpoint="salaries/106/payments",
                    data={"amounts": "3000"},
                )

        assert exc_info.value.response_data["missing_fields"] == ["chid"]
        assert exc_info.value.response_data["message"] == "chid field missing"

    @pytest.mark.asyncio
    @patch('aiohttp.ClientSession.request')
    async def test_400_amounts_must_be_keyed_by_salary_id(self, mock_request):
        """Rules 4 & 5: 'amounts must be keyed by the salary id N' is relayed and parsed."""
        self._mock_400(
            mock_request,
            '{"error": {"code": 400, "message": "amounts must be keyed by the salary id 106"}}',
        )

        async with self._client() as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.dolibarr_raw_api(
                    method="POST",
                    endpoint="salaries/106/payments",
                    data={"chid": 106, "amounts": "3000"},
                )

        err = exc_info.value.response_data
        assert err["message"] == "amounts must be keyed by the salary id 106"
        assert err["invalid_fields"][0]["field"] == "amounts"
        assert "salary id 106" in err["dolibarr_raw_response"]

    @pytest.mark.asyncio
    @patch('aiohttp.ClientSession.request')
    async def test_400_payment_error_markers_are_parsed(self, mock_request):
        """Rule 5: 'Payment error' / 'Add payment to bank error' markers fill invalid_fields."""
        self._mock_400(
            mock_request,
            '{"error": {"code": 400, "message": "Add payment to bank error: Payment error"}}',
        )

        async with self._client() as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.dolibarr_raw_api(
                    method="POST",
                    endpoint="supplierinvoices/5/payments",
                    params={"amount": 100},
                )

        fields = [f["field"] for f in exc_info.value.response_data["invalid_fields"]]
        assert "payment" in fields
        assert "bank_payment" in fields

    @pytest.mark.asyncio
    @patch('aiohttp.ClientSession.request')
    async def test_request_body_is_transmitted_identically(self, mock_request):
        """Rule 2: the JSON body (incl. nested objects like amounts keyed by id) is sent intact."""
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.text.return_value = '{"id": 1}'
        mock_request.return_value.__aenter__.return_value = mock_response

        payload = {"chid": 106, "amounts": {"106": "3000"}, "accountid": 1, "datepaye": 1735689600}
        async with self._client() as client:
            await client.dolibarr_raw_api(
                method="POST",
                endpoint="salaries/106/payments",
                data=payload,
            )

        sent = mock_request.call_args.kwargs["json"]
        assert sent == payload
        assert sent["amounts"] == {"106": "3000"}


class TestPayVat:
    """pay_vat: API-only payment on a VAT declaration (POST /vatpayments/{id}/payments)."""

    @staticmethod
    def _client() -> DolibarrClient:
        config = Config(
            dolibarr_url="https://test.dolibarr.com/api/index.php",
            api_key="test_key",
        )
        return DolibarrClient(config)

    @pytest.mark.asyncio
    async def test_pay_vat_posts_documented_contract(self):
        """The exact body of PR #40767 is sent to POST /vatpayments/{id}/payments."""
        client = self._client()
        client.request = AsyncMock(return_value={"id": 12})

        await client.pay_vat(
            declaration_id=106,
            amount=673.00,
            datepaye="2026-11-26",
            payment_type_id=3,
            accountid=1,
            num_payment="TVA1-112026-3310CA3",
            note="Règlement TVA 10/2026 (CA3)",
        )

        client.request.assert_awaited_once()
        call = client.request.call_args
        assert call.args[0] == "POST"
        assert call.args[1] == "vatpayments/106/payments"
        assert call.kwargs["data"] == {
            "datepaye": "2026-11-26",
            "amount": 673.00,
            "paiementtype": 3,
            "accountid": 1,
            "closepaidvat": 1,
            "num_payment": "TVA1-112026-3310CA3",
            "note": "Règlement TVA 10/2026 (CA3)",
        }

    @pytest.mark.asyncio
    async def test_pay_vat_optional_fields_omitted_when_absent(self):
        client = self._client()
        client.request = AsyncMock(return_value={"id": 12})

        await client.pay_vat(
            declaration_id=106,
            amount=1030.40,
            datepaye=1765929600,
            payment_type_id=3,
            accountid=1,
            closepaidvat=0,
        )

        data = client.request.call_args.kwargs["data"]
        assert data == {
            "datepaye": 1765929600,
            "amount": 1030.40,
            "paiementtype": 3,
            "accountid": 1,
            "closepaidvat": 0,
        }
        assert "num_payment" not in data and "note" not in data

    @pytest.mark.asyncio
    async def test_pay_vat_rejects_invalid_arguments_without_api_call(self):
        client = self._client()
        client.request = AsyncMock()

        for kwargs in [
            {"declaration_id": 0, "amount": 10, "datepaye": "2026-11-26", "payment_type_id": 3, "accountid": 1},
            {"declaration_id": 1, "amount": 0, "datepaye": "2026-11-26", "payment_type_id": 3, "accountid": 1},
            {"declaration_id": 1, "amount": -5, "datepaye": "2026-11-26", "payment_type_id": 3, "accountid": 1},
            {"declaration_id": 1, "amount": 10, "datepaye": "26/11/2026", "payment_type_id": 3, "accountid": 1},
        ]:
            with pytest.raises(DolibarrValidationError):
                await client.pay_vat(**kwargs)

        client.request.assert_not_called()

    @pytest.mark.asyncio
    @patch('aiohttp.ClientSession.request')
    async def test_pay_vat_relays_dolibarr_400_verbatim(self, mock_request):
        """A Dolibarr 400 ('accountid field missing') is relayed raw, never masked."""
        body = '{"error": {"code": 400, "message": "Bad Request: accountid field missing"}}'
        mock_response = AsyncMock()
        mock_response.status = 400
        mock_response.reason = "Bad Request"
        mock_response.text.return_value = body
        mock_request.return_value.__aenter__.return_value = mock_response

        async with self._client() as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.pay_vat(
                    declaration_id=106,
                    amount=673.00,
                    datepaye="2026-11-26",
                    payment_type_id=3,
                    accountid=0,
                )

        err = exc_info.value
        assert err.status_code == 400
        assert str(err) == "Bad Request: accountid field missing"
        assert err.response_data["error"] == {"code": 400, "message": "Bad Request: accountid field missing"}
        assert err.response_data["dolibarr_raw_response"] == body

    @pytest.mark.asyncio
    @patch('aiohttp.ClientSession.request')
    async def test_pay_vat_on_dolibarr_24_returns_verbatim_404(self, mock_request):
        """On Dolibarr 24 (no /vatpayments route) the 404 is relayed verbatim."""
        body = '{"error": {"code": 404, "message": "Not found"}}'
        mock_response = AsyncMock()
        mock_response.status = 404
        mock_response.reason = "Not Found"
        mock_response.text.return_value = body
        mock_request.return_value.__aenter__.return_value = mock_response

        async with self._client() as client:
            with pytest.raises(DolibarrAPIError) as exc_info:
                await client.pay_vat(
                    declaration_id=106,
                    amount=673.00,
                    datepaye="2026-11-26",
                    payment_type_id=3,
                    accountid=1,
                )

        assert exc_info.value.status_code == 404
        assert str(exc_info.value) == "Not found"


if __name__ == "__main__":
    pytest.main([__file__])
