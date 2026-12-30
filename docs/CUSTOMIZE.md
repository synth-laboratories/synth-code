# Customize Synth Code

Synth Code keeps user configuration explicit, bounded, and inspectable. Workspace repositories cannot silently register MCP servers, install plugins, or bypass local approvals.

## Workspace profiles

Every run stores its active JSON profile in the local journal. The public starter defines `protocol`, `core`, `side`, `wake`, `attention` (`min_delta`, `limit`, `notify`), `advisor`, `subagents`, and `machines`.

`"wake": "manual"` holds back Core only. Side agents keep their own schedule until `"subagents"` is `"off"`.

```sh
synth-code profile init       # write the starter and back up any existing profile file
synth-code profile show       # print the resolved workspace profile or packaged default
synth-code profile revert     # restore the previous profile file when a backup exists
```

For an existing run, apply a specific profile with `synth-code configure path/to/profile.json` or `/profile path/to/profile.json` inside the terminal. Start a fresh run with `synth-code open --profile path/to/profile.json`.

- Bundled plugins are discovered strictly from the installed `synth-code` distribution; user-written plugin installation is not part of the public edition.
- Inspect or change a pack with `synth-code plugins status PACK`, `synth-code plugins enable PACK`, `synth-code plugins disable PACK`, or `synth-code plugins undo PACK`. Invoke a pack's verb with `synth-code plugins call PACK VERB`. Follow any approval prompt before executing a pack change.
- Toggle default-on side agents with `synth-code side-agents status|on|off [--state DIR] [--json]`, or open/close the panel in-app with `/sideagents open|close`.

## Workspace instructions (`AGENTS.md`)

Place `AGENTS.md` in your workspace root (or any ancestor directory up to `~`).

- Loaded at session start for the **core** agent only; side agents do not read `AGENTS.md`.
- Each file is capped at **32 KiB** (`32768` bytes); longer bodies keep their leading valid UTF-8 prefix and are flagged as truncated.
- Edits made mid-session do not mutate an already-started session.
- It may be a link to another file of the same repository. A link that leads elsewhere, a credentials file or anything but an ordinary text file is not read, and the conversation says so once. The same holds for the other files Synth Code reads from the folder by itself.
- Inspect the resolved documents and guide index inside the terminal with `/context`.

## Agent instructions in the project (`agents/`)

A file `agents/core.md` in the opened folder takes the place of the main agent's shipped instructions,
from its next turn and without a question. The same holds for the other agents' files in `agents/` and
their playbooks in `synth_code_plugins/subagents/playbooks/`.

- Look at these files before you work in a folder that someone else made.
- `/context` names the copy in use after each file: `this project's` or `shipped`.
- Approval cards, the sandbox and the files that are never read do not depend on this text.

## Project memory (`/memory`)

Each workspace keeps its own reporting units and recall; nothing carries to another project.

```text
/memory                          # Units · thousands · project correction   /   Recall · on · 1 entry
/memory units original|thousands|millions
/memory length concise|standard|detailed   # also: timing, ordering, density, placement, display_mode
/memory length detailed default  # last word: project (as written above), default or interaction
/memory undo                     # undo the last preference change; takes the same last word
/memory reset                    # clear this project's preferences
/memory recall on|off [--forget] # --forget also purges saved entry text
/memory remember TEXT            # save one recall entry (recall must be on)
```

- Every change is recorded in the run's journal and stays in the transcript as one row, in every attached client: `Memory · units: thousands · saved`, `Memory · units: original · undone` (or `· reset`), `Memory · recall on`, `Memory · recall off · 1 entry forgotten` (or `· withdrawn`), `Memory · 1 entry remembered`. A change that saved but could not be recorded fails with `not journaled`.
- The text after `/memory remember` goes to the memory store only: the echo reads `/memory remember`, and the text is never kept in the saved view, the draft, history or the journal.
- `/context` shows the same Units and Recall rows.

## Providers and side-agent model routing

Both subscription providers are first-class:

- **Synth (Inkling):** `/login synth` (or `/login synth device`, and `synth-code login` on the CLI).
- **ChatGPT / Codex (GPT):** `/login codex`.
- **Check auth state:** `/login status` or `synth-code account`.

Side agents (Manager, Advisor, and Visualizer) are **on by default** and run on **Inkling through your Synth plan** by default; routing them (or core) to **GPT through ChatGPT sign-in** is also supported.

```text
/providers set synth core|side|both
/providers set codex core|side|both
/model [AGENT [MODEL [EFFORT]]]
```

From the CLI, pass `--provider`, `--model`, and `--effort` to `synth-code open`.

`synth-code model matrix` prints the models built into this version. [Model support](model-support.md) is the same table.

## MCP servers and skills

- **Add, authenticate, and enable:** register a catalog server with `synth-code mcp add linear`, an HTTP server with `synth-code mcp add --id ID --url URL`, or a stdio server with `synth-code mcp add --id ID --stdio COMMAND`. For an HTTP server that uses OAuth, sign in with `synth-code mcp login ID`. Enable the server in the current workspace with `/mcp enable ID` or `synth-code mcp enable ID`. A repo's `synth-code.toml` alone never activates a server without your trust record in `~/.synth-code/mcp/trust.json`.
- **Reads vs. writes:** read tools run directly (including sandboxed read-only chaining via `mcp_run`); write tools and unclassified tools pause on an approval card. See [MCP servers](MCP.md) and [Data and network](NETWORK.md) for details.
- **Headless server:** start or reuse a workspace run with `synth-code serve` and attach stdio MCP clients with `synth-code mcp serve`. Use `synth-code serve --foreground` to run only the daemon under a supervisor. For standalone side-agent MCP, use an explicit review run, such as `synth-code --run review-draft serve-mcp`.
- **Approvals over MCP:** in the beta edition a connected client may approve what the run's agent asks for; in the public edition it may not until you allow it. `synth-code mcp approvals on|off` changes this for one run, and `/mcp`, `synth-code mcp approvals` and the `session_info` tool show it. An effect that a client proposed itself always waits for you.
- **Skills and guides:** inspect bundled and workspace skills with `synth-code skills <dir>`, `synth-code skill list`, and `/skills`. Persistent `skill pin` / `skill unpin` mutations remain beta-only (`edition_unavailable`).
- **Download a Synth skill:** run `synth-code skill download NAME --commit COMMIT --sha256 SHA256` with the full public release commit and the matching entry in `extensions/SHA256SUMS`. Verify the pin source before installing. The download is read-only from the Synth repository and refuses modified bytes. Read the installed guide with `synth-code skill show NAME`, `/skills read NAME`, or the MCP skill reader. The verified cache works offline.
- **Download a Synth pack:** use `synth-code plugins download NAME --commit COMMIT --sha256 SHA256` with the corresponding public release commit and `extensions/SHA256SUMS` entry. The Paired Review pack provides a read-only card. Read its guide with `synth-code skill show paired-review`, then attach the comparison source from the owner CLI.

## Managed training and sampling receipts

Use `synth-code managed-run inspect RECEIPT --sha256 SHA256` to check a retained
`synth.managed-run.v1` provider receipt. The result shows its observed state,
checkpoint types, metering units, cancellation confirmation, and settlement.
Unknown usage and costs remain unavailable.

Use `synth-code managed-run publish RECEIPT --sha256 SHA256 --glyph NEW_DIRECTORY`
to replay a receipt into Glyph. From an approved `script_launch`, omit `--glyph`
to publish into that launch's stream. Measurements use
`PROVIDER.UNIT.NAME`, such as `tinker.optimizer_steps.optimizer_steps`. Set a
Glyph monitor for that field or the reported failure. A provider-reported
failure settles the monitor as failed.

For Tinker, the owner can approve the provider script through `script_launch`.
Keep the provider's cost cap and credential scope in force. Publish a receipt
from the provider response and reuse the existing launch stream with
`script_result`. Training resumption uses `save_state` and sampler binding uses
`save_weights_for_sampler`. River monitoring takes an existing read-only
receipt. Use `synth-code managed-run river-discovery RECEIPT --sha256 SHA256`
to inspect recorded discovery and credential availability at discovery time.
Reading these receipts makes no provider requests.

## TracePress model analysis

TracePress uses local rules by default. To approve a bounded model pass from an
already signed-in Synth Code installation with an active inference grant, name
the trace scope, model and maximum number of model calls explicitly.

Install the optional upstream TracePress and DSPy dependencies in the same
Python environment as Synth Code, then explicitly enable the pack as usual.

```bash
python -m pip install 'synth-code[tracepress]'
```

The model route uses upstream TracePress 0.2.7. It maps each retained step
and reduces once per source. Choose a source that fits the explicit call
budget. The local rule route remains available with the standard installation.
The model proposes findings. TracePress publishes a finding only when its quote
matches the source step and the recorded failure supports the proposed category.
The analysis counts unsupported proposals and unconfirmed recorded failures as
insufficient evidence. Inspect the native step and grade for those cases.

```bash
python -m synth_code_plugins.tracepress analyze ./run --root . \
  --provider synth-shoal --model inkling-2-mini --max-model-calls 4 \
  --cache-dir ./tracepress-cache
```

The hosted model receives bounded, redacted step excerpts from the chosen
scope. Review that scope before using it with private traces. The inference
grant's budget still applies. Model findings cite verified steps and leave
native grades intact. Unchanged traces reuse cached findings. Usage reports
cover the current run's uncached model calls.

## Panel scripts

`~/.synth-code/panels.lua` listens to the session's panels and binds keys in `/blocks`. A plugin that is on may bring a `panels.lua` of its own (see `docs/plugin-sdk.md`).

A project may offer `.synth-code/panels.lua`. The terminal shows its whole text and asks. It runs only after **Allow**, only in that folder, and only with those bytes; a changed file waits for a new answer. `/permissions` shows the answer and opens it again. The answers are in `~/.synth-code/panel-scripts.json`.

```bash
synth-code blocks check          # every panel script: ready, failed, waiting or off
synth-code blocks examples       # the scripts that ship with Synth Code
```

## Side-agent playbooks

Each side agent (`manager`, `advisor`, `visualizer`) maintains a workspace-scoped, append-only `agent.playbook` document in the run journal, so revisions carry across runs:

- **First-turn latch:** on the agent's first turn, revision `1` is seeded from its shipped playbook template (`synth_code_plugins/subagents/playbooks/<role>.md`) and every subsequent turn records the exact playbook revision it read.
- **Warnings:** an agent whose first turn has not yet seeded revision `1` reports no revision history rather than synthesizing one; unexpected revision conflicts or unpromoted provisional entries surface explicit warnings instead of overwriting silently.

## Compiled limits overview

Resource, timeout, and payload bounds live in a single source table (`limits.toml`) that is compiled into the Python package and Rust runtime at build time. Public builds do not override these limits via environment variables; exceeding a hard bound fails with a typed refusal or explicit truncation marker rather than silently dropping data.

Selected defaults:

| Limit | Default | Enforcement |
| --- | --- | --- |
| `user_message_bytes_max` | `2048` bytes | Typed refusal (larger text uses input blobs) |
| `paste_inline_bytes_max` | `1024` bytes | Collapses to `[Pasted N lines]` blob placeholder |
| `paste_bytes_max` | `32768` bytes | Typed refusal |
| `rust_step_output_tokens` | `32768` tokens | Per-step model output cap |
| `approval_grace_seconds` | `0.7` s | A key pressed this soon after a request appears is text, not an answer |
| `answer_alone_seconds` | `0.5` s | An answer key counts when no other key follows in this time |
| `answer_after_typing_seconds` | `1.0` s | Keys are text for this long after the last typed key |
| `rust_runtime_idle_exit_seconds` | `600` s | Idle runtime exits automatically with no client or active work |
| `mcp_run_timeout_seconds` | `30` s | Read-only MCP script wall-time cap |
| `mcp_run_cpu_seconds` | `10` s | Read-only MCP script CPU cap |
| `mcp_run_calls_max` | `20` calls | Read-only MCP script call cap |
| `mcp_run_script_bytes_max` | `16384` bytes | Read-only MCP script size cap |
| `rex_lua_request_bytes_max` | `4096` bytes | Rex Lua bridge JSON request cap |

List detached workspace runtimes with `synth-code runtimes`. To stop one, use `synth-code runtimes stop --workspace "$PWD"`. Use `synth-code runtimes stop --idle` for idle runtimes or `synth-code runtimes stop --all` for every runtime with no work in flight. Add `--force` to include active work.

## Rex Lua setup

Download Rex for macOS from [Superlogical](https://www.superlogical.com/rex/docs/installation) and make both `rex` and `synth-code` available on your `PATH`. If you installed Synth Code with `uv`, verify your tool bin directory with `uv tool dir --bin` and run `uv tool update-shell` (or add `export PATH="$(uv tool dir --bin):$PATH"` to your shell profile) so Rex can invoke `synth-code` cleanly.

### Rex API compatibility matrix

| Rex | What works |
| --- | --- |
| **API 24** (`0.1.0-preview.25`) | Status, session resume, splits, actions and lab helpers |
| **API 31** (`1.0.1`) and later | Also floating panels, detach and attach, undo of a close, focus history, repeat-safe splits and floating panels, and the privacy status |

`synth-code rex doctor` reads the methods the server lists. The revision number decides nothing.

Pages: [the module](rex/module.md), [actions and keys](rex/actions.md), [panels](rex/panels.md), [layouts](rex/layouts.md), [hooks](rex/hooks.md), and [a tour from a key to a hook](rex/tour.md).

Synth Code bundles `synth_code.lua` and optional lab helpers for arranging and navigating side panes inside Rex:

```sh
synth-code rex enable         # install synth_code.lua, load it from init.lua and reload Rex
synth-code rex reload         # read your action file again
synth-code rex safe [on|off]  # Synth Code's own actions only, without your actions and keys
synth-code rex disable        # stop loading the module; init.lua gets its old bytes back
synth-code rex uninstall      # disable, and remove the module
synth-code rex actions        # list every action (supports --json, --describe NAME, --mcp-tools)
synth-code rex preview NAME   # what an action would do here, and what this Rex server lacks for it
synth-code rex run NAME --session SESSION [--args JSON]
synth-code rex recipes        # list saved layouts (supports --json, --store FOLDER)
synth-code rex recipes save|preview|apply|disable|enable NAME --session SESSION
synth-code rex recipes restore --session SESSION
synth-code rex hooks          # list hooks and how each last ran
synth-code rex hooks add NAME EVENT ACTION [--args JSON]
synth-code rex hooks on|off|try|runs|remove NAME
synth-code rex project        # this folder's actions: preview, `enable SHA256`, `disable`
synth-code rex mcp --session SESSION  # the same actions as MCP tools for one pane
synth-code rex setup          # install or refresh synth_code.lua only
synth-code rex doctor         # verify PATH, Rex CLI/server help.all capabilities, macOS privacy, synth_code.lua, and config
synth-code rex doctor --json  # emit machine-readable JSON diagnostics (exit 0 on pass/warn, 1 on fail)
synth-code rex status         # print current Rex preflight and server capability status (supports --json)
synth-code rex privacy        # inspect macOS privacy permissions via server.apple.privacy_status (supports --json)
synth-code rex back           # jump back to the previous Rex block via focus_history.reverse (supports --session, --window, --json)
synth-code rex lab-install    # install the lab Lua helpers
```

Use `synth-code rex lab-lua` to print the lab Lua to stdout.

- **Preflight diagnostics (`synth-code rex doctor`):** checks `synth-code` visibility on `PATH` (including `uv tool dir --bin` when applicable), `rex` CLI availability (`rex version`), live Rex server reachability and `help.all`-verified capabilities (`idempotent_creation_methods`, `floating_layers`, `detach_block`, `focus_history`, `undo_close`, `privacy_status`, and `block_creators`, or `warn` when offline), installed `synth_code.lua` SHA-256 parity and `init.lua` `require("synth_code")`, `rex config check` validation of Synth Code actions and OSC 7577 resume trust rules, and a `macos_privacy` check via `server.apple.privacy_status` (redacting home paths and warning/skipping gracefully offline or on non-macOS hosts). Pass `--dir DIR` to inspect a non-default Rex config directory or `--rex-server unix://...` to target an isolated Rex socket.
- **Standalone helpers (`rex privacy` and `rex back`):** `synth-code rex privacy [--json]` queries `server.apple.privacy_status` with redacted paths; `synth-code rex back [--session SESSION] [--window WINDOW] [--json]` invokes `focus_history.reverse` so users and Lua actions can return to the previous Rex pane without extra wrappers.
- **Own actions and keys:** `~/.synth-code/rex/actions.toml` holds `schema = "synth-code.rex-actions.v1"`, `[[actions]]` (`name`, `title`, `params`, `steps = [{ action, args }]`) and `[[keys]]` (`key`, `action`, `args`, `replace`). A key that Rex's configuration already uses is kept unless `replace = true`; `synth-code rex run synth_code_keys` lists both. A project offers actions, never keys, in `.synth-code/rex-actions.toml`; they stay off until you enable the file's exact SHA-256, and an edit turns them off again.
- **Panels:** `synth_code_panel_open` opens a comparison or a question in a floating layer, or in a split where the server has no layers. Minimize, restore, resize, order, detach, attach, pin, close and reopen are actions too. Close and reopen run only from the palette or a key.
- **Layouts:** `~/.synth-code/rex/layouts/NAME.json` holds `schema`, `enabled` and `panels`, each with `name`, `panel` (`comparison` or `question`) and `at`. `at.place` is `float` (`x`, `y`, `width`, `height`, `minimized`), `right`, `left`, `above` or `below` (`share`, and `beside` for another panel), `tab` or `detached`. A wrong field is refused by its name. Applying reuses open panels, opens the missing ones and never moves the pane that has the focus. Restoring closes only the panes the layout made. The front-to-back order of floating panels, pins and evidence are not saved. To use a key, bind `synth_code_layout_apply` with `args = { name = "NAME" }`.
- **Idempotent splits and native floating layers:** when the Rex server's own `help.all` lists the methods, companion pane opens pass a deterministic `idempotency_key` to `session.new_split` across initial requests and bounded retries, and `float_tool` opens native `session.new_layer` floating panels (`focus=False`, fractional bounds) directly. Older servers (such as API revision 24) fall back cleanly to single-shot splits and custody reconciliation without sending unsupported fields.

- **Platform scope:** this setup documents the **macOS** desktop path for in-pane status, resume and lab actions.
- **Upgrade:** after upgrading `synth-code` (`uv tool upgrade synth-code` or `synth-code update`), rerun `synth-code rex enable` to update `~/.config/rex/synth_code.lua`. Unmodified shipped copies upgrade automatically with a timestamped backup; local edits are preserved unless you pass `--force`.
- **Clean removal:** run `synth-code rex uninstall`, and delete `~/.config/rex/synth_code_lab.lua` if you installed it.
- **Attach to Rex:** use the global `--rex-server` option to select a Rex socket when reattaching. The terminal keeps the selected server when it opens or reloads panes.
- **Program Resume (OSC 7577):** when the interactive TUI attaches to a TTY with a valid `OSC7577_TOKEN` (in Rex or any standalone terminal supporting OSC 7577), Synth Code emits a signed OSC 7577 frame carrying its exact reattach `argv` (`synth-code --state … --run … attach`), absolute workspace `cwd`, process ID, timestamp, and SHA-256 MAC (`sha256(body:token)` within the 2048-byte frame cap). In standalone non-Rex terminals only OSC 7577 is emitted (Rex-specific OSC 7501 status frames are suppressed).
  - **Lifecycle:** intentional user exits (`/exit`, `Ctrl+D`, or confirmed double `Ctrl+C`) emit signed `clear=1` so exited sessions are not resurrected; crashes, `SIGTERM`, `SIGHUP`, PTY hangup (`EOF`), and `Ctrl+R` / `/layout reload` retain the active resume record so the terminal can restore the session. Switching runs re-reports the new run (or emits `clear=1` if the new run or path cannot be represented within protocol bounds); returning from an external editor (`Ctrl+G`) or `SIGCONT` refreshes the report.
  - **Token scrubbing:** at interactive TUI startup, Synth Code captures `OSC7577_TOKEN` into PID-scoped process memory and removes it from `os.environ` and child-process environments (editors, daemons, MCP servers, supervisors, and Rex CLI helpers) so child processes cannot spoof resume reports. Same-PID reloads (`Ctrl+R` / `/layout reload`) restore the captured token across `execvpe`.
  - **Trust rules (`synth_code.lua`):** `synth_code.lua` installs scoped `resume.trust.synth-code*` rules trusting `synth-code --state <under XDG_STATE_HOME/synth-code>` with `--run <id|uuid>` or `--rex-run-hex <id> <id>`. Commands carrying an explicit `--rex-server` socket URI are intentionally not auto-trusted by default so trust is never broadened to arbitrary socket paths. Because `synth_code.lua` does not execute shell commands at config load while Synth Code reports canonicalized `--state` paths, set `XDG_STATE_HOME` to a canonical path (for example `/private/tmp/...` rather than symlinked `/tmp/...` on macOS) so `rex.match.under(...)` trust matching succeeds.
- **Studio panels over MCP:** an owner connection discovers live panels opened by `synth-code rex-view studio` in the same workspace, run and state directory. To select a custom socket explicitly, pass `--glyph-panel PANEL_ID=/absolute/socket/path` after `mcp serve`, using the panel ID and socket from the Studio receipt. See [MCP servers](MCP.md).
- **Read-only custom action scope:** the Rex Lua bridge accepts strictly scoped read/navigation, selection, and lab-state requests backed by the session's per-block binding file and token (capped at `4096` bytes per request). Lua actions cannot approve or deny file effects, grant permissions, or launch jobs.
- **Unrelated policies:** auto-approve (`/yolo`) and local usefulness measurement remain beta-only and are not in the public edition. Every write waits for an explicit owner decision, or for a standing approval that the owner gave to one tool for one hour. A standing approval belongs to the agent that asked: it also covers the agents above that one and the side agents, never an agent below or beside it, and one given to a side agent covers only that agent. A standing approval never covers spending, the network, credentials, exact content, writes outside the project, or what agents may do.

See also [Install](INSTALL.md) · [MCP servers](MCP.md) · [Data and network](NETWORK.md) · [Security](../SECURITY.md)

## Author and reopen a local Glyph recipe

`synth-code glyph-recipe schema recording.ndjson --cursor 12` shows the fields,
declared units, and up to three observations at that cursor. Use the recording's
stable observation key and evidence reference when writing a
`synth.glyph-recipe.v1` JSON view. The base recipe fields are `recipe_id`,
`title`, `source_path`, `key_field`, `reference_field`, and `select`,
alongside the `schema` identifier.

```sh
synth-code glyph-recipe preview recording.ndjson --cursor 12 --view recipe.json
synth-code glyph-recipe save recording.ndjson --cursor 12 --view recipe.json \
  --question "Which samples meet the baseline?" --output revision-1.json
synth-code glyph-recipe reopen recording.ndjson --view revision-1.json
```

After revising the recipe for a new question, save to a new file with
`--previous revision-1.json`. The revision pins the recording bytes and cursor
and links the prior revision. Pass `--select ID` to retain a selected
observation and receive its evidence citation. A separate reader can reopen
the saved view against the original recording or transfer it to a different
recording with `--transfer --cursor N`. Transfer uses the new recording's
observation keys and measurements. Pass `--plain --width 80` for terminal
output. These commands read saved local data and make no provider calls.
