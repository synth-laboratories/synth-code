# Offline experiment actions

The local experiment service is `notebook_experiment.handle(project, owner, action, params)`.
The caller authorizes the owner's actions. The owner directory must already
exist with mode 0700 outside the project. No provider is contacted.

## Compare and decide

Copy the self-authored fixtures in `tests/fixtures/notebook_experiment/` to a
local notebook project. The examples contain constructed scores for testing.
A saved Craftax result uses the versioned `synth.craftax-comparison.v1` JSON
format shown in `matched.json`. The reader preserves source bytes, protocol,
policy and evaluator identifiers, budget, run/trial, evaluation slice, elapsed
time and cost when supplied. The score denominator includes failed or missing
observations. Mean paired improvement and standard error are available when
the seed sets and evaluation protocol match with complete observations.
One matched observation has no standard error. If every observed change
is identical across two or more pairs, the mean and zero sample standard
error remain visible. The notebook and transcript both omit the paired t
interval in that case. The sample cannot establish certainty in new worlds.

### Declaring the evaluation worlds

For a planned comparison, use `synth.craftax-comparison.v2`. It retains all
version 1 fields and requires a top-level `expected_seeds` array. For example,
the existing `matched.json` fixture uses worlds 1 and 2. Set its `schema` to
`synth.craftax-comparison.v2` and add `"expected_seeds": [1, 2]`. Keep one
score per world per condition after applying the study's draw aggregation.

The list must contain unique integers within the comparison's trial count
limit. An empty list, an undeclared world or a duplicate field is invalid.
Omitted observations count as missing even if both conditions omitted the
same world. An empty condition is allowed. Partial results retain the planned
denominator, expose the missing rows and have no paired estimate. A keep
decision needs a complete sample and a positive change.

Record the world list independently before running the experiment. The
reader checks coverage against the supplied declaration. A saved comparison
alone cannot establish when that declaration was made or who chose the
worlds. Check it against the original plan as well. Version 1 files without
a declaration retain the observed union of the two seed sets.

### Review and selection

The existing `tests/fixtures/glyph-craftax-visual/r1-outcome.json` is a retained
real Craftax outcome summary. Copy it into the project to open it using the
same `compare` action. Reported held-out results, confidence interval, selected
development score, cursor and native receipt digests are available. Individual
matched observations are absent in this fixture. The result is labeled
`reported_summary` and cannot authorize a verified paired-improvement decision.

- `compare` takes `source_path`. The inspector remembers a selected
  world and seed in the private profile. A decision can include the returned
  `source_digest` and string `pair` (the displayed seed key). This binds the
  selected row and both arms to approval. A focused agent quote carries only
  that pair plus the full comparison statistics.
- `decision_preview` takes `source_path`, `block_id`, `author`, `decision`
  (keep/reject/inconclusive) and `rationale`. It returns `approval_digest`.
- When the owner confirms, `decide` uses the same parameters and digest.
  The selected source snapshot and decision enter the private evidence ledger.
- `comparison_status` takes the evidence `revision` and returns the original
  comparison and current dependency status, even after the source is gone.

## Execute and review a cell

`cell_preview` takes `action_id` (a fresh ID), `code_path` ("analysis.py"),
`inputs` (["matched.json"]), `parameters_path` ("parameters.json"), and
optional `timeout_seconds` (up to 3600) and `output_bytes_max` (65536). Without
`timeout_seconds` the limit is 10 s on the bundled interpreter and 120 s in a
selected environment, whose first scientific import has taken 40 s. It
returns a digest of the selected interpreter and its packages, revision, exact
code, input digests, parameter values and execution bounds. The fixture code
explicitly reads the parameters file. A changed input or package invalidates
approval.

`cell_run` uses these parameters and the reviewed `approval_digest`. The
existing confined macOS worker runs the reviewed snapshot and journals its
output. Use `cell_status` or `cell_cancel` with `action_id` to inspect or
cancel a journaled operation. A distinct action ID identifies a fresh run.
A successful output stays addressable by ID when a later run fails.
The worker merges stderr into stdout. The report includes combined output
and its digest. An unavailable worker refuses execution. No packages install.
A cell runs as one process: threads work, starting another process is refused.

A report also carries:

| Field | Meaning |
| --- | --- |
| `seed` | `state` is `declared` or `not_declared`. `values` copies `seed`, `*_seed`, `seeds` and `*_seeds` from the reviewed parameters. A seed set only in the code is not declared. |
| `elapsed_seconds` | `null` when no time was recorded. The page shows "Not recorded", never 0. |
| `failure` | `null`, or `code` and `package`. `missing_package` names the import that was not found; `stopped_while_importing` means the time limit ended the cell inside an import. The full traceback stays in `stdout`. |

For linked numeric views, a successful cell prints a single JSON object
with a `rows` array. Each row has a unique string `id` and finite numeric
`x` and `y`. Other output remains readable. The report flags stale results
when a reviewed file digest changes. A separate project_changed flag records
a change to the surrounding notebook. An extra note does not invalidate an
unchanged cell. A new run always requires review against the current project.

## Choose the Python environment

By default a cell runs on the bundled interpreter with the standard library
only. `tools/configure` with `tool: "python_env"`, `mode: "set"` and `path`
selects a virtualenv or an interpreter directory for every cell of this owner.
`mode: "clear"` returns to the bundled interpreter. There is no `detect`.

The path must be absolute and hold `bin/python3` and `lib/python3.N` with
Python 3.11 or newer. It must be owned by the user or root, not writable by
others, and separate from the project and the owner directory. Only a
virtualenv may link its interpreter outside itself. A base interpreter whose
prefix is as broad as `/usr`, or that contains the home directory, is refused.
Selecting an environment and opening a project read metadata and run nothing.

A cell can read this environment's `site-packages`, its base interpreter and
its own reviewed inputs. `.pth` files do not run, so editable installs and
`include-system-site-packages` have no effect. User site-packages are ignored.
A Homebrew interpreter runs, but its `ssl`, `sqlite3` and `lzma` modules load
libraries from outside its prefix and cannot be imported.

`tools/prepare` with `tool: "python_env"` and `timeout_seconds` prepares the
selected environment once, apart from any cell. It compiles the standard
library and packages, loads each native library so macOS checks it, and builds
the matplotlib font list. Package modules are not run, except matplotlib's font
manager. It runs in the cell sandbox and writes only to the owner's directory.
The stored preparation belongs to one environment `digest`; a later package
change leaves it unused and `preparation` in `cell_preview` reads
`packages_changed`. Preparing is optional: `not_prepared` cells run too.

`cell_preview` runs the interpreter once for its version and returns the
identity under `request.environment`:

| Field | Meaning |
| --- | --- |
| `python`, `executable` | Version and resolved interpreter path. |
| `digest` | Interpreter, version, prefix, packages, and the path, size and modification time of every package file. |
| `distributions_digest` | Name, version and `RECORD` digest of every installed distribution. |
| `distributions` | `name==version`, sorted. |
| `unidentified` | Metadata directories that name no distribution. |

`digest` is part of the approval. A package installed, edited or removed after
the preview is refused as stale before the cell runs. A change while the cell
runs ends it as `environment_changed` with no output files. An edit that keeps
both the size and the modification time of a file is not noticed.
The bundled interpreter has only `python` and `executable`, and its approval
digests are the same as before environments could be selected.

## Write and keep files

A cell sees six variables and inherits none:

| Variable | Value |
| --- | --- |
| `SYNTH_OUTPUT_DIR` | Private directory for results. |
| `TMPDIR`, `HOME`, `MPLCONFIGDIR` | Private scratch, discarded with the run. |
| `MPLBACKEND` | `Agg` |
| `PYTHONTZPATH` | Empty. Time zones come from the `tzdata` package. |

Nothing else is writable. Limits are 256 entries and 256 MiB of output, eight
levels of folders, and 20,000 entries and 1 GiB of scratch. `cell_preview`
returns the output limits as `output_files`.

After a cell succeeds, its regular files are kept in the owner directory by
digest. The report lists `output_files` (`name`, `size`, `sha256`) and
`refused_outputs` (`name`, `reason`): `symlink`, `hard_link`, `not_regular`,
`unreadable`, `unsafe_name` or `too_deep`.

| Status | Meaning | Files |
| --- | --- | --- |
| `succeeded` | Exit status 0. | Listed. |
| `output_files_limit` | A file limit was passed. `diagnostics` names it. | None |
| `output_files_failed` | Files could not be measured or stored. `diagnostics` names the cause. | None |
| `environment_changed` | Packages changed during the run. | None |
| `failed`, `cancelled`, `timed_out`, `output_limit` | As before. | None |

- `output_read` takes `action_id` and `output_name`, and returns the file as
  base64 `data`, up to 8 MiB.
- `output_preview` also takes `block_id`, `author`, `caption` and
  `project_path` (a new file name in the project folder with the same
  extension). It returns `approval_digest` and the reviewed `keep` record.
- `output_pin` takes the same parameters and digest. It copies the file into
  the project and pins it as evidence with its run ID, execution digest,
  Python version, environment digest and inputs.

An existing project file is never overwritten. A changed cell input needs a
fresh run first. If the
copy succeeds and the pin does not, the error is `kept_file_copied_not_pinned`
and the copy stays.

### Files too large to copy into evidence

The evidence ledger is one file of at most 16 MiB and copies a source of up to
2 MiB. A larger source, or one that no longer fits, is recorded by path, size
and SHA-256 digest: its `reference_bytes` is the size and its status is
`unpinned`. No copy is kept, so it cannot be reopened after the file changes.
A review or withdrawal of a copied file that no longer fits is recorded the same
way and reads the copy of the earlier revision. New evidence leaves room to
withdraw everything recorded, so a full ledger still accepts a withdrawal.
A changed file reads `stale` and a deleted one `missing`, as for a pinned
file. Inputs are recorded by digest at any size. A package reports the absent
file under `omissions`. `output_preview` returns `copied: false` beforehand.
A version of the app without this record refuses a ledger that contains one;
a ledger without one is unchanged.

## Select and preserve a figure

`plot_select` takes `action_id`, `row_ids`, and optional `x_min` and
`x_max`. It returns selected point IDs and coordinates, filter, exact output
digest and run request. A selection launches no cell or agent. A caller can
use the response as explicitly reviewed context.

`figure_preview` also takes `block_id`, `author`, `caption` and
`figure_path` (a new project-root PDF filename, e.g. "figure.pdf"). Following
review, `figure_pin` uses the same parameters and approval digest.
The action stores a vector PDF suitable for TeX and pins it in the evidence
ledger with original run, selection, caption and input digests. A later run
or change to raw inputs cannot overwrite the figure. The old PDF is available
from the evidence store.

The desktop remembers the run, filter, selected rows and source choices per
project. Restoring reads the journal without launching a kernel. The X slider,
brush, keyboard and checkboxes update the same local two-coordinate view.
`plot_question_preview` adds a question to the selection parameters. After
review, `plot_question` takes the same parameters and digest. One transaction
creates an open question on the local daily page with only a cell reference,
output digest, bounds and row IDs. Opening a linked selection looks up the
local result and verifies its digest. Access to that result is separate from
sharing a reviewed figure. General interactive kernels remain out of scope.

## Parameter widgets, static DAG, `.ipynb` bridge, and multi-run comparison

`notebook_experiment.handle(project, owner, action, params)` also provides typed parameter controls, static AST dependency inspection, passive `.ipynb` exchange, and multi-run comparison:

| Action | Parameters | Behavior |
| --- | --- | --- |
| `cell_history` | empty object | Lists up to 100 journaled `action_ids` for this project. |
| `parameters_preview` | `parameters_path`, optional `overrides`, `expected_sha256`, `widget_specs` | Parses typed widgets (`slider`, `seed`, `enum`, `bool`, `number`, `text`), validates overrides, and returns a SHA-256 diff preview. |
| `parameters_apply` | `parameters_path`, `overrides`, `expected_sha256`, optional `widget_specs` | Atomically applies reviewed parameter edits after re-verifying the disk digest. |
| `dag_inspect` | cell list / project spec | Builds a passive Python AST symbol dependency DAG (up to 128 cells) without executing code; refuses cycles (`cell_dependency_cycle`). |
| `dag_run_stale`, `dag_run_preview` | DAG target / changed inputs | Computes transitive stale-cell closure and prepares an approval-bound execution preview for stale cells only. A result from another Python environment is stale. |
| `reactive_plan` | optional `parameter_names` (or `changed_parameters`), `changed_cell_ids` (or `changed_cells`), `parameters_path`, `previous_plan_digest` | Computes static AST downstream affected cells and clean cells with zero execution; refuses cycles (`reactive_cycle_refused`) and flags drift (`plan_stale`). `stale_reason` is `parameter_changed`, `upstream_cell_changed`, `environment_changed` or `never_run`. |
| `reactive_run_preview` | `reactive_plan` params plus optional `action_ids`, `timeout_seconds` (1–3600), `output_bytes_max` (1 KiB–256 KiB) | Builds a revision-fenced, approval-digested topological re-run preview for affected downstream cells (fails closed with `reactive_plan_stale` on drift; never auto-executes). |
| `ipynb_import_preview`, `ipynb_import_apply` | `source_path` / preview approval | Passively inspects and imports `.ipynb` (nbformat 4.5, up to 8 MiB / 512 cells) with zero code execution, retaining only `text/plain`, `text/markdown`, `application/json`, `image/png`, and `image/jpeg` outputs. A note cell over 65,536 characters continues in the next blocks, and `ipynb_export` joins untouched parts again. |
| `ipynb_export` | page/cell selection and destination | Exports a privacy-checked nbformat 4.5 `.ipynb` file after scrubbing/refusing local machine paths. Run receipts carry the Python version, environment digests and output file digests. |
| `compare_runs` | `action_ids` (2–16 journal runs, the first is the baseline), `source_path`, or `source_paths` (2–15 saved comparisons with one baseline), optional `candidate_action_id`, `only_regressions`, `only_improvements`, `only_ties`, `min_abs_delta`, `selected_trial_ids` | Builds a multi-run parameter diff, seed-mismatch check, per-trial delta matrix (up to 2,048 trials), summary statistics, and filterable comparison digest. |
| `compare_pin_preview`, `compare_pin` | `compare_runs` params plus `block_id`, `author`, `decision` (`keep`/`reject`/`inconclusive`), `rationale`, optional `artifact_path`, and `approval_digest` (for `compare_pin`) | Two-phase immutable evidence pinning writing a project-root `synth.multi-run-comparison.v1` JSON artifact (refusing machine paths or overwrites) and promoting a digest-bound pin to the evidence ledger. |

### Results side by side

`compare_runs` returns `results`, one for each run or file after the baseline, and
`disagreements`, the rows where comparable results go different ways. A result
has the mean paired change, its standard error, the two-sided 95% Student-t
interval, the number of pairs and its split. Otherwise it has a `refusal` with
`code` and `detail`, and no number: `baseline_not_finished`, `not_finished`,
`unmatched_sides`, `no_scores`, `other_metric`, `other_split`, `other_data`,
`other_worlds`, `other_seed`, `other_baseline` or `missing_scores`.

A cell may print `metric` and `slice` beside `rows`. Without a `metric`, its
Python files are its metric, so results of other code are refused. Without a
`slice`, the parameter `slice` or `split` is read; else the split is not
declared. Inputs that are neither Python nor the parameter file are its data.

`compare_pin` refuses with `comparison_not_current` when code or data of any run
changed. The parameter file may have changed: each run keeps its own values.
The pin records code, data and saved files as inputs and goes stale with them.
