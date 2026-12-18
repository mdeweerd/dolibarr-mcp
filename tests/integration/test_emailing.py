"""Integration tests for the emailing tools (email templates & mass mailings).

Verified API contract (Dolibarr 24.0.4 source, ``htdocs/api/class/api_emailtemplates.class.php``
and ``htdocs/comm/mailing/class/api_mailings.class.php``):

- Both endpoints exist only Dolibarr >= 23: the CI workflow pins
  DOLIBARR_TEST_REF=21.0.0, where ``GET /emailtemplates`` and ``GET /mailings``
  answer HTTP 404/501 — the autouse fixture then skips.
- ``POST /emailtemplates`` requires label, topic, type_template.
- ``POST /mailings`` requires title, sujet, body AND email_from
  (Mailing::create() answers 'ErrorFieldRequired MailFrom' without a sender).
- ``POST /mailings/{id}/createTarget`` requires fk_mailing + email in the payload.
- ``PUT /emailtemplates/{id}`` merges the given fields (id/datec refused);
  ``DELETE /emailtemplates/{id}`` deletes the template.
- ``PUT /mailings/{id}`` merges the given fields; ``DELETE /mailings/{id}``
  deletes the campaign AND its targets, so the tool refuses any campaign with a
  sending trace (status 2/3 or any target status 1/2/3).
- No REST endpoint sends a mailing: it stays a draft, sent from the Dolibarr UI.

Safety: every fixture is uniquely named and cleaned up, and the recipient used
here is a reserved example domain that can never receive mail — this test never
triggers a real send (sending is not exposed via the API anyway).

Compliance note: the emailing tool descriptions carry the GDPR/CNIL reminder
(GDPR (EU) 2016/679 art. 6(1)(f)/13/21(2); French CPCE art. L. 34-5); these tests
only exercise the API plumbing, not a marketing campaign.

Marked ``integration``: needs ``DOLIBARR_URL`` and ``DOLIBARR_API_KEY``
pointing at a reachable instance.
"""

import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Tuple

import pytest
import pytest_asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import InitializeResult, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from dolibarr_mcp import Config, DolibarrClient  # noqa: E402
from dolibarr_mcp.dolibarr_client import DolibarrAPIError  # noqa: E402

pytestmark = pytest.mark.integration

# Reserved domain (RFC 2606): guaranteed undeliverable, so no real email can ever be involved.
CONTROL_ADDRESS = "contact@integration-test.example"


async def _skip_if_no_emailing(config: Config) -> None:
    """Skip when the instance lacks the /emailtemplates or /mailings API.

    Dolibarr < 23 ships neither API class, so the probes answer 404/501. On
    instances that ship both, this returns normally and the tests stay active.
    """
    async with DolibarrClient(config) as client:
        for endpoint in ("emailtemplates", "mailings"):
            try:
                await client.request("GET", endpoint, params={"limit": 1})
            except DolibarrAPIError as exc:
                if exc.status_code in (404, 501):
                    pytest.skip(
                        f"/{endpoint} not available on this Dolibarr instance "
                        f"(HTTP {exc.status_code}: {exc.message}); both require Dolibarr >= 23"
                    )
                raise


@pytest_asyncio.fixture(autouse=True)
async def _require_emailing_endpoints():
    await _skip_if_no_emailing(_config())


def _config() -> Config:
    """Build the config from the environment, skipping when incomplete."""
    try:
        config = Config.from_env()
        config.validate_config()
    except ValueError:
        pytest.skip("No valid Dolibarr configuration available")
    return config


@asynccontextmanager
async def mcp_session() -> AsyncGenerator[Tuple[ClientSession, InitializeResult], None]:
    """Start the MCP server over STDIO and yield an initialized session.

    Same pattern as tests/integration/test_issue37_03_social_contributions.py.
    """
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "dolibarr_mcp.dolibarr_mcp_server"],
        env={key: value for key, value in os.environ.items() if value is not None},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init_result = await session.initialize()
            yield session, init_result


def _tool_payload(result) -> Any:
    """Extract the JSON payload from a successful MCP tool result."""
    assert not result.isError, f"tool call failed: {result.content}"
    content = result.content[0]
    assert isinstance(content, TextContent)
    return json.loads(content.text)


async def _cleanup(config: Config, template_id: int = 0, mailing_id: int = 0) -> None:
    """Delete the fixtures created by a test (best effort)."""
    async with DolibarrClient(config) as client:
        if template_id:
            try:
                await client.request("DELETE", f"emailtemplates/{template_id}")
            except DolibarrAPIError:
                pass
        if mailing_id:
            try:
                await client.request("DELETE", f"mailings/{mailing_id}")  # also deletes the targets
            except DolibarrAPIError:
                pass


@pytest.mark.asyncio
async def test_create_and_read_back_email_template():
    """A template is created via create_email_template and read back via get_email_template.

    The required-fields contract (label/topic/type_template) is enforced by
    Dolibarr itself; the tool must send the exact field names.
    """
    config = _config()
    tag = uuid.uuid4().hex[:8]
    template_id = 0
    async with mcp_session() as (session, _init_result):
        try:
            template_id = int(
                _tool_payload(
                    await session.call_tool(
                        "create_email_template",
                        {
                            "label": f"MCPTEST-{tag}",
                            "topic": f"[MCPTEST-{tag}] Notre offre",
                            "type_template": "thirdparty",
                            "content": f"<p>Bonjour __LASTNAME__</p><p>Equipe {CONTROL_ADDRESS}</p>",
                            "active": 1,
                        },
                    )
                )
            )
            assert template_id > 0, template_id

            read_back = _tool_payload(await session.call_tool("get_email_template", {"template_id": template_id}))
            assert read_back["label"] == f"MCPTEST-{tag}"
            assert read_back["topic"] == f"[MCPTEST-{tag}] Notre offre"
            assert read_back["type_template"] == "thirdparty"
            assert "Bonjour __LASTNAME__" in read_back["content"]
        finally:
            await _cleanup(config, template_id=template_id)

    # after cleanup the template is gone (404 relayed by the API)
    async with DolibarrClient(config) as client:
        with pytest.raises(DolibarrAPIError) as exc_info:
            await client.request("GET", f"emailtemplates/{template_id}")
        assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_create_mailing_add_target_and_list_targets():
    """A mailing is created (email_from required), a recipient is added, and the
    target list reads the recipient back with status 0 (not sent).

    The recipient uses a reserved example domain: no real email can be sent.
    """
    config = _config()
    tag = uuid.uuid4().hex[:8]
    mailing_id = 0
    async with mcp_session() as (session, _init_result):
        try:
            mailing_id = int(
                _tool_payload(
                    await session.call_tool(
                        "create_mailing",
                        {
                            "title": f"MCPTEST-campagne-{tag}",
                            "subject": f"[MCPTEST-{tag}] Offre",
                            "body": "<p>Bonjour __LASTNAME__ (__OTHER1__)</p>",
                            "email_from": CONTROL_ADDRESS,
                        },
                    )
                )
            )
            assert mailing_id > 0, mailing_id

            mailing = _tool_payload(await session.call_tool("get_mailing", {"mailing_id": mailing_id}))
            assert mailing["title"] == f"MCPTEST-campagne-{tag}"
            assert mailing["email_from"] == CONTROL_ADDRESS
            # draft: nothing is sent via the API, sending stays in the Dolibarr UI
            assert int(mailing.get("statut", mailing.get("status", 0))) == 0

            target_id = int(
                _tool_payload(
                    await session.call_tool(
                        "add_mailing_target",
                        {
                            "mailing_id": mailing_id,
                            "email": CONTROL_ADDRESS,
                            "lastname": "Societe de test",
                            "other": "Bezons;95870",
                        },
                    )
                )
            )
            assert target_id > 0, target_id

            targets = _tool_payload(await session.call_tool("get_mailing_targets", {"mailing_id": mailing_id}))
            mine = [t for t in targets if t["email"] == CONTROL_ADDRESS]
            assert len(mine) == 1, f"the added target must be listed: {targets}"
            assert int(mine[0].get("statut", mine[0].get("status", 0))) == 0  # not sent
            assert mine[0]["lastname"] == "Societe de test"
            assert mine[0]["other"] == "Bezons;95870"
        finally:
            await _cleanup(config, mailing_id=mailing_id)


@pytest.mark.asyncio
async def test_update_and_delete_email_template():
    """update_email_template changes only the given fields, delete_email_template removes the template."""
    config = _config()
    tag = uuid.uuid4().hex[:8]
    template_id = 0
    async with mcp_session() as (session, _init_result):
        try:
            template_id = int(
                _tool_payload(
                    await session.call_tool(
                        "create_email_template",
                        {
                            "label": f"MCPTEST-{tag}",
                            "topic": f"[MCPTEST-{tag}] Notre offre",
                            "type_template": "thirdparty",
                            "content": "<p>Version 1</p>",
                        },
                    )
                )
            )
            assert template_id > 0, template_id

            updated = _tool_payload(
                await session.call_tool(
                    "update_email_template",
                    {"template_id": template_id, "topic": f"[MCPTEST-{tag}] Notre nouvelle offre", "active": 0},
                )
            )
            # PUT returns the full template: the given fields changed, the others kept
            assert updated["topic"] == f"[MCPTEST-{tag}] Notre nouvelle offre"
            assert int(updated["active"]) == 0
            assert updated["label"] == f"MCPTEST-{tag}"
            assert "Version 1" in updated["content"]

            read_back = _tool_payload(await session.call_tool("get_email_template", {"template_id": template_id}))
            assert read_back["topic"] == f"[MCPTEST-{tag}] Notre nouvelle offre"
        finally:
            deleted = _tool_payload(await session.call_tool("delete_email_template", {"template_id": template_id}))
            assert deleted["success"]["code"] == 200

    # after deletion the template is gone (404 relayed by the API)
    async with DolibarrClient(config) as client:
        with pytest.raises(DolibarrAPIError) as exc_info:
            await client.request("GET", f"emailtemplates/{template_id}")
        assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_update_and_delete_mailing():
    """update_mailing changes only the given fields of a draft; delete_mailing removes the campaign.

    The campaign stays a draft (no REST endpoint sends it), so it carries no
    sending trace and can be deleted. Recipients are never really emailed:
    the reserved example domain is undeliverable.
    """
    config = _config()
    tag = uuid.uuid4().hex[:8]
    mailing_id = 0
    async with mcp_session() as (session, _init_result):
        try:
            mailing_id = int(
                _tool_payload(
                    await session.call_tool(
                        "create_mailing",
                        {
                            "title": f"MCPTEST-campagne-{tag}",
                            "subject": f"[MCPTEST-{tag}] Offre",
                            "body": "<p>Version 1</p>",
                            "email_from": CONTROL_ADDRESS,
                        },
                    )
                )
            )
            assert mailing_id > 0, mailing_id

            updated = _tool_payload(
                await session.call_tool(
                    "update_mailing",
                    {"mailing_id": mailing_id, "title": f"MCPTEST-campagne2-{tag}", "subject": "[MCPTEST] Offre v2"},
                )
            )
            # PUT returns the full campaign: the given fields changed (subject sent as sujet), the others kept
            assert updated["title"] == f"MCPTEST-campagne2-{tag}"
            assert updated["sujet"] == "[MCPTEST] Offre v2"
            assert updated["email_from"] == CONTROL_ADDRESS
            assert "Version 1" in updated["body"]
            assert int(updated.get("statut", updated.get("status", 0))) == 0  # still a draft

            # a draft campaign carries no sending trace: deletion is allowed
            target_id = int(
                _tool_payload(
                    await session.call_tool(
                        "add_mailing_target",
                        {"mailing_id": mailing_id, "email": CONTROL_ADDRESS, "lastname": "Societe de test"},
                    )
                )
            )
            assert target_id > 0, target_id
            deleted = _tool_payload(await session.call_tool("delete_mailing", {"mailing_id": mailing_id}))
            assert deleted["success"]["code"] == 200
            deleted_id = mailing_id
            mailing_id = 0  # already deleted, skip the raw cleanup
        finally:
            await _cleanup(config, mailing_id=mailing_id)

    # after deletion the campaign is gone (404 relayed by the API)
    async with DolibarrClient(config) as client:
        with pytest.raises(DolibarrAPIError) as exc_info:
            await client.request("GET", f"mailings/{deleted_id}")
        assert exc_info.value.status_code == 404
