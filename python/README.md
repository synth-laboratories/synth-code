# Synth Code

**Build** `0.0.9`

Synth Code is a terminal coding agent for researchers backed by a Rust/Temper runtime that owns turns, tool calls, approvals, monitors, and the durable journal. Core and side agents (**Manager**, **Advisor**, and **Visualizer**) wait for your approval before making writes or paid launches.

- **Providers and default-on side agents:** Inkling runs via Synth (`/login synth`) and GPT runs via your ChatGPT sign-in (`/login codex`). Side agents are **on by default** and use Inkling through your Synth plan. Use `/providers set codex side` to route side agents through ChatGPT, `/model` to select a model, or `synth-code side-agents off` to disable side agents.
- **Glyph visual views:** Responsive terminal views (via `synth-glyph`) at 48, 80, and 96 columns, covering evaluations, paired comparisons, evidence inspection, optimizer frontiers, and autoresearch runs.
- **Rex Lua pane controls:** Opt-in actions, panels, layouts and hooks via `synth-code rex enable` (macOS). Nothing here approves a request or grants a permission.
- **macOS Desktop companion** connects the Mac app, which `synth-code desktop install` builds, and its floating Pill to the same local runtime as the terminal. Manager can delegate work to Advisor and Visualizer. The terminal works independently.
- **Bundled plugin packs** include `harbor`, `hillclimb`, `containers`, `jobs`, `econ`, `pressure`, `tanha`, `tracepress`, `dspy`, `gepa-ai`, `core`, `glyph`, and `subagents`.
- **Approved Python jobs:** Core can propose DSPy and gepa-ai jobs as confined scripts. Approval binds the exact script and inputs by SHA-256.
- **Research records, memory, and walkthroughs:** Cross-session research records, structured finished-result walkthroughs, local memory (`synth-code memory`, `pressure`, `tanha`), saved review workflows (`synth-code review-workflow`), local resource review (pause and dispute), and hosted artifacts (`publish`, `pin`, `artifact`, `share`, `unshare`).
- **MCP server and host:** Connect external MCP servers such as Linear (with sandboxed read-only `mcp_run` chaining), drive a workspace session over stdio with `synth-code mcp serve`, inspect Glyph Studio panels as the workspace owner, or run a standalone side-agent MCP session with `synth-code --run review-draft serve-mcp`.
- **Idle runtime management:** Detached workspace runtimes exit automatically once idle and can be inspected or stopped with `synth-code runtimes` and `synth-code runtimes stop`.

## Install

Synth Code needs Python 3.11 or later and [uv](https://docs.astral.sh/uv/). Wheels are published for Apple Silicon (arm64) on macOS 15 or later and for Linux x86_64 with glibc 2.34 or later (Ubuntu 22.04, Debian 12 or later).

```sh
uv tool install synth-code
```

This installs the `synth-code` CLI and the `synth-code-daemon` background runtime launcher. Or use the hosted bootstrap installer:

```sh
curl -fsSL https://www.usesynth.ai/synth-code/install.sh | sh
```

Ensure `$(uv tool dir --bin)` is on your `PATH` (run `uv tool update-shell` if needed) so external hosts such as Rex and MCP clients can launch `synth-code`.

## Sign in

```sh
synth-code login
```

Finish the sign-in in your browser; this also sets up Inkling. Inside the app, use `/login synth` for Synth (Inkling) or `/login codex` for ChatGPT (GPT).

## Run

```sh
synth-code --workspace "$PWD"
```

Approved file edits, tool actions, and decisions are recorded in the workspace journal. Detach with `/exit` and reopen the same state with `synth-code --workspace "$PWD" attach` without replaying completed turns. Every write waits for an explicit owner approval in the public edition.

## Privacy

<!-- model-privacy:begin (generated from python/synth_code/model_privacy.py) -->

**Inkling 2 Mini**. Shoal keeps Free-plan prompts and outputs temporarily in memory. Served by Synth or Prime Intellect via OpenRouter. Shoal requests zero retention and no data collection on OpenRouter. OpenRouter's policy and exceptions apply. [OpenRouter retention policy](https://openrouter.ai/docs/guides/features/zdr) (read 2026-12-11).

Shoal may retain usage metadata. Synth Code saves run history locally.

<!-- model-privacy:end -->

## More

- [Website](https://www.usesynth.ai/synth-code)
- [Documentation](https://www.usesynth.ai/docs/synth-code/install)
- [Rex setup](https://github.com/synth-laboratories/synth-code/blob/main/docs/CUSTOMIZE.md#rex-lua-setup)
- [Customize](https://github.com/synth-laboratories/synth-code/blob/main/docs/CUSTOMIZE.md)
- [Install](https://github.com/synth-laboratories/synth-code/blob/main/docs/INSTALL.md)
- [MCP servers](https://github.com/synth-laboratories/synth-code/blob/main/docs/MCP.md)
- [Security](https://github.com/synth-laboratories/synth-code/blob/main/SECURITY.md)
- [Data and network](https://github.com/synth-laboratories/synth-code/blob/main/docs/NETWORK.md)
- [Changelog](https://github.com/synth-laboratories/synth-code/blob/main/CHANGELOG.md)
