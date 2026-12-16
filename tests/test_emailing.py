"""Unit tests for the emailing tools (email templates & mass mailings).

Verified API contract (Dolibarr 24.0.4 source, htdocs/api/class/api_emailtemplates.class.php
and htdocs/comm/mailing/class/api_mailings.class.php — both endpoints exist only
Dolibarr >= 23):

- ``POST /emailtemplates`` requires label, topic, type_template ($FIELDS).
- ``GET /emailtemplates/{id}`` and ``GET /emailtemplates/label/{label}`` fetch one template.
- ``POST /mailings`` requires title, sujet, body ($FIELDS), and Mailing::create()
  additionally refuses to save without email_from ('ErrorFieldRequired MailFrom').
- ``POST /mailings/{id}/createTarget`` requires fk_mailing + email in the payload.
- ``PUT /emailtemplates/{id}`` merges the given fields into the fetched template
  (id and datec are refused by Dolibarr; a non-admin user only updates own
  templates), ``DELETE /emailtemplates/{id}`` only deletes own templates.
- ``PUT /mailings/{id}`` merges the given fields (subject sent as sujet);
  ``DELETE /mailings/{id}`` removes the campaign AND its recipients
  (Mailing::delete_targets), so the client refuses any campaign with a sending
  trace: status 2/3 or any target status 1/2/3.
- No REST endpoint sends a mailing: sending stays in the Dolibarr UI.
- get_emailing_substitution_fields is a static reference built from the Dolibarr
  24.0.4 source (htdocs/comm/mailing/card.php for the mailing recipient tags,
  getCommonSubstitutionArray() for the rest): no Dolibarr instance is called.

Compliance: the create/add tool descriptions must carry the GDPR/CNIL reminder
(GDPR (EU) 2016/679 art. 6(1)(f)/13/21(2); French CPCE art. L. 34-5;
CNIL prospection-commerciale doctrine).
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp import dolibarr_mcp_server as server_mod
from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import (
    DolibarrAPIError,
    DolibarrClient,
    DolibarrValidationError,
)


def _client() -> DolibarrClient:
    config = Config(dolibarr_url="https://test.dolibarr.com/api/index.php", api_key="test_key")
    return DolibarrClient(config)


def _request(no_cache: bool = False) -> SimpleNamespace:
    meta = SimpleNamespace(model_extra={"no-cache": True}) if no_cache else None
    return SimpleNamespace(params=SimpleNamespace(meta=meta))


def _mock_client(**kwargs) -> AsyncMock:
    client = AsyncMock(**kwargs)
    client.__aenter__.return_value = client
    return client


@pytest.fixture(autouse=True)
def _clear_cache():
    server_mod._capability_cache.clear()
    yield
    server_mod._capability_cache.clear()


async def _listed_names(request=None) -> set:
    tools = await server_mod.handle_list_tools(request or _request())
    return {tool.name for tool in tools}


class TestEmailingClient:
    """Client methods: request shapes and client-side validation."""

    @pytest.mark.asyncio
    async def test_get_email_templates_translates_page(self):
        client = _client()
        client.request = AsyncMock(return_value=[])
        await client.get_email_templates(limit=50, page=2)
        client.request.assert_awaited_once_with("GET", "emailtemplates", params={"limit": 50, "page": 1})

    @pytest.mark.asyncio
    async def test_get_email_templates_filters_client_side(self):
        client = _client()
        rows = [
            {"id": 1, "type_template": "facture_send", "active": "1"},
            {"id": 2, "type_template": "propal_send", "active": "0"},
        ]
        client.request = AsyncMock(return_value=rows)
        result = await client.get_email_templates(type_template="facture_send")
        assert result == [{"id": 1, "type_template": "facture_send", "active": "1"}]
        result = await client.get_email_templates(active=1)
        assert result == [{"id": 1, "type_template": "facture_send", "active": "1"}]

    @pytest.mark.asyncio
    async def test_get_email_template_by_id(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 7, "label": "tpl"})
        result = await client.get_email_template(template_id=7)
        assert result == {"id": 7, "label": "tpl"}
        client.request.assert_awaited_once_with("GET", "emailtemplates/7")

    @pytest.mark.asyncio
    async def test_get_email_template_by_label_quotes_the_label(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 9, "label": "Modèle été 2026"})
        await client.get_email_template(label="Modèle été 2026")
        client.request.assert_awaited_once_with("GET", "emailtemplates/label/Mod%C3%A8le%20%C3%A9t%C3%A9%202026")

    @pytest.mark.asyncio
    async def test_get_email_template_requires_id_or_label(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError):
            await client.get_email_template()

    @pytest.mark.asyncio
    async def test_create_email_template_validates_required_fields(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 1})  # must not be reached
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.create_email_template(label="only-label")
        assert exc_info.value.status_code == 400
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_email_template_posts_payload_and_returns_id(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 42})
        result = await client.create_email_template(
            label="Campagne clients",
            topic="Notre offre",
            type_template="thirdparty",
            content="<p>Bonjour __LASTNAME__</p>",
        )
        assert result == 42
        client.request.assert_awaited_once_with(
            "POST",
            "emailtemplates",
            data={
                "label": "Campagne clients",
                "topic": "Notre offre",
                "type_template": "thirdparty",
                "content": "<p>Bonjour __LASTNAME__</p>",
            },
        )

    @pytest.mark.asyncio
    async def test_get_mailings_lists(self):
        client = _client()
        client.request = AsyncMock(return_value=[{"id": 1, "status": 0}])
        result = await client.get_mailings(limit=10, page=2)
        assert result == [{"id": 1, "status": 0}]
        client.request.assert_awaited_once_with("GET", "mailings", params={"limit": 10, "page": 1})

    @pytest.mark.asyncio
    async def test_get_mailing_fetches_by_id(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 3})
        await client.get_mailing(3)
        client.request.assert_awaited_once_with("GET", "mailings/3")

    @pytest.mark.asyncio
    async def test_get_mailing_targets_lists(self):
        client = _client()
        client.request = AsyncMock(return_value=[{"email": "contact@societe-exemple.fr", "statut": 0}])
        result = await client.get_mailing_targets(3, limit=10, page=1)
        assert result == [{"email": "contact@societe-exemple.fr", "statut": 0}]
        client.request.assert_awaited_once_with("GET", "mailings/3/targets", params={"limit": 10})

    @pytest.mark.asyncio
    async def test_create_mailing_requires_email_from(self):
        # Dolibarr answers 'ErrorFieldRequired MailFrom'; the client must catch it first.
        client = _client()
        client.request = AsyncMock(return_value={"id": 1})  # must not be reached
        with pytest.raises(DolibarrValidationError):
            await client.create_mailing(title="T", subject="S", body="B", email_from="")
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_mailing_sends_sujet_and_returns_id(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 77})
        result = await client.create_mailing(
            title="Campagne",
            subject="Offre",
            body="<p>Bonjour</p>",
            email_from="contact@mycompany.example",
        )
        assert result == 77
        client.request.assert_awaited_once_with(
            "POST",
            "mailings",
            data={
                "title": "Campagne",
                "sujet": "Offre",
                "body": "<p>Bonjour</p>",
                "email_from": "contact@mycompany.example",
            },
        )

    @pytest.mark.asyncio
    async def test_add_mailing_target_validates_inputs(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 1})
        with pytest.raises(DolibarrValidationError):
            await client.add_mailing_target(mailing_id=0, email="contact@societe-exemple.fr")
        with pytest.raises(DolibarrValidationError):
            await client.add_mailing_target(mailing_id=5, email="not-an-address")
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_mailing_target_injects_fk_mailing(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 555})
        result = await client.add_mailing_target(
            mailing_id=5,
            email="contact@societe-exemple.fr",
            lastname="Societe du Centre",
            other="Paris;75001",
        )
        assert result == 555
        client.request.assert_awaited_once_with(
            "POST",
            "mailings/5/createTarget",
            data={
                "fk_mailing": 5,
                "email": "contact@societe-exemple.fr",
                "lastname": "Societe du Centre",
                "other": "Paris;75001",
            },
        )

    @pytest.mark.asyncio
    async def test_update_email_template_puts_payload(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 7, "label": "new", "active": 0})
        result = await client.update_email_template(7, label="new", active=0)
        assert result == {"id": 7, "label": "new", "active": 0}
        client.request.assert_awaited_once_with("PUT", "emailtemplates/7", data={"label": "new", "active": 0})

    @pytest.mark.asyncio
    async def test_update_email_template_rejects_invalid_inputs(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError):
            await client.update_email_template(0, label="x")  # invalid id
        with pytest.raises(DolibarrValidationError):
            await client.update_email_template(7)  # nothing to update
        with pytest.raises(DolibarrValidationError):
            await client.update_email_template(7, id=99)  # refused by Dolibarr
        with pytest.raises(DolibarrValidationError):
            await client.update_email_template(7, datec="2026-01-01")  # refused by Dolibarr
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_email_template_calls_delete(self):
        client = _client()
        client.request = AsyncMock(return_value={"success": {"code": 200, "message": "email template deleted"}})
        result = await client.delete_email_template(7)
        assert result["success"]["code"] == 200
        client.request.assert_awaited_once_with("DELETE", "emailtemplates/7")

    @pytest.mark.asyncio
    async def test_delete_email_template_rejects_invalid_id(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError):
            await client.delete_email_template("seven")
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_mailing_sends_sujet_and_returns_campaign(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 5, "status": 0, "sujet": "Offre"})
        result = await client.update_mailing(5, title="Campagne", subject="Offre")
        assert result["sujet"] == "Offre"
        calls = client.request.await_args_list
        assert calls[0].args == ("GET", "mailings/5")
        assert calls[1].args == ("PUT", "mailings/5")
        assert calls[1].kwargs == {"data": {"title": "Campagne", "sujet": "Offre"}}

    @pytest.mark.asyncio
    async def test_update_mailing_refuses_already_sent_campaign(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 5, "status": 3})
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.update_mailing(5, title="x")
        assert exc_info.value.status_code == 409
        assert client.request.await_count == 1  # only the GET, never the PUT
        assert client.request.await_args_list[0].args == ("GET", "mailings/5")

    @pytest.mark.asyncio
    async def test_update_mailing_rejects_invalid_inputs(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError):
            await client.update_mailing(0, title="x")  # invalid id
        with pytest.raises(DolibarrValidationError):
            await client.update_mailing(5)  # nothing to update
        client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_mailing_deletes_campaign_without_sending_trace(self):
        client = _client()

        async def fake(method, endpoint, params=None, data=None):
            if (method, endpoint) == ("GET", "mailings/5"):
                return {"id": 5, "status": 1}
            if (method, endpoint) == ("GET", "mailings/5/targets"):
                return [{"statut": 0}, {"statut": -1}]
            if (method, endpoint) == ("DELETE", "mailings/5"):
                return {"success": {"code": 200, "message": "Mass mailing with id=5 deleted"}}
            raise AssertionError(f"unexpected call: {method} {endpoint}")

        client.request = AsyncMock(side_effect=fake)
        result = await client.delete_mailing(5)
        assert result["success"]["code"] == 200

    @pytest.mark.asyncio
    async def test_delete_mailing_refuses_already_sent_campaign(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 5, "status": 2})
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.delete_mailing(5)
        assert exc_info.value.status_code == 409
        assert client.request.await_count == 1  # only the GET, never the DELETE
        assert client.request.await_args_list[0].args == ("GET", "mailings/5")

    @pytest.mark.asyncio
    async def test_delete_mailing_refuses_when_a_target_was_sent(self):
        client = _client()

        async def fake(method, endpoint, params=None, data=None):
            if (method, endpoint) == ("GET", "mailings/5"):
                return {"id": 5, "status": 0}  # draft again, but a target was sent
            if (method, endpoint) == ("GET", "mailings/5/targets"):
                return [{"statut": 0}, {"statut": 2}]
            raise AssertionError(f"unexpected call: {method} {endpoint}")

        client.request = AsyncMock(side_effect=fake)
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.delete_mailing(5)
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_delete_mailing_scans_all_target_pages(self):
        client = _client()
        seen_pages = []

        async def fake(method, endpoint, params=None, data=None):
            if (method, endpoint) == ("GET", "mailings/5"):
                return {"id": 5, "status": 0}
            if (method, endpoint) == ("GET", "mailings/5/targets"):
                page = params.get("page", 0)
                seen_pages.append(page)
                if page == 0:
                    return [{"statut": 0}] * 100  # full page: a second page must be fetched
                return [{"statut": 1}]  # sent trace on the second page
            raise AssertionError(f"unexpected call: {method} {endpoint}")

        client.request = AsyncMock(side_effect=fake)
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.delete_mailing(5)
        assert exc_info.value.status_code == 409
        assert seen_pages == [0, 1]


class TestEmailingToolCatalogue:
    """The 13 tools are registered with the documented schema and compliance notes."""

    def test_tools_registered_with_expected_schemas(self):
        tools = {tool.name: tool for tool in server_mod._all_tools()}
        expected = {
            "get_email_templates": ({"limit", "page", "type_template", "active"}, set()),
            "get_email_template": ({"template_id", "label"}, set()),
            "create_email_template": ({"label", "topic", "type_template"}, {"label", "topic", "type_template"}),
            "update_email_template": (
                {
                    "template_id",
                    "label",
                    "topic",
                    "type_template",
                    "content",
                    "lang",
                    "active",
                    "private",
                    "joinfiles",
                    "position",
                    "enabled",
                    "module",
                },
                {"template_id"},
            ),
            "delete_email_template": ({"template_id"}, {"template_id"}),
            "get_mailings": ({"limit", "page"}, set()),
            "get_mailing": ({"mailing_id"}, {"mailing_id"}),
            "get_mailing_targets": ({"mailing_id", "limit", "page"}, {"mailing_id"}),
            "create_mailing": ({"title", "subject", "body", "email_from"}, {"title", "subject", "body", "email_from"}),
            "add_mailing_target": ({"mailing_id", "email", "lastname", "firstname", "other"}, {"mailing_id", "email"}),
            "update_mailing": ({"mailing_id", "title", "subject", "body", "email_from"}, {"mailing_id"}),
            "delete_mailing": ({"mailing_id"}, {"mailing_id"}),
            "get_emailing_substitution_fields": ({"context"}, set()),
        }
        for name, (properties, required) in expected.items():
            assert name in tools, name
            schema = tools[name].inputSchema
            assert properties <= set(schema["properties"]), name
            assert set(schema.get("required", [])) == required, name
            assert schema["additionalProperties"] is False, name

    def test_write_tool_descriptions_carry_the_gdpr_cnil_compliance_note(self):
        tools = {tool.name: tool for tool in server_mod._all_tools()}
        for name in (
            "create_email_template",
            "update_email_template",
            "create_mailing",
            "update_mailing",
            "add_mailing_target",
        ):
            description = tools[name].description
            for marker in ("GDPR", "2016/679", "L. 34-5", "CNIL", "legifrance.gouv.fr", "cnil.fr"):
                assert marker in description, f"{name} must cite {marker}"

    def test_delete_tools_document_the_sent_trace_protection(self):
        tools = {tool.name: tool for tool in server_mod._all_tools()}
        for name in ("delete_email_template", "delete_mailing"):
            description = tools[name].description
            assert "2016/679" in description, name
            assert "traces" in description, name
        assert "status 2 or 3" in tools["delete_mailing"].description
        assert "never deleted" in tools["delete_mailing"].description
        assert "already sent" in tools["update_mailing"].description

    def test_emailing_tools_flagged_as_write_or_read_correctly(self):
        write_tools = {
            "create_email_template",
            "update_email_template",
            "delete_email_template",
            "create_mailing",
            "add_mailing_target",
            "update_mailing",
            "delete_mailing",
        }
        read_tools = {
            "get_email_templates",
            "get_email_template",
            "get_mailings",
            "get_mailing",
            "get_mailing_targets",
            "get_emailing_substitution_fields",
        }
        for name in write_tools:
            assert server_mod.is_write_tool(name), name
        for name in read_tools:
            assert not server_mod.is_write_tool(name), name

    def test_write_tools_hidden_in_read_only_mode(self):
        config = Config(dolibarr_url="https://erp.example.com", dolibarr_api_key="k", mcp_read_only=True)
        for name in (
            "create_mailing",
            "add_mailing_target",
            "create_email_template",
            "update_email_template",
            "delete_email_template",
            "update_mailing",
            "delete_mailing",
        ):
            assert not server_mod.is_tool_allowed(name, config), name
        assert server_mod.is_tool_allowed("get_mailings", config)
        assert server_mod.is_tool_allowed("get_email_templates", config)
        assert server_mod.is_tool_allowed("get_emailing_substitution_fields", config)


class TestEmailingGating:
    """tools/list hides the emailing tools when the endpoints are absent (Dolibarr < 23)."""

    @pytest.mark.asyncio
    async def test_emailing_tools_listed_when_endpoints_available(self):
        client = _mock_client()
        client.request.return_value = []
        with patch.object(server_mod, "DolibarrClient", return_value=client):
            names = await _listed_names()
        assert server_mod.EMAIL_TEMPLATE_TOOLS <= names
        assert server_mod.MAILING_TOOLS <= names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 501])
    async def test_email_template_tools_hidden_when_endpoint_absent(self, status):
        client = _mock_client()

        def side_effect(method, endpoint, params=None, **kwargs):
            if endpoint == "emailtemplates":
                raise DolibarrAPIError("not found", status_code=status)
            return []

        client.request.side_effect = side_effect
        with patch.object(server_mod, "DolibarrClient", return_value=client):
            names = await _listed_names()
        assert not server_mod.EMAIL_TEMPLATE_TOOLS & names
        assert server_mod.MAILING_TOOLS <= names  # the other endpoint stays listed

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 501])
    async def test_mailing_tools_hidden_when_endpoint_absent(self, status):
        client = _mock_client()

        def side_effect(method, endpoint, params=None, **kwargs):
            if endpoint == "mailings":
                raise DolibarrAPIError("not found", status_code=status)
            return []

        client.request.side_effect = side_effect
        with patch.object(server_mod, "DolibarrClient", return_value=client):
            names = await _listed_names()
        assert not server_mod.MAILING_TOOLS & names
        assert server_mod.EMAIL_TEMPLATE_TOOLS <= names

    @pytest.mark.asyncio
    async def test_unrelated_tools_stay_listed(self):
        client = _mock_client()

        def side_effect(method, endpoint, params=None, **kwargs):
            if endpoint in ("emailtemplates", "mailings"):
                raise DolibarrAPIError("not found", status_code=404)
            return []

        client.request.side_effect = side_effect
        with patch.object(server_mod, "DolibarrClient", return_value=client):
            names = await _listed_names()
        assert "get_customers" in names


class TestEmailingSubstitutionCatalogue:
    """get_emailing_substitution_fields exposes a static, source-verified tag catalogue."""

    def _tokens(self, context):
        return {
            field["tag"] for group in server_mod._EMAILING_SUBSTITUTION_CATALOG[context]["groups"] for field in group["fields"]
        }

    def test_mailing_catalogue_lists_the_recipient_tags_with_their_source(self):
        tokens = self._tokens("mailing")
        for token in (
            "__EMAIL__",
            "__LASTNAME__",
            "__FIRSTNAME__",
            "__MAILTOEMAIL__",
            "__OTHER1__",
            "__OTHER5__",
            "__UNSUBSCRIBE__",
            "__CHECK_READ__",
        ):
            assert token in tokens, token
        recipient = [g for g in server_mod._EMAILING_SUBSTITUTION_CATALOG["mailing"]["groups"] if g["group"] == "recipient"][0]
        sources = {field["tag"]: field.get("value_source") for field in recipient["fields"]}
        assert sources["__EMAIL__"] == "add_mailing_target email"
        assert sources["__OTHER3__"] == "add_mailing_target other"

    def test_email_template_catalogue_lists_the_common_and_object_tags(self):
        tokens = self._tokens("email_template")
        for token in (
            "__USER_LOGIN__",
            "__USER_SIGNATURE__",
            "__MYCOMPANY_NAME__",
            "__REF__",
            "__THIRDPARTY_NAME__",
            "__EXTRAFIELD_XXX__",
        ):
            assert token in tokens, token

    @pytest.mark.asyncio
    async def test_dispatch_returns_the_whole_catalogue_without_context(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool("get_emailing_substitution_fields", {})
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        payload = json.loads(text)
        assert set(payload) == {"mailing", "email_template"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("context", ["mailing", "email_template"])
    async def test_dispatch_returns_one_context(self, monkeypatch, context):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool("get_emailing_substitution_fields", {"context": context})
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        payload = json.loads(text)
        assert set(payload) == {"summary", "groups"}
        assert payload["summary"] == server_mod._EMAILING_SUBSTITUTION_CATALOG[context]["summary"]

    @pytest.mark.asyncio
    async def test_dispatch_rejects_an_unknown_context(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool("get_emailing_substitution_fields", {"context": "sms"})
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        payload = json.loads(text)
        assert payload["error"] == "Invalid context"
        assert payload["status"] == 400


class TestEmailingDispatch:
    """Every emailing tool has a dispatch branch and forwards the right arguments."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name,arguments,method,kwargs",
        [
            (
                "get_email_templates",
                {"type_template": "facture_send"},
                "get_email_templates",
                {"limit": 100, "page": 1, "type_template": "facture_send", "active": None},
            ),
            ("get_email_template", {"template_id": 8}, "get_email_template", {"template_id": 8, "label": None}),
            ("create_email_template", {"label": "L", "topic": "T", "type_template": "thirdparty"}, "create_email_template", {}),
            ("get_mailings", {"limit": 5}, "get_mailings", {"limit": 5, "page": 1}),
            ("get_mailing", {"mailing_id": 4}, "get_mailing", {}),
            ("get_mailing_targets", {"mailing_id": 4}, "get_mailing_targets", {}),
            (
                "create_mailing",
                {"title": "A", "subject": "B", "body": "C", "email_from": "x@y.fr"},
                "create_mailing",
                {},
            ),
            (
                "add_mailing_target",
                {"mailing_id": 4, "email": "contact@societe-exemple.fr"},
                "add_mailing_target",
                {},
            ),
            ("update_email_template", {"template_id": 7, "label": "L"}, "update_email_template", {}),
            ("delete_email_template", {"template_id": 7}, "delete_email_template", {}),
            ("update_mailing", {"mailing_id": 4, "title": "A"}, "update_mailing", {}),
            ("delete_mailing", {"mailing_id": 4}, "delete_mailing", {}),
        ],
    )
    async def test_dispatch_calls_the_client_method(self, monkeypatch, name, arguments, method, kwargs):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        # every method returns {} so the JSON serialization in the success path works
        for client_method in (
            "get_email_templates",
            "get_email_template",
            "create_email_template",
            "get_mailings",
            "get_mailing",
            "get_mailing_targets",
            "create_mailing",
            "add_mailing_target",
            "update_email_template",
            "delete_email_template",
            "update_mailing",
            "delete_mailing",
        ):
            getattr(instance, client_method).return_value = {}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(name, arguments)
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        assert "Unknown tool" not in text
        getattr(instance, method).assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_mailing_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        arguments = {"title": "Campagne", "subject": "Offre", "body": "<p> Corps</p>", "email_from": "contact@mycompany.example"}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("create_mailing", arguments)
        instance.create_mailing.assert_awaited_once_with(**arguments)

    @pytest.mark.asyncio
    async def test_add_mailing_target_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        arguments = {"mailing_id": 4, "email": "contact@societe-exemple.fr", "lastname": "Societe du Centre"}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("add_mailing_target", arguments)
        instance.add_mailing_target.assert_awaited_once_with(**arguments)
