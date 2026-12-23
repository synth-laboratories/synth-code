# Synth Code 0.0.7 · Local research workspace capabilities

This reference summarizes the local research workspace capabilities on top of
the unified 0.0.7 desktop shell. Every operation runs against a local project
directory and an owner-only (`0700`) state directory outside the project, with
explicit preview-before-apply receipts and fail-closed validation.

## Model providers & isolated dispatch

- **First-class Codex / GPT & Inkling providers:** Select **Codex / GPT**
  (`gpt-6.2-sol` default, plus `gpt-6.3-astra`, `gpt-6.1-terra`, `gpt-6-luna`,
  `gpt-5.4`, `gpt-5.3-codex`, `gpt-5.2-codex`, `gpt-5-mini` via ChatGPT OAuth)
  or **Inkling** (`inkling-2-mini` via Shoal / Synth at `shoal.usesynth.ai` /
  `api.usesynth.ai`), alongside optional local loopback servers (**Ollama**
  `11434`, **MLX** `8080`, **llama.cpp** `8080`, or custom `127.0.0.1` / `::1`
  / `localhost` ports).
- **Isolated ephemeral child subprocess:** Approved turns and loopback probes
  execute in an isolated ephemeral `python3 -I -B` child process
  (`notebook_provider_worker.py`) with bounded JSONL framing, keeping the main
  notebook worker strictly offline.
- **Offline & disclosure guarantees:** `SYNTH_CODE_OFFLINE=1` (or
  `offline=True`) fails closed on remote providers
  (`remote_provider_offline_refused`). Passive readiness checks read local
  credential files without network calls and never expose tokens. Previews
  disclose exact destination (`ChatGPT Codex`, `Shoal · Synth`, or `Localhost`),
  model, byte count, and approval digest before dispatch. Loopback servers
  support SSE streaming, mid-turn cancellation, live steering (up to 8 steers),
  and SSRF / DNS-rebinding defense (`local_runtime_non_loopback_refused`).

## Block editor, structured paste & responsive layout

- **Structured outline paste (`outline/paste_blocks`):** Pastes indented
  Markdown or Roam multi-line outlines (up to 256 KiB / 500 blocks, stripping
  control characters and refusing active HTML/script tags) as nested blocks with
  1-step Undo.
- **Windowed outline & editing power:** 1,000-block windowed outline rendering,
  multi-block `Shift`/`⌘` selection (`outline/bulk_indent`,
  `outline/bulk_outdent`, `outline/bulk_delete`, `outline/export_markdown`),
  cross-parent drag-reorder (`outline/move`), live `[[`/`((`/`@` autocomplete
  (`outline/autocomplete`), and 50-entry durable undo/redo fenced against
  `stale_project_revision`.
- **Resizable layout & design tokens:** Persisted resizable Sidebar, Split, and
  Inspector panes with compact (`<= 960px`) and wide (`>= 1800px` / `2560px+`)
  responsive layouts and unified light/dark semantic design tokens.

## Research actions & investigation history

- **5 specialized `⌘K` actions (`research/actions`, `research/prepare_action`):**
  **Find counterexample**, **Formalize in Lean**, **Design experiment**,
  **Explain result**, and **Draft manuscript section** prepare
  `synth.notebook-research-action.v1` selection-grounded prompts (bounded to
  32 KiB context, scrubbed of host paths) before review and dispatch.
- **Investigation History Timeline (`research/history`):** Cross-object timeline
  (`synth.notebook-investigation-history.v1`, up to 200 entries) unifying
  `question`, `claim`, `assumption`, `experiment`, `lean`, `thread`, `proposal`,
  `evidence`, and `manuscript` events with page, block, question, and kind
  filters.

## Offline research object graph & unlinked mentions

- **Deterministic local graph (`graph/view`, `graph/index`, `graph/summary`):**
  Offline graph (up to 2,000 nodes / 12,000 edges) over 9 node kinds (`question`,
  `claim`, `assumption`, `evidence`, `experiment`, `proof`, `paper`, `page`,
  `thread`) and 7 edge kinds (`wikilink`, `block_ref`, `supports`,
  `contradicts`, `depends_on`, `cites`, `stale_dependency`). Supports `kinds`,
  `only_stale`, `only_open`, orphan (`only_orphans`), and unbacked-claim
  (`only_unbacked`) filters, bounded neighborhood focus (`focus_node_id`,
  `hop_depth` 1–3), offline JSON summaries, and native AppKit Graph sidebar.
- **Mentions (`graph/unlinked`, `graph/link_mention`):** Discovers
  case-insensitive word-boundary mentions of any page outside existing links and
  code spans, and promotes exact-offset mentions to `[[Page Title]]` in 1 click
  under revision fencing. On the page **Unlinked** counts and filters the objects
  without any link; **Mentions** lists text that names the page.

## Attention inbox, thread plans, Git diff & mode-switch invariants

- **Priority attention strip (`attention/*`):** `attention/summary`,
  `pause_queue`, `resume_queue`, and `cancel_queued` group work into
  `needs_you`, `running`, `queued`, and `recent_done` with `1`–`9` quick-select.
- **Per-thread plans & read-only Git diff (`threads/plan_*`, `threads/git_*`):**
  `threads/plan_get` and `threads/plan_update` persist revision-fenced
  checklists (up to 50 steps in `pending`, `in_progress`, `done`, or `failed`
  states). `threads/git_status` and `threads/git_diff` inspect local changes via
  `/usr/bin/git` with hooks, fsmonitor, and network protocols disabled.
- **Verified `⌥⌘1` / `⌥⌘2` / `⌥⌘3` mode-switch invariants:** Switching between
  **Agents**, **Notebook**, and **Split** preserves 8 invariants: active
  project, live conversation view, active page and block, unsaved draft text,
  caret/selection range, outline scroll offset, Split width ratio, and pending
  review badge / active running task state.

See [thread delivery and attention API](notebook-threads-api.md).

## Inline discussions, context assembly & 3-way proposal review

- **Collapsible inline block discussion cards (`outline/block_discussions`):**
  Renders block-anchored durable conversations directly beneath blocks in
  Notebook mode (`inline_discussion.js`) with latest `Agent` excerpt, status
  badge, turn count, and **Inspect references**, **Fork**, **Review proposed
  edit**, and **Open in Agents** actions sharing one durable thread store.
- **Block-anchored discussions (`context/block_threads`) & Context Assembly
  (`context/preview`):** Surfaces toggleable context items across 7 primary
  categories (`current_block`, `selected_subtree`, `current_page`,
  `linked_references`, `experiment_selection`, `lean_declaration`,
  `prior_turns`) plus source, scratchpad, and quoted replies with SHA-256
  digests, byte/token counts, and fail-closed `assembly_digest` checks.
- **3-way proposal review (`review/three_way`, `review/resolve_hunks`,
  `review/undo_accepted`):** Computes line and word diffs across
  **Original | Current | Proposed** (`synth.notebook-review-threeway.v1`),
  classifies hunks (`clean`, `concurrent_edit`, `already_applied`,
  `target_deleted`), applies per-hunk accept/reject decisions, and refuses
  post-accept undo on concurrent edits (`review_undo_concurrent_edit_refused`).

See [review API](notebook-review-api.md).

## Experiments, static DAG, reactive plan, `.ipynb` & multi-run dashboard

- **Typed parameter widgets:** `experiment/parameters_preview` and
  `parameters_apply` validate `slider`, `seed`, `enum`, `bool`, `number`, and
  `text` controls with SHA-256 compare-before-write checks.
- **Static AST DAG & reactive re-run plan:** `experiment/dag_inspect`,
  `dag_run_stale`, and `dag_run_preview` build passive Python AST cell graphs
  (up to 128 cells). `experiment/reactive_plan` and `reactive_run_preview`
  compute downstream parameter/cell impact, refuse cycles
  (`reactive_cycle_refused`), detect plan drift (`reactive_plan_stale`), and
  stage approval-fenced topological re-run previews without auto-execution.
- **Passive `.ipynb` nbformat 4.5 bridge:** `ipynb_import_preview`,
  `ipynb_import_apply`, and `ipynb_export` handle up to 8 MiB / 512 cells with
  zero execution, retaining only `text/plain`, `text/markdown`,
  `application/json`, `image/png`, and `image/jpeg` outputs while scrubbing
  host paths.
- **Multi-run comparison & immutable pinning:** `experiment/compare_runs`,
  `compare_pin_preview`, and `compare_pin` compare 2–16 journal runs or saved
  artifacts with direction/delta filters, SVG filter plots, and two-phase
  `synth.multi-run-comparison.v1` pinning.

See [experiment API](notebook-experiment-api.md).

## Formal Lean navigation & staleness cascade

- **Passive graph & workspace inspection (`theory/dependencies`,
  `theory/workspace`):** Maps up to 128 `.lean` files / 8 MiB and inspects
  `lean-toolchain` and `lakefile.toml`/`lakefile.lean` without invoking Lean or
  Lake hooks.
- **Obligations & staleness cascade (`theory/obligations`, `theory/nav`,
  `theory/cascade_preview`):** Tracks open obligations, correspondence reviews,
  and `sorry`/`admit` sites without auto-closing conjectures, and previews
  transitive declaration, evidence, and manuscript staleness before assumption
  edits.

See [theory API](notebook-theory-api.md).

## Scientific writing: LaTeX, `.bib`, traceability & multi-engine TeX

- **Evidence insertion & `.bib` picker:** `paper/evidence_snippet`,
  `paper/insert_preview`, and `paper/insert_apply` insert provenance-tagged
  citations/figures with `O_NOFOLLOW` asset validation; `paper/bib_search` and
  `paper/bib_cite` search up to 8,192 local BibTeX entries offline.
- **Reverse traceability (`paper/trace_evidence`) & inline KaTeX:** Maps any
  `.tex` line or SyncTeX location back to enclosing environments, `ev:<id>`
  pins, Lean declarations, figures, and `.bib` entries. Offline inline KaTeX
  renders with `trust: false` and `output: "mathml"` with syntax diagnostics.
- **Consistency audit & multi-engine builds:** `paper/audit` flags 4 consistency
  classes (`stale_evidence_ref`, `unverified_formal_claim`,
  `missing_citation_key`, `missing_figure_asset`) plus `unsafe_tex_directive`.
  Approved builds support allowlisted `pdflatex`, `xelatex`, and `lualatex`
  engines (shell escape disabled; read-only system font access for
  `xelatex`/`lualatex`).

See [paper API](notebook-paper-api.md).

## Roam preview, revision history, portable verifier & security

- **Roam dry-run & local history (`roam/import_preview`, `roam/history_*`):**
  Passively previews Roam JSON/EDN exports (up to 4 MiB / 4,096 pages / 20,000
  blocks) and lists, diffs, or previews restores of retained local page/block
  snapshots (`history_list`, `history_diff`, `history_restore_preview`).
- **Portable package verifier (`evidence/inspect_package`,
  `evidence/verify_portable`):** Passively verifies ZIP or directory packages
  (up to 2,000 files / 64 MiB) for canonical revision digests, path traversal,
  symlinks, forbidden auto-execute keys, active PDF/TeX directives, and
  host-path or credential leaks prior to import.
- **Offline-first confinement & zero-egress bridges (`bridges/*`):**
  `SYNTH_CODE_OFFLINE=1` zero-egress enforcement, `O_NOFOLLOW` descriptor walks,
  raster-only PNG/JPEG image retention, and zero-egress `bridges/*` preview and
  receipt RPCs returning `"network": false`.

See [Roam import](notebook-roam-api.md), [selected handoff](notebook-handoff-api.md), and [exchange compatibility](notebook-package.md).
