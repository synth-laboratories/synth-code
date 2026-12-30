"""A host-bound, read-only view of one owner-reviewed portfolio copy."""

from __future__ import annotations

import hmac
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import notebook_access as access
from .notebook_grant_binding import NotebookMCPError, NotebookMCPErrorCode
from .notebook_handoff_reader import HandoffReader
from .notebook_keep_handoff import recipient_threads
from .notebook_keep_question import inspect_question_keeps
from .notebook_project import NotebookProject, ProjectError, _canonical_json_bytes
from .research_transfer import Destination, _key
from .research_transfer_file import TransferError, _job, _text, _workflow, digest, identifier

__all__ = ("TransferReader", "open_review", "preview_reader")

_FIELDS = (
    "investigation",
    "owner",
    "revision",
    "question",
    "assumptions",
    "state",
    "result",
    "negative_results",
    "contrary_evidence",
    "holds",
    "decisions",
    "next_decision",
    "evidence",
)


@dataclass(frozen=True, slots=True)
class TransferReader(HandoffReader):
    """Only the trusted host supplies the receipt and identity. No agent arguments."""

    account_ref: str
    project_id: str
    source_thread: str
    keep_id: str | None = None


def _reviewed_excerpt(project: NotebookProject, owner: Path, question: str, row: dict, keep_id: str) -> dict:
    """Pair one separately reviewed local excerpt with one exact historical citation."""
    items = inspect_question_keeps(project, owner, {"question_block_id": question})["items"]
    item = next((entry for entry in items if entry["keep_id"] == keep_id), None)
    if not item or item["kind"] != "excerpt" or item["freshness"] != "current" or not item["retained_bytes_match"]:
        raise TransferError("excerpt_unavailable")
    matches = [e for e in row["evidence"] if e["sha256"] == item["source_digest"] and e["locator"] == item["locator"]]
    if len(matches) != 1 or matches[0]["relation"] == "withdrawn":
        raise TransferError("citation_unavailable")
    return {
        "citation": matches[0],
        "excerpt": _text(item["excerpt"]),
        "excerpt_sha256": item["excerpt_sha256"],
        "evidence_revision": item["evidence_revision"],
        "reviewer": _text(item["author"]),
        "review_reason": _text(item["reason"]),
        "review_verdict": item["verdict"],
    }


def preview_reader(
    destination: Destination,
    owner: Path,
    change_id: str,
    source_thread: str,
    recipient_thread: str,
    agent_id: str,
    keep_id: str | None = None,
) -> dict:
    """Render exactly what the owner may grant as a single derived view."""
    project = destination._open()
    before, after = destination.copy_revisions(project, change_id)
    if destination.rolled_back(project, change_id):
        raise TransferError("copy_no_longer_current")
    if not any(t["thread_id"] == recipient_thread for t in recipient_threads(project, owner)):
        raise TransferError("recipient_unavailable")
    copy = destination.recover(source_thread)
    row = copy["workflow"]
    _workflow(row)
    for job in copy["jobs"]:
        _job(job)
    key = _key("workflow", source_thread)
    if not destination.reviewed_workflow(before, after, key):
        raise TransferError("workflow_outside_copy")
    current = project.read()
    reviewed = {page.id: page for page in after.pages}
    live = {page.id: page for page in current.pages}
    required = [key, *(_key("job", job_id) for job_id in row["jobs"])]
    if copy["notebook_revision"] != current.revision or any(
        key not in reviewed or reviewed[key] != live.get(key) for key in required
    ):
        raise TransferError("selected_copy_changed")
    fields = (*_FIELDS, "limitations") if "limitations" in row else _FIELDS
    packet = {
        "schema": (
            "synth.transferred-investigation.v2" if "limitations" in row else "synth.transferred-investigation.v1"
        ),
        "workflow": {k: row[k] for k in fields},
        "job_references": copy["jobs"],
        "evidence_custody": "reported_references_only",
        "next_check_requires_approval": True,
        "write_transfer": False,
    }
    if keep_id is not None:
        packet["reviewed_excerpt"] = _reviewed_excerpt(project, owner, key + "-question", row, identifier(keep_id))
        packet["evidence_custody"] = "one_matched_local_excerpt"
    if len(_canonical_json_bytes(packet)) > 96 * 1024:
        raise TransferError("investigation_view_too_large")
    selection = digest(
        [
            packet,
            after.project_id,
            after.revision,
            change_id,
            key,
            identifier(recipient_thread),
            identifier(agent_id),
            keep_id,
        ]
    )
    return {"target": "view:" + selection, "selection_digest": selection, "packet": packet}


def open_review(project: object, binding: TransferReader) -> dict:
    """Recheck the exact approved view, recipient and current access for every read."""
    try:
        if not isinstance(project, NotebookProject) or project.root != binding.project_root:
            raise TransferError("invalid_project")
        destination = Destination(project.root, binding.account_ref, binding.project_id)
        target = "view:" + binding.selection_digest
        check = (project, binding.owner, binding.agent_id, binding.grant_id, target)
        access.check_dispatch(*check)
        revision = project.read().revision
        review = preview_reader(
            destination,
            binding.owner,
            binding.bundle_id,
            binding.source_thread,
            binding.thread_id,
            binding.agent_id,
            binding.keep_id,
        )
        if not hmac.compare_digest(review["target"], target):
            raise TransferError("selection_changed")
        access.check_dispatch(*check)
        # The grant covers a digest, not the continued availability of the cited
        # pages or the separately stored Keep. Recheck both across the grant gate.
        packet = review["packet"]
        if not any(t["thread_id"] == binding.thread_id for t in recipient_threads(project, binding.owner)):
            raise TransferError("recipient_unavailable")
        if binding.keep_id is not None:
            question = _key("workflow", binding.source_thread) + "-question"
            current = _reviewed_excerpt(project, binding.owner, question, packet["workflow"], binding.keep_id)
            if current != packet["reviewed_excerpt"]:
                raise TransferError("excerpt_changed")
        if destination.rolled_back(project, binding.bundle_id) or project.read().revision != revision:
            raise TransferError("selected_copy_changed")
        access.check_dispatch(*check)
        return {**packet, "selection_digest": review["selection_digest"]}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, ProjectError, access.AccessError):
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "Transferred investigation unavailable") from None
