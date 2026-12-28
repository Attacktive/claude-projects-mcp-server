"""The claude.ai project API, expressed in terms of models rather than URLs.

This is the only module that knows the endpoint layout, which keeps the blast radius small if the undocumented API moves.
"""

import json
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode

from .capacity import Verdict, admits, candidates, judge, line_of, refusal, tokens_of
from .errors import AmbiguousDocError, ApiError, AuthExpiredError, BackupError, ClaudeProjectsError, ConcurrentEditError, ConfigError, CreatorAccessError, DocExistsError, KnowledgeFullError, NotFoundError, RateLimitedError, RefusedError, ScheduledTaskCronRequestError
from .identifiers import chat_project_id
from .models import ROLES, Access, Chat, Document, KnowledgeStats, Organization, Person, Project, ScheduledTask, UploadedFile
from .transport import HttpMethod, Transport

_UUID_LIKE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_MAX_RATE_LIMIT_RETRIES = 3
_DEFAULT_RETRY_DELAY = 2.0

# An MCP call that blocks for minutes is worse than one that fails with a clear reason.
_MAX_RETRY_DELAY = 30.0

# The listing's own default is 30; a larger page means one request for any realistic account.
_PROJECT_PAGE_SIZE = 100

# The largest page of chats the API has been seen to accept (2026-12-24).
_CHAT_PAGE_SIZE = 50

# The largest page of an organization's members that has been asked for so far (2026-12-24).
_MEMBER_PAGE_SIZE = 10

# A runaway guard, not an expected limit.
_MAX_PAGES = 100

# Without this a chat's messages come back without their `content` blocks (observed 2026-12-24).
_CHAT_IN_FULL = "tree=True&rendering_mode=messages&render_all_tools=true"

# What the first message of a chat names as the one before it (observed 2026-12-24).
_BEFORE_THE_FIRST_MESSAGE = "00000000-0000-4000-8000-000000000000"

# How a reply ended that may have nothing in it, because it was over before it began (seen in chats and notes that others have published, 2026-12-24).
_OVER_BEFORE_IT_BEGAN = frozenset({"refusal", "user_canceled"})

# The member search finds part of an address as well, so a blank or a domain alone could match a whole organization.
_WHOLE_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+")

_CHAT_ID_HELP = "A chat's id is the last part of its address, https://claude.ai/chat/<id>, and list_chats gives the ids of your own chats in a project."


def looks_like_uuid(value: str) -> bool:
	return bool(_UUID_LIKE.match(value.strip()))


@dataclass(frozen=True, slots=True)
class _SaveContext:
	project_id: str
	file_name: str
	created: Document
	stats: KnowledgeStats
	backup_path: str | None = None


@dataclass(frozen=True, slots=True)
class OutgoingFile:
	"""A file on its way into a project's knowledge as an upload: the name it is sent under, its bytes, and the content type the upload request carries for it.

	The three always travel together, from the push that reads the file down to the multipart form that carries it.
	"""

	file_name: str
	data: bytes
	content_type: str


@dataclass
class ReplaceResult:
	"""What a save actually did, including the parts that did not go to plan."""

	uuid: str
	file_name: str
	replaced_uuids: list[str] = field(default_factory=list)
	failed_delete_uuids: list[str] = field(default_factory=list)
	backup_path: str | None = None
	knowledge: KnowledgeStats | None = None
	entered_search_mode: bool = False
	rollback_failed: bool = False

	@property
	def action(self) -> str:
		if self.replaced_uuids:
			return "replaced"

		return "created"


@dataclass
class RenameResult:
	"""What a rename actually did, including the parts that did not go to plan."""

	uuid: str
	old_uuid: str
	old_file_name: str
	new_file_name: str
	replaced_uuids: list[str] = field(default_factory=list)
	failed_delete_uuids: list[str] = field(default_factory=list)
	backup_paths: list[str] = field(default_factory=list)


@dataclass
class ProjectScheduledTasks:
	"""One project's scheduled tasks, alongside everything else in its organization.

	Both halves are kept because the filter is computed rather than served: the API lists tasks per organization and names their project only through an encoded id.
	Holding the unfiltered listing too is what lets a caller tell "this project has nothing scheduled" apart from "the encoding stopped matching", which would otherwise look identical.
	"""

	project_id: str
	matched: list[ScheduledTask] = field(default_factory=list)
	in_organization: list[ScheduledTask] = field(default_factory=list)

	@property
	def mapping_looks_broken(self) -> bool:
		"""True when tasks exist nearby but none claim this project.

		Not proof of a break — every task in the organization may genuinely belong elsewhere — which is why this only ever drives a warning, never an error.
		"""
		return not self.matched and bool(self.in_organization)


class ClaudeProjectsClient:
	def __init__(
		self,
		transport: Transport,
		sleep: Callable[[float], None] = time.sleep,
	):
		self._transport = transport
		self._sleep = sleep
		self._orgs: list[Organization] | None = None
		self._project_organizations: dict[str, str] = {}
		self._task_organizations: dict[str, str] = {}

	# --------------------------------------------------------------- plumbing

	def _request(self, method: HttpMethod, path: str, json_body: dict | None = None):
		return self._retrying(lambda: self._transport.request(method, path, json_body=json_body))

	def _request_bytes(self, url: str) -> bytes:
		return self._retrying(lambda: self._transport.request_bytes(url))

	def _retrying(self, send: Callable[[], Any]) -> Any:
		"""Retry only rate limits. Everything else is a real answer, not a hiccup."""
		attempt = 0
		while True:
			try:
				return send()
			except RateLimitedError as exception:
				attempt += 1
				if attempt > _MAX_RATE_LIMIT_RETRIES:
					raise

				delay = exception.retry_after
				if delay is None:
					delay = _DEFAULT_RETRY_DELAY * attempt

				self._sleep(min(delay, _MAX_RETRY_DELAY))

	def _pages[Row](self, path: str, page_size: int, parse: Callable[[Any], tuple[list[Row], bool]], listing: str, search: str | None = None) -> Iterator[list[Row]]:
		"""Every page of a listing that comes in `{data, pagination}`, walked to the end."""
		narrowing = {}
		if search is not None:
			narrowing["search"] = search

		offset = 0
		for _ in range(_MAX_PAGES):
			query = urlencode({**narrowing, "limit": page_size, "offset": offset})
			page, has_more = parse(self._request("GET", f"{path}?{query}"))
			yield page
			if not has_more or not page:
				return

			offset += len(page)

		# Better to say so than to quietly return a prefix, which would read as "there is no such project" further up.
		raise ApiError(f"The {listing} still reported more after {_MAX_PAGES} pages ({offset} rows). Refusing to keep paging.", status=0)

	# ------------------------------------------------------------------- organizations

	def list_organizations(self) -> list[Organization]:
		"""Chat-capable organizations only; the others hold no projects to reach."""
		organizations = self._orgs
		if organizations is None:
			raw = self._request("GET", "/organizations")
			organizations = [organization for organization in Organization.parse_list(raw) if organization.is_chat_capable]
			self._orgs = organizations

		return organizations

	def resolve_organization_for_project(self, project_id: str) -> str:
		"""Which organization owns this project.

		Needed because an account can belong to several organizations and a project uuid alone does not say which one it lives in.
		Organizations are searched in order until one lists the project, each one's paginated listing walked to the end, and every owner seen along the way is cached, so a project costs those walks only until it is found.
		A miss is not cached: a uuid found nowhere walks every organization's listing again on every call.
		"""
		if project_id in self._project_organizations:
			return self._project_organizations[project_id]

		for organization in self.list_organizations():
			self._projects_in(organization.uuid)
			if project_id in self._project_organizations:
				return self._project_organizations[project_id]

		raise NotFoundError(f"No project {project_id!r} in any organization on this account. Check the uuid against the one in the claude.ai URL, and that the account can still reach the project.")

	def _organization_for_new_project(self, organization_id: str | None) -> str:
		"""Where a project with no home yet should be created.

		Unlike resolving an existing project, there is nothing to search for, so an ambiguous account has to be asked rather than guessed at: creating a team project in the wrong organization is not something the caller would notice quickly.
		"""
		if organization_id:
			return organization_id

		organizations = self.list_organizations()
		if not organizations:
			raise ConfigError("This account has no chat-capable organization, so there is nowhere to create a project.")

		if len(organizations) == 1:
			return organizations[0].uuid

		listed = ", ".join(f"{organization.uuid} ({organization.name})" for organization in organizations)
		raise ConfigError(f"This account belongs to {len(organizations)} organizations, so it is not clear where the project should go: {listed}. Pass organization_id to say which.")

	# --------------------------------------------------------------- projects

	def list_projects(self, organization_id: str | None = None) -> list[Project]:
		if organization_id:
			organization_ids = [organization_id]
		else:
			organization_ids = [organization.uuid for organization in self.list_organizations()]

		projects = []
		for uuid in organization_ids:
			projects.extend(self._projects_in(uuid))

		return projects

	def _projects_in(self, organization_id: str) -> list[Project]:
		"""Every project in an organization, walking the paginated listing to the end.

		Neither `filter` nor `is_archived` is sent, though the web UI sends both.
		They narrow the listing — `is_archived=true` returns *only* archived projects rather than a superset — and anything missing from the listing is a project this client cannot resolve an organization for.
		Asking for all of them is the only answer that cannot make a project unreachable.
		"""
		projects: list[Project] = []
		for page in self._pages(
			f"/organizations/{organization_id}/projects_v2",
			_PROJECT_PAGE_SIZE,
			lambda raw: Project.parse_page(raw, organization_uuid=organization_id),
			f"projects listing for organization {organization_id}",
		):
			projects.extend(page)
			for project in page:
				self._project_organizations[project.uuid] = organization_id

		return projects

	def get_project(self, project_id: str) -> Project:
		"""One project, with its instructions — which a listing does not carry."""
		organization_id = self.resolve_organization_for_project(project_id)
		raw = self._request("GET", f"/organizations/{organization_id}/projects/{project_id}")
		return Project.parse(raw, organization_uuid=organization_id)

	def create_project(
		self,
		name: str,
		description: str = "",
		instructions: str = "",
		organization_id: str | None = None,
		is_private: bool = False,
	) -> Project:
		"""Create a project.
		`description` is sent even when empty, as the API demands it.

		`instructions` cost a second call after the create, so a failure there leaves the new project behind without them; the error names its uuid, and the recovery is update_project, not a second create.
		"""
		organization_id = self._organization_for_new_project(organization_id)
		raw = self._request(
			"POST",
			f"/organizations/{organization_id}/projects",
			{"name": name, "description": description, "is_private": is_private},
		)
		project = Project.parse(raw, organization_uuid=organization_id)
		self._project_organizations[project.uuid] = organization_id

		if instructions:
			# The create endpoint has no field for instructions, so they cost a second call.
			# Doing it here keeps "create a project with instructions" one step for the caller, which is how it reads in the web UI.
			try:
				project = self.update_project(project.uuid, instructions=instructions)
			except ClaudeProjectsError as exception:
				raise ApiError(f"The project was created (uuid {project.uuid}) but setting its instructions failed: {exception} Set them with update_project rather than calling create_project again, which would leave a duplicate.", status=0) from exception

		return project

	def update_project(
		self,
		project_id: str,
		name: str | None = None,
		description: str | None = None,
		instructions: str | None = None,
	) -> Project:
		"""Change project metadata.
		Only the arguments given are sent.

		None means "leave it alone" and an empty string means "make it empty", so a field can be cleared deliberately without every other field being dragged along.
		"""
		payload: dict[str, str] = {}
		if name is not None:
			payload["name"] = name

		if description is not None:
			payload["description"] = description

		if instructions is not None:
			payload["prompt_template"] = instructions

		if not payload:
			raise ValueError("Nothing to update: pass at least one of name, description, or instructions.")

		organization_id = self.resolve_organization_for_project(project_id)
		raw = self._request("PUT", f"/organizations/{organization_id}/projects/{project_id}", payload)
		return Project.parse(raw, organization_uuid=organization_id)

	def delete_project(self, project_id: str) -> bool:
		"""True if this call removed it, False if it was already gone or out of this account's sight, raising unless it is off the list of projects afterward.

		This destroys every document and uploaded file in the project and there is no server-side undo.
		The caller is expected to have backed them up first; see the `delete_project` tool, which will not run without the project's name typed back.

		claude.ai has accepted this request and kept the project (observed 2026-12-28), so its answer alone proves nothing.
		The list is what is checked because it has been seen both ways: still showing that project, and without one that was really deleted.
		"""
		try:
			organization_id = self.resolve_organization_for_project(project_id)
		except NotFoundError:
			return False

		reply, failure = self._attempt("DELETE", f"/organizations/{organization_id}/projects/{project_id}")
		try:
			left = self._projects_in(organization_id)
		except ClaudeProjectsError as exception:
			raise ApiError(f"Whether project {project_id} was deleted is unknown, because the projects could not be listed again. {_why_unknown(failure, exception)}", status=0) from exception
		finally:
			# Even if the listing has just put it back: the delete may land late, and a stale mapping would answer for whatever takes the project's place.
			self._project_organizations.pop(project_id, None)

		if project_id in {project.uuid for project in left}:
			raise ApiError(f"Project {project_id} is still listed after claude.ai was asked to delete it. {_reason(reply, failure, 'the list of projects', 'delete it once more, which was enough the one time this was seen, or use the web UI')}", status=0) from failure

		return not _was_refused(failure)

	# ---------------------------------------------------------------- sharing

	def _access_path(self, project_id: str) -> str:
		return f"/organizations/{self.resolve_organization_for_project(project_id)}/projects/{project_id}/accounts"

	def list_access(self, project_id: str) -> list[Access]:
		"""The people a project is shared with by name, and what each may do.

		An account may be allowed to open a project and not to see this.
		What claude.ai answers then has not been seen, so an HTTP 403 and an HTTP 404 both count.
		"""
		path = self._access_path(project_id)
		try:
			raw = self._request("GET", path)
		except (RefusedError, NotFoundError) as exception:
			raise NotFoundError(f"claude.ai did not show who has access to project {project_id}, which this account may not be allowed to see. {exception}") from exception

		return Access.parse_list(raw)

	def _access_held(self, project_id: str, holds: Callable[[Person], bool]) -> Access | None:
		"""The access of the first person that `holds` accepts, or None when they have none."""
		for access in self.list_access(project_id):
			if holds(access.person) and access.level != "none":
				return access

		return None

	def _member_at(self, project_id: str, email_address: str) -> Person:
		"""The one member of the project's organization with exactly this address.

		The search finds part of a name or an address as well, so what it returns is checked rather than trusted: access given to the nearest match could go to a stranger.
		"""
		if not _WHOLE_ADDRESS.fullmatch(email_address):
			raise NotFoundError(f"{email_address!r} is not one whole email address, so nobody was looked up and nothing was sent. Ask the user for the person's address rather than guessing it.")

		organization_id = self.resolve_organization_for_project(project_id)
		pages = self._pages(
			f"/organizations/{organization_id}/members_v2",
			_MEMBER_PAGE_SIZE,
			Person.parse_page,
			f"members listing for organization {organization_id}",
			search=email_address,
		)

		found = [person for page in pages for person in page if person is not None and person.has_address(email_address)]
		if len(found) != 1:
			raise NotFoundError(f"{len(found)} members of this project's organization have the email address {email_address!r}, and it has to be exactly one, so nothing was sent. Check the spelling with the user rather than trying a similar address. Somebody outside the organization cannot be given access from here.")

		return found[0]

	def share_project(self, project: Project, email_address: str, level: str) -> Access:
		"""Let a person `view` or `edit` a project, and return the access they had before, which is what undoing this takes.

		Somebody who already has that access is left alone, since asking again could email them again.
		"""
		email_address = email_address.strip()
		before = self._access_held(project.uuid, lambda person: person.has_address(email_address))
		if before is None:
			before = Access(self._member_at(project.uuid, email_address), "none")

		if before.level != level:
			self._change_access(project, before, level)

		return before

	def unshare_project(self, project: Project, email_address: str) -> Access:
		"""Take a person's access to a project away, and return what it was."""
		email_address = email_address.strip()
		before = self._access_held(project.uuid, lambda person: person.has_address(email_address))
		if before is None:
			raise NotFoundError(f"Project {project.name!r} is not shared with anybody whose email address is {email_address!r}, so nothing was changed. list_project_access shows whom it is shared with.")

		self._change_access(project, before, "none")

		return before

	def _change_access(self, project: Project, before: Access, level: str) -> None:
		"""Give the person in `before` another level of access, raising unless the project's access list shows it afterward.

		The first request is the web UI's own for somebody new (captured 2026-12-24).
		The second, for somebody who already has access, comes from a public copy of the web UI's API and works on claude.ai too (tried 2026-12-28).
		"""
		_refuse_unless_changeable(project, before)

		person = before.person
		path = self._access_path(project.uuid)
		if before.level == "none":
			reply, failure = self._attempt("POST", f"{path}_bulk", {"accounts": [{"email_address": person.email_address, "account_uuid": person.uuid}], "role": ROLES[level]})
		else:
			reply, failure = self._attempt("PUT", f"{path}/{person.uuid}", {"role": ROLES[level]})

		try:
			after = self._access_held(project.uuid, lambda candidate: candidate.uuid == person.uuid) or Access(person, "none")
		except ClaudeProjectsError as exception:
			raise ApiError(f"Whether {person.email_address} now has `{level}` access to project {project.name!r} is unknown, because the list of who has access could not be read again. Before this it was `{before.level}`. {_why_unreadable(failure, exception, person.email_address)}", status=0) from exception

		if after.level != level:
			raise ApiError(f"{person.email_address} should now have `{level}` access to project {project.name!r}, but the list of who has access says `{after.level}`. {_reason(reply, failure, 'the list of who has access')}", status=0) from failure

	# -------------------------------------------------------------- documents

	def _documents_path(self, project_id: str) -> str:
		organization_id = self.resolve_organization_for_project(project_id)
		return f"/organizations/{organization_id}/projects/{project_id}/docs"

	def knowledge_stats(self, project_id: str) -> KnowledgeStats:
		organization_id = self.resolve_organization_for_project(project_id)
		raw = self._request("GET", f"/organizations/{organization_id}/projects/{project_id}/kb/stats")
		return KnowledgeStats.parse(raw)

	def list_documents(self, project_id: str) -> list[Document]:
		"""Newest first. Entries may be stubs, depending on what the API includes."""
		raw = self._request("GET", self._documents_path(project_id))
		return _newest_first(Document.parse_list(raw))

	# ---------------------------------------------------------------- uploads

	def _files_path(self, project_id: str) -> str:
		organization_id = self.resolve_organization_for_project(project_id)
		return f"/organizations/{organization_id}/projects/{project_id}/files"

	def list_uploaded_files(self, project_id: str) -> list[UploadedFile]:
		"""Files uploaded to the project, through the web UI or `upload_file`, newest first.

		They count toward the project's knowledge size but never appear in the documents listing (observed 2026-09-18), so every operation that claims to cover a whole project has to ask here as well.
		"""
		raw = self._request("GET", self._files_path(project_id))
		return _newest_first(UploadedFile.parse_list(raw))

	def try_list_uploaded_files(self, project_id: str) -> tuple[list[UploadedFile] | None, ClaudeProjectsError | None]:
		"""The uploads, or None with the failure, for callers whose main job is elsewhere and who report rather than raise.

		Kept here so every such caller applies the same rule about what counts as a failure, and shapes only the message.
		"""
		try:
			return self.list_uploaded_files(project_id), None
		except ClaudeProjectsError as exception:
			return None, exception

	def download_uploaded_file(self, upload: UploadedFile) -> bytes:
		"""The original bytes of an upload.

		NotFoundError when the listing offered no original to fetch.
		ApiError when what came back is not the size the listing promised, or is empty when the listing promised no size at all, since no file has zero bytes.
		"""
		if upload.download_url is None:
			raise NotFoundError(f"{upload.file_name!r} ({upload.uuid}) has no downloadable original: the files listing offers one for a document such as a PDF, but only a preview for anything else, and a preview is not the file.")

		data = self._request_bytes(upload.download_url)
		if upload.size_bytes is None and not data:
			raise ApiError(f"Downloading {upload.file_name!r} ({upload.uuid}) returned an empty body and the listing gave no size to check it against; no file has zero bytes, so refusing to treat that as the file.", status=0)

		if upload.size_bytes is not None and len(data) != upload.size_bytes:
			raise ApiError(f"Downloading {upload.file_name!r} ({upload.uuid}) returned {len(data):,} bytes, but the listing said {upload.size_bytes:,}; refusing to treat that as the file.", status=0)

		return data

	def upload_file(
		self,
		project_id: str,
		outgoing: OutgoingFile,
		replacing: list[UploadedFile] | None = None,
		allow_search_mode: bool = False,
		backup: Callable[[str, bytes], str] | None = None,
	) -> ReplaceResult:
		"""Send a file the way the web UI adds one to a project's knowledge (captured 2026-09-26), gated the way `save_document` is: back up `replacing[0]` if any, upload, measure, keep or revert, then remove what it replaced.

		The API reports no token count for an upload, so what it adds is measured as the change in the knowledge size across the upload.
		What `replacing` holds cannot be measured without deleting it, so it counts as nothing freed: a replacement near a line can be refused that would have fit once the old copy was gone.
		The result's `file_name` is the name the server kept, which is not always the one sent: `Coffeevore (scaled).png` came back as `Coffeevore scaled.png`.
		`backup` receives (file_name, old_bytes) and returns where it was saved; if it raises before the upload, nothing is mutated.
		"""
		if replacing is None:
			replacing = []

		backup_path = self._backup_before_upload(replacing, backup)
		before, _ = self.try_knowledge_stats(project_id)
		path = self._upload_path(project_id)
		raw = self._retrying(lambda: self._transport.upload_file(path, file_name=outgoing.file_name, data=outgoing.data, content_type=outgoing.content_type))
		created = UploadedFile.parse(raw)
		after, _ = self.try_knowledge_stats(project_id)

		if before is None or after is None:
			return self._unchecked_upload(project_id, created, replacing, backup_path)

		# A teammate removing something meanwhile would read as a shrinking upload; nothing added is the floor.
		added = max(after.size - before.size, 0)
		if added == 0:
			# A count that did not move cannot be told from one not yet updated, so this is unmeasured rather than a fit; one live run has seen the size reflect an upload at once, which is one observation, and the live canary asserts that it grows.
			return self._unchecked_upload(project_id, created, replacing, backup_path)

		verdict = judge(after, added, 0)
		if not admits(verdict, allow_search_mode):
			return self._revert_upload_or_raise(project_id, created, after, added, verdict, backup_path)

		replaced, failed = self._delete_uploads(project_id, replacing)
		# `after` still counts what the replaced copies held, since the API never said what that was; it overstates the size after a replacement and is exact otherwise.
		return ReplaceResult(
			uuid=created.uuid,
			file_name=created.file_name,
			replaced_uuids=replaced,
			failed_delete_uuids=failed,
			backup_path=backup_path,
			knowledge=after,
			entered_search_mode=(verdict == "search_mode") and allow_search_mode,
		)

	def delete_uploaded_file(self, project_id: str, upload_uuid: str) -> bool:
		"""True once claude.ai has accepted the delete; unlike the other deletes here, a 404 raises rather than returning False.

		The web UI removes an upload by POSTing its uuid in a list to `.../files/delete_many`, and gets `null` back (captured 2026-09-28).
		The documents route, which removes a document, answered 404 for an upload in the live suite.
		A 404 is raised rather than read as "already gone", because that reading is how the wrong route passed for a working one: a refused upload was reported undone while it stayed in the project.
		What the route answers for an upload that really is gone has not been observed.
		"""
		self._request("POST", f"{self._files_path(project_id)}/delete_many", {"file_uuids": [upload_uuid]})
		return True

	def _upload_path(self, project_id: str) -> str:
		organization_id = self.resolve_organization_for_project(project_id)
		return f"/organizations/{organization_id}/projects/{project_id}/upload"

	def _unchecked_upload(self, project_id: str, created: UploadedFile, replacing: list[UploadedFile], backup_path: str | None) -> ReplaceResult:
		"""The result of an upload whose cost could not be measured, kept as the document path keeps one, with `knowledge` left None so nobody reads a verdict into it."""
		replaced, failed = self._delete_uploads(project_id, replacing)
		return ReplaceResult(uuid=created.uuid, file_name=created.file_name, replaced_uuids=replaced, failed_delete_uuids=failed, backup_path=backup_path, knowledge=None)

	def _backup_before_upload(self, replacing: list[UploadedFile], backup: Callable[[str, bytes], str] | None) -> str | None:
		"""Save the newest copy an upload replaces when a backup is wanted, refusing if any copy offers no original, since every copy is deleted afterward.

		A caller passing no `backup` has opted out of saving, as with documents, and then nothing here stands between the replacement and the old copies.
		Only the newest is saved, as a replaced document's newest copy is; the README names that gap.
		"""
		if not replacing or backup is None:
			return None

		for copy in replacing:
			if copy.download_url is None:
				raise BackupError(f"{copy.file_name!r} ({copy.uuid}) cannot be replaced from here: it has no downloadable original to back up first, since only a document such as a PDF offers one. Remove it in the web UI if it should go.")

		previous = replacing[0]
		return backup(previous.file_name, self.download_uploaded_file(previous))

	def _delete_uploads(self, project_id: str, uploads: list[UploadedFile]) -> tuple[list[str], list[str]]:
		"""Delete each upload, returning which uuids went and which would not; by now the replacement is live, so a failure is a leftover, not a lost write."""
		return _delete_each([upload.uuid for upload in uploads], lambda uuid: self.delete_uploaded_file(project_id, uuid))

	def _revert_upload_or_raise(self, project_id: str, created: UploadedFile, stats: KnowledgeStats, added: int, verdict: Verdict, backup_path: str | None) -> ReplaceResult:
		try:
			self.delete_uploaded_file(project_id, created.uuid)
		except Exception:
			return ReplaceResult(uuid=created.uuid, file_name=created.file_name, backup_path=backup_path, knowledge=stats, rollback_failed=True)

		raise self._refusal(project_id, created.file_name, stats, added, 0, verdict)

	def get_document(self, project_id: str, document_uuid: str) -> Document:
		raw = self._request("GET", f"{self._documents_path(project_id)}/{document_uuid}")
		return Document.parse(raw)

	def find_documents_by_name(self, project_id: str, file_name: str) -> list[Document]:
		"""Every document with this name, newest first.

		Usually one, but the API tolerates duplicates and a crash midway through a save can leave them, so callers must decide what to do about more than one.
		"""
		return [document for document in self.list_documents(project_id) if document.file_name == file_name]

	def read_document(self, project_id: str, document: str) -> Document:
		"""Fetch by uuid or file name, always with content."""
		if looks_like_uuid(document):
			return self.get_document(project_id, document)

		matches = self.find_documents_by_name(project_id, document)
		if not matches:
			raise NotFoundError(f"No document named {document!r} in project {project_id}.")

		newest = matches[0]
		if newest.is_stub:
			return self.get_document(project_id, newest.uuid)

		return newest

	def one_document(self, project_id: str, document: str) -> Document:
		"""Resolve a uuid or a file name to exactly one document, for the operations that must not guess.

		A file name shared by several documents is refused rather than resolved to the newest, unlike read_document: reading the wrong duplicate is recoverable, deleting or renaming it is not.
		"""
		if looks_like_uuid(document):
			return self.get_document(project_id, document)

		matches = self.find_documents_by_name(project_id, document)
		if not matches:
			raise NotFoundError(f"No document named {document!r} in this project. Use list_documents to see what is there.")

		if len(matches) > 1:
			uuids = [match.uuid for match in matches]
			raise AmbiguousDocError(
				f"{document!r} names {len(matches)} documents in this project ({', '.join(uuids)}). Pass the uuid of the one you mean.",
				file_name=document,
				uuids=uuids,
			)

		return matches[0]

	def create_document(self, project_id: str, file_name: str, content: str) -> Document:
		raw = self._request(
			"POST",
			self._documents_path(project_id),
			{"file_name": file_name, "content": content},
		)
		return Document.parse(raw)

	def delete_document(self, project_id: str, document_uuid: str) -> bool:
		"""True if this call removed it, False if it was already gone.

		A teammate deleting it first reached the same end state, so that is not a failure.
		"""
		try:
			self._request("DELETE", f"{self._documents_path(project_id)}/{document_uuid}")
		except NotFoundError:
			return False

		return True

	# ------------------------------------------------------------------ chats

	def _chats_path(self, organization_id: str) -> str:
		return f"/organizations/{organization_id}/chat_conversations"

	def _chat_path(self, organization_id: str, chat_id: str) -> str:
		"""Where one chat is read and deleted.

		The id is checked here because it goes into the URL as it is: `../projects/<uuid>` would aim a chat's delete at a project.
		"""
		if not looks_like_uuid(chat_id):
			raise NotFoundError(f"{chat_id!r} is not a chat id. {_CHAT_ID_HELP}")

		return f"{self._chats_path(organization_id)}/{chat_id}"

	def _chat_in(self, organization_id: str, chat_id: str) -> Chat | None:
		"""The chat, or None when the organization holds no such chat that this account can see."""
		path = self._chat_path(organization_id, chat_id)
		try:
			raw = self._request("GET", path)
		except NotFoundError:
			return None

		return Chat.parse(raw, organization_uuid=organization_id)

	def list_chats(self, project_id: str) -> list[Chat]:
		"""The account's own chats in a project, most recently used first.

		Nobody else's are listed: two accounts with chats in one shared project were each shown only their own (observed 2026-12-24).
		"""
		organization_id = self.resolve_organization_for_project(project_id)
		pages = self._pages(
			f"/organizations/{organization_id}/projects/{project_id}/conversations_v2",
			_CHAT_PAGE_SIZE,
			lambda raw: Chat.parse_page(raw, organization_uuid=organization_id),
			f"chats listing for project {project_id}",
		)

		return sorted((chat for page in pages for chat in page), key=lambda chat: chat.updated_at or "", reverse=True)

	def _attempt(self, method: HttpMethod, path: str, json_body: dict | None = None) -> tuple[Any, ClaudeProjectsError | None]:
		"""Send a write and hand back its reply and its failure, if any, for callers that check what became of it before believing either.

		A timeout can hide a write that landed, and a success can hide one that did not.
		"""
		try:
			return self._request(method, path, json_body), None
		except ClaudeProjectsError as exception:
			return None, exception

	def move_chat(self, chat_id: str, project_id: str) -> Chat:
		"""Move a chat into a project, and return it as it was before, so that its `project_uuid` says where to move it back to.

		The request is the web UI's own (captured 2026-12-24).
		It is addressed to one organization, so the chat is looked for only in the project's.
		A chat that is already there is left alone, since the request would reset when it was last used.
		"""
		organization_id = self.resolve_organization_for_project(project_id)
		before = self._chat_in(organization_id, chat_id)
		if before is None:
			raise NotFoundError(f"No chat {chat_id!r} in the organization that holds project {project_id}. A move stays within one organization, and other people's chats cannot be reached from here. {_CHAT_ID_HELP}")

		if before.project_uuid == project_id:
			return before

		reply, failure = self._attempt("POST", f"{self._chats_path(organization_id)}/move_many", {"conversation_uuids": [chat_id], "project_uuid": project_id})
		try:
			after = self._chat_in(organization_id, chat_id)
		except ClaudeProjectsError as exception:
			raise ApiError(f"Whether chat {chat_id} moved to project {project_id} is unknown, because it could not be read again. Before the move it was {_whereabouts(before)}. {_why_unknown(failure, exception)}", status=0) from exception

		if after is None:
			raise ApiError(f"Chat {chat_id} can no longer be found after its move to project {project_id}. Before the move it was {_whereabouts(before)}.", status=0)

		if after.project_uuid != project_id:
			raise ApiError(f"Chat {chat_id} is still {_whereabouts(after)} after claude.ai was asked to move it to project {project_id}. {_reason(reply, failure, 'the chat')}", status=0) from failure

		return before

	def export_chat(self, chat_id: str) -> tuple[Chat, bytes]:
		"""A chat, from whichever organization holds it, and everything the API says about it as JSON: the copy to keep before deleting it.

		An organization that does not hold the chat answers 404 even when another of the account's does (observed 2026-12-24), so each is asked in turn.
		Files attached to the chat are not downloaded.
		"""
		for organization in self.list_organizations():
			path = self._chat_path(organization.uuid, chat_id)
			try:
				raw = self._request("GET", f"{path}?{_CHAT_IN_FULL}")
			except NotFoundError:
				continue

			chat = Chat.parse(raw, organization_uuid=organization.uuid)
			if not _is_whole(raw):
				raise BackupError(f"claude.ai sent chat {chat_id} with messages that seem to be missing or to have lost their content, so a copy of it may be incomplete. Delete it in the web UI if it should go.")

			# Half an emoji, left where text was cut in the middle of one, has no form in UTF-8; `backslashreplace` writes it as the JSON escape for itself.
			return chat, json.dumps(raw, ensure_ascii=False, indent="\t").encode("utf-8", errors="backslashreplace")

		raise NotFoundError(f"No chat {chat_id!r} in any organization on this account. It may be deleted already, or be somebody else's. {_CHAT_ID_HELP}")

	def delete_chat(self, chat: Chat) -> None:
		"""Delete a chat for good, raising unless it no longer opens afterward.

		There is no undo, and no way to put a chat back from a copy; see the `delete_chat` tool, which saves one first and will not run without the chat's title typed back, or its id if it has none.

		The web UI sends the whole chat along as the body of this request (captured 2026-12-24), but claude.ai deletes it without one just the same.
		It answers `null` even for a chat that is already gone, so nothing here can tell that somebody else deleted it first.
		"""
		reply, failure = self._attempt("DELETE", self._chat_path(chat.organization_uuid, chat.uuid))
		try:
			left = self._chat_in(chat.organization_uuid, chat.uuid)
		except ClaudeProjectsError as exception:
			raise ApiError(f"Whether chat {chat.uuid} was deleted is unknown, because it could not be looked up again. {_why_unknown(failure, exception)}", status=0) from exception

		if left is not None:
			raise ApiError(f"Chat {chat.uuid} still opens after claude.ai was asked to delete it. {_reason(reply, failure, 'the chat')}", status=0) from failure

	# -------------------------------------------------------- scheduled tasks

	def _scheduled_tasks_path(self, organization_id: str) -> str:
		return f"/organizations/{organization_id}/cowork/scheduled_tasks"

	def _tasks_in(self, organization_id: str) -> list[ScheduledTask]:
		"""Every scheduled task in an organization, remembering which organization each came from.

		The listing ignores query parameters — three different spellings of a project filter returned identical bodies (2026-08-08) — so narrowing happens here rather than upstream.
		"""
		raw = self._request("GET", self._scheduled_tasks_path(organization_id))
		tasks = ScheduledTask.parse_list(raw)
		for task in tasks:
			self._task_organizations[task.id] = organization_id

		return tasks

	def resolve_organization_for_task(self, task_id: str) -> str:
		"""Which organization holds this task, searching and caching exactly as projects do."""
		if task_id in self._task_organizations:
			return self._task_organizations[task_id]

		for organization in self.list_organizations():
			self._tasks_in(organization.uuid)
			if task_id in self._task_organizations:
				return self._task_organizations[task_id]

		raise NotFoundError(f"No scheduled task {task_id!r} in any organization on this account. Use list_scheduled_tasks to see what is there.")

	def list_scheduled_tasks(self, organization_id: str | None = None) -> list[ScheduledTask]:
		if organization_id:
			return self._tasks_in(organization_id)

		tasks: list[ScheduledTask] = []
		for organization in self.list_organizations():
			tasks.extend(self._tasks_in(organization.uuid))

		return tasks

	def scheduled_tasks_for_project(self, project_id: str) -> ProjectScheduledTasks:
		"""The tasks belonging to one project, matched by the id the API reports them under."""
		organization_id = self.resolve_organization_for_project(project_id)
		in_organization = self._tasks_in(organization_id)
		wanted = chat_project_id(project_id)

		return ProjectScheduledTasks(
			project_id=project_id,
			matched=[task for task in in_organization if task.chat_project_id == wanted],
			in_organization=in_organization,
		)

	def get_scheduled_task(self, task_id: str) -> ScheduledTask:
		organization_id = self.resolve_organization_for_task(task_id)
		raw = self._request("GET", f"{self._scheduled_tasks_path(organization_id)}/{task_id}")

		return ScheduledTask.parse_trigger(raw)

	def _write_scheduled_task(self, method: HttpMethod, path: str, payload: dict[str, Any]) -> ScheduledTask:
		try:
			raw = self._request(method, path, payload)
		except ApiError as error:
			if error.status == 400 and "cron_expression" in payload:
				raise ScheduledTaskCronRequestError(error.message, status=error.status, body=error.body) from error
			raise

		return ScheduledTask.parse_trigger(raw)

	def create_scheduled_task(
		self,
		project_id: str,
		name: str,
		prompt: str,
		cron_expression: str | None = None,
		model: str | None = None,
	) -> ScheduledTask:
		"""Create a task against a project.

		Omitting `cron_expression` leaves the task manual-only, which is what the web UI calls a Manual frequency; the API expresses that by having no schedule at all rather than a special value.
		"""
		organization_id = self.resolve_organization_for_project(project_id)

		payload: dict[str, Any] = {"name": name, "prompt": prompt, "project_uuid": project_id}
		if cron_expression is not None:
			payload["cron_expression"] = cron_expression

		if model is not None:
			payload["model"] = model

		created = self._write_scheduled_task("POST", self._scheduled_tasks_path(organization_id), payload)
		self._task_organizations[created.id] = organization_id

		return created

	def update_scheduled_task(
		self,
		task_id: str,
		name: str | None = None,
		prompt: str | None = None,
		cron_expression: str | None = None,
		enabled: bool | None = None,
		model: str | None = None,
	) -> ScheduledTask:
		"""Change a task in place, sending only the arguments given.

		None means "leave it alone" throughout, which is why there is no way to clear a schedule here: `cron_expression=None` is indistinguishable from not passing it.
		Pausing is what `enabled=False` is for, and it is the better answer anyway — it keeps the prompt.
		"""
		changes: dict[str, Any] = {
			"name": name,
			"prompt": prompt,
			"cron_expression": cron_expression,
			"enabled": enabled,
			"model": model,
		}
		payload = {field: value for field, value in changes.items() if value is not None}

		if not payload:
			raise ValueError("Nothing to update: pass at least one of name, prompt, cron_expression, enabled, or model.")

		organization_id = self.resolve_organization_for_task(task_id)
		return self._write_scheduled_task("PATCH", f"{self._scheduled_tasks_path(organization_id)}/{task_id}", payload)

	def delete_scheduled_task(self, task_id: str) -> bool:
		"""True if this call removed it, False if it was already gone.

		A teammate deleting it first reached the same end state, exactly as with documents.
		"""
		try:
			organization_id = self.resolve_organization_for_task(task_id)
		except NotFoundError:
			return False

		try:
			self._request("DELETE", f"{self._scheduled_tasks_path(organization_id)}/{task_id}")
		except NotFoundError:
			return False
		finally:
			# The id is meaningless now, and a stale mapping would answer for whatever takes its place.
			self._task_organizations.pop(task_id, None)

		return True

	# ----------------------------------------------------------------- upsert

	def _hydrated(self, project_id: str, document: Document) -> Document:
		"""The document with its content present, fetched if the listing only carried a stub."""
		if document.is_stub:
			return self.get_document(project_id, document.uuid)

		return document

	def _delete_documents(self, project_id: str, documents: list[Document]) -> tuple[list[str], list[str]]:
		"""Delete each document, returning which uuids went and which would not.

		By the time this runs the replacement content is already live, so a failed delete is a leftover duplicate, not a lost write; it is reported rather than raised.
		"""
		return _delete_each([document.uuid for document in documents], lambda uuid: self.delete_document(project_id, uuid))

	def try_knowledge_stats(self, project_id: str) -> tuple[KnowledgeStats | None, ClaudeProjectsError | None]:
		"""The project's knowledge stats, or None with the failure, for callers that carry on without a capacity check and say why rather than fail."""
		try:
			return self.knowledge_stats(project_id), None
		except ClaudeProjectsError as exception:
			return None, exception

	def save_document(
		self,
		project_id: str,
		file_name: str,
		content: str,
		replacing: list[Document],
		allow_search_mode: bool = False,
		backup: Callable[[str, str], str] | None = None,
	) -> ReplaceResult:
		"""The gated write for a document, as `upload_file` is for an upload: backup replacing[0] if any, create, measure, keep or revert."""
		backup_path = self._backup_before_save(project_id, file_name, replacing, backup)
		created = self.create_document(project_id, file_name, content)
		stats, _ = self.try_knowledge_stats(project_id)

		if stats is None or created.estimated_token_count is None:
			replaced, failed = self._delete_documents(project_id, replacing)
			return ReplaceResult(
				uuid=created.uuid,
				file_name=file_name,
				replaced_uuids=replaced,
				failed_delete_uuids=failed,
				backup_path=backup_path,
				knowledge=None,
			)

		added = created.estimated_token_count
		removed = tokens_of(replacing)
		verdict = judge(stats, added, removed)

		context = _SaveContext(project_id, file_name, created, stats, backup_path)
		if admits(verdict, allow_search_mode):
			return self._admit_save(context, replacing, allow_search_mode, verdict)

		return self._rollback_or_raise(context, added, removed, verdict)

	def _admit_save(
		self,
		context: _SaveContext,
		replacing: list[Document],
		allow_search_mode: bool,
		verdict: Verdict,
	) -> ReplaceResult:
		replaced, failed = self._delete_documents(context.project_id, replacing)
		actually_removed = tokens_of([document for document in replacing if document.uuid in replaced])
		final_size = context.stats.size - actually_removed
		projected_stats = KnowledgeStats(
			size=final_size,
			max_size=context.stats.max_size,
			search_threshold=context.stats.search_threshold,
			search_mode=final_size > context.stats.search_threshold,
		)

		entered_search_mode = (verdict == "search_mode") and allow_search_mode

		return ReplaceResult(
			uuid=context.created.uuid,
			file_name=context.file_name,
			replaced_uuids=replaced,
			failed_delete_uuids=failed,
			backup_path=context.backup_path,
			knowledge=projected_stats,
			entered_search_mode=entered_search_mode,
		)

	def _backup_before_save(self, project_id: str, file_name: str, replacing: list[Document], backup: Callable[[str, str], str] | None) -> str | None:
		if not replacing or backup is None:
			return None

		previous = self._hydrated(project_id, replacing[0])
		return backup(file_name, previous.content or "")

	def _rollback_or_raise(
		self,
		context: _SaveContext,
		added: int,
		removed: int,
		verdict: Verdict,
	) -> ReplaceResult:
		try:
			self.delete_document(context.project_id, context.created.uuid)
		except Exception:
			projected_stats = KnowledgeStats(
				size=context.stats.size,
				max_size=context.stats.max_size,
				search_threshold=context.stats.search_threshold,
				search_mode=context.stats.size > context.stats.search_threshold,
			)
			return ReplaceResult(
				uuid=context.created.uuid,
				file_name=context.file_name,
				replaced_uuids=[],
				failed_delete_uuids=[],
				backup_path=context.backup_path,
				knowledge=projected_stats,
				rollback_failed=True,
			)

		raise self._refusal(context.project_id, context.file_name, context.stats, added, removed, verdict)

	def _refusal(self, project_id: str, file_name: str, stats: KnowledgeStats, added: int, removed: int, verdict: Verdict) -> KnowledgeFullError:
		"""The error a reverted write is refused with, naming what could be compacted to make room.

		Either listing failing only costs the refusal a sentence, so neither may replace the refusal with a different error: a push that met one would carry on into a full project.
		"""
		try:
			candidates_list = candidates(self.list_documents(project_id), excluding=file_name)
		except ClaudeProjectsError:
			candidates_list = None

		uploads, _ = self.try_list_uploaded_files(project_id)
		projected = stats.size - removed
		_, limit_value = line_of(stats, verdict)

		message = refusal(file_name, verdict, stats, added, removed, candidates_list, uploads)
		return KnowledgeFullError(message, file_name=file_name, verdict=verdict, projected=projected, limit=limit_value)

	def replace_document(
		self,
		project_id: str,
		file_name: str,
		content: str,
		expected_uuid: str | None = None,
		allow_search_mode: bool = False,
		backup: Callable[[str, str], str] | None = None,
	) -> ReplaceResult:
		"""Save `content` under `file_name`, replacing any document already using it.

		The API has no update endpoint, so this creates the replacement first and only then deletes what it replaced.
		That ordering is the whole safety argument: no path deletes the original until the new content exists remotely and the old content has been backed up locally.

		`backup` receives (file_name, old_content) and returns where it was saved.
		If it raises before the create, nothing is mutated.
		"""
		existing = self.find_documents_by_name(project_id, file_name)

		if expected_uuid is not None:
			actual = None
			if existing:
				actual = existing[0].uuid

			if actual != expected_uuid:
				raise ConcurrentEditError(
					f"{file_name!r} changed since it was read (expected {expected_uuid}, found {actual or 'no document at all'}). Somebody else saved in the meantime; re-read it before writing.",
					file_name=file_name,
					expected_uuid=expected_uuid,
					actual_uuid=actual,
				)

		return self.save_document(
			project_id,
			file_name,
			content,
			replacing=existing,
			allow_search_mode=allow_search_mode,
			backup=backup,
		)

	def _rename_occupants(self, project_id: str, new_file_name: str, overwrite: bool) -> list[Document]:
		"""The documents already holding new_file_name, refused unless `overwrite` says to replace them."""
		occupants = self.find_documents_by_name(project_id, new_file_name)
		if occupants and not overwrite:
			uuids = ", ".join(occupant.uuid for occupant in occupants)
			raise DocExistsError(
				f"{new_file_name!r} already exists in this project ({uuids}). Pass overwrite=true to replace it — the current content will be backed up first. Use read_document to see it before deciding.",
				file_name=new_file_name,
				uuid=occupants[0].uuid,
			)

		return occupants

	def _rename_backups(self, project_id: str, source: Document, occupants: list[Document], backup: Callable[[str, str], str] | None) -> list[str]:
		"""Back up everything the rename will delete: the source, then the newest holder of the new name.

		Nothing has been mutated yet when this runs, so a backup that raises aborts the rename cleanly.
		"""
		if backup is None:
			return []

		paths = [backup(source.file_name, source.content or "")]
		if occupants:
			newest = self._hydrated(project_id, occupants[0])
			paths.append(backup(newest.file_name, newest.content or ""))

		return paths

	def rename_document(
		self,
		project_id: str,
		document: str,
		new_file_name: str,
		overwrite: bool = False,
		backup: Callable[[str, str], str] | None = None,
	) -> RenameResult:
		"""Move a document to a new file name, re-creating the content server-side.

		The API has no rename endpoint, so this creates the document under the new name and only then deletes the original — the same ordering argument as replace_document: nothing is deleted until the content exists remotely under the new name and everything doomed has been backed up locally.
		A crash between the create and the deletes leaves the document under both names; that is visible, recoverable residue rather than a lost write, and it will not appear in duplicate_file_names because the names differ.

		A new_file_name already in use is refused unless `overwrite` is set, in which case every document holding it is replaced, write-style: the newest is backed up first.
		`backup` receives (file_name, content) and returns where it was saved; if it raises, nothing is mutated.
		"""
		source = self.one_document(project_id, document)

		if source.file_name == new_file_name:
			raise ClaudeProjectsError(f"That document is already named {new_file_name!r}; nothing to rename.")

		occupants = self._rename_occupants(project_id, new_file_name, overwrite)
		source = self._hydrated(project_id, source)
		backup_paths = self._rename_backups(project_id, source, occupants, backup)
		created = self.create_document(project_id, new_file_name, source.content or "")

		deleted, failed = self._delete_documents(project_id, [source, *occupants])
		replaced = [uuid for uuid in deleted if uuid != source.uuid]

		return RenameResult(
			uuid=created.uuid,
			old_uuid=source.uuid,
			old_file_name=source.file_name,
			new_file_name=new_file_name,
			replaced_uuids=replaced,
			failed_delete_uuids=failed,
			backup_paths=backup_paths,
		)


def _is_whole(raw: dict) -> bool:
	"""Whether a chat came with everything that was said in it, as far as its shape can tell."""
	messages = raw.get("chat_messages")
	if not isinstance(messages, list) or not all(isinstance(message, dict) for message in messages):
		return False

	last = raw.get("current_leaf_message_uuid")
	if not messages:
		# A chat that was never written in says that it has no last message; one that does not say may have lost them all.
		return "current_leaf_message_uuid" in raw and last is None

	return _has_no_gap(messages, last) and all(_has_its_words(message) for message in messages)


def _has_no_gap(messages: list[dict], last: str | None) -> bool:
	"""Whether every message that something in the chat names is there.

	The chat names its last message and each message names the one before it, so a message that did not come is still named by what did.
	The exception is a thread that an edit or a retry replaced, or the end of one: nothing names that, so it can go missing unnoticed.
	"""
	uuids = {message.get("uuid") for message in messages}
	parents = {message.get("parent_message_uuid") for message in messages}

	return None not in uuids and last in uuids and parents <= uuids | {_BEFORE_THE_FIRST_MESSAGE}


def _has_its_words(message: dict) -> bool:
	"""Whether a message came with content, or has a reason to be without: a file can be sent without a word, and a reply can be over before it began.

	Part of the content can go missing unnoticed, since nothing says how much there should be: even a tool call without a result is what a stopped reply leaves behind.
	Nor is `truncated` a sign of that: it marks a reply that hit the length limit, and the copy holds all there ever was of it.
	"""
	content = message.get("content")
	if not isinstance(content, list):
		return False

	return bool(content or message.get("files") or message.get("attachments") or message.get("stop_reason") in _OVER_BEFORE_IT_BEGAN)


def _whereabouts(chat: Chat) -> str:
	"""Where a chat is, in words an error can use."""
	if chat.project_uuid is None:
		return "outside any project"

	return f"in project {chat.project_uuid}"


def _reason(reply: Any, failure: ClaudeProjectsError | None, read_again: str, next_step: str = "the web UI is the way to do this for now") -> str:
	"""Why a write came to nothing, as far as claude.ai said, for a caller that has since read `read_again` to see what became of it.

	When claude.ai gave no reason, `next_step` is what to do instead.
	A move is answered with `{moved, failed, failed_reasons}` (observed 2026-12-24).
	No move has been refused yet, so what a refusal looks like in there is unknown, and it is quoted as it came.
	"""
	if isinstance(failure, AuthExpiredError):
		# Its own message asks for a fresh session key, which would change nothing here.
		return f"claude.ai refused the request (HTTP 401 or 403). The session key still works, since it has just read {read_again}, so this account may not be allowed to do that."

	if isinstance(failure, RefusedError):
		# Its own message leaves room for an expired session key, and this one has just worked.
		return f"claude.ai refused the request (HTTP 403), so this account may not be allowed to do that. It answered {failure.body!r}."

	if failure is not None:
		return str(failure)

	refusal = None
	if isinstance(reply, dict):
		refusal = reply.get("failed_reasons") or reply.get("failed")

	if refusal:
		return f"It answered that this failed: {refusal!r}."

	return f"It accepted the request all the same, so {next_step}."


def _was_refused(failure: ClaudeProjectsError | None) -> bool:
	"""Whether claude.ai turned a write down, which a timeout or an HTTP 500 is not: the write may have landed all the same."""
	if isinstance(failure, ApiError):
		return 400 <= failure.status < 500

	return failure is not None


def _why_unknown(failure: ClaudeProjectsError | None, exception: ClaudeProjectsError) -> str:
	"""Why nobody can say what became of a write: `exception` stopped the read that would have shown it, and `failure`, if any, the write itself."""
	if failure is None:
		return str(exception)

	return f"{exception} The request itself had failed too: {failure}"


def _refuse_unless_changeable(project: Project, before: Access) -> None:
	"""Raise for an access that is not to be changed from here: that of whoever created the project, and one that could not be given back."""
	person = before.person
	created_it = project.was_created_by(person)
	if created_it is None:
		raise ApiError(f"claude.ai did not say who created project {project.name!r}. The creator's access is left alone, and {person.email_address} could be the creator, so nothing was sent. The web UI is the way to change who has access to this project.", status=0)

	if created_it:
		raise CreatorAccessError(f"{person.email_address} created project {project.name!r}, and the creator's access is left alone, so nothing was sent.")

	if before.level not in ROLES:
		raise ApiError(f"{person.email_address} has `{before.level}` access to project {project.name!r}, which could not be given back from here, so nothing was sent. The web UI is the way to change it.", status=0)


def _why_unreadable(failure: ClaudeProjectsError | None, exception: ClaudeProjectsError, email_address: str) -> str:
	"""Why an access list that was read just before a change could not be read after it.

	An account that has taken its own access away may be the reason, unless the change was refused as well.
	"""
	reason = _why_unknown(failure, exception)
	if isinstance(exception, NotFoundError) and not _was_refused(failure):
		return f"{reason} If {email_address} is this account's own address, the change has most likely worked, and this account can no longer see who has access."

	return reason


def _delete_each(uuids: list[str], delete: Callable[[str], object]) -> tuple[list[str], list[str]]:
	"""Run `delete` over each uuid, returning which went and which would not, since by the time anything is deleted the replacement is live and a failure is a leftover rather than a lost write."""
	deleted, failed = [], []
	for uuid in uuids:
		try:
			delete(uuid)
			deleted.append(uuid)
		except Exception:
			failed.append(uuid)

	return deleted, failed


class _Dated(Protocol):
	# A property rather than an attribute, because every implementer is a frozen dataclass and a settable member would not match its read-only field.
	@property
	def created_at(self) -> str | None: ...


def _newest_first[Item: _Dated](items: list[Item]) -> list[Item]:
	return sorted(items, key=lambda item: item.created_at or "", reverse=True)
