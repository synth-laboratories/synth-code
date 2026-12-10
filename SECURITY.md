# Security

## Reporting a vulnerability

Report vulnerabilities privately to **josh@usesynth.ai**. Include the Synth Code version, your platform, a minimal reproduction and the boundary you think is affected. Remove credentials, private run history and workspace contents from the report. Do not put any of these in public issues.

## What the agent can do

Workspace file access goes strictly through four workspace tools (`read_file`, `count_bytes`, `create_file`, `replace_file`). Additional runtime, memory/research-record, monitor, Glyph view, and enabled bundled-pack or MCP server tools are scoped explicitly per role profile. There is no arbitrary workspace shell execution tool in public 0.0.4.

- `read_file` and `count_bytes` read files inside the workspace.
- `create_file` and `replace_file` propose a change to a file inside the workspace. The change is written only after you approve it. A denied change leaves the file untouched.
- Every approved write is journaled before it is applied, so a restart or reattach does not apply it twice or send the turn again.
- There is no mode that skips approval.

What the tools read is sent to Synth with the turn. See [Data and network](docs/NETWORK.md).

## Sign-in and spending

Public 0.0.4 supports Synth sign-in (for Inkling) and ChatGPT / Codex subscription sign-in (`/login codex`, for GPT; see [Data and network](docs/NETWORK.md)). `synth-code login --device --with-inkling --ceiling-micros N` grants Inkling use capped at `N` millionths of a dollar (default `50000`, $0.05). Paid funding is used only when you pass `--allow-paid`. `synth-code logout` removes the Synth sign-in.

## Credentials

The Synth SDK (`synth-ai`) owns the Synth credential file, `~/.config/synth/credentials.json`. The public build always uses this path and ignores `SYNTH_AUTH_FILE`.

- The SDK writes the file atomically: it writes a temporary file with mode 0600 in the same directory, syncs it, then renames it over the old file.
- The SDK creates the directory with mode 0700 when it does not exist. It does not change the mode of a directory that already exists.
- The SDK refuses to read the file if its group or other permission bits are set.
- Synth Code serialises its own credential changes with a lock file next to the credential file. It opens the lock with `O_NOFOLLOW`, so a symlinked lock is refused. It also refuses a lock that is not a regular file, not owned by you, or readable by others (`unsafe_credential_lock`).
- Errors carry codes, not token values.

## Telemetry

Synth Code has no telemetry and no crash reporting. See [Data and network](docs/NETWORK.md) for every host it contacts and what it sends.

## Local data

Run history and exported transcripts are plaintext local files protected by filesystem permissions. They can contain your input, tool output and file contents. Share only what you mean to share.
