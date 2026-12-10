# Customize Synth Code

Synth Code keeps user configuration explicit, bounded, and inspectable. Workspace repositories cannot silently register MCP servers, install plugins, or bypass local approvals.

## Workspace profiles

Every run stores its active JSON profile in the local journal. The public starter defines `protocol`, `core`, `side`, `wake`, `attention` (`min_delta`, `limit`, `notify`), `advisor`, `subagents`, and `machines`.

```sh
synth-code profile init       # write the starter and back up any existing profile file
synth-code profile show       # print the resolved workspace profile or packaged default
synth-code profile revert     # restore the previous profile file when a backup exists
```

For an existing run, apply a specific profile with `synth-code configure path/to/profile.json` or `/profile path/to/profile.json` inside the terminal. Start a fresh run with `synth-code open --profile path/to/profile.json`.

- Bundled plugins are discovered strictly from the installed `synth-code` distribution; user-written plugin installation is not part of v0.0.4.
- Inspect or change a pack with `synth-code plugins status PACK`, `synth-code plugins enable PACK`, `synth-code plugins disable PACK`, or `synth-code plugins undo PACK`. Invoke a pack's verb with `synth-code plugins call PACK VERB`. Follow any approval prompt before executing a pack change.
- Toggle default-on side agents with `synth-code side-agents status|on|off [--state DIR] [--json]`, or open/close the panel in-app with `/sideagents open|close`.

## Workspace instructions (`AGENTS.md`)

Place `AGENTS.md` in your workspace root (or any ancestor directory up to `~`).

- Loaded at session start for the **core** agent only; side agents do not read `AGENTS.md`.
- Each file is capped at **32 KiB** (`32768` bytes); longer bodies keep their leading valid UTF-8 prefix and are flagged as truncated.
- Edits made mid-session do not mutate an already-started session.
- Inspect the resolved documents and guide index inside the terminal with `/context`.

## Providers and side-agent model routing

Both subscription providers are first-class in v0.0.4:

- **Synth (Inkling):** `/login synth` (or `/login synth device`, and `synth-code login --device --with-inkling --ceiling-micros 1000000` on the CLI).
- **ChatGPT / Codex (GPT):** `/login codex`.
- **Check auth state:** `/login status` or `synth-code account`.

Side agents (Manager, Advisor, and Visualizer) are **on by default** and run on **Inkling through your Synth plan** by default; routing them (or core) to **GPT through ChatGPT sign-in** is also supported.

```text
/providers set synth core|side|both
/providers set codex core|side|both
/model [AGENT [MODEL [EFFORT]]]
```

From the CLI, pass `--provider`, `--model`, and `--effort` to `synth-code open`.

## MCP servers and skills

- **Add, authenticate, and enable:** register a catalog server with `synth-code mcp add linear`, an HTTP server with `synth-code mcp add --id ID --url URL`, or a stdio server with `synth-code mcp add --id ID --stdio COMMAND`. For an HTTP server that uses OAuth, sign in with `synth-code mcp login ID`. Enable the server in the current workspace with `/mcp enable ID` or `synth-code mcp enable ID`. A repo's `synth-code.toml` alone never activates a server without your trust record in `~/.synth-code/mcp/trust.json`.
- **Reads vs. writes:** read tools run directly (including sandboxed read-only chaining via `mcp_run`); write tools and unclassified tools pause on an approval card. See [MCP servers](MCP.md) and [Data and network](NETWORK.md) for details.
- **Headless server:** start or reuse a workspace run with `synth-code serve` and attach stdio MCP clients with `synth-code mcp serve`. Use `synth-code serve --foreground` to run only the daemon under a supervisor. For standalone side-agent MCP, use an explicit review run, such as `synth-code --run review-draft serve-mcp`.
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
python -m pip install 'synth-code[tracepress]==0.0.4'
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
| `rust_step_output_tokens` | `12288` tokens | Per-step model output cap |
| `approval_grace_seconds` | `0.3` s | Suppresses accidental type-ahead approval keys |
| `rust_runtime_idle_exit_seconds` | `600` s | Idle runtime exits automatically with no client or active work |
| `mcp_run_timeout_seconds` | `30` s | Read-only MCP script wall-time cap |
| `mcp_run_cpu_seconds` | `10` s | Read-only MCP script CPU cap |
| `mcp_run_calls_max` | `20` calls | Read-only MCP script call cap |
| `mcp_run_script_bytes_max` | `16384` bytes | Read-only MCP script size cap |
| `rex_lua_request_bytes_max` | `4096` bytes | Rex Lua bridge JSON request cap |

List detached workspace runtimes with `synth-code runtimes`. To stop one, use `synth-code runtimes stop --workspace "$PWD"`. Use `synth-code runtimes stop --idle` for idle runtimes or `synth-code runtimes stop --all` for every runtime with no work in flight. Add `--force` to include active work.

## Rex Lua setup

Download Rex for macOS from [Superlogical](https://www.superlogical.com/rex/docs/installation) and make the `rex` CLI available on your PATH. The lab targets Rex `0.1.0-preview.25` (API revision 24).

Synth Code bundles `synth_code.lua` and optional lab helpers for arranging and navigating side panes inside Rex:

```sh
synth-code rex setup          # install or refresh the opt-in synth_code.lua helper
synth-code rex lab-install    # install the lab Lua helpers
```

Use `synth-code rex lab-lua` to print the lab Lua to stdout.

- **Platform scope:** this setup documents the **macOS** desktop path for in-pane status, resume and lab actions.
- **Attach to Rex:** use the global `--rex-server` option to select a Rex socket when reattaching. The terminal keeps the selected server when it opens or reloads panes.
- **Studio panels over MCP:** an owner connection discovers live panels opened by `synth-code rex-view studio` in the same workspace, run and state directory. To select a custom socket explicitly, pass `--glyph-panel PANEL_ID=/absolute/socket/path` after `mcp serve`, using the panel ID and socket from the Studio receipt. See [MCP servers](MCP.md).
- **Read-only custom action scope:** the Rex Lua bridge accepts strictly scoped read/navigation, selection, and lab-state requests backed by the session's per-block binding file and token (capped at `4096` bytes per request). Lua actions cannot approve or deny file effects, grant permissions, or launch jobs.
- **Unrelated policies:** auto-approve (`/yolo`) and session approval grants remain beta-only in public v0.0.4; every write waits for an explicit owner decision.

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
