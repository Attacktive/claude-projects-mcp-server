"""Chats: listing one's own in a project, moving one to another project, and deleting one.

A move and a delete are both judged by where the chat is afterward, because a reply is not the outcome: 0.8.0 reported uploads deleted while they stayed in the project.
"""

import json
import operator
from collections.abc import Callable

import pytest

from claude_projects_mcp.errors import ApiError, BackupError, NotFoundError

from .conftest import ORGANIZATION, PROJECT, fail_the_read_after, ignore, intercept, key_expired, lose_the_reply_to, not_allowed

ELSEWHERE = "project-2"
OTHER_ORGANIZATION = "organization-2"
ABSENT = "99999999-0000-4000-8000-000000000000"


@pytest.fixture(autouse=True)
def a_second_project(api):
	api.add_project(ORGANIZATION, ELSEWHERE, name="Elsewhere")


def alter_the_chat(api, alter: Callable[[dict], object]) -> None:
	"""Let `alter` change a chat on its way back from every read of it, as a change on claude.ai's side would."""
	send = api.request

	def request(method, path, **arguments):
		answer = send(method, path, **arguments)
		if method == "GET" and "/chat_conversations/" in path:
			alter(answer)

		return answer

	api.request = request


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
		fail_the_read_after(api, "POST", "/chat_conversations/")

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

	@pytest.mark.parametrize("refusal", [pytest.param(key_expired(), id="dead key"), pytest.param(not_allowed(), id="403")])
	def test_a_refused_move_does_not_ask_for_a_fresh_key(self, api, client, refusal):
		"""The key has just read the chat, so replacing it would change nothing."""
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		api.fail_once("POST", "/move_many$", refusal)

		with pytest.raises(ApiError) as exception_info:
			client.move_chat(chat_id, ELSEWHERE)

		assert f"still in project {PROJECT}" in str(exception_info.value)
		assert "fresh" not in str(exception_info.value)
		assert "expired" not in str(exception_info.value)
		assert "may not be allowed" in str(exception_info.value)

	def test_a_refused_move_that_cannot_be_checked_says_that_too(self, api, client):
		"""It means that the chat is most likely still where it was."""
		chat_id = api.add_chat(ORGANIZATION, project_uuid=PROJECT)
		api.fail_once("POST", "/move_many$", ApiError("claude.ai returned HTTP 400: this project is full.", status=400))
		fail_the_read_after(api, "POST", "/chat_conversations/")

		with pytest.raises(ApiError) as exception_info:
			client.move_chat(chat_id, ELSEWHERE)

		assert "HTTP 500" in str(exception_info.value)
		assert "this project is full" in str(exception_info.value)


class TestExporting:
	def test_an_export_carries_every_message_in_full(self, api, client):
		"""The plain read drops the content blocks, so a backup made from it would be missing most of what was said."""
		chat_id = api.add_chat(ORGANIZATION, "Plans", project_uuid=PROJECT, texts=("안녕",))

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

	@pytest.mark.parametrize("damage", [{"content": None}, {"content": []}, {"content": "hello"}, {"content": [], "stop_reason": "end_turn"}, {"content": None, "stop_reason": "refusal"}], ids=repr)
	def test_a_chat_with_a_message_missing_its_words_is_not_exported(self, api, client, damage):
		"""The copy would look whole, and the chat is deleted on the strength of it."""
		chat_id = api.add_chat(ORGANIZATION)
		alter_the_chat(api, lambda chat: chat["chat_messages"][0].update(damage))

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	def test_a_reply_that_hit_the_length_limit_is_exported(self, api, client):
		"""`truncated` marks such a reply and says nothing of the copy, which holds all there ever was of it."""
		chat_id = api.add_chat(ORGANIZATION, texts=("question", "a long answ"))
		alter_the_chat(api, lambda chat: chat["chat_messages"][1].update(sender="assistant", stop_reason="max_tokens", truncated=True))

		_, exported = client.export_chat(chat_id)

		assert json.loads(exported)["chat_messages"][1]["truncated"] is True

	@pytest.mark.parametrize("stop_reason", ["refusal", "user_canceled"])
	def test_a_reply_that_was_over_before_it_began_is_exported(self, api, client, stop_reason):
		"""There was nothing in such a reply to lose, and it must not make its chat impossible to delete."""
		chat_id = api.add_chat(ORGANIZATION, texts=("question", "answer"))
		alter_the_chat(api, lambda chat: chat["chat_messages"][1].update(sender="assistant", stop_reason=stop_reason, content=[]))

		_, exported = client.export_chat(chat_id)

		assert json.loads(exported)["chat_messages"][1]["content"] == []

	@pytest.mark.parametrize("texts", [("one", "two", "three"), ("one",)], ids=["and others left", "and none left"])
	def test_a_chat_that_comes_without_its_last_message_is_not_exported(self, api, client, texts):
		"""The chat names its last message, so a list that stops short of it, down to an empty one, gives itself away."""
		chat_id = api.add_chat(ORGANIZATION, texts=texts)
		alter_the_chat(api, lambda chat: chat["chat_messages"].pop())

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	@pytest.mark.parametrize("missing", [slice(0, 1), slice(0, 4), slice(2, 4)], ids=["the first", "the first four", "two in the middle"])
	def test_a_chat_with_a_gap_is_not_exported(self, api, client, missing):
		"""Each message names the one before it, so one that did not come is still named by the next."""
		chat_id = api.add_chat(ORGANIZATION, texts=("one", "two", "three", "four", "five", "six"))
		alter_the_chat(api, lambda chat: operator.delitem(chat["chat_messages"], missing))

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	@pytest.mark.parametrize("vanished", [["parent_message_uuid"], ["uuid", "parent_message_uuid", "current_leaf_message_uuid"]], ids=["one name", "every name"])
	def test_a_chat_whose_gaps_would_not_show_is_not_exported(self, api, client, vanished):
		"""A gap shows only through these names, so a change on claude.ai's side that takes them away must not pass for a chat without one."""
		chat_id = api.add_chat(ORGANIZATION, texts=("one", "two"))

		def take_the_names_away(chat):
			for field in vanished:
				for message in chat["chat_messages"]:
					message.pop(field, None)

			if "current_leaf_message_uuid" in vanished:
				del chat["current_leaf_message_uuid"]

		alter_the_chat(api, take_the_names_away)

		with pytest.raises(BackupError, match="incomplete"):
			client.export_chat(chat_id)

	def test_two_messages_that_follow_the_same_one_are_not_a_gap(self, api, client):
		"""An edit or a retry gives a chat a second way on from the same message, and such a chat must stay possible to delete."""
		chat_id = api.add_chat(ORGANIZATION, texts=("question", "answer", "question, edited", "another answer"))
		alter_the_chat(api, lambda chat: chat["chat_messages"][2].update(parent_message_uuid=chat["chat_messages"][0]["parent_message_uuid"]))

		_, exported = client.export_chat(chat_id)

		assert len(json.loads(exported)["chat_messages"]) == 4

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

	def test_a_chat_that_comes_empty_without_saying_so_is_not_exported(self, api, client):
		"""A chat that was never written in says that it has no last message; one that does not say may have lost them all."""
		chat_id = api.add_chat(ORGANIZATION)

		def lose_everything(chat):
			chat["chat_messages"] = []
			del chat["current_leaf_message_uuid"]

		alter_the_chat(api, lose_everything)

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
		fail_the_read_after(api, "DELETE", "/chat_conversations/")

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

	def test_a_refused_delete_that_cannot_be_checked_says_that_too(self, api, client):
		"""It means that the chat is most likely still there."""
		chat, _ = client.export_chat(api.add_chat(ORGANIZATION))
		api.fail_once("DELETE", "/chat_conversations/", ApiError("claude.ai returned HTTP 400: this chat is locked.", status=400))
		fail_the_read_after(api, "DELETE", "/chat_conversations/")

		with pytest.raises(ApiError) as exception_info:
			client.delete_chat(chat)

		assert "HTTP 500" in str(exception_info.value)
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
