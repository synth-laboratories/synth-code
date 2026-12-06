# Changelog

## 0.0.2 (2026-12-05)

- Live terminal status, job follow and notices, a task checklist, and a job tray.
- Glyph views and skills, with optional bundled Harbor and Hillclimb views.
- Rex panel integration on macOS, including source navigation from the transcript.
- Known macOS Rex limitation (builds 2275, 2304 and 2308). Command-click on a tool link opens the macOS URL handler. Use an in-pane click, or select the tool with Ctrl+N and press Enter, `f` or `F`.
- Hosted artifacts are planned for 0.0.3 and Index for 0.0.4.

### Fixes

- `synth-code approvals` with no runtime running now prints a typed `runtime_not_running` error and exits 2. In 0.0.1 it printed a Python traceback (SYN-6362).
- Creating a file that already exists is refused with a typed `target_already_exists` error, and failed changes report their real cause (SYN-6407).
- `synth-code skills` on a missing or invalid directory exits 2 with `skills_dir_not_found` or `skills_dir_invalid`. It used to report `internal_error` (SYN-6408).
- The Rex interaction source is included in the public install (SYN-6409).
- When the Rex listener cannot find its block, it now keeps Rex's own error and reports `rex_unavailable` or `block_unavailable` (SYN-6410).
- The `synth-code job` commands (`stop`, `status`, `follow`, `modal-attach`) are in the public install, so Rex views can be stopped and read. `job record` and `job snapshot` are not included.
- `rex listen` stops promptly on Ctrl+C or SIGTERM and always clears its binding.
- Pack source feeds exit cleanly on SIGTERM or SIGINT.
- The viewer shows runtime errors as they are. It used to relabel them `viewer_file_unreadable`.

## 0.0.1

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

- 0.0.3: hosted artifacts — publishing, sharing and unsharing.
- 0.0.4: Index.
