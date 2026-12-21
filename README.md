# Synth Code

**Build** `0.0.6`

Synth Code is a terminal coding agent for researchers. The Rust/Temper runtime
owns turns, tool calls, approvals, monitors, and the durable journal. Inkling
runs through your Synth plan (`/login synth`) and GPT runs through your ChatGPT
sign-in (`/login codex`). Side agents (Manager, Advisor, and Visualizer) are on
by default and run on Inkling via Synth by default, with GPT via ChatGPT also
supported.

Learn more at [www.usesynth.ai/synth-code](https://www.usesynth.ai/synth-code).

## Install and run

Synth Code ships wheels for two platforms (requiring Python 3.11 or later and
[uv](https://docs.astral.sh/uv/)):

- Apple Silicon (`arm64`) on macOS 15 or later.
- Linux `x86_64` with glibc 2.39 or later (Ubuntu 24.04 or later; older
  distributions such as Ubuntu 22.04, Debian 12, and RHEL 9 are not supported).

Install with `uv` (installs the `synth-code` CLI and `synth-code-daemon`
background runtime launcher):

```sh
uv tool install synth-code
synth-code login
synth-code --workspace "$PWD"
```

Or use the hosted bootstrap installer:

```sh
curl -fsSL https://www.usesynth.ai/synth-code/install.sh | sh
```

### Ensure `synth-code` is on `PATH` (for Rex and external hosts)

External hosts such as Rex and MCP clients may launch commands in non-login
shells. Confirm your `uv` tool bin directory is on `PATH`:

```sh
uv tool dir --bin
uv tool update-shell
```

If needed, add `export PATH="$(uv tool dir --bin):$PATH"` to your shell startup
file so `synth-code` and `synth-code-daemon` resolve consistently.

`synth-code login` signs you in to Synth in your browser and sets up Inkling
(add `--device` to use a device code instead). You can also sign in to ChatGPT
inside the app with `/login codex` and assign providers with
`/providers set synth|codex core|side|both`. See the
[install guide](docs/INSTALL.md) for hosted installer verification, upgrades,
account, and platform details.

## macOS Desktop companion

The macOS Desktop app and floating Pill share work with the terminal over a live session stream. Type a request in the Pill or use local dictation and edit the transcript. Manager can ask Advisor for a second opinion and pass a selected result to Visualizer. Open **Sessions** to follow their work, and use **Automations** for Temper state machines and live streams. Hiding the window keeps sessions running.

The companion and speech model are separate from the CLI wheel. The terminal
works on its own. Dictation runs locally with the speech model installed.
Sending a message to Manager uses Inkling 2 Mini through Synth.

## Use with Rex

Synth Code integrates with [Rex](https://www.superlogical.com/rex/docs/installation)
on macOS for in-pane status, session resume, companion panes, and read-only lab
helpers. Make sure both `rex` and `$(uv tool dir --bin)` are on your `PATH`:

```sh
synth-code rex setup          # install or refresh ~/.config/rex/synth_code.lua
synth-code rex doctor         # verify PATH, Rex CLI/server API, Lua helper, and config
```

### Rex API compatibility

| Rex API revision | Rex release baseline | Capabilities |
| --- | --- | --- |
| **API 24** | Rex `0.1.0-preview.25` | Baseline integration: in-pane status, session resume, single-shot split open with custody reconciliation fallback, read-only bridge, and lab helpers. |
| **API 37+** | Rex `1.0.x` or later | Full baseline plus idempotent `session.new_split` (preventing duplicate panes across retries) and native floating layer support. |

- **Upgrade:** run `uv tool upgrade synth-code` (or `synth-code update` for
  hosted-installer installs), then run `synth-code rex setup` to refresh the
  shipped `synth_code.lua` helper (unmodified copies upgrade automatically with
  a backup; local edits are preserved unless `--force` is passed).
- **Clean removal:** delete `~/.config/rex/synth_code.lua` (and
  `~/.config/rex/synth_code_lab.lua` if lab helpers were installed), remove
  `require("synth_code")` from `~/.config/rex/init.lua`, and optionally run
  `uv tool uninstall synth-code`.

See [Rex Lua setup](docs/CUSTOMIZE.md#rex-lua-setup) for full options, socket
selection (`--rex-server`), and Studio panels over MCP.

## Privacy

<!-- model-privacy:begin (generated from python/synth_code/model_privacy.py) -->

**Inkling 2 Mini**. Shoal keeps Free-plan prompts and outputs temporarily in memory. Served by Synth or Prime Intellect via OpenRouter. Shoal requests zero retention and no data collection on OpenRouter. OpenRouter's policy and exceptions apply. [OpenRouter retention policy](https://openrouter.ai/docs/guides/features/zdr) (read 2026-12-11).

Shoal may retain usage metadata. Synth Code saves run history locally.

<!-- model-privacy:end -->

## Highlights

- **Default-on side agents** with Manager, Advisor, and Visualizer running next
  to Core under your approvals, plus `synth-code side-agents on|off|status` and
  `/model` / `/providers` routing.
- **Approval-gated local workspace and tool execution**, durable reattach
  (`synth-code --workspace "$PWD" attach`), local resource review (pause and
  dispute), and saved Temper review workflows (`synth-code review-workflow`).
- **Glyph visual views** (`synth-glyph` compatible) adapting across 48-, 80-,
  and 96-column widths, including autoresearch (`ar-single`, `ar-swarm`),
  evaluation, evidence inspection, and optimizer views.
- **Rex Lua pane controls** via `synth-code rex setup` and `synth-code rex doctor`
  (macOS desktop status, resume, and companion panes). See
  [Rex Lua setup](docs/CUSTOMIZE.md#rex-lua-setup).
- **Approved Python jobs** for DSPy and gepa-ai. Core proposes a confined
  script launch and binds approval to SHA-256 digests of the script and inputs.
- **Bundled plugin packs:** `harbor`, `hillclimb`, `containers`, `jobs`, `econ`,
  `pressure`, `tanha`, `tracepress`, `dspy`, and `gepa-ai` (plus `core`,
  `glyph`, and `subagents`).
- **Memory, research records, and walkthroughs** (`synth-code memory`,
  `pressure`, `tanha`), plus hosted artifact sharing (`publish`, `pin`,
  `artifact`, `share`, `unshare`).
- **MCP support:** connect external MCP servers (Linear curated) with read-only
  sandboxed `mcp_run`, drive Synth Code headlessly via `synth-code mcp serve`,
  or expose side agents via `synth-code --run review-draft serve-mcp`. Owner
  connections can inspect Glyph Studio panels. See [MCP servers](docs/MCP.md).
- **Idle runtime management:** workspace runtimes exit automatically after idle
  inactivity and can be listed or stopped with `synth-code runtimes`.

Synth Index, hosted cloud swarms (`swarm-start`/`swarm-file`/`swarm-result`),
and MCP approval grants are outside the public edition.

[Install](docs/INSTALL.md) · [Customize](docs/CUSTOMIZE.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Apache 2.0 license](LICENSE)
