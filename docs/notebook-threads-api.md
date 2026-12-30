# Local notebook thread and delivery API

Call `notebook_threads.handle(project, owner, action, params)` from the
trusted local desktop bridge. Use a common private owner directory outside
the editable project. A project ID scopes all thread and delivery actions
except the explicitly owner-wide inbox and pause operation.

| Action | Parameters | Result |
|---|---|---|
| create | title, optional analyst, supports_steer | thread |
| list | optional all_projects (false by default) | threads and summaries |
| get | thread_id | thread, turns and decisions |
| branch | thread_id | fork point, shared and branch-local file revisions, proposals, truncation flag |
| queue | thread_id, instruction, idempotency_key, optional selection, mode (queue or steer), intent, include_history and optional limit | turn |
| edit | turn_id, instruction | queued turn |
| cancel | turn_id | canceled queued turn |
| claim | thread_id | deliverable turn with claim_token, or null |
| ack | turn_id, claim_token | acknowledged turn |
| complete | turn_id, claim_token, answer, optional citations, optional review_required | completed turn |
| fail | turn_id, claim_token, error | failed turn |
| review | turn_id, description | decision |
| decide | decision_id, decision (accept or reject) | decision |
| fork | thread_id, title, optional turn_id or selection | branch thread |
| pause_preview | optional all_projects | affected threads, continuing executions, unsupported controls |
| pause | preview_id | pause receipt |
| paused_groups | none | active pause receipts owned by this project and the number of held queues |
| resume | pause_id | resumed and preserved thread IDs |
| set_paused | thread_id, paused | thread |
| inbox | optional all_projects | pending decisions with counts |
| plan_get | thread_id | persistent thread plan checklist (`steps`, status counts, plan `revision`) |
| plan_update | thread_id, steps, optional expected_revision, project_revision | atomically persisted checklist (up to 50 steps in `pending`, `in_progress`, `done`, or `failed` state) |
| git_status | empty object | read-only working-tree summary (`is_git_repo`, `branch`, `head`, changed `files` up to 200, counts) |
| git_diff | path, optional staged (false by default) | bounded read-only unified diff (up to 128 KiB) for one validated project-relative file |

Returned records contain stable IDs, project ID, project revision and state.
A selection is an optional object with kind, revision, target_id, excerpt,
optional start/end Unicode codepoint indices and optional filters. Block
selections require the current project revision and exact matching text.
Other selection kinds (thread, source, theorem, scratch, trial, plot) require the
current project revision, target and excerpt. Their domain reader must verify
the source before invoking the trusted bridge. A selection is immutable after
queueing. Changes before claim cause a stale refusal.

Claim is an at-most-once delivery reservation. Claim returns a new token
only for a queued turn. Use ack to record accepted delivery. Repeated ack,
complete and fail with the same token and identical payload are idempotent.
If an execution starts and the acknowledgment is lost, the dispatcher can
inspect the original turn with get. It must reconcile that execution, rather
than claim the same turn again. An uncertain worker stays recorded as claimed
or delivered until its outcome is reconciled.

A `steer` message belongs to the running answer named in its `active_turn_id`.
A thread takes one only while `supports_steer` is true: a run opens it when its
model can renew a request in the middle of an answer and the turn has no tools,
and closes it when the answer ends. Sending the message starts no model. It is
`queued`, then `claimed` while the current request ends, then `joined`: part of
that answer, without an answer of its own. Otherwise it is `failed` and keeps
its words, with `steer_target_finished`, `steer_limit`, `steer_too_long` or
`stale_selection`. A scoped lookup is refused with `lookup_read_only`.

Pause stops new dispatches for affected notebook threads. Running external
processes and unsupported timers continue. Resume only reverses the matching
pause receipt, preserving prior and subsequent manual pauses. The owner-wide
view is for the trusted UI and does not grant an agent cross-project access.

## Reviewed evidence in a fresh thread

From a kept question, **Fresh thread** lists active readers of the exact
question and source. **Review local access** lists the proposed blocks,
evidence revision and whole files. **Create grant** gives the local researcher
read access to those targets for 15 minutes through the existing notebook
grant system. Grant scope can exceed the excerpts. The selected-context
guarantee applies to this notebook thread and its bundled answer only.
Other tools retain their own permissions.

These requests use the trusted Studio bridge under `question/`.

| Action | Inputs | Result |
| --- | --- | --- |
| `question_handoff_recipients` | citation_id | Eligible agent and grant pairs |
| `question_handoff_preview` | citation_id, agent_id, grant_id | Exact excerpts, expiry and approval_digest |
| `question_handoff_deliver` | Preview inputs and approval_digest | A private, parentless thread_id, stable across retries |
| `question_handoff_read` | thread_id | Revalidated owner view including any private answer |
| `question_handoff_answer_preview` | thread_id, instruction | Two exact messages, bundled model, token ceiling and a separate approval_digest |
| `question_handoff_answer` | Answer preview inputs and its approval_digest | One local answer, available on later authorized reads |

The trusted local router can retrieve the approved excerpts through
`access/agent/question` using its bound agent_id and grant_id plus thread_id.
The router must supply the recipient identities. Project, owner directory,
grant, source and citation checks apply on every read. A pause, withdrawal or
changed review can remove access. Expiry clears the active display. There is
no way to recall text a recipient already saw.

Only one complete saved comparison file or a pin with every dependency
readable is eligible. Delivery creates no grant, job or ordinary turn.
`threads/list` and `threads/get` identify these threads with
`reviewed_question`. Ordinary queuing, forking, context assembly and plan
updates refuse them. Their binding and optional reply live in the private
thread database. Grant expiry hides the reply and leaves the record in place.

Only the local researcher can request **Run locally**. It needs configured
sandboxed weights on this Mac. It has no network fallback, tools or prior
conversation. Model identity, pause state, messages and evidence are checked
again before execution and before revealing the result. A lost acknowledgement
can be recovered by reopening the thread. After an interrupted worker, only
an explicit retry can replace a claim more than three minutes old.

## Desktop dispatch

The table describes the trusted local service. The renderer uses `threads/` actions and cannot call `claim`, `ack`, `complete` or `fail`. The owner router handles delivery. Queue records retain the reviewed intent, history choice and output limit. They contain no durable authority to run a model.

1. `agent/selection` verifies an optional excerpt against its precise source. A restored quote can be unavailable. Show that state without substituting nearby content.
2. `agent/preview` binds the current project, thread, role, instruction, idempotency key, selection, operation, bounded messages and local runtime. Requested history contributes at most three completed exchanges. Granted lookup excerpts are excluded from replay. A granted lookup turn is read-only.
3. `agent/queue` records the reviewed request with its approval digest. `agent/dispatch` revalidates the request and consumes the intended turn at most once. An existing queue entry uses its own turn ID. `agent/stop` addresses one specific turn. A failed or interrupted request never silently dispatches on reopen.
4. An answer can require acknowledgment independently of any proposed edit. `project/decisions` supplies the combined count, threaded decisions, delegated reviews, pending edit groups and counts for other projects. `project/activity` supplies the compact badge and block links used during editing. Enter the target project before reviewing a foreign edit.
5. `threads/branch` follows completed selections only as far as each common turn. It reports the latest referenced file digests in that ancestry and the current thread separately. `limited` indicates truncation. It copies no jobs, grants, plans, unsent drafts or approvals. The inspector compares the observed digest to the current file before displaying a match.
6. `threads/pause_preview` includes active independent Python, Lean and TeX jobs observed in the owner's profile. These jobs have their own execution journals. A missing or partial view is marked incomplete. Resume releases only held queues from the chosen pause ID.

## Notebook tools in a turn

On Codex and Inkling, a turn with an attachment can read the notebook while it answers. `agent/preview` returns `tool_offer`, and approval covers the `tools` and `tool_scope` beside it.

| `tool_offer` | Meaning |
| --- | --- |
| `offered` | The turn can use the listed tools on the targets in `tool_scope` |
| `nothing_attached` | No attachment, or one with nothing to read, such as a plot or an earlier answer |
| `scoped_lookup` | The attachment came from a granted lookup, which stays a single completion |
| `provider_unsupported` | The bundled model and loopback servers answer in one completion |

Without tools, the prompt says so and the turn is one completion.

**Scope.** A turn can read what the Context list shows for its attachment: the attached item, its subtree and page, its links and backlinks, and the files attached to it. An attached item you removed from the list is not readable. `limited` is true when more than 256 targets were in reach.

**Tools.** `notebook_search`, `notebook_read_revision`, `notebook_backlinks`, `notebook_scratch_read` and `notebook_evidence_inspect` run directly. An `edit` turn also gets `notebook_propose_edit`, once, for the selected text only. It adds a proposal to Review edits and changes no note or file. `notebook_scratch_append` is never offered, and no tool runs Python, Lean or TeX.

**Grants.** Reads use a grant of their own, for `tool_scope` and nothing else. It ends with the turn, on `agent/stop`, or after 180 seconds. The edit grant names only the selected target and stays while its proposal is open. A model never sees a grant, and no argument can name one.

**Revision.** Block reads and searches return the approved revision even if you keep editing. A block that you delete can no longer be read, at any revision. Other tools refuse once the project changes. The selected file must still match its approved digest.

**Record.** `threads/get` returns `tool_calls` for each turn: tool, outcome (`read`, `proposed` or `refused`), targets, query, revision, result size and digest, and a refusal code. Each call is recorded before its result leaves the Mac, so a stopped or failed turn still shows what it read. The renderer cannot write this record.

**Limits.** A turn has 150 seconds, 64 calls and 192 KiB of results. At the call limit the model answers from what it has read.

The model receives a refusal as `{"status":"refused","code":...,"detail":...}`. Codes from the grant start with `notebook_mcp_`. The turn adds these:

| Code | Cause |
| --- | --- |
| `notebook_tool_not_offered` | The tool is not in this turn |
| `notebook_tool_arguments_invalid` | The arguments do not fit the tool |
| `notebook_tool_project_changed` | The project changed after approval |
| `notebook_tool_file_changed` | The selected file changed after approval |
| `notebook_tool_selection_changed` | The selected text changed after approval |
| `notebook_tool_read_limit` | The turn has read 192 KiB |
| `notebook_tool_already_proposed` | The turn already proposed an edit |
| `notebook_tool_edit_outside_target` | The edit names another target, or more than one |
| `notebook_tool_edit_outside_excerpt` | The edit changes text outside the selection |
| `notebook_tool_target_too_large` | The target is too large to edit whole |

An edit turn that ends without a proposal records `effect_refused: no_edit_proposed`.

**Output limit.** Without a `limit`, a turn may use its model's maximum, which the preview shows. A chosen `limit` must be from 32 to that maximum.

## Attention inbox (`attention/*`)

`notebook_attention.handle(project, owner, action, params)` aggregates pending proposals, thread decisions, delegated reviews, errors, running jobs/turns, queued turns, and recent completions into four priority-ordered buckets (`needs_you`, `running`, `queued`, `recent_done`).

| Action | Parameters | Result |
| --- | --- | --- |
| `summary` | optional `all_projects` (false by default) | `counts`, priority-ordered `buckets`, and navigation jump targets |
| `pause_queue` | optional `thread_id`, `all_projects` | pauses queued dispatches for one thread or project scope and returns updated `summary` |
| `resume_queue` | optional `thread_id`, `pause_id`, `all_projects` | resumes a thread, specific pause receipt, or all paused groups and returns updated `summary` |
| `cancel_queued` | `turn_id`, optional `all_projects` | idempotently cancels a queued turn in this project and returns updated `summary` |

Items rank in strict priority order: `pending_proposal`, `needs_approval`, `errored`, `running`, `queued`, `recent_done`. Outside text inputs, the inbox binds keys `1`–`9` to jump directly to the first 9 visible attention items.

## Inline discussions and context assembly (`context/*`)

`notebook_context_assembly.handle(project, owner, action, params)` powers block-anchored threads and explicit context inspection (`synth.notebook-context-assembly.v1`):

| Action | Parameters | Result |
| --- | --- | --- |
| `outline/block_discussions` | `page_id`, optional `block_ids` | passive read-only per-block summaries (`thread_id`, `title`, `status`, `turn_count`, `latest_agent_excerpt`, `reference_count`, `pending_proposal_count`, `latest_proposal_id`) for collapsible inline cards |
| `block_threads` | `page_id` | block-anchored inline discussions and active task summaries for that page |
| `preview` | optional `page_id`, `block_id`, `thread_id`, `selection`, `selected_ids`, `excluded_ids`, `experiment_context`, `lean_context` | toggleable context items with `kind`, `category`, `revision`, `content_sha256`, `byte_count`, `token_estimate`, and `assembly_digest` |

Context items cover 7 primary categories (`current_block`, `selected_subtree`, `current_page`, `linked_references`, `experiment_selection`, `lean_declaration`, `prior_turns`) plus source, scratchpad, and quoted-reply selections. Send and live-agent handoff paths re-verify `assembly_digest` and fail closed with `stale_context_assembly` if included bytes changed.

## Thread plans and read-only Git inspection

`threads/plan_get` and `threads/plan_update` maintain a per-thread ordered checklist (up to 50 steps) in the private owner database, fenced against `stale_plan_revision` and `stale_project_revision`. `threads/git_status` and `threads/git_diff` inspect the bound workspace via `/usr/bin/git` with `core.hooksPath=/dev/null`, `core.fsmonitor=false`, `diff.external=`, and `GIT_ALLOW_PROTOCOL=""` (5-second timeout, symlink-checked `.git` metadata, strictly read-only).

## Research actions and investigation history (`research/*`)

`notebook_research_actions.handle(project, owner, action, params)` prepares specialized selection-grounded research prompts and cross-object timelines offline:

| Action | Parameters | Result |
| --- | --- | --- |
| `actions` | optional `project_id`, `page_id`, `block_id`, `selected_text` | Lists the 5 specialized `⌘K` actions (`Find counterexample`, `Formalize in Lean`, `Design experiment`, `Explain result`, `Draft manuscript section`). |
| `prepare_action` | `action_id`, `revision`, `page_id`, `block_id`, optional `selected_text`, `start`, `max_bytes` | Builds a `synth.notebook-research-action.v1` bounded prompt package (up to 32 KiB context, host paths scrubbed) for review before dispatch. |
| `history` | optional `project_id`, `page_id`, `block_id`, `question_id`, `kinds`, `limit` | Returns a `synth.notebook-investigation-history.v1` cross-object timeline (up to 200 items) spanning `question`, `claim`, `assumption`, `experiment`, `lean`, `thread`, `proposal`, `evidence`, and `manuscript` records. |

## Model providers and local loopback runtimes

`synth_code.notebook_model_providers` routes reviewed turns across three provider classes configured via **Local tools** or `SYNTH_NOTEBOOK_PROVIDER`:

- **Codex / GPT (`codex`):** `gpt-6.2-sol` (default), `gpt-6.3-astra`, `gpt-6.1-terra`, `gpt-6-luna`, `gpt-5.4`, `gpt-5.3-codex`, `gpt-5.2-codex`, and `gpt-5-mini` via ChatGPT OAuth (`ChatGPT Codex` destination).
- **Inkling (`inkling`):** `inkling-2-mini` via Shoal / Synth (`https://shoal.usesynth.ai` / `https://api.usesynth.ai`, `Shoal · Synth` destination).
- **Local loopback (`local_loopback`):** OpenAI-compatible servers (`ollama`, `mlx`, `llamacpp`, `loopback_custom`) over `127.0.0.1`, `::1`, or `localhost` only (`Localhost` destination).

Every approved turn and loopback `/models` probe runs inside an isolated ephemeral `python3 -I -B` child subprocess (`notebook_provider_worker.py`) with bounded JSONL framing so the main notebook worker remains strictly offline. Passive readiness checks read local credential files without network calls and never expose tokens. When `SYNTH_CODE_OFFLINE=1` (or `offline=True`), remote providers fail closed with `remote_provider_offline_refused`. Request previews disclose exact destination, model, byte count, and approval digest before dispatch. Loopback connections ignore HTTP proxy environment variables, refuse non-loopback hosts, redirects, and DNS-rebinding resolutions with `local_runtime_non_loopback_refused`, stream SSE tokens under a 64 KiB cap, support mid-turn cancellation, and enable live steering (up to 8 steers per turn).
