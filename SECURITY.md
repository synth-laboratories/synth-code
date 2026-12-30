# Security

## Reporting a vulnerability

Report vulnerabilities privately to **josh@usesynth.ai**. Include the Synth Code version, your platform, a minimal reproduction and the boundary you think is affected. Remove credentials, private run history and workspace contents from the report. Do not put any of these in public issues.

## What the agent can do

The four workspace tools are `read_file`, `count_bytes`, `create_file`, and `replace_file`. Each role also has its own set of runtime, plugin and MCP tools.

- `read_file` and `count_bytes` read files inside the workspace.
- `create_file` and `replace_file` propose changes. You can approve or deny each change, including a restore of an earlier edit. A denial leaves the file untouched.
- Core can run a confined shell command. A read-only command runs without an approval card when it requests no writable workspace paths and no network access. It can write to its private temporary directory.
- Commands that request workspace writes or network access require approval. The card shows the command, working directory, timeout, writable paths and network setting.
- When a Manager message wakes Core, that turn reaches only the project until you send a message into it. Its read-only commands read the project, their temporary folder, the system and installed tools. Earlier auto-approvals do not apply, and subagents and MCP tools are not available. The turn that starts because a job of such a turn failed is limited too. Other turns that a failed job, a monitor or a schedule starts are not.

### What the command sandbox does not cover

A confined command can read most of your disk. Synth Code hides credential files from it: it knows them by name and place, such as `.env`, `*.pem`, `~/.ssh` and `~/.aws`, and by the variables that move them. These cases are not covered:

- **A credential file with another name.** A copy, or a file whose name does not say that it holds a secret, is readable.
- **Other programs' files under your account.** Anything that is not a known credential file is readable, in every folder that you can read.
- **Hard links on macOS.** Synth Code finds hard links in the workspace to the credential files of your home folder and of the workspace's top folder. It does not find hard links outside the workspace, or to a credential file in a deeper folder. On Linux it finds those in the workspace, for every credential file in it.
- **Credential files elsewhere on Linux.** They are hidden in your home folder's usual places, in the workspace and where a variable moved them. In any other folder they stay readable. On macOS the names are hidden everywhere.
- **Local sockets on Linux.** `/run` and `/tmp` are replaced by empty folders, so a program cannot use files there. A socket elsewhere that its program opened by a relative name is not found and stays reachable.
- **A path that changes before the start.** Synth Code checks the writable paths on the card, then starts the command. Another program running under your account could replace a path with a link in between.

Approve writable paths and network access with this in mind, and keep secrets that a command must not read out of the account that runs Synth Code.

File contents and command output can reach the model provider assigned to that role. See [Data and network](docs/NETWORK.md).

## Sign-in and spending

Synth Code supports Synth sign-in (for Inkling) and ChatGPT / Codex subscription sign-in (`/login codex`, for GPT; see [Data and network](docs/NETWORK.md)). `synth-code login` signs in to Synth and grants Inkling use within your plan's limits. `synth-code logout` removes the Synth sign-in.

## Privacy

<!-- model-privacy:begin (generated from python/synth_code/model_privacy.py) -->

**Inkling 2 Mini**. Shoal keeps Free-plan prompts and outputs temporarily in memory. Served by Synth or Prime Intellect via OpenRouter. Shoal requests zero retention and no data collection on OpenRouter. OpenRouter's policy and exceptions apply. [OpenRouter retention policy](https://openrouter.ai/docs/guides/features/zdr) (read 2026-12-11).

Shoal may retain usage metadata. Synth Code saves run history locally.

<!-- model-privacy:end -->

## Credentials

The Synth SDK (`synth-ai`) owns the Synth credential file, `~/.config/synth/credentials.json`. The public build always uses this path and ignores `SYNTH_AUTH_FILE`.

- The SDK writes the file atomically: it writes a temporary file with mode 0600 in the same directory, syncs it, then renames it over the old file.
- The SDK creates the directory with mode 0700 when it does not exist. It does not change the mode of a directory that already exists.
- The SDK refuses to read the file if its group or other permission bits are set.
- Synth Code serialises its own credential changes with a lock file next to the credential file. It opens the lock with `O_NOFOLLOW`, so a symlinked lock is refused. It also refuses a lock that is not a regular file, not owned by you, or readable by others (`unsafe_credential_lock`).
- Errors carry codes, not token values.

## Telemetry

Synth Code sends no automatic client telemetry or crash reports. See [Data and network](docs/NETWORK.md) for sign-in records, manual feedback, and network calls.

## Local data

Run history and exported transcripts are plaintext local files protected by filesystem permissions. They can contain your input, tool output and file contents. Share only what you mean to share.
