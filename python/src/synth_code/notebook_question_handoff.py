"""An owner can inspect one citation as allowed by one active notebook grant.

The digest records review, never authority. Preview and open are local access
checks. Explicit delivery binds a private thread to the review. Raw source
reads stay out of the packet.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

from . import notebook_access as access
from .limits import LIMITS
from .notebook_evidence import EvidenceError, EvidenceStatus
from .notebook_project import NotebookProject
from .notebook_question import resolve_citation
from .notebook_question_records import digest

__all__ = ("handle",)

_LIST = "question_handoff_recipients"
_PREVIEW = "question_handoff_preview"
_OPEN = "question_handoff_open"


def _validate(action: str, params: dict) -> None:
    fields = {"citation_id"}
    if action in (_PREVIEW, _OPEN):
        fields.update(("agent_id", "grant_id"))
        if action == _OPEN:
            fields.add("approval_digest")
    elif action != _LIST:
        raise ValueError("Unknown citation review action")
    if fields != params.keys() or any(
        not isinstance(value, str) or not value.strip() or len(value) > 256 for value in params.values()
    ):
        raise ValueError("Invalid citation review fields")


def _event_line(step: dict) -> str:
    when = datetime.fromtimestamp(step["at"] / 1000, UTC).isoformat()
    return " · ".join([when, step["label"], *step["details"]])


def _outcomes(citation: dict, excerpts: list[str]) -> list[str]:
    """Select approved observations from typed events, never by searching prose."""
    if citation["kind"] != "comparison" or not citation["trace"]:
        return []
    steps = citation["trace"]
    # This projection covers one selected trial. A future multi-report
    # format must revisit the independent replication check.
    reports = sum(step["label"] == "Report received" for step in steps)
    if reports > 1:
        raise ValueError("ambiguous_report_time")
    terminal = {"Report received", "Failed · no score", "Outcome unknown · no score"}
    quotes = [_event_line(step) for step in steps if step["label"] in terminal]
    if not reports:
        quotes.insert(0, excerpts[1])
    if review := citation.get("review"):
        quotes.append(review[0])
        quotes.extend(line for line in review[1:] if line.startswith("Minimum "))
    elif citation["value"] is not None:
        quotes.append(citation["details"][0])
    quotes.append(excerpts[-1])
    if not set(quotes).issubset(excerpts):
        raise ValueError("unreviewed_observation")
    return quotes


def _excerpts(citation: dict) -> list[str]:
    details = citation["details"]
    if citation["kind"] == "comparison":
        # The complete single file was checked through agent/file_digest. Keep only this
        # selection, its rule and the recorded status of each parallel attempt.
        details = [f"Run · {citation['run_id']}"]
        if citation["value"] is not None:
            details.append(citation["details"][0])
            details.append(f"{citation['value']} {citation['unit']}")
        details.extend(
            line
            for line in citation["details"]
            if line.startswith("Aggregate unavailable · ") or line.endswith(" · score delta per run hour")
        )
        details.extend(_event_line(step) for step in citation["trace"])
        if citation.get("review"):
            details.extend(["Current review", *citation["review"]])
    return [
        f"Question · {citation['question']}",
        f"As cited · {citation['summary']}",
        *details,
        f"Kept by · {citation['author']}",
        f"Reason at capture · {citation['reason'] or 'Unrecorded'}",
        f"Open check · {citation['open_check'] or 'Unrecorded'}",
    ]


def _digest(project_id: str, revision: str, citation: dict, grant: dict, excerpts: list[str]) -> str:
    basis = {
        "schema": "question-handoff.v1",
        "project_id": project_id,
        "revision": revision,
        "citation_id": citation["citation_id"],
        "citation_version": citation["version"],
        "block_id": citation["block_id"],
        "question_revision": citation["revision"],
        "source_revision": citation["source_revision"],
        "evidence_revision": citation["evidence_revision"],
        "grant": grant,
        "excerpts": excerpts,
    }
    return digest(basis)


def _check(project: NotebookProject, owner: Path, citation: dict, recipient: dict) -> str:
    question = access.handle(project, owner, "agent/read", {**recipient, "target": citation["block_id"]})
    if question.get("truncated", True) or question["text"] != citation["question"] or citation["stale"]:
        return "changed"
    if citation["kind"] == "comparison":
        source = access.handle(project, owner, "agent/file_digest", {**recipient, "target": citation["file_target"]})
        return "allowed" if source.get("digest") == citation["file_digest"] else "changed"
    evidence = access.handle(
        project, owner, "agent/evidence", {**recipient, "evidence_revision": citation["evidence_revision"]}
    )
    if evidence["status"] == EvidenceStatus.WITHDRAWN:
        return "restricted"
    if (
        evidence["source_digest"] != citation["source_revision"]
        or evidence["block_id"] != citation["source_block_id"]
        or evidence["status"] != EvidenceStatus.CURRENT
    ):
        return "changed"
    return "allowed"


def _recipients(project: NotebookProject, owner: Path, citation: dict, grants: list[dict]) -> dict:
    required = {citation["block_id"], citation["evidence_revision"] or citation["file_target"]}
    recipients = []
    for grant in grants:
        if grant["revoked"] or grant["expires"] <= time.time():
            continue
        if "read" not in grant["permissions"] or not required.issubset(grant["targets"]):
            continue
        recipient = {key: grant[key] for key in ("agent_id", "grant_id")}
        try:
            if _check(project, owner, citation, recipient) == "allowed":
                recipients.append(recipient)
        except EvidenceError:
            return {"recipients": []}
        except access.AccessError:
            # A missing dependency or paused recipient does not hide other eligible grants.
            continue
        if len(recipients) == LIMITS.notebook_access_results_max:
            break
    return {"recipients": recipients}


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Owner-only notebook RPC. Rebuild from authoritative records on every open."""
    if action not in (_LIST, _PREVIEW, _OPEN):
        from . import notebook_question_delivery

        return notebook_question_delivery.handle(project, owner, action, params)
    _validate(action, params)
    restricted = {"recipients": []} if action == _LIST else {"status": "restricted"}
    changed = {"recipients": []} if action == _LIST else {"status": "changed"}
    snapshot = project.read()
    try:
        citation = resolve_citation(project, owner, params["citation_id"])
    except ValueError:
        return changed
    # Never infer authority over journals or output files from a grant on a question.
    pinned = citation["kind"] == "pin" and citation.get("evidence_revision")
    single_file = citation["kind"] == "comparison" and citation.get("file_target") and citation.get("file_digest")
    if not pinned and not single_file:
        return restricted
    grants = access.handle(project, owner, "grant/list", {})["grants"]
    if action == _LIST:
        return _recipients(project, owner, citation, grants)

    recipient = {key: params[key] for key in ("agent_id", "grant_id")}
    grant = next((row for row in grants if row["grant_id"] == recipient["grant_id"]), None)
    if grant is None or grant["agent_id"] != recipient["agent_id"]:
        return restricted
    try:
        status = _check(project, owner, citation, recipient)
    except access.AccessError:
        return restricted
    except EvidenceError:
        return changed
    if status != "allowed":
        return {"status": status}
    excerpts = _excerpts(citation)
    if sum(len(line.encode()) for line in excerpts) > LIMITS.notebook_access_text_max:
        return restricted
    digest = _digest(snapshot.project_id, snapshot.revision, citation, grant, excerpts)
    if action == _OPEN and params["approval_digest"] != digest:
        return changed
    try:
        current = resolve_citation(project, owner, params["citation_id"])
    except ValueError:
        return changed
    if citation != current or project.read().revision != snapshot.revision:
        return changed
    # Widening a grant also invalidates the review. Recheck after materialization.
    if grant not in access.handle(project, owner, "grant/list", {})["grants"]:
        return restricted
    try:
        access.check_dispatch(project, owner, recipient["agent_id"], recipient["grant_id"], citation["block_id"])
        if _check(project, owner, current, recipient) != "allowed":
            return changed
    except EvidenceError:
        return changed
    except access.AccessError:
        return restricted
    return {
        "status": "preview" if action == _PREVIEW else "opened",
        **recipient,
        "expires": grant["expires"],
        "approval_digest": digest,
        "outcomes": _outcomes(citation, excerpts),
        "excerpts": excerpts,
    }
