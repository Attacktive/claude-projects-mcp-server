"""Chats: listing one's own in a project, moving one to another project, and deleting one.

A move and a delete are both judged by where the chat is afterward, because a reply is not the outcome: 0.8.0 reported uploads deleted while they stayed in the project.
"""

import json
from collections.abc import Callable
from typing import Any

import pytest

from claude_projects_mcp.errors import ApiError, BackupError, NotFoundError

from .conftest import ORGANIZATION, PROJECT

ELSEWHERE = "project-2"
OTHER_ORGANIZATION = "organization-2"
ABSENT = "99999999-0000-4000-8000-000000000000"


@pytest.fixture(autouse=True)
def a_second_project(api):
	api.add_project(ORGANIZATION, ELSEWHERE, name="Elsewhere")


def intercept(api, method: str, react: Callable[[Callable[[], Any]], Any]) -> None:
	"""Answer every `method` request with `react`, which is handed the means to carry the request out, and may choose not to."""
	send = api.request

	def request(sent, path, **arguments):
		if sent != method:
			return send(sent, path, **arguments)

		return react(lambda: send(sent, path, **arguments))

	api.request = request


def alter_the_chat(api, alter: Callable[[dict], object]) -> None:
	"""Let `alter` change a chat on its way back from every read of it, as a change on claude.ai's side would."""
	send = api.request

	def request(method, path, **arguments):
		answer = send(method, path, **arguments)
		if method == "GET" and "/chat_conversations/" in path:
			alter(answer)

		return answer

	api.request = request


def ignore(api, method: str) -> None:
	"""Accept the request and do nothing, which is what a write that silently failed looks like."""
	intercept(api, method, lambda carry_out: None)


def fail_the_read_after(api, method: str) -> None:
	def react(carry_out):
		carry_out()
		api.fail_once("GET", "/chat_conversations/", ApiError("claude.ai returned HTTP 500.", status=500))

	intercept(api, method, react)


def lose_the_reply_to(api, method: str) -> None:
	"""Carry the request out, then fail as a timeout would, which says nothing about whether it was carried out."""

	def react(carry_out):
		carry_out()
		raise ApiError("Could not reach claude.ai: timed out.", status=0)

	intercept(api, method, react)


class TestListing:
	def test_lists_the_chats_of_one_project(self, api, client):
		mine = api.add_chat(ORGANIZATION, "Here", project_uuid=PROJECT)
		api.add_chat(ORGANIZATION, "There", project_uuid=ELSEWHERE)
		api.add_chat(ORGANIZATION, "Nowhere")

		chats = client.list_chats(PROJECT)

		assert [(chat.uuid, chat.name, chat.project_uuid) for chat in chats] == [(mine, "Here", PROJECT)]

	def test_the_most_recently_used_comes_first(self, api, client):
		older = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		newer = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		api.chats[older]["updated_at"] = "2026-12-01T00:00:00Z"
		api.chats[newer]["updated_at"] = "2026-12-02T00:00:00Z"

		assert [chat.uuid for chat in client.list_chats(PROJECT)] == [newer, older]

	def test_every_page_is_walked(self, api, client):
		added = {api.add_chat(ORGANIZATION, project_uuid=PROJECT) for _ in range(120)}

		chats = client.list_chats(PROJECT)

		assert len(chats) == 120
		assert {chat.uuid for chat in chats} == added

	def test_a_project_without_chats_lists_none(self, client):
		assert client.list_chats(PROJECT) == []

	def test_an_unknown_project_is_not_found(self, client):
		with pytest.raises(NotFoundError):
			client.list_chats("project-nope")


class TestMoving:
	def test_moves_the_chat_and_returns_it_as_it_was(self, api, client):
		"""Where it was is what moving it back takes, and nothing else remembers it."""
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT)

		before = client.move_chat(chat_id, ELSEWHERE)

		assert api.chats[chat_id]["project_uuid"] == ELSEWHERE
		assert (before.uuid, before.name, before.project_uuid) == (chat_id, "Plans", PROJECT)

	def test_sends_the_request_the_web_ui_sends(self, api, client):
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)

		client.move_chat(chat_id, ELSEWHERE)

		sent = [(path, body) for (method, path), body in zip(api.log, api.bodies_logged(), strict=True) if method == "POST"]
		assert sent == [(f"/organizations/{ORGANIZATION}/chat_conversations/move_many", {"conversation_uuids": [chat_id], "project_uuid": ELSEWHERE})]

	def test_a_chat_outside_any_project_can_be_moved_into_one(self, api, client):
		chat_id = api.add_chat(ORGANIZATION)

		before = client.move_chat(chat_id, PROJECT)

		assert api.chats[chat_id]["project_uuid"] == PROJECT
		assert before.project_uuid is None

	def test_a_chat_that_is_already_there_is_left_alone(self, api, client):
		"""The request would reset when the chat was last used, for nothing."""
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)

		before = client.move_chat(chat_id, PROJECT)

		assert before.project_uuid == PROJECT
		assert "POST" not in api.methods_logged()

	def test_a_chat_in_another_organization_is_not_found(self, api, client):
		"""The request is addressed to one organization, so there is no path that could carry a chat between two."""
		api.add_organization(OTHER_ORGANIZATION)
		chat_id = api.add_chat(OTHER_ORGANIZATION)

		with pytest.raises(NotFoundError) as exception_info:
			client.move_chat(chat_id, PROJECT)

		assert "organization" in str(exception_info.value)
		assert "POST" not in api.methods_logged()

	def test_an_unknown_project_is_not_found(self, api, client):
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)

		with pytest.raises(NotFoundError):
			client.move_chat(chat_id, "project-nope")

		assert "POST" not in api.methods_logged()

	def test_a_move_that_did_not_land_is_an_error(self, api, client):
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		ignore(api, "POST")

		with pytest.raises(ApiError) as exception_info:
			client.move_chat(chat_id, ELSEWHERE)

		assert f"still in project {PROJECT}" in str(exception_info.value)

	def test_a_move_that_lost_the_chat_says_where_it_was(self, api, client):
		chat_id = api.add_chat(ORGANIZATION)
		intercept(api, "POST", lambda carry_out: api.chats.clear())

		with pytest.raises(ApiError) as exception_info:
			client.move_chat(chat_id, PROJECT)

		assert "no longer be found" in str(exception_info.value)
		assert "outside any project" in str(exception_info.value)

	def test_a_move_that_cannot_be_checked_still_says_where_the_chat_was(self, api, client):
		"""The chat has moved by then, so this error is the only place left that knows its old project."""
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		fail_the_read_after(api, "POST")

		with pytest.raises(ApiError) as exception_info:
			client.move_chat(chat_id, ELSEWHERE)

		assert "could not be read again" in str(exception_info.value)
		assert f"in project {PROJECT}" in str(exception_info.value)
		assert "HTTP 500" in str(exception_info.value)

	def test_a_move_whose_reply_was_lost_counts_when_it_landed(self, api, client):
		"""An error would send the caller back for a second try, which finds the chat already there and no longer knows where it was."""
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		lose_the_reply_to(api, "POST")

		before = client.move_chat(chat_id, ELSEWHERE)

		assert before.project_uuid == PROJECT
		assert api.chats[chat_id]["project_uuid"] == ELSEWHERE

	@pytest.mark.parametrize("reasons", [{"c1": "this project is full"}, {}], ids=["with a reason", "without one"])
	def test_a_refusal_inside_an_ordinary_answer_is_passed_on(self, api, client, reasons):
		"""claude.ai answers a move with what moved and what failed, so a refusal need not come as an error."""
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		intercept(api, "POST", lambda carry_out: {"moved": [], "failed": [chat_id], "failed_reasons": reasons})

		with pytest.raises(ApiError) as exception_info:
			client.move_chat(chat_id, ELSEWHERE)

		assert f"still in project {PROJECT}" in str(exception_info.value)
		assert "accepted" not in str(exception_info.value)
		assert all(reason in str(exception_info.value) for reason in reasons.values())

	def test_a_refused_move_keeps_the_reason_it_was_given(self, api, client):
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		api.fail_once("POST", "/move_many$", ApiError("claude.ai returned HTTP 400: this project is full.", status=400))

		with pytest.raises(ApiError) as exception_info:
			client.move_chat(chat_id, ELSEWHERE)

		assert f"still in project {PROJECT}" in str(exception_info.value)
		assert "this project is full" in str(exception_info.value)


class TestExporting:
	def test_an_export_carries_every_message_in_full(self, api, client):
		"""The plain read drops the content blocks, so a backup made from it would be missing most of what was said."""
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT, text="안녕")

		chat, exported = client.export_chat(chat_id)

		assert (chat.uuid, chat.name, chat.project_uuid) == (chat_id, "Plans", PROJECT)
		assert json.loads(exported)["chat_messages"][0]["content"] == [{"type": "text", "text": "안녕"}]
		assert "안녕".encode() in exported, "a backup is for reading, so Korean must not come out as escapes"

	def test_a_chat_that_comes_without_its_content_is_not_exported(self, api, client):
		"""Should claude.ai stop honoring the query, the copy would look whole and be missing what was said."""
		chat_id = api.add_chat(ORGANIZATION)
		send = api.request
		api.request = lambda method, path, **arguments: send(method, path.partition("?")[0], **arguments)

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	@pytest.mark.parametrize("damage", [{"content": None}, {"content": []}, {"content": "hello"}, {"truncated": True}], ids=repr)
	def test_a_chat_with_a_message_missing_its_words_is_not_exported(self, api, client, damage):
		"""The copy would look whole, and the chat is deleted on the strength of it."""
		chat_id = api.add_chat(ORGANIZATION)
		alter_the_chat(api, lambda chat: chat["chat_messages"][0].update(damage))

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	def test_a_chat_that_comes_without_its_last_message_is_not_exported(self, api, client):
		"""The chat names its last message, so a list that stops short of it, down to an empty one, gives itself away."""
		chat_id = api.add_chat(ORGANIZATION)
		alter_the_chat(api, lambda chat: chat["chat_messages"].pop())

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	@pytest.mark.parametrize("kind", ["files", "attachments"])
	def test_a_message_that_is_only_a_file_is_exported(self, api, client, kind):
		"""A file can be sent without a word, and such a message must not make its chat impossible to delete."""
		chat_id = api.add_chat(ORGANIZATION)
		alter_the_chat(api, lambda chat: chat["chat_messages"][0].update({"content": [], kind: [{"file_name": "plan.pdf"}]}))

		_, exported = client.export_chat(chat_id)

		assert json.loads(exported)["chat_messages"][0][kind] == [{"file_name": "plan.pdf"}]

	def test_a_chat_that_comes_without_a_list_of_messages_is_not_exported(self, api, client):
		"""A field that vanished is a change on claude.ai's side, not a chat that was never written in."""
		chat_id = api.add_chat(ORGANIZATION)
		alter_the_chat(api, lambda chat: chat.update(chat_messages=None, current_leaf_message_uuid=None))

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	def test_a_chat_that_was_never_written_in_is_exported(self, api, client):
		chat_id = api.add_chat(ORGANIZATION, "Untouched")
		alter_the_chat(api, lambda chat: chat.update(chat_messages=[], current_leaf_message_uuid=None))

		chat, _ = client.export_chat(chat_id)

		assert chat.name == "Untouched"

	def test_a_chat_is_found_in_whichever_organization_holds_it(self, api, client):
		api.add_organization(OTHER_ORGANIZATION)
		chat_id = api.add_chat(OTHER_ORGANIZATION, "Elsewhere entirely")

		chat, _ = client.export_chat(chat_id)

		assert chat.organization_uuid == OTHER_ORGANIZATION

	def test_a_chat_in_no_organization_is_not_found(self, client):
		with pytest.raises(NotFoundError) as exception_info:
			client.export_chat(ABSENT)

		assert ABSENT in str(exception_info.value)


class TestDeleting:
	def test_deletes_the_chat_where_it_was_found(self, api, client):
		api.add_organization(OTHER_ORGANIZATION)
		chat_id = api.add_chat(OTHER_ORGANIZATION)
		chat, _ = client.export_chat(chat_id)

		client.delete_chat(chat)

		assert chat_id not in api.chats

	def test_a_delete_that_did_nothing_is_an_error(self, api, client):
		"""claude.ai answers `null` even when there is nothing to delete, so its answer proves nothing."""
		chat, _ = client.export_chat(api.add_chat(ORGANIZATION, "Plans"))
		ignore(api, "DELETE")

		with pytest.raises(ApiError) as exception_info:
			client.delete_chat(chat)

		assert "still opens" in str(exception_info.value)

	def test_a_404_for_a_chat_that_still_opens_is_an_error(self, api, client):
		"""How 0.8.0 went wrong: a 404 meant the wrong request, and was read as "already gone"."""
		chat, _ = client.export_chat(api.add_chat(ORGANIZATION))
		api.fail_once("DELETE", "/chat_conversations/", NotFoundError("Not found (HTTP 404)"))

		with pytest.raises(ApiError) as exception_info:
			client.delete_chat(chat)

		assert "still opens" in str(exception_info.value)

	def test_a_delete_that_cannot_be_checked_says_so(self, api, client):
		chat, _ = client.export_chat(api.add_chat(ORGANIZATION))
		fail_the_read_after(api, "DELETE")

		with pytest.raises(ApiError) as exception_info:
			client.delete_chat(chat)

		assert "could not be looked up again" in str(exception_info.value)
		assert "HTTP 500" in str(exception_info.value)

	def test_a_delete_whose_reply_was_lost_counts_when_the_chat_is_gone(self, api, client):
		chat, _ = client.export_chat(api.add_chat(ORGANIZATION))
		lose_the_reply_to(api, "DELETE")

		client.delete_chat(chat)

		assert chat.uuid not in api.chats

	def test_a_refused_delete_keeps_the_reason_it_was_given(self, api, client):
		chat, _ = client.export_chat(api.add_chat(ORGANIZATION))
		api.fail_once("DELETE", "/chat_conversations/", ApiError("claude.ai returned HTTP 400: this chat is locked.", status=400))

		with pytest.raises(ApiError) as exception_info:
			client.delete_chat(chat)

		assert "still opens" in str(exception_info.value)
		assert "this chat is locked" in str(exception_info.value)


class TestChatIds:
	@pytest.mark.parametrize("chat_id", ["../projects/project-1", "Plans", "", f"https://claude.ai/chat/{ABSENT}"])
	def test_anything_but_a_uuid_is_refused_before_it_reaches_a_url(self, api, client, chat_id):
		"""The id goes into the path as it is, so `../projects/<uuid>` would aim a chat's delete at a project."""
		with pytest.raises(NotFoundError) as exception_info:
			client.export_chat(chat_id)

		assert "claude.ai/chat/" in str(exception_info.value), "should say where a chat's id is found"

		with pytest.raises(NotFoundError):
			client.move_chat(chat_id, PROJECT)

		assert not [path for _, path in api.log if "chat_conversations" in path]
