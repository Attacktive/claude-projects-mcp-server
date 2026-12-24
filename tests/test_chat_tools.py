"""The chat tools as an MCP client sees them, down to the fake API."""

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from claude_projects_mcp.client import ClaudeProjectsClient
from claude_projects_mcp.config import Settings
from claude_projects_mcp.errors import ApiError
from claude_projects_mcp.server import build_server

from .conftest import ORGANIZATION, PROJECT, call

pytestmark = pytest.mark.anyio

ELSEWHERE = "project-2"


@pytest.fixture
def server(settings: Settings, client: ClaudeProjectsClient) -> MCPServer:
	return build_server(settings, client=client)


@pytest.fixture(autouse=True)
def a_second_project(api):
	api.add_project(ORGANIZATION, ELSEWHERE, name="Elsewhere")


class TestListChats:
	async def test_a_listed_chat_carries_what_the_other_tools_take(self, api, server):
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT)

		result = await call(server, "list_chats", project_id=PROJECT)

		stored = api.chats[chat_id]
		assert result == {
			"project_id": PROJECT,
			"chats": [{"chat_id": chat_id, "name": "Plans", "created_at": stored["created_at"], "updated_at": stored["updated_at"]}],
		}


class TestMoveChat:
	async def test_moves_the_chat_and_says_where_it_was(self, api, server):
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT)

		result = await call(server, "move_chat", chat_id=chat_id, project_id=ELSEWHERE)

		assert result == {"chat_id": chat_id, "name": "Plans", "moved": True, "from_project_id": PROJECT, "project_id": ELSEWHERE}
		assert api.chats[chat_id]["project_uuid"] == ELSEWHERE

	async def test_a_chat_that_is_already_there_is_reported_as_not_moved(self, api, server):
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT)

		result = await call(server, "move_chat", chat_id=chat_id, project_id=PROJECT)

		assert result["moved"] is False
		assert "already in this project" in result["warning"]

	async def test_moving_a_chat_out_of_no_project_warns_that_only_the_web_ui_undoes_it(self, api, server):
		"""There is no project to move it back to, so the promise that one move undoes another does not hold."""
		chat_id = api.add_chat(ORGANIZATION, "Plans")

		result = await call(server, "move_chat", chat_id=chat_id, project_id=PROJECT)

		assert result["moved"] is True
		assert result["from_project_id"] is None
		assert "web UI" in result["warning"]


class TestDeleteChat:
	async def test_a_wrong_title_changes_nothing(self, api, server, tmp_path):
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_chat", chat_id=chat_id, confirm_name="plans")

		assert chat_id in api.chats
		assert "'Plans'" in str(exception_info.value), "should quote the title it wanted"
		assert not (tmp_path / "trash").exists(), "a refusal must not leave a copy of the chat behind"

	async def test_the_chat_is_saved_in_full_before_it_goes(self, api, server, tmp_path):
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT, texts=("the only copy",))

		result = await call(server, "delete_chat", chat_id=chat_id, confirm_name="Plans")

		saved = Path(result["backup_path"])
		assert chat_id not in api.chats
		assert result["deleted"] == {"chat_id": chat_id, "name": "Plans", "project_id": PROJECT}
		assert "warning" not in result
		assert saved.parent == tmp_path / "trash" / PROJECT
		assert saved.name.endswith(f"{chat_id} Plans.json")
		assert json.loads(saved.read_text(encoding="utf-8"))["chat_messages"][0]["content"] == [{"type": "text", "text": "the only copy"}]

	async def test_a_blank_does_not_confirm_an_untitled_chat(self, api, server, tmp_path):
		"""A blank is also what comes from a caller that does not know the title, so the chat's id is asked for instead."""
		chat_id = api.add_chat(ORGANIZATION, "", project_uuid=PROJECT)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_chat", chat_id=chat_id, confirm_name="")

		assert chat_id in api.chats
		assert "no title" in str(exception_info.value)
		assert f"confirm_name={chat_id!r}" in str(exception_info.value)
		assert not (tmp_path / "trash").exists(), "a refusal must not leave a copy of the chat behind"

	@pytest.mark.parametrize("title", ["", "???", "Wait.", "Thinking...", "v3.5 etc.", "긴 제목 " * 40])
	async def test_an_awkward_title_still_leaves_a_json_backup(self, api, server, title):
		"""A backup is recognizable by its id whatever the title does to its name."""
		chat_id = api.add_chat(ORGANIZATION, title)

		result = await call(server, "delete_chat", chat_id=chat_id, confirm_name=title or chat_id)

		saved = Path(result["backup_path"])
		assert chat_id not in api.chats
		assert chat_id in saved.name
		assert saved.suffix == ".json"
		assert saved.parent.name == "no-project"

	async def test_half_an_emoji_in_a_message_does_not_stop_the_backup(self, api, server):
		"""Text cut in the middle of an emoji comes back as a lone surrogate, which UTF-8 cannot write, and a chat that cannot be saved can never be deleted."""
		chat_id = api.add_chat(ORGANIZATION, "Plans", texts=("cut \ud83d",))

		result = await call(server, "delete_chat", chat_id=chat_id, confirm_name="Plans")

		assert json.loads(Path(result["backup_path"]).read_bytes())["chat_messages"][0]["text"] == "cut \ud83d"

	async def test_a_failed_backup_leaves_the_chat_standing(self, api, server, tmp_path):
		"""The backup is the precondition for deleting, not a courtesy afterwards."""
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT)
		(tmp_path / "trash").write_text("a file where the backup directory should be", encoding="utf-8")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_chat", chat_id=chat_id, confirm_name="Plans")

		assert "Could not write a backup" in str(exception_info.value)
		assert chat_id in api.chats

	async def test_a_failed_deletion_says_where_the_copy_is(self, api, server, tmp_path):
		"""Whether or not the chat survived, its messages are on this machine by then, and only this error can say so."""
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT)
		api.fail_once("DELETE", "/chat_conversations/", ApiError("claude.ai returned HTTP 500.", status=500))

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_chat", chat_id=chat_id, confirm_name="Plans")

		[saved] = (tmp_path / "trash" / PROJECT).iterdir()
		assert "HTTP 500" in str(exception_info.value)
		assert str(saved) in str(exception_info.value)


class TestATitleCutInsideAnEmoji:
	"""What is left of the emoji cannot be sent or used in a file name, so one such chat would hide a whole project's listing and could never be deleted."""

	async def test_does_not_stop_the_listing(self, api, server):
		api.add_chat(ORGANIZATION, "cut \ud83d", project_uuid=PROJECT)

		result = await call(server, "list_chats", project_id=PROJECT)

		assert [chat["name"] for chat in result["chats"]] == ["cut ?"]

	async def test_does_not_stop_a_move(self, api, server):
		chat_id = api.add_chat(ORGANIZATION, "cut \ud83d", project_uuid=PROJECT)

		result = await call(server, "move_chat", chat_id=chat_id, project_id=ELSEWHERE)

		assert result["moved"] is True
		assert result["name"] == "cut ?"

	async def test_does_not_stop_a_deletion(self, api, server):
		chat_id = api.add_chat(ORGANIZATION, "cut \ud83d", project_uuid=PROJECT)

		result = await call(server, "delete_chat", chat_id=chat_id, confirm_name="cut ?")

		assert chat_id not in api.chats
		assert json.loads(Path(result["backup_path"]).read_bytes())["name"] == "cut \ud83d", "the copy keeps the title as claude.ai sent it"
