"""The tools as an MCP client sees them.

`server.call_tool` exercises the real registration and schema path without any session plumbing, so these are end-to-end over the whole stack down to the fake API.
"""

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from claude_projects_mcp.client import ClaudeProjectsClient
from claude_projects_mcp.config import Settings
from claude_projects_mcp.errors import ApiError, AuthExpiredError, NotFoundError
from claude_projects_mcp.server import build_server

from .conftest import ORGANIZATION, PROJECT, call, ignore, intercept, locked_out, needs_permission_bits

pytestmark = pytest.mark.anyio


@pytest.fixture
def server(settings: Settings, client: ClaudeProjectsClient) -> MCPServer:
	return build_server(settings, client=client)


class TestRegistration:
	async def test_exposes_exactly_the_twenty_three_tools(self, server):
		tools = await server.list_tools()

		assert {tool.name for tool in tools} == {
			"list_projects",
			"get_project",
			"create_project",
			"update_project",
			"delete_project",
			"list_project_access",
			"share_project",
			"unshare_project",
			"list_documents",
			"read_document",
			"write_document",
			"rename_document",
			"delete_document",
			"pull_documents",
			"push_documents",
			"list_chats",
			"move_chat",
			"delete_chat",
			"list_scheduled_tasks",
			"get_scheduled_task",
			"create_scheduled_task",
			"update_scheduled_task",
			"delete_scheduled_task",
		}

	async def test_every_tool_is_described(self, server):
		for tool in await server.list_tools():
			assert tool.description, f"{tool.name} has no description"

	async def test_every_tool_that_needs_a_project_demands_one(self, server):
		"""There is no default project, so nothing can act on the wrong one by omission.

		A chat is addressed by its own id, so deleting one names no project, while the project that moving one demands is where it goes.
		Scheduled tasks are addressed by their own id once they exist, so most of those tools never name a project at all; `list_scheduled_tasks` is the one place a project is optional, because leaving it out widens the search rather than picking a project on the caller's behalf.
		"""
		account_wide = {"list_projects", "create_project", "delete_chat", "get_scheduled_task", "update_scheduled_task", "delete_scheduled_task"}
		project_is_a_filter = {"list_scheduled_tasks"}

		for tool in await server.list_tools():
			required = tool.input_schema.get("required") or []
			if tool.name in account_wide:
				assert "project_id" not in tool.input_schema["properties"], tool.name
			elif tool.name in project_is_a_filter:
				assert "project_id" in tool.input_schema["properties"], tool.name
				assert "project_id" not in required, tool.name
			else:
				assert "project_id" in required, tool.name

	async def test_destructive_tools_are_annotated_as_such(self, server):
		tools = {tool.name: tool for tool in await server.list_tools()}

		delete_annotations = tools["delete_document"].annotations
		assert delete_annotations is not None and delete_annotations.destructive_hint is True

		read_annotations = tools["read_document"].annotations
		assert read_annotations is not None and read_annotations.read_only_hint is True

		rename_annotations = tools["rename_document"].annotations
		assert rename_annotations is not None and rename_annotations.destructive_hint is False, "the destructive path is opt-in and backed up, like write_document's"

	async def test_the_chat_tools_are_annotated_by_what_they_do(self, server):
		annotations = {tool.name: tool.annotations for tool in await server.list_tools()}

		assert annotations["list_chats"].read_only_hint is True
		assert annotations["move_chat"].destructive_hint is True, "a move into a new-version project, or out of no project, cannot be undone from here"
		assert annotations["delete_chat"].destructive_hint is True

	async def test_the_sharing_tools_are_annotated_by_what_they_do(self, server):
		annotations = {tool.name: tool.annotations for tool in await server.list_tools()}

		assert annotations["list_project_access"].read_only_hint is True
		assert annotations["share_project"].destructive_hint is True, "the email that tells the person cannot be taken back"
		assert annotations["unshare_project"].destructive_hint is True

	async def test_sharing_says_that_it_sends_an_email_and_to_ask_first(self, server):
		"""The model has only the description to go by, and by the time the result arrives the person has been told."""
		description = {tool.name: tool.description for tool in await server.list_tools()}["share_project"]

		assert "email" in description and "confirm" in description

	async def test_the_sharing_tools_say_not_to_touch_the_users_own_access_unasked(self, server):
		"""Nothing here can tell which address is the user's, and what they lose of their own access they may not be able to give back."""
		descriptions = {tool.name: tool.description for tool in await server.list_tools()}

		assert "the user's own access" in descriptions["share_project"]
		assert "the user's own access" in descriptions["unshare_project"]

	async def test_every_tool_that_can_warn_asks_for_the_warning_to_be_relayed(self, server):
		"""The model is the only reader a tool result is guaranteed to have, so the description has to say what to do with a warning."""
		can_warn = {"delete_project", "delete_document", "list_documents", "read_document", "write_document", "rename_document", "push_documents", "move_chat", "share_project", "unshare_project", "list_scheduled_tasks", "create_scheduled_task", "update_scheduled_task", "delete_scheduled_task"}
		tools = {tool.name: tool for tool in await server.list_tools()}

		for name in can_warn:
			assert "relay" in tools[name].description.lower(), name

	async def test_deleting_a_chat_says_what_goes_with_it_and_is_not_saved(self, server):
		"""The model has only the description to warn the user from, and what it leaves out reads as saved."""
		descriptions = {tool.name: tool.description for tool in await server.list_tools()}

		assert "cloud sessions" in descriptions["delete_chat"]

	async def test_the_server_instructions_ask_for_warnings_to_be_relayed(self, server):
		assert "warning" in server.instructions and "verbatim" in server.instructions

	async def test_the_server_instructions_say_a_deletion_stops_when_an_upload_cannot_be_backed_up(self, server):
		"""The per-tool description says so too, but a model that read only the instructions would call the deletion safe and then meet an unexplained error."""
		assert "cannot be backed up" in server.instructions

	async def test_the_server_instructions_say_which_files_push_sends_as_uploads(self, server):
		"""A model that read only the instructions would otherwise keep sending people to the web UI for a PDF, or push a spreadsheet and be surprised."""
		assert "cannot write them" not in server.instructions
		description = {tool.name: tool for tool in await server.list_tools()}["push_documents"].description
		for kind in ("PDF", "PNG", "JPEG", "GIF", "WebP"):
			assert kind in server.instructions, kind
			assert kind in description, kind

		assert "an image" not in description, "the table is five kinds, not every image format, and saying otherwise sends a TIFF down the text path unannounced"
		assert "*.md" in description, "a model calling with the default pattern would otherwise take the PDFs in the folder for pushed"

	async def test_push_takes_its_patterns_as_a_list(self, server):
		"""The model reads the schema before the description, so the shape has to say a list on its own."""
		properties = {tool.name: tool for tool in await server.list_tools()}["push_documents"].input_schema["properties"]

		assert "pattern" not in properties
		assert properties["patterns"]["type"] == "array"
		assert properties["patterns"]["items"] == {"type": "string"}
		assert properties["patterns"]["default"] == ["*.md"]

	async def test_the_push_description_spells_the_argument_the_schema_has(self, server):
		"""`pattern='*'` was the advice while the argument was one string, and a call that still follows it is refused."""
		description = {tool.name: tool for tool in await server.list_tools()}["push_documents"].description

		assert "patterns=['*']" in description
		assert "pattern=" not in description


class TestProjectResolution:
	async def test_the_named_project_is_the_one_acted_on(self, api, server):
		api.add_project(ORGANIZATION, "project-2")

		result = await call(server, "list_documents", project_id="project-2")

		assert result["project_id"] == "project-2"

	async def test_an_unknown_project_is_a_tool_error(self, server):
		with pytest.raises(ToolError):
			await call(server, "list_documents", project_id="project-nope")


class TestListProjects:
	async def test_lists_projects_with_their_org(self, server):
		result = await call(server, "list_projects")

		assert result["projects"][0]["uuid"] == PROJECT
		assert result["projects"][0]["organization_uuid"] == ORGANIZATION

	async def test_includes_the_project_name(self, server):
		result = await call(server, "list_projects")

		assert result["projects"][0]["name"] == "팀 지식 베이스"


class TestListDocs:
	async def test_stats_failure_keeps_the_document_listing_with_a_warning(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")
		api.fail_once("GET", r"/kb/stats$", ApiError("claude.ai returned HTTP 502.", status=502))

		result = await call(server, "list_documents", project_id=PROJECT)

		assert [document["file_name"] for document in result["documents"]] == ["notes.md"]
		assert "knowledge" not in result
		assert "Capacity was not checked" in result["warning"]

	async def test_lists_documents(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "list_documents", project_id=PROJECT)

		assert [document["file_name"] for document in result["documents"]] == ["notes.md"]

	async def test_reports_duplicate_names(self, api, server):
		"""A crash midway through a save leaves duplicates; every listing surfaces them."""
		api.add_document(PROJECT, "notes.md", "one")
		api.add_document(PROJECT, "notes.md", "two")

		result = await call(server, "list_documents", project_id=PROJECT)

		assert result["duplicate_file_names"] == ["notes.md"]

	async def test_no_duplicates_reports_an_empty_list(self, api, server):
		uuid = api.add_document(PROJECT, "notes.md", "one")

		result = await call(server, "list_documents", project_id=PROJECT)

		assert result["duplicate_file_names"] == []
		assert result["documents"] == [
			{
				"uuid": uuid,
				"file_name": "notes.md",
				"created_at": result["documents"][0]["created_at"],
				"characters": 3,
				"estimated_token_count": 3,
			}
		]

	async def test_list_documents_past_max_capacity_warns(self, api, server):
		api.projects[PROJECT]["_max_knowledge_size"] = 100
		api.add_document(PROJECT, "big.md", "a" * 150)

		result = await call(server, "list_documents", project_id=PROJECT)

		assert "past its maximum" in result["warning"]
		assert result["knowledge"]["size"] == 150

	async def test_search_mode_alone_is_not_a_list_documents_warning(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 50
		api.projects[PROJECT]["_max_knowledge_size"] = 200
		api.add_document(PROJECT, "notes.md", "a" * 80)

		result = await call(server, "list_documents", project_id=PROJECT)

		assert result["knowledge"]["search_mode"] is True
		assert "warning" not in result

	async def test_lists_uploaded_files_beside_the_documents(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")
		uuid = api.add_upload(PROJECT, "report.pdf", b"%PDF-1.4 report", page_count=7)

		result = await call(server, "list_documents", project_id=PROJECT)

		[listed] = result["uploaded_files"]
		assert isinstance(listed.pop("created_at"), str)
		assert listed == {
			"uuid": uuid,
			"file_name": "report.pdf",
			"file_kind": "document",
			"size_bytes": len(b"%PDF-1.4 report"),
			"page_count": 7,
		}

	async def test_uploads_alone_are_not_a_warning(self, api, server):
		"""They are listed, so nothing is hidden; the knowledge size simply includes them."""
		api.add_document(PROJECT, "notes.md", "hello")
		api.add_upload(PROJECT, "report.pdf", b"%PDF-1.4 report")

		result = await call(server, "list_documents", project_id=PROJECT)

		assert "warning" not in result
		assert result["knowledge"]["size"] == len("hello") + len(b"%PDF-1.4 report")

	async def test_an_unexplained_shortfall_warns(self, api, server):
		"""The gap the real API showed on 2026-09-18: the documents do not add up to the knowledge size and nothing listed accounts for the rest."""
		api.add_document(PROJECT, "notes.md", "hello")
		api.unlisted_knowledge[PROJECT] = 5_884

		result = await call(server, "list_documents", project_id=PROJECT)

		assert result["uploaded_files"] == []
		assert "5,884" in result["warning"]
		assert "unaccounted" in result["warning"]

	async def test_a_sum_exceeding_the_reported_size_is_not_a_shortfall(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")
		api.unlisted_knowledge[PROJECT] = -2

		result = await call(server, "list_documents", project_id=PROJECT)

		assert "warning" not in result

	async def test_a_document_without_a_token_count_makes_the_sum_unknowable(self, api, server):
		api.list_includes_token_counts = False
		api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "list_documents", project_id=PROJECT)

		assert "estimated_token_count" in result["warning"]
		assert "could not be checked" in result["warning"]

	async def test_an_unavailable_files_listing_warns_and_omits_the_key(self, api, server):
		"""Absent means unknown; an empty list would claim there are none."""
		api.add_document(PROJECT, "notes.md", "hello")
		api.fail_once("GET", "/files$", NotFoundError("Not found (HTTP 404)"))

		result = await call(server, "list_documents", project_id=PROJECT)

		assert "uploaded_files" not in result
		assert "uploaded files could not be checked" in result["warning"].lower()


class TestReadDoc:
	async def test_preserves_the_api_error_detail(self, api, server):
		api.fail_once("GET", "/docs$", ApiError("claude.ai returned HTTP 400.", status=400, body='{"error":"project access denied"}'))

		with pytest.raises(ToolError, match="project access denied"):
			await call(server, "read_document", project_id=PROJECT, document="notes.md")

	@pytest.mark.parametrize("file_name", ["20261113-0930", "deadbeef-cafe"])
	async def test_reads_a_hexadecimal_file_name(self, api, server, file_name):
		uuid = api.add_document(PROJECT, file_name, "hello")

		result = await call(server, "read_document", project_id=PROJECT, document=file_name)

		assert result["uuid"] == uuid
		assert result["content"] == "hello"

	async def test_reads_by_name(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "read_document", project_id=PROJECT, document="notes.md")

		assert result["content"] == "hello"

	async def test_reads_by_uuid(self, api, server):
		uuid = api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "read_document", project_id=PROJECT, document=uuid)

		assert result["content"] == "hello"

	async def test_a_missing_document_is_a_tool_error(self, server):
		with pytest.raises(ToolError):
			await call(server, "read_document", project_id=PROJECT, document="absent.md")

	async def test_duplicates_return_the_newest_and_warn(self, api, server):
		api.add_document(PROJECT, "notes.md", "older")
		newer = api.add_document(PROJECT, "notes.md", "newer")

		result = await call(server, "read_document", project_id=PROJECT, document="notes.md")

		assert result["content"] == "newer"
		assert result["uuid"] == newer
		assert "warning" in result and result["warning"]

	async def test_a_single_document_carries_no_warning(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "read_document", project_id=PROJECT, document="notes.md")

		assert "warning" not in result


class TestWriteDoc:
	async def test_creates_a_new_document(self, api, server):
		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="hello")

		assert result["action"] == "created"
		assert api.content_of(PROJECT, "notes.md") == ["hello"]
		assert "warning" not in result

	async def test_a_name_without_an_extension_gets_a_warning(self, api, server):
		"""The web UI renders by extension, so an extension-less name silently comes out as plain text — invisible from a tool call, where nothing looks like a file."""
		result = await call(server, "write_document", project_id=PROJECT, file_name="notes", content="# hello")

		assert api.content_of(PROJECT, "notes") == ["# hello"], "the write itself still goes ahead"
		assert "extension" in result["warning"]
		assert "'notes.md'" in result["warning"]

	async def test_a_name_ending_in_a_period_is_also_extension_less(self, api, server):
		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.", content="# hello")

		assert "extension" in result["warning"]
		assert "'notes.md'" in result["warning"], "the suggestion must not double the period"

	async def test_a_warning_leads_the_result(self, api, server):
		"""First is where it gets read — after the success fields, everything already looks fine."""
		result = await call(server, "write_document", project_id=PROJECT, file_name="notes", content="# hello")

		assert next(iter(result)) == "warning"

	async def test_refuses_to_replace_without_overwrite(self, api, server):
		api.add_document(PROJECT, "notes.md", "precious")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="new")

		assert "overwrite" in str(exception_info.value)
		assert api.content_of(PROJECT, "notes.md") == ["precious"]

	async def test_replaces_when_overwrite_is_given(self, api, server):
		api.add_document(PROJECT, "notes.md", "old")

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="new", overwrite=True)

		assert result["action"] == "replaced"
		assert api.content_of(PROJECT, "notes.md") == ["new"]

	async def test_the_replaced_content_is_backed_up(self, api, server, tmp_path):
		api.add_document(PROJECT, "notes.md", "the old text")

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="new", overwrite=True)

		backup = tmp_path / "trash"
		written = [path for path in backup.rglob("*") if path.is_file()]
		assert len(written) == 1
		assert written[0].read_text(encoding="utf-8") == "the old text"
		assert result["backup_path"] == str(written[0])

	async def test_a_stale_expected_uuid_refuses_the_write(self, api, server):
		api.add_document(PROJECT, "notes.md", "a teammate saved this")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="mine", overwrite=True, expected_uuid="stale")

		assert "re-read" in str(exception_info.value)
		assert api.content_of(PROJECT, "notes.md") == ["a teammate saved this"]

	async def test_write_fits_carries_knowledge(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 500
		api.projects[PROJECT]["_max_knowledge_size"] = 2000

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="hello")

		assert result["action"] == "created"
		assert result["knowledge"] == {
			"size": 5,
			"search_threshold": 500,
			"max_size": 2000,
			"search_mode": False,
		}

	async def test_write_crossing_threshold_is_refused_and_rolled_back(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 100
		api.add_document(PROJECT, "cand1.md", "a" * 80)
		api.add_document(PROJECT, "cand2.md", "b" * 10)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="new.md", content="c" * 30)

		message = str(exception_info.value)
		assert "search threshold" in message
		assert "'cand1.md'" in message
		assert api.content_of(PROJECT, "new.md") == []
		assert any(method == "DELETE" and f"/organizations/{ORGANIZATION}/projects/{PROJECT}/docs/" in path for method, path in api.log)

	async def test_write_crossing_threshold_with_allow_search_mode(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 100

		result = await call(server, "write_document", project_id=PROJECT, file_name="new.md", content="a" * 120, allow_search_mode=True)

		assert result["action"] == "created"
		assert result["knowledge"]["search_mode"] is True
		assert "search mode" in result["warning"]

	async def test_write_crossing_cap_with_allow_search_mode_still_refused(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 100
		api.projects[PROJECT]["_max_knowledge_size"] = 150

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="new.md", content="a" * 200, allow_search_mode=True)

		assert "maximum" in str(exception_info.value)

	async def test_shrinking_overwrite_in_project_already_over_cap_is_admitted(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 50
		api.projects[PROJECT]["_max_knowledge_size"] = 100
		api.add_document(PROJECT, "notes.md", "a" * 150)

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="a" * 20, overwrite=True)

		assert result["action"] == "replaced"
		assert api.content_of(PROJECT, "notes.md") == ["a" * 20]
		assert "warning" not in result

	async def test_502_on_kb_stats_succeeds_and_warns(self, api, server):
		api.add_document(PROJECT, "notes.md", "old content")
		api.fail_once("GET", r"/kb/stats$", ApiError("claude.ai returned HTTP 502.", status=502))

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="new longer content", overwrite=True)

		assert result["action"] == "replaced"
		assert "knowledge" not in result
		assert "Capacity was not checked" in result["warning"]
		assert api.content_of(PROJECT, "notes.md") == ["new longer content"]

	async def test_write_crossing_threshold_refusal_candidate_ordering(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 100
		api.add_document(PROJECT, "dup.md", "a" * 10)
		api.add_document(PROJECT, "dup.md", "a" * 10)
		api.add_document(PROJECT, "large.md", "b" * 50)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="new.md", content="c" * 80)

		message = str(exception_info.value)
		duplicate_index = message.find("dup.md")
		large_index = message.find("large.md")
		assert duplicate_index != -1 and large_index != -1
		assert duplicate_index < large_index

	async def test_small_growing_write_in_project_already_in_search_mode(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 50
		api.add_document(PROJECT, "big.md", "a" * 60)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="small.md", content="hello")

		assert "already past" in str(exception_info.value)

	async def test_growing_overwrite_in_project_already_past_search_threshold_reports_net_growth(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 50
		api.add_document(PROJECT, "seed.md", "s" * 20)
		api.add_document(PROJECT, "big.md", "b" * 40)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="big.md", content="B" * 45, overwrite=True)

		message = str(exception_info.value)
		assert "The project is already past its search threshold (60 of 50 tokens), and writing 'big.md' (45 tokens) would add 5 more, net of the 40 tokens it replaces." in message
		assert api.content_of(PROJECT, "big.md") == ["b" * 40]

	async def test_growing_overwrite_in_project_already_past_maximum_reports_net_growth(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 20
		api.projects[PROJECT]["_max_knowledge_size"] = 50
		api.add_document(PROJECT, "seed.md", "s" * 20)
		api.add_document(PROJECT, "big.md", "b" * 40)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="big.md", content="B" * 45, overwrite=True)

		message = str(exception_info.value)
		assert "The project is already past its maximum (60 of 50 tokens), and writing 'big.md' (45 tokens) would add 5 more, net of the 40 tokens it replaces." in message
		assert api.content_of(PROJECT, "big.md") == ["b" * 40]

	async def test_a_refusal_names_the_upload_that_fills_the_project(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 100
		api.add_upload(PROJECT, "handbook.pdf", b"%PDF" + b"x" * 996, page_count=12, token_count=95)

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="new.md", content="c" * 10)

		message = str(exception_info.value)
		assert "Writing 'new.md' (10 tokens) would push the project past its search threshold: 105 of 100 tokens, 5 over." in message
		assert "There is no other document to compact; shrink this content. The files listing shows an uploaded file, which counts toward the project's size but can be deleted outright only in the web UI: 'handbook.pdf' (1,000 bytes, 12 pages)." in message
		assert api.content_of(PROJECT, "new.md") == []

	async def test_a_refusal_says_when_the_uploads_could_not_be_listed(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 100
		api.add_upload(PROJECT, "handbook.pdf", b"%PDF" + b"x" * 996, page_count=12, token_count=95)
		api.fail_once("GET", r"/files$", ApiError("claude.ai returned HTTP 502.", status=502))

		with pytest.raises(ToolError) as exception_info:
			await call(server, "write_document", project_id=PROJECT, file_name="new.md", content="c" * 10)

		message = str(exception_info.value)
		assert "would push the project past its search threshold" in message
		assert "The project's uploaded files could not be listed, so any that take up room are not named here." in message

	async def test_rollback_delete_fails_reports_done_with_warning(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = 50
		existing_uuid = api.add_document(PROJECT, "notes.md", "a" * 40)
		api.fail_once("DELETE", r"/docs/[^/]+$", ApiError("500", status=500))

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="a" * 60, overwrite=True)

		warning = result["warning"]
		assert "could not be undone" in warning
		assert existing_uuid in warning
		assert result["uuid"] in warning
		assert len(api.documents[PROJECT]) == 2

	async def test_kb_stats_404_warns_capacity_not_checked(self, api, server):
		api.projects[PROJECT]["_search_threshold"] = None
		api.projects[PROJECT]["_max_knowledge_size"] = None

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="hello")

		assert "knowledge" not in result
		assert "Capacity was not checked" in result["warning"]

	async def test_a_created_document_without_a_token_count_warns_capacity_not_checked(self, api, server):
		"""The knowledge size is reported here, so the warning cannot lay the blame on it alone."""
		api.list_includes_token_counts = False

		result = await call(server, "write_document", project_id=PROJECT, file_name="notes.md", content="hello")

		assert "knowledge" not in result
		assert "Capacity was not checked" in result["warning"]
		assert "no token count for the new document" in result["warning"]


class TestRenameDocument:
	@pytest.mark.parametrize("file_name", ["20261113-0930", "deadbeef-cafe"])
	async def test_renames_a_hexadecimal_file_name(self, api, server, file_name):
		api.add_document(PROJECT, file_name, "hello")

		await call(server, "rename_document", project_id=PROJECT, document=file_name, new_file_name="notes.md")

		assert api.document_names(PROJECT) == ["notes.md"]
		assert api.content_of(PROJECT, "notes.md") == ["hello"]

	async def test_renames_a_document(self, api, server):
		uuid = api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "rename_document", project_id=PROJECT, document="notes.md", new_file_name="plan.md")

		assert api.document_names(PROJECT) == ["plan.md"]
		assert api.content_of(PROJECT, "plan.md") == ["hello"]
		assert result["old_uuid"] == uuid
		assert result["new_file_name"] == "plan.md"
		assert "warning" not in result

	async def test_a_new_name_without_an_extension_gets_a_warning(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "rename_document", project_id=PROJECT, document="notes.md", new_file_name="plan")

		assert api.document_names(PROJECT) == ["plan"], "the rename itself still goes ahead"
		assert "extension" in result["warning"]
		assert "'plan.md'" in result["warning"]

	async def test_the_source_is_backed_up(self, api, server, tmp_path):
		api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "rename_document", project_id=PROJECT, document="notes.md", new_file_name="plan.md")

		written = [path for path in (tmp_path / "trash").rglob("*") if path.is_file()]
		assert len(written) == 1
		assert written[0].read_text(encoding="utf-8") == "hello"
		assert result["backup_paths"] == [str(written[0])]

	async def test_a_taken_name_is_a_tool_error_naming_the_occupant(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")
		occupant = api.add_document(PROJECT, "plan.md", "occupied")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "rename_document", project_id=PROJECT, document="notes.md", new_file_name="plan.md")

		message = str(exception_info.value)
		assert occupant in message and "overwrite" in message

	async def test_overwrite_replaces_the_occupant(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")
		api.add_document(PROJECT, "plan.md", "doomed")

		result = await call(server, "rename_document", project_id=PROJECT, document="notes.md", new_file_name="plan.md", overwrite=True)

		assert api.content_of(PROJECT, "plan.md") == ["hello"]
		assert len(result["replaced_uuids"]) == 1

	async def test_renaming_to_the_same_name_is_a_tool_error(self, api, server):
		uuid = api.add_document(PROJECT, "notes.md", "hello")

		with pytest.raises(ToolError, match="already named"):
			await call(server, "rename_document", project_id=PROJECT, document=uuid, new_file_name="notes.md")

		assert api.document_names(PROJECT) == ["notes.md"]

	async def test_an_ambiguous_source_is_a_tool_error_listing_the_candidates(self, api, server):
		first = api.add_document(PROJECT, "notes.md", "one")
		second = api.add_document(PROJECT, "notes.md", "two")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "rename_document", project_id=PROJECT, document="notes.md", new_file_name="plan.md")

		message = str(exception_info.value)
		assert first in message and second in message

	async def test_a_missing_source_is_a_tool_error(self, server):
		with pytest.raises(ToolError, match="absent.md"):
			await call(server, "rename_document", project_id=PROJECT, document="absent.md", new_file_name="plan.md")


class TestDeleteDoc:
	async def test_reports_a_document_deleted_by_someone_else(self, api, client, server, monkeypatch):
		uuid = api.add_document(PROJECT, "notes.md", "back this up")
		delete = client.delete_document

		def delete_after_teammate(project_id, document_id):
			delete(project_id, document_id)
			return delete(project_id, document_id)

		monkeypatch.setattr(client, "delete_document", delete_after_teammate)

		result = await call(server, "delete_document", project_id=PROJECT, document="notes.md")

		assert result["deleted"] == []
		assert result["already_gone"] == [{"uuid": uuid, "file_name": "notes.md"}]
		assert "already gone" in result["warning"]
		assert Path(result["backup_path"]).read_text(encoding="utf-8") == "back this up"
		assert api.document_names(PROJECT) == []

	@pytest.mark.parametrize("file_name", ["20261113-0930", "deadbeef-cafe"])
	async def test_deletes_a_hexadecimal_file_name(self, api, server, file_name):
		uuid = api.add_document(PROJECT, file_name, "hello")

		result = await call(server, "delete_document", project_id=PROJECT, document=file_name)

		assert api.document_names(PROJECT) == []
		assert result["deleted"][0]["uuid"] == uuid

	async def test_deletes_by_uuid(self, api, server):
		uuid = api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "delete_document", project_id=PROJECT, document=uuid)

		assert api.document_names(PROJECT) == []
		assert result["deleted"][0]["uuid"] == uuid

	async def test_deletes_by_unambiguous_name(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")

		await call(server, "delete_document", project_id=PROJECT, document="notes.md")

		assert api.document_names(PROJECT) == []

	async def test_backs_up_before_deleting(self, api, server, tmp_path):
		api.add_document(PROJECT, "notes.md", "about to vanish")

		result = await call(server, "delete_document", project_id=PROJECT, document="notes.md")

		written = [path for path in (tmp_path / "trash").rglob("*") if path.is_file()]
		assert written[0].read_text(encoding="utf-8") == "about to vanish"
		assert result["backup_path"] == str(written[0])

	async def test_an_ambiguous_name_refuses_and_lists_the_candidates(self, api, server):
		"""Deleting is the most dangerous tool; it must not guess."""
		first = api.add_document(PROJECT, "notes.md", "one")
		second = api.add_document(PROJECT, "notes.md", "two")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_document", project_id=PROJECT, document="notes.md")

		message = str(exception_info.value)
		assert first in message and second in message
		assert len(api.document_names(PROJECT)) == 2

	async def test_a_missing_document_is_a_tool_error(self, server):
		with pytest.raises(ToolError):
			await call(server, "delete_document", project_id=PROJECT, document="absent.md")


class TestPullDocs:
	async def test_writes_files_and_summarizes(self, api, server, tmp_path):
		api.add_document(PROJECT, "notes.md", "hello")
		destination = tmp_path / "out"

		result = await call(server, "pull_documents", project_id=PROJECT, destination_directory=str(destination))

		assert (destination / "notes.md").read_text(encoding="utf-8") == "hello"
		assert result["summary"] == {"written": 1}

	async def test_reports_per_file_results(self, api, server, tmp_path):
		api.add_document(PROJECT, "notes.md", "hello")

		result = await call(server, "pull_documents", project_id=PROJECT, destination_directory=str(tmp_path / "out"))

		assert result["results"][0]["file_name"] == "notes.md"
		assert result["results"][0]["status"] == "written"

	async def test_reports_uploads_with_their_kind(self, api, server, tmp_path):
		api.add_document(PROJECT, "notes.md", "hello")
		api.add_upload(PROJECT, "report.pdf", b"%PDF-1.4 report")
		destination = tmp_path / "out"

		result = await call(server, "pull_documents", project_id=PROJECT, destination_directory=str(destination))

		assert {row["file_name"]: row["kind"] for row in result["results"]} == {"notes.md": "document", "report.pdf": "upload"}
		assert (destination / "report.pdf").read_bytes() == b"%PDF-1.4 report"
		assert result["summary"] == {"written": 2}


class TestPushDocs:
	async def test_uploads_and_summarizes(self, api, server, tmp_path):
		(tmp_path / "notes.md").write_text("hello", encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path))

		assert api.content_of(PROJECT, "notes.md") == ["hello"]
		assert result["summary"] == {"created": 1}

	async def test_dry_run_changes_nothing(self, api, server, tmp_path):
		(tmp_path / "notes.md").write_text("hello", encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), dry_run=True)

		assert api.document_names(PROJECT) == []
		assert result["summary"] == {"created": 1}

	async def test_overwriting_backs_up_the_replaced_content(self, api, server, tmp_path):
		"""The backup callable reaches push() through PushOptions, and nothing else covers that wire end to end."""

		api.add_document(PROJECT, "notes.md", "the old text")
		source = tmp_path / "docs"
		source.mkdir()
		(source / "notes.md").write_text("the new text", encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(source), overwrite=True)

		assert result["summary"] == {"replaced": 1}
		assert api.content_of(PROJECT, "notes.md") == ["the new text"]

		written = [path for path in (tmp_path / "trash").rglob("*") if path.is_file()]
		assert len(written) == 1
		assert written[0].read_text(encoding="utf-8") == "the old text"

	async def test_a_replaced_upload_is_backed_up_as_bytes(self, api, server, tmp_path):
		"""The bytes backup reaches push() through PushOptions, and nothing else covers that wire end to end."""
		api.add_upload(PROJECT, "report.pdf", b"%PDF the old bytes")
		source = tmp_path / "docs"
		source.mkdir()
		(source / "report.pdf").write_bytes(b"%PDF the new bytes")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(source), patterns=["*.pdf"], overwrite=True)

		assert result["summary"] == {"replaced": 1}
		[row] = result["results"]
		assert row["kind"] == "upload"
		written = [path for path in (tmp_path / "trash").rglob("*") if path.is_file()]
		assert len(written) == 1
		assert written[0].read_bytes() == b"%PDF the old bytes"
		assert row["backup_path"] == str(written[0])
		[upload] = api.uploads[PROJECT]
		assert upload["_data"] == b"%PDF the new bytes"

	async def test_a_missing_directory_is_a_tool_error(self, server, tmp_path):
		with pytest.raises(ToolError) as exception_info:
			await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path / "nope"))

		assert "nope" in str(exception_info.value)

	@needs_permission_bits
	async def test_a_folder_it_cannot_read_is_a_tool_error_naming_it(self, api, server, tmp_path):
		"""Left to the SDK, the error would reach the model as a bare "Error executing tool" with nothing to act on."""
		source = tmp_path / "locked"
		source.mkdir()
		(source / "notes.md").write_text("hello", encoding="utf-8")

		with locked_out(source, 0o000), pytest.raises(ToolError) as exception_info:
			await call(server, "push_documents", project_id=PROJECT, source_directory=str(source))

		assert repr(str(source)) in str(exception_info.value)
		assert api.document_names(PROJECT) == []

	@pytest.mark.parametrize("pattern", ["", ".", "/somewhere/*.md", "**/*.md"])
	async def test_a_bad_pattern_is_a_tool_error_naming_it(self, server, tmp_path, pattern):
		"""The model chose the pattern, so the answer has to be one it can act on rather than an internal error."""
		(tmp_path / "notes.md").write_text("hello", encoding="utf-8")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), patterns=[pattern])

		assert repr(pattern) in str(exception_info.value)

	async def test_no_patterns_at_all_is_a_tool_error(self, server, tmp_path):
		with pytest.raises(ToolError) as exception_info:
			await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), patterns=[])

		assert "empty" in str(exception_info.value)

	async def test_the_retired_pattern_argument_is_refused_by_name(self, api, server, tmp_path):
		"""Left to the SDK, an argument the schema lacks is dropped without a word, and the default `*.md` would then send the Markdown nobody asked for in place of the PDFs somebody did."""
		(tmp_path / "notes.md").write_text("hello", encoding="utf-8")
		(tmp_path / "report.pdf").write_bytes(b"%PDF report")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), pattern="*.pdf")

		assert "patterns=['*.pdf']" in str(exception_info.value)
		assert api.document_names(PROJECT) == []

	async def test_several_patterns_go_up_in_one_push(self, api, server, tmp_path):
		(tmp_path / "a.md").write_text("hello", encoding="utf-8")
		(tmp_path / "b.pdf").write_bytes(b"%PDF b")
		(tmp_path / "c.txt").write_text("nope", encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), patterns=["*.md", "*.pdf"])

		assert {row["file_name"]: row["kind"] for row in result["results"]} == {"a.md": "document", "b.pdf": "upload"}
		assert result["summary"] == {"created": 2}
		assert "warning" not in result

	async def test_an_unmatched_pattern_is_lifted_into_warning(self, api, server, tmp_path):
		"""The row says so too, but the model is told to relay `warning`, and a mistyped pattern is what the user has to hear about."""
		(tmp_path / "a.md").write_text("hello", encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), patterns=["*.md", "*.pfd"])

		assert result["summary"] == {"unmatched_pattern": 1, "created": 1}
		assert repr("*.pfd") in result["warning"]
		assert {row["file_name"]: row["kind"] for row in result["results"]} == {"*.pfd": "pattern", "a.md": "document"}

	async def test_a_dry_run_without_stats_lifts_the_caveat_into_warning(self, api, server, tmp_path):
		"""Every row says the stop was not previewed, but the model is told to relay `warning`, so the caveat has to be there too."""
		api.projects[PROJECT]["_search_threshold"] = None
		(tmp_path / "a.md").write_text("a" * 10, encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), dry_run=True)

		assert result["summary"] == {"created": 1}
		assert "not previewed" in result["warning"]

	async def test_a_dry_run_lifts_the_projected_refusal_into_warning(self, api, server, tmp_path):
		api.projects[PROJECT]["_search_threshold"] = 50
		api.add_document(PROJECT, "seed.md", "s" * 10)
		(tmp_path / "a.md").write_text("a" * 10, encoding="utf-8")
		(tmp_path / "b.md").write_text("b" * 100, encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), dry_run=True)

		assert result["summary"] == {"created": 1, "refused_full": 1}
		assert "dry run" in result["warning"]
		assert api.document_names(PROJECT) == ["seed.md"]

	async def test_every_distinct_warning_in_a_push_is_relayed_once(self, api, server, tmp_path):
		"""Relaying only the first row's warning would let a dry run's note about an upload hide the refusal after it."""
		api.projects[PROJECT]["_search_threshold"] = 50
		api.add_document(PROJECT, "seed.md", "s" * 10)
		(tmp_path / "a.pdf").write_bytes(b"%PDF a")
		(tmp_path / "b.pdf").write_bytes(b"%PDF b")
		(tmp_path / "c.md").write_text("c" * 100, encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path), patterns=["*"], dry_run=True)

		assert result["summary"] == {"created": 2, "refused_full": 1}
		assert result["warning"].count("not previewed") == 1
		assert "search threshold" in result["warning"]

	async def test_push_documents_lifts_refusal_into_warning(self, api, server, tmp_path):
		api.projects[PROJECT]["_search_threshold"] = 50
		(tmp_path / "a.md").write_text("a" * 10, encoding="utf-8")
		(tmp_path / "b.md").write_text("b" * 100, encoding="utf-8")

		result = await call(server, "push_documents", project_id=PROJECT, source_directory=str(tmp_path))

		assert "warning" in result
		assert "search threshold" in result["warning"]


class TestProjectTools:
	async def test_creates_a_project(self, api, server):
		result = await call(server, "create_project", name="Nový projekt", description="shared notes")

		assert result["uuid"] in api.projects
		assert result["name"] == "Nový projekt"

	async def test_creates_a_project_with_instructions(self, server):
		result = await call(server, "create_project", name="Guided", instructions="Answer in Korean.")

		assert result["instructions"] == "Answer in Korean."

	async def test_a_new_project_can_be_private(self, server):
		assert (await call(server, "create_project", name="Mine", is_private=True))["is_private"] is True

	async def test_reads_one_project_including_its_instructions(self, api, server):
		api.projects[PROJECT]["prompt_template"] = "Be brief."

		result = await call(server, "get_project", project_id=PROJECT)

		assert result["uuid"] == PROJECT
		assert result["instructions"] == "Be brief."
		assert result["organization_uuid"] == ORGANIZATION

	async def test_renames_a_project(self, api, server):
		result = await call(server, "update_project", project_id=PROJECT, name="Renamed")

		assert api.projects[PROJECT]["name"] == "Renamed"
		assert result["name"] == "Renamed"

	async def test_updating_nothing_says_what_to_pass(self, server):
		with pytest.raises(ToolError) as exception_info:
			await call(server, "update_project", project_id=PROJECT)

		message = str(exception_info.value)
		assert "name" in message and "description" in message and "instructions" in message

	async def test_deleting_needs_the_name_typed_back(self, api, server):
		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="wrong")

		assert PROJECT in api.projects, "a mistyped confirmation must change nothing"
		assert "팀 지식 베이스" in str(exception_info.value), "should quote the name it wanted"

		warning = "Deleting this project permanently deletes its chats, instructions, and description. The local backup holds only its documents and uploaded files."
		description = next(tool.description for tool in await server.list_tools() if tool.name == "delete_project")
		assert warning in description.split("confirm_name", 1)[0]
		assert warning in str(exception_info.value).split("confirm_name=", 1)[0]

	async def test_deletes_the_project_when_the_name_matches(self, api, server):
		result = await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT not in api.projects
		assert result["deleted"]["uuid"] == PROJECT

	async def test_reports_a_project_deleted_by_someone_else(self, api, client, server, monkeypatch):
		api.add_document(PROJECT, "notes.md", "back this up")
		delete = client.delete_project

		def delete_after_teammate(project_id):
			delete(project_id)
			return delete(project_id)

		monkeypatch.setattr(client, "delete_project", delete_after_teammate)

		result = await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert result["deleted"] is None
		assert result["already_gone"]["uuid"] == PROJECT
		assert "already gone" in result["warning"]
		assert [Path(path).read_text(encoding="utf-8") for path in result["backup_paths"]] == ["back this up"]
		assert PROJECT not in api.projects

	async def test_a_refused_deletion_is_not_reported_as_done(self, api, server):
		"""An account that loses its access while the documents are being copied is refused, and no longer finds the project on its list."""

		def react(carry_out):
			del api.projects[PROJECT]
			raise AuthExpiredError("claude.ai rejected the session key (HTTP 403).")

		intercept(api, "DELETE", react)

		result = await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert result["deleted"] is None
		assert "can no longer see it" in result["warning"]
		assert "This call deleted nothing" in result["warning"]

	async def test_a_deletion_that_did_nothing_is_an_error_that_says_where_the_copies_are(self, api, server, tmp_path):
		"""The project may turn out to be gone after all, and nothing else would say where its documents are by then."""
		api.add_document(PROJECT, "notes.md", "hello")
		ignore(api, "DELETE")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		[copy] = (tmp_path / "trash").rglob("*notes.md")
		assert "still listed" in str(exception_info.value)
		assert str(copy.parent) in str(exception_info.value)

	async def test_a_failed_deletion_of_an_empty_project_speaks_of_no_copies(self, api, server):
		ignore(api, "DELETE")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert "still listed" in str(exception_info.value)
		assert "copied" not in str(exception_info.value)

	async def test_every_document_is_backed_up_before_the_project_goes(self, api, server, tmp_path):
		api.add_document(PROJECT, "notes.md", "hello")
		api.add_document(PROJECT, "plan.md", "later")

		result = await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		saved = {Path(path).read_text(encoding="utf-8") for path in result["backup_paths"]}
		assert saved == {"hello", "later"}

	async def test_a_failed_backup_leaves_the_project_standing(self, api, server):
		"""The backup is the precondition for deleting, not a courtesy afterwards."""
		api.add_document(PROJECT, "notes.md", "hello")
		api.fail_once("GET", "/docs$", ApiError("claude.ai returned HTTP 500.", status=500))

		with pytest.raises(ToolError):
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects

	async def test_an_empty_project_deletes_without_backups(self, api, server):
		result = await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert result["backup_paths"] == []
		assert PROJECT not in api.projects
		assert "warning" not in result

	async def test_uploads_are_backed_up_as_bytes_before_the_project_goes(self, api, server):
		api.add_document(PROJECT, "notes.md", "hello")
		api.add_upload(PROJECT, "report.pdf", b"%PDF-1.4 report")

		result = await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		saved = {Path(path).read_bytes() for path in result["backup_paths"]}
		assert saved == {b"hello", b"%PDF-1.4 report"}
		assert PROJECT not in api.projects

	async def test_a_failed_upload_download_leaves_the_project_standing(self, api, server):
		api.add_upload(PROJECT, "report.pdf", b"%PDF-1.4 report")
		api.fail_once("GET", "/document_pdf$", ApiError("claude.ai returned HTTP 500.", status=500))

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects
		assert "report.pdf" in str(exception_info.value)

	async def test_a_failed_files_listing_leaves_the_project_standing_and_says_so(self, api, server):
		"""The bare transport error would read as a problem with the project; the message has to say what stopped and that nothing was deleted."""
		api.fail_once("GET", "/files$", ApiError("claude.ai returned HTTP 500.", status=500))

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects
		assert "uploaded files" in str(exception_info.value)
		assert "nothing was deleted" in str(exception_info.value)

	async def test_a_missing_files_endpoint_leaves_the_project_standing(self, api, server):
		"""A 404 there is unexplained, not permission: the endpoint answers an empty array for a project with no uploads, so nothing may be deleted on it."""
		api.add_document(PROJECT, "notes.md", "hello")
		api.fail_once("GET", "/files$", NotFoundError("Not found (HTTP 404)"))

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects
		assert "nothing was deleted" in str(exception_info.value)

	async def test_an_upload_with_no_original_leaves_the_project_standing_and_points_at_the_web_ui(self, api, server):
		"""An image offers only a preview, which is no backup of the file, so the project has to be dealt with where the file can be seen."""
		api.add_upload(PROJECT, "photo.png", b"png bytes", file_kind="image")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects
		assert "photo.png" in str(exception_info.value)
		assert "web UI" in str(exception_info.value)

	async def test_an_upload_whose_size_is_unknown_leaves_the_project_standing(self, api, server):
		"""Without size_bytes nothing can confirm the backup is the whole file, and an unverifiable backup is no backup on the one path that cannot be undone."""
		api.list_includes_sizes = False
		api.add_upload(PROJECT, "report.pdf", b"%PDF-1.4 report")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects
		assert "report.pdf" in str(exception_info.value)
		assert "nothing was deleted" in str(exception_info.value)

	async def test_an_unverifiable_upload_stops_the_deletion_before_any_backup_is_written(self, api, server, tmp_path):
		"""The store is append-only, so a refusal after the documents were copied would leave a fresh orphan set on every retry."""
		api.list_includes_sizes = False
		api.add_document(PROJECT, "notes.md", "hello")
		api.add_upload(PROJECT, "report.pdf", b"%PDF-1.4 report")

		with pytest.raises(ToolError):
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects
		assert not list((tmp_path / "trash").rglob("*")), "nothing may be written before the uploads are known to be backable"

	async def test_an_upload_with_no_original_is_named_as_such_even_without_a_size(self, api, server):
		"""Both checks fail for an image the listing gives no size for; the missing original is the reason the tool description promises."""
		api.list_includes_sizes = False
		api.add_upload(PROJECT, "photo.png", b"png bytes", file_kind="image")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert "no downloadable original" in str(exception_info.value)

	async def test_an_upload_listed_at_zero_bytes_stops_the_deletion(self, api, server):
		"""A size of zero verifies nothing, since no file has zero bytes; on the one path that cannot be undone that is as good as no size."""
		api.add_upload(PROJECT, "empty.pdf", b"")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert PROJECT in api.projects
		assert "empty.pdf" in str(exception_info.value)
		assert "nothing was deleted" in str(exception_info.value)

	async def test_an_upload_added_while_the_documents_are_backed_up_is_backed_up_too(self, api, server):
		"""Checking the uploads before any backup is written must not mean deleting from a list that went stale while the documents were copied."""
		api.add_document(PROJECT, "notes.md", "hello")
		listing = api.request

		def request_and_then_upload(method, path, **arguments):
			response = listing(method, path, **arguments)
			if path.endswith("/docs"):
				api.add_upload(PROJECT, "late.pdf", b"%PDF late")

			return response

		api.request = request_and_then_upload

		result = await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		saved = {Path(path).read_bytes() for path in result["backup_paths"]}
		assert b"%PDF late" in saved
		assert PROJECT not in api.projects

	async def test_every_unbackable_upload_is_named_in_one_refusal(self, api, server):
		"""One attempt per offending file would cost a full round trip each; the listing already shows them all."""
		api.add_upload(PROJECT, "photo.png", b"png bytes", file_kind="image")
		api.add_upload(PROJECT, "diagram.png", b"more png bytes", file_kind="image")

		with pytest.raises(ToolError) as exception_info:
			await call(server, "delete_project", project_id=PROJECT, confirm_name="팀 지식 베이스")

		assert "photo.png" in str(exception_info.value)
		assert "diagram.png" in str(exception_info.value)

	async def test_listed_projects_report_their_privacy(self, server):
		listed = (await call(server, "list_projects"))["projects"]

		assert all("is_private" in project for project in listed)


class TestErrorTranslation:
	async def test_an_expired_session_says_how_to_recover(self, api, server):
		api.fail_once("GET", "/organizations$", AuthExpiredError("claude.ai rejected the session key. Copy a fresh sessionKey cookie."))

		with pytest.raises(ToolError) as exception_info:
			await call(server, "list_projects")

		assert "sessionKey" in str(exception_info.value)
