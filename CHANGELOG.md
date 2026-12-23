# Changelog

**Build** `0.0.8.dev3`

## 0.0.8 (in development)

### Security

- An agent's commands, direct file reads and monitor probes could open a notebook's own store, also when the notebook was not shared with the agent. Commands and direct file reads could also open the store of another project, and the folder where Synth Code keeps your notebook threads and access records.
  - Direct file reads, monitor probes and, on macOS, commands no longer can.
  - On Linux a command no longer opens your notebook threads and access records, nor the store of a notebook in the open project or in a folder above it, of one that Synth Code has on record (a project opened in Synth Code, a notebook in the notebook library, one connected to a session or shared with an agent), or of one whose folder the command names. One case remains: a command can still open the store of any other notebook outside the open project, for example when it searches a folder that contains the notebook's folder.
- MCP servers that you add yourself are programs of your own choice. This protection does not cover them: such a server can read your notebooks, also with its sandbox on, which limits what it changes and closes sign-in files.

### Mac app

- The message box shows its own focus, without a square frame inside it.
- Refresh reads the usage also before the first session.
- Unsent text is kept by the account's own id. Two accounts with one name no longer share it.
- "Try again" for a plugin is answered at once. The row says "installing" and then how it ended.

### Notebook

- A line can be dragged by the mark before it.
- `/template` typed in one go, alone in its line, opens the list.
- Capture writes a note once, also when the answer to the first attempt was lost.
- The inspector in Split is open again after a restart if it was open before.
- Disconnect says when the notebook of another session cannot be read, and keeps the connection for that session.
- An agent works from the notebook lines that were sent to it and does not look for them in the folder.
- Delete a page from More, and restore it from there. Agents lose access to a deleted page, and restoring it does not give the access back.
- An agent can no longer read a line that you deleted, also not in the version that you shared.
- Drag selected text from an answer onto a page to add it as a line where you drop it.
- A counterexample pinned from the Proof page is stored as evidence against the claim. Earlier versions stored it as supporting evidence. "Update pin" on its check corrects an earlier pin.
- After a change of a claim's words, assumptions, scope, quantifiers or definitions, an earlier review shows "Correspondence: stale" instead of "agrees". A change elsewhere in the notebook no longer asks for a new check.

### Terminal

- The footer names the account that pays, also before its limits were read.
- `synth-code --resume <thread>` opens that thread, also when nothing is running yet. When this folder has no such thread it says so. It no longer opens the main conversation instead.
- `/fork` goes on from the conversation with the agent in a new thread. The new thread has the questions and answers so far, and the original stays as it is.
- An answer that was cut off says that its usage was not reported. Status, context and the Mac app no longer show the count of the answer before it as its own.

## 0.0.7 (2026-12-22)

This release includes security fixes. We recommend that everyone on an earlier version updates.

### Before you update

- Run `synth-code update`, or run the install command again. If the update stops with `install_io_failed`, or 0.0.6 does not start on your computer, use the install command. Your sessions stay.
- The installer now checks that the release was published by our repository, and that every dependency matches a fixed checksum. It downloads Python 3.14 if your computer has no suitable Python.
- Plugin packages that you installed with 0.0.6 are off until you approve each of them once more.
- `synth-code mcp add` needs `--write FOLDER` for a local server that may change files in that folder.
- If you set `SYNTH_CODE_HOME`, packages from earlier versions stay in `~/.synth-code`. Install them again to use them in the new folder.
- Automations saved by 0.0.6 are not carried over. Ask the agent to set them up again.
- If you built the Mac app with 0.0.6, run `synth-code desktop update` after the update.

### Mac app

- There is no app to download in this release. On a Mac with Apple silicon, macOS 15 or later and Apple's Command Line Tools, `synth-code desktop install` builds the app on your computer. `synth-code desktop open` starts it.
- Agents, notebook and a split view are in one window, with one list for everything that waits for you.
- The model picker lists the GPT models of your ChatGPT subscription beside Synth's own, with a sign-in button when you are not connected. Signing in needs the Codex CLI on the Mac.
- If you have a ChatGPT sign-in and no Synth account, new threads start on your ChatGPT subscription, side agents included, and use its allowance. This holds in the terminal too.
- Usage and your account stand in the window in every view.
- The app opens in the project, view and page where you left it. A message that you had not sent is still there; it is kept on this Mac only, and not at all with history switched off.
- The floating pill shows the Manager's answer and tells you when the agent needs you. It tells the Manager which panel you used last.

### Research notebook

The notebook is part of the Mac app.

- Write linked pages with `[[links]]`, block references, backlinks, a daily page, formulas and search. Your notes save as you type.
- Add to chat, or Command-L, puts the chosen words or lines of a page into the open agent session. You can also drag them onto the message box.
- A list pasted from a browser, Word or Google Docs keeps its levels.
- Run Python cells and compare the runs. Keep a result as evidence for a claim.
- Check a proof with your own Lean installation. A proof counts as checked only after Lean has compiled it and its axioms are verified. A proof with `sorry` never does.
- Write a LaTeX paper with the PDF beside the source, and jump both ways. A failed build names the file and the line. You need TeX Live or MacTeX.
- See the [notebook guide](docs/notebook.md).

### Agents

- The main agent and the Advisor see each other's answers. You can send one agent's answer to another.
- Work that failed or was stopped stays visible. An answer that arrives too late is marked as stale.
- If an answer was lost or cut off, press Enter in the terminal, or Send again in the app, to ask again. The agent is told what the failed attempt had done.
- Approving a plugin pack installs it, or says why it cannot start.
- `/resume` starts paused work again, and a message sent during a pause is answered afterwards.
- A second edit of the same file in one turn works.
- Building a paper asks for far fewer approvals.
- An approval card for a command or an automation offers approval only after everything it will run was on the screen.

### Automations

- Ask the agent for a check, a schedule, a reaction to an event, or a list of steps. You approve a card that shows when it acts and every command it may run.
- Automations run with the app and the terminal closed, while the computer is awake. After you restart or sign out of the computer, open Synth Code in that project once; until then its automations do not run. For each schedule you choose what happens to a missed time: run once, or skip.

### Panels

- Tables, bars and numbers come from the agent, a Lua script or a plugin. They show the same content in the terminal, in Rex and in the Mac app. Filters, sorting and your selection survive a restart.

### Models

- `/model` says whether the list was just fetched, kept from earlier or built in. Each model shows its price, or why you cannot use it and which command changes that.

### Linux

- Synth Code runs on x86-64 with glibc 2.39 or later. We tested Ubuntu 24.04 and Fedora 45. The installer refuses older systems, such as Ubuntu 22.04 and Debian 12, before it downloads Python or Synth Code.
- Commands run inside Bubblewrap, which you install yourself. `synth-code readiness` shows whether it works.
- The Mac app and its notebook, with cells, proofs and papers, are for macOS only.

### Known faults

- The Advisor sees the conversation, not the files of your project. Paste what it should check.
- If a provider pauses because an allowance ran out, notices about finished jobs that arrive during the pause are not repeated afterwards. Ask the agent for the state of the job.
- `/context details` shows some internal names.
- A notebook page cannot be deleted yet.
- Linux: with Homebrew's Python, plugins that run in their own process may not start. Use another Python.

## 0.0.6 (2026-12-18)

### Unified macOS Desktop, Pill, and TUI sessions

- Attach the macOS Desktop app, floating Pill, and terminal TUI to the same local Synth Code session over `push.v1` event streaming with independent navigation across clients.
- Reliable Stop and Steer controls across long sessions, native cross-client approval cards, and session-scoped Manager routing with isolated drafts and replies.
- Send Manager a typed message or an edited local dictation transcript, follow Advisor and Visualizer in Sessions, and hide the window while work continues. The macOS Desktop companion and its local speech model remain separate from the Python wheel.
- Added interactive **Portals** (`/portals`, `synth-portal`, and `synth-trajectory`) for versioned run documents and ATIF v2 trajectory replay across terminal, macOS Swift, and local web mounts, with agent-authorable drafts under owner policy control.

### First-class Temper automations

- Added the `automations` drawer alongside subagents and side agents across Desktop and TUI.
- Live stream panels update on their own. State machines, schedules, event triggers and DAGs can be saved and shown, but do not run on their own in 0.0.6.

### Unified plugin architecture and packs

- Consolidated plugins behind a single manifest and registry with scoped permissions, replaceable harness services, and reproducible research environments.
- Added conversational plugin authoring with isolated offline testing, community marketplace inspection, and bundled packs including the optional `econ` pack for local reading and review tools. Plugin permissions and route availability are visible before use.

### Dynamic model catalog and capability-aware controls

- Live model discovery and revocation without client rebuilds, paired with a unified capability-aware model picker and subscription usage/reset display.
- Per-model reasoning effort with cache-safe immediate or deferred-to-compaction switching, fast and ultrafast speed tiers, persistent and interleaved reasoning, async tools, and Code Mode.

### ACP editor adapter

- Added the optional `synth-code acp` stdio adapter (ACP v1) so external editors and clients such as Zed and Pool can attach to Synth Code sessions with approval bridging.

### Upgraded sign-in, account recovery, and reviews

- Implemented the `synth.auth-session.v1` sign-in contract with macOS Desktop browser PKCE sign-in, visible device-code fallback, unified ChatGPT sign-in across profiles, independent provider recovery, and clearer account and eligibility diagnostics.
- Offline startup recognizes a stored sign-in for the configured service; account eligibility and available usage still require a server check. A conflicting Mac shortcut leaves the previous shortcut available.
- Bound Advisor reviews in external hosts enforce scoped permissions, evidence roots, and a spending limit, show pending questions and delivered answers on reconnect, and remove access on revocation.
- Compare paired results, inspect individual cases, and keep or undo project decisions across sessions; local preferences and recall can be disabled.
- Rex adds saved layouts, typed Lua actions, bounded event hooks, and local evidence panels that preserve hidden views and flag source changes.

## 0.0.5 (2026-12-11)

- Sign in with `synth-code login`. Synth checks eligibility and enforces included usage on the server. `synth-code account` shows your plan and reported usage.
- Agents can run approved workspace commands and read the results. Failed probes report the failure, and agents can request approval to restore their own edits.
- The Manager focuses its messages on actionable problems. The Advisor can wake when a measurement finishes and read the result.
- Synth records successful Synth Code account sign-ins. Package download counts come from aggregate PyPI statistics.

## 0.0.4 (2026-12-10)

Known issue in 0.0.4: the hosted Inkling side-agent session can fail with HTTP 404. Use `synth-code side-agents off` to continue with Core.

### Default-on side agents and provider routing

- Side agents (**Manager**, **Advisor**, and **Visualizer**) are now enabled by default and run on **Inkling** through your Synth plan (`/login synth`), with **GPT** through your ChatGPT sign-in (`/login codex`) also supported for core, side, or both roles (`/providers set synth|codex core|side|both`, `/model`). Manage the preference from the CLI with `synth-code side-agents status|on|off`.
- Added standalone side-agent MCP and draft verification. Use an explicit review run, such as `synth-code --run review-draft serve-mcp` or `synth-code --run verify-draft-example verify-draft REQUEST.json`.

### Bundled plugin packs and TracePress diagnosis

- Added **`tracepress`**, **`dspy`**, and **`gepa-ai`** (with pure-Python `synth_code.gepa_ai_state` and `synth_code.gepa_ai_trace` producer helpers) to the public export alongside `containers`, `core`, `glyph`, `harbor`, `hillclimb`, `jobs`, `pressure`, `subagents`, and `tanha`.
- TracePress raw-journal normalization now inspects nested `source.fact` verification rows (including `heldout-verification` and `row_identity`-indexed measurements) to catch omitted `candidate_reward` entries, explicit row errors, and paired reward regressions with exact `open-step` references and exemptions for complete or in-progress rows.
- Removed the unused beta-only build lane permission from Hillclimb's exported `plugin.toml`.

### Memory, research records, walkthroughs, and hosted artifacts

- Shipped local scoped memory (`synth-code memory`, `pressure`, and `tanha` packs), workspace research records, and structured finished-result walkthroughs.
- Shipped hosted artifacts (`publish`, `pin`, `artifact`, `share`, `unshare`, `archive-artifact`, `restore-artifact`).
- Shipped saved Temper review workflows (`synth-code review-workflow`, `synth-code review-selection`) and kept local resource review (pause and dispute) available on the public edition.

### Glyph views, Rex Lua, MCP and runtime hygiene

- MCP owner connections can discover and inspect Glyph Studio panels from the same workspace, run and state directory. An explicit socket selection is available via `--glyph-panel`.
- Enabled Glyph autoresearch views (`ar-single`, `ar-swarm`) alongside evaluation, optimizer, and evidence inspection views (targeting `synth-glyph` 0.0.5).
- Documented workspace customization in [Customize](docs/CUSTOMIZE.md), covering profiles, `AGENTS.md`, provider routing, MCP, playbooks, compiled limits, and Rex Lua setup for macOS desktop status and resume.
- Added automatic idle exit for detached workspace runtimes. Inspect them with `synth-code runtimes`, or stop a single workspace with `synth-code runtimes stop --workspace "$PWD"`. Stop idle runtimes with `synth-code runtimes stop --idle`, or all runtimes with no work in flight using `synth-code runtimes stop --all`. Add `--force` to include active work.

- Added the DSPy and gepa-ai agent skills, their operator guides, and the TracePress guide. Core can request owner approval to run a confined Python script and read its results.

### Not in public 0.0.4

- **Synth Index**, hosted cloud swarm commands (`swarm-start`, `swarm-file`, `swarm-result`), and MCP approval grants remain outside the public 0.0.4 build (deferred to later releases / beta-only).

## 0.0.3 (2026-12-08)

### Side agents: Manager, Advisor and Visualizer (optional, off by default)

- Three optional side agents can run next to the core agent. They come in the bundled `subagents` pack, which is **off by default**: a new install is still a single agent. Turn it on with `"subagents": "on"` in your profile, and choose which agents run with the profile's `agents` entries.
- **Manager** reviews the run when something may be off, such as a refused action, drift from the goal or a wait on you. Its digest groups refused actions by tool and error with a repeat count, so when the core agent keeps retrying an evaluation that is refused, the Manager sends it one short steer to change course. On a healthy run it stays silent, and a review where nothing changed is skipped without a model call.
- **Advisor** reads results from jobs, Hillclimb runs and metric thresholds. It says what the evidence supports and suggests one next step, or none. It never suggests promoting a candidate without held-out support. It notifies you only for a listed reason, so it stays quiet on a healthy run.
- **Visualizer** keeps the side panels current. It lays out panels from view specs when a new job or data stream appears or a panel goes stale. It writes no widget code, and it stays quiet on a healthy run.
- Side agents work under your approvals. They can't change a file, run a write tool or run an evaluation without your approval. They reach the core agent only through their own queue and never write into its turn. Pending approvals and each agent's history survive a detach and reattach.
- Prompts, tools, wake schedules and playbooks are profile data that you can read and change.
- Quieter and clearer: the Manager no longer posts status chatter on a healthy run, the Advisor no longer proposes status probes you didn't ask for, a Visualizer panel names its source, and side-agent wakes and monitor checks no longer show up in the core agent's transcript. A threshold or count monitor checked on every commit no longer fires again while what it watches is unchanged.
- Approval cards for a file replace lead with the lines that changed, code before docstrings and comments, and a long changed line is cut to its first difference so the change is visible. The core agent's instructions now tell it to ask for approval by proposing the change, not in chat.

### Messages reach the core agent mid-turn

- A message queued for the core agent or a delegated subagent while its turn is running (a side-agent steer, or a delegate's result) is delivered at the turn's next step, instead of waiting for the turn to end. It is delivered once, survives a restart, and is marked as data from the named sender, not from you. A delegate result that was delivered this way no longer opens an extra empty turn afterwards.

### Glyph and Hillclimb GEPA views

- Views adapt to the terminal width. At 48 columns you see run state, the key metrics and one status line. At 80 columns you also get the score curve, rollouts, trials in flight, failures, spend, the subscription window and recent lineage. From 96 columns there is a three-column layout with the Craftax rollout map.
- An evidence inspector for a candidate or trial: the frontier decision and its reason, the policy diff from its parent, paired held-out trials with the confidence interval, failed attempts, and the matching rollout frame. A frame that falls back to the latest map is labeled as such.
- The viewer keeps its place. Move with Up and Down, scroll with PageUp and PageDown, press Enter to inspect a trial and Esc to go back to following. The header reads `LIVE · following` or `INSPECTING · <id> (Esc to follow)`. Selection, scroll and inspection survive live updates and reattaching.
- Spend is never shown as `$0` when it isn't known. Panels show a measured amount, `Spend unavailable`, `Spend unknown (N unpriced ops)` or `Spend in doubt`, and unknown counts show as `?`.
- You can ask the agent to start a Hillclimb GEPA run. It mounts the view and proposes the launch, and the launch waits for your approval.
- When a campaign the agent launched finishes, the agent is woken and reads the result with the new `hillclimb_results` tool (no approval needed). It reports the held-out mean change, the 95% confidence interval and n, the selected policy against the seed, and the spend, and recommends a next step grounded in those numbers. While the campaign is still running, the tool says so and reports no numbers. A finished source no longer shows a stale badge.
- The selected row in the viewer carries a `›` marker, so the selection is visible without color. The Craftax map renders in the Views pane, and view state is kept per run.
- Bundled Hillclimb is pinned to `synth-hillclimb` 0.2.2. 0.2.1 refused every Craftax launch (`invalid gateway wall policy`).
- Runs of the upstream `gepa-ai` optimizer show in the same views. A callback adapter (`synth_code.gepa_ai_glyph`) records gepa-ai's events into a Glyph run. You get the lineage, the candidate frontier, per-example score changes with evaluator feedback, rejected and invalid proposals, and the held-out pass. gepa-ai doesn't report spend, so spend reads `Spend unavailable`. The install includes a walkthrough that replays a recorded Banking77 run. Scores are shown to 4 significant figures, the accept reason says how many cases were correct when scores are 0 or 1 (`6/7 correct over 7 cases`), the view shows an `↑↓ select · Enter inspect` hint, and an 80-column terminal shows three lineage rows.

### MCP servers (Linear first)

- The agent can use tools from MCP servers. Linear is the first curated server.
- Connect with `synth-code mcp add linear` and `synth-code mcp login linear`. In the app, `/mcp` lists your servers with their sign-in state, tool count and whether this workspace has them on, and offers login, tools, enable, disable and logout. You can also sign in with `/login mcp linear`.
- A server is on only in workspaces you enable and trust (`/mcp enable`, or `synth-code mcp enable`). Synth Code never loads MCP servers from a project's own config.
- Reads run without asking. Every write (create, update, delete) shows an approval card with the exact arguments. A tool Synth Code can't classify is treated as a write.
- Read-only code mode (`mcp_run`): the agent can write a short Python script that chains several reads, such as `linear.list_issues(team="SYN", limit=50)`, in one step. The script runs in an offline sandbox with no network, no files and no credentials (`sandbox-exec` on macOS, `bwrap` on Linux), with wall-time, CPU and call limits. Synth Code makes each call itself and checks your grants and trust every time. Only what the script prints goes back to the model. A write inside a script is refused, so every write still needs an approval card.
- Sign-in is OAuth with PKCE in your browser. Synth Code identifies itself with a published client metadata document (CIMD) and falls back to dynamic client registration (DCR) when a server doesn't accept it. Tokens are stored in `~/.synth-code/mcp/credentials/`, readable only by you, and never enter the journal or a model request. `logout` deletes them.
- A run with no one at the terminal never opens a sign-in. A call that needs one is refused with `mcp_auth_required`.
- The side-agent panel moved from `/mcp side` to `/side`.
- See [MCP servers](docs/MCP.md).

### Subscriptions

- Synth and ChatGPT / Codex subscriptions are both first-class model routes, with subscription-window and budget reporting. Sign in with `/login synth` or `/login codex`. See [Data and network](docs/NETWORK.md).

### Concurrency and stability

- One sign-in can run several model calls at once (up to 4), so side agents and delegated subagents no longer wait behind the core agent.
- The core agent is no longer starved by a side agent's call when the upstream admits only one call at a time per sign-in. Synth Code learns that limit, and the core agent's call waits its turn and is then sent, instead of failing with `rate_limit_exceeded`.
- Delegated subagents run on their own credential lane with their own spend guard. If that lane can't be set up, they use the core agent's sign-in, and the receipt says so.
- When a call is refused because other calls in flight on the same sign-in hold the budget, it waits for one of them to settle and sends again, for up to 120 seconds. A call that already streamed output is never sent again.

### Coming in 0.0.4

- Memory (`synth-code memory` and the `pressure` and `tanha` packs) and hosted artifacts (`publish`, `pin`, `artifact`, `share`, `unshare`). In 0.0.3 these commands are not in help and are refused with `edition_unavailable`.
- Standalone `gepa-ai` panels, and the Hillclimb AR-single and AR-swarm views.
- Advisor monitors on any source through approved probes.
- Index (planned for a later release).

## 0.0.2 (2026-12-05)

- Live terminal status, job follow and notices, a task checklist, and a job tray.
- Glyph views and skills, with optional bundled Harbor and Hillclimb views.
- Rex panel integration on macOS, including source navigation from the transcript.
- Known macOS Rex limitation (builds 2275, 2304 and 2308). Command-click on a tool link opens the macOS URL handler. Use an in-pane click, or select the tool with Ctrl+N and press Enter, `f` or `F`.

### Fixes

- `synth-code approvals` with no runtime running now prints a typed `runtime_not_running` error and exits 2. In 0.0.1 it printed a Python traceback.
- Creating a file that already exists is refused with a typed `target_already_exists` error, and failed changes report their real cause.
- `synth-code skills` on a missing or invalid directory exits 2 with `skills_dir_not_found` or `skills_dir_invalid`. It used to report `internal_error`.
- The Rex interaction source is included in the public install.
- When the Rex listener cannot find its block, it now keeps Rex's own error and reports `rex_unavailable` or `block_unavailable`.
- The `synth-code job` commands (`stop`, `status`, `follow`, `modal-attach`) are in the public install, so Rex views can be stopped and read. `job record` and `job snapshot` are not included.
- `rex listen` stops promptly on Ctrl+C or SIGTERM and always clears its binding.
- Pack source feeds exit cleanly on SIGTERM or SIGINT.
- The viewer shows runtime errors as they are. It used to relabel them `viewer_file_unreadable`.

## 0.0.1

### Included

- One agent, Inkling, working in your workspace in the terminal.
- Synth sign-in in the base install: `synth-code login --device --with-inkling --ceiling-micros N` (or `/login synth` inside the app). It is the only sign-in. The `synth` extra is kept as an empty alias for this release.
- Workspace tools: `read_file`, `count_bytes`, `create_file` and `replace_file`. No shell.
- Every file change held for your approval; approved changes are journaled, and reattaching shows the committed history without resending the turn.
- A turn runs as a series of steps: Inkling reads, proposes changes and continues after each of your decisions, up to 32 steps per turn. Cancelling between steps sends nothing further and denies any change still waiting.
- Approvals: each proposed change shows as a card with a diff preview. Press `a` to approve, `d` to deny, `v` to view the full diff, or use `/approve`, `/deny` and `/approvals`. Outside the app, `synth-code approvals [--json]` lists pending changes and recent decisions. If the change differs from what you were shown, approval is refused and the new card is shown.
- A message sent while a turn is running is not mixed into that turn: it is refused as steering (`active_turn_not_steerable`) and runs as the next turn.
- Runs made with an earlier, retired agent stay readable; continuing one is refused with `provider_retired`.
- A usage receipt per turn: model, Synth receipt id per step, and accounting fields as reported or unreported. Spend stops at the sign-in's ceiling.
- Saving a v0.01 run as a read-only HTML transcript (`synth-code convert-v0.01-history`).
- Wheels for macOS 15 or later on Apple Silicon and for Linux x86_64 with glibc 2.39 or later.
- No telemetry and no crash reporting. See [Data and network](docs/NETWORK.md) and [Security](SECURITY.md).

### Coming later

Multi-agent work is not in 0.0.1. Hosted artifacts and Index are also not in 0.0.1; their commands are refused with `edition_unavailable`.

- 0.0.4: hosted artifacts — publishing, sharing and unsharing.
- Later release: Index.
