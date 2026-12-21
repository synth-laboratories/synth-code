# Data and network

Synth Code sends no automatic client telemetry or crash reports. This page lists every host it contacts and what it sends.

## Synth hosts

Synth Code contacts Synth hosts for sign-in, account checks, Inkling turns, and voluntary feedback you choose to send.

| Host | Used for |
| --- | --- |
| `api.usesynth.ai` | Synth sign-in, account status, balance, and voluntary feedback |
| `mcp.usesynth.ai` | Synth OAuth sign-in |
| `shoal.usesynth.ai` | Inkling model inference |

All three use HTTPS.

Synth records a successful new Synth Code OAuth sign-in with your account ID,
organization ID, time, and sign-in method. `/feedback MESSAGE` and
`synth-code feedback MESSAGE` send only the text you enter, a report ID, the
installed version, and your operating system (`macos`, `linux`, or `other`) to
`https://api.usesynth.ai/v1/synth-code/feedback` when you are signed in to Synth.
Reports contain no automatically attached transcripts, workspace files, or logs.

## ChatGPT / Codex subscription host

When you assign a role to Codex, Synth Code can check subscription usage at startup. It also contacts ChatGPT for status checks and turns on that role. These requests use the local OAuth session from `codex login`.

| Host | Used for |
| --- | --- |
| `chatgpt.com` | Codex subscription model inference and subscription usage status |

Uses HTTPS:

- `https://chatgpt.com/backend-api/codex/responses` (turn inference)
- `https://chatgpt.com/backend-api/wham/usage` (subscription usage and status)

## Calls on each turn

Before each Synth turn, Synth Code checks your account and lease:

- `https://api.usesynth.ai/v1/hillclimb/auth/whoami`
- `https://api.usesynth.ai/v1/billing/balance`
- `https://shoal.usesynth.ai/v1/session-budget`
- `https://shoal.usesynth.ai/v1/models`

The Synth turn itself goes to `https://shoal.usesynth.ai/v1/responses`.

A Codex subscription turn goes to `https://chatgpt.com/backend-api/codex/responses`, and subscription status checks read `https://chatgpt.com/backend-api/wham/usage`.

## What turns send

Each turn sends the model name, conversation, active tool definitions and tool results to the provider assigned to that role. Results can include file contents and command output.

The four workspace tools are `read_file`, `count_bytes`, `create_file`, and `replace_file`. The role can also have runtime, plugin and MCP tools. File changes require approval. A confined read-only command can run without prompting. Commands that request network access or workspace writes require approval.

## Downloaded skills and packs

The owner commands `synth-code skill download` and `synth-code plugins download` fetch from
`raw.githubusercontent.com/synth-laboratories/synth-code` over HTTPS. The request contains the
public release commit and extension path. The SHA-256 stays local, where Synth Code compares it with
the downloaded bytes before installing them. Installed extensions can be read offline.

## Approved scripts

An approved `script_launch` may fetch its declared Python packages from PyPI. The script's network
setting and selected credential names are shown on the approval card. If the launch includes network
access, the script can make its own outbound requests using the credentials approved for that launch.

## MCP servers

Synth Code contacts an MCP server only after you add it with `synth-code mcp add` and turn it on for a workspace. It sends the tool calls the agent makes and your sign-in token for that server. See [MCP servers](MCP.md).

| Host | Used for |
| --- | --- |
| `mcp.linear.app` | Linear MCP server: sign-in and tool calls, after `synth-code mcp add linear` |

## Local sign-in callback

Synth OAuth sign-in opens a local callback on `127.0.0.1` on a random port. If no browser can open, Synth Code prints the sign-in URL, and `/login synth device` uses a device code instead.
