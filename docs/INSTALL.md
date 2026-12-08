# Install

## Platforms

Synth Code ships wheels for two platforms:

- Apple Silicon (arm64) on macOS 15 or later.
- Linux x86_64 with glibc 2.39 or later. Ubuntu 22.04, Debian 12 and RHEL 9 ship older glibc and are not supported.

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

## What 0.0.3 includes

Synth Code runs one core agent, Inkling, in your workspace. Inkling is served by Synth, and you sign in with your Synth account. Every file change, and every write an MCP server tool would make, waits for your approval.

Optional side agents (Manager, Advisor and Visualizer) come in the bundled `subagents` pack, which is off by default. You can also connect MCP servers, with Linear first (see [MCP servers](MCP.md)), and use a ChatGPT / Codex subscription alongside Synth (`/login codex`).

Memory, hosted artifacts and Index are not in 0.0.3; this build refuses those commands with `edition_unavailable`. See the [changelog](../CHANGELOG.md).

## Install

```sh
uv tool install synth-code
```

Synth sign-in is part of the base install. The `synth` extra (`synth-code[synth]`) still resolves for this release but adds nothing; it will be removed later.

The macOS binary carries only the linker's ad-hoc signature. It is not notarized.

## Sign in

```sh
synth-code login --device --with-inkling --ceiling-micros 50000
```

This prints a device code and a URL. Finish the sign-in in your browser. `--with-inkling` grants Inkling use; `--ceiling-micros` caps what Inkling may spend under this sign-in, in millionths of a dollar (50000 is $0.05). Paid funding is used only if you pass `--allow-paid`.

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
