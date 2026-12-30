# Local Roam JSON import

`synth_code.notebook_roam` provides a previewed local graph import, with
immutable project history and an owner-private receipt for recovery. All
operations use a selected absolute JSON path. The owner state must be outside the research project
in a directory owned by the current user with mode 0700.

```python
from pathlib import Path
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_roam import handle

project = NotebookProject.open(Path("/absolute/selected/project"))
owner = Path("/absolute/private/owner")
preview = handle(project, owner, "preview", {"path": "/absolute/selected/roam.json"})
if preview["can_import"]:
    receipt = handle(project, owner, "import", {"preview_id": preview["preview_id"]})
    # Optional recovery or reversal uses the same identifier.
    handle(project, owner, "undo", {"preview_id": preview["preview_id"]})
else:
    handle(project, owner, "cancel", {"preview_id": preview["preview_id"]})
```

The UI should display each page status, new and unchanged block counts, conflict
counts, duplicate UID counts and warnings before invoking import. A preview
stores the source digest and project revision outside the project. Import
refuses if either changes. An archive containing conflicts or duplicate UIDs
requires correction before import. Re-importing identical graph content adds
zero blocks. Undo is permitted at the imported revision. Later edits require
a new explicit recovery flow. Pending import and undo receipts recover using
the original draft identity.

## Format

Accept a JSON array of page objects with `uid`, `title`, `children`.
Each block has a `uid`, `string`, optional `children`, `open` and
supported Roam creation metadata. Page IDs are prefixed with
`roam-page-` and block IDs with `roam-block-`. Original block UIDs,
creation time, author and edit time are available in block metadata when
present. Supported block references and embed syntax are translated into
native local IDs and the original source is preserved in metadata. Unsupported
macros and media are retained as inert text and reported. Unknown fields are
reported. No content is fetched.

Limits are 8 MiB of input JSON, 4096 pages, 20,000 blocks, depth 64,
64 Ki characters per block, and the underlying portable project limits.
UIDs are ASCII letters, digits, underscores and hyphens up to 100 characters.
The preview reports up to 200 warning details and retains the total count.

A generated fixture of 60 pages and 3,000 blocks was exercised on the local Mac.
A representative source test run measured 0.038 seconds for preview, 0.163
seconds for import, and 0.033 seconds for building the search index and finding
60 matching blocks. These measurements cover the local Python implementation
and do not establish installed UI latency.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=python python3 -B -m pytest -q -s tests/test_notebook_roam.py
```

## Passive import preview and local revision history

`notebook_roam.handle(project, owner, action, params)` also exposes passive JSON/EDN dry-run previews and local snapshot history via `synth_code.notebook_history`:

| Action | Parameters | Result |
| --- | --- | --- |
| `import_preview` | `payload` or `path`, optional `format`, `max_pages` (<= 4096), `max_blocks` (<= 20000) | Passively parses a bounded Roam JSON or EDN export (up to 4 MiB) without mutating the project, reporting page/block counts, title/UID collisions (up to 200), and reference statistics. |
| `history_list` | optional `limit` (1–200, default 50), `page_id` | Chronologically lists retained local project snapshots (`O_NOFOLLOW`, read-only). `made_at` and `change` come from the record of each save, and are null when it is not there. |
| `history_diff` | `page_id`, `from_revision`, `to_revision` | Computes a read-only block-level diff for one page between two retained 64-hex revision digests. |
| `history_restore_preview` | `page_id`, `target_revision`, `expected_current_revision` | Previews restoring a page from a retained snapshot without mutating the project; refuses stale current revisions. |
| `history_restore` | the preview's `page_id`, `target_revision`, `expected_current_revision` and `approval_digest` | Saves the page as it was, as one more revision. The owner's app only. Refuses `concurrent_edit`, `preview_missing`, `page_deleted`, `lines_on_another_page`, `lines_from_another_page` and `the_day_has_another_page`. A grant loses each line whose restored words it does not reach now. |

## Small tools written by an agent

A widget is a block with one to six panels and a Lua script, stored as `synth.notebook-widget.v1`. A panel is `bars`,
`metrics` or `table` over a source a research view can read, with a `label` column, a `value` column and optional `where`,
`sort` and `limit`. The script uses the block API: `synth.block(id):on(event, fn)`, `:call(method, args)`, `.rows()`, `.selected()` and
`synth.keybind(keys, fn, {description = "Reset"})` with Alt and one letter or digit (`alt+r`), for this widget's panels only. It has no files, network, processes or other blocks, and it stops when its step limit is reached.

| Action | Parameters | Result |
| --- | --- | --- |
| `widgets/list` | empty object | Every widget with its page, `widget_revision`, `code_revision` and state. One whose saved run cannot be read has no state and an `error`. |
| `widgets/get` | `widget_id` | The definition, its `widget_revision` and `code_revision`, its state, panels, keys (`{keys, title}`), errors and the `limits` of its script. |
| `widgets/preview` | `widget` | A widget nobody saved yet: its panels with rows, its sources, its `limits`, and the keys its script names (`keys_unread` counts every other mention of `keybind`). Nothing runs or is kept. |
| `widgets/create` | `page_id`, `widget`, `project_revision` | The new widget, stopped. |
| `widgets/update` | `widget_id`, `widget`, `expected_revision` | The changed widget. Changed code stops. |
| `widgets/refresh` | `widget_id`, `expected_revision` | The widget over the current bytes of its sources. |
| `widgets/versions`, `widgets/restore` | `widget_id`; and `restore_from`, `project_revision` | The kept versions; one of them put back, stopped. |
| `widgets/run` | `widget_id`, `code_revision` | Runs the script the person saw. Another revision is refused. |
| `widgets/stop` | `widget_id` | Ends the run and drops its state. |
| `widgets/call` | `widget_id`, `panel`, `call` (`synth.block-call.v1`) | A person's own action on a panel. |
| `widgets/press` | `widget_id`, `keys` | A key the script has bound. |
| `widgets/send` | `widget_id`, `panel` | The message a script drafted, for the composer, under a line that names the tool and says it was run. It sends nothing. |

`state` is `stopped`, `running`, `failed` or `no_interpreter`. An error has its code and the line of the script.
`limits` has `steps`, `seconds` and `memory_bytes`. An outline block has `holds`: `view`, `widget` or null.

The page **Agent tools** shows a script whole before its first run and after every change, compared with the last code the
person ran. The Mac app passes on every method above but `create` and `update`, each with exactly its fields, and it repeats
only `list` and `versions` when its worker ends early.

A connected coding run reads a widget with `notebook_widget_read`, which runs nothing, and proposes one with
`notebook_widget_propose`. The person compares each changed line of the script in review. Accepting a widget does not run it.

