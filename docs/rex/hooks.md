# Rex hooks

A hook runs one action when something happens in the session open in that Rex pane. It is off until you turn it on.

```sh
synth-code rex hooks
synth-code rex hooks add job_board job_status synth_code_panel_open --args '{"panel": "comparison"}'
synth-code rex hooks on job_board
synth-code rex hooks try job_board --session SESSION --block BLOCK
synth-code rex hooks runs job_board
synth-code rex hooks off job_board
synth-code rex hooks off
synth-code rex hooks remove job_board
```

`try` shows what a made-up event would do now, and why it would be skipped. It runs and records nothing. `off` with no
name turns every hook off. Under a hook that is on, `Cannot run` gives the reason that no open session follows it:

| Reason | Meaning |
| --- | --- |
| `no_open_session` | No Synth Code session is open in a Rex pane |
| `pane_server_unknown` | The pane is in a Rex server that `rex server run` started, so Rex names no server to it. Open the session with `--rex-server` |

| Event | When |
| --- | --- |
| `session_changed` | A turn or the run finished |
| `manager_reply` | A Manager reply was settled |
| `job_status` | A job settled or failed |
| `question_pending` | An approval or a question waits |
| `reconnected` | The model provider resumed |
| `permission_changed` | A standing approval was set or cleared |

The session does not record text selections, so no hook follows them.

## The file

`~/.synth-code/rex/hooks.toml`:

```toml hooks
schema = "synth-code.rex-hooks.v1"

[[hooks]]
name = "job_failed"
on = "job_status"
only = ["job.failed"]
action = "synth_code_panel_open"
args = { panel = "comparison", place = "right" }
max_runs = 3
window_seconds = 60
max_total = 100
coalesce_seconds = 2
timeout_seconds = 20
```

`workspace` (a full path) and `run` limit a hook to one folder or run. The action may be one of your own.

## Limits

- An action marked `person`, an action that saves, enables or disables a layout, and a project's action are refused.
- An edit to the hook, or to your action behind it, turns it off. `rex hooks` then shows `changed`.
- Events in a burst run it once. `max_runs` in `window_seconds` and `max_total` for each session stop it after that.
- What the session records while a hook runs starts no hook.
- An action that reaches `timeout_seconds` is stopped. Its outcome is `in_doubt` and it is not repeated.
- An event runs a hook at most once, also after a restart. Events from before you turned it on never run it.
- Rex safe mode, or another session in the pane, stops it.

```sh
synth-code rex hooks add closer job_status synth_code_panel_close  # refused: person_required
synth-code rex hooks add saver job_status synth_code_layout_save --args '{"name": "x"}'  # refused: action_not_for_hooks
```
