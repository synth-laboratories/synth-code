# Engine v2 surfaces

The daemon owns the source registry and workspace view state described in
the engine specification, §9a (UI surfaces and plugins).
The owner socket accepts source publications from the bundled pack host.
The read-only socket accepts separately issued grants for one run, source,
and view. A run history token cannot authorize a source-view projection.

- `source.register` binds the source's plugin, dialect, version, schemas,
  and byte budgets. A replay with the same registration returns its original
  sequence. Use `source.fact` with a stable operation `id` and causal
  sequence at or after registration to record durable facts. The optional
  `status_tool` declaration carries the installed manifest's read-only
  `status` operation and exact tool name.
- `source.frame` publishes a `latest_value` with an increasing revision, or
  appends UTF-8 text with an exact contiguous byte offset. Retained append
  tails end on a code-point boundary. A gap produces a stale health event
  and a refusal with the expected next offset.
- `source.snapshot` returns its registration, a source cursor, the latest
  durable fact of each kind, and bounded live streams and health. Pass that
  cursor to `source.subscribe` with the source and view to resume a scoped
  stream. `caught_up` carries the selected view projection. `lagged`
  requires a fresh snapshot. Live frames are transient and can restart from
  their initial positions after daemon recovery.
- `ui_manage` accepts `observe`, `preview`, `apply`, `undo`, `author`,
  and `hot_swap`. Writes carry `expected_revision`. The composer and
  approvals own protected regions. A committed view revision emits
  `view.changed` without advancing a run journal.
- `group_activity` uses a native delegation turn and tool ID. `group_tools`
  takes two to 32 distinct successful command, read, search, or list tool IDs
  from one Core turn. Both operations scope groups to the request's run. `ungroup_activity` restores the
  rendering of that group and the owner can explicitly set its expansion.
  The store retains the relationship and expansion state. Transcript
  content, settlement facts, and approvals keep their own authority.

The schema boundary supports type, properties, required,
additionalProperties, items, maxItems, and maxLength. Registration refuses
unknown keywords and over-budget schemas. Values remain opaque to the
engine core.

Run the `surface_native` integration target through `cargo test` for the
socket round trips and `engine-core`'s `view_state` test filter for the pure
transition table.


### Native delegation

Public v0.0.1 builds run a single agent and do not expose delegation or
side agents. This section describes the runtime contract only.

The delegation adapter binds a run-scoped batch source to the exact native
tool and its committed node memberships. The writer publishes the first
source fact and the receipt pin in the same transaction. Node status
transitions update the same source through the journal. External publishers
cannot register or mutate its reserved identity.

A receipt pin follows its original turn and tool on live subscriptions and
cold replay. It reads the source through the Subagents pack without changing
the owner’s layout revision or grouping selection.
