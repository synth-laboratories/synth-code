# Changelog

## 0.0.1 (unreleased)

### Included

- One agent, Inkling, working in your workspace in the terminal.
- Synth sign-in in the base install: `synth-code login --device --with-inkling --ceiling-micros N` (or `/login synth` inside the app). It is the only sign-in. The `synth` extra is kept as an empty alias for this release.
- Workspace tools: `read_file`, `count_bytes`, `create_file` and `replace_file`. No shell.
- Every file change held for your approval; approved changes are journaled, and reattaching shows the committed history without resending the turn.
- A turn runs as a series of steps: Inkling reads, proposes changes and continues after each of your decisions, up to 32 steps per turn. Cancelling between steps sends nothing further and denies any change still waiting.
- Approvals: each proposed change shows as a card with a diff preview. Press `a` to approve, `d` to deny, `v` to view the full diff, or use `/approve`, `/deny` and `/approvals`. Outside the app, `synth-code approvals [--json]` lists pending changes and recent decisions. If the change differs from what you were shown, approval is refused and the new card is shown.
- A message sent while a turn is running is not mixed into that turn: it is refused as steering (`active_turn_not_steerable`) and runs as the next turn.
- Runs made with an earlier, retired agent stay readable; continuing one is refused with `provider_retired`.
- A usage receipt per turn: model, Synth receipt id per step, and accounting fields as reported or unreported. Spend stops at the sign-in's ceiling.
- Saving a v0.01 run as a read-only HTML transcript (`synth-code convert-v0.01-history`).
- Wheels for macOS 15 or later on Apple Silicon and for Linux x86_64 with glibc 2.39 or later.
- No telemetry and no crash reporting. See [Data and network](docs/NETWORK.md) and [Security](SECURITY.md).

### Coming later

Multi-agent work is not in 0.0.1. Hosted artifacts and Index are also not in 0.0.1; their commands are refused with `edition_unavailable`.

- 0.0.2: hosted artifacts — publishing, sharing and unsharing.
- 0.0.4: Index.
