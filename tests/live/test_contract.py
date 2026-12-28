"""The canary for an undocumented API.

Skipped unless CLAUDE_PROJECTS_LIVE_TESTS=1.
On an account in more than one organization, CLAUDE_PROJECTS_LIVE_ORGANIZATION_ID also has to name the one the throwaway projects go in.
Run it by hand when something breaks: it is the fastest way to tell "claude.ai changed" apart from "we have a bug", because it exercises the real endpoints end to end and nothing else in the suite touches the network.

The document, project, and upload it creates have unmistakable names and are deleted in finally blocks, so a failure mid-test leaves at most one obvious stray behind.
The one thing it deletes without having created it is a chat titled `__claude_projects_mcp_contract_test_chat__`, if a project holds one.
"""

import json
import os
import struct
import zlib
from collections.abc import Callable

import pytest

from claude_projects_mcp.client import ClaudeProjectsClient, OutgoingFile
from claude_projects_mcp.config import Settings, load_env_file
from claude_projects_mcp.errors import ConfigError, NotFoundError
from claude_projects_mcp.models import Chat, Project, UploadedFile
from claude_projects_mcp.transport import CurlCffiTransport

pytestmark = pytest.mark.live

CONTRACT_DOCUMENT = "__claude_projects_mcp_contract_test__.md"
CONTRACT_PROJECT = "__claude_projects_mcp_contract_test_project__"
DOCUMENT_HOST_PROJECT = "__claude_projects_mcp_contract_test_docs__"
CONTRACT_TASK = "__claude_projects_mcp_contract_test_task__"
CONTRACT_UPLOAD = "__claude_projects_mcp_contract_test__.png"
CONTRACT_CHAT = "__claude_projects_mcp_contract_test_chat__"
CHAT_HOST_PROJECT = "__claude_projects_mcp_contract_test_chats__"

LIVE_ORGANIZATION_VARIABLE = "CLAUDE_PROJECTS_LIVE_ORGANIZATION_ID"

# Monday at midnight UTC: days away whatever day this runs, so a task deleted moments later can never have fired.
CONTRACT_CRON = "0 0 * * 1"

skip_unless_live = pytest.mark.skipif(
	os.environ.get("CLAUDE_PROJECTS_LIVE_TESTS") != "1",
	reason="set CLAUDE_PROJECTS_LIVE_TESTS=1 (and CLAUDE_PROJECTS_SESSION_KEY) to hit the real API",
)


@pytest.fixture(scope="module")
def settings():
	# Same source the server itself uses, so running this proves the real configuration works rather than a separately exported one.
	load_env_file()
	return Settings.from_env(os.environ)


@pytest.fixture(scope="module")
def transport(settings):
	"""One connection for the whole module, like a running server has.

	A transport per test opens a new TLS connection each time, and a burst of those from one address gets challenged by Cloudflare often enough to make the suite flaky.
	"""
	instance = CurlCffiTransport(
		settings.session_key,
		base_url=settings.base_url,
		impersonate=settings.impersonate,
	)
	yield instance
	instance.close()


@pytest.fixture(scope="module")
def organization_id(settings):
	"""Where the throwaway projects are created, or None to leave it to the client, which picks an account's only organization and refuses to guess between several.

	Read after `settings`, which loads `.env`, so the variable can live there beside the session key.
	Whitespace around the value is dropped and a blank one counts as unset, as in the server's own settings, so neither goes out as part of an organization uuid.
	"""
	return os.environ.get(LIVE_ORGANIZATION_VARIABLE, "").strip() or None


@pytest.fixture
def client(transport):
	# The client is per-test even though the connection is not, so one test's cached organization lookups cannot make another test pass.
	return ClaudeProjectsClient(transport)


@pytest.fixture
def project(client, organization_id):
	"""A throwaway private project, so the document tests never touch the team's own.

	It used to borrow a project named in the environment, which meant running the suite wrote into a real shared one.
	Now that projects can be created, there is no reason to.
	"""
	created = _create_private_project(client, organization_id, DOCUMENT_HOST_PROJECT)
	yield created.uuid
	client.delete_project(created.uuid)


@skip_unless_live
def test_the_account_has_a_chat_capable_org(client):
	"""If this fails with CloudflareBlockedError, upgrade curl_cffi."""
	assert client.list_organizations(), "no chat-capable organization on this account"


@skip_unless_live
def test_cowork_projects_are_classic_projects(client):
	"""The assumption the whole design rests on.

	Deliberately checks the account's own projects rather than one this suite created: the point is that the projects made in Cowork's UI are reachable at /organizations/{organization}/projects, which a self-made project could never demonstrate.
	"""
	assert client.list_projects(), "no projects visible on this account"


@skip_unless_live
def test_documents_can_be_listed(client, project):
	documents = client.list_documents(project)

	assert isinstance(documents, list)
	for document in documents:
		assert document.uuid and document.file_name


@skip_unless_live
def test_kb_stats_matches_document_token_counts(client, project):
	created = client.create_document(project, CONTRACT_DOCUMENT, "contract test content")
	try:
		stats = client.knowledge_stats(project)
		assert stats.size > 0
		assert stats.max_size > 0
		assert stats.search_threshold > 0
		assert isinstance(stats.search_mode, bool)

		documents = client.list_documents(project)
		total_tokens = sum(document.estimated_token_count for document in documents if document.estimated_token_count is not None)
		assert stats.size == total_tokens
	finally:
		client.delete_document(project, created.uuid)


@skip_unless_live
def test_a_document_round_trips(client, project):
	"""Create, read back, replace, then delete — the full write path against the real API."""
	created = None
	try:
		created = client.create_document(project, CONTRACT_DOCUMENT, "first revision")
		assert created.uuid

		fetched = client.read_document(project, CONTRACT_DOCUMENT)
		assert fetched.content == "first revision"

		result = client.replace_document(project, CONTRACT_DOCUMENT, "second revision")
		assert result.action == "replaced"
		assert client.read_document(project, CONTRACT_DOCUMENT).content == "second revision"
		created = None
	finally:
		for stray in client.find_documents_by_name(project, CONTRACT_DOCUMENT):
			client.delete_document(project, stray.uuid)

		if created is not None:
			client.delete_document(project, created.uuid)

	assert client.find_documents_by_name(project, CONTRACT_DOCUMENT) == [], "contract test left a document behind — delete it in the web UI"


@skip_unless_live
def test_a_scheduled_task_round_trips(client, project):
	"""Create, read, schedule, pause, then delete — the full task path against the real API.

	Created manual-only, so the task cannot run at all until the update gives it a cron, and that cron is days out.
	The delete is in a finally block for the same reason every other contract test's is: a stray here is a task that would eventually run on its own.
	"""
	created = None
	try:
		created = client.create_scheduled_task(project, CONTRACT_TASK, "Contract test. Do nothing.")
		assert created.id
		assert created.is_manual, "a task created without a cron must not be scheduled"
		assert created.next_run_at is None, "the zero-time sentinel must not parse as a date"
		assert created.project_uuid == project, "chat_project_id must decode back to the project it was created against"

		fetched = client.get_scheduled_task(created.id)
		assert fetched.name == CONTRACT_TASK
		assert fetched.prompt == "Contract test. Do nothing.", "the prompt must still be reachable inside job_config"

		scheduled = client.update_scheduled_task(created.id, cron_expression=CONTRACT_CRON)
		assert scheduled.cron_expression == CONTRACT_CRON
		assert scheduled.next_run_at is not None, "a scheduled task must report when it next runs"

		paused = client.update_scheduled_task(created.id, enabled=False)
		assert paused.enabled is False, "the API omits `enabled` when false; absent must not parse as active"
		assert paused.cron_expression == CONTRACT_CRON, "pausing must not discard the schedule"

		assert client.get_scheduled_task(created.id).enabled is False, "the pause must survive a re-read"
	finally:
		for stray in client.list_scheduled_tasks():
			if stray.name == CONTRACT_TASK:
				client.delete_scheduled_task(stray.id)

	assert [task for task in client.list_scheduled_tasks() if task.name == CONTRACT_TASK] == [], "contract test left a scheduled task behind — delete it in the web UI"

	if created is not None:
		assert client.delete_scheduled_task(created.id) is False, "deleting something already gone is not a failure"


@skip_unless_live
def test_a_projects_scheduled_tasks_can_be_found_by_project(client, project):
	"""The derived chat_project_id has to match what the API really reports.

	This is the one assertion the offline suite cannot make honestly: there, both sides of the comparison come from our own encoder.
	"""
	created = None
	try:
		created = client.create_scheduled_task(project, CONTRACT_TASK, "Contract test. Do nothing.")

		found = client.scheduled_tasks_for_project(project)

		assert [task.id for task in found.matched] == [created.id]
		assert found.mapping_looks_broken is False, "the chat_project_id encoding no longer matches what claude.ai sends"
	finally:
		if created is not None:
			client.delete_scheduled_task(created.id)


@skip_unless_live
def test_a_project_round_trips(client, organization_id):
	"""Create, read, update, then delete — the full project path against the real API.

	Created private, so a failure that outlives the finally block leaves a stray only the account owner can see rather than something the whole team notices.
	"""
	try:
		created = _create_private_project(client, organization_id, CONTRACT_PROJECT)
		assert created.uuid

		# The create response carries no prompt_template, so instructions need the fetch.
		fetched = client.get_project(created.uuid)
		assert fetched.name == CONTRACT_PROJECT

		[access] = client.list_access(created.uuid)
		assert (access.person.uuid, access.level) == (fetched.creator_uuid, "edit"), "a new private project is shared with nobody but its creator"

		updated = client.update_project(
			created.uuid,
			description="second revision",
			instructions="contract test instructions",
		)
		assert updated.description == "second revision"

		refetched = client.get_project(created.uuid)
		assert refetched.instructions == "contract test instructions"
		assert refetched.name == CONTRACT_PROJECT, "a partial update must not blank the name"
	finally:
		for stray in client.list_projects():
			if stray.name == CONTRACT_PROJECT:
				client.delete_project(stray.uuid)

	with pytest.raises(NotFoundError):
		client.get_project(created.uuid)


@skip_unless_live
def test_uploaded_files_can_be_listed(client, project):
	"""The files endpoint (observed 2026-09-18) answers for a project with no uploads too, with a bare array rather than a 404 or an envelope."""
	assert client.list_uploaded_files(project) == []


@skip_unless_live
def test_an_upload_downloads_as_its_original_bytes(client):
	"""Read-only: finds the first project on the account that holds an upload with an original, because the one upload this suite sends is a PNG, which offers none to download.

	Skipped when no project has any, which proves nothing either way; upload a PDF to a private project to make it run.
	"""
	upload = _first_upload(client, lambda upload: upload.download_url is not None)
	if upload is None:
		pytest.skip("no project on this account holds an uploaded file")

	data = client.download_uploaded_file(upload)

	assert data, "an empty body is not a file"
	if upload.file_name.lower().endswith(".pdf"):
		assert data.startswith(b"%PDF"), "a PDF original should start with the PDF magic bytes; anything else is a login page or a preview"

	if upload.size_bytes is not None:
		assert len(data) == upload.size_bytes, "size_bytes in the listing should be the byte count of the original"


@skip_unless_live
def test_an_image_upload_offers_no_original(client):
	"""Read-only: an image is listed with renditions only (observed 2026-09-26), so refusing to pull or back one up rests on the listing rather than on a guess.

	Skipped when no project holds an image; add a PNG to a private project's knowledge to make it run.
	"""
	upload = _first_upload(client, lambda upload: upload.file_kind == "image")
	if upload is None:
		pytest.skip("no project on this account holds an uploaded image")

	assert upload.download_url is None, "an image began offering an original, so pull_documents and delete_project could stop refusing it"
	assert upload.page_count is None, "pages are a document's; an image never had any"


@skip_unless_live
def test_an_upload_round_trips(client, project):
	"""Add a PNG the way the web UI does (captured 2026-09-26), see it listed, then remove it the way the web UI does (captured 2026-09-28).

	A PNG because that is the kind the capture carried.
	A PDF through this path would prove the download side of a push too, and is worth adding once one has been seen going through.
	"""
	data = _tiny_png()
	created = None
	try:
		before = client.knowledge_stats(project)
		result = client.upload_file(project, OutgoingFile(CONTRACT_UPLOAD, data, "image/png"))
		created = result.uuid
		assert result.action == "created"
		assert result.file_name == CONTRACT_UPLOAD, "the server renamed a plain file name; push_documents matches by name and needs to know the rule"
		assert result.knowledge is not None and result.knowledge.size > before.size, "the knowledge size did not grow across the upload, so either the count lags the reply and the capacity gate cannot see an upload's cost, or an image this size costs nothing"

		[upload] = client.list_uploaded_files(project)
		assert upload.uuid == created
		assert upload.file_kind == "image"
		assert upload.size_bytes == len(data), "size_bytes should be the byte count of what was sent"

		assert client.delete_uploaded_file(project, created) is True
		created = None
		assert client.list_uploaded_files(project) == [], "the delete answered but the upload is still listed"
	finally:
		if created is not None:
			client.delete_uploaded_file(project, created)


@skip_unless_live
def test_a_chat_moves_there_and_back_and_is_deleted(client, organization_id):
	"""Move a chat the way the web UI does (captured 2026-12-24), move it back, then delete it for good.

	Nothing here can start a chat, so this takes one titled CONTRACT_CHAT, which nobody would give a chat they want to keep.
	Skipped when no project holds one: start a chat in a project, give it that title, and run this again.
	"""
	chat = _contract_chat(client, organization_id)
	if chat is None:
		pytest.skip(f"no project holds a chat titled {CONTRACT_CHAT!r}")

	host = _create_private_project(client, chat.organization_uuid, CHAT_HOST_PROJECT).uuid
	try:
		assert client.move_chat(chat.uuid, host).project_uuid == chat.project_uuid
		assert [moved.uuid for moved in client.list_chats(host)] == [chat.uuid]
		assert chat.uuid not in {left.uuid for left in client.list_chats(chat.project_uuid)}

		assert client.move_chat(chat.uuid, chat.project_uuid).project_uuid == host, "a move must be undone by another"
		assert client.list_chats(host) == []

		found, exported = client.export_chat(chat.uuid)
		messages = json.loads(exported)["chat_messages"]
		assert found.name == CONTRACT_CHAT
		assert messages and all(message.get("content") for message in messages), "a backup without the content blocks is missing most of what was said"

		client.delete_chat(found)
		with pytest.raises(NotFoundError):
			client.export_chat(chat.uuid)
	finally:
		# Deleting a project takes its chats with it, so a chat that a failed move left in this one keeps it standing.
		if not client.list_chats(host):
			client.delete_project(host)


def _contract_chat(client: ClaudeProjectsClient, organization_id: str | None) -> Chat | None:
	"""The chat this suite may move and delete, whichever project holds it."""
	for candidate in client.list_projects(organization_id):
		for chat in client.list_chats(candidate.uuid):
			if chat.name == CONTRACT_CHAT:
				return chat

	return None


def _create_private_project(client: ClaudeProjectsClient, organization_id: str | None, name: str) -> Project:
	"""A private project for the suite to write into, in the organization the environment names.

	The client's refusal to pick between organizations tells the caller to pass organization_id, which a pytest run cannot, so it is pointed at the variable instead.
	"""
	try:
		return client.create_project(
			name,
			description="contract test, safe to delete",
			organization_id=organization_id,
			is_private=True,
		)
	except ConfigError as error:
		pytest.fail(f"{error} The live suite takes it from {LIVE_ORGANIZATION_VARIABLE}.")


def _tiny_png() -> bytes:
	"""A gray PNG of 112 by 112 pixels, built here rather than pasted so what goes up is plain to see.

	Large enough to cost a few tokens by any plausible rule, since the 49 by 50 PNG observed on 2026-09-26 cost 4, so the size check above has something to see.
	"""

	def chunk(kind: bytes, body: bytes) -> bytes:
		return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

	side = 112
	# Width, height, bit depth, color type (RGBA), compression, filter, interlace.
	header = struct.pack(">IIBBBBB", side, side, 8, 6, 0, 0, 0)
	# Each row opens with a filter byte, then opaque gray pixels.
	rows = (b"\x00" + b"\x80\x80\x80\xff" * side) * side
	return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _first_upload(client: ClaudeProjectsClient, wanted: Callable[[UploadedFile], bool]) -> UploadedFile | None:
	"""The first upload on the account that `wanted` accepts, whichever project holds it."""
	for candidate in client.list_projects():
		for upload in client.list_uploaded_files(candidate.uuid):
			if wanted(upload):
				return upload

	return None
