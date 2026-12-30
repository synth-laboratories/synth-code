# Synth Code 0.0.8 · Unified local research workspace

Synth Code 0.0.8 unifies coding agents and the local research notebook in one accountless-safe macOS app. A personal workspace opens on first launch without a Synth account, and the floating pill stays hidden until you open it. Once you have used a coding session, the app connects to it at launch, looks for updates and reads your usage limits. Run with `--offline` or `SYNTH_CODE_OFFLINE=1` to keep background account refresh, update checks, and global shortcut registration disabled while using all local notebook, agent, proof, experiment, and manuscript workflows. Pass `--standalone-notebook` to launch the notebook shell without the unified coding host. The sharing site, feed, hosted agents, and Index are separate projects.

## What's new in 0.0.8

- **Unified desktop shell:** Switch between **Agents**, **Notebook**, and **Split** in one window with workspace sync that defers switching when a notebook draft is unsaved and combines coding approvals, waiting questions, and notebook reviews into one pending count.
- **Codex / GPT, Inkling, live agents, scoped MCP tools, and loopback models:** Run reviewed turns with **Codex / GPT** (`gpt-6.2-sol`, `gpt-6.3-astra`, `gpt-5.4`, `gpt-5.3-codex`, etc. via ChatGPT OAuth) or **Inkling** (`inkling-2-mini` via Shoal / Synth), dispatch to an active coding agent with fail-closed grant-scoped notebook MCP tools, or run offline against local loopback servers (**Ollama**, **MLX**, **llama.cpp**) inside an isolated ephemeral child subprocess.
- **Research actions & investigation history:** Run **Find counterexample**, **Formalize in Lean**, **Design experiment**, **Explain result**, and **Draft manuscript section** from saved selections in **Jump to…**, and browse the cross-object Investigation History Timeline (`research/history`).
- **Editor, graph, and layout ergonomics:** Persistent local stdio worker, structured Markdown/Roam paste (`outline/paste_blocks`) with 1-step Undo, 1,000-block windowed outline, unlinked mention discovery and 1-click `[[Page]]` promotion, resizable persisted Sidebar/Split/Inspector panels (compact `960px` to wide `2560px+`), and unified light/dark semantic tokens.
- **Research inspectors:** Experiment parameter widgets, static AST DAG, reactive re-run plan, passive `.ipynb` bridge, and multi-run comparison; 4-state Theory epistemic strip, dependency graph, and staleness cascade; Paper reverse evidence traceability (`paper/trace_evidence`), offline inline KaTeX diagnostics, `.bib` picker, consistency audit, and allowlisted `pdflatex`/`xelatex`/`lualatex` builds; Roam JSON/EDN dry-run previews, local revision history, and pre-import portable package verification.
- **Portable runtime discovery:** Owner-only `tools/configure` resolution for Python, Lean, TeX Live, model providers (`SYNTH_NOTEBOOK_PROVIDER`), and optional local runtimes, saved in the owner profile (see [storage](#portable-runtime-discovery-storage-and-recovery)), with zero hardcoded machine paths.

## Getting started

| What you want to do | Where to start |
| --- | --- |
| Pick up a code change | **File → Open project…** accepts an ordinary folder. **Changes** opens the file browser. Select a file and choose **Compare with HEAD**. |
| Take a note | Choose **Today**, or press ⇧⌘D to add one note to it from anywhere. The day becomes a page on its first save. Use **New page** to give a topic its own page. |
| Talk to an agent | In **Agents** or **Split**, pick a coding or local thread or start one. Enter a message and choose **Preview**. Inspect the exact input, model, and permitted operation before choosing **Send to live agent** or **Run locally**. |
| Explore the research cases | Choose **File → Create research examples…** and a fresh location. The examples include a Roam graph, two-report proof, retained Craftax data, constructed controls, Python, and a multi-file article. |
| Read someone else's work | Choose **File → Handoff → Open package**. Inspect the inventory and omissions. **Retain revision** keeps a fixed parent. **Create working copy…** creates a separate editable project. |

**Agents** centers the conversation. **Notebook** gives the page the available width. **Split** keeps the conversation beside the editor. Asking from a notebook selection can dock the conversation beside the page. The inspector holds plans, evidence, review, and specialized editors. Split pane and Inspector width ratios persist across launches; in compact Split the inspector yields space first, and the project tree can open as an overlay.

### Keyboard reference

| Keys | Action |
| --- | --- |
| ⌥⌘1, ⌥⌘2, ⌥⌘3 | Agents, Notebook, Split |
| ⌘O, ⇧⌘N | Open a project or open a new window. In the standalone notebook, ⇧⌘N creates a notebook. |
| ⌘0, ⌥⌘0 | Toggle the sidebar, focus its current item |
| ↑, ↓, Return, Escape in the sidebar | Move, activate, or return to the previous editing position |
| ⌘K | Search the workspace for threads, projects, files, pages and saved views. |
| ⇧⌘K | Open **Jump to…** for a local object or a research command. The standalone notebook uses ⌘K for this menu. Return opens the result. Shift-Return opens a notebook reference beside the editor. Escape returns to the draft. |
| ⌥⌘I, ⌥⌘R | Toggle the inspector, open reading view |
| ⌘E, ⌥⌘T | Files and changes, open Terminal for the selected folder |
| ⇧⌘D | Quick capture |
| Return, Tab, Shift-Tab in a block | Split at the caret, indent, outdent |
| `[[`, `((`, `@` in a block | Offer pages, blocks, or both. Return or Tab takes the marked one, Escape closes the list |
| `/` at the start of a word | Insert menu |
| ⌘Z, ⇧⌘Z | Undo or redo the typing in the open block, then the saved changes of the outline |
| ↑, ↓ at a block edge | Auto-commit the active block and move to the adjacent block |
| Shift-click, ⌘-click in the outline | Select multiple blocks for bulk outline actions |
| ⌘V on multi-line indented text | Smart outline paste preserving nested hierarchy as child blocks |
| ⌘S | Save the current draft or open the TeX edit review |
| ⌘Return in the composer | Preview a request |

### Editor, outline, and Roam import

A persistent local stdio worker (`notebook_worker.py`) keeps project state warm across edits. Moving off an active block via visual-line edge keys or selection auto-commits the edit cleanly without blocking dialogs. Inactive rows render inline Markdown, math, wiki links (`[[...]]`), and block references (`((...))`). Use multi-block selection for bulk outline actions, drag and drop bullets to reorder, click a bullet to zoom, or paste an indented multi-line list with **⌘V** to preserve nesting directly into child blocks. Type a slash for insert actions.

Links, embeds, backlink breadcrumbs, and revision history point to stable object IDs. A missing target stays visible rather than disappearing silently. **File → Import Roam…** runs a dry-run collision summary showing new and unchanged pages and blocks, conflicting pages, duplicate UIDs, and source warnings before applying a Roam JSON graph, with revision-checked undo.

Promote a block in place to keep its identity, date, and author. Record assumptions, alternatives, opposing evidence, and open obligations as they become relevant. A question can have both formal and experimental evidence. A checked declaration or completed analysis leaves the question open until a researcher decides otherwise.

### Research command palette actions

Select a saved block or passage and open **Jump to…**. The menu offers **Ask**, **Fork**, **Pin** and **Review**, along with research actions tied to the selection and project revision.

- **Find counterexample** — probe assumptions and boundary cases against the selected claim.
- **Formalize in Lean** — draft a scoped Lean declaration and hypotheses from the selected passage.
- **Design experiment** — propose parameters, controls, and evaluation criteria for the selected question.
- **Explain result** — summarize recorded outputs, metrics, or proof artifacts for the selection.
- **Draft manuscript section** — prepare a scoped TeX passage grounded in the selected claim and citations.

The preview displays the exact selection, revision, and inputs before dispatch. A pin records source bytes and locator, author, method, outcome, and relation to the claim. Follow a pin to its historical source and compare it with the current one; a changed dependency marks the old result stale.

### Working with agents

- **Model providers & isolated subprocess dispatch:** Notebook turns support **Codex / GPT** (`gpt-6.2-sol` default, `gpt-6.3-astra`, `gpt-5.4`, `gpt-5.3-codex`, etc. via ChatGPT OAuth), **Inkling** (`inkling-2-mini` via Shoal / Synth), and optional local loopback servers (**Ollama**, **MLX**, **llama.cpp**). Approved turns execute in an isolated ephemeral child subprocess so the main notebook worker stays strictly offline; `SYNTH_CODE_OFFLINE=1` refuses remote providers fail-closed, and previews disclose exact destination, model, byte count, and approval digest before dispatch.
- **Live coding agent handoff:** When a live coding session is attached in the unified window, reviewed notebook selections and research palette actions can dispatch via **Send to live agent** with exact source revision, Unicode offsets, and content digests. The message carries the quoted text and grants nothing.
- **Share pages with a coding run:** The **Notebook** control beside the model name shows what the attached run holds, its access and the time left. Choose **Block**, **Page**, **Pages** or **View**, then **Read** or **Read and propose** and a time, and check the text added to `synth-code.toml` before **Connect**. A run connected during a turn shows **Next turn** until one starts. **Revoke** stops the next call. **Disconnect** also removes what Connect added. **Access → Coding agents** lists every run with its calls and can revoke one when no run is attached. See [Coding run connections](notebook-access-api.md#coding-run-connections).
- **Notebook turns read the notebook:** On Codex or Inkling, a turn with an attachment can search and read what the Context list shows for it, and propose one edit of the selected text. The preview lists what it can read. **Notebook activity** in the thread shows what it read, proposed or was refused, including in a stopped turn. Other runtimes answer in one completion, and the preview says so. See [Notebook threads](notebook-threads-api.md#notebook-tools-in-a-turn).
- **Scoped notebook tools:** Every tool call needs an explicit owner grant, checked again on each call: `notebook_search`, `notebook_read_revision`, `notebook_backlinks`, `notebook_scratch_read`, `notebook_scratch_append`, `notebook_propose_edit`, and `notebook_evidence_inspect`. Without a grant there are no tools; proposed edits enter the owner review queue and never mutate notes or native files directly.
- **Thread plans & read-only Git diff:** Each thread maintains an optional persistent plan checklist (`threads/plan_get`, `threads/plan_update`) alongside read-only working-tree Git status and unified diffs (`threads/git_status`, `threads/git_diff`).
- A quote can come from a saved passage, source, declaration, trial, plot, scratchpad, or earlier answer. **Recent turns** adds bounded history only when selected. Review the exact prompt before dispatch.
- **Queue next** retains a message for later review. **Steer now** is offered while a running answer takes messages: the answer of an Ollama, MLX or other loopback server without notebook tools. The message joins that answer in its next request and is shown as Delivered under the question. The bundled model, Codex and Inkling use queued delivery. **Fork** records the common turn or selected origin, and each branch has a separate plan, changes, and drafts.
- **Manager** and **Needs you** open the unified inbox. Acknowledging an answer leaves any proposed edit pending. **Review edits** shows original, current, and proposed values. Accept or reject independent groups, or undo an accepted change if the target still matches. A stale proposal keeps the comparison available.
- **Agent access** manages scoped grants and scratchpads. Revoke access to stop future calls immediately. A reviewed local turn can only perform its selected operation.
- **Pause all…** previews held queues and continuing jobs. Existing Python, Lean, and TeX work has its own stop controls. Resume releases only the queues held by that pause; a restart never dispatches queued work.
- **File → Saved coding sessions…** reads saved companion records on demand. The sheet lists them and names the session, folder, client, and client digest of the chosen one. **Open folder** uses the folder alone; **Resume** starts the saved client in a separate window. A saved client or folder that changed is refused on the sheet.

## Research workflows

**Proof.** In the example notebook, open **Two reports** and use **Jump to…** to find `TwoReport.two_type_advantage`. In **Proof**, a 4-state epistemic strip tracks four distinct facts: (1) formal Lean check status, (2) axiom and assumption scope, (3) separate human correspondence review (`agrees`, `disagrees`, `uncertain`), and (4) open question resolution. Review the statement, dependencies, and toolchain before running Lean, inspect the axiom report, and record correspondence independently. The restricted example has two equally likely types, on-support constraints, and doubled monetary units. Its randomized revenue is 9/4 and its deterministic upper bound is 2. The general question remains open.

**Experiment.** In **Craftax R1**, open `craftax-r1.json`. Inspect the denominator, matched worlds, losses, and ties, and compare the constructed `false-gain.json` and `failed.json` controls. Before running a Python cell, inspect the inline parameter diff preview alongside inputs, timeout, and output bounds; compare outputs across multiple saved runs using multi-run comparison. Select plotted rows, ask about that subset, or save a linked question. Review the output and caption before pinning a vector PDF figure. The 29 retained pairs share one evaluation seed and do not measure variation across seeds.

**Paper.** Pick a root in **Research → Paper**. Existing TeX files stay editable as source. Follow includes, bibliography keys, and figures, preview direct Evidence-to-Manuscript LaTeX snippets, or trace any `.tex` line or SyncTeX location back to supporting evidence (`paper/trace_evidence`). Offline inline KaTeX previews math with `trust: false` and `mathml` output diagnostics. The citation and audit inspector checks `ev:<id>` staleness, missing `.bib` keys, missing figure assets, unverified Lean claims, and unsafe TeX directives before building. Approved builds support allowlisted `pdflatex`, `xelatex`, and `lualatex` engines with latexmk, BibTeX, and SyncTeX (shell escape disabled). A stale PDF remains readable with SyncTeX navigation disabled. A citation can still require correspondence review when both Lean and LaTeX succeeded.

**Handoff.** Select specific blocks, evidence revisions, and assets. Review the exact bytes, omissions, required tools, and privacy findings. Check prose, images, and PDFs yourself; automated screening cannot prove every scientific detail is safe to share. Where needed, review a separate metadata-reduced static PDF copy. Export creates a deterministic local ZIP. Opening one validates every entry and runs no embedded work. An attributed working copy can be edited without changing the parent.

## Portable runtime discovery, storage, and recovery

The app that `synth-code desktop install` builds keeps its data under `~/.local/share/synth-code/notebook` (or `$XDG_DATA_HOME/synth-code/notebook`) with owner-only `0700` permissions, owner UID verification, symlink refusal, and non-overlapping profile and library paths. Optional toolchains (Lean, TeX Live, local loopback runtimes or snapshots) and Python 3.11+ are resolved passively on demand without hardcoded machine paths, silent downloads, or project-controlled hooks. Open **Local tools** (`tools/configure`) to **Choose**, **Auto-detect**, or **Clear** paths stored in owner-only `toolchains.json`, or override them explicitly via `SYNTH_NOTEBOOK_PYTHON`, `SYNTH_NOTEBOOK_STATE`, `SYNTH_NOTEBOOK_LIBRARY`, `SYNTH_NOTEBOOK_PROVIDER`, `SYNTH_NOTEBOOK_LEAN`, `SYNTH_NOTEBOOK_TEX_ROOT`, `SYNTH_NOTEBOOK_TEX_BIN`, and `SYNTH_NOTEBOOK_MODEL`.

| Location | Contents |
| --- | --- |
| Native project folder | Ordinary source and data files, plus `.synth-notebook` for revision history, staged edits, and receipts. `.synth-evidence` holds pinned snapshots and dependencies. Keep both hidden folders with a native notebook. |
| Private library | Personal and explicitly created notebooks (`~/.local/share/synth-code/notebook/library`). Opening an ordinary repository binds it to a separate private notebook. **Add notebook to folder…** explicitly creates notebook metadata in a folder. |
| Owner profile | Drafts, cursor positions, Split/Inspector layout ratios, `toolchains.json`, thread and plan data, grants, review history, local jobs, and retained packages (`~/.local/share/synth-code/notebook/state`). Private to the local user and outside every project. |
| Exported revision | Only the reviewed selection, manifest, declared omissions, and associated provenance. Use a full private backup for disaster recovery. |

Keep the profile and library separate and owner-only; never place either inside an exported project. A linked code folder is bound to its local directory identity; reopen after moving or replacing a folder and verify the binding before editing. Saves check the base revision or file digest, retaining drafts for comparison if another editor changed disk contents. **Local tools** lists recoverable drafts, project identity, runtime configuration, and explicit migration for older project schemas.

The editable project format is v2; v0 and v1 open passively. Migration preserves the previous revision; restage old pending edits after migration. The exchange schema carries its own version. Project locks serialize cooperating writers, though external editors can still race a filesystem replacement.

## Implementation and verification

The capability overview and API notes describe the local notebook contracts:

- [Local research workspace capabilities](notebook-v0071-capabilities.md) (Codex/GPT & Inkling providers, `research/*`, `outline/*`, `graph/*`, `attention/*`, `context/*`, `bridges/*`, offline security)
- [Navigation, outliner, graph, and terminal capture](notebook-navigation-api.md) and [Roam import and local history](notebook-roam-api.md)
- [Thread delivery, plans, Git diff, attention inbox, and providers](notebook-threads-api.md), [grants and scratchpads](notebook-access-api.md), and [review transactions and 3-way diffs](notebook-review-api.md)
- [Experiments, DAG, reactive plan, `.ipynb`, and multi-run comparison](notebook-experiment-api.md), [Lean checks and staleness cascade](notebook-theory-api.md), and [manuscripts, traceability, `.bib`, and audits](notebook-paper-api.md)
- [Selected handoff and offline preview bridges](notebook-handoff-api.md) and [exchange compatibility and package verifier](notebook-package.md)
