import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from claude_projects_mcp.client import ClaudeProjectsClient
from claude_projects_mcp.config import Settings
from claude_projects_mcp.errors import ApiError, AuthExpiredError, ClaudeProjectsError, RefusedError

from .fake_transport import FakeClaudeProjectsApi

ORGANIZATION = "organization-1"
PROJECT = "project-1"

needs_permission_bits = pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="Windows has no permission bits for chmod to clear, and root reads a folder whatever they say")


@contextmanager
def locked_out(folder: Path, mode: int) -> Iterator[Path]:
	"""Give `folder` the permission bits `mode` for the duration, then hand the owner full access back so pytest can clean it up."""
	folder.chmod(mode)
	try:
		yield folder
	finally:
		folder.chmod(0o700)


@pytest.fixture
def anyio_backend():
	return "asyncio"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
	"""Settings pointing at a backup directory this test alone owns."""
	return Settings.from_env(
		{
			"CLAUDE_PROJECTS_SESSION_KEY": "sk-ant-sid01-test",
			"CLAUDE_PROJECTS_BACKUP_DIRECTORY": str(tmp_path / "trash"),
		}
	)


async def call(server, tool, **arguments):
	"""Invoke a tool the way an MCP client does, and hand back its parsed answer."""
	# `tool` rather than `name`, so a tool taking a `name` argument can still be called.
	result = await server.call_tool(tool, arguments)
	return json.loads(result.content[0].text)


def not_allowed() -> RefusedError:
	"""What the transport raises when claude.ai turns something down without calling the session key dead."""
	return RefusedError(
		"claude.ai refused the request (HTTP 403), so this account may not be allowed to do that. If the response does not say why and other tools are refused as well, the session key may have expired, and a fresh sessionKey cookie from claude.ai would fix that.",
		status=403,
		body='{"error": {"message": "You may not do that."}}',
	)


def key_expired() -> AuthExpiredError:
	"""What the transport raises when claude.ai calls the session key dead."""
	return AuthExpiredError("claude.ai rejected the session key (HTTP 403). It has probably expired: copy a fresh sessionKey cookie.")


def intercept(api, method: str, react: Callable[[Callable[[], Any]], Any]) -> None:
	"""Answer every `method` request with `react`, which is handed the means to carry the request out, and may choose not to."""
	send = api.request

	def request(sent, path, **arguments):
		if sent != method:
			return send(sent, path, **arguments)

		return react(lambda: send(sent, path, **arguments))

	api.request = request


def ignore(api, method: str) -> None:
	"""Accept the request and do nothing, which is what a write that silently failed looks like."""
	intercept(api, method, lambda carry_out: None)


def fail_the_read_after(api, method: str, path_pattern: str, failure: ClaudeProjectsError | None = None) -> None:
	"""Carry the request out, then fail the read that would show what became of it, with an HTTP 500 unless `failure` says otherwise."""
	if failure is None:
		failure = ApiError("claude.ai returned HTTP 500.", status=500)

	def react(carry_out):
		# Set up first, so that the read fails after a request that was refused as well.
		api.fail_once("GET", path_pattern, failure)
		carry_out()

	intercept(api, method, react)


def lose_the_reply_to(api, method: str) -> None:
	"""Carry the request out, then fail as a timeout would, which says nothing about whether it was carried out."""

	def react(carry_out):
		carry_out()
		raise ApiError("Could not reach claude.ai: timed out.", status=0)

	intercept(api, method, react)


@pytest.fixture
def api() -> FakeClaudeProjectsApi:
	"""A fake API preloaded with one chat-capable organization holding one project."""
	fake = FakeClaudeProjectsApi()
	fake.add_organization(ORGANIZATION, name="Acme", capabilities=["chat", "claude_pro"])
	fake.add_project(ORGANIZATION, PROJECT, name="팀 지식 베이스")
	return fake


@pytest.fixture
def client(api: FakeClaudeProjectsApi) -> ClaudeProjectsClient:
	return ClaudeProjectsClient(api)


@pytest.fixture
def stub_api() -> FakeClaudeProjectsApi:
	"""A fake whose listings omit content, so a separate fetch is needed per document.

	The real API includes content today.
	This covers the fallback, which matters because nothing obliges an undocumented API to keep doing that.
	"""
	fake = FakeClaudeProjectsApi(list_includes_content=False)
	fake.add_organization(ORGANIZATION, name="Acme", capabilities=["chat", "claude_pro"])
	fake.add_project(ORGANIZATION, PROJECT, name="팀 지식 베이스")
	return fake


@pytest.fixture
def stub_client(stub_api: FakeClaudeProjectsApi) -> ClaudeProjectsClient:
	return ClaudeProjectsClient(stub_api)
