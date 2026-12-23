# Local theory workspace

The theory service implements passive declaration lookup, explicit proof checks
and correspondence review. It accepts the existing NotebookProject and a
private 0700 owner directory outside the project.

## Local configuration

A trusted owner configures an absolute Lean executable using
`SYNTH_NOTEBOOK_LEAN` or creates `lean-tool.json` in the owner directory with
the field `lean_path`. The service checks the installation's binary and
library digest during preview, dispatch and receipt completion. The initial
worker supports macOS sandbox-exec, core Lean, local Lean modules and one built
Lean project. The modules are compiled from fresh staged copies in dependency
order. Building or fetching a Lean project, custom syntax extensions, Lake
build hooks and a full Lean IDE remain outside this worker.

An elan `lean` launcher is resolved passively to the installed toolchain it
would run. elan itself never runs.

### Lean project

`tools/configure` with `tool: "lean_project"` and mode `set` or `clear` stores an
absolute path to a built Lake project such as one that depends on Mathlib. The
folder must belong to the user, must not be world-writable and must not overlap
the notebook project or owner directory. `tools/status` reports it as
`Not configured`, `Invalid path`, `Not built` or `Available`.

- Imports resolve against `.lake/build/lib/lean` and
  `.lake/packages/*/.lake/build/lib/lean`. The sandbox can read those folders
  and cannot write them. The older `build/lib` layout is not read.
- Lake, build hooks and the network are never used. A missing build is reported.
- The project's own modules are left out when a checked module has the same
  library name. A checked module cannot take the name of a package library.
- An installed elan toolchain that matches `lean-toolchain` is preferred over the
  configured Lean. `SYNTH_NOTEBOOK_LEAN` still overrides both.
- Compiled modules load only in the exact Lean build that wrote them. Preview
  compares the build recorded in the compiled files, and the release in
  `lean-toolchain`, with the selected Lean. A difference gives readiness
  `toolchain_mismatch`, and `check` is refused before Lean runs.

Preview and receipt record `lean_project`: the pin, `manifest_sha256`,
`imported_module_sha256` (contents of each directly imported compiled module) and
`compiled_stat_sha256`. That last value covers the path, size and modification
time of every compiled file. It is not a content digest. It is compared again
after the check, and a difference makes the result `unconfirmed`.

The interface is `notebook_theory.handle(project, owner, action, params)`. Each
result is JSON serializable and errors raise `TheoryError` or a typed input
or project error.

## Resolve, check and review

The `declarations` action with a project-relative `file` lists all identified
declarations, and passive `resolve` selects a qualified declaration.

```json
{"action":"resolve","params":{"file":"TwoType.lean","name":"TwoReport.two_type_advantage"}}
```

It returns a location, declaration kind, source statement, dependencies
and source digest. An ambiguous or absent declaration raises a typed error.
Renaming a source requires selecting the new location.

The passive `local_modules` action with `file` lists the project files that a
file imports, directly or not, in compilation order, and its `module_root`. The
module root is the nearest folder with a `lakefile.toml`, `lakefile.lean` or
`lean-toolchain`, else the project folder. When the path below it is not a valid
module name, as in `formal/two-report/`, the file's own folder is used.

Obtain an explicit preview using a saved claim block ID. Optional
`dependencies` lists selected local Lean files in compilation order. Without it,
local imports decide. Preview shows the exact list either way.
`expected_statement` binds a displayed statement. `timeout_seconds` is 30 unless
given, and at most 1800. `allowed_axioms` restricts the subset of propext,
Quot.sound and Classical.choice. `action_id` gives a new check a distinct
durable identity when intentionally checking the same selection again.

```json
{"action":"preview","params":{"file":"TwoType.lean","name":"TwoReport.two_type_advantage","block_id":"saved-claim-id","dependencies":[],"timeout_seconds":30,"action_id":"check-1"}}
```

Preview returns project revision, claim, statement, file digests, compiler
identity, readiness and an approval digest. After review, dispatch
`check` with the same parameters and the returned `approval_digest`.
A changed claim, file, dependency, tool or option invalidates approval.
Repeated delivery returns the existing receipt. A caller interrupted before
final receipt leaves the check in doubt. The inspector can cancel a running
check by its receipt identity. The `cancel` operation accepts `receipt_id`
and the original `preview` if dispatch is still confirming the installation.
A cancellation recorded first prevents a delayed check from starting. A
completed receipt keeps its original outcome. A new attempt requires a new
action ID and approval.

The checker compiles the sources. A separate program then reads the compiled
modules as data, sends every declaration in them through the kernel at Lean trust
level 0 and walks the target's dependencies for axioms. It does not import the
submitted modules, so their notation, names and messages cannot change its
report. Library modules are trusted as compiled and are not replayed.
`verified_statement_form` is `display` when the statement is printed with library
notation, or `kernel` when a submitted file declares notation or the target is
private. The sandbox denies network, external project file access and inherited
execution environment. A check has status `checked` only if the replay succeeds
and every axiom found is approved. Other statuses include `unavailable`, `refused`,
`failed`, `limited`, `unconfirmed`, `unapproved_axioms`, `cancelled` and `in_doubt`.
Diagnostics retain file and line locations and compiler version.

The status tells three outcomes apart:

| Outcome | Statuses |
| --- | --- |
| Proved | `checked` |
| Refused, with the reason | `refused`, `failed`, `unapproved_axioms`, `statement_differs` |
| Unknown | `unavailable`, `limited`, `unconfirmed`, `reference_failed`, `cancelled`, `in_doubt` |

`failed` needs an error that Lean placed in the source, or a refusal by the kernel
(`lean_kernel_refused`). These end as `unconfirmed`, with a `refusal` that names the cause:
`lean_killed`, `lean_did_not_run`, `lean_out_of_memory`, `lean_kernel_gave_up`,
`lean_ended_without_diagnostic`, or `lean_target_missing` when the source holds no
theorem of the requested name.

### Source screen

Source that could run code while it is checked, or skip the kernel, is refused
before Lean runs. The receipt carries `refusal` with a `code` and a detail in
Lean's `file:line:column` form.

| Code | Refused |
| --- | --- |
| `lean_code_execution` | `elab`, `macro`, `syntax`, `run_cmd`, `run_tac`, `initialize`, `simproc`, `IO`, any `Lean` namespace, commands that register extensions |
| `lean_kernel_bypass` | `unsafe`, `extern`, `implemented_by`, `csimp`, `debug.skipKernelTC` |
| `lean_compiler_trust` | `native_decide`, `decide +native`, `ofReduceBool`, `trustCompiler` |
| `lean_placeholder_tactic` | `admit` |
| `lean_command_unsupported` | `#eval`, `#exit`, `#html`, `#widget` and other `#` commands except `#check`, `#print` and `#synth` |
| `lean_attribute_unsupported` | attributes outside the allowed list |
| `lean_option_unsupported` | options other than `maxHeartbeats`, `maxRecDepth`, `autoImplicit`, `relaxedAutoImplicit`, `warn.classDefReducibility`, `synthInstance.*`, `linter.*` and `pp.*` |
| `lean_notation_token_unsupported` | notation whose symbol could hide the text after it |
| `lean_interpolated_string_unsupported` | strings that contain `{`, which can hold code |
| `lean_token_ambiguous` | a comment or quote mark whose reading depends on imported notation |
| `lean_module_system_unsupported`, `lean_import_syntax_unsupported` | `prelude`, `meta`, and imports other than `import Name` and `public import Name` |
| `lean_import_unavailable` | a module that is neither selected nor compiled in the Lean project |
| `lean_module_shadows_library` | a file named like `Init`, `Lean`, `Std` or `Lake` |

`sorry` compiles and ends as `unapproved_axioms`. This also holds for a declaration
the target does not use, with the refusal `lean_unfinished_proof`. Both are read from the
compiled modules, not from Lean's messages.

- `list` with an empty object returns project check history.
- `get` with `receipt_id` returns the original receipt and current source
  availability. `source_state` is current, stale or unavailable.
- `reopen` with `receipt_id` and original `file` returns historical source
  bytes as UTF-8 after verifying the original digest.
- `review` records a separate human judgment against the check and retains past reviews.
- `pin` with `receipt_id` and `author` promotes checked evidence against the
  unchanged claim and source digests. A change elsewhere in the notebook does not
  matter. Its run identity references the check receipt. Repeated promotion of the
  same receipt returns the same pin.
- The pin's relation follows the declaration's role on the claim: a linked
  counterexample is `contrary`, every other role is `supporting`. The receipt shows it
  as `evidence_relation`. After a change of role, `pin` appends a corrected revision.
- `claim_changed` says that the claim's words, assumptions, scope, quantifiers or
  definitions differ from those at the check.

```json
{"action":"review","params":{"receipt_id":"returned-receipt-id","author":"Researcher","correspondence":"uncertain","rationale":"Check covers two reports. Need the continuous valuation domain."}}
```

Correspondence states are agrees, disagrees and uncertain. The summary shows `stale`
when the claim changed after the judgment, and keeps the judgment beside it. A receipt
from before 0.0.8 records no claim identity: any change of its notebook makes its review
stale. Question resolution
is independent. Propose assumption changes through the ordinary reviewed
source or block edit mechanism.

## Two-report example

The self-contained `TwoType.lean` in the example notebook proves
individual rationality and incentive compatibility of two explicitly scaled
offer pairs, compares revenues of 9/4 and 2, and derives a deterministic
upper bound of 2 on the two reports. The scaled allocation grid suffices for
the exhibited witness. The proof covers only the two reports, leaving
continuous-domain feasibility and the general payment-monotone revenue ratio
open. A full Mathlib proof of the general two-type setting is outside
this self-contained fixture.

Theory tests run the file through the confined checker when a trusted
compiler is configured. Opening the fixture itself starts no checker.

## Working before a proof check

The inspector opens a proof plan for a saved block. Hypotheses, quantifiers,
definitions, a proof sketch and open obligations remain editable with no
Lean installation. Existing question assumptions and the parent decision
stay visible. The reading view renders written formulas offline.

`notes` takes `block_id` and returns the saved plan and each declaration's
current state. `save_notes` takes `block_id`, `expected_revision`, and the
optional notes object with `scope`, `definitions`, `quantifiers`, `sketch` and
`obligations`. To link an exact source, include `link` with the file, qualified
name, statement and source_digest from `resolve`, plus a role. The supported
roles are target, restriction, lemma, definition, witness, counterexample and
alternative. To unlink, supply the saved link ID in `unlink`. Both operations
preserve the question's other attachments and decision.

Reading the plan compares each reference against its original file. Moving
the declaration leaves an unavailable link. A source-only edit, a different
statement and an ambiguous name have separate states. A fresh check preview
can also require `expected_source_digest` before showing the approval.
Changing hypotheses, definitions or quantifiers flags old evidence. Collapsing
a block or editing a proof sketch does not change the scope of a claim.
Pinning after a new correspondence review appends a distinct evidence revision.
The previous review, source and receipt remain inspectable.

## Dependency graph, workspace inspection, obligations, and staleness cascade

`notebook_theory.handle(project, owner, action, params)` includes read-only navigation, obligation tracking, and assumption-change impact previews that run without invoking Lean or Lake:

| Action | Parameters | Result |
| --- | --- | --- |
| `workspace` | empty object | Read-only inspection of `lean-toolchain`, `lakefile.toml`/`lakefile.lean`, `lake-manifest.json`, targets, and declared dependencies (never executes Lake hooks). |
| `dependencies` | empty object | Passive project-wide graph (up to 128 `.lean` files / 8 MiB total) of the imports, declarations, uses and `sorry`/`admit` sites. Each declaration has a `proof_state` and the names it comes through in `via`. `digests` holds the SHA-256 of each file read, and `complete` is false when a file could not be read. |
| `freshness` | `digests` from `dependencies` | `state` is `current` or `stale`, with the files `changed`, `added` and `removed` since. |
| `obligations` | optional `block_id` | Open proof obligations, unreviewed correspondence judgments, and `sorry` items; keeps conjecture resolution explicitly manual. |
| `nav` | optional `block_id` | Combined snapshot returning `workspace`, `graph`, and `obligations` in one read-only call. |
| `cascade_preview` | declaration/file or block assumption edit target | Computes transitive dependent declarations, pinned evidence items, and manuscript citations (`ev:<id>`, `lean:<decl>`) that would become stale before any edit is applied. |

`proof_state` is read from the Lean source and never from the notes:

| State | Meaning |
| --- | --- |
| `open` | The declaration itself contains `sorry`, `admit`, `sorryAx` or `stop`. |
| `rests_on_open` | It uses, directly or through other declarations, one that is open. |
| `assumed` | It is an `axiom`. |
| `rests_on_assumed` | It uses an axiom of this project. |
| `no_hole` | None of these was found. Lean has not checked it. |
| `unknown` | A file it can reach was not read, so nothing is claimed. |

A name counts as a use only when its file is imported, directly or through other files. A proof note ticked as done
stays open in `obligations` while the declaration it names is still open in the source. A `sorry` outside every
declaration is listed with a null `declaration`.

`notes` also enriches each linked declaration with `receipt_id` and its 4-state `epistemic_summary` (formal check status, axiom/assumption scope, correspondence review state, and open question status).
