# Local notebook agent access

Local notebook agent grants and delegated scratchpads use a private owner
database outside the selected research project. The caller creates the owner
directory with mode 0700 and supplies its canonical path. The agent tools use
the same notebook project reader as the desktop. Opening a project does not
initialize this database.

Call `notebook_access.handle(project, owner, action, params)` from the trusted
local UI or router. The result is a JSON-compatible dictionary. An
`AccessError` carries a stable refusal code. The router must inject the
authenticated agent and grant IDs into each agent tool invocation and exclude
all owner actions from the model's tool registry.

## Owner actions

| Action | Parameters |
| --- | --- |
| `grant/create` | agent_id, targets, permissions, duration_seconds |
| `grant/list` | none |
| `grant/end` | grant_id. The agent can do nothing more, and what it proposed can still be accepted |
| `grant/revoke` | grant_id. Also ends what the agent proposed |
| `scratch/create` | source (block ID), title |
| `scratch/read` | scratch_id |
| `scratch/list` | none |
| `scratch/history` | scratch_id |
| `scratch/owner-edit` | scratch_id, expected_revision, optional block_id, text |
| `task/pause`, `task/resume`, `task/status` | agent_id |
| `review/count` | none |
| `review/list` | optional offset |
| `review/decide` | agent_id, event_id, decision (acknowledged or dismissed) |

Each grant applies to explicit exact targets. Targets can be a block ID,
evidence revision, scratchpad ID, or existing project-relative native file.
Permissions are read, propose, capture, attach, scratch_write and complete.
A grant is for the notebook in one folder. A copy, and a notebook moved outside the app, starts
without agent access and without what agents asked for in the first folder. A grant lasts at most one day. Native paths reject hidden components, links
and nonregular files. A folder change requires a new grant. The grant record
belongs to the owner database and cannot travel inside an exchange package. `task/pause` and
`task/resume` hold for an agent in all copies of a notebook.

Example owner grant request.

```json
{
  "agent_id": "agent-1",
  "targets": ["9fecc6dc-7419-4b6a-a834-79fcc0017406", "analysis.py"],
  "permissions": ["read", "propose"],
  "duration_seconds": 3600
}
```

The response contains grant_id, agent_id, targets, permissions, expires and
the project revision observed at approval.

## Agent actions

Every call includes agent_id and grant_id from the trusted session.

| Action | Additional parameters |
| --- | --- |
| `agent/search` | query |
| `agent/read` | target, optional revision |
| `agent/selection` | target (block ID), optional revision, start, end |
| `agent/backlinks` | target (block ID) |
| `agent/evidence` | evidence_revision |
| `agent/scratch-read` | scratch_id |
| `agent/scratch-complete` | scratch_id, expected_revision, event_id, text |
| `agent/scratch-edit` | scratch_id, expected_revision, optional block_id, text |
| `agent/propose`, `agent/capture`, `agent/attach`, `agent/complete` | target, event_id, revision, text, optional evidence (list of authorized anchors) |

Read access covers current content and the precise project revision at grant
creation. A block that its owner deleted can no longer be read, at any
revision; undo brings it back. The agent receives only the block text, ID and revision. Search and
backlinks filter to granted block IDs before returning results. Page titles,
adjacent blocks and resolved embedded content require independent authority.
Evidence requires explicit access to the evidence revision, associated blocks,
source path and each input path.

Example scoped search call.

```json
{
  "agent_id": "agent-1",
  "grant_id": "91b15496-62c5-4988-9c93-bc883cd8c6eb",
  "query": "baseline"
}
```

A successful search returns hits with target, revision, text and truncated.
Selections return a revision-bound digest, offsets and excerpt. Stale selections are refused. Native read
returns the exact content digest. Proposed work returns a durable inbox
receipt. The UI may transfer the proposal to the separate reviewed-edit
service. That service checks `check_grant(project, owner, agent_id, grant_id,
"propose", target)` before applying work, alongside its own base comparison.
Inbox acknowledgment and dismissal do not apply proposals.

## Tools bound to a grant

`notebook_mcp.bound_notebook_tools(binding)` returns the tools one grant permits. An MCP
host registers them with `register_notebook_tools`, and a notebook turn calls them
directly. Both check the grant on every call.

To add tools, append a function to `notebook_mcp.TOOL_SOURCES`. It receives a `ToolHost`
and the grant's permissions, and returns `NotebookTool` values. Run each operation through
`ToolHost.run`, which stops when the host is revoked. A new tool reaches MCP hosts only.
To offer it in a notebook turn, also add it to `notebook_tool_scope.TurnTool`, say when it
applies in `ReadScope.tools`, and list the values the host supplies in
`notebook_agent_tools._HOST_OWNED`.

## Coding run connections

A live coding run reaches the notebook only through a connection its owner makes. One
connection names one run in one workspace, one notebook, and the exact blocks and files
shared. A grant holds the authority and the end time. Another run, or the same run ID in
another workspace, is refused.

### What can be shared

| Share | Targets |
| --- | --- |
| `block` | one block |
| `page` | the blocks on the page at Connect, and the files the page shows |
| `pages` | the same for each chosen page |
| `view` | the view's block, and every file its sources and chosen runs read |

The files a page shows are those its views and tools read and its blocks refer to. The app names
them before Connect (`agent/page_files`: `files` by page, `views` by view or tool). At most 256 targets. A block added to a shared page later is not shared. Access is `read`, or
`propose`, which also lets the run propose edits for review.

### App requests

The app sends these over the attached run's companion. The run and workspace come from that
session, so a request cannot name another run.

| Action | Arguments |
| --- | --- |
| `notebook-connection` | owner, notes_root |
| `notebook-connect` | owner, notes_root, share, files, access, revision, duration_seconds, setup |
| `notebook-disconnect` | owner, notes_root |

Each returns the state after the action:

| Field | Meaning |
| --- | --- |
| `run`, `workspace` | the attached run |
| `revision` | the notebook's current revision |
| `setup` | the exact text Connect would add to `synth-code.toml`, whether that creates the file, and whether it trusts the server |
| `connection` | this run's newest connection to this notebook, or null |
| `held` | the ID of the connection Disconnect would end, or null. It differs from `connection` when the run holds another notebook. Disconnect works from the owner's store alone, so also when that notebook was moved or deleted |
| `available` | `now` or `next_turn` while the connection is active, else null. Core lists a turn's servers once, as the turn starts |

`notebook-connect` sends back the `files`, `revision` and `setup` that were shown. If one has changed,
nothing is shared (`notebook_changed`, `notebook_setup_changed`). Connecting again replaces the
run's earlier connection.

### Sharing an accepted view or tool

Accepting a proposal gives its run nothing. While the connection that proposed it is active, the owner
can add the accepted item to it. The connection, its other shares, its access and its end time stay.

| Studio action | Arguments | Result |
| --- | --- | --- |
| `agent/accepted_items` | proposal_id | `run`, the agent's name, or null without an active connection; `revision`; and for each accepted view or tool `block_id`, `kind`, `title`, `adds` (the exact targets the run lacks; none when it is shared) and `files` (the files among them) |
| `agent/share_item` | proposal_id, block_id, adds, revision | the same, after the item is shared |

If `adds` or `revision` is not the current one, nothing is shared (`notebook_changed`). A file that a page
share could not give is refused here too.

### Ending a connection

| State | Cause |
| --- | --- |
| `expired` | the time limit passed |
| `revoked` | the owner pressed Revoke. The workspace setup stays |
| `replaced` | the owner connected the run again |
| `disconnected` | the owner pressed Disconnect. The last connection in a workspace also removes the text and trust Connect added |

After every end but a revoke, the owner can still accept what the run proposed.

The studio action `agent/revoke_connection` (connection_id) works with no run attached.
`agent/connections` lists every open connection to this notebook and the last 32 that ended, each
with its latest 32 calls. A call is recorded before its result leaves. A connection that ends during a call gets no result.

### What the run is offered

The bundled MCP server `synth-notebook` offers `notebook_scope`, `notebook_search`,
`notebook_read_revision`, `notebook_backlinks`, `notebook_propose_edit`, the six
`notebook_view_*` tools, `notebook_widget_read`, `notebook_widget_propose`, `notebook_writeup_draft`,
`notebook_writeup_check`, `notebook_lean_try` and `notebook_lean_close`. The last two run Lean, so each call waits
for the owner's approval on a card (see [the theory API](notebook-theory-api.md#trying-steps)). The list is the same whether or not the run is connected; each call is
decided from the owner's store. Results say whether a block is `unchanged`, `changed` or
`deleted` since Connect. `notebook_scope` also says which blocks hold a view or a widget (`holds`), and gives each shared
file's digest (`file_digests`), which a view or widget must name and a file too large to read does not show. A search hit over 1,000 characters is shortened and has no digest. At
most 32 proposals can wait for review, and one connection answers 2,048 calls.

The connection governs notebook tools and review. A run with shell access can already read the
project folder. The server needs macOS.

## Delegated scratchpad

Create a working page linked to the source block, then grant read, scratch_write
and complete to that scratchpad ID. Scratchpad edits use a compare-and-swap
revision. Omit block_id to append a new block, or pass an existing ID to replace
its text. Every revision stores the prior revision and editor. The agent only
receives the source link when it separately has read authority for that block.
Scratchpad state and pending reviews are private owner state. Each block has
a kind, one of note, assumption, task, attempt, failure, finding or question.
Changing its text preserves its kind. An optional kind changes it explicitly.

The local model uses `agent/scratch-complete` to append a finding and enqueue
one decision in the same transaction. It requires read, write and complete
authority for that scratchpad. A concurrently edited assumption leaves the
old response in its thread for review. It never overwrites the new assumption.
The desktop combines thread decisions and pending delegated results in Needs
you. The Scratchpads tab preserves conflicting local drafts across restarts.

For completion, target is the scratchpad ID and revision is the exact scratchpad
revision. event_id must be stable across delivery retries. The inbox deduplicates
repeated events and retains acknowledged or dismissed decisions. Independent
job completions may arrive while the agent is paused. This leaves the paused
agent state intact. Revocation stops later actions and marks existing pending
receipts as lacking an active grant.

The local model transport and reviewed-edit application are separate integration
points. These tools run locally and do not confer execution or publication rights.

## Scoped local inference

The owner can search a current read grant, select a result and open it in the
composer. The block selection includes the exact range, project revision and
two filters, `lookup_grant` and `query`. The gateway repeats the search as
`local-researcher` on preview and delivery. Only the selected text and the
approved instruction enter the model context. The query, grant and revision
stay in the local receipt. The original read permission remains required
during generation. Revoking it stops the worker at its next check.

A scoped lookup permits a reply only. It cannot include previous turns, propose
a write or be copied automatically into subsequent model history. A separate
owner-selected quote can be a note range, a file passage or a completed
unrestricted answer. File quotes pin the full content digest even if the
quoted text later remains unchanged at the same offset.
