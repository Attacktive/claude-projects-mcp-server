"""Parsed shapes of the claude.ai responses.

Deliberately tolerant of fields we do not know about and intolerant of fields we need: an undocumented API grows keys without warning, but a key that vanishes is a contract break we want to hear about immediately rather than debug later as a None.
"""

from dataclasses import dataclass
from typing import Any, Self

from .errors import ApiError
from .identifiers import project_uuid_from

_CHAT_CAPABILITIES = frozenset({"chat", "claude_pro"})

# What a scheduled task reports as its next run when there is no schedule to run on.
_NEVER = "0001-01-01"

# What the API calls each level of access to a project.
ROLES = {"none": "none", "view": "view", "edit": "user"}
_LEVELS = {role: level for level, role in ROLES.items()}


def _require(raw: Any, key: str, kind: str) -> Any:
	if not isinstance(raw, dict):
		raise ApiError(f"Expected a JSON object for {kind}, got {type(raw).__name__}.", status=0)

	if key not in raw:
		raise ApiError(f"{kind} response is missing the {key!r} field. The claude.ai API shape may have changed; keys present: {sorted(raw)}", status=0)

	return raw[key]


def _parse_list(raw: Any, kind: str, build) -> list:
	if not isinstance(raw, list):
		raise ApiError(f"Expected a JSON list of {kind}, got {type(raw).__name__}. The claude.ai API may have added a pagination envelope.", status=0)

	return [build(item) for item in raw]


def _open_page(raw: Any, kind: str) -> tuple[Any, bool]:
	"""The rows of one page of a listing that comes in `{data, pagination}`, plus whether more remain.

	That envelope is the whole reason for preferring such a listing to a bare array: an array cannot express the difference between "that is all of them" and "that is the first thirty", so a truncated answer would be indistinguishable from a complete one.
	"""
	if not isinstance(raw, dict):
		raise ApiError(f"Expected a JSON object for a page of {kind}, got {type(raw).__name__}.", status=0)

	rows = _require(raw, "data", f"{kind.capitalize()} page")
	pagination = raw.get("pagination") or {}

	return rows, bool(pagination.get("has_more"))


def _count_or_none(value: Any) -> int | None:
	"""A token, byte, or page count as a listing reports it, or None for anything that is not a whole number.

	Callers sum, compare, and format these, so a string here would surface later as a bare TypeError or ValueError instead of the typed "unknown" every caller already handles.
	"""
	if isinstance(value, int) and not isinstance(value, bool):
		return value

	return None


def _require_count(raw: Any, key: str, kind: str) -> int:
	value = _count_or_none(_require(raw, key, kind))
	if value is None:
		raise ApiError(f"{kind} response field {key!r} must be a whole number. The claude.ai API shape may have changed.", status=0)

	return value


@dataclass(frozen=True, slots=True)
class Organization:
	uuid: str
	name: str
	capabilities: tuple[str, ...] = ()

	@classmethod
	def parse(cls, raw: Any) -> Self:
		return cls(
			uuid=_require(raw, "uuid", "Organization"),
			name=raw.get("name") or "",
			capabilities=tuple(raw.get("capabilities") or ()),
		)

	@classmethod
	def parse_list(cls, raw: Any) -> list[Self]:
		return _parse_list(raw, "organizations", cls.parse)

	@property
	def is_chat_capable(self) -> bool:
		"""Orgs without these capabilities have no projects to reach."""
		return bool(_CHAT_CAPABILITIES & set(self.capabilities))


def _creator_uuid(raw: Any) -> str | None:
	"""Who created a project, or None when claude.ai did not say so in a shape we know.

	Only the sharing tools need it, so a surprise here must not fail the listing that every tool needs.
	"""
	if not isinstance(raw, dict):
		return None

	return raw.get("uuid") or None


@dataclass(frozen=True, slots=True)
class Project:
	uuid: str
	name: str
	description: str = ""
	instructions: str = ""
	is_private: bool = False
	created_at: str | None = None
	updated_at: str | None = None
	organization_uuid: str | None = None
	creator_uuid: str | None = None

	@classmethod
	def parse(cls, raw: Any, organization_uuid: str | None = None) -> Self:
		return cls(
			uuid=_require(raw, "uuid", "Project"),
			name=raw.get("name") or "",
			description=raw.get("description") or "",
			# The API calls the project instructions `prompt_template`, and sends them only on a single-project fetch — a listing or a create response omits the field, so empty here means "not told", not "empty upstream".
			instructions=raw.get("prompt_template") or "",
			is_private=bool(raw.get("is_private", False)),
			created_at=raw.get("created_at"),
			updated_at=raw.get("updated_at"),
			organization_uuid=organization_uuid,
			creator_uuid=_creator_uuid(raw.get("creator")),
		)

	@classmethod
	def parse_list(cls, raw: Any, organization_uuid: str | None = None) -> list[Self]:
		return _parse_list(raw, "projects", lambda item: cls.parse(item, organization_uuid=organization_uuid))

	@classmethod
	def parse_page(cls, raw: Any, organization_uuid: str | None = None) -> tuple[list[Self], bool]:
		"""One page of the projects listing, plus whether more remain."""
		rows, has_more = _open_page(raw, "projects")

		return cls.parse_list(rows, organization_uuid=organization_uuid), has_more

	def was_created_by(self, person: Person) -> bool | None:
		"""Whether this person created the project, or None when claude.ai did not say who did."""
		if self.creator_uuid is None:
			return None

		return person.uuid == self.creator_uuid


@dataclass(frozen=True, slots=True)
class Person:
	"""Someone in an organization, by their account."""

	uuid: str
	name: str
	email_address: str

	@classmethod
	def parse(cls, raw: Any) -> Self:
		return cls(
			uuid=_require(raw, "uuid", "Account"),
			name=raw.get("full_name") or "",
			email_address=_require(raw, "email_address", "Account") or "",
		)

	@classmethod
	def parse_page(cls, raw: Any) -> tuple[list[Self | None], bool]:
		"""One page of an organization's members, plus whether more remain.

		Every row says what it is, and only `member` has been seen (2026-12-24), so a row of any other kind comes back as None: left out, it would throw off the count that the next page starts from.
		"""
		rows, has_more = _open_page(raw, "members")

		return _parse_list(rows, "members", cls._parse_row), has_more

	@classmethod
	def _parse_row(cls, raw: Any) -> Self | None:
		if _require(raw, "type", "Member") != "member":
			return None

		return cls.parse(_require(_require(raw, "member", "Member"), "account", "Member"))

	def has_address(self, email_address: str) -> bool:
		"""Whether this is the person's address, whatever its letter case; a blank is nobody's, even when an account comes without one."""
		return bool(email_address) and self.email_address.casefold() == email_address.casefold()


@dataclass(frozen=True, slots=True)
class Access:
	"""What one person may do with a project: `view` it, `edit` it, or `none` of that.

	A role with no name here is kept as it came, since calling it either would be a guess.
	"""

	person: Person
	level: str

	@classmethod
	def parse(cls, raw: Any) -> Self:
		role = _require(raw, "role", "Project access")

		return cls(person=Person.parse(_require(raw, "account", "Project access")), level=_LEVELS.get(role, role))

	@classmethod
	def parse_list(cls, raw: Any) -> list[Self]:
		return _parse_list(raw, "project access", cls.parse)


@dataclass(frozen=True, slots=True)
class KnowledgeStats:
	size: int
	max_size: int
	search_threshold: int
	search_mode: bool

	@classmethod
	def parse(cls, raw: Any) -> Self:
		return cls(
			size=_require_count(raw, "knowledge_size", "KnowledgeStats"),
			max_size=_require_count(raw, "max_knowledge_size", "KnowledgeStats"),
			search_threshold=_require_count(raw, "project_knowledge_search_threshold", "KnowledgeStats"),
			search_mode=bool(_require(raw, "use_project_knowledge_search", "KnowledgeStats")),
		)


@dataclass(frozen=True, slots=True)
class Document:
	uuid: str
	file_name: str
	content: str | None = None
	created_at: str | None = None
	estimated_token_count: int | None = None

	@classmethod
	def parse(cls, raw: Any) -> Self:
		return cls(
			uuid=_require(raw, "uuid", "Document"),
			file_name=_require(raw, "file_name", "Document"),
			content=raw.get("content"),
			created_at=raw.get("created_at"),
			estimated_token_count=_count_or_none(raw.get("estimated_token_count")),
		)

	@classmethod
	def parse_list(cls, raw: Any) -> list[Self]:
		return _parse_list(raw, "documents", cls.parse)

	@property
	def is_stub(self) -> bool:
		"""True when this came from a listing that omits content, so a fetch is needed."""
		return self.content is None

	@property
	def characters(self) -> int | None:
		if self.content is None:
			return None

		return len(self.content)


def _original_url(raw: Any) -> str | None:
	"""The URL of an asset that is the file itself, not a rendition of it.

	Tolerant of the variant field going missing, intolerant of it saying anything but `original`: a preview backed up in place of the file would be worse than refusing.
	"""
	if not isinstance(raw, dict):
		return None

	variant = raw.get("file_variant")
	if variant is not None and variant != "original":
		return None

	url = raw.get("url")
	if isinstance(url, str) and url:
		return url

	return None


@dataclass(frozen=True, slots=True)
class UploadedFile:
	"""A file uploaded to a project, through the web UI or by `push_documents`, which the documents endpoint never lists.

	Observed 2026-09-18 at `/organizations/{organization}/projects/{uuid}/files`: a PDF counts toward the project's knowledge size but is a different kind of thing from a document — it has bytes and pages rather than content, and the listing reports no token count for it.
	Observed 2026-09-26: an image is listed with a preview and a thumbnail and no `document_asset` at all, while an HTML or plain text file added through the web UI becomes a text document rather than an upload.
	The reply to an upload (captured 2026-09-26) is the same row, plus a `highres_copy` block nothing here reads, so one parser serves the listing and the upload alike.
	"""

	uuid: str
	file_name: str
	file_kind: str | None = None
	created_at: str | None = None
	size_bytes: int | None = None
	page_count: int | None = None
	# Host-relative, as the API hands it out: it starts with the `/api` that the base URL already ends with, so the transport resolves it against the origin rather than appending it.
	# None when the listing offers no original, as it does for an image (observed 2026-09-26), which has only a preview and a thumbnail; neither is the file.
	download_url: str | None = None

	@classmethod
	def parse(cls, raw: Any) -> Self:
		if not isinstance(raw, dict):
			raise ApiError(f"Expected a JSON object for Uploaded file, got {type(raw).__name__}.", status=0)

		# The capture carried the same value under both keys; either one identifies the file.
		uuid = raw.get("uuid") or _require(raw, "file_uuid", "Uploaded file")
		document_asset = raw.get("document_asset")
		if isinstance(document_asset, dict):
			page_count = _count_or_none(document_asset.get("page_count"))
		else:
			page_count = None

		return cls(
			uuid=uuid,
			file_name=_require(raw, "file_name", "Uploaded file"),
			file_kind=raw.get("file_kind"),
			created_at=raw.get("created_at"),
			size_bytes=_count_or_none(raw.get("size_bytes")),
			page_count=page_count,
			download_url=_original_url(document_asset),
		)

	@classmethod
	def parse_list(cls, raw: Any) -> list[Self]:
		return _parse_list(raw, "uploaded files", cls.parse)


@dataclass(frozen=True, slots=True)
class Chat:
	"""A claude.ai chat, which the API calls a conversation.

	Observed 2026-12-24: unlike a scheduled task, a chat names its project by its plain uuid, both in a listing and when read alone.
	"""

	uuid: str
	name: str
	# Carried because a chat is read, moved, and deleted under its organization, and nothing in the chat itself says which one that is.
	organization_uuid: str
	project_uuid: str | None = None
	created_at: str | None = None
	# When the chat was last used, which a move resets.
	updated_at: str | None = None

	@classmethod
	def parse(cls, raw: Any, organization_uuid: str) -> Self:
		return cls(
			uuid=_require(raw, "uuid", "Chat"),
			# A title cut in the middle of an emoji ends in half of one, which has no form in UTF-8 and would break any result or file name it goes into, so a question mark takes its place.
			name=(raw.get("name") or "").encode("utf-8", errors="replace").decode("utf-8"),
			organization_uuid=organization_uuid,
			project_uuid=raw.get("project_uuid"),
			created_at=raw.get("created_at"),
			updated_at=raw.get("updated_at"),
		)

	@classmethod
	def parse_page(cls, raw: Any, organization_uuid: str) -> tuple[list[Self], bool]:
		"""One page of a project's chats listing, plus whether more remain."""
		rows, has_more = _open_page(raw, "chats")

		return _parse_list(rows, "chats", lambda item: cls.parse(item, organization_uuid=organization_uuid)), has_more


def _prompt_of(ccr: Any) -> str | None:
	"""The instruction a scheduled task will send, from inside the job config.

	It sits four levels down in a replayed event log rather than in a field of its own, so every step is treated as optional: a task whose prompt cannot be found is still a task worth listing, and raising here would make the whole listing fail over one odd row.
	"""
	events = ccr.get("events")
	if not isinstance(events, list) or not events or not isinstance(events[0], dict):
		return None

	data = events[0].get("data")
	if not isinstance(data, dict):
		return None

	message = data.get("message")
	if not isinstance(message, dict):
		return None

	content = message.get("content")

	if isinstance(content, str):
		return content

	return None


def _scheduled_timestamp(value: Any) -> str | None:
	"""A next-run time, or None when the API means "never".

	A manual task reports `0001-01-01T00:00:00Z` — Go's zero time — which would otherwise read as a real date two thousand years ago.
	"""
	if not isinstance(value, str) or not value or value.startswith(_NEVER):
		return None

	return value


@dataclass(frozen=True, slots=True)
class ScheduledTask:
	"""A Cowork scheduled task, which the API calls a trigger."""

	id: str
	name: str
	prompt: str | None = None
	cron_expression: str | None = None
	enabled: bool = False
	next_run_at: str | None = None
	created_at: str | None = None
	updated_at: str | None = None
	chat_project_id: str | None = None
	model: str | None = None

	@classmethod
	def parse(cls, raw: Any) -> Self:
		task_id = _require(raw, "id", "Scheduled task")
		name = _require(raw, "name", "Scheduled task")

		job_config = raw.get("job_config")
		ccr = job_config.get("ccr") if isinstance(job_config, dict) else None
		if not isinstance(ccr, dict):
			ccr = {}
		session_context = ccr.get("session_context")

		return cls(
			id=task_id,
			name=name,
			prompt=_prompt_of(ccr),
			# Absent means manual: a task with no schedule has no cron field rather than an empty one.
			cron_expression=raw.get("cron_expression"),
			# Absent means paused. The API omits this field entirely instead of sending false, so defaulting it to True would report every paused task as running.
			enabled=bool(raw.get("enabled", False)),
			next_run_at=_scheduled_timestamp(raw.get("next_run_at")),
			created_at=raw.get("created_at"),
			updated_at=raw.get("updated_at"),
			chat_project_id=raw.get("chat_project_id"),
			model=session_context.get("model") if isinstance(session_context, dict) else None,
		)

	@classmethod
	def parse_trigger(cls, raw: Any) -> Self:
		"""One task, from the `{trigger}` envelope every single-task response uses."""
		return cls.parse(_require(raw, "trigger", "Scheduled task"))

	@classmethod
	def parse_list(cls, raw: Any) -> list[Self]:
		"""The listing, which wraps its rows in `{data}` but carries no pagination."""
		rows = _require(raw, "data", "Scheduled tasks")
		return _parse_list(rows, "scheduled tasks", cls.parse)

	@property
	def is_manual(self) -> bool:
		"""True when this task only ever runs because somebody asked it to."""
		return self.cron_expression is None

	@property
	def project_uuid(self) -> str | None:
		"""The project this task belongs to, decoded from its chat_project_id."""
		if not self.chat_project_id:
			return None

		return project_uuid_from(self.chat_project_id)
