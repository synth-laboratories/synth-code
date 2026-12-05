# Install and start Synth Code v0.01

The registry version is **0.0.1**. Check [official releases](https://github.com/synth-laboratories/synth-code/releases)
for availability, qualified artifacts and exact checksums. Do not install a
similarly named unverified package. The wheel targets macOS ARM64 on macOS 15
and 26; Intel macOS, Linux and Windows distributions are unsupported.
Python 3.12.16+ (or another security-patched Python) and uv 0.13.4+ are needed; installing a wheel requires no Rust compiler.

Stable registry commands, once the selected release is published:

```sh
uv tool install --no-build 'synth-code==0.0.1'
uvx --no-build --from 'synth-code==0.0.1' synth-code --version
```

For a downloaded, verified release wheel:

```sh
uv tool install --from /absolute/path/to/synth_code-0.0.1-py3-none-macosx_11_0_arm64.whl synth-code
synth-code --version
synth-code --workspace /absolute/path/to/project --env-file /absolute/path/to/provider.env
```

The provider file contains your separate `REFLECTION_API_KEY`. It is read by the
Rust daemon and is not written into the journal or passed to command children.
The default model is Beam 1.0 through Reflection's first-party API. Its account
must have actual access; Synth login does not provide that access or credits.

Optional Synth identity uses the existing Clerk-backed account journey:

```sh
synth-code login
synth-code auth status --json
synth-code account limits --json
synth-code logout
```

The browser can sign in to an existing Synth account or open its signup route.
Account creation/terms and consent remain explicit user actions. The requested
CLI grant is read-only: account limits, organization membership and a refreshable
session (see SECURITY.md). `login --no-browser`
prints the sign-in URL for a browser on the same machine and waits for its loopback
callback; `login --device` signs in with a code from another device. Model
credentials remain separate.

Submit a task, inspect the edit diff/command, and choose Allow or Deny. Tab and
Shift+Tab navigate. Alt+Enter inserts a newline. Ctrl+C interrupts active work or
clears idle input; it never exits. Ctrl+D with empty input or Ctrl+Q detaches. The
daemon continues after detach. `/resume` opens a searchable session picker;
`synth-code --list-sessions` and `--resume UUID` also reattach.

On wide terminals, the last operation's diff or output appears beside the
conversation. Ctrl+B toggles that pane. Inline tool cards retain diffs and output
at narrow widths; click a card or press Ctrl+O to expand it. `/output UUID` reads
completed command output.
The composer stays at the bottom; `--no-color` disables colors.

`/host` shows the actual workspace, host platform, home directory and available
command tools. `/containers craftax` searches the existing Docker context by
container name, image or image tags, including Created/stopped states. The
observed Docker context is pinned for the snapshot. Listing
never starts, execs into, pulls, or stops a container. The model has equivalent
`host_info` and `list_containers` tools. Host commands can work with explicitly
requested projects and containers outside the built-in file-tool workspace;
they use a standard command PATH and the host's allowlisted HOME value for ordinary
CLI context/configuration. Provider/account environment secrets remain stripped.
Shared container ownership must be checked before lifecycle changes.

The activity line shows Thinking, Responding, approval waiting, or the running
command with its elapsed time and timeout. “Last event” age measures the last
durable runtime transition; it is not a heartbeat or a model progress estimate.
Command output is buffered until completion. Each finished turn retains one
wall-clock elapsed-time/local-clock summary in history (including approval wait).
Clock reversals report timing unavailable. Interrupted recovery without an
observed finish reports duration unavailable. The footer sums provider-reported
session tokens; a ≥ marker means usage is partial.

Each agent response has a small `⧉` button beneath it. Click to copy its Markdown,
including code and offscreen text, to the local macOS clipboard; `Copied` confirms
success. With the transcript focused, Ctrl+Y copies the response under the cursor.
Copying is read-only and preserves composer/approval focus and task state.

Slash-command matches appear while typing; Tab completes or cycles matches. `/help` lists commands; `/exit` and `/quit`
detach just like Ctrl+Q, preserving the daemon and any pending work. `/stop`
interrupts the active task. `/status` shows the session, workspace, provider and
daemon. `/details` toggles the operation pane. `/clear` clears only the visible
conversation and is unavailable while an approval is pending; durable history
is preserved.

`/effort`, `/provider` and `/model` open selectors; arguments apply directly,
for example `/effort high`, `/provider reflection` and `/model beam`.
v0.01 supports Reflection with Beam 1.0 and effort levels `low`, `medium`,
`high`, `xhigh` and `max`. Selections are journaled per session, survive reconnects
and restarts. During a turn, `/settings-apply compaction` (the default) queues
model/effort changes durably until the next successful automatic or `/compact`
compaction, including across turn completion and daemon/client restart.
`/settings-apply turn-end` holds changes in the current client until the turn
ends; detaching that client before completion loses this frontend-held queue.
Pending approvals and unknown effects must settle before immediate settings
changes. Concurrent stale changes are refused.

The application preference persists per user in
`$XDG_CONFIG_HOME/synth-code/preferences.json` (default
`~/.config/synth-code/preferences.json`). Queued and applied changes appear in
the transcript; failed compaction preserves the previous model context and queue.

`/permissions` opens the permissions selector. `/permissions manual` prompts for
file edits and commands (the default); `/permissions auto-edit` allows file edits
and prompts for commands; `/permissions yolo` allows both. Read/search access is
unchanged. The footer shows the selected mode. Modes are journaled per session,
survive reconnects/restarts, and apply to new operations, including direct edit
proposals. Active work, pending approvals and unknown effects must settle before
changing modes. Auto authorization retains workspace/file-version checks,
command limits and the rule against repeating unknown effects. Host commands
remain host execution, without an OS sandbox.

Older development binaries cannot read the new session-configuration events.
Before adopting this runtime, stop the previous daemon and retain an inactive
store backup; do not downgrade that store to an older development binary.

Default state is `$XDG_STATE_HOME/synth-code/v1` (otherwise
`~/.local/state/synth-code/v1`); the runtime socket is under
`~/.cache/synth-code/run`. `--store` and `--runtime-dir` select explicit private
locations. `--status` reads a live daemon and `--stop` shuts it down. Back up an
inactive store including its artifact directory; do not copy only the SQLite
file while its owner is running.

Before upgrading, finish or interrupt active work and stop the daemon. Install
only the selected stable wheel/version. An existing client refuses native-byte
mismatch instead of silently replacing a live owner. Reinstalling the same bytes
preserves the v1 store. Downgrade to older development builds is not supported;
future release migrations must explicitly qualify forward/rollback behavior.
Nightly packages will be opt-in prereleases, never an automatic stable update.

If a command/edit is unknown, inspect actual workspace state, retain the receipt,
then use `/resolve UUID observation` to record the reconciliation. No command is
repeated by that action. Context/storage-cap errors require a new session or an
explicit offline archival decision; `/compact` requests a context summary while
retaining earlier messages in the journal. Never delete an active journal.

Publication gate: exact registry install/upgrade/rollback and uvx commands must be
verified after immutable upload. A local-wheel install is not proof of a PyPI or
public installation-page launch. See [qualification](QUALIFICATION.md).
