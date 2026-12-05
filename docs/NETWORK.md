# Data and network

Synth Code has no telemetry and no crash reporting. This page lists every host it contacts and what it sends.

## Synth hosts

Synth Code does not contact Synth hosts at startup. It contacts them only when you sign in, when you check your account, or when you run a turn.

| Host | Used for |
| --- | --- |
| `api.usesynth.ai` | Synth account: sign-in, account status, balance |
| `mcp.usesynth.ai` | Synth OAuth sign-in |
| `shoal.usesynth.ai` | Inkling model inference |

All three use HTTPS.

## Calls on each turn

Before each turn, Synth Code checks your account and lease:

- `https://api.usesynth.ai/v1/hillclimb/auth/whoami`
- `https://api.usesynth.ai/v1/billing/balance`
- `https://shoal.usesynth.ai/v1/session-budget`
- `https://shoal.usesynth.ai/v1/models`

The turn itself goes to `https://shoal.usesynth.ai/v1/responses`.

## What turns send

Each turn sends the model name, the conversation text, the definitions of the four workspace tools (`read_file`, `count_bytes`, `create_file`, `replace_file`), and the results of the tool calls the model made in this turn. A tool result can hold the contents of a workspace file the model read. A proposed `create_file` or `replace_file` change is held until you approve it; denied changes are reported to the model as denied and nothing is written.

## Local sign-in callback

Synth OAuth sign-in opens a local callback on `127.0.0.1` on a random port. If no browser can open, Synth Code prints the sign-in URL, and `/login synth device` uses a device code instead.
