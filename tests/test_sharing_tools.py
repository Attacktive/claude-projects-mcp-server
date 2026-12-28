"""The sharing tools as an MCP client sees them, down to the fake API."""

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from claude_projects_mcp.client import ClaudeProjectsClient
from claude_projects_mcp.config import Settings
from claude_projects_mcp.server import build_server

from .conftest import ORGANIZATION, PROJECT, call

pytestmark = pytest.mark.anyio

ADA = "ada@example.com"
PRIVATE = "project-private"


@pytest.fixture
def server(settings: Settings, client: ClaudeProjectsClient) -> MCPServer:
	return build_server(settings, client=client)


@pytest.fixture(autouse=True)
def a_private_project(api):
	api.add_project(ORGANIZATION, PRIVATE, name="Plans", is_private=True)


@pytest.fixture
def ada(api) -> str:
	return api.add_member(ORGANIZATION, "Ada", ADA)


class TestListProjectAccess:
	async def test_shows_who_has_access_and_who_created_the_project(self, api, server, ada):
		creator = api.add_member(ORGANIZATION, "Creator", "creator@example.com", uuid="account-creator")
		api.roles[PRIVATE] = {creator: "user", ada: "view"}

		assert await call(server, "list_project_access", project_id=PRIVATE) == {
			"project_id": PRIVATE,
			"name": "Plans",
			"is_private": True,
			"people": [
				{"name": "Creator", "email_address": "creator@example.com", "access": "edit", "is_creator": True},
				{"name": "Ada", "email_address": ADA, "access": "view", "is_creator": False},
			],
		}

	async def test_is_creator_is_null_when_claude_ai_does_not_say_who_created_the_project(self, api, server, ada):
		api.roles[PRIVATE] = {ada: "user"}
		api.projects[PRIVATE]["creator"] = None

		[person] = (await call(server, "list_project_access", project_id=PRIVATE))["people"]

		assert person["is_creator"] is None

	async def test_says_when_the_whole_organization_can_see_the_project(self, server):
		"""An empty list of people would otherwise read as nobody but the creator."""
		assert (await call(server, "list_project_access", project_id=PROJECT))["is_private"] is False


class TestShareProject:
	async def test_says_what_the_person_had_before(self, api, server, ada):
		result = await call(server, "share_project", project_id=PRIVATE, email_address=ADA, access="edit")

		assert result == {"project_id": PRIVATE, "name": "Ada", "email_address": ADA, "access": "edit", "previous_access": "none"}
		assert api.roles[PRIVATE] == {ada: "user"}

	async def test_somebody_who_already_has_that_access_is_reported_as_unchanged(self, api, server, ada):
		api.roles[PRIVATE] = {ada: "view"}

		result = await call(server, "share_project", project_id=PRIVATE, email_address=ADA, access="view")

		assert "already has `view` access" in result["warning"]
		assert result["previous_access"] == result["access"] == "view"

	async def test_the_access_has_to_be_said(self, api, server, ada):
		"""No default, so that nobody may edit because a caller left it out."""
		with pytest.raises(ToolError):
			await call(server, "share_project", project_id=PRIVATE, email_address=ADA)

		assert PRIVATE not in api.roles

	@pytest.mark.parametrize("access", ["user", "none", "owner", "Edit"])
	async def test_anything_but_view_or_edit_is_refused(self, api, server, ada, access):
		with pytest.raises(ToolError):
			await call(server, "share_project", project_id=PRIVATE, email_address=ADA, access=access)

		assert PRIVATE not in api.roles

	async def test_an_unknown_address_reaches_the_caller_as_a_tool_error(self, server):
		with pytest.raises(ToolError, match="nobody@example.com"):
			await call(server, "share_project", project_id=PRIVATE, email_address="nobody@example.com", access="view")


class TestUnshareProject:
	async def test_says_what_the_person_had(self, api, server, ada):
		api.roles[PRIVATE] = {ada: "user"}

		result = await call(server, "unshare_project", project_id=PRIVATE, email_address=ADA)

		assert result == {"project_id": PRIVATE, "name": "Ada", "email_address": ADA, "access": "none", "previous_access": "edit"}
		assert api.roles[PRIVATE] == {}

	async def test_warns_when_everyone_in_the_organization_can_still_see_the_project(self, api, server, ada):
		"""Off the list is not out of the project while the whole organization can see it."""
		api.roles[PROJECT] = {ada: "view"}

		result = await call(server, "unshare_project", project_id=PROJECT, email_address=ADA)

		assert "whole organization" in result["warning"]
		assert "web UI" in result["warning"]
