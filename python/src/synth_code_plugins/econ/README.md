# Synth Econ for Synth Code

Econ is an explicit first-party pack in the Synth Code wheel. The local
`synth-econ` entry point works without a provider account. Enable the pack in a
Synth Code run to materialize the pinned Python backend and authorize its
registered panels. Both application manifests currently identify v0.0.5.

## Workspace

`synth-econ bring` creates a private project. `resume` returns the current
revision and checkpoint. `put` imports exact bytes into the local content store.
Use `artifact` to retrieve a specific current file. `skills` installs all eight
workflow skills into a skill directory you supply.

`synth-econ reader` opens a capability-protected loopback server. Open the
printed URL and stop the server with Ctrl+C. Research shows the latest
checkpoint. Proof & Review shows evidence receipts, exact files and, for
queue witnesses, a common clock scrubber. Learn & Publish contains private
transcripts, recall, transfer questions, version confirmation and objections.
Mentors can be people or agents using the skills and the CLI. Local participant
IDs identify participants in the record. The reader does not authenticate
them as external identities or request provider inference.

## Live Synth Code studio

In an existing run with Econ enabled, the owner can use the new `synth-code econ`
subcommand with the private project directory as its positional argument.
Use the same workspace, state and run options as the active terminal.
An interactive terminal opens the registered Glyph view in Synth Code.
The native panel uses the approved pack renderer and the run’s live source.
No browser or reader server is required. Use `--reader` for the local math
reader, or `--reader --no-browser` for a private URL. Non-interactive
launches retain the reader mode. Keep the reader URL private.

| Native keys | Action |
| --- | --- |
| ↑ ↓ or K J | Select an edge in witness order |
| ← → or H L | Scrub by one percent of the visible interval |
| Space | Play or pause |
| Z | Toggle full horizon and final interval |
| 0 or Home | Return to the start |
| 1–4 | Jump to the corresponding case’s finish |
| Tab | Cycle through the four views |
| G | Cycle labelled examples from Glyph and return to the project |
| Q | Close the panel and release its mounts |
| Escape | Cancel an entry or close a detail page |

At 104 columns by 35 rows the panel includes the network, arrival plot,
selected-edge measurements and backlog histories. A smaller terminal can
show a compact edge selector. Non-chain networks also use the selector.
Native playback advances in simulation time as the renderer completes frames.

The studio attaches the registered source and four panels together.
It checks the right column and both Rex split slots before mounting.
Occupied slots leave the layout untouched. Ctrl+C removes only the studio's
own mounts, stops its feed and removes its temporary dashboard.

Selecting a network edge or changing the clock updates the queue panel.
The strips compare sampled backlog on a common mass scale. The numbers use
piecewise-linear interpolation of the exact witness and show rounded values.
Wait equals backlog divided by capacity. Exit adds the current clock, wait
and free transit. The finish cards jump to the corresponding clock time.
The final interval toggle magnifies the end of the arrival curves.

A run viewer can see the project ID, review states, rate labels, node and
edge IDs, selected edge, capacity, delay, clock, arrival and queue measurements. The reader
capability, source, manuscripts, Lean files, review text and transcripts
stay outside the source stream. The daemon may retain projected values.

## Rune tutor

`synth-code rune-tutor` opens Rune's ported Socratic coach and the Jane Street
puzzle library in a native terminal view. See [the Rune tutor guide](RUNE-TUTOR.md).

## Native research and teaching

With Econ enabled, `synth-code econ` opens a local library. N starts a question.
Use the arrow keys and Enter to resume a library project. A directory argument
opens an existing project directly. The optional `--new` question creates
that directory. Use the picker to keep private questions out of shell history.
The selected tab, document, gate and queue position are saved in owner state
for the project and participant. Choose a participant with `--actor`.

| View | Keys |
| --- | --- |
| All three work tabs | [ and ] select a document. V shows its digest and contents. E edits, I imports a regular file, U lists revisions. Page Up and Page Down scroll. |
| Editor | Arrows, Home, End, Backspace and Delete edit the draft. Ctrl-J inserts a newline. Ctrl-U clears to the caret. Enter saves the replacement. Esc cancels. |
| Research | P lists public references. C records a verdict and checkpoint note. R shows the history. A requests a proposal for the selected document. Y accepts and N discards. |
| Proof & Review | G selects a gate. R shows receipts, exact inputs and evidence. Y or N records an independent human verdict with reasons. C compiles and F replays with the Lean chosen in the notebook. T imports the original timed receipt. |
| Learn & Publish | Enter advances a lesson. D opens discussion. R shows the private transcript. B returns to discussion or requests a fresh transfer problem. A separate reviewer uses Y or N with the learner ID and a reason. |
| Revisions | O raises an objection against the selected document. X lists objections and accepts the original reader’s resolution once the file changes. |
| Local preparation | P shows readiness, M the manifest, H records a human decision bound to its SHA-256, and S builds a new local review directory. No network submission is available. |

The local guide selects passages from the current source, explanation,
argument and paper. It prompts for setting, problem, crux, sketch and detail.
Closed-book entry hides the chart and study notes during answers. A grader
distinct from the reader, project author and guide must assess teach-back
and a fresh counterfactual. Only the learner can confirm. Local IDs are
self-declared. Use separate trusted people or independent processes for
independent judgments. The owner of the private project can read its files.

### Local collaborator protocol

The optional `--collaborator` and `--grader` arguments take absolute paths
to explicitly trusted local executables. They run as the user with a temporary
working directory, a minimal environment, a 90-second timeout and a 2 MiB
JSON limit per direction. They are not a network or filesystem sandbox.
Use only offline executables approved for the private material. No provider
is contacted by the built-in guide.

The stdin object has schema `synth.econ.collaborate.v1`, task, question,
revision, prompt, input hashes and role-specific UTF-8 inputs. The argument
task includes up to eight checkpoints. The mentor sees the last ten dialogue
turns. The grader receives the exercise type and answer, plus the scenario
for transfer, without coaching history. Return a JSON object with a nonempty
`body` string. A grader must also return `verdict` equal to `pass` or
`reject`. Research tasks are novelty, argument, model, target, solution,
explanation, manuscript and submission. The owner previews every proposed
file change. Concurrent revisions invalidate pending work.

### Research traces

A trace is a private folder: `manifest.json` lists each run and model call, and
`objects/` holds the exact bytes under their SHA-256. While `synth-econ studio` is
open, each model step of the run goes into `traces/run-<run>` in the project, and each
collaborator call into `traces/desk-<session>`. A call is saved when it ends, so an
interrupted run keeps every call before the interruption.

| Command | Effect |
| --- | --- |
| `synth-econ trace record-run PROJECT --state STATE --run RUN` | Records a run from its committed journal. Running it again adds only new calls. |
| `synth-econ trace record-pass` | Records one finished `codex-pass-*` folder. A controller calls it after each pass. |
| `synth-econ trace finish-run` | Closes the run. Until then the manifest says that the run is open. |
| `synth-econ trace import-harbor` | Imports a recorded trial. A refused trial leaves nothing behind. |
| `synth-econ trace validate` | Checks digests, references, call order, lineage and gaps. |
| `synth-econ trace export-atif`, `import-atif` | Writes or reads `agent/trajectory.json`. An export with a credential is refused. |

A log line that is not an event becomes a gap with its number, size and digest. Unknown
token counts and costs stay unknown. The trace holds no hidden reasoning. The Synth Code
journal keeps digests of prompts and tool results, not their text, and the trace says so.

Later work names its kind with `--kind`. A `retry` inherits no output. A `resume` pins a
checkpoint. A `follow-up` pins a draft and its `--directions`. `downstream` work pins
each input.

### Economic figures

The Research figure document accepts a closed JSON object with
`"schema":"synth.econ.figure.v1"`, a kind and the inputs below. Left and
right change the selection. Figures are private teaching inputs. Their
calculated series and labels are visible to viewers of the run. An attached
figure takes priority in the native view. G on Glyph cycles labelled,
temporary examples without writing project files.

| Kind | Inputs | Selection |
| --- | --- | --- |
| auction | `"bids":[9,12,6,4,10]` | Bidder rank and second-price payment. Earlier index wins ties. |
| equilibrium | `"demand":[24,2],"supply":[3,1]` | Quantity, inverse demand and supply. The pairs are intercept and positive slope magnitude. |
| comparative | Same as equilibrium | Per-unit tax, buyer and seller prices, equilibrium and revenue |
| distribution | `"mass":[1,3,8,7,3]` | Outcome, probability, cumulative probability and mean |
| matching | `"left":[[0,1],[0,1]],"right":[[1,0],[0,1]]` | One proposal per step in left-proposing deferred acceptance, with zero-based preference lists |

## Separate first-party installation

`scripts/build_econ_pair.py` takes the exported public Python source
directory and a new output directory. It produces a core wheel, a separate
Econ wheel and SHA256SUMS. Install the core wheel with its matching Glyph
dependency, then the Econ wheel into the same environment. These are paired
builds. The host pins the exact pack files and ignores mismatched installs.
The original bundled build remains supported. Enabling a pack still requires
the existing run approval. Installing untrusted Python wheels is unsafe.

## Manual Synth Code panels

In the bound workspace, generate `econ-dashboard.json` outside the private
project using `synth-econ snapshot`. The same bounded dashboard fields enter the feed. Use a source ID of your choice with
`synth-code --run RUN source-feed econ SOURCE --endpoint PATH` after accepting the
`synth-code --run RUN plugins enable econ` effect. Use `/layout mount` with that
source and any of the registered views.

- `econ-research`
- `econ-proof-review`
- `econ-learn-publish`
- `econ-arrivals`

Refresh the dashboard file when you want to project a new revision. Private
text stays in its own project. An authorized source viewer can see the dashboard
fields and chart. Start the reader separately for the full manuscript.

## Review and verification

`review` records an independent disposition on the current revision. A
rejection keeps the previous receipt in history and prevents affected
downstream approval. A new artifact revision invalidates dependent reviews.
Compilation, replay of the accepted statement, economic correspondence,
mathematical review, didactic review, reader confirmation, timed benchmark
credit and publication each have separate records.

Replay runs the proof through Lean on this Mac, offline and in a sandbox. It
uses the Lean and the built Lean project chosen in the notebook's Tools
settings, or the ones named with `--lean` and `--lean-project`. The package
declares its Lean release in the `environment` JSON artifact (schema
`synth.econ.lean-environment.v1` with `image`, `lean` and `comparator`). A
different release, or for a published package a different mathlib revision,
ends the replay without a verdict.

| Verdict | Meaning | Exit |
| --- | --- | --- |
| `accepted` | The kernel accepted the proof, it uses only the three standard axioms, and it proves the approved challenge. The two statements are compared as kernel terms, including the definitions below them. | 0 |
| `compiled_only` | The proof checks, but the package has no separate challenge to compare with. Whether it proves the approved statement is unknown. | 3 |
| `rejected` | Lean refused the proof, or it is unfinished, uses another axiom, trusts compiled code or proves another statement. | 2 |
| `not_replayed` | Lean did not judge the proof, or was ended before it could. The `code` says why. Nothing is recorded as a review. | 3 |

The exit code follows the `outcome` field: `proved` is 0, `refused` is 2 and
`unknown` is 3. A replay that stops on an error also exits 3.

### Public packages

`synth-econ reproduce open` copies a public package into a new folder, after it
has checked the pin, the exact file list and every digest. It needs no account
and no network, and it reads the source without changing it. Without
`--expected-manifest-sha256` the pin is computed from the same copy, so it says
nothing about where the copy came from.

`reproduce investigate` starts a private project from an opened package, with
its question, model and challenge. It leaves the published proof out unless you
ask for it with `--with-proof`. No review is inherited.

`reproduce run` starts a fresh trial of a package that declares a recipe. It
first shows the program, the place, the model, the longest time, the highest
cost, what the program reads and writes, and the published number. Nothing
starts until you run the printed command, which approves exactly that trial.
The program is yours: it gets the trial's folder as its argument, and prints
one JSON line last, such as `{"name": "welfare", "value": 50, "cost_usd": 1.2}`.
It can write only in its own folder, and it cannot read the opened package or
your sign-ins. The highest cost is shown and compared afterwards. The program
itself has to keep to it.

A second start of the same `--trial` number shows the first one. `--stop` ends a
running trial. The exit code is 0 for reproduced, 2 for not reproduced and 3 for
not comparable.

`claims PROJECT` and `reproduce claims` list what is claimed, by whom and how it
was checked. The label is worked out from recorded evidence for the current
files, and cannot be set:

| Label | Evidence |
| --- | --- |
| `lean_proved` | Lean checked a proof of the approved statement |
| `lean_compiled` | Lean checked a proof, and its statement was compared with nothing |
| `reader_accepted`, `reader_rejected` | An independent reader's review |
| `author_record` | Only the package says so |
| `unchecked` | No check of the current files |
| `lean_refused` | Lean refused the proof, or it proves something else |

Four controls run first: a valid proof, a placeholder, a different theorem and
a missing lemma. If any of them comes out wrong there is no verdict. The
challenge must declare `resolution`.

The queue witness JSON contract stores rational strings for every edge
capacity, delay, mass, clock, and rate. It validates exact positions at phase
boundaries, source injection, simple paths and queue service inequalities.
Glyph receives only the bounded numeric observation. The reader retains the
exact witness and displays per-edge queue backlog and sink arrivals.

## Release preview

`synth-econ preview` builds an allowlisted local archive or prints the exact
manifest digest. The staged archive is organized by result ID and immutable
version, with attribution, cited sources, Lean inputs, reproducibility
instructions, and correction history. Use `synth-econ verify-archive` on a version
directory to verify its file hashes. A private submission memo, when
present, stays in the sibling `private-submission` directory. Inspect both
trees locally. Use `release-approve` to record explicit human approval of the
manifest digest. Approval can populate a subsequent local site preview. The
pack has no external submit, publish, contact or deploy operation.

KaTeX MathML and its original license are included in the reader from Rune's
local KaTeX distribution. The reader loads no external web assets.
