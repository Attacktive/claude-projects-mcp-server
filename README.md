# Claude Projects MCP Server

An MCP server that gives Claude Code read and write access to Claude Cowork / claude.ai projects, the knowledge documents ("Context" files) inside them, and the scheduled tasks that run against them.
It also lists, moves, and deletes your own chats in those projects, and shares a project with the people you name.

Cowork keeps a team's shared documents inside the web UI, where Claude Code cannot see them.
This server closes that gap, so notes written in Cowork can be read, edited, and written back from the terminal — and the projects that hold them can be created, renamed, and retired without leaving the editor.

> **Unofficial.** This uses the same undocumented endpoints the claude.ai browser app uses, authenticated with a `sessionKey` cookie.
> Anthropic can change or break them without notice.
> Endpoint shapes were derived from [guidodinello/claude-client](https://github.com/guidodinello/claude-client).
>
> Anthropic does document one official API that reaches projects, the [Compliance API](https://platform.claude.com/docs/en/manage-claude/compliance-content-data), and this server does not use it.
> It lists, reads, and permanently deletes projects, their documents, and their uploaded files, but it cannot create or change any of them, so every write here would still need the undocumented endpoints.
> It is also limited to Claude Enterprise organizations, takes a Compliance Access Key that reaches every user's chats and projects in the organization, and names things with its own identifiers rather than the UUIDs used here.

## Status

All tools are implemented and covered by automated tests, and the read-and-write path for text documents, projects, and scheduled tasks has been verified against the real API — `tests/live/test_contract.py` round-trips a document through create, read, replace, and delete, a project through create, read, update, and delete, and a scheduled task through create, read, schedule, pause, and delete.
Files uploaded through the web UI, such as PDFs, are listed, pulled, pushed, and backed up before a deletion; the listing and `pull_documents` have run against real PDFs, and adding and removing an upload against a real PNG, but the pre-delete backup of uploads has only run against the in-memory fake (see To do).
The chat and sharing tools are the newest: all six have run against the real API, though the live suite's own chat test has not (see To do).
Of sharing, the suite only checks the access list, because giving somebody access emails them.
That live suite also checks the derived `chat_project_id` against what claude.ai really sends, which is the one thing the offline tests cannot prove: there, both sides of the comparison come from this repository's own encoder.

What that established, and what the implementation now relies on:

- A Cowork project is a classic claude.ai project, at `/organizations/{organization}/projects/{uuid}`.
  There is no separate Cowork API surface.
- Organization and document listings are bare JSON arrays with no pagination envelope.
- Projects are listed through `projects_v2`, which wraps its rows in `{data, pagination}`.
  That envelope is the reason for preferring it: a bare array cannot distinguish "that is all of them" from "that is the first thirty", so a truncated answer would be indistinguishable from a complete one.
  The client walks every page.
- Document listings include `content`, so reading costs one request rather than two.
- Two documents may share a `file_name`, which is what lets a save create the replacement before deleting the original rather than the other way round.
- Projects have no such limitation: `PUT` takes a partial body, so an update touches only the fields it is given.
- Project instructions (`prompt_template`) come back only from a single-project fetch — never from a listing or a create response, which is why `get_project` exists separately.
- A `DELETE` on a project can be accepted and come to nothing.
  On 2026-12-28 a throwaway project, deleted right after a change to its access list, was still listed and still opened almost a minute and a half later; deleting it once more took it off the list within seconds.
  It does not happen every time: in the live suite's run later that day, a new project whose access list had not been touched was off the list at the first try.
  Why that one `DELETE` did nothing is unknown, so `delete_project` lists the projects again and counts a project as deleted only when it is no longer there.
- An expired session key gets an HTTP 403 rather than a 401 (observed 2026-11-17 and later), and so does a request that claude.ai refuses for another reason.
  Only the reply tells them apart: other projects have recorded `account_session_invalid` under `error.details.error_code` for a [dead or wrong key](https://github.com/meschoening/MaxPrice-Release/blob/1de273afb5a7ccc61821172ff47c5c186b29acfe/packages/usage-core/src/fake-claude.ts#L115-L127), and [no such code for a missing permission](https://github.com/jpajak/ai-gauge/blob/e0c54c36555f2f45dd5bb6fabf09abbeb70269e6/docs/claude-api-credit-plan.md?plain=1#L245-L255).
  So a tool asks for a fresh key after a 401 or that code, and reports any other 403 with what claude.ai answered.

Scheduled tasks (observed 2026-08-08) sit at `/organizations/{organization}/cowork/scheduled_tasks` and behave unlike anything else here:

- They are **organization-scoped, not project-scoped**, and the listing ignores every query parameter it is given — three spellings of a project filter returned byte-identical bodies. Narrowing to one project happens client-side.
- A task names its project as a `chat_project_id` (`claude_proj_01…`) and never as a uuid, though it is *created* with a `project_uuid`. The two are the same value in different clothes: `claude_proj_01` followed by the uuid in base58, left-padded to 22 characters. `identifiers.py` is that mapping, and it is the one piece of this server that reimplements somebody else's encoding rather than reading a field.
- Schedules are **cron expressions in UTC**. The web UI's Manual / Hourly / Daily / Weekdays / Weekly menu is presentation: choosing Weekly, Monday, 09:00 in a UTC+9 browser sends `0 0 * * 1`. A task with no schedule omits the field rather than carrying an empty one.
- `enabled` is **absent when false**. A paused task has no `enabled` key at all, so anything defaulting it to true reports every paused task as running.
- `next_run_at` is `0001-01-01T00:00:00Z` — Go's zero time — for a task that has no schedule, and carries a few minutes of scheduler jitter otherwise.
- The API validates a cron expression (400 on nonsense) but **not** a model id: an invented one is stored with a 200 and only fails when the task runs. `create_scheduled_task` warns about a model that does not look like an id rather than refusing, so a model newer than this code still works.

Uploaded files (observed 2026-09-18) sit at `/organizations/{organization}/projects/{uuid}/files`, a sibling of `/docs`, and are a different kind of thing from a document:

- The listing is a bare JSON array like the others.
  Each entry carries `file_name`, `file_kind` (`document` for a PDF), `created_at`, `size_bytes`, the same value under `uuid` and `file_uuid`, and a `document_asset` with `page_count` but a null `token_count`, so nothing in it can be added up to the knowledge size.
- They **count toward `knowledge_size` without appearing in the documents listing**.
  Found while copying nine projects between two organizations: in eight of them the documents' summed `estimated_token_count` matched the reported knowledge size exactly, and in the ninth the two Markdown documents summed to 13,757 against 19,641, with two PDF files in the web UI to account for the gap.
  That exact match is why `list_documents` treats a shortfall with no listed upload to explain it as a warning rather than rounding.
- `document_asset.url` is `/api/{organization}/files/{file_uuid}/document_pdf`: host-relative, outside the project path, and already starting with the `/api` that the base URL ends with.
  The transport resolves it against the origin rather than appending it, refuses any other origin so the session key never travels, reads the body as bytes rather than JSON, and rejects an HTML page served in its place, which is what a stale session gets.
  The client then checks the byte count against `size_bytes`, the one thing the listing says about the file's contents.
- Only a `document_asset` whose `file_variant` is `original` counts as the file.
  A PDF has one; an image (observed 2026-09-26) has a `preview_asset` and a `thumbnail_asset`, which are renditions, and no `document_asset` key at all, so it is listed but can be neither pulled nor backed up.
  That image, 8,929 bytes, accounted for 4 tokens of the knowledge size.
- An HTML file and a plain text file added through the web UI's knowledge upload (observed 2026-09-26) became text documents rather than uploads, the HTML one keeping its markup.
  So only PDFs and images have appeared in a files listing so far.
- The web UI adds a file with `POST /organizations/{organization}/projects/{uuid}/upload` (captured 2026-09-26), as `multipart/form-data` with one part named `file` carrying the file name and the file's own content type.
  The response is the row the files listing will show for it, plus a `highres_copy` block (`max_px` 2576, `max_tokens` 4784, `px_per_token` 28, `jpeg_quality` 75, `resized` false, for a 1456 by 819 PNG) whose meaning is unknown and which nothing here reads.
  The stored name is not always the one sent: `Coffeevore (scaled).png` was listed as `Coffeevore scaled.png`.
  That one renaming is all that has been seen of the rule, so a push matches exact names rather than guessing at it, and warns when the server kept another name that pushing the file again would add a second upload.
- Adding the plain text file was a `POST` to `/docs`, the document create endpoint (observed 2026-09-26), so it is the browser that decides which files become documents and which uploads, and the upload endpoint has only been seen taking a PNG.
  `push_documents` decides by the extension the same way, from a fixed table rather than the platform's mime types, which differ between machines: `.pdf`, `.png`, `.jpg`, `.jpeg`, `.gif`, and `.webp` are uploads, and every other file, other image formats included, is a text document.
- The web UI removes an upload with `POST .../files/delete_many`, carrying `{"file_uuids": ["<file_uuid>"]}` as the body, and gets `null` back (captured 2026-09-28).
  The live suite's first run that day had sent `DELETE .../docs/{file_uuid}` with a `{"docUuid": "<file_uuid>"}` body, as a capture from 2026-09-26 had shown, and claude.ai answered 404; which removal that capture was of is not known.
  What `delete_many` answers for a uuid the project no longer holds has not been seen, so a 404 from it counts as a failed delete rather than as one already done.

Chats (observed 2026-12-24), which the API calls conversations, are listed under their project but read, moved, and deleted under their organization:

- `/organizations/{organization}/projects/{uuid}/conversations_v2` lists a project's chats in the same `{data, pagination}` envelope as the projects, and only the account's own: two accounts with chats in one shared project were each shown none of the other's.
- `/organizations/{organization}/chat_conversations/{uuid}` is one chat, with its messages and a plain `project_uuid`.
  On its own that address leaves out each message's `content` blocks; `?tree=True&rendering_mode=messages&render_all_tools=true` brings them, so that is what a backup is made from.
  The chat names its last message in `current_leaf_message_uuid`, and each message names the one before it in `parent_message_uuid`, where the first one has `00000000-0000-4000-8000-000000000000`, so a message that did not come is still named by what did.
  A message marked `truncated` is a reply that hit Claude's length limit rather than one damaged on the way, and a reply that Claude declined to give, or that was stopped before it began, has an empty `content`, so `delete_chat` takes neither for a loss.
  Both facts come from chats and notes that other people have published, not from this account.
  An organization that does not hold the chat answers 404 even when another of the account's organizations does, so `delete_chat` asks each in turn.
- The web UI moves a chat with `POST /organizations/{organization}/chat_conversations/move_many`, carrying `{"conversation_uuids": ["<uuid>"], "project_uuid": "<uuid>"}`.
  Chats moved that way out of projects that another account owned arrived with every message unchanged; only `updated_at` was different, since it becomes the time of the move.
  The answer is `{"moved": [...], "failed": [...], "failed_reasons": {...}}`, so a refusal can come inside an ordinary answer.
  No move has been refused yet, so what `failed` and `failed_reasons` hold then is unknown, and `move_chat` quotes what it gets.
  Each of those requests carried one chat, and `move_chat` sends one at a time too, so what becomes of a longer list when one of its chats cannot be moved is also unknown.
- The web UI deletes a chat with a `DELETE` to that chat's address, sending the whole row along as the body.
  Without the body it works just the same, so `delete_chat` sends none, like every other delete here.
  The answer is `null`, and deleting the same chat again gets the same `null`, so the answer does not say whether there was a chat to delete.
  `delete_chat` therefore looks the chat up again and counts it as deleted once that answers 404.

Sharing (observed 2026-12-24 and 2026-12-28) is a list of accounts under the project, each with a role:

- `/organizations/{organization}/projects/{uuid}/accounts` lists them as a bare array of `{account, role}`, where the account carries a `uuid`, a `full_name`, and an `email_address`.
  The role is `user` for "Can edit" and `view` for "Can view", which the tools call `edit` and `view`; a role with any other name is shown as it came and never changed, since nothing here could give it back.
  Whoever created the project is on the list from the start, as a `user`, with the same `uuid` that the project carries under `creator`.
- The web UI shares a project with `POST .../accounts_bulk`, carrying `{"accounts": [{"email_address": "<address>", "account_uuid": "<uuid>"}], "role": "user"}`, so an address alone is not enough.
  It takes `view` as well, and answers `null`.
- `/organizations/{organization}/members_v2?search=<text>` finds the account behind an address, in the same `{data, pagination}` envelope as the projects.
  Each row says what it is in `type`, and only `member` has been seen.
  `share_project` searches for nothing less than a whole address, and counts only an exact match of it, whatever else the search returns.
- Changing or removing access is `PUT .../accounts/{account_uuid}` with `{"role": "view"}`, `user`, or `none`.
  That request comes from [a public copy of the web UI's API](https://github.com/ZecousJ/Open-Claude-Desktop), and all three roles worked when tried on a throwaway project.
  It answers with the person's row, and after `none` they are no longer on the list.

Response shapes captured from the real API live in `tests/fixtures/` and are asserted against by `tests/test_fixtures.py`, which stops the in-memory fake drifting away from what claude.ai actually sends.

## To do

- The pre-delete backup of uploads has not been run against a real upload.
  The listing and `pull_documents` have: on 2026-09-18 the server pulled two real PDFs, with the size check passing and `%PDF` at the start of each file on disk, and `tests/live/test_contract.py` has opt-in checks that list a throwaway project's uploads and download the first real one on the account.
  `delete_project` backs an upload up with that same download, but what it adds, refusing an upload with no original or no size and stopping before anything is deleted when a backup fails, has only run against the in-memory fake.
  Run the live suite with `CLAUDE_PROJECTS_LIVE_TESTS=1` against an account holding a PDF, then delete a throwaway project holding one and check the backup directory, before trusting a deletion with uploads in it.
- Adding an upload and removing it have run against the real API, but only with a PNG.
  On 2026-09-28 `tests/live/test_contract.py` added a PNG to a throwaway project: the name came back unchanged, the files listing showed it with the byte count sent, and the knowledge size fetched right after the reply had grown, so the capacity gate can see what an upload costs.
  Its removal answered 404 on the route then used, and 0.8.0 read a 404 as "already gone", so a refused upload was reported undone and a replaced one removed while both stayed in the project.
  Removal now takes the route the web UI uses and treats a 404 as a failure, and the live suite ran that route the same day: the delete was accepted and the files listing came back empty.
  Add a PDF to that check once one has gone through.
  What an upload adds to the knowledge size is measured as the change across the upload, since the API reports no token count for one, and the upload it replaces still counts when the verdict is reached, so a replacement near a line can be refused that would have fit once the old copy was gone.
  One run is one observation, so a size that did not move across an upload is still treated as unmeasured rather than as a fit.
- Uploads other than PDFs cannot be read.
  An image's row offers only a preview and a thumbnail (observed 2026-09-26), neither of which is the file, so `pull_documents` reports it as an error and `delete_project` refuses until it is removed in the web UI.
  Which other kinds the web UI keeps as uploads, and whether they offer an original, is unknown: an HTML file and a plain text file became text documents instead, so only PDFs and images have been seen in a files listing, and `push_documents` sends only PDFs and PNG, JPEG, GIF, and WebP images as uploads, refusing any other file that is not UTF-8 text, other image formats included, rather than guessing.
  The download path still treats an HTML body as a login page served in place of the file, which nothing observed contradicts.
- Whether the files listing truncates is unknown.
  It is a bare array like the documents listing, so it cannot say "that is all of them", and `delete_project` now relies on it before an irreversible delete; a project with many uploads is the case to check.
- What claude.ai answers when an account takes its own access away has not been seen, since that needs a project that somebody else created.
  If it accepts the change and then no longer shows the access list, `unshare_project` reports the outcome as unknown, and says that the change has most likely worked if the address was your own.
- The live suite's chat test has not been run yet.
  All three chat tools have run against the real API outside that suite, but moving a chat back where it came from, and moving one that was outside any project, have not been tried.
  Nothing here can start a chat, so the test needs one to work on: start a chat in any project, title it `__claude_projects_mcp_contract_test_chat__`, and run the live suite, which moves the chat to a throwaway project and back and then deletes it.

## Setup

Everything below runs through [`uv`](https://docs.astral.sh/uv/) — `uvx` ships with it — so install that first:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Other installation methods (Windows, Homebrew, pip) are in [uv's installation documentation](https://docs.astral.sh/uv/getting-started/installation/).

Get the session key from claude.ai in a browser: DevTools → Application → Cookies → `sessionKey` (starts with `sk-ant-sid02-`, or `sid01-` on older accounts).
It expires periodically; when a tool says that claude.ai rejected the session key, copy a fresh one.

Put it in an env file anywhere (`.env.example` lists the server settings and live-test options):

```bash
CLAUDE_PROJECTS_SESSION_KEY=sk-ant-sid02-...
```

Register with Claude Code straight from this repository — no clone needed:

```bash
claude mcp add claude-projects -- uvx --refresh --env-file /path/to/.env --from 'git+https://github.com/Attacktive/claude-projects-mcp-server@main' claude-projects-mcp
```

`--refresh` makes `uv` re-resolve `main` every time the server starts, so relaunching Claude Code picks up whatever has been pushed since — at the cost of a git fetch on each launch, and of needing the network for it.
Without it, `uv` keeps the commit it first resolved until `uv cache clean claude-projects-mcp-server` is run.
To move only on releases instead, drop `--refresh` and pin a tag in place of `@main`.

### From a local checkout (development)

```bash
uv sync
cp .env.example .env   # then fill in CLAUDE_PROJECTS_SESSION_KEY
claude mcp add claude-projects -- uv run --directory /path/to/claude-projects-mcp-server claude-projects-mcp
```

Run this way, the server finds the `.env` sitting next to the project by itself; `--env-file` is only needed for the git-URL form, whose install location is an ephemeral virtual environment managed by `uv`.

## Tools

| Tool | Purpose |
| --- | --- |
| `list_projects` | Projects across every chat-capable organization, each tagged with its organization |
| `get_project` | One project, including its instructions — which a listing does not carry |
| `create_project` | Start a project, optionally private and with instructions |
| `update_project` | Change name, description, or instructions; untouched fields are left alone |
| `delete_project` | Remove a project **and everything in it**; every document and uploaded file is backed up first (see Safety) |
| `list_project_access` | Who a project is shared with by name, and whether each person may view or edit it |
| `share_project` | Let one person in the organization view or edit a project, or change which; claude.ai emails them (see Safety) |
| `unshare_project` | Take one person's access to a project away |
| `list_documents` | Documents and uploaded files in a project, reporting knowledge capacity usage and flagging duplicate file names |
| `read_document` | One document by uuid or file name |
| `write_document` | Create, or replace with `overwrite=true` (gated by knowledge capacity) |
| `rename_document` | Move a document to a new file name; a name already in use needs `overwrite=true` |
| `delete_document` | Remove a document (always backed up first) |
| `pull_documents` | Copy a project's documents and uploaded files into a local folder |
| `push_documents` | Send a local folder's files into a project (gated by knowledge capacity): PDF, PNG, JPEG, GIF, and WebP files as uploads, everything else as text documents |
| `list_chats` | Your own chats in a project, most recently used first |
| `move_chat` | Move one of your chats to another project in the same organization |
| `delete_chat` | Delete one of your chats for good; its messages are saved locally first (see Safety) |
| `list_scheduled_tasks` | Scheduled tasks, for one project or the whole account |
| `get_scheduled_task` | One task, including the prompt it will send |
| `create_scheduled_task` | Schedule a prompt against a project, or leave it manual-only |
| `update_scheduled_task` | Change a task, or pause it with `enabled=false` |
| `delete_scheduled_task` | Remove a task (**not** backed up first — see Safety) |

Every tool that acts on a project takes an explicit `project_id`; only `list_projects` and `create_project` are account-wide.
A chat is addressed by its own `chat_id`, which `list_chats` gives and which is also the last part of its URL, `https://claude.ai/chat/<this-part>`; the `project_id` that `move_chat` takes is where the chat goes.
Scheduled tasks are addressed by their own `task_id` once they exist, so only `create_scheduled_task` names a project; on `list_scheduled_tasks` a `project_id` narrows the listing and omitting it widens the search to the account.
An `organization_id` narrows `list_projects`, and `list_scheduled_tasks` without a `project_id`, to one organization; `create_project` needs one on an account in several organizations, and its error names them.
Start with `list_projects` to find the uuid, or take it from the URL: `https://claude.ai/cowork/project/<this-part>`.

Give documents a file extension: the web UI picks its renderer by name, so `notes` displays as plain text where `notes.md` renders as markdown.
`write_document` and `rename_document` warn when a name has none — a bare trailing period counts as none — and suggest the `.md` form; the write itself still goes ahead.

`push_documents` takes `patterns`, a list of file name patterns that defaults to `['*.md']`, and merges what they match into one push — each file once, in name order — so the capacity gate and a dry run judge the whole set: `patterns=['*.md', '*.pdf']` sends a folder's Markdown files and PDFs and nothing else.
A pattern that matches no file comes back as an `unmatched_pattern` row and in the `warning`, so a mistyped one does not go unnoticed behind what the others matched.
As in a shell, a pattern matches a file whose name starts with a period only when the pattern starts with one too, so `patterns=['*']` leaves such files behind, each as a `skipped_hidden` row; pass `'.*'` or the exact name to send them.
A file goes up under the name its folder lists it by, however a pattern spelled it: where the filesystem ignores case or the Unicode form of a name, `NOTES.md` finds `notes.md`, and the two are one file sent once.
Through 0.8.2 this was a single `pattern` string; a call that still passes one is refused with an error that spells the `patterns` form, so update any saved prompt that uses it.
Left alone, the MCP SDK would drop an argument the schema lacks without an error (observed with `mcp` 2.3.0), and the default `['*.md']` would decide what is sent.

A result carries a `warning` key only when there is something to hear, and it comes first.
The model is the only reader a tool result is guaranteed to have, so the tool descriptions and the server instructions tell it to relay any `warning` to the user verbatim — nothing else in the chain will.

The session key is the only required setting; `CLAUDE_PROJECTS_BACKUP_DIRECTORY`, `CLAUDE_PROJECTS_BASE_URL`, and `CLAUDE_PROJECTS_IMPERSONATE` optionally override where backups land, which host is spoken to, and which browser fingerprint `curl_cffi` presents.
Which organization owns a project is worked out by searching — one listing per organization per session, cached — so a project is reachable wherever on the account it lives, and nothing can be pointed at the wrong place.

### Capacity

A project's knowledge has two lines:

- **Search threshold** (`project_knowledge_search_threshold`): past this line, Claude in the web UI retrieves from the knowledge instead of reading all of it, so documents can go unseen.
- **Maximum capacity** (`max_knowledge_size`): past this line, the web UI refuses further uploads until content is removed or compacted.

The API enforces neither line on writes, so this server enforces them:

- A write that would grow the project past a line is undone and refused, naming up to three candidate documents most worth compacting (duplicates first, then by size and age).
- Passing `allow_search_mode=true` accepts crossing the search threshold (with a warning); nothing accepts exceeding the maximum capacity.
- `list_documents` reports current knowledge capacity usage under the `knowledge` key, and the uploaded files that count toward it under `uploaded_files`.
- Uploaded files are never compaction candidates, because a write from here deletes one only in place of a replacement, which is judged as if the old copy stayed, so a refusal names up to three of them in a sentence of their own, largest first, for deleting in the web UI.
  The files listing reports no token count for an upload, so they are ranked and described by their bytes.
- An upload pushed from here is gated the same way, with its cost measured as the change in the knowledge size across the upload, since the API reports no token count for one; a refused upload is deleted again.
  One the gate could not measure, because the size was not reported or did not move, is kept with a warning saying so rather than reported as checked.

## Safety

These are shared team documents, and the API has no server-side undo, so:

- replacing an existing document requires an explicit `overwrite=true`
- the previous content is written to a local backup directory *before* any replacement
- `write_document` accepts an `expected_uuid` to refuse the write if a teammate changed the document since you read it
- `rename_document` re-creates the content under the new name before deleting the original — the API has no rename, so a crash midway leaves the document under both names rather than under none
- `push_documents` never deletes remote documents that are missing locally — it is not a mirror
- `pull_documents` copies a project's uploaded files, such as PDFs, down as bytes, and `push_documents` sends PDF, PNG, JPEG, GIF, and WebP files up as uploads, so a pull-and-push copy carries everything but images, which offer no original to copy (see To do)
- `push_documents` replaces an existing upload only with `overwrite=true`, after backing its bytes up, matches it by exact name only, and leaves an uploaded image alone, since an image offers no original to compare against or back up

**Scheduled tasks are the deliberate exception to the backup rule.**
`delete_scheduled_task` writes nothing to the backup directory before deleting, because a task is a name, a prompt, and a cron line — config that is cheap to retype — rather than content that cannot be reconstructed.
If you only want a task to stop running, `update_scheduled_task` with `enabled=false` pauses it and keeps both the prompt and the schedule, which is nearly always the better move.

Running a task is not exposed at all.
The API has an endpoint for it, but starting a billable Claude run is not something a tool call should be able to do by accident; set a schedule and let Cowork run it, or press the button in the web UI.

**`delete_project` permanently deletes the project's chats, instructions, and description.**
The local backup holds only its documents and uploaded files.
To confirm deletion, set `confirm_name` to the project's exact current name.
The tool copies every text document and every uploaded file to the backup directory before deleting anything.
If that copy fails for any of them, or the files listing itself cannot be fetched, the project is left standing.
After the deletion it lists the projects again, and if this one is still there, or the list cannot be read, it reports an error that names the folder holding the copies.
An upload with no downloadable original blocks the deletion too: an image offers only a preview, which is a rendition rather than the file, so remove it in the web UI first or delete the project there.
So does an upload the files listing gives no size for, or a size of zero, since the size is the only check on what a backup brought down.

`delete_chat` is guarded the same way, because a deleted chat cannot be put back, not even from its backup: nothing here can start a chat, let alone fill one with old messages.
`confirm_name` must match the chat's current title exactly, or be its id if it has no title, and its messages are written to the backup directory as JSON first, in the folder of the project it was in; if that fails, or if any of the messages seem to be missing or to have lost their content, the chat is left alone.
Not every loss would show: a thread that an edit or a retry replaced, or the end of one, can go missing unnoticed, and so can part of a message, such as a tool's result, since nothing says how much of it there should be.
That copy leaves out any files attached to the chat.
It leaves out what else is deleted along with the chat, too: Anthropic says that ["When a chat is deleted, the cloud sessions Claude started in it are deleted too, including their transcripts"](https://support.claude.com/en/articles/18342806-set-up-and-manage-the-new-unified-claude-experience-for-your-team-organization), and that a Cowork task continued in the chat can go the same way.
The copy also stays on this machine until you remove it, which matters when what the chat says is the reason for deleting it.

`move_chat` reads the chat again after moving it and reports success only if it arrived, and its result names the project the chat came from, so one move undoes another.
What that does not bring back is when the chat was last used, which every move resets.
There are two exceptions:

- A chat that was outside any project has none to go back to, and only the web UI can take it out again, so the result warns about it.
- In a project of the new version, the kind with a coordinator and threads, Anthropic says ["Moving a chat can't be undone"](https://claude.com/changelog/move-chats-into-projects).
  This server cannot recognize such a project yet ([#115](https://github.com/Attacktive/claude-projects-mcp-server/issues/115)), so the tool tells the model to ask you first rather than refusing.

**`share_project` reaches another person right away.**
Anthropic says that ["When someone shares a project with you, you'll receive an email notification"](https://support.claude.com/en/articles/9519189-manage-project-visibility-and-sharing), and `unshare_project` takes the access back but not the email.
So the tool's description tells the model to confirm the person and the access with you first, there is no default access to fall back on, and an address that is not exactly that of one member of the organization sends nothing.
Somebody with `edit` access can also manage who else has access, not only change what is in the project.
Both tools read the access list again afterward and report success only if it shows the change.
Both leave the person who created the project alone, so they change nobody's access when claude.ai does not say who that is.
Neither can tell which address is yours, though, and once your own access to somebody else's project is lowered or gone, you may need somebody else to give it back.
Their descriptions therefore tell the model to do that only if you ask for exactly that.

What `list_project_access` shows is not everyone who can see a project: when `is_private` is false the whole organization can, and a group the project is shared with, which Anthropic offers on Enterprise plans, is not listed.
Nothing here makes a project private or visible to the organization after it was created; the web UI does.

**The backup directory is not an undo feature.**
It captures only what *this tool* overwrites, it lives on one machine, and it knows nothing about edits made by teammates in the web UI.
One known gap: when several documents share a name, as an interrupted save can leave them, a replacing write backs up only the newest before removing them all, and a push with `overwrite=true` does the same to uploads that share a name.
If a teammate may have edited an older copy, check it first: a document with `read_document`, as its warning suggests, and an upload with `pull_documents`, which brings down each one it can download under a name of its own.
Read that pull's results, not only the folder: an upload it cannot download, such as an image, which offers no original, is reported as an error, and no copy of it is saved.
Do not describe it to the team as a safety net.

### Credentials

`CLAUDE_PROJECTS_SESSION_KEY` is a full personal claude.ai account credential — it can read every conversation on the account and act as you.
Keep it in `.env` (git-ignored), never share it, and never deploy a hosted instance that serves several people from one key.

## Development

```bash
uv run pytest tests/ -v                              # full suite, no network
CLAUDE_PROJECTS_LIVE_TESTS=1 uv run pytest tests/live -v      # real round-trip against claude.ai
uv run ruff check .
```

The live suite creates its throwaway projects in the account's only organization.
On an account in more than one, set `CLAUDE_PROJECTS_LIVE_ORGANIZATION_ID` to the uuid of the one to use, in the environment or in `.env`; the failure lists them.

Tests never touch the network except `tests/test_transport.py` (a local HTTP server) and `tests/live` (opt-in).
Everything else runs against an in-memory fake of the API.
