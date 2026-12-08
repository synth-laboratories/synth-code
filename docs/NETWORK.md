# Data and network

Synth Code has no telemetry and no crash reporting. This page lists every host it contacts and what it sends.

## Synth hosts

Synth Code does not contact Synth hosts at startup. It contacts them only when you sign in, when you check your account, or when you run a turn on a role configured for Synth's Inkling model.

| Host | Used for |
| --- | --- |
| `api.usesynth.ai` | Synth account: sign-in, account status, balance |
| `mcp.usesynth.ai` | Synth OAuth sign-in |
| `shoal.usesynth.ai` | Inkling model inference |

All three use HTTPS.

## ChatGPT / Codex subscription host

Synth Code supports ChatGPT / Codex subscriptions alongside Synth subscriptions as a first-class provider. It does not contact `chatgpt.com` at startup; it contacts it only when you check your Codex subscription status or run a turn on a role configured for the Codex subscription, using the local OAuth session written by `codex login` (never an API key).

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

Each turn sends the model name, the conversation text, the definitions of the four workspace tools (`read_file`, `count_bytes`, `create_file`, `replace_file`), and the results of the tool calls the model made in this turn. A tool result can hold the contents of a workspace file the model read. A proposed `create_file` or `replace_file` change is held until you approve it; denied changes are reported to the model as denied and nothing is written.

## MCP servers

Synth Code contacts an MCP server only after you add it with `synth-code mcp add` and turn it on for a workspace. It sends the tool calls the agent makes and your sign-in token for that server. See [MCP servers](MCP.md).

| Host | Used for |
| --- | --- |
| `mcp.linear.app` | Linear MCP server: sign-in and tool calls, after `synth-code mcp add linear` |

## Local sign-in callback

Synth OAuth sign-in opens a local callback on `127.0.0.1` on a random port. If no browser can open, Synth Code prints the sign-in URL, and `/login synth device` uses a device code instead.
