"""An in-memory stand-in for the claude.ai API.

Stateful rather than a list of canned responses, because the operations worth testing —
upsert, push — are multi-request sequences whose correctness *is* their ordering. Canned
sequences go brittle the moment a retry is added; a fake that actually holds documents
does not.

Two affordances beyond storage earn their keep:
  * `fail_once` injects a fault at one route, for the crash-midway scenarios
  * `log` records every request, so tests can assert create-happens-before-delete
"""

import re
import urllib.parse
from typing import Any

from claude_projects_mcp.errors import ApiError, NotFoundError
from claude_projects_mcp.identifiers import chat_project_id

_ORGANIZATIONS = re.compile(r"^/organizations$")
_PROJECTS = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects$")
_PROJECTS_V2 = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects_v2$")
_PROJECT = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)$")
_PROJECT_ACCOUNTS = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/accounts$")
_PROJECT_ACCOUNT = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/accounts/(?P<account>[^/]+)$")
# Where the web UI POSTs the people it shares a project with (captured 2026-12-24), as `{"accounts": [{"email_address", "account_uuid"}], "role"}`.
_SHARE_PROJECT = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/accounts_bulk$")
_MEMBERS = re.compile(r"^/organizations/(?P<organization>[^/]+)/members_v2$")
_DOCUMENTS = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/docs$")
_DOCUMENT = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/docs/(?P<document>[^/]+)$")
_KNOWLEDGE_STATS = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/kb/stats$")
_FILES = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/files$")
# Where the web UI POSTs a file it adds to a project's knowledge (captured 2026-09-26), as multipart form data rather than JSON.
_UPLOAD = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/upload$")
# Where the web UI POSTs the uuids of the uploads it removes (captured 2026-09-28), as `{"file_uuids": [...]}`.
_DELETE_UPLOADS = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/files/delete_many$")
# The download URL the files listing hands out (observed 2026-09-18): host-relative, outside the project path, and starting with the `/api` that the base URL already ends with.
_FILE_ASSET = re.compile(r"^/api/(?P<organization>[^/]+)/files/(?P<file>[^/]+)/(?P<variant>[^/]+)$")
# The API calls a chat a conversation. A project's are listed under the project, and each one is read, moved, and deleted under its organization (observed 2026-12-24).
_PROJECT_CHATS = re.compile(r"^/organizations/(?P<organization>[^/]+)/projects/(?P<project>[^/]+)/conversations_v2$")
_CHAT = re.compile(r"^/organizations/(?P<organization>[^/]+)/chat_conversations/(?P<chat>[^/]+)$")
_MOVE_CHATS = re.compile(r"^/organizations/(?P<organization>[^/]+)/chat_conversations/move_many$")
# What the first message of a chat names as the one before it (observed 2026-12-24).
_BEFORE_THE_FIRST_MESSAGE = "00000000-0000-4000-8000-000000000000"
_SCHEDULED_TASKS = re.compile(r"^/organizations/(?P<organization>[^/]+)/cowork/scheduled_tasks$")
_SCHEDULED_TASK = re.compile(r"^/organizations/(?P<organization>[^/]+)/cowork/scheduled_tasks/(?P<task>[^/]+)$")

# Five whitespace-separated fields. The real API rejects anything else with a 400, and so must this.
_CRON = re.compile(r"^\s*(\S+\s+){4}\S+\s*$")


class FakeClaudeProjectsApi:
	"""Implements the Transport protocol against dictionaries."""

	def __init__(self, list_includes_content: bool = True):
		# Whether a documents listing carries content, or only stubs.
		# The spike (2026-08-06) observed the real API including content, so that is the default.
		# The stub path is still exercised deliberately by `stub_api`, because the client must keep coping if an undocumented API changes its mind.
		self.list_includes_content = list_includes_content

		# Whether a documents listing carries estimated_token_count. The real API does; switching this off exercises the path where the sum is unknowable.
		self.list_includes_token_counts = True

		# Whether a files listing carries size_bytes. The capture did; switching this off exercises the path where a download cannot be verified against anything.
		self.list_includes_sizes = True

		self.organizations: list[dict] = []
		self.projects: dict[str, dict] = {}
		self.documents: dict[str, list[dict]] = {}
		self.uploads: dict[str, list[dict]] = {}
		# Knowledge the API counts toward a project that no listing shows: the shape of the gap the real API presented on 2026-09-18, before the files endpoint was known.
		self.unlisted_knowledge: dict[str, int] = {}
		self.scheduled_tasks: dict[str, dict] = {}
		self.chats: dict[str, dict] = {}
		self.members: dict[str, dict] = {}
		# Who has access to each project, by account uuid, under the names the API has for it: `view` and `user`.
		self.roles: dict[str, dict[str, str]] = {}
		self.log: list[tuple[str, str]] = []
		# The JSON body of each logged request, or None for one without, in the same order as `log`.
		self.bodies: list[Any] = []
		self.closed = False

		self._faults: list[tuple[str, re.Pattern, Exception]] = []
		self._sequence = 0

	# ------------------------------------------------------------------ setup

	def add_organization(self, uuid: str, name: str = "Organization", capabilities: list[str] | None = None) -> str:
		if capabilities is None:
			capabilities = ["chat"]

		self.organizations.append({"uuid": uuid, "name": name, "capabilities": capabilities})
		return uuid

	def add_project(
		self,
		organization_uuid: str,
		uuid: str,
		name: str = "Project",
		description: str = "",
		instructions: str = "",
		is_private: bool = False,
		search_threshold: int | None = 50_000,
		max_knowledge_size: int | None = 2_000_000,
		creator_uuid: str = "account-creator",
	) -> str:
		self.projects[uuid] = {
			"uuid": uuid,
			"name": name,
			"description": description,
			"prompt_template": instructions,
			"is_private": is_private,
			"creator": {"uuid": creator_uuid, "full_name": "Creator"},
			"created_at": self._stamp(),
			"updated_at": self._stamp(),
			"_organization": organization_uuid,
			"_search_threshold": search_threshold,
			"_max_knowledge_size": max_knowledge_size,
		}
		self.documents.setdefault(uuid, [])
		return uuid

	def add_document(self, project_uuid: str, file_name: str, content: str, uuid: str | None = None) -> str:
		document = {
			"uuid": uuid or self._next_uuid(),
			"file_name": file_name,
			"content": content,
			"created_at": self._stamp(),
		}
		self.documents.setdefault(project_uuid, []).append(document)
		return document["uuid"]

	def add_upload(
		self,
		project_uuid: str,
		file_name: str,
		data: bytes,
		file_kind: str = "document",
		page_count: int | None = None,
		token_count: int | None = None,
	) -> str:
		"""Put a file uploaded through the web UI in the fake and hand back its uuid.

		`token_count` is what the file adds to the project's knowledge size.
		It defaults to the byte count, which keeps the fake's arithmetic as plain as it is for documents; the real API never reports the number at all.
		"""
		upload = {
			"uuid": self._next_uuid(),
			"file_name": file_name,
			"file_kind": file_kind,
			"created_at": self._stamp(),
			"_data": data,
			"_page_count": page_count,
			"_token_count": len(data) if token_count is None else token_count,
		}
		self.uploads.setdefault(project_uuid, []).append(upload)
		return upload["uuid"]

	def add_scheduled_task(
		self,
		organization_uuid: str,
		name: str = "Task",
		prompt: str = "Do the thing.",
		project_uuid: str | None = None,
		cron_expression: str | None = None,
		enabled: bool = True,
		model: str | None = None,
	) -> str:
		"""Put a task in the fake and hand back its id.

		The id is always generated rather than accepted, like the real API's: nothing needs to choose one, and taking it as an argument only invited callers to invent ids that a real trigger could never have.
		"""
		task_id = self._next_task_id()
		self.scheduled_tasks[task_id] = {
			"id": task_id,
			"name": name,
			"prompt": prompt,
			"cron_expression": cron_expression,
			"enabled": enabled,
			"model": model,
			"created_at": self._stamp(),
			"updated_at": self._stamp(),
			"_organization": organization_uuid,
			"_project": project_uuid,
		}

		return task_id

	def add_chat(self, organization_uuid: str, name: str = "Chat", project_uuid: str | None = None, texts: tuple[str, ...] = ("hello",)) -> str:
		"""Put a chat with one message for each of `texts` in the fake and hand back its uuid; without a project it is a chat outside any."""
		uuid = self._next_uuid()
		self.chats[uuid] = {
			"uuid": uuid,
			"name": name,
			"project_uuid": project_uuid,
			"created_at": self._stamp(),
			"updated_at": self._stamp(),
			"current_leaf_message_uuid": f"{uuid}-message-{len(texts)}",
			"_organization": organization_uuid,
			"_texts": texts,
		}

		return uuid

	def add_member(self, organization_uuid: str, name: str, email_address: str, uuid: str | None = None) -> str:
		"""Put a person in an organization and hand back their account's uuid."""
		account_uuid = uuid or self._next_uuid()
		self.members[account_uuid] = {"uuid": account_uuid, "full_name": name, "email_address": email_address, "_organization": organization_uuid}

		return account_uuid

	def fail_once(self, method: str, path_pattern: str, exception: Exception) -> None:
		"""Make the next matching request raise, then behave normally again."""
		self._faults.append((method.upper(), re.compile(path_pattern), exception))

	def document_names(self, project_uuid: str) -> list[str]:
		return [document["file_name"] for document in self.documents.get(project_uuid, [])]

	def content_of(self, project_uuid: str, file_name: str) -> list[str]:
		return [document["content"] for document in self.documents.get(project_uuid, []) if document["file_name"] == file_name]

	def methods_logged(self) -> list[str]:
		return [method for method, _ in self.log]

	def bodies_logged(self) -> list[Any]:
		return list(self.bodies)

	# -------------------------------------------------------------- transport

	def request(self, method: str, path: str, *, json_body: dict | None = None) -> Any:
		method = method.upper()
		self.log.append((method, path))
		self.bodies.append(json_body)
		self._maybe_fail(method, path)

		route, _, query = path.partition("?")
		parameters = dict(urllib.parse.parse_qsl(query))

		if method == "GET":
			return self._get(route, parameters)

		if method == "POST":
			return self._post(path, json_body or {})

		if method == "PUT":
			return self._put(path, json_body or {})

		if method == "PATCH":
			return self._patch(path, json_body or {})

		if method == "DELETE":
			return self._delete(path)

		raise ApiError(f"FakeClaudeProjectsApi has no route for {method} {path}", status=405)

	def request_bytes(self, url: str) -> bytes:
		self.log.append(("GET", url))
		self.bodies.append(None)
		self._maybe_fail("GET", url)

		match = _FILE_ASSET.match(url)
		if not match:
			raise ApiError(f"FakeClaudeProjectsApi has no route for GET {url}", status=404)

		for project_uuid, uploads in self.uploads.items():
			project = self.projects.get(project_uuid)
			if project is None or project["_organization"] != match["organization"]:
				continue

			for upload in uploads:
				if upload["uuid"] == match["file"]:
					return upload["_data"]

		raise NotFoundError(f"No uploaded file {match['file']}")

	def upload_file(self, path: str, *, file_name: str, data: bytes, content_type: str) -> Any:
		"""Take a file the way the upload endpoint does (captured 2026-09-26) and answer with the row the files listing will show for it.

		The real server answered that capture with the listing row plus a `highres_copy` block nothing here reads, so the fake answers with the row alone.
		The name it stores is not always the name it was sent: `Coffeevore (scaled).png` was listed as `Coffeevore scaled.png`, so the fake drops parentheses too; whatever else the real sanitizing does is unobserved.
		Only PDFs and images have been seen kept as uploads, so a PDF becomes a document upload with an original and anything else an image with renditions; what the real server makes of another kind is unknown.
		"""
		self.log.append(("POST", path))
		self.bodies.append(None)
		self._maybe_fail("POST", path)

		match = _UPLOAD.match(path)
		if not match:
			raise ApiError(f"FakeClaudeProjectsApi has no route for POST {path} as an upload", status=404)

		self._find_project(match["project"])
		if content_type == "application/pdf":
			file_kind = "document"
		else:
			file_kind = "image"

		uuid = self.add_upload(match["project"], file_name.replace("(", "").replace(")", ""), data, file_kind=file_kind)
		[upload] = [upload for upload in self.uploads[match["project"]] if upload["uuid"] == uuid]
		return self._public_upload(upload, match["organization"])

	def close(self) -> None:
		self.closed = True

	# ---------------------------------------------------------------- routing

	def _get(self, path: str, parameters: dict[str, str]) -> Any:
		if _ORGANIZATIONS.match(path):
			return [dict(organization) for organization in self.organizations]

		match = _PROJECTS_V2.match(path)
		if match:
			return self._projects_page(match["organization"], parameters)

		match = _PROJECT.match(path)
		if match:
			return self._public_project(self._find_project(match["project"]))

		match = _PROJECT_ACCOUNTS.match(path)
		if match:
			self._find_project(match["project"])

			return [self._public_access(match["project"], account_uuid, role) for account_uuid, role in self.roles.get(match["project"], {}).items()]

		match = _MEMBERS.match(path)
		if match:
			return self._members_page(match["organization"], parameters)

		match = _DOCUMENTS.match(path)
		if match:
			self._find_project(match["project"])
			return [self._public_document(document, with_content=self.list_includes_content) for document in self.documents.get(match["project"], [])]

		match = _DOCUMENT.match(path)
		if match:
			return self._public_document(self._find_document(match["project"], match["document"]), with_content=True)

		match = _FILES.match(path)
		if match:
			self._find_project(match["project"])
			return [self._public_upload(upload, match["organization"]) for upload in self.uploads.get(match["project"], [])]

		match = _PROJECT_CHATS.match(path)
		if match:
			self._find_project(match["project"])

			return self._page([self._public_chat(chat) for chat in self.chats.values() if chat["project_uuid"] == match["project"]], parameters)

		match = _CHAT.match(path)
		if match:
			chat = self._find_chat(match["organization"], match["chat"])

			return {**self._public_chat(chat), "chat_messages": self._chat_messages(chat, with_content=parameters.get("rendering_mode") == "messages")}

		match = _KNOWLEDGE_STATS.match(path)
		if match:
			project = self._find_project(match["project"])
			search_threshold = project["_search_threshold"]
			max_knowledge_size = project["_max_knowledge_size"]
			if search_threshold is None or max_knowledge_size is None:
				raise NotFoundError(f"No kb stats for project {match['project']}")

			documents = self.documents.get(match["project"], [])
			knowledge_size = sum(len(document["content"]) for document in documents if document.get("content") is not None)
			# Uploads count toward the size without appearing in the documents listing, which is exactly the gap the real API showed on 2026-09-18.
			knowledge_size += sum(upload["_token_count"] for upload in self.uploads.get(match["project"], []))
			knowledge_size += self.unlisted_knowledge.get(match["project"], 0)
			search_mode = knowledge_size > search_threshold
			return {
				"knowledge_size": knowledge_size,
				"max_knowledge_size": max_knowledge_size,
				"project_knowledge_search_threshold": search_threshold,
				"use_project_knowledge_search": search_mode,
			}

		match = _SCHEDULED_TASKS.match(path)
		if match:
			# The real listing ignores every query parameter it is given, so the fake must not pretend to filter either.
			rows = [self._public_task(task) for task in self.scheduled_tasks.values() if task["_organization"] == match["organization"]]
			return {"data": rows}

		match = _SCHEDULED_TASK.match(path)
		if match:
			return {"trigger": self._public_task(self._find_task(match["task"]))}

		raise ApiError(f"FakeClaudeProjectsApi has no route for GET {path}", status=404)

	def _post(self, path: str, body: dict) -> Any:
		match = _PROJECTS.match(path)
		if match:
			return self._create_project(match["organization"], body)

		match = _SCHEDULED_TASKS.match(path)
		if match:
			return self._create_scheduled_task(match["organization"], body)

		match = _DELETE_UPLOADS.match(path)
		if match:
			return self._delete_uploads(match["project"], body)

		match = _MOVE_CHATS.match(path)
		if match:
			return self._move_chats(match["organization"], body)

		match = _SHARE_PROJECT.match(path)
		if match:
			return self._share_project(match["organization"], match["project"], body)

		match = _DOCUMENTS.match(path)
		if match:
			return self._create_document(match["project"], body)

		raise ApiError(f"FakeClaudeProjectsApi has no route for POST {path}", status=404)

	def _create_document(self, project_uuid: str, body: dict) -> dict:
		self._find_project(project_uuid)
		if "file_name" not in body or "content" not in body:
			raise ApiError(f"POST body must carry file_name and content, got {sorted(body)}", status=400)

		# The real API tolerates two documents sharing a file_name, which is what makes create-before-delete safe.
		# The fake must tolerate it too.
		document = {
			"uuid": self._next_uuid(),
			"file_name": body["file_name"],
			"content": body["content"],
			"created_at": self._stamp(),
		}
		self.documents.setdefault(project_uuid, []).append(document)
		return self._public_document(document, with_content=True)

	def _put(self, path: str, body: dict) -> Any:
		match = _PROJECT_ACCOUNT.match(path)
		if match:
			return self._change_role(match["project"], match["account"], body)

		match = _PROJECT.match(path)
		if not match:
			raise ApiError(f"FakeClaudeProjectsApi has no route for PUT {path}", status=404)

		project = self._find_project(match["project"])

		# The real API takes a partial body: whatever is absent keeps its current value.
		for key in ("name", "description", "prompt_template", "is_private"):
			if key in body:
				project[key] = body[key]

		project["updated_at"] = self._stamp()
		return self._public_project(project)

	def _patch(self, path: str, body: dict) -> Any:
		match = _SCHEDULED_TASK.match(path)
		if not match:
			raise ApiError(f"FakeClaudeProjectsApi has no route for PATCH {path}", status=404)

		task = self._find_task(match["task"])

		if "cron_expression" in body and body["cron_expression"] is not None and not _CRON.match(str(body["cron_expression"])):
			raise ApiError("The request is invalid.", status=400)

		for key in ("name", "prompt", "cron_expression", "enabled", "model"):
			if key in body:
				task[key] = body[key]

		task["updated_at"] = self._stamp()
		return {"trigger": self._public_task(task)}

	def _delete(self, path: str) -> Any:
		match = _SCHEDULED_TASK.match(path)
		if match:
			task = self._find_task(match["task"])
			del self.scheduled_tasks[task["id"]]
			# The real API answers a delete with a body rather than an empty 204.
			return {"deleted_session_count": 0}

		match = _PROJECT.match(path)
		if match:
			project = self._find_project(match["project"])
			del self.projects[project["uuid"]]
			self.documents.pop(project["uuid"], None)
			self.uploads.pop(project["uuid"], None)
			return None

		match = _CHAT.match(path)
		if match:
			# The real API answers `null` whether or not there was a chat left to delete (observed 2026-12-24).
			chat = self.chats.get(match["chat"])
			if chat is not None and chat["_organization"] == match["organization"]:
				del self.chats[chat["uuid"]]

			return None

		match = _DOCUMENT.match(path)
		if not match:
			raise ApiError(f"FakeClaudeProjectsApi has no route for DELETE {path}", status=404)

		# An upload's uuid is not a document's, so this 404s for one, as the real route did in the live suite (2026-09-28).
		document = self._find_document(match["project"], match["document"])
		self.documents[match["project"]].remove(document)
		return None

	def _delete_uploads(self, project_uuid: str, body: dict) -> None:
		"""Remove uploads the way the web UI does (captured 2026-09-28), answering `null` as the capture did.

		What the real server says about a uuid the project does not hold is unknown; the fake answers 404 and removes nothing, so a caller that swallows the answer is caught here rather than on claude.ai.
		"""
		self._find_project(project_uuid)
		uuids = body.get("file_uuids")
		if not isinstance(uuids, list) or not uuids or set(body) != {"file_uuids"}:
			raise ApiError(f"delete_many must carry a list of uuids as {{'file_uuids': [...]}}, as the web UI does, got {body!r}", status=400)

		uploads = [self._find_upload(project_uuid, uuid) for uuid in uuids]
		if None in uploads:
			raise NotFoundError(f"No upload among {uuids} in project {project_uuid}")

		for upload in uploads:
			self.uploads[project_uuid].remove(upload)

		return None

	def _move_chats(self, organization_uuid: str, body: dict) -> dict:
		"""Move chats the way the web UI does (captured 2026-12-24), resetting when each was last used, as every real move did.

		The names and types in the answer are the real ones, but what `moved` holds was not recorded, and neither was what becomes of a chat that cannot be moved.
		"""
		uuids = body.get("conversation_uuids")
		if not isinstance(uuids, list) or not uuids or set(body) != {"conversation_uuids", "project_uuid"}:
			raise ApiError(f"move_many must carry a list of uuids and a project as {{'conversation_uuids': [...], 'project_uuid': '...'}}, as the web UI does, got {body!r}", status=400)

		self._find_project(body["project_uuid"])
		for chat in [self._find_chat(organization_uuid, uuid) for uuid in uuids]:
			chat["project_uuid"] = body["project_uuid"]
			chat["updated_at"] = self._stamp()

		return {"moved": uuids, "failed": [], "failed_reasons": {}}

	def _projects_page(self, organization_uuid: str, parameters: dict[str, str]) -> dict:
		rows = [self._public_project(project, with_instructions=False) for project in self.projects.values() if project["_organization"] == organization_uuid]

		return self._page(rows, parameters)

	@staticmethod
	def _page(rows: list[dict], parameters: dict[str, str]) -> dict:
		"""One page of a paginated listing, envelope and all."""
		limit = int(parameters.get("limit", 30))
		offset = int(parameters.get("offset", 0))
		window = rows[offset : offset + limit]

		return {
			"data": window,
			"pagination": {
				"total": len(rows),
				"limit": limit,
				"offset": offset,
				"has_more": offset + len(window) < len(rows),
			},
		}

	def _create_project(self, organization_uuid: str, body: dict) -> dict:
		# The real API rejects a create without a description, even an empty one.
		for required in ("name", "description"):
			if required not in body:
				raise ApiError(f"{required}: Field required", status=400)

		uuid = self._next_project_uuid()
		self.add_project(
			organization_uuid,
			uuid,
			name=body["name"],
			description=body["description"],
			is_private=bool(body.get("is_private", False)),
		)
		# The create response omits prompt_template, exactly like the listing.
		return self._public_project(self.projects[uuid], with_instructions=False)

	def _members_page(self, organization_uuid: str, parameters: dict[str, str]) -> dict:
		"""An organization's members, narrowed by a `search` that matches any part of a name or an address."""
		wanted = parameters.get("search", "").casefold()
		rows = []
		for member in self.members.values():
			if member["_organization"] == organization_uuid and wanted in f"{member['full_name']} {member['email_address']}".casefold():
				rows.append({"type": "member", "member": {"account": self._public_account(member), "role": "user", "seat_tier": "team_tier_1"}})

		return self._page(rows, parameters)

	def _share_project(self, organization_uuid: str, project_uuid: str, body: dict) -> None:
		self._find_project(project_uuid)
		if body["role"] not in ("view", "user"):
			raise ApiError(f"role: {body['role']!r} is not a role", status=400)

		for target in body["accounts"]:
			member = self.members.get(target["account_uuid"])
			if member is None or member["_organization"] != organization_uuid or member["email_address"] != target["email_address"]:
				raise NotFoundError("No such member")

			self.roles.setdefault(project_uuid, {})[target["account_uuid"]] = body["role"]

	def _change_role(self, project_uuid: str, account_uuid: str, body: dict) -> dict:
		roles = self.roles.get(project_uuid, {})
		if account_uuid not in roles:
			raise NotFoundError(f"Account {account_uuid} has no access to project {project_uuid}")

		if body["role"] == "none":
			del roles[account_uuid]
		else:
			roles[account_uuid] = body["role"]

		return self._public_access(project_uuid, account_uuid, body["role"])

	def _create_scheduled_task(self, organization_uuid: str, body: dict) -> dict:
		if "name" not in body:
			raise ApiError("name: Field required", status=400)

		cron = body.get("cron_expression")
		if cron is not None and not _CRON.match(str(cron)):
			raise ApiError("The request is invalid.", status=400)

		# `model` is deliberately not validated: the real API accepts any string, which is exactly why the tool layer warns about one that looks wrong.
		task_id = self.add_scheduled_task(
			organization_uuid,
			name=body["name"],
			prompt=body.get("prompt", ""),
			project_uuid=body.get("project_uuid"),
			cron_expression=cron,
			model=body.get("model"),
		)

		return {"trigger": self._public_task(self.scheduled_tasks[task_id])}

	# ---------------------------------------------------------------- helpers

	def _maybe_fail(self, method: str, path: str) -> None:
		for index, (fault_method, pattern, exception) in enumerate(self._faults):
			if fault_method == method and pattern.search(path):
				del self._faults[index]
				raise exception

	def _find_project(self, uuid: str) -> dict:
		if uuid not in self.projects:
			raise NotFoundError(f"No project {uuid}")

		return self.projects[uuid]

	def _find_task(self, task_id: str) -> dict:
		if task_id not in self.scheduled_tasks:
			raise NotFoundError(f"No scheduled task {task_id}")

		return self.scheduled_tasks[task_id]

	def _find_chat(self, organization_uuid: str, chat_uuid: str) -> dict:
		chat = self.chats.get(chat_uuid)
		if chat is None or chat["_organization"] != organization_uuid:
			raise NotFoundError(f"No chat {chat_uuid} in organization {organization_uuid}")

		return chat

	def _find_upload(self, project_uuid: str, upload_uuid: str) -> dict | None:
		for upload in self.uploads.get(project_uuid, []):
			if upload["uuid"] == upload_uuid:
				return upload

		return None

	def _find_document(self, project_uuid: str, document_uuid: str) -> dict:
		for document in self.documents.get(project_uuid, []):
			if document["uuid"] == document_uuid:
				return document

		raise NotFoundError(f"No document {document_uuid} in project {project_uuid}")

	@staticmethod
	def _public_project(project: dict, with_instructions: bool = True) -> dict:
		public = {key: value for key, value in project.items() if not key.startswith("_")}
		if not with_instructions:
			# The real listing and create responses omit prompt_template (spike, 2026-08-06), so `instructions` parses as empty from either.
			# Only the single-project fetch and the update response carry it.
			public.pop("prompt_template", None)

		return public

	@staticmethod
	def _public_account(member: dict) -> dict:
		return {key: value for key, value in member.items() if not key.startswith("_")}

	def _public_access(self, project_uuid: str, account_uuid: str, role: str) -> dict:
		return {"project_uuid": project_uuid, "role": role, "account": self._public_account(self.members[account_uuid])}

	@staticmethod
	def _public_chat(chat: dict) -> dict:
		return {key: value for key, value in chat.items() if not key.startswith("_")}

	@staticmethod
	def _chat_messages(chat: dict, with_content: bool) -> list[dict]:
		"""The chat's messages, each naming the one before it and carrying its `content` blocks only when the read asked for them, as the real ones do (observed 2026-12-24)."""
		messages, parent = [], _BEFORE_THE_FIRST_MESSAGE
		for number, text in enumerate(chat["_texts"], start=1):
			message: dict[str, Any] = {"uuid": f"{chat['uuid']}-message-{number}", "parent_message_uuid": parent, "sender": "human", "text": text, "truncated": False, "attachments": [], "files": []}
			if with_content:
				message["content"] = [{"type": "text", "text": text}]

			messages.append(message)
			parent = message["uuid"]

		return messages

	@staticmethod
	def _public_task(task: dict) -> dict:
		"""A trigger shaped the way the real API shapes one.

		The omissions are the point: a paused task carries no `enabled` key at all and a manual one carries no `cron_expression`, so a client that defaults either field the obvious way is caught here rather than in production.
		"""
		public: dict[str, Any] = {
			"id": task["id"],
			"name": task["name"],
			"created_at": task["created_at"],
			"updated_at": task["updated_at"],
			"job_config": {
				"ccr": {
					"title": task["name"],
					"events": [{"data": {"type": "user", "message": {"role": "user", "content": task["prompt"]}}}],
				}
			},
		}

		if task["enabled"]:
			public["enabled"] = True

		if task["cron_expression"]:
			public["cron_expression"] = task["cron_expression"]
			public["next_run_at"] = "2026-08-10T00:05:23.848718590Z"
		else:
			public["next_run_at"] = "0001-01-01T00:00:00Z"

		if task["model"]:
			public["job_config"]["ccr"]["session_context"] = {"model": task["model"]}

		if task["_project"]:
			public["chat_project_id"] = chat_project_id(task["_project"])

		return public

	def _public_document(self, document: dict, with_content: bool) -> dict:
		public = dict(document)
		content = public.get("content")
		if content is not None and self.list_includes_token_counts:
			public["estimated_token_count"] = len(content)

		if not with_content:
			del public["content"]

		return public

	def _public_upload(self, upload: dict, organization_uuid: str) -> dict:
		"""An uploaded file shaped the way the files listing shapes one, observed 2026-09-18 for PDFs and 2026-09-26 for an image.

		A document's original sits under `document_asset`, and the listing never reports a token count, so nothing can add these up to the knowledge size.
		An image has a preview and a thumbnail instead, and its row omits `document_asset` rather than sending it null; the fake keeps the preview to the fields the parser looks at.
		"""
		public: dict[str, Any] = {
			"uuid": upload["uuid"],
			"file_uuid": upload["uuid"],
			"file_name": upload["file_name"],
			"file_kind": upload["file_kind"],
			"created_at": upload["created_at"],
			"preview_asset": None,
		}

		if self.list_includes_sizes:
			public["size_bytes"] = len(upload["_data"])

		if upload["file_kind"] == "document":
			public["document_asset"] = {
				"url": f"/api/{organization_uuid}/files/{upload['uuid']}/document_pdf",
				"file_variant": "original",
				"page_count": upload["_page_count"],
				"token_count": None,
			}
		else:
			public["preview_asset"] = {
				"url": f"/api/{organization_uuid}/files/{upload['uuid']}/preview",
				"file_variant": "preview",
			}

		return public

	def _next_uuid(self) -> str:
		self._sequence += 1
		# Uuid-shaped like the real API's, so the client's uuid-versus-file-name heuristic routes these exactly as it routes real ones.
		# The sequence sits in the first group because `filenames.deduplicate` disambiguates with `uuid[:8]`, like the random opening of a real uuid does.
		return f"{self._sequence:08d}-0000-4000-8000-000000000000"

	def _next_project_uuid(self) -> str:
		self._sequence += 1
		return f"project-{self._sequence:04d}"

	def _next_task_id(self) -> str:
		self._sequence += 1
		# Prefixed like the real trigger ids, so nothing can quietly start treating one as a uuid.
		return f"trig_{self._sequence:022d}"

	def _stamp(self) -> str:
		"""Monotonic timestamps, so 'newest' is well-defined in tests."""
		self._sequence += 1
		return f"2026-08-06T00:00:{self._sequence:02d}Z"
