"""Sharing: seeing who has access to a project, giving somebody access, and taking it away.

A change is judged by the access list afterward rather than by the reply, as with chats.
"""

import pytest

from claude_projects_mcp.errors import ApiError, AuthExpiredError, CreatorAccessError, NotFoundError
from claude_projects_mcp.models import Access, Person

from .conftest import ORGANIZATION, PROJECT, fail_the_read_after, ignore, intercept, lose_the_reply_to

ADA = "ada@example.com"
ACCOUNTS = f"/organizations/{ORGANIZATION}/projects/{PROJECT}/accounts"

by_either_tool = pytest.mark.parametrize(
	"change",
	[
		pytest.param(lambda client, project, address: client.share_project(project, address, "view"), id="share"),
		pytest.param(lambda client, project, address: client.unshare_project(project, address), id="unshare"),
	],
)

# What an account that may not see the access list may be answered; which of the two claude.ai sends has not been seen.
by_either_refusal = pytest.mark.parametrize(
	"refusal",
	[
		pytest.param(AuthExpiredError("claude.ai rejected the session key (HTTP 403). It has probably expired."), id="403"),
		pytest.param(NotFoundError("Not found (HTTP 404)"), id="404"),
	],
)


@pytest.fixture
def ada(api) -> str:
	return api.add_member(ORGANIZATION, "Ada", ADA)


@pytest.fixture
def project(client):
	return client.get_project(PROJECT)


def writes(api) -> list[tuple]:
	return [(method, path, body) for (method, path), body in zip(api.log, api.bodies_logged(), strict=True) if method != "GET"]


class TestListing:
	def test_says_who_can_do_what(self, api, client, ada):
		grace = api.add_member(ORGANIZATION, "Grace", "grace@example.com")
		api.roles[PROJECT] = {ada: "view", grace: "user"}

		listed = client.list_access(PROJECT)

		assert [(access.person.uuid, access.person.name, access.person.email_address, access.level) for access in listed] == [(ada, "Ada", ADA, "view"), (grace, "Grace", "grace@example.com", "edit")]

	def test_a_role_nobody_has_seen_yet_is_passed_on_as_it_came(self, api, client, ada):
		"""Calling it `view` or `edit` would be a guess about what somebody may do."""
		api.roles[PROJECT] = {ada: "owner"}

		assert [access.level for access in client.list_access(PROJECT)] == ["owner"]

	def test_an_unknown_project_is_not_found(self, client):
		with pytest.raises(NotFoundError):
			client.list_access("project-nope")

	@by_either_refusal
	def test_a_refusal_says_how_to_tell_whether_the_session_key_expired(self, api, client, refusal):
		"""The key has usually just read the project itself, but an expired one is refused with an HTTP 403 as well."""
		api.fail_once("GET", "/accounts", refusal)

		with pytest.raises(NotFoundError) as exception_info:
			client.list_access(PROJECT)

		assert "may not be allowed to see that" in str(exception_info.value)
		assert "If list_projects is refused as well" in str(exception_info.value)
		assert "probably expired" not in str(exception_info.value)


class TestSharing:
	def test_sends_the_request_the_web_ui_sends(self, api, client, project, ada):
		client.share_project(project, ADA, "edit")

		assert writes(api) == [("POST", f"{ACCOUNTS}_bulk", {"accounts": [{"email_address": ADA, "account_uuid": ada}], "role": "user"})]

	@pytest.mark.parametrize(("level", "role"), [("view", "view"), ("edit", "user")])
	def test_gives_the_access_that_was_asked_for(self, api, client, project, ada, level, role):
		before = client.share_project(project, ADA, level)

		assert api.roles[PROJECT] == {ada: role}
		assert (before.person.name, before.level) == ("Ada", "none")

	def test_changes_the_access_somebody_already_has(self, api, client, project, ada):
		api.roles[PROJECT] = {ada: "user"}

		before = client.share_project(project, ADA, "view")

		assert before.level == "edit", "what they had is what undoing this takes"
		assert writes(api) == [("PUT", f"{ACCOUNTS}/{ada}", {"role": "view"})]
		assert api.roles[PROJECT] == {ada: "view"}

	def test_somebody_who_already_has_that_access_is_left_alone(self, api, client, project, ada):
		"""Asking again could email them again, for nothing."""
		api.roles[PROJECT] = {ada: "view"}

		before = client.share_project(project, ADA, "view")

		assert before.level == "view"
		assert writes(api) == []

	@pytest.mark.parametrize("spelling", ["Ada@Example.com", f" {ADA} "])
	def test_letter_case_and_stray_spaces_do_not_matter(self, api, client, project, ada, spelling):
		client.share_project(project, spelling, "view")

		[(_, _, body)] = writes(api)
		assert body["accounts"] == [{"email_address": ADA, "account_uuid": ada}], "sent as claude.ai spells it"

	@pytest.mark.parametrize("address", ["da@example.com", "nobody@example.com"])
	def test_an_address_that_is_not_exactly_a_members_sends_nothing(self, api, client, project, ada, address):
		"""The search also finds part of a name or an address, and the nearest match may be a stranger."""
		with pytest.raises(NotFoundError) as exception_info:
			client.share_project(project, address, "view")

		assert repr(address) in str(exception_info.value)
		assert writes(api) == []

	@pytest.mark.parametrize("text", ["", " ", "Ada", "@example.com", "ada@", f"{ADA}, grace@example.com"])
	def test_anything_but_one_whole_address_is_refused_without_a_search(self, api, client, project, ada, text):
		"""A blank or a domain can match a whole organization, and every page of it would be read before the refusal."""
		with pytest.raises(NotFoundError) as exception_info:
			client.share_project(project, text, "view")

		assert repr(text.strip()) in str(exception_info.value)
		assert not [path for _, path in api.log if "/members_v2" in path]
		assert writes(api) == []

	def test_an_address_two_members_have_sends_nothing(self, api, client, project, ada):
		api.add_member(ORGANIZATION, "Another Ada", ADA)

		with pytest.raises(NotFoundError):
			client.share_project(project, ADA, "view")

		assert writes(api) == []

	@pytest.mark.parametrize("already_shared", [True, False])
	def test_a_blank_address_does_not_match_somebody_without_one(self, api, client, project, already_shared):
		nameless = api.add_member(ORGANIZATION, "", "")
		if already_shared:
			api.roles[PROJECT] = {nameless: "view"}

		with pytest.raises(NotFoundError):
			client.share_project(project, " ", "edit")

		assert writes(api) == []

	def test_a_member_of_another_organization_is_not_found(self, api, client, project):
		api.add_member("organization-2", "Ada", ADA)

		with pytest.raises(NotFoundError):
			client.share_project(project, ADA, "view")

	def test_every_page_of_the_search_is_walked(self, api, client, project):
		for number in range(25):
			api.add_member(ORGANIZATION, f"Namesake {number}", f"{number}.{ADA}")

		ada = api.add_member(ORGANIZATION, "Ada", ADA)

		client.share_project(project, ADA, "view")

		assert api.roles[PROJECT] == {ada: "view"}

	def test_an_address_with_a_plus_sign_is_searched_for_as_it_is(self, api, client, project):
		"""Left as it is in a URL, a plus sign means a space."""
		tagged = api.add_member(ORGANIZATION, "Ada", "ada+work@example.com")

		client.share_project(project, "ada+work@example.com", "view")

		[search] = [path for _, path in api.log if "/members_v2" in path]
		assert "search=ada%2Bwork%40example.com&" in search
		assert api.roles[PROJECT] == {tagged: "view"}

	def test_a_change_that_did_nothing_is_an_error(self, api, client, project, ada):
		ignore(api, "POST")

		with pytest.raises(ApiError) as exception_info:
			client.share_project(project, ADA, "view")

		assert "should now have `view` access" in str(exception_info.value)
		assert "says `none`" in str(exception_info.value)
		assert "accepted the request" in str(exception_info.value)

	def test_a_change_whose_reply_was_lost_counts_when_it_took_effect(self, api, client, project, ada):
		lose_the_reply_to(api, "POST")

		assert client.share_project(project, ADA, "view").level == "none"

	def test_a_change_that_cannot_be_checked_says_what_they_had_before(self, api, client, project, ada):
		api.roles[PROJECT] = {ada: "user"}
		fail_the_read_after(api, "PUT", "/accounts")

		with pytest.raises(ApiError) as exception_info:
			client.share_project(project, ADA, "view")

		assert "unknown" in str(exception_info.value)
		assert "Before this it was `edit`" in str(exception_info.value)
		assert "HTTP 500" in str(exception_info.value)
		assert "own address" not in str(exception_info.value), "an HTTP 500 says nothing about whose access it was"

	def test_a_refusal_does_not_blame_the_session_key(self, api, client, project, ada):
		"""An account that may only view a project is refused with the status an expired key gets, and a fresh key would not help."""
		api.fail_once("POST", "/accounts_bulk", AuthExpiredError("claude.ai rejected the session key (HTTP 403). It has probably expired."))

		with pytest.raises(ApiError) as exception_info:
			client.share_project(project, ADA, "view")

		assert "expired" not in str(exception_info.value)
		assert "may not be allowed" in str(exception_info.value)


class TestUnsharing:
	def test_takes_the_access_away(self, api, client, project, ada):
		api.roles[PROJECT] = {ada: "user"}

		before = client.unshare_project(project, "ADA@example.com")

		assert api.roles[PROJECT] == {}
		assert writes(api) == [("PUT", f"{ACCOUNTS}/{ada}", {"role": "none"})]
		assert (before.person.email_address, before.level) == (ADA, "edit")

	def test_only_that_person_loses_access(self, api, client, project, ada):
		grace = api.add_member(ORGANIZATION, "Grace", "grace@example.com")
		api.roles[PROJECT] = {ada: "view", grace: "view"}

		client.unshare_project(project, ADA)

		assert api.roles[PROJECT] == {grace: "view"}

	def test_somebody_without_access_is_an_error(self, api, client, project, ada):
		"""A mistyped address must not read as access taken away."""
		with pytest.raises(NotFoundError) as exception_info:
			client.unshare_project(project, ADA)

		assert ADA in str(exception_info.value)
		assert writes(api) == []

	def test_a_removal_that_did_nothing_is_an_error(self, api, client, project, ada):
		api.roles[PROJECT] = {ada: "view"}
		ignore(api, "PUT")

		with pytest.raises(ApiError) as exception_info:
			client.unshare_project(project, ADA)

		assert "should now have `none` access" in str(exception_info.value)
		assert "says `view`" in str(exception_info.value)

	def test_somebody_who_stays_listed_without_a_role_has_lost_access(self, api, client, project, ada):
		api.roles[PROJECT] = {ada: "none"}

		with pytest.raises(NotFoundError):
			client.unshare_project(project, ADA)

	@by_either_refusal
	def test_losing_sight_of_the_list_does_not_blame_the_session_key(self, api, client, project, refusal):
		"""An account that takes its own access away may be refused the list, and a fresh key would not help."""
		api.roles[PROJECT] = {api.add_member(ORGANIZATION, "Me", "me@example.com"): "user"}
		fail_the_read_after(api, "PUT", "/accounts", refusal)

		with pytest.raises(ApiError) as exception_info:
			client.unshare_project(project, "me@example.com")

		assert "probably expired" not in str(exception_info.value)
		assert "If me@example.com is this account's own address" in str(exception_info.value)
		assert "Before this it was `edit`" in str(exception_info.value)

	def test_losing_sight_of_the_list_still_leaves_room_for_a_key_that_expired(self, api, client, project, ada):
		"""An expired key is refused with an HTTP 403 too, and the address may be anybody's."""
		api.roles[PROJECT] = {ada: "view"}
		fail_the_read_after(api, "PUT", "/accounts", AuthExpiredError("claude.ai rejected the session key (HTTP 403). It has probably expired."))

		with pytest.raises(ApiError, match="If list_projects is refused as well, the session key has expired"):
			client.unshare_project(project, ADA)

	@by_either_refusal
	def test_losing_sight_of_the_list_after_a_lost_reply_says_the_same(self, api, client, project, refusal):
		"""A change whose reply timed out may have landed just as well."""
		api.roles[PROJECT] = {api.add_member(ORGANIZATION, "Me", "me@example.com"): "user"}
		fail_the_read_after(api, "PUT", "/accounts", refusal)
		lose_the_reply_to(api, "PUT")

		with pytest.raises(ApiError) as exception_info:
			client.unshare_project(project, "me@example.com")

		assert "probably expired" not in str(exception_info.value)
		assert "If me@example.com is this account's own address" in str(exception_info.value)
		assert "timed out" in str(exception_info.value)

	def test_a_key_that_expired_in_between_is_still_blamed(self, api, client, project, ada):
		"""The change was refused as well here, so nothing suggests that it took effect or that the key still works."""
		api.roles[PROJECT] = {ada: "view"}
		expired = AuthExpiredError("claude.ai rejected the session key (HTTP 401). It has probably expired.")

		def refuse(carry_out):
			api.fail_once("GET", "/accounts", expired)
			raise expired

		intercept(api, "PUT", refuse)

		with pytest.raises(ApiError, match="has probably expired") as exception_info:
			client.unshare_project(project, ADA)

		assert "most likely worked" not in str(exception_info.value)

	def test_a_refused_change_that_cannot_be_checked_says_that_too(self, api, client, project, ada):
		"""It means that they most likely still have the access they had."""
		api.roles[PROJECT] = {ada: "view"}
		api.fail_once("PUT", "/accounts/", ApiError("claude.ai returned HTTP 400.", status=400))
		fail_the_read_after(api, "PUT", "/accounts")

		with pytest.raises(ApiError) as exception_info:
			client.unshare_project(project, ADA)

		assert "HTTP 500" in str(exception_info.value)
		assert "HTTP 400" in str(exception_info.value)


@by_either_tool
def test_a_role_nobody_has_seen_yet_is_left_alone(api, client, project, ada, change):
	"""Neither tool could give it back, so the access reported as the one before would undo nothing."""
	api.roles[PROJECT] = {ada: "owner"}

	with pytest.raises(ApiError) as exception_info:
		change(client, project, ADA)

	assert "`owner`" in str(exception_info.value)
	assert "web UI" in str(exception_info.value)
	assert writes(api) == []


@by_either_tool
def test_nothing_is_sent_when_the_access_list_is_refused(api, client, project, ada, change):
	"""What the person has now is what undoing the change would take."""
	api.fail_once("GET", "/accounts", AuthExpiredError("claude.ai rejected the session key (HTTP 403). It has probably expired."))

	with pytest.raises(NotFoundError, match="may not be allowed to see that"):
		change(client, project, ADA)

	assert writes(api) == []


class TestTheCreator:
	"""Asked to clear a project's access list, a model would take its creator off too, and who could manage the project then is unknown."""

	@pytest.fixture
	def creator(self, api) -> str:
		return api.add_member(ORGANIZATION, "Creator", "creator@example.com", uuid="account-creator")

	def test_cannot_be_removed(self, api, client, project, creator):
		api.roles[PROJECT] = {creator: "user"}

		with pytest.raises(CreatorAccessError) as exception_info:
			client.unshare_project(project, "creator@example.com")

		assert "created" in str(exception_info.value)
		assert writes(api) == []

	def test_cannot_be_given_less(self, api, client, project, creator):
		api.roles[PROJECT] = {creator: "user"}

		with pytest.raises(CreatorAccessError):
			client.share_project(project, "creator@example.com", "view")

		assert writes(api) == []

	def test_is_left_alone_even_when_the_list_leaves_them_out(self, api, client, project, creator):
		with pytest.raises(CreatorAccessError):
			client.share_project(project, "creator@example.com", "edit")

		assert writes(api) == []

	@by_either_tool
	@pytest.mark.parametrize("told", [{}, {"creator": None}, {"creator": {"uuid": ""}}, {"creator": "account-creator"}], ids=["missing", "null", "blank", "text"])
	def test_nobodys_access_is_changed_when_claude_ai_does_not_say_who_they_are(self, api, client, creator, change, told):
		"""Anybody on the list could be them then, and without this the check would pass everybody."""
		api.roles[PROJECT] = {creator: "user"}
		del api.projects[PROJECT]["creator"]
		api.projects[PROJECT].update(told)

		with pytest.raises(ApiError) as exception_info:
			change(client, client.get_project(PROJECT), "creator@example.com")

		assert "did not say who created" in str(exception_info.value)
		assert "web UI" in str(exception_info.value)
		assert writes(api) == []


def test_a_row_that_is_not_a_member_keeps_its_place_in_the_page():
	"""The page walker counts rows to know where the next page starts, so one that is dropped would make it read others twice."""
	account = {"uuid": "account-1", "full_name": "Ada", "email_address": ADA}
	page = {"data": [{"type": "invite", "invite": {}}, {"type": "member", "member": {"account": account}}], "pagination": {"has_more": True}}

	assert Person.parse_page(page) == ([None, Person("account-1", "Ada", ADA)], True)


def test_a_missing_role_is_a_contract_break():
	"""Access shown as anything at all when the field is gone would be made up."""
	with pytest.raises(ApiError, match="role"):
		Access.parse({"account": {"uuid": "account-1", "full_name": "Ada", "email_address": ADA}})
