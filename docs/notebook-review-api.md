# Notebook review API

Use the owner-only review actions through the trusted local router. The owner storage directory must exist with mode 0700 and be separate from the project. Decisions and recovery data stay there. A project package or notebook page carries no approval authority.

```python
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_review import handle

project = NotebookProject.open(project_folder)
result = handle(project, private_owner_folder, "propose", {
    "author": "owner",
    "groups": [
        {
            "id": "proof",
            "edits": [
                {"kind": "file", "target": "Proof.lean", "after": revised_proof},
                {"kind": "block", "target": claim_block_id, "after": revised_claim},
            ],
            "citations": [checker_receipt_ref],
            "affected_claims": [claim_block_id],
        },
        {
            "id": "caption",
            "edits": [
                {"kind": "file", "target": "paper.tex", "after": revised_tex},
            ],
        },
    ],
})
proposal_id = result["id"]
selection = {"proposal_id": proposal_id, "group_id": "proof"}
comparison = handle(project, private_owner_folder, "compare", selection)
accepted = handle(project, private_owner_folder, "accept", selection)
```

A group is the unit of decision. Group together dependent changes, such as a claim and its proof, and use separate groups for independent edits. Targets cannot overlap across groups. Proposals capture the exact project revision, author, before and after states, canonical SHA-256 digests of both states, citations and affected claims. File targets use complete UTF-8 text and preserve the original file mode. A block target retains its page, references, ID and metadata and changes only the reviewed text. Paths are project-relative, confined to supported text source formats, and refuse symlinks, hard links, and hidden files. The router should present before/after values or a diff, and the current state from compare. The proposal itself changes no project file.

| Action | Parameters |
| --- | --- |
| propose | author, groups, optional agent_id and grant_id |
| list | empty object |
| get | proposal_id |
| compare | proposal_id, group_id |
| three_way | proposal_id, optional group_id |
| resolve_hunks | proposal_id, group_id, decisions |
| accept | proposal_id, group_id |
| reject | proposal_id, group_id |
| undo | proposal_id, group_id |
| undo_accepted | proposal_id, group_id, optional hunk_indexes |
| recover | proposal_id, group_id |

## Three-way diff, per-hunk review, and safe undo

`review/three_way` returns a `synth.notebook-review-threeway.v1` view comparing **Original**, **Current**, and **Proposed** text with deterministic line-level and word-level diff spans for each edit hunk. Every hunk carries a live conflict classification: `clean`, `concurrent_edit`, `already_applied`, or `target_deleted`, alongside persisted hunk state (`pending`, `accepted`, `rejected`, `undone`) and pre/post-accept SHA-256 digests.

- `resolve_hunks` applies per-hunk `accept` or `reject` decisions within a group (`decisions` maps hunk indices or ordered entries to decisions), preserving untouched hunks and refusing targets whose live state no longer matches the reviewed base.
- `undo_accepted` reverts all accepted hunks in a group (or a selected `hunk_indexes` subset) only when every live target still matches its recorded post-accept digest; concurrent edits after acceptance are refused fail-closed with `review_undo_concurrent_edit_refused` without overwriting user changes.

The trusted caller can also use `ReviewStore(project, private_owner_folder)` and its typed methods directly. For an agent-authored proposal, bind the authenticated session identity and grant at the router. The agent-facing path exposes propose only. The owner sees the pending decision and accepts it separately.

```python
from synth_code.notebook_review import ReviewStore

reviews = ReviewStore(project, private_owner_folder)
proposal = reviews.propose(
    author="Research agent",
    agent_id=authenticated_agent_id,
    grant_id=active_grant_id,
    groups=[{
        "id": "claim",
        "edits": [{"kind": "block", "target": claim_block_id, "after": revised_claim}],
    }],
)
```

The real local grant checker validates proposal targets at creation and again during acceptance. The time limit of a grant bounds the agent, so a proposal can be accepted after it (`notebook_access.check_proposal`). A revoked grant refuses acceptance. A test or trusted adapter can supply a `grant_checker` keyword argument to propose and accept. Its signature matches `notebook_access.check_grant(project, owner, agent_id, grant_id, permission, target)`. It raises on denial. The review permission is `propose`; a trusted owner still decides acceptance. Owner undo does not require the former agent's grant.

Promotion uses a group edit with kind `promote`, target page ID, complete excerpt in after, and an exact conversation/receipt reference in source. Supply supporting citations at the group level. Acceptance appends a block containing author, source and citations in its inert metadata. Undo removes that block only, leaving the source conversation untouched. The owner can use the same action from drag-and-drop or keyboard UI.

A source of the form `proof:<receipt_id>` or `figure:<evidence_revision>` names a checked proof or a pinned figure or file of a run. The proposal reads that record and writes an `origin` beside the source. The request cannot describe it:

| `origin.kind` | Kept with the block |
|---|---|
| `proof` | `receipt_id`, `file`, `declaration`, `source_digest`, `check`, `source_state` when promoted |
| `figure` | `evidence_revision`, `figure_path`, `figure_digest`, `run_id`, `data` (path and digest of each file the run read) |

A receipt that did not pass, a withdrawn pin, evidence that is no figure or file of a run, and an identity of another project are refused with `invalid_review`. Only the owner may promote a proof or a figure; an agent's grant names no such record.

## Recovery and conflicts

The review record persists each intention before a native file replacement or a batch notebook CAS. A successful decision records the resulting project revision and target digests. A rejected proposal remains visible in private history. Independent groups may be accepted after unrelated project edits, provided every reviewed target still has its exact original state. A changed target refuses acceptance. Compare exposes the live value alongside the original and proposed values, allowing a fresh proposal.

An ordinary application failure attempts immediate rollback. A process interruption leaves the group in applying or undoing state. On restart show these states and invoke recover explicitly. Recovery reverts attempted changes whose current value exactly matches the transaction's applied state, retains already restored values and refuses to overwrite external changes. A conflict remains in the recovery journal and requires an owner comparison. Repeated recovery and repeated completed decisions are idempotent. Undo checks the exact accepted target state and preserves unrelated edits, recording its own revision separately.

Multi-file commits use a journal and atomic per-file replacement. They do not provide isolation from processes outside the review service between file replacements. Writes perform a content and mode comparison immediately before atomic rename; other tools may still race that rename. Keep source files under coordinated editing while accepting groups. The service never runs a compiler, executes source, publishes a package or grants execution authority.

## Verification

From the source worktree with the test interpreter selected:

```sh
PYTHONPATH=python PYTHONDONTWRITEBYTECODE=1 python -B -m unittest discover -s tests -p test_notebook_review.py
```
