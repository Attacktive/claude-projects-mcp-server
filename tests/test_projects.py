"""Project CRUD at the client level.

Documents live inside projects, so the same account can now create and destroy the containers as well as their contents.
Deleting a project takes every document with it, which is why the destructive half of this is deliberately awkward to reach — see the `delete_project` tool in server.py for the confirmation gate.
"""

import pytest

from claude_projects_mcp.client import ClaudeProjectsClient
from claude_projects_mcp.errors import ApiError, CloudflareBlockedError, ConfigError, NotFoundError, RateLimitedError

from .conftest import ORGANIZATION, PROJECT, fail_the_read_after, ignore, intercept, key_expired, lose_the_reply_to, not_allowed


class TestCreate:
	def test_creates_a_project_and_returns_it(self, client):
		project = client.create_project("Nový projekt", description="shared notes")

		assert project.uuid
		assert project.name == "Nový projekt"
		assert project.description == "shared notes"

	def test_the_new_project_is_really_there(self, api, client):
		created = client.create_project("Second")

		assert created.uuid in api.projects

	def test_description_is_sent_even_when_empty(self, api, client):
		"""The real API answers 400 'description: Field required' without it."""
		client.create_project("No description")

		assert api.projects, "the fake rejects a create with no description, as the API does"

	def test_created_project_carries_its_owning_org(self, client):
		assert client.create_project("Owned").organization_uuid == ORGANIZATION

	def test_instructions_are_applied_when_given(self, client):
		"""The create endpoint has no field for them, so this costs a follow-up update."""
		project = client.create_project("Guided", instructions="Answer in Korean.")

		assert project.instructions == "Answer in Korean."

	def test_no_pointless_update_when_no_instructions_are_given(self, api, client):
		client.create_project("Plain")

		assert "PUT" not in api.methods_logged()

	def test_privacy_is_honoured(self, client):
		assert client.create_project("Mine", is_private=True).is_private is True
		assert client.create_project("Ours").is_private is False

	def test_targets_the_named_org(self, api):
		api.add_organization("organization-2", capabilities=["chat"])
		client = ClaudeProjectsClient(api)

		created = client.create_project("Elsewhere", organization_id="organization-2")

		assert created.organization_uuid == "organization-2"
		assert api.projects[created.uuid]["_organization"] == "organization-2"

	def test_the_only_org_needs_no_saying(self, client):
		assert client.create_project("Obvious").organization_uuid == ORGANIZATION

	def test_several_orgs_and_no_hint_is_a_refusal_that_names_them(self, api):
		api.add_organization("organization-2", name="Other Team", capabilities=["chat"])
		client = ClaudeProjectsClient(api)

		with pytest.raises(ConfigError) as exception_info:
			client.create_project("Ambiguous")

		message = str(exception_info.value)
		assert "organization-2" in message and ORGANIZATION in message, "should name the candidates"
		assert "organization_id" in message, "should say how to settle it"

	def test_a_new_project_needs_no_search_to_be_used(self, api, client):
		"""Creating it already told us the organization, so the next call must not rescan."""
		created = client.create_project("Fresh")
		before = len(api.log)

		assert client.resolve_organization_for_project(created.uuid) == ORGANIZATION
		assert len(api.log) == before


class TestRead:
	def test_fetches_one_project_with_its_instructions(self, api, client):
		api.add_project(ORGANIZATION, "project-2", name="Guided", instructions="Be brief.")

		assert client.get_project("project-2").instructions == "Be brief."

	def test_a_listing_carries_no_instructions(self, api, client):
		"""Observed 2026-08-06: the listing omits prompt_template, the single fetch has it."""
		api.add_project(ORGANIZATION, "project-2", name="Guided", instructions="Be brief.")

		listed = next(project for project in client.list_projects() if project.uuid == "project-2")

		assert listed.instructions == ""

	def test_a_creator_in_an_unknown_shape_does_not_break_the_listing(self, api, client):
		"""Only the sharing tools need to know who it is, and every tool needs the listing."""
		api.projects[PROJECT]["creator"] = "account-creator"

		assert [(project.uuid, project.creator_uuid) for project in client.list_projects()] == [(PROJECT, None)]

	def test_an_unknown_project_is_not_found(self, client):
		with pytest.raises(NotFoundError):
			client.get_project("project-nope")


class TestUpdate:
	def test_renames_a_project(self, client):
		assert client.update_project(PROJECT, name="Renamed").name == "Renamed"

	def test_sets_instructions_under_the_name_the_api_uses(self, api, client):
		client.update_project(PROJECT, instructions="Answer in Korean.")

		assert api.projects[PROJECT]["prompt_template"] == "Answer in Korean."

	def test_leaves_untouched_fields_alone(self, api, client):
		"""A partial body is the whole point: this must not blank the other fields."""
		api.projects[PROJECT]["description"] = "keep me"

		client.update_project(PROJECT, name="Renamed")

		assert api.projects[PROJECT]["description"] == "keep me"

	def test_an_empty_string_still_clears_a_field(self, api, client):
		"""None means 'leave alone'; '' means 'make it empty'. They must not be confused."""
		api.projects[PROJECT]["description"] = "clear me"

		client.update_project(PROJECT, description="")

		assert api.projects[PROJECT]["description"] == ""

	def test_updating_nothing_is_refused_rather_than_sent(self, api, client):
		with pytest.raises(ValueError):
			client.update_project(PROJECT)

		assert "PUT" not in api.methods_logged(), "a no-op must not cost a request"

	def test_an_unknown_project_is_not_found(self, client):
		with pytest.raises(NotFoundError):
			client.update_project("project-nope", name="Ghost")


class TestDelete:
	def test_deletes_the_project(self, api, client):
		assert client.delete_project(PROJECT) is True
		assert PROJECT not in api.projects

	def test_deleting_twice_is_not_an_error(self, client):
		"""A teammate deleting it first reached the same end state."""
		client.delete_project(PROJECT)

		assert client.delete_project(PROJECT) is False

	def test_the_documents_go_with_it(self, api, client):
		api.add_document(PROJECT, "notes.md", "hello")

		client.delete_project(PROJECT)

		assert PROJECT not in api.documents

	def test_the_stale_org_mapping_is_forgotten(self, api, client):
		"""Otherwise a re-created uuid would resolve against a cached, possibly wrong organization."""
		client.resolve_organization_for_project(PROJECT)
		client.delete_project(PROJECT)

		assert PROJECT not in client._project_organizations

	def test_a_delete_that_did_nothing_is_an_error(self, api, client):
		"""What claude.ai did on 2026-12-28: it accepted the request, and the project stayed."""
		ignore(api, "DELETE")

		with pytest.raises(ApiError) as exception_info:
			client.delete_project(PROJECT)

		assert "still listed" in str(exception_info.value)
		assert "accepted the request" in str(exception_info.value)

	def test_deleting_once_more_after_that_works(self, api, client):
		"""It did on 2026-12-28, so it is what the error suggests."""
		send = api.request
		ignore(api, "DELETE")
		with pytest.raises(ApiError, match="once more"):
			client.delete_project(PROJECT)

		api.request = send

		assert client.delete_project(PROJECT) is True

	def test_a_project_that_was_still_listed_is_looked_for_again_next_time(self, api, client):
		"""The delete may land late, and then the second try that the error suggests would end in a bare 404."""
		ignore(api, "DELETE")
		with pytest.raises(ApiError, match="once more"):
			client.delete_project(PROJECT)

		del api.projects[PROJECT]

		with pytest.raises(NotFoundError, match="in any organization"):
			client.get_project(PROJECT)

	def test_a_404_for_a_project_that_is_still_listed_is_an_error(self, api, client):
		"""How 0.8.0 went wrong with uploads: a 404 meant the wrong request, and was read as "already gone"."""
		api.fail_once("DELETE", "/projects/", NotFoundError("Not found (HTTP 404)"))

		with pytest.raises(ApiError) as exception_info:
			client.delete_project(PROJECT)

		assert "still listed" in str(exception_info.value)
		assert "HTTP 404" in str(exception_info.value)

	def test_a_project_somebody_else_deleted_first_was_already_gone(self, api, client):
		client.resolve_organization_for_project(PROJECT)
		del api.projects[PROJECT]

		assert client.delete_project(PROJECT) is False

	@pytest.mark.parametrize(
		("failure", "deleted"),
		[
			pytest.param(key_expired(), False, id="dead key"),
			pytest.param(not_allowed(), False, id="403"),
			pytest.param(CloudflareBlockedError("Cloudflare answered instead of the API (HTTP 403)."), False, id="challenge"),
			pytest.param(RateLimitedError("claude.ai rate-limited the request (HTTP 429).", retry_after=0), False, id="429"),
			pytest.param(ApiError("claude.ai returned HTTP 400.", status=400), False, id="400"),
			pytest.param(ApiError("claude.ai returned HTTP 500.", status=500), True, id="500"),
		],
	)
	def test_a_refused_delete_takes_no_credit_for_a_project_that_is_gone(self, api, client, failure, deleted):
		"""Somebody else deleted it, or this account can no longer see it; only a failure that says nothing about the outcome leaves it to the list."""

		def react(carry_out):
			api.projects.pop(PROJECT, None)
			raise failure

		intercept(api, "DELETE", react)

		assert client.delete_project(PROJECT) is deleted

	def test_a_delete_that_cannot_be_checked_says_so(self, api, client):
		fail_the_read_after(api, "DELETE", "/projects_v2")

		with pytest.raises(ApiError) as exception_info:
			client.delete_project(PROJECT)

		assert "could not be listed again" in str(exception_info.value)
		assert "HTTP 500" in str(exception_info.value)

	def test_a_refused_delete_that_cannot_be_checked_says_that_too(self, api, client):
		"""It means that the project is most likely still there."""
		api.fail_once("DELETE", "/projects/", not_allowed())
		fail_the_read_after(api, "DELETE", "/projects_v2")

		with pytest.raises(ApiError) as exception_info:
			client.delete_project(PROJECT)

		assert "HTTP 500" in str(exception_info.value)
		assert "HTTP 403" in str(exception_info.value)

	def test_a_delete_whose_reply_was_lost_counts_when_the_project_is_gone(self, api, client):
		lose_the_reply_to(api, "DELETE")

		assert client.delete_project(PROJECT) is True

	def test_a_refused_delete_does_not_blame_the_session_key(self, api, client):
		"""The key has just listed the projects, so it is claude.ai's reason that counts."""
		api.fail_once("DELETE", "/projects/", not_allowed())

		with pytest.raises(ApiError) as exception_info:
			client.delete_project(PROJECT)

		assert "expired" not in str(exception_info.value)
		assert "may not be allowed" in str(exception_info.value)
		assert "You may not do that." in str(exception_info.value)


class TestPagination:
	"""The listing is paginated, and a prefix must never pass for the whole thing.

	The older endpoint returned a bare array, which could not say whether more remained.
	This one does, so "no such project in this organization" is now a real answer rather than a guess about how many the server felt like sending.
	"""

	def test_every_page_is_walked(self, api):
		for index in range(250):
			api.add_project(ORGANIZATION, f"project-{index:03d}")

		client = ClaudeProjectsClient(api)

		assert len(client.list_projects()) == 251, "one from the fixture plus 250"

	def test_a_project_on_a_later_page_still_resolves(self, api):
		for index in range(250):
			api.add_project(ORGANIZATION, f"project-{index:03d}")

		client = ClaudeProjectsClient(api)

		assert client.resolve_organization_for_project("project-249") == ORGANIZATION

	def test_a_small_account_costs_a_single_page(self, api, client):
		client.list_projects()

		pages = [path for _, path in api.log if "projects_v2" in path]
		assert len(pages) == 1

	def test_a_listing_that_never_ends_is_refused_rather_than_truncated(self):
		class NeverEnding:
			"""Always claims there is more, so the guard has something to catch."""

			def request(self, method, path, *, json_body=None):
				if path == "/organizations":
					return [{"uuid": "organization-1", "name": "Organization", "capabilities": ["chat"]}]

				return {"data": [{"uuid": "p"}], "pagination": {"has_more": True}}

			def close(self):
				pass

		with pytest.raises(ApiError) as exception_info:
			ClaudeProjectsClient(NeverEnding()).list_projects()

		assert "pages" in str(exception_info.value)


class TestEveryOrgIsReachable:
	"""There is no configured-organization setting: a project is found wherever it lives.

	An earlier design pinned one organization from the environment, which quietly made every project outside it unreachable.
	Searching is cheap — one listing per organization per session, cached — and it cannot be wrong.
	"""

	def test_a_project_in_any_org_resolves(self, api):
		api.add_organization("organization-2", capabilities=["chat"])
		api.add_project("organization-2", "project-2")
		client = ClaudeProjectsClient(api)

		assert client.resolve_organization_for_project("project-2") == "organization-2"

	def test_an_org_is_listed_once_however_many_projects_are_resolved(self, api):
		api.add_project(ORGANIZATION, "project-2")
		client = ClaudeProjectsClient(api)

		client.resolve_organization_for_project(PROJECT)
		before = len(api.log)
		client.resolve_organization_for_project("project-2")

		assert len(api.log) == before, "the first search cached every project it saw"

	def test_a_project_in_no_org_is_an_error(self, client):
		with pytest.raises(NotFoundError):
			client.resolve_organization_for_project("project-unlisted")
