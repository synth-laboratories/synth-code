# Synth Code

**Build** `0.0.9`

Synth Code is a terminal coding agent for researchers. The Rust/Temper runtime
owns turns, tool calls, approvals, monitors, and the durable journal. Inkling
runs through your Synth plan (`/login synth`) and GPT runs through your ChatGPT
sign-in (`/login codex`). Side agents (Manager, Advisor, and Visualizer) are on
by default and run on Inkling via Synth by default, with GPT via ChatGPT also
supported.

Learn more at [www.usesynth.ai/synth-code](https://www.usesynth.ai/synth-code).

## Install and run

Synth Code 0.0.9 ships wheels for two platforms (requiring Python 3.11 or later and
[uv](https://docs.astral.sh/uv/)):

- Apple Silicon (`arm64`) on macOS 15 or later.
- Linux `x86_64` with glibc 2.34 or later (Ubuntu 22.04, Debian 12 or later;
  older distributions such as Ubuntu 20.04 and Debian 11 are not supported).
  Commands also need Bubblewrap; see [Commands on Linux](docs/INSTALL.md#commands-on-linux).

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

To check the script first, compare our site's copy with the one on GitHub. It runs only if they match:

```sh
curl -fsSLO https://www.usesynth.ai/synth-code/install.sh
curl -fsSL https://raw.githubusercontent.com/synth-laboratories/synth-code/main/install.sh | cmp - install.sh &&
  sh install.sh
```

The script accepts only the installer files whose SHA-256 it lists, and they
check who published the release. Installing and updating need no sign-in.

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

The macOS Desktop app and floating Pill share work with the terminal over a live session stream. Type a request in the Pill or use local dictation and edit the transcript. Manager can ask Advisor for a second opinion and pass a selected result to Visualizer. Open **Sessions** to follow their work, and use **Automations** to see and control checks, live panels, schedules, events, state machines and DAGs. Automations run with the app and terminal closed while the Mac is awake. After you restart or sign out of the computer, open Synth Code in that project once; until then its automations do not run. Each schedule sets whether a missed time runs once or is skipped. Hiding the window keeps sessions running.

There is no app to download: `synth-code desktop install` builds it on your Mac. The speech model is separate. The terminal
works on its own. Dictation runs locally with the speech model installed.
Sending a message to Manager uses Inkling 2 Mini through Synth.

## Research notebook

The macOS app includes a research notebook. A notebook is a folder on your Mac that holds linked pages, Python experiment cells, Lean files and LaTeX papers. You can pack selected results into one handoff file, and another person can open it and check each file against its digest.

Notes, cells, proofs and papers work without an account. An agent turn uses your ChatGPT or Synth sign-in, or a model server running on the same Mac, and you approve the exact text first. Lean and TeX are not included. See the [notebook guide](docs/notebook.md).

## Use with Rex

Synth Code integrates with [Rex](https://www.superlogical.com/rex/docs/installation)
on macOS for in-pane status, session resume, companion panes, and read-only lab
helpers. Make sure both `rex` and `$(uv tool dir --bin)` are on your `PATH`:

```sh
synth-code rex enable         # install synth_code.lua, load it from init.lua and reload Rex
synth-code rex doctor         # verify PATH, Rex CLI/server API, Lua helper, and config
```

### Rex API compatibility

| Rex | What works |
| --- | --- |
| **API 24** (`0.1.0-preview.25`) | Status, session resume, splits, actions and lab helpers |
| **API 31** (`1.0.1`) and later | Also floating panels, detach and attach, undo of a close, focus history, repeat-safe splits and floating panels, and the privacy status |

`synth-code rex doctor` reads the methods the server lists. The revision number decides nothing.

- **Upgrade:** run `uv tool upgrade synth-code` (or `synth-code update` for
  hosted-installer installs), then run `synth-code rex enable` to refresh the
  shipped `synth_code.lua` helper (unmodified copies upgrade automatically with
  a backup; local edits are preserved unless `--force` is passed).
- **Clean removal:** run `synth-code rex uninstall`, and optionally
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

Hosted Synth Index, hosted cloud swarms (`swarm-start`/`swarm-file`/`swarm-result`),
and MCP approval grants are outside the public edition.

[Install](docs/INSTALL.md) · [Customize](docs/CUSTOMIZE.md) · [Stay in control](docs/SECURITY_GUIDE.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Apache 2.0 license](LICENSE)
