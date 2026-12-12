# Synth Code

Synth Code is a terminal coding agent for researchers. The Rust/Temper runtime
owns turns, tool calls, approvals, monitors, and the durable journal. Inkling
runs through your Synth plan (`/login synth`) and GPT runs through your ChatGPT
sign-in (`/login codex`). Side agents (Manager, Advisor, and Visualizer) are on
by default and run on Inkling via Synth by default, with GPT via ChatGPT also
supported.

## Install and run

On Apple Silicon with macOS 15 or later, or Linux x86-64 with glibc 2.39 or
later, install with uv and sign in:

```sh
uv tool install synth-code
synth-code login
synth-code --workspace "$PWD"
```

`synth-code login` signs you in to Synth in your browser and sets up Inkling
(add `--device` to use a device code instead). You can also sign in
to ChatGPT inside the app with `/login codex` and assign providers with
`/providers set synth|codex core|side|both`. See the
[install guide](docs/INSTALL.md) for account and platform details.

## Privacy

<!-- model-privacy:begin (generated from python/synth_code/model_privacy.py) -->

**Inkling 2 Mini**. Shoal keeps Free-plan prompts and outputs temporarily in memory. Served by Synth or Prime Intellect via OpenRouter. Shoal requests zero retention and no data collection on OpenRouter. OpenRouter's policy and exceptions apply. [OpenRouter retention policy](https://openrouter.ai/docs/guides/features/zdr) (read 2026-12-11).

Shoal may retain usage metadata. Synth Code saves run history locally.

<!-- model-privacy:end -->

## What ships in 0.0.5

- **Default-on side agents** with Manager, Advisor, and Visualizer running next
  to Core under your approvals, plus `synth-code side-agents on|off|status` and
  `/model` / `/providers` routing.
- **Approval-gated local workspace and tool execution**, durable reattach
  (`synth-code --workspace "$PWD" attach`), local resource review (pause and
  dispute), and saved Temper review workflows (`synth-code review-workflow`).
- **Glyph visual views** (`synth-glyph` 0.0.5 compatible) adapting across 48-,
  80-, and 96-column widths, including autoresearch (`ar-single`, `ar-swarm`),
  evaluation, evidence inspection, and optimizer views.
- **Rex Lua pane controls** via `synth-code rex setup` (macOS desktop status
  and resume). See [Rex setup](docs/CUSTOMIZE.md#rex-lua-setup).
- **Approved Python jobs** for DSPy and gepa-ai. Core proposes a confined
  script launch and binds approval to SHA-256 digests of the script and inputs.
- **Bundled plugin packs:** `harbor`, `hillclimb`, `containers`, `jobs`,
  `pressure`, `tanha`, `tracepress`, `dspy`, and `gepa-ai` (plus `core`,
  `glyph`, and `subagents`).
- **Memory, research records, and walkthroughs** (`synth-code memory`,
  `pressure`, `tanha`), plus hosted artifact sharing (`publish`, `pin`,
  `artifact`, `share`, `unshare`).
- **MCP support:** connect external MCP servers (Linear curated) with read-only
  sandboxed `mcp_run`, drive Synth Code headlessly via `synth-code mcp serve`,
  or expose side agents via `synth-code --run review-draft serve-mcp`. Owner connections can inspect
  Glyph Studio panels. See
  [MCP servers](docs/MCP.md).
- **Idle runtime management:** workspace runtimes exit automatically after idle
  inactivity and can be listed or stopped with `synth-code runtimes`.

Synth Index, hosted cloud swarms (`swarm-start`/`swarm-file`/`swarm-result`),
and MCP approval grants are outside the public edition.

[Customize](docs/CUSTOMIZE.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Apache 2.0 license](LICENSE)
