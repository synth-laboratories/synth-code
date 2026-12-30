"""Keep a reviewed source with a notebook question, independently of its verdict."""

from __future__ import annotations

import time
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from .limits_python import LIMITS as PY_LIMITS
from .notebook_project import Block, NotebookProject, Page, ProjectSnapshot
from .notebook_question_exchange import decode_pack, encode_pack, result_pack
from .notebook_question_records import Journal, digest
from .notebook_question_sources import Observation, resolve, threshold

__all__ = ["handle", "resolve_citation"]


def _text(value: object, *, optional: bool = False, limit: int = 4096) -> str:
    if not isinstance(value, str) or len(value.encode()) > limit or "\x00" in value:
        raise ValueError("invalid_question_text")
    if not optional and not value.strip():
        raise ValueError("question_field_required")
    return value


def _block(snapshot: ProjectSnapshot, identifier: str) -> Block:
    for page in snapshot.pages:
        for block in page.blocks:
            if block.id == identifier:
                return block
    raise ValueError("question_block_missing")


def _screen(value: str | None, minimum: str) -> str:
    if value is None:
        return "No comparable result"
    if not minimum:
        return "No minimum"
    measured, limit = Decimal(value), Decimal(minimum)
    rounded = Decimal(format(measured, ".5g"))
    # Avoid displaying a rounded inequality that contradicts the exact comparison.
    if rounded != measured and rounded.compare(limit) == measured.compare(limit):
        value = "≈ " + str(rounded)
    if measured >= limit:
        return f"{value} ≥ {minimum} · included"
    return f"{value} < {minimum} · excluded"


def _details(observation: Observation, minimum: str) -> list[str]:
    lines = list(observation.details)
    if observation.value is not None:
        lines.insert(0, _screen(observation.value, minimum))
    return lines


def _approval(scope: str, action: str, revision: str, data: Any) -> str:
    return digest(["question-review-v1", scope, action, revision, data])


def _require_review(params: dict, expected: str) -> None:
    if params.get("approval_digest") != expected:
        raise ValueError("question_review_changed")


def _with_question(snapshot: ProjectSnapshot, block: Block, change: str) -> tuple[Page, ...]:
    pages = list(snapshot.pages)
    position = next((i for i, page in enumerate(pages) if page.title == "Questions"), None)
    if position is None:
        pages.append(Page("qp-" + change, "Questions", (block,)))
    else:
        page = pages[position]
        pages[position] = replace(page, blocks=(*page.blocks, block))
    return tuple(pages)


def _new_block(project: NotebookProject, snapshot: ProjectSnapshot, block: Block, change: str) -> str:
    """The notebook change receipt covers interruption before storing the private link."""
    notes = NotebookProject.open(project.notebook_root)
    pages = _with_question(snapshot, block, change)
    if change in notes.draft_ids():
        draft = notes.read_draft(change)
        if (
            draft.base_revision != snapshot.revision
            or draft.candidate.pages != pages
            or draft.candidate.title != snapshot.title
        ):
            raise ValueError("question_review_changed")
        return notes.commit_draft(change).revision
    return project.save(snapshot.revision, title=snapshot.title, pages=pages, change_id=change).revision


def _capture(project: NotebookProject, owner: Path, journal: Journal, action: str, params: dict) -> dict:
    saving = action == "keep"
    request = {k: v for k, v in params.items() if k != "approval_digest"}
    if set(request) - {"source", "reason", "open_check", "author", "minimum", "block_id", "new_question"}:
        raise ValueError("invalid_question_capture")
    new = "new_question" in request
    if new == ("block_id" in request):
        raise ValueError("choose_one_question")
    snapshot = project.read()
    committed = None
    if saving:
        approval = _text(params.get("approval_digest"), limit=PY_LIMITS.question_approval_chars)
        existing = journal.heads("citation", approval)
        if existing:
            if existing[0]["request_digest"] != digest(request):
                raise ValueError("question_review_changed")
            return {"citation_id": approval, "block_id": existing[0]["citation"]["block_id"]}
        if new:
            change = NotebookProject.open(project.notebook_root).change(approval)
            if change is None:
                raise ValueError("question_save_uncertain")
            if change.made:
                if change.revision != snapshot.revision or not change.before:
                    raise ValueError("question_review_changed")
                committed = change
                snapshot = project.revision(change.before)
    if new:
        title = _text(request["new_question"])
        block = Block("q-" + digest([snapshot.revision, title]), title, metadata='{"question":{}}')
    else:
        block = _block(snapshot, _text(request["block_id"], limit=PY_LIMITS.question_block_chars))
    source = request.get("source")
    observation = resolve(project, owner, source, live=False)
    minimum = threshold(request.get("minimum", ""))
    if minimum and observation.value is None:
        raise ValueError("question_minimum_needs_result")
    citation = {
        **asdict(observation),
        "source_block_id": observation.source_block_id or block.id,
        "revision": snapshot.revision,
        "block_id": block.id,
        "question": _text(block.text),
        "kind": source["kind"],
        "author": _text(request.get("author"), limit=PY_LIMITS.question_author_chars),
        "open_check": _text(request.get("open_check", ""), optional=True),
        "reason": _text(request.get("reason", ""), optional=True),
        "minimum": minimum,
        "details": _details(observation, minimum),
        "available": True,
        "detached": False,
    }
    approval = _approval(journal.scope, "keep", snapshot.revision, [request, citation])
    citation["citation_id"] = approval
    if not saving:
        return {"approval_digest": approval, "citation": citation}
    _require_review(params, approval)
    if committed:
        after = project.read()
        if (
            committed.added_block_id != block.id
            or after.title != snapshot.title
            or after.pages != _with_question(snapshot, block, approval)
        ):
            raise ValueError("question_review_changed")
        citation["revision"] = committed.revision
    elif new:
        citation["revision"] = _new_block(project, snapshot, block, approval)
    if project.read().revision != citation["revision"]:
        raise ValueError("question_review_changed")
    citation["saved_at"] = time.time_ns() // 1_000_000
    journal.append(
        "citation",
        approval,
        {
            "citation": citation,
            "request_digest": digest(request),
            "source": source,
            "block_digest": digest(asdict(block)),
            "minimum": minimum,
            "rule_reason": "",
        },
    )
    return {"citation_id": approval, "block_id": block.id}


def _open(project: NotebookProject, owner: Path, record: dict) -> dict:
    c = {**record["citation"], "version": record["version"], "detached": record.get("detached", False)}
    try:
        block = _block(project.read(), c["block_id"])
        current = resolve(project, owner, record["source"], live=True)
    except (ValueError, OSError):
        return {
            "citation": {
                "citation_id": c["citation_id"],
                "version": record["version"],
                "available": False,
                "stale": True,
                "detached": c["detached"],
            },
            "changes": ["Source unavailable"],
            "current_summary": "",
            "current_details": [],
            "current_minimum": "",
        }
    changes = []
    changed = current.source_revision != c["source_revision"]
    if digest(asdict(block)) != record["block_digest"]:
        changes.append("Question or assumptions changed")
    if current.stale:
        changes.append("Source or inputs changed")
    if changed:
        changes.append("Observation revised" if current.value != c["value"] else "Source revision changed")
    c["stale"] = bool(changes)
    if record["minimum"] != c["minimum"]:
        changes.append(f"Minimum {c['minimum'] or 'unset'} → {record['minimum'] or 'unset'}")
        if not changed:
            changes.append("Measurement unchanged")
    details = _details(current, record["minimum"])
    if record.get("rule_approval"):
        details.append("Reason · " + (record["rule_reason"] or "Unrecorded"))
    return {
        "citation": c,
        "current_summary": current.summary,
        "current_value": current.value,
        "current_details": details,
        "current_question": block.text,
        "current_minimum": record["minimum"],
        "changes": changes,
    }


def resolve_citation(project: NotebookProject, owner: Path, citation_id: str) -> dict:
    record = Journal(project, owner).read("citation", citation_id)
    review = _open(project, owner, record)
    citation = review["citation"]
    if citation["detached"] or not citation["available"]:
        raise ValueError("question_citation_unavailable")
    if record.get("rule_approval"):
        citation["review"] = [
            review["current_details"][0],
            *review["changes"],
            "Reason · " + (record["rule_reason"] or "Unrecorded"),
        ]
    return citation


def _history(project: NotebookProject, owner: Path, journal: Journal, params: dict) -> dict:
    record = journal.read("citation", params.get("citation_id"))
    citation = _open(project, owner, record)["citation"]
    if not citation["available"]:
        raise ValueError("question_citation_unavailable")
    events = list(citation["trace"])
    # An old result without a recorded arrival never acquires an earlier score by inference.
    for version in journal.history(citation["citation_id"], record["version"]):
        if version["version"] == 1:
            events.append(
                {
                    "at": citation["saved_at"],
                    "label": "As cited",
                    "details": [
                        citation["summary"],
                        *citation["details"],
                        "Reason · " + (citation["reason"] or "Unrecorded"),
                    ],
                }
            )
            continue
        details = [_screen(citation["value"], version["minimum"])] if citation["value"] is not None else []
        if version["event"] == "Minimum reviewed":
            details.append("Reason · " + (version["rule_reason"] or "Unrecorded"))
        events.append({"at": version["updated_at"], "label": version["event"], "details": details})
    return {"events": events}


def _rule(project: NotebookProject, owner: Path, journal: Journal, action: str, params: dict) -> dict:
    record = journal.read("citation", params.get("citation_id"))
    citation = _open(project, owner, record)["citation"]
    if not citation["available"] or citation["detached"] or citation["stale"] or citation["value"] is None:
        raise ValueError("question_rule_unavailable")
    minimum = threshold(params.get("minimum"))
    reason = _text(params.get("reason", ""), optional=True)
    if (
        action == "rule"
        and record.get("event") == "Minimum reviewed"
        and params.get("approval_digest") == record["rule_approval"]
        and minimum == record["minimum"]
        and reason == record["rule_reason"]
    ):
        return {"changes": record["rule_changes"]}
    original = _screen(citation["value"], record["minimum"])
    proposed = _screen(citation["value"], minimum)
    changes = [f"{original} → {proposed}", "Measurement unchanged"]
    approval = _approval(journal.scope, "rule", project.read().revision, [citation, minimum, reason])
    if action == "rule_preview":
        return {"changes": changes, "approval_digest": approval}
    _require_review(params, approval)
    record.update(
        minimum=minimum,
        rule_reason=reason,
        rule_changes=changes,
        rule_approval=approval,
        event="Minimum reviewed",
        updated_at=time.time_ns() // 1_000_000,
    )
    journal.append("citation", citation["citation_id"], record)
    return {"changes": changes}


def _placement(project: NotebookProject, owner: Path, journal: Journal, action: str, params: dict) -> dict:
    record = journal.read("citation", params.get("citation_id"))
    detached = action == "detach"
    if not detached and not _open(project, owner, record)["citation"]["available"]:
        raise ValueError("question_citation_unavailable")
    if record.get("detached", False) != detached:
        record.update(
            detached=detached, event="Detached" if detached else "Restored", updated_at=time.time_ns() // 1_000_000
        )
        journal.append("citation", params["citation_id"], record)
    return {"detached": detached}


def _exchange(project: NotebookProject, owner: Path, journal: Journal, action: str, params: dict) -> dict:
    snapshot = project.read()
    if action == "link":
        if set(params) != {"id", "citation_id"}:
            raise ValueError("invalid_question_link")
        record = journal.read("copy", params.get("id"))
        identifier = params["citation_id"]
        if identifier is not None:
            citation = resolve_citation(project, owner, identifier)
            if citation["stale"]:
                raise ValueError("question_source_changed")
            if citation["question"] != record["pack"]["question"]:
                raise ValueError("question_mismatch")
        if record["citation_id"] != identifier:
            record["citation_id"] = identifier
            journal.append("copy", record["id"], record)
        return {"id": record["id"], "citation_id": identifier}
    version = None
    if action == "import":
        pack = decode_pack(params.get("text"), snapshot.project_id, "passage")
    else:
        c = resolve_citation(project, owner, params.get("citation_id"))
        if c["stale"] or c["measured_delta"] is None:
            raise ValueError("question_export_unavailable")
        version = [c["citation_id"], c["version"]]
        pack = result_pack(
            snapshot.project_id,
            c["question"],
            c["open_check"],
            revision=c["source_revision"],
            run_id=c["run_id"],
            attempt_id=c["attempt_id"],
            author=c["author"],
            # A rate and its measured numerator are descriptions of the same trial.
            value=c["measured_delta"],
            unit="score delta",
        )
    text = encode_pack(pack)
    approval = _approval(journal.scope, action, snapshot.revision, [version, text])
    if "approval_digest" not in params and "allow_copy" not in params:
        return {"pack": pack, "approval_digest": approval}
    _require_review(params, approval)
    if params.get("allow_copy") is not True:
        raise ValueError("question_copy_not_approved")
    if action == "export":
        return {"pack": pack, "text": text, "approval_digest": approval}
    identifier = digest(["local-passage-v1", journal.scope, pack["id"]])
    prior = journal.heads("copy", identifier)
    if not prior:
        journal.append("copy", identifier, {"id": identifier, "pack": pack, "citation_id": None})
    elif prior[0]["pack"] != pack:
        raise ValueError("question_copy_changed")
    return {"id": identifier}


def _list(project: NotebookProject, owner: Path, journal: Journal) -> dict:
    snapshot = project.read()
    questions = [
        {"block_id": b.id, "question": b.text[:PY_LIMITS.question_preview_chars]}
        for page in snapshot.pages
        for b in page.blocks
        if b.text.strip() and len(b.text.encode()) <= 4096
    ]
    citations = []
    for record in journal.heads("citation"):
        citation = _open(project, owner, record)["citation"]
        citation.pop("details", None)
        citation.pop("trace", None)
        citations.append(citation)
    return {
        "project_id": snapshot.project_id,
        "revision": snapshot.revision,
        "questions": questions,
        "citations": citations,
        "copies": journal.heads("copy"),
    }


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    if action.startswith("question_handoff_"):
        from . import notebook_question_handoff

        return notebook_question_handoff.handle(project, owner, action, params)
    journal = Journal(project, owner)
    match action:
        case "list":
            return _list(project, owner, journal)
        case "preview" | "keep":
            return _capture(project, owner, journal, action, params)
        case "open":
            return _open(project, owner, journal.read("citation", params.get("citation_id")))
        case "history":
            return _history(project, owner, journal, params)
        case "detach" | "restore":
            return _placement(project, owner, journal, action, params)
        case "rule_preview" | "rule":
            return _rule(project, owner, journal, action, params)
        case "export" | "import" | "link":
            return _exchange(project, owner, journal, action, params)
        case _:
            raise ValueError("unknown_question_action")
