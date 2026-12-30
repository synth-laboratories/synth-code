# Local manuscripts and PDF builds

The trusted owner-facing service is `synth_code.notebook_paper.handle(project, owner, action, params)`. The owner directory is separate from the project, mode 0700, and contains local receipts and private compiler staging. All responses are JSON objects. `PaperError` signifies an unavailable or declined operation. The project directory remains the home of ordinary TeX files.

## Source operations

- `inspect {}` inventories supported project files, identifies candidate roots, previously generated drafts, includes, graphics, bibliography, labels and missing targets. `search` takes a literal `query` and returns matching file names and lines. With multiple roots, select `{"root":"main.tex"}` explicitly.
- `read {"path":"sections/method.tex"}` returns exact UTF-8 text and SHA-256. Unsupported encodings produce an editor refusal. The original bytes remain available on disk.
- `edit_preview {"path":"sections/method.tex","text":"Revised method."}` returns before/after text, digests and an approval digest. Call `edit` with the identical parameters plus `approval_digest` to apply. `undo {"edit_id":"<returned edit_id>"}` checks the current target before restoring its original bytes. Other files are untouched.
- `manuscript_preview {"blocks":["<selected block id>"],"draft_path":"draft.tex","title":"Research draft","author":"Owner"}` prepares an editable, standalone document from selected claims. `manuscript` with the same parameters and approval digest creates a new file. An unselected link or embed becomes an unavailable reference. A reviewed claim excerpt retains its exact offset. Scope notes, definitions and open obligations can qualify the selected claim. A private proof sketch stays outside the generated article. Existing draft files are never silently overwritten.
- `citations {"path":"draft.tex"}` returns stable labels, current line positions, specific evidence revisions and review status. Generated passages have separate boundaries. Edits to a title or a different passage leave unrelated claims alone. Missing, ambiguous and moved labels require review. A changed number flags a literal difference from the generated passage. The owner assesses units, correspondence and mathematical scope. The check cannot infer that two different numerical expressions are equivalent. A pending correspondence judgment remains visible even for a successful Lean check. Agent-authored changes should enter through the shared proposal/review service.

A reviewed, current cell plot is embedded as a figure with its approved caption and revision. Replacing that file under the same name blocks the generated draft's build. A new pin and reviewed draft can deliberately select the replacement. Changing a recorded input leaves the old plot intact and flags the citation. The build preview includes these review reasons. A compiled PDF alone establishes no claim.

The desktop passes the saved `base_digest` to `edit_preview` to detect edits made outside the app. CRLF files retain their newline convention. An included source can be reopened by filename even if the filesystem uses decomposed Unicode. The asset reader checks the reviewed digest before returning preview bytes. Static bibliography entries are indexed by key and line.

## Build operations

`inspect` returns `engine_hints` by root. These are descriptive values from bounded TeX comments. A comment can never choose an executable or its arguments. Approved builds allowlist `pdflatex` (default), `xelatex`, and `lualatex`, keeping shell escape disabled (and preserving read-only system font access for `xelatex`/`lualatex`). A build preview lists the reachable `source_files` separately from the full staged inventory. The desktop identifies unsaved includes and offers compilation of the saved bytes only. A missing file belonging solely to a different root does not block the selected one. A build refuses a supported file whose name holds spaces or shell characters; `inspect` lists those names as `unsafe_names`.

### Equation preview

The editor draws formulas with the bundled KaTeX (`trust: false`, MathML output, no network) as you type. It reads literal `\newcommand`, `\def` and `\DeclareMathOperator` definitions from the open file, the root and what the root's preamble reads, and lists the formulas around the caret. A formula KaTeX cannot parse shows its source and the reason. A command KaTeX does not know counts as "not previewed", because a package may define it. `\label` is left out and `\ref` shows its key: numbering belongs to the built paper. Copying a selection copies each formula as TeX.

Notebook text follows the same rules, except that prices, shell variables and code spans stay text. A terminal reply draws a formula in Unicode when every part of it has a plain form, and otherwise prints its TeX exactly.

The trusted toolchain is configured separately using absolute paths. For example, with a local TeX Live installation:

```sh
export SYNTH_NOTEBOOK_TEX_ROOT=/path/to/texlive
export SYNTH_NOTEBOOK_TEX_BIN="$SYNTH_NOTEBOOK_TEX_ROOT/bin/universal-darwin"
```

TeX Live 2026 provides pdfLaTeX, bibtex, latexmk and SyncTeX. Only an explicit approved build invokes a compiler. TeX runs in the folder of the main file and looks there first, then in the project's top folder. `asks` in a build preview names what its person has not approved yet: the first build of a root and engine, a changed tool or option, or an input that was added, removed or changed by anything but their own saves (`edit` and `undo`). It is empty when the last approved build stands for all of it. The source inventory and exact tool binaries are hashed for review, and the build rechecks that inventory before staging. Latexmk runs with `-norc`, a fixed compiler command, disabled shell escape and a confined process, with a trusted owner-side supervisor bounding elapsed time, output and generated files. Project hooks are ignored. Builds produce PDFs and mappings in a private run directory. Failed or cancelled runs leave previous successful results accessible.

`locations` in a receipt gives the project file, the line and the cause of each error: an undefined command by name, an absent package, or a missing input. File names compare across Unicode forms, so an accented include keeps its error line and its SyncTeX map. A build that reaches a limit says which: `TeX build timed out` (90 seconds), `TeX output limit` (8 MiB of transcript or 128 MiB of files) or `TeX file size limit` (32 MiB).

Python sequence:

```python
params = {"id": "trial-paper-a", "root": "main.tex"}
preview = handle(project, owner, "build_preview", params)
# Review preview["inputs"], ["tools"], ["missing"] and ["approval_digest"].
receipt = handle(project, owner, "build", {
    **params, "approval_digest": preview["approval_digest"],
})
```

The receipt contains state, diagnostics, versions, PDF path/digest and SyncTeX digest. An ID cannot dispatch again. Call `builds {}` to show all historical receipts and current stale status. `cancel {"build_id":"trial-paper-a"}` records a cancellation request. A caller crash leaves the receipt in doubt.

- `source_to_pdf {"build_id":"trial-paper-a","path":"sections/method.tex","line":2,"column":1}` returns the SyncTeX page and point coordinates.
- `pdf_to_source {"build_id":"trial-paper-a","page":1,"x":130.5,"y":165.4}` returns the SyncTeX source path, line and column. Both operations check current source bytes and recorded PDF/map digests. Stale mappings require a new build.
- Build results include local paths for the UI PDF viewer. When exporting, include only explicitly selected and privacy-reviewed artifact bytes.

The supported source subset includes UTF-8 files with ordinary static includes, graphics, bibliography and custom classes. Dynamic macro expansion is confined during build. Static source navigation reports literal dependencies. It does not evaluate custom TeX macros. Source files and assets are bounded, with at most 256 files and 64 MiB of inputs per build.

The source checks use the bundled fixtures. Enable the local toolchain above for actual compiler checks.

```sh
cd /path/to/synth-code
python3 -B -m pytest -p no:cacheprovider -q tests/test_notebook_paper.py
```

To save a historical PDF into the project for explicit handoff selection, call `pdf_preview {"build_id":"trial-paper-a","path":"selected-paper.pdf"}`. Check the returned stale state and approval digest. `pdf_copy` accepts the same parameters plus `approval_digest`, creates a new file and refuses an existing destination.

For a separate metadata-reduced copy, include `"portable":true` in both the preview and copy requests. Review the new bytes and `copy_sha256` before including the copy in a package. This optional transformation uses the approved pypdf wheel only on locally built PDFs. It preserves page content, including any private text visible on a page. SyncTeX stays bound to the original PDF.

## Evidence insertion, BibTeX picker, and consistency audit

`notebook_paper.handle(project, owner, action, params)` supports direct provenance-anchored insertion, offline bibliography lookup, and full manuscript auditing:

| Action | Parameters | Behavior |
| --- | --- | --- |
| `evidence_snippet` | `revision`, optional `mode` (`auto`/`citation`/`figure`), `caption` | Builds an inspectable, provenance-tagged LaTeX snippet for a pinned evidence revision without modifying disk; refuses withdrawn evidence. |
| `insert_preview` | `path` (`.tex`), `block_id` or `evidence_revision`/`evidence_id`, optional `mode`, `caption`, `figure_path`, `section` or `line` | Prepares a reviewed insertion diff and `approval_digest`, validating project-local graphic paths via `O_NOFOLLOW` regular-file checks. |
| `insert_apply` | same parameters plus `approval_digest` | Applies the reviewed TeX insertion atomically and returns an undoable `edit_id`. |
| `bib_search` | optional `query`, `limit` (1–500) | Searches offline-parsed project `.bib` files (up to 8,192 entries) across key, title, author, year, venue, and entry type. |
| `bib_cite` | `key`, optional `command` (`cite`, `citep`, `citet`, `autocite`, `parencite`, `textcite`) | Validates the citation key against project `.bib` files and returns the safe LaTeX macro and entry metadata. |
| `trace_evidence` | `tex_path` (or `path`), `line` (>= 1), optional `radius` (0–25, default 8) | Reverse manuscript-to-evidence traceability resolving enclosing environments, `ev:<id>` / `% synth-evidence:` pins, Lean declarations, figures, and `.bib` entries for a `.tex` line or SyncTeX location. |
| `audit` | optional `path` (single `.tex` file, or all project `.tex` files when omitted) | Runs a static consistency and safety audit against live evidence pins, experiment runs, Lean declarations, `.bib` files, and figure assets. |

`evidence_snippet`, `insert_preview` and `manuscript_preview` write the same limits after a claim: assumptions, scope, quantifiers, definitions, open obligations, evidence against the claim, a Lean result that is linked as a restricted case, and the review of the evidence. `scope.state` says where the domain of the claim is recorded:

- `recorded` — on the claim itself.
- `on_question` — only in the assumptions of the nearest question above the claim in the outline.
- `not_recorded` — on neither. The text states no limit, and the review shows it.
- `unavailable` — the notebook no longer has the claim.

`scope.question_id` names the question whose assumptions are used, also when the claim has other notes of its own. The TeX names it in a `% synth-question:` comment, with a short digest of the assumptions. No other relation gives a claim its question.

An agent gets the citations of a draft only with access to every claim, evidence revision and figure in it, and to every question that it names: `drafted_scope` holds the scope as it was when the draft was made and `scope` the scope now. A stored scope that does not name its source is a refusal. The answer leaves out the limits of each evidence item, which quote its review.

`audit` classifies findings under five `AuditKind` codes:

- `stale_evidence_ref` — `ev:<id>` or `% synth-evidence:` reference whose source or pinned inputs changed, whose pin has a later revision (`revision_changed`), or whose Lean check was reviewed after it was pinned (`review_changed`). Also a `% synth-question:` comment whose question now states other assumptions (`assumptions_changed`) or is gone (`question_missing`). A comment without a digest is `assumptions_not_recorded` under `unchecked`.
- `unverified_formal_claim` — referenced Lean declaration lacking a current verified check or correspondence review.
- `missing_citation_key` — citation macro referencing a key absent from project `.bib` files and `\bibitem` definitions.
- `missing_figure_asset` — `\includegraphics` target missing, symlinked, or outside the project.
- `unsafe_tex_directive` — disallowed TeX I/O or shell directive (`\write18`, `\immediate\write`, `\openin`, `\openout`).

`status` is `consistent`, `issues` or `incomplete`. `unchecked` lists everything the audit could not read, each with a `code` and a `target`: a TeX or `.bib` file in another encoding, an unreadable run record or input, and Lean files that are unreadable, too large or past the limit. An audit without issues that could not read everything is `incomplete`, never `consistent`.

`notices` is information and never an issue: it changes neither `status`, `issue_count` nor `counts`. The one code is `agent_text_not_edited`: the passage under a `% synth-block:` or `% synth-evidence:` comment still has words of an agent that the owner accepted and nobody edited since, in the notebook or in the paper. It gives `file`, `line`, `target` (the notebook line) and in `detail` the `page_id`, the UTF-16 `ranges` of the line and when it was `accepted`. It names no agent and no conversation. If the record of writers can not be read, `unchecked` has `writers_unreadable`. See [who wrote each part of a line](notebook-authorship.md).

`read` on `.tex` files also returns `evidence_consistency` and indexed `sections` (`line`, `title`).
