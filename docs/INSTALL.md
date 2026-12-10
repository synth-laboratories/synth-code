# Install

## Platforms

Synth Code ships wheels for two platforms:

- Apple Silicon (arm64) on macOS 15 or later.
- Linux x86_64 with glibc 2.39 or later. Ubuntu 22.04, Debian 12 and RHEL 9 ship older glibc and are not supported.

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

## What 0.0.4 includes

Synth Code runs a core agent alongside default-on side agents (**Manager**, **Advisor**, and **Visualizer**). Inkling runs through your Synth account (`/login synth`) and GPT runs through your ChatGPT sign-in (`/login codex`); side agents default to Inkling through your Synth plan, and you can switch routes with `/providers set synth|codex core|side|both` or toggle side agents off with `synth-code side-agents off`. Every workspace write, paid launch, and MCP server write tool waits for your approval.

Known issue in 0.0.4: the hosted Inkling side-agent session can fail with HTTP 404. Use `synth-code side-agents off` to continue with Core.

Public 0.0.4 includes bundled plugin packs (`core`, `glyph`, `subagents`, `harbor`, `hillclimb`, `containers`, `jobs`, `pressure`, `tanha`, `tracepress`, `dspy`, and `gepa-ai`), Glyph visual views (targeting `synth-glyph` 0.0.5), Rex Lua pane controls, memory and research records, saved Temper review workflows, local resource review (pause and dispute), hosted artifact sharing, and MCP support (see [MCP servers](MCP.md) and [Customize](CUSTOMIZE.md)).

For DSPy and gepa-ai workflows, Core can propose confined Python jobs using `script_launch`. Approval binds the script and input bytes by SHA-256. The job waits for your approval, and Core can read the results with `script_result`.

Synth Index, hosted cloud swarms (`swarm-start`/`swarm-file`/`swarm-result`), and MCP approval grants are outside the public edition. See the [changelog](../CHANGELOG.md). For the optional research lab, see [Rex setup](CUSTOMIZE.md#rex-lua-setup).

## Install

```sh
uv tool install synth-code
```

Synth sign-in is part of the base install. The `synth` extra (`synth-code[synth]`) still resolves for this release but adds nothing; it will be removed later.

The macOS binary carries only the linker's ad-hoc signature. It is not notarized.

## Sign in

```sh
synth-code login --device --with-inkling --ceiling-micros 1000000
```

This prints a device code and a URL. Finish the sign-in in your browser. `--with-inkling` grants Inkling use; `--ceiling-micros` caps what Inkling may spend under this sign-in in millionths of a dollar (the CLI default when omitted is `50000`, i.e. $0.05; `1000000` sets a $1.00 cap). Paid funding is used only if you pass `--allow-paid`. You can also authenticate ChatGPT inside the app with `/login codex` (never an API key).

- `synth-code account` shows your account, plan and balance.
- `synth-code logout` signs out.

Inside Synth Code, `/login synth` signs in through your browser and falls back to a device code; `/login synth device` forces the device code. `/login status` shows what is signed in.

See [SECURITY.md](../SECURITY.md) and [Data and network](NETWORK.md) for what the sign-in allows and what is sent.

## Run

```sh
synth-code --workspace "$PWD"
```

When Inkling wants to create or replace a file, the turn pauses and shows the proposed change. Approve it and the file is written; deny it and the file is left untouched and Inkling is told the change was denied. Approved changes are journaled, so detaching and reattaching (`synth-code --workspace "$PWD" attach`) shows the committed history without sending the turn again.

## Usage and billing

Each Inkling turn records a usage receipt: the model, the Synth receipt id for each step, and the accounting fields as Synth reported them. A field Synth did not report is shown as unreported, not as zero. Spend under a sign-in stops at its ceiling.

## Upgrade

```sh
uv tool upgrade synth-code
```

## Uninstall

```sh
uv tool uninstall synth-code
```

`uv tool uninstall` removes only the installed tool. Upgrade and uninstall leave these in place:

- Run history: one directory per workspace under `~/.local/state/synth-code/` (or `$XDG_STATE_HOME/synth-code/`).
- Synth credentials: `~/.config/synth/credentials.json`.

Delete them yourself if you want them gone.

## Convert v0.01 history

Save a v0.01 run as a read-only HTML transcript:

```sh
synth-code convert-v0.01-history STORE DEST
```

`STORE` is the v0.01 store directory. `DEST` is where the transcript is written.
