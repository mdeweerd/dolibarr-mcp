"""Unit tests for the extrafield tools (FR-17: definitions + values on objects).

Verified API contract (Dolibarr source, htdocs/api/class/api_setup.class.php, base
route "setup" — all endpoints present in the CI-pinned 21.0.0 and 24.0.4, all
ADMIN-only upstream; the GET list also allows the logins listed in the
API_LOGINS_ALLOWED_FOR_GET_EXTRAFIELDS constant):

- ``GET /setup/extrafields?elementtype=&sqlfilters=`` returns a NESTED map
  ``{elementtype: {attrname: {...}}}`` (``[]`` when empty); the tools flatten it
  client-side into records carrying ``elementtype`` + ``name`` + the definition
  fields. ``sqlfilters`` is a raw passthrough (same trust level as
  ``extra_sqlfilters`` elsewhere).
- ``GET/POST/PUT/DELETE /setup/extrafields/{elementtype}/{attrname}`` manage one
  definition. POST requires ``label`` (400 if absent), 409 on duplicate, and returns
  a raw int id. PUT requires ``label`` and reads ~16 keys directly, so a partial body
  NULLs the unmentioned fields — ``update_extrafield`` therefore GETs the current
  definition first, merges the provided fields over it (GET key ``langs`` maps to PUT
  key ``langfile``) and PUTs the full merged record.
- Upstream maps the elementtype aliases ``thirdparty``→``societe`` and
  ``contact``→``socpeople`` ONLY on the GET endpoints; every definition tool
  normalizes them client-side.
- Values on objects: object GET responses carry ``array_options`` with
  ``options_``-prefixed keys; ``PUT {route}/{id}`` accepts a partial
  ``{"array_options": {...}}`` body, safe since the PR #29237 fix (backported to
  18.0.7/20.0.4 — destructive before that, hence the supported Dolibarr >= 21).
  ``set_object_extrafields`` refuses ``intervention`` (upstream PUT exists only since
  Dolibarr 22.0.0) and validates every values key against ``^[a-zA-Z0-9_]+$``.
- Write gating is automatic via the name prefixes (``create_``/``update_``/
  ``delete_``/``set_``): the 4 write tools are hidden/refused under
  ``MCP_READ_ONLY=true``, the 3 read tools stay available. No version-based endpoint
  gating (all endpoints exist in Dolibarr 21).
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

DEFINITION_TOOLS = (
    "get_extrafields",
    "get_extrafield",
    "create_extrafield",
    "update_extrafield",
    "delete_extrafield",
)
WRITE_TOOLS = ("create_extrafield", "update_extrafield", "delete_extrafield", "set_object_extrafields")
READ_TOOLS = ("get_extrafields", "get_extrafield", "get_object_extrafields")
ALL_TOOLS = DEFINITION_TOOLS + ("get_object_extrafields", "set_object_extrafields")

OBJECT_TYPE_ROUTES = {
    "thirdparty": "thirdparties",
    "contact": "contacts",
    "product": "products",
    "project": "projects",
    "invoice": "invoices",
    "order": "orders",
    "proposal": "proposals",
    "member": "members",
    "ticket": "tickets",
    "supplier_invoice": "supplierinvoices",
    "supplier_order": "supplierorders",
    "contract": "contracts",
    "shipment": "shipments",
    "intervention": "interventions",
}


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


class TestExtrafieldDefinitionsClient:
    """Client methods for the 5 definition tools: request shapes, flattening, aliases."""

    @pytest.mark.asyncio
    async def test_get_extrafields_flattens_the_nested_map(self):
        client = _client()
        nested = {
            "societe": {
                "bucket": {"id": 1, "type": "varchar", "label": "Bucket", "size": 255, "langs": "mymodule@mymodule"},
            },
            "product": {
                "origin": {"id": 2, "type": "select", "label": "Origin"},
            },
        }
        client.request = AsyncMock(return_value=nested)
        result = await client.get_extrafields()
        client.request.assert_awaited_once_with("GET", "setup/extrafields", params={})
        assert result == [
            {
                "id": 1,
                "type": "varchar",
                "label": "Bucket",
                "size": 255,
                "langs": "mymodule@mymodule",
                "elementtype": "societe",
                "name": "bucket",
            },
            {"id": 2, "type": "select", "label": "Origin", "elementtype": "product", "name": "origin"},
        ]

    @pytest.mark.asyncio
    async def test_get_extrafields_empty_upstream_list_yields_empty_list(self):
        client = _client()
        client.request = AsyncMock(return_value=[])
        assert await client.get_extrafields() == []

    @pytest.mark.asyncio
    async def test_get_extrafields_normalizes_alias_and_passes_sqlfilters_raw(self):
        client = _client()
        client.request = AsyncMock(return_value=[])
        # the apostrophe proves the sqlfilters string is NOT escaped (raw passthrough)
        await client.get_extrafields(elementtype="thirdparty", sqlfilters="(t.label:like:'%a%b')")
        client.request.assert_awaited_once_with(
            "GET", "setup/extrafields", params={"elementtype": "societe", "sqlfilters": "(t.label:like:'%a%b')"}
        )

    @pytest.mark.asyncio
    async def test_get_extrafield_flattens_the_single_record_map(self):
        client = _client()
        client.request = AsyncMock(return_value={"socpeople": {"bucket": {"id": 3, "label": "Bucket", "type": "varchar"}}})
        result = await client.get_extrafield("contact", "bucket")
        client.request.assert_awaited_once_with("GET", "setup/extrafields/socpeople/bucket")
        assert result == {"id": 3, "label": "Bucket", "type": "varchar", "elementtype": "socpeople", "name": "bucket"}

    @pytest.mark.asyncio
    async def test_get_extrafield_quotes_the_path_segments(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        await client.get_extrafield("societe", "my field/x")
        client.request.assert_awaited_once_with("GET", "setup/extrafields/societe/my%20field%2Fx")

    @pytest.mark.asyncio
    async def test_get_extrafield_404_propagates(self):
        client = _client()
        client.request = AsyncMock(
            side_effect=DolibarrAPIError("Extrafield not found from attrname and elementtype", status_code=404)
        )
        with pytest.raises(DolibarrAPIError) as exc_info:
            await client.get_extrafield("societe", "nope")
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_create_extrafield_payload_and_returned_id(self):
        client = _client()
        client.request = AsyncMock(return_value=42)  # upstream returns a raw int id
        result = await client.create_extrafield(
            "product",
            "origin",
            data={"label": "Origin", "type": "sellist", "size": 255, "param": "c_origin:rowid:label"},
        )
        client.request.assert_awaited_once_with(
            "POST",
            "setup/extrafields/product/origin",
            data={"label": "Origin", "type": "sellist", "size": 255, "param": "c_origin:rowid:label"},
        )
        assert result == {"id": 42}

    @pytest.mark.asyncio
    async def test_create_extrafield_normalizes_the_alias(self):
        client = _client()
        client.request = AsyncMock(return_value=1)
        await client.create_extrafield("thirdparty", "bucket", data={"label": "B", "type": "varchar"})
        client.request.assert_awaited_once_with(
            "POST", "setup/extrafields/societe/bucket", data={"label": "B", "type": "varchar"}
        )

    @pytest.mark.asyncio
    async def test_create_extrafield_requires_label_and_type(self):
        client = _client()
        client.request = AsyncMock(return_value=1)  # must not be reached
        with pytest.raises(DolibarrValidationError):
            await client.create_extrafield("product", "origin", data={"type": "varchar"})
        with pytest.raises(DolibarrValidationError):
            await client.create_extrafield("product", "origin", data={"label": "L"})
        client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_extrafield_merges_over_the_current_definition(self):
        client = _client()
        current = {
            "societe": {
                "bucket": {
                    "id": 7,
                    "type": "varchar",
                    "label": "Old label",
                    "size": 255,
                    "pos": 10,
                    "unique": 0,
                    "required": 1,
                    "default": None,
                    "param": None,
                    "alwayseditable": 0,
                    "perms": None,
                    "list": 1,
                    "help": "old help",
                    "computed": None,
                    "langs": "mymodule@mymodule",
                    "totalizable": 0,
                    "printable": 1,
                }
            }
        }
        calls = []

        async def fake(method, endpoint, params=None, data=None):
            calls.append((method, endpoint, data))
            if method == "GET":
                return current
            return 7

        client.request = AsyncMock(side_effect=fake)
        result = await client.update_extrafield("thirdparty", "bucket", data={"label": "New label", "help": "new help"})
        assert result == {"id": 7}
        assert calls[0][0] == "GET"  # current definition fetched first
        assert calls[0][1] == "setup/extrafields/societe/bucket"
        put = [c for c in calls if c[0] == "PUT"]
        assert len(put) == 1
        _, endpoint, body = put[0]
        assert endpoint == "setup/extrafields/societe/bucket"
        # user-supplied fields win
        assert body["label"] == "New label"
        assert body["help"] == "new help"
        # unmentioned fields are merged from the current record (full record PUT)
        assert body["type"] == "varchar"
        assert body["size"] == 255
        assert body["pos"] == 10
        assert body["required"] == 1
        assert body["list"] == 1
        assert body["printable"] == 1
        assert body["unique"] == 0  # 0 but not None: kept
        assert body["langfile"] == "mymodule@mymodule"  # GET key langs → PUT key langfile
        # None/absent values are skipped, and non-PUT keys never leak into the body
        for absent in ("default", "param", "perms", "computed", "langs", "id", "elementtype", "name"):
            assert absent not in body, absent

    @pytest.mark.asyncio
    async def test_update_extrafield_404_on_the_get_propagates(self):
        client = _client()
        client.request = AsyncMock(side_effect=DolibarrAPIError("Extrafield not found", status_code=404))
        with pytest.raises(DolibarrAPIError) as exc_info:
            await client.update_extrafield("societe", "nope", data={"label": "x"})
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_extrafield_path_and_alias(self):
        client = _client()
        client.request = AsyncMock(return_value={"success": {"code": 200}})
        result = await client.delete_extrafield("contact", "bucket")
        client.request.assert_awaited_once_with("DELETE", "setup/extrafields/socpeople/bucket")
        assert result == {"success": {"code": 200}}

    @pytest.mark.asyncio
    async def test_delete_extrafield_404_propagates(self):
        client = _client()
        client.request = AsyncMock(side_effect=DolibarrAPIError("Extrafield not found", status_code=404))
        with pytest.raises(DolibarrAPIError) as exc_info:
            await client.delete_extrafield("societe", "nope")
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("alias,canonical", [("thirdparty", "societe"), ("contact", "socpeople")])
    async def test_passthrough_elementtype_is_unchanged(self, alias, canonical):
        client = _client()
        client.request = AsyncMock(return_value={})
        await client.get_extrafield("product", "origin")
        client.request.assert_awaited_once_with("GET", "setup/extrafields/product/origin")
        await client.get_extrafield(alias, "origin")
        client.request.assert_awaited_with("GET", f"setup/extrafields/{canonical}/origin")


class TestObjectExtrafieldsClient:
    """Client methods for the values tools: routes, prefixing, validation, refusals."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("object_type,route", sorted(OBJECT_TYPE_ROUTES.items()))
    async def test_object_type_route_mapping(self, object_type, route):
        client = _client()
        client.request = AsyncMock(return_value={"id": 1, "array_options": {}})
        assert await client.get_object_extrafields(object_type, 1) == {}
        client.request.assert_awaited_once_with("GET", f"{route}/1")

    @pytest.mark.asyncio
    async def test_get_object_extrafields_strips_one_options_prefix(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 5, "array_options": {"options_bucket": "B1", "options_origin": None}})
        result = await client.get_object_extrafields("thirdparty", 5)
        client.request.assert_awaited_once_with("GET", "thirdparties/5")
        assert result == {"bucket": "B1", "origin": None}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            {"id": 5},  # missing array_options
            {"id": 5, "array_options": None},
            {"id": 5, "array_options": {}},
        ],
    )
    async def test_get_object_extrafields_empty_array_options_yields_empty_map(self, response):
        client = _client()
        client.request = AsyncMock(return_value=response)
        assert await client.get_object_extrafields("product", 5) == {}

    @pytest.mark.asyncio
    async def test_get_object_extrafields_invalid_object_type_is_refused(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.get_object_extrafields("bogus", 5)
        assert exc_info.value.status_code == 400
        client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_set_object_extrafields_prefixes_keys_and_rereads(self):
        client = _client()
        calls = []

        async def fake(method, endpoint, params=None, data=None):
            calls.append((method, endpoint, data))
            if method == "PUT":
                return {"id": 5}
            return {"id": 5, "array_options": {"options_bucket": "B2", "options_origin": "FR"}}

        client.request = AsyncMock(side_effect=fake)
        result = await client.set_object_extrafields("thirdparty", 5, {"bucket": "B2", "options_origin": "FR"})
        assert calls[0] == (
            "PUT",
            "thirdparties/5",
            {"array_options": {"options_bucket": "B2", "options_origin": "FR"}},
        )
        assert calls[1][:2] == ("GET", "thirdparties/5")  # post-PUT re-read
        assert result == {"bucket": "B2", "origin": "FR"}

    @pytest.mark.asyncio
    async def test_set_object_extrafields_refuses_invalid_keys(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        for bad_key in ("bad key", "bad'; DROP", "clé", "a-b"):
            with pytest.raises(DolibarrValidationError) as exc_info:
                await client.set_object_extrafields("thirdparty", 5, {bad_key: 1})
            assert exc_info.value.status_code == 400
        client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_set_object_extrafields_refuses_intervention(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.set_object_extrafields("intervention", 5, {"bucket": "B"})
        assert exc_info.value.status_code == 400
        assert "22.0.0" in exc_info.value.message
        client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_object_extrafields_still_allows_intervention(self):
        client = _client()
        client.request = AsyncMock(return_value={"id": 5, "array_options": {"options_bucket": "B"}})
        assert await client.get_object_extrafields("intervention", 5) == {"bucket": "B"}
        client.request.assert_awaited_once_with("GET", "interventions/5")

    @pytest.mark.asyncio
    async def test_set_object_extrafields_invalid_object_type_is_refused(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError) as exc_info:
            await client.set_object_extrafields("bogus", 5, {"bucket": "B"})
        assert exc_info.value.status_code == 400
        client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_set_object_extrafields_requires_a_positive_int_id(self):
        client = _client()
        client.request = AsyncMock(return_value={})
        with pytest.raises(DolibarrValidationError):
            await client.set_object_extrafields("thirdparty", 0, {"bucket": "B"})
        client.request.assert_not_awaited()


class TestExtrafieldToolCatalogue:
    """The 7 tools are registered with the documented schema and descriptions."""

    def test_tools_registered_with_expected_schemas(self):
        tools = {tool.name: tool for tool in server_mod._all_tools()}
        definition_properties = {
            "elementtype",
            "attrname",
            "label",
            "type",
            "size",
            "pos",
            "unique",
            "required",
            "default",
            "param",
            "alwayseditable",
            "perms",
            "list",
            "help",
            "computed",
            "totalizable",
            "printable",
            "langfile",
        }
        expected = {
            "get_extrafields": ({"elementtype", "sqlfilters"}, set()),
            "get_extrafield": ({"elementtype", "attrname"}, {"elementtype", "attrname"}),
            "create_extrafield": (definition_properties, {"elementtype", "attrname", "label", "type"}),
            "update_extrafield": (definition_properties, {"elementtype", "attrname"}),
            "delete_extrafield": ({"elementtype", "attrname"}, {"elementtype", "attrname"}),
            "get_object_extrafields": ({"object_type", "object_id"}, {"object_type", "object_id"}),
            "set_object_extrafields": ({"object_type", "object_id", "values"}, {"object_type", "object_id", "values"}),
        }
        for name, (properties, required) in expected.items():
            assert name in tools, name
            schema = tools[name].inputSchema
            assert properties <= set(schema["properties"]), name
            assert set(schema.get("required", [])) == required, name
            assert schema["additionalProperties"] is False, name

    def test_object_type_properties_use_the_14_value_enum(self):
        tools = {tool.name: tool for tool in server_mod._all_tools()}
        for name in ("get_object_extrafields", "set_object_extrafields"):
            enum = tools[name].inputSchema["properties"]["object_type"]["enum"]
            assert enum == server_mod.EXTRAFIELD_OBJECT_TYPES
            assert len(enum) == 14
            assert set(enum) == set(OBJECT_TYPE_ROUTES)

    def test_definition_tool_descriptions_state_the_endpoint_and_admin_requirement(self):
        tools = {tool.name: tool for tool in server_mod._all_tools()}
        for name in DEFINITION_TOOLS:
            description = tools[name].description
            assert "/setup/extrafields" in description, name
            assert "ADMIN-ONLY" in description, name

    def test_values_tool_descriptions_carry_the_partial_put_safety_note(self):
        tools = {tool.name: tool for tool in server_mod._all_tools()}
        for name in ("get_object_extrafields", "set_object_extrafields"):
            assert "20.0.4" in tools[name].description, name
        assert "22.0.0" in tools["set_object_extrafields"].description
        assert "intervention" in tools["set_object_extrafields"].description

    def test_extrafield_tools_flagged_as_write_or_read_correctly(self):
        for name in WRITE_TOOLS:
            assert server_mod.is_write_tool(name), name
        for name in READ_TOOLS:
            assert not server_mod.is_write_tool(name), name

    def test_write_tools_hidden_in_read_only_mode(self):
        config = Config(dolibarr_url="https://erp.example.com", dolibarr_api_key="k", mcp_read_only=True)
        for name in WRITE_TOOLS:
            assert not server_mod.is_tool_allowed(name, config), name
        for name in READ_TOOLS:
            assert server_mod.is_tool_allowed(name, config), name


class TestExtrafieldReadOnlyGating:
    """Under MCP_READ_ONLY=true the 4 write tools are hidden/refused, the 3 read tools stay."""

    @pytest.mark.asyncio
    async def test_all_seven_tools_listed_by_default(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        client = _mock_client()
        client.request.return_value = []
        with patch.object(server_mod, "DolibarrClient", return_value=client):
            names = await _listed_names()
        assert set(ALL_TOOLS) <= names

    @pytest.mark.asyncio
    async def test_write_tools_hidden_and_read_tools_listed_in_read_only_mode(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        monkeypatch.setenv("MCP_READ_ONLY", "true")
        client = _mock_client()
        client.request.return_value = []
        with patch.object(server_mod, "DolibarrClient", return_value=client):
            names = await _listed_names()
        assert not set(WRITE_TOOLS) & names
        assert set(READ_TOOLS) <= names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", WRITE_TOOLS)
    async def test_write_tool_call_refused_in_read_only_mode(self, monkeypatch, name):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        monkeypatch.setenv("MCP_READ_ONLY", "true")
        result = await server_mod.handle_call_tool(name, {})
        assert result.isError is True
        payload = json.loads(result.content[0].text)
        assert payload["status"] == 403


class TestExtrafieldDispatch:
    """Every extrafield tool has a dispatch branch and forwards the right arguments."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name,arguments,method,expected_call",
        [
            (
                "get_extrafields",
                {"elementtype": "thirdparty", "sqlfilters": "(t.label:like:'%a%')"},
                "get_extrafields",
                {"elementtype": "thirdparty", "sqlfilters": "(t.label:like:'%a%')"},
            ),
            ("get_extrafields", {}, "get_extrafields", {"elementtype": None, "sqlfilters": None}),
            (
                "get_extrafield",
                {"elementtype": "societe", "attrname": "bucket"},
                "get_extrafield",
                ("societe", "bucket"),
            ),
            (
                "create_extrafield",
                {"elementtype": "product", "attrname": "origin", "label": "L", "type": "varchar"},
                "create_extrafield",
                ("product", "origin"),
            ),
            (
                "update_extrafield",
                {"elementtype": "societe", "attrname": "bucket", "label": "New"},
                "update_extrafield",
                ("societe", "bucket"),
            ),
            (
                "delete_extrafield",
                {"elementtype": "contact", "attrname": "bucket"},
                "delete_extrafield",
                ("contact", "bucket"),
            ),
            (
                "get_object_extrafields",
                {"object_type": "thirdparty", "object_id": 5},
                "get_object_extrafields",
                ("thirdparty", 5),
            ),
            (
                "set_object_extrafields",
                {"object_type": "thirdparty", "object_id": 5, "values": {"bucket": "B"}},
                "set_object_extrafields",
                ("thirdparty", 5, {"bucket": "B"}),
            ),
        ],
    )
    async def test_dispatch_calls_the_client_method(self, monkeypatch, name, arguments, method, expected_call):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        for client_method in ALL_TOOLS:
            getattr(instance, client_method).return_value = {}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool(name, dict(arguments))
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        assert "Unknown tool" not in text
        getattr(instance, method).assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_extrafield_dispatches_path_params_and_payload(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.create_extrafield.return_value = {"id": 1}
        arguments = {"elementtype": "product", "attrname": "origin", "label": "L", "type": "varchar", "pos": 3}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("create_extrafield", arguments)
        instance.create_extrafield.assert_awaited_once_with("product", "origin", data={"label": "L", "type": "varchar", "pos": 3})

    @pytest.mark.asyncio
    async def test_update_extrafield_dispatches_path_params_and_payload(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.update_extrafield.return_value = {"id": 1}
        arguments = {"elementtype": "societe", "attrname": "bucket", "label": "New", "help": "H"}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            await server_mod.handle_call_tool("update_extrafield", arguments)
        instance.update_extrafield.assert_awaited_once_with("societe", "bucket", data={"label": "New", "help": "H"})

    @pytest.mark.asyncio
    async def test_set_object_extrafields_dispatches_exact_arguments(self, monkeypatch):
        monkeypatch.setenv("DOLIBARR_URL", "https://erp.example.com")
        monkeypatch.setenv("DOLIBARR_API_KEY", "k")
        instance = _mock_client()
        instance.set_object_extrafields.return_value = {"bucket": "B"}
        arguments = {"object_type": "invoice", "object_id": 12, "values": {"bucket": "B", "options_x": 1}}
        with patch.object(server_mod, "DolibarrClient", return_value=instance):
            result = await server_mod.handle_call_tool("set_object_extrafields", arguments)
        instance.set_object_extrafields.assert_awaited_once_with("invoice", 12, {"bucket": "B", "options_x": 1})
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        assert json.loads(text) == {"bucket": "B"}
