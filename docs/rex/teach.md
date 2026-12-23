# Teach a workflow

Start a lesson, do the work once, and save it. A lesson records Synth Code panel and layout actions only.

```sh
synth-code rex teach start --session SESSION --block BLOCK
synth-code rex teach show --session SESSION --block BLOCK
synth-code rex teach stop --session SESSION --block BLOCK
```

`rex teach save NAME` saves the lesson as a workflow of this folder and ends it. `rex teach stop` throws it away.

In the terminal, `/save-workflow --demonstrated --name desk` does the same save.

Panel names, layout names and question IDs become parameters. A value that looks like a credential or a command is
not written, and the lesson cannot be saved until it is taught again without it. Other actions are left out and listed
under `left_out`.

| State | Meaning |
| --- | --- |
| `teaching_on` | Hooks do not run and a replay is refused |
| `lesson_has_a_gap` | A step was not recorded |
| `workflow_changed` | The active revision is not the one named |
| `rex_method_missing` | This Rex server lacks a method that a step needs |
| `arrangement_applied` | Undo the applied layout or replay first |

## Replay

The preview lists every step with its arguments and the methods this Rex server lacks. A replay names the revision that
was previewed.

```sh
synth-code rex teach list --session SESSION --block BLOCK
```

- `rex teach preview NAME --args '{"layout": "review"}'` changes nothing.
- `rex teach replay NAME REVISION` runs the steps in order and stops at the first that fails.
- `rex teach undo` closes the panels the replay opened and puts the others back. A pin that a replay set on a panel
  that was already open stays.
- `rex teach revert NAME REVISION` makes an earlier revision active. Every revision is kept.

## A Harbor run

Two finished Harbor jobs of the project become one comparison. The panels show it, so a lesson on one run can be replayed
on the next.

`synth-code side-angel compare-harbor --input '{"baseline": "jobs/base", "candidate": "jobs/new", "share": true}'`

It writes `comparison.json` in the candidate's folder. `protected` names the tasks that may not get worse; without it,
every task counts.

| Refusal | Meaning |
| --- | --- |
| `harbor_job_unfinished` | A job still runs |
| `harbor_trials_missing` | A trial has no result |
| `harbor_repeated_attempts` | A task ran more than once |
| `harbor_agents_differ` | The trials of a job used different agent settings |
| `harbor_trial_of_another_job` | A trial names another job |
| `comparison_exists` | The folder has another comparison |

A task whose Harbor checksum changed gives no verdict.
