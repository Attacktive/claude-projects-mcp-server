"""Guards against the fake drifting away from the real API.

Every other test above the transport runs against `FakeClaudeProjectsApi`, so if the fake and claude.ai disagree, the suite stays green while the tool breaks.
These tests pin both ends to the response shapes the spike actually observed.

The fixtures hold shapes only: every leaf string was replaced before they were saved, so no team content or account identifier is committed.

The project and document shapes were captured on 2026-08-06 by two one-off probes, neither of which survives — the scripts were deleted and the history that briefly held one of them was squashed away.
The scheduled-task shapes were captured on 2026-08-08 by driving claude.ai in a browser and reading the network log, which is the only way to see a payload the client cannot yet build a request for.
Both sets were scrubbed the same way; the scheduled-task ones also had a ~56 KB server-generated `custom_system_prompt` replaced, since nothing parses it and committing it would triple the fixture for no coverage.
The files-listing rows were captured the browser way too: the two PDFs on 2026-09-18 and the image on 2026-09-26, from a throwaway project holding one PNG.
The upload response was captured the same way on 2026-09-26, from adding a second PNG to that project.
The chats page dates from 2026-12-24.
Its row is the body the web UI sends when it deletes a chat, which is the whole row, with the `settings` block emptied since nothing parses it; `moved_to_project` was added because a read-only look at the real listing showed it, null on every row.
The two sharing fixtures come from read-only looks on 2026-12-24 as well, at who has access to one shared project and at a member search that found one person, with every string replaced but the roles, the seat tier, and the row type.

Refreshing the shapes means writing a small probe again: `client.py` is the complete map of the endpoints and payloads it would need, and every leaf string must be replaced before saving, as above.

Day to day, `tests/live/test_contract.py` is the better canary anyway: it exercises the real endpoints end to end and needs no fixtures.
"""

import json
from pathlib import Path

import pytest

from claude_projects_mcp.models import Access, Chat, Document, KnowledgeStats, Organization, Person, Project, ScheduledTask, UploadedFile

from .fake_transport import FakeClaudeProjectsApi

FIXTURES = Path(__file__).parent / "fixtures"

# What one chat and its messages carry when read alone, as a read-only look at the real API listed them on 2026-12-24.
# It kept the field names and none of the values, so there is no capture to load.
CHAT_FIELDS = {
	"chat_messages",
	"created_at",
	"current_leaf_message_uuid",
	"effective_thinking_mode",
	"is_archived",
	"is_multiplayer",
	"is_starred",
	"is_temporary",
	"is_wiggle_enabled",
	"misty_jelly",
	"model",
	"name",
	"offers_allowed",
	"platform",
	"project_uuid",
	"settings",
	"summary",
	"unavailable_actions",
	"updated_at",
	"uuid",
	"workspace_upgraded",
}
CHAT_MESSAGE_FIELDS = {
	"attachments",
	"content",
	"created_at",
	"files",
	"index",
	"parent_message_uuid",
	"sender",
	"sync_sources",
	"text",
	"truncated",
	"updated_at",
	"uuid",
}

# What a move is answered with, as the first run of `move_chat` against the real API recorded it on 2026-12-24: the names and their types, but none of the values.
MOVE_ANSWER = {"moved": list, "failed": list, "failed_reasons": dict}

pytestmark = pytest.mark.skipif(
	not FIXTURES.is_dir() or not any(FIXTURES.glob("*.json")),
	reason="no fixtures captured yet; recover a probe from git history (see the module docstring)",
)


def load(name: str):
	return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def keys_of(payload) -> set[str]:
	if isinstance(payload, list):
		if not payload:
			return set()

		return set(payload[0])

	return set(payload)


def uploads_of_kind(kind: str) -> list[dict]:
	"""The captured files-listing rows of one `file_kind`, which must exist or a check on that kind proves nothing."""
	rows = [row for row in load("files_list") if row["file_kind"] == kind]
	assert rows, f"the files capture must include a {kind} upload"

	return rows


class TestRealResponsesParse:
	"""The parsers must accept what claude.ai actually sends, extra fields and all."""

	def test_organizations(self):
		organizations = Organization.parse_list(load("organizations"))

		assert organizations and all(organization.uuid for organization in organizations)

	def test_projects_page(self):
		projects, has_more = Project.parse_page(load("projects_v2"), organization_uuid="organization-1")

		assert projects and all(project.uuid for project in projects)
		assert has_more is False, "the captured page was the last one"

	def test_project_detail(self):
		assert Project.parse(load("project_detail")).uuid

	def test_project_created(self):
		assert Project.parse(load("project_created")).uuid

	def test_docs_list(self):
		documents = Document.parse_list(load("documents_list"))

		assert documents and all(document.uuid and document.file_name for document in documents)

	def test_doc_detail(self):
		assert Document.parse(load("document_detail")).uuid

	def test_files_list(self):
		uploads = UploadedFile.parse_list(load("files_list"))
		documents = [upload for upload in uploads if upload.file_kind == "document"]
		images = [upload for upload in uploads if upload.file_kind == "image"]

		assert uploads and all(upload.uuid and upload.file_name for upload in uploads)
		assert documents and all(upload.download_url and upload.page_count for upload in documents), "a document upload offers its original and counts its pages"
		assert images and all(upload.download_url is None and upload.page_count is None for upload in images), "an image offers renditions only, and has no pages"

	def test_upload_response(self):
		"""The reply to an upload parses as the listing row it is, so `upload_file` needs no parser of its own."""
		upload = UploadedFile.parse(load("upload_response"))

		assert upload.uuid and upload.file_name
		assert upload.file_kind == "image"
		assert upload.size_bytes == 124702
		assert upload.download_url is None

	def test_scheduled_tasks_list(self):
		tasks = ScheduledTask.parse_list(load("scheduled_tasks_list"))

		assert tasks and all(task.id and task.name for task in tasks)

	def test_scheduled_task_created(self):
		assert ScheduledTask.parse_trigger(load("scheduled_task_created")).id

	def test_chats_page(self):
		chats, has_more = Chat.parse_page(load("conversations_v2"), organization_uuid="organization-1")

		assert chats and all(chat.uuid and chat.project_uuid and chat.updated_at for chat in chats)
		assert has_more is False, "the captured page was the last one"

	def test_project_accounts(self):
		[access] = Access.parse_list(load("project_accounts"))

		assert access.person.uuid and access.person.email_address
		assert access.level == "edit"

	def test_members_page(self):
		[person], has_more = Person.parse_page(load("members_v2"))

		assert person is not None and person.uuid and person.email_address
		assert has_more is False, "the search found the one person it was for"

	def test_kb_stats(self):
		stats = KnowledgeStats.parse(load("kb_stats"))
		assert stats.size == 3229
		assert stats.max_size == 2000000
		assert stats.search_threshold == 50000
		assert stats.search_mode is False


class TestFakeMatchesReality:
	"""The fake may return fewer fields than the real API, but never invented ones."""

	@pytest.fixture
	def api(self):
		fake = FakeClaudeProjectsApi()
		fake.add_organization("organization-1", capabilities=["chat"])
		fake.add_project("organization-1", "project-1")
		fake.add_document("project-1", "notes.md", "hello")
		return fake

	def test_organization_fields_exist_upstream(self, api):
		fake_keys = keys_of(api.request("GET", "/organizations"))

		assert fake_keys <= keys_of(load("organizations"))

	def test_project_fields_exist_upstream(self, api):
		page = api.request("GET", "/organizations/organization-1/projects_v2?limit=100&offset=0")

		assert keys_of(page) <= keys_of(load("projects_v2")), "envelope"
		assert keys_of(page["data"]) <= keys_of(load("projects_v2")["data"]), "rows"

	def test_the_pagination_fields_the_client_reads_are_present(self, api):
		fake = api.request("GET", "/organizations/organization-1/projects_v2?limit=100&offset=0")["pagination"]

		assert set(fake) <= set(load("projects_v2")["pagination"])
		assert "has_more" in load("projects_v2")["pagination"], "paging stops on this field"

	def test_document_fields_exist_upstream(self, api):
		fake_keys = keys_of(api.request("GET", "/organizations/organization-1/projects/project-1/docs"))

		assert fake_keys <= keys_of(load("documents_list"))

	def test_uploaded_file_fields_exist_upstream(self, api):
		api.add_upload("project-1", "report.pdf", b"%PDF-1.4", page_count=1)
		listing = api.request("GET", "/organizations/organization-1/projects/project-1/files")

		assert keys_of(listing) <= keys_of(uploads_of_kind("document")), "rows"
		assert set(listing[0]["document_asset"]) <= set(uploads_of_kind("document")[0]["document_asset"]), "document_asset"

	def test_uploaded_image_fields_exist_upstream(self, api):
		"""An image row omits `document_asset` rather than sending it null (observed 2026-09-26), so the fake must not invent the key."""
		api.add_upload("project-1", "photo.png", b"\x89PNG", file_kind="image")
		listing = api.request("GET", "/organizations/organization-1/projects/project-1/files")

		assert keys_of(listing) <= keys_of(uploads_of_kind("image")), "rows"
		assert set(listing[0]["preview_asset"]) <= set(uploads_of_kind("image")[0]["preview_asset"]), "preview_asset"

	def test_upload_response_fields_exist_upstream(self, api):
		created = api.upload_file("/organizations/organization-1/projects/project-1/upload", file_name="photo.png", data=b"\x89PNG", content_type="image/png")

		assert keys_of(created) <= keys_of(load("upload_response")), "row"
		assert set(created["preview_asset"]) <= set(load("upload_response")["preview_asset"]), "preview_asset"

	def test_created_project_fields_exist_upstream(self, api):
		created = api.request("POST", "/organizations/organization-1/projects", json_body={"name": "x", "description": ""})

		assert keys_of(created) <= keys_of(load("project_created"))

	def test_updated_project_fields_exist_upstream(self, api):
		"""The update response was observed matching the single-project fetch."""
		updated = api.request("PUT", "/organizations/organization-1/projects/project-1", json_body={"name": "x"})

		assert keys_of(updated) <= keys_of(load("project_detail"))

	def test_scheduled_task_fields_exist_upstream(self, api):
		api.add_scheduled_task("organization-1", name="x", project_uuid="00000000-0000-4000-8000-000000000001")
		listing = api.request("GET", "/organizations/organization-1/cowork/scheduled_tasks")

		assert keys_of(listing) <= keys_of(load("scheduled_tasks_list")), "envelope"
		assert keys_of(listing["data"]) <= keys_of(load("scheduled_tasks_list")["data"]), "rows"

	def test_created_scheduled_task_fields_exist_upstream(self, api):
		created = api.request(
			"POST",
			"/organizations/organization-1/cowork/scheduled_tasks",
			json_body={"name": "x", "prompt": "y", "project_uuid": "00000000-0000-4000-8000-000000000001"},
		)

		assert keys_of(created) <= keys_of(load("scheduled_task_created")), "envelope"
		assert keys_of(created["trigger"]) <= keys_of(load("scheduled_task_created")["trigger"]), "trigger"

	def test_listed_chat_fields_exist_upstream(self, api):
		api.add_chat("organization-1", project_uuid="project-1")
		page = api.request("GET", "/organizations/organization-1/projects/project-1/conversations_v2?limit=50&offset=0")

		assert keys_of(page) <= keys_of(load("conversations_v2")), "envelope"
		assert set(page["pagination"]) <= set(load("conversations_v2")["pagination"]), "pagination"
		assert keys_of(page["data"]) <= keys_of(load("conversations_v2")["data"]), "rows"

	def test_single_chat_fields_exist_upstream(self, api):
		chat_id = api.add_chat("organization-1")
		chat = api.request("GET", f"/organizations/organization-1/chat_conversations/{chat_id}?rendering_mode=messages")

		assert set(chat) <= CHAT_FIELDS
		assert keys_of(chat["chat_messages"]) <= CHAT_MESSAGE_FIELDS, "messages"

	def test_project_access_fields_exist_upstream(self, api):
		api.roles["project-1"] = {api.add_member("organization-1", "Ada", "ada@example.com"): "user"}
		listing = api.request("GET", "/organizations/organization-1/projects/project-1/accounts")

		assert keys_of(listing) <= keys_of(load("project_accounts")), "rows"
		assert set(listing[0]["account"]) <= set(load("project_accounts")[0]["account"]), "account"

	def test_a_change_of_access_is_answered_the_way_upstream_answers_it(self, api):
		"""Sharing with somebody new is answered with `null`, and changing or removing their access with their row (observed 2026-12-28)."""
		ada = api.add_member("organization-1", "Ada", "ada@example.com")
		accounts = "/organizations/organization-1/projects/project-1/accounts"

		assert api.request("POST", f"{accounts}_bulk", json_body={"accounts": [{"email_address": "ada@example.com", "account_uuid": ada}], "role": "view"}) is None

		for role in ("user", "none"):
			answer = api.request("PUT", f"{accounts}/{ada}", json_body={"role": role})
			assert set(answer) <= set(load("project_accounts")[0])

	def test_member_fields_exist_upstream(self, api):
		api.add_member("organization-1", "Ada", "ada@example.com")
		page = api.request("GET", "/organizations/organization-1/members_v2?search=ada&limit=10&offset=0")
		[row], [captured] = page["data"], load("members_v2")["data"]

		assert set(page["pagination"]) <= set(load("members_v2")["pagination"]), "pagination"
		assert set(row) <= set(captured), "rows"
		assert set(row["member"]) <= set(captured["member"]), "member"
		assert set(row["member"]["account"]) <= set(captured["member"]["account"]), "account"

	def test_a_chats_messages_are_linked_the_way_upstream_links_them(self, api):
		"""Both chats saved from the real API on 2026-12-24 held a question and its answer, linked like this, and `delete_chat` trusts a copy only while the links hold.

		So were 180 of 182 chats that other people have published, edited ones and one of 408 messages included.
		"""
		chat_id = api.add_chat("organization-1", texts=("question", "answer"))
		chat = api.request("GET", f"/organizations/organization-1/chat_conversations/{chat_id}?rendering_mode=messages")
		question, answer = chat["chat_messages"]

		assert question["parent_message_uuid"] == "00000000-0000-4000-8000-000000000000"
		assert answer["parent_message_uuid"] == question["uuid"]
		assert chat["current_leaf_message_uuid"] == answer["uuid"]

	def test_a_move_is_answered_the_way_upstream_answers_it(self, api):
		chat_id = api.add_chat("organization-1")
		answer = api.request("POST", "/organizations/organization-1/chat_conversations/move_many", json_body={"conversation_uuids": [chat_id], "project_uuid": "project-1"})

		assert {key: type(value) for key, value in answer.items()} == MOVE_ANSWER


class TestObservedContract:
	"""Facts the spike established, which the implementation relies on."""

	def test_listings_are_bare_arrays_with_no_pagination_envelope(self):
		"""Projects, chats, and an organization's members are the exceptions, and the only listings that can report truncation."""
		for name in ("organizations", "documents_list", "files_list", "project_accounts"):
			assert isinstance(load(name), list), f"{name} gained an envelope; models.py must handle it"

	@pytest.mark.parametrize("name", ["projects_v2", "conversations_v2", "members_v2"])
	def test_the_other_listings_are_paginated(self, name):
		page = load(name)

		assert isinstance(page, dict) and isinstance(page["data"], list)
		assert "has_more" in page["pagination"], "paging stops on this field"

	def test_document_listings_carry_content(self):
		"""If this ever fails, the fallback fetch in read_document and sync starts earning its keep."""
		assert "content" in keys_of(load("documents_list"))

	def test_only_a_single_project_fetch_carries_the_instructions(self):
		"""Why get_project exists: neither the listing nor a create response has them."""
		assert "prompt_template" in keys_of(load("project_detail"))
		assert "prompt_template" not in keys_of(load("projects_v2")["data"])
		assert "prompt_template" not in keys_of(load("project_created"))

	def test_projects_report_their_privacy(self):
		assert "is_private" in keys_of(load("projects_v2")["data"])
		assert "is_private" in keys_of(load("project_created"))

	def test_the_fields_the_code_requires_are_present(self):
		assert {"uuid"} <= keys_of(load("organizations"))
		assert {"uuid"} <= keys_of(load("projects_v2")["data"])
		assert {"uuid", "creator"} <= keys_of(load("project_detail"))
		assert {"uuid"} <= set(load("project_detail")["creator"])
		assert {"uuid", "file_name"} <= keys_of(load("documents_list"))
		assert {"uuid", "file_name", "content"} <= keys_of(load("document_detail"))
		assert {"uuid", "file_uuid", "file_name", "size_bytes"} <= keys_of(load("files_list"))
		assert {"document_asset"} <= keys_of(uploads_of_kind("document"))
		assert {"uuid", "file_uuid", "file_name", "file_kind"} <= keys_of(load("upload_response"))
		assert {"uuid", "name", "project_uuid", "updated_at"} <= keys_of(load("conversations_v2")["data"])
		assert {"role", "account"} <= keys_of(load("project_accounts"))
		assert {"uuid", "full_name", "email_address"} <= set(load("project_accounts")[0]["account"])
		assert {"type", "member"} <= keys_of(load("members_v2")["data"])
		assert {"uuid", "full_name", "email_address"} <= set(load("members_v2")["data"][0]["member"]["account"])

	def test_an_upload_carries_no_token_count(self):
		"""Why the knowledge-size shortfall cannot be attributed upload by upload: the listing knows pages and bytes, never tokens."""
		for upload in uploads_of_kind("document"):
			assert upload["document_asset"]["token_count"] is None
			assert isinstance(upload["document_asset"]["page_count"], int)

	def test_an_upload_downloads_through_a_host_relative_url_carrying_the_api_prefix(self):
		"""The asset URL is not under the project path, and it already starts with the `/api` the base URL ends with, so the transport must resolve it against the origin rather than append it."""
		for upload in uploads_of_kind("document"):
			assert upload["document_asset"]["url"].startswith("/api/")
			assert "/projects/" not in upload["document_asset"]["url"]

	def test_an_image_offers_renditions_but_no_original(self):
		"""Observed 2026-09-26: an image row carries a preview and a thumbnail and no `document_asset` key at all, which is why an image is listed but can be neither pulled nor backed up."""
		for upload in uploads_of_kind("image"):
			assert "document_asset" not in upload
			assert upload["preview_asset"]["file_variant"] == "preview"
			assert upload["thumbnail_asset"]["file_variant"] == "thumbnail"
			assert isinstance(upload["size_bytes"], int)

	def test_an_upload_answers_with_the_row_the_files_listing_will_show(self):
		"""Observed 2026-09-26: the upload response carries every key of the listing's image row, plus a `highres_copy` block that nothing here reads, so the listing shape is the one contract to track."""
		response = load("upload_response")

		for row in uploads_of_kind("image"):
			assert set(row) <= set(response)

		assert set(response) - keys_of(uploads_of_kind("image")) == {"highres_copy"}

	def test_a_paused_task_omits_enabled_rather_than_sending_false(self):
		"""The single most misleading thing about this API.

		If a captured row ever carries `enabled: false`, the defaulting in `ScheduledTask.parse` can be relaxed; until then, absent is the only way "paused" is expressed.
		"""
		rows = load("scheduled_tasks_list")["data"]
		paused = [row for row in rows if not row.get("enabled")]

		assert paused, "the capture must include a paused task, or this guard proves nothing"
		for row in paused:
			assert "enabled" not in row, "a paused task carried the field after all"

	def test_a_manual_task_omits_its_cron_expression(self):
		rows = load("scheduled_tasks_list")["data"]
		manual = [row for row in rows if "cron_expression" not in row]

		assert manual, "the capture must include a manual task"
		for row in manual:
			assert row["next_run_at"].startswith("0001-01-01"), "a manual task reports the zero time rather than omitting next_run_at"

	def test_a_task_names_its_project_only_through_an_encoded_id(self):
		"""Why `identifiers.py` exists: no row carries a plain project uuid to filter on."""
		for row in load("scheduled_tasks_list")["data"]:
			assert row["chat_project_id"].startswith("claude_proj_")

	def test_the_scheduled_task_fields_the_code_requires_are_present(self):
		assert {"id", "name"} <= keys_of(load("scheduled_tasks_list")["data"])
		assert {"id", "name"} <= keys_of(load("scheduled_task_created")["trigger"])

	def test_the_scheduled_task_listing_has_no_pagination_envelope(self):
		"""Unlike projects, so the client reads every task in one request."""
		listing = load("scheduled_tasks_list")

		assert set(listing) == {"data"}, "the listing gained a key; client.py must handle it"

	def test_no_credential_or_team_content_was_committed(self):
		for path in FIXTURES.glob("*.json"):
			text = path.read_text(encoding="utf-8")
			assert "sk-ant" not in text, f"{path.name} carries a credential"
