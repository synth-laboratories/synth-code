# Offline selected handoff service

Selected export, inspection, retention, and derivation use
`synth_code.notebook_handoff.handle(project, owner, action, params)`. The
project is a `NotebookProject` and owner is an existing private absolute 0700
directory outside all project folders. The service is
local and synchronous. Actions return JSON-compatible dictionaries and refuse
invalid operations with a typed value or filesystem error. No action invokes
project code, a model, a compiler or a hosted service.

## Preview

```json
{"block_ids":["block-1"],"file_paths":["Paper.tex","figures/result.png"],
 "evidence_revisions":[],"title":"Selected result","authors":["Researcher A"],
 "rights":"CC0-1.0","tool_requirements":[{"name":"lean","version":"4.19.0"}]}
```

Pass the explicit selected block IDs and project-relative native file paths.
Evidence revision IDs are optional. A selected evidence revision must have
its claim block selected. The immutable evidence payload and an inert receipt
travel, along with explicit omitted-input entries when inputs were not selected
or do not match the recorded digest. A historical checker status does not
certify the edited project. The optional `claims` and `omissions` arrays
follow the exchange schema. File artifact IDs are `file-` followed by the
first 32 lowercase hexadecimal digits of the SHA-256 of the UTF-8 relative
path. The manifest response lists every ID. Manifest authors and rights
are required. An inherited revision carries its original attribution.

Selected questions include the assumptions and conditions for reconsideration.
The optional arrays `proof_scope_ids`, `proof_sketch_ids` and
`question_detail_ids` refer to selected blocks. Each starts empty. The
first carries scope, definitions, quantifiers and remaining obligations.
The second includes private proof prose only when explicitly selected.
The third includes subquestions, alternatives and contrary evidence.
The preview records omitted material. References in these annotations
are always replaced with an unavailable marker. Live declaration links
and working attachments stay local. Choose the exact evidence revision
to include a historical check.

A reader sees the selected annotations in Markdown and in the inert
graph. A derivative needs the original statement, mathematical scope
and digest-matching evidence to retain the parent's checker status.
Changing just the prior or leaving required scope behind drops that
status. The retained parent still has its original receipt.

The preview includes these fields

- `token` is the private review identifier, or null if privacy issues exist.
- `revision` and `manifest` describe the exact selected content.
- `files` lists each path, byte length, SHA-256 and complete decoded text
  for supported text formats. Static binary PDF and PNG entries have null text.
- `issues` lists a path and a stable screening code for blocked bytes.
- `index_notices` says why a selected Synth Index citation has no text, such as no signed-in account. It is for the review and is not in the package.
- `ready` indicates whether the reviewed selection can be exported.

Only selected blocks appear. The page title, selected child hierarchy and
selected link bindings accompany them. Excluded target names and contents
do not follow private backlinks or embeds. Their link tokens become generic
unavailable references and omissions. Native block file references survive
only when selected. The graph and readable Markdown use reserved package
paths under `notebook/`.

Use `preview_artifact` with `{"token":"review-token","path":"figure.png"}`
to retrieve the exact selected asset bytes for native preview. The service
rebuilds the selected revision, rechecks the privacy screen and checks every
digest against the pending token before returning Base64 bytes. A changed
or unselected file is refused.

The privacy screen refuses common credential markers, absolute machine paths,
logs and cache paths, unknown binary attachments, PDF metadata and active
content, and metadata-bearing PNG chunks. It checks the whole selected
manifest and payload. Remove the flagged item or explicitly select a safe,
inspected substitute as a new preview. Automated screening cannot prove that
arbitrary text, pixel content, PDFs, or encoded material are free of private
information. The owner must inspect the listed contents and the actual
selected static file; the final archive uses the exact reviewed digests.
No override silently marks a screening finding safe.

## Frozen views

`views` in a preview selects research views to send, each with the control values and runs to show:

```json
{"views":[{"view_id":"block-9","values":{"outcome":"regression"},"runs":{}}]}
```

The package holds the rows that view shows now, the digest and state of each source, and `frozen_at`, the time of the
preview. It holds no source file, action, marker, row key or project revision. The service sets the time; a request that
names one is refused. A view with no rows is refused. If its data changes after the preview, Export refuses. A Lean row
never travels as checked without its receipt.

`open` and `inspect` return `views`, each with `frozen_at`, `age_seconds` and `clock`. When the reader's clock is behind
the time of freezing, `clock` is `behind` and `age_seconds` is null.

## Export and cancellation

```json
{"token":"review-token-from-preview","destination":"/absolute/path/result.zip"}
```

Export repeats the preview build and privacy checks against the current
project and input bytes, compares all digests, materializes and validates the
directory against the exchange reader, then creates a deterministic ZIP.
The selected destination must be new. Publication uses an atomic no-replace
operation and leaves no partial ZIP when a pre-publication step fails.
The returned revision and archive SHA-256 identify the output.

`cancel` with `{"token":"review-token-from-preview"}` discards a pending
review before dispatch. Export is synchronous. Cancellation does not retract
a completed export.

## Inspect and open

```json
{"source":"/absolute/path/result.zip"}
```

`inspect` validates in private temporary storage. It returns the manifest,
selected pages, title, asset inventory, revision and read-only state.
`open` also retains a single private copy indexed by the revision digest.
Pass the inspected digest in `expected_revision` when retaining a reviewed
package. If the selected file changed since inspection, retention is refused.
Opening that revision again validates the retained content without modifying
the input or creating a duplicate project. All ZIP entry paths, file types,
counts, expanded sizes, manifest digests and reference closures are validated
before an open can succeed. Unsupported versions and malformed graphs are
refused. No grants accompany the imported files.

Use `artifact` with `{"revision":"retained-revision","path":"Paper.tex"}`
to retrieve a selected artifact by exact immutable revision. The response
contains its digest, Base64 bytes and read-only state. No target outside the
retained package is read.

## Derive

```json
{"revision":"retained-revision","destination":"/absolute/path/new-project",
 "title":"My extension"}
```

A selected absolute archive `source` can be supplied instead of a retained
revision. Derive creates a new notebook in the selected nonexistent directory
and restores the block graph, selected native sources and historical evidence
receipts. Packages containing only claims synthesize a claims page with
stable claim block anchors and required-evidence path references. The native
notebook identity is new. The graph uses stable original page and block IDs,
and selected page-link bindings are updated to refer to the derivative project.

The original manifest is preserved as inert portable provenance at
`notebook/provenance.json` and retained privately by the new project ID.
It records parent identity, origin attribution, rights, original evidence
status, omitted sources and tool requirements. The manifest itself is
content-addressed; it supplies no execution, publication or access authority.
A subsequent preview carries source revision and attribution explicitly.
Inherited claims only retain an evidence status if the unchanged statement
and all required original evidence are selected and digest-matched. Changed
statements are author statements. Missing inherited evidence is reported as
unavailable. No prior grants are copied.

Source files and evidence receipts remain ordinary passive project files.
The exact original revision can still be viewed using the retained `open` and
`artifact` actions after editing the derivative. The new directory is
installed atomically without replacing pre-existing work on macOS. Missing
tools and omitted inputs remain recorded; no tool is invoked.

Run tests from the repository root.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=python python3 -m unittest discover -s tests -p 'test_notebook_handoff*.py' -v
```

## Offline preview bridges (`bridges/*`)

`synth_code.notebook_bridges_rpc.handle(project, owner, action, params)` exposes strictly local, zero-egress preview, citation-pin, and durable-receipt RPCs under the `bridges` Studio domain. Every action returns `"network": false`, performs zero outbound network requests, refuses whole-notebook selection or host-home path leaks, and persists receipts privately under `.synth-evidence`.

| Action | Parameters | Behavior |
| --- | --- | --- |
| `index_query_preview` | `selection_block_ids` (whole notes) or `parts` (each a `block_id` with one of `paragraphs`, `passage` or `whole_note: true`), not both; optional `audience_scope`, `max_selection_bytes`, `collections`, `limit`, `endpoint_configured`, `offline` | Builds a bounded, preview-only scoped query payload (`preview_only: true`, `network: false`); refuses empty or whole-notebook requests. |
| `index_pin` | `citation`, optional `anchor_block_id` | Validates and pins an external citation record into the project evidence ledger. The record comes from the page and not from a search by the signed-in account, so it saves the reference, revision and digest, and no title or excerpt. |
| `index_citations` | optional `anchor_block_id` | Lists pinned citations for the current project (optionally filtered to one block). `withheld` and `why` say why a pin's text is not returned. If a pin is not revoked, the installed `synth-code notebook index-account` is asked first which account is signed in. That is one free request by that command; the notebook process itself opens no connection and never sees the sign-in. |
| `swarms_brief_preview` | `question_block_id`, optional `selected_attachment_paths`, `budget_cap_usd`, `audience`, `max_wall_seconds`, `max_branches`, `stop_on_conclusive_evidence` | Prepares a canonical, SHA-256-digested investigation brief with explicit budget and stop criteria (`preview_only: true`, `notebook_uploaded: false`, `network: false`). |
| `swarms_attach` | `investigation_id`, `run_ids`, optional `branch_summary`, `brief`, `status`, `audience` | Verifies optional brief provenance digests and attaches a durable investigation receipt locally. |
| `swarms_reattach` | `investigation_id`, optional `live_status`, `offline` | Reconstructs offline-inspectable reattach status from the stored local receipt without network I/O. |
| `swarms_list` | optional `status` (`queued`, `planning`, `running`, `paused`, `completed`, `failed`, `cancelled`) | Lists stored local investigation receipts for the project. |
