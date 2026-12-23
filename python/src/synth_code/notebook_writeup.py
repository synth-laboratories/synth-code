"""Turn a research record into a write-up, keep it current, and hand it over (SUB-315).

``writeup/*`` is the one door for every client. A read never writes. A write names the draft the
person looked at, so a record that moved in between is refused instead of written unseen.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import notebook_handoff as handoff
from . import notebook_theory as theory
from .limits import LIMITS
from .notebook_evidence import EvidencePin, EvidenceStore
from .notebook_project import NotebookProject, Page
from .notebook_theory_graph import project_dependency_graph
from .notebook_workspace import CodeFolder
from .notebook_writeup_against import SUPPORTING, pinned_against
from .notebook_writeup_check import Finding, FindingCode, check_page, owner_names
from .notebook_writeup_draft import Draft, HeldBack, ProofLine, Sentence, compose
from .notebook_writeup_evidence import CitedFiles, hold_words
from .notebook_writeup_page import (
    Change,
    changes,
    create_page,
    marks,
    missing_against,
    page_draft_question,
    pin_sources,
    update_page,
    writeup_page,
    writeup_pages,
)
from .notebook_writeup_record import Record, WriteupError, WriteupErrorCode, read_record
from .notebook_writeup_review import Review, load_review, packet
from .notebook_writeup_tables import proof_table, result_table
from .notebook_writeup_tex import left_out_lines, page_tables, paper_path, render_tex, write_paper

__all__ = ("ReviewRequest", "handle", "review_request")

Project = NotebookProject | CodeFolder

_LEAN_VERSION = re.compile(r"version (\d+\.\d+\.\d+[\w.-]*)")
_MAX_TEXT = LIMITS.notebook_writeup_text_chars_max
_MAX_ITEMS = LIMITS.notebook_writeup_items_max
# A person may share these knowingly: the export carries the cited files with it.
_ACCEPTABLE = frozenset({
    FindingCode.SOURCE_UNPUBLISHED, FindingCode.PUBLICATION_UNKNOWN, FindingCode.LICENCE_MISSING,
    FindingCode.NUMBER_NOT_NAMED, FindingCode.CONTRARY_NOT_ON_PAGE,
})


def _invalid(cause: str) -> WriteupError:
    return WriteupError(WriteupErrorCode.REQUEST_INVALID, "request", cause)


def _fields(params: Mapping[str, Any], required: set[str], optional: set[str] = frozenset()) -> None:
    if not required <= params.keys() or params.keys() - required - optional:
        raise _invalid("unexpected or missing fields")


def _text(params: Mapping[str, Any], key: str, default: str | None = None) -> str:
    value = params.get(key, default)
    if not isinstance(value, str) or len(value) > _MAX_TEXT or "\x00" in value or "\n" in value:
        raise _invalid(f"{key} is one line of text")
    return value


def _texts(params: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = params.get(key, [])
    if not isinstance(value, list) or len(value) > _MAX_ITEMS:
        raise _invalid(f"{key} is a list")
    return tuple(_text({"item": item}, "item") for item in value)


def _question(params: Mapping[str, Any]) -> str | None:
    return None if params.get("question_id") is None else _text(params, "question_id")


def _checks(project: Project, owner: Path) -> dict[tuple[str, str], tuple[str, tuple[str, ...]]]:
    """The Lean version and the axioms of each declaration that Lean checked as it stands on disk now."""
    receipts = theory.handle(project, owner, "list", {})["receipts"]
    found = {}
    for receipt in sorted(receipts, key=lambda item: str(item["created_at"])):
        target, version = receipt["preview"]["target"], _LEAN_VERSION.search(receipt["compiler_version"] or "")
        key = (target["file"], target["name"])
        found.pop(key, None)
        if receipt["status"] == "checked" and not receipt["sources_changed"] and version:
            found[key] = (version[1], tuple(receipt["axioms"]))
    return found


def _proofs(project: Project, owner: Path, record: Record) -> tuple[ProofLine, ...]:
    if not any(
        citation.artifact_ref.endswith(".lean") for item in record.entries for citation in item.entry.citations
    ):
        return ()
    checks = _checks(project, owner)
    return tuple(
        ProofLine(found["name"], found["file"], found["line"], found["proof_state"], tuple(found["via"] or ()),
                  found["statement"], *checks.get((found["file"], found["name"]), ()))
        for found in project_dependency_graph(project)["declarations"]
    )


def _draft(project: Project, owner: Path, question_id: str | None) -> Draft:
    return _composed(project, owner, read_record(project.root, owner), CitedFiles(project.root), question_id)


def _composed(
    project: Project, owner: Path, record: Record, files: CitedFiles, question_id: str | None
) -> Draft:
    return compose(record, files, _proofs(project, owner, record), pinned_against(project), question_id)


@dataclass(frozen=True, slots=True)
class ReviewRequest:
    """One exact draft, and what Advisor is shown of it."""

    project_id: str
    draft: Draft
    packet: dict[str, object]


def review_request(project: Project, owner: Path, question_id: str | None = None) -> ReviewRequest:
    record, files = read_record(project.root, owner), CitedFiles(project.root)
    draft = _composed(project, owner, record, files, question_id)
    return ReviewRequest(project.read().project_id, draft, packet(draft, record, files))


def _review(project: Project, owner: Path, draft: Draft) -> Review:
    return load_review(owner, project.read().project_id, draft.digest)


def _page_draft(project: Project, owner: Path, params: Mapping[str, Any]) -> tuple[Page, Draft]:
    page = writeup_page(project.read(), _text(params, "page_id"))
    return page, _draft(project, owner, page_draft_question(page))


def _pins(project: Project, page: Page) -> tuple[EvidencePin, ...]:
    """What the sentences rest on. A pin against one of them is a sentence of its own."""
    ids = {block.id for block in page.blocks}
    latest = {pin.evidence_id: pin for pin in EvidenceStore(project).pins()}
    return tuple(pin for pin in latest.values() if pin.block_id in ids and not pin.withdrawn
                 and pin.relation == SUPPORTING)


def _sentence(sentence: Sentence) -> dict[str, Any]:
    return {
        "id": sentence.id, "section": str(sentence.section), "text": sentence.text,
        "entry_ids": list(sentence.entry_ids), "notebook_block": sentence.notebook_block, "sources": [asdict(source) for source in sentence.sources],
        "numbers": [
            {
                "text": item.number.text, "path": item.fact.path, "where": item.place,
                "how": item.fact.kind.name.lower(), "checked": item.checked,
            }
            for item in sentence.numbers if item.fact is not None
        ],
    }


def _held(item: HeldBack) -> dict[str, Any]:
    return {**asdict(item), "reason": str(item.reason), "why": hold_words(item.reason)}


def _tables(sentences: Sequence[Sentence]) -> list[dict[str, Any]]:
    """The tables a page made from these sentences would have."""
    found = (
        result_table([item.measure for item in sentences if item.measure is not None]),
        proof_table([item.proof for item in sentences if item.proof is not None]),
    )
    return [table.wire() for table in found if table is not None]


def _view(draft: Draft, review: Review) -> dict[str, Any]:
    return {
        "review": review.wire(),
        "digest": draft.digest, "title": draft.title, "question_id": draft.question_id,
        "record_revision": draft.record_revision,
        "sentences": [_sentence(sentence) for sentence in draft.sentences],
        "tables": _tables(draft.sentences),
        "left_out": [_held(item) for item in draft.held],
    }


def _change(change: Change) -> dict[str, Any]:
    return {
        "kind": str(change.kind), "sentence_id": change.sentence_id, "block_id": change.block_id,
        "edited": change.edited, "page_text": change.page_text, "draft_text": change.draft_text,
        "new_text": change.new_text, "difference": [list(run) for run in change.difference],
        "left_out": None if change.held is None else _held(change.held),
    }


def _status(project: Project, owner: Path) -> dict[str, Any]:
    try:
        record = read_record(project.root, owner)
    except WriteupError as exc:
        if exc.code is WriteupErrorCode.RECORD_ABSENT:
            return {"state": "no_record"}
        raise
    return {
        "state": "ready", "record_revision": record.revision, "entries": len(record.entries),
        "questions": [{"id": item.id, "title": item.entry.title} for item in record.questions()],
        "pages": [{"id": page.id, "title": page.title} for page in writeup_pages(project.read())],
    }


def _create(project: Project, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    draft = _draft(project, owner, _question(params))
    if _text(params, "digest") != draft.digest:
        raise WriteupError(WriteupErrorCode.REVIEW_CHANGED, "create", "the record or a file changed")
    page = create_page(project, draft, project.read().revision)
    pin_sources(project, page, draft)
    return _open(project, owner, page, draft)


def _open(project: Project, owner: Path, page: Page, draft: Draft) -> dict[str, Any]:
    pins = _pins(project, page)
    marked = {mark.block.id: mark for mark in marks(page)}
    rows = []
    for block in page.blocks:
        mark = marked.get(block.id)
        rows.append({
            "block_id": block.id, "text": block.text,
            "kind": "own" if mark is None else "sentence" if mark.sentence_id else "heading",
            "section": None if mark is None else mark.section,
            "sentence_id": mark.sentence_id if mark is not None and mark.sentence_id else None,
            "edited": mark is not None and mark.edited,
            "evidence": [
                {
                    "revision": pin.revision, "path": pin.source_path, "run_id": pin.run_id,
                    "sha256": pin.source_digest, "places": pin.locator,
                }
                for pin in pins if pin.block_id == block.id
            ],
        })
    return {
        "page_id": page.id, "title": page.title, "digest": draft.digest, "blocks": rows,
        # Whoever asks Advisor to read this page's draft names the question the page was made for.
        "question_id": page_draft_question(page),
        "review": _review(project, owner, draft).wire(),
        "tables": [table.wire() for table in page_tables(marked.values())],
        "changes": [_change(change) for change in changes(page, draft)],
        # A new sentence is offered above. One that was taken out is named here.
        "left_out": [_held(item) for item in (*missing_against(page, draft, offered=True), *draft.held)],
        "revision": project.read().revision,
    }


def _update(project: Project, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    page, draft = _page_draft(project, owner, params)
    if _text(params, "digest") != draft.digest:
        raise WriteupError(WriteupErrorCode.REVIEW_CHANGED, "update", "the record or a file changed")
    page = update_page(
        project, page.id, draft, project.read().revision, _texts(params, "accept"), _texts(params, "keep")
    )
    pin_sources(project, page, draft)
    return _open(project, owner, page, draft)


def _paper_left_out(page: Page, draft: Draft) -> tuple[str, ...]:
    """What the paper says it leaves out: contrary evidence that is not on its page, then the claims."""
    return left_out_lines((*missing_against(page, draft), *draft.held))


def _latex(project: Project, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    page, draft = _page_draft(project, owner, params)
    text = render_tex(
        page, _pins(project, page), authors=_texts(params, "authors"), rights=_text(params, "rights", ""),
        left_out=_paper_left_out(page, draft),
    )
    return {"path": write_paper(project.root, paper_path(page), text), "text": text}


def _findings(
    project: Project, owner: Path, params: Mapping[str, Any], names: Sequence[str]
) -> tuple[Page, tuple[Finding, ...]]:
    page, draft = _page_draft(project, owner, params)
    return page, check_page(
        project, owner, page, _pins(project, page), changes(page, draft), missing_against(page, draft),
        names=names, rights=_text(params, "rights", ""), printed=_paper_left_out(page, draft),
    )


def _names(params: Mapping[str, Any]) -> tuple[str, ...]:
    """The owner of this Mac is always checked; the researcher can add collaborators."""
    return tuple(name for name in dict.fromkeys((*owner_names(), *_texts(params, "names"))) if name.strip())


def _unstated_rights(findings: Sequence[Finding]) -> str:
    """The package needs a statement, and an unknown licence is said as one."""
    if any(item.code is FindingCode.LICENCE_MISSING for item in findings):
        return "No licence given"
    return "See the licence file of the source folder"


def _export(project: Project, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    accepted = set(_texts(params, "accepted"))
    if not accepted <= {str(code) for code in _ACCEPTABLE}:
        raise _invalid("this finding cannot be accepted")
    authors, rights = _texts(params, "authors"), _text(params, "rights", "").strip()
    if not any(author.strip() for author in authors):
        raise WriteupError(WriteupErrorCode.AUTHOR_MISSING, "export", "a shared write-up names its authors")
    page, findings = _findings(project, owner, params, _names(params))
    open_findings = [item for item in findings if str(item.code) not in accepted]
    if open_findings:
        raise WriteupError(WriteupErrorCode.NOT_READY, "export", f"{len(open_findings)} open findings")
    destination = params["destination"]
    if not isinstance(destination, str) or not Path(destination).is_absolute():
        raise _invalid("destination is an absolute path")
    pins = _pins(project, page)
    preview = handoff.handle(project, owner, "preview", {
        "title": page.title, "authors": list(authors), "rights": rights or _unstated_rights(findings),
        "block_ids": [block.id for block in page.blocks], "file_paths": [],
        "evidence_revisions": [pin.revision for pin in pins],
    })
    if not preview["ready"]:
        raise WriteupError(
            WriteupErrorCode.NOT_READY, "package", ", ".join(sorted({issue["code"] for issue in preview["issues"]}))
        )
    done = handoff.handle(project, owner, "export", {"token": preview["token"], "destination": destination})
    return {**done, "claims": len(preview["manifest"]["claims"]), "files": len(preview["files"])}


def handle(project: Project, owner: Path, action: str, params: dict[str, Any]) -> dict[str, Any]:
    match action:
        case "status":
            _fields(params, set())
            return _status(project, owner)
        case "preview":
            _fields(params, set(), {"question_id"})
            draft = _draft(project, owner, _question(params))
            return _view(draft, _review(project, owner, draft))
        case "create":
            _fields(params, {"digest"}, {"question_id"})
            return _create(project, owner, params)
        case "open":
            _fields(params, {"page_id"})
            return _open(project, owner, *_page_draft(project, owner, params))
        case "update":
            _fields(params, {"page_id", "digest"}, {"accept", "keep"})
            return _update(project, owner, params)
        case "latex":
            _fields(params, {"page_id"}, {"authors", "rights"})
            return _latex(project, owner, params)
        case "check":
            _fields(params, {"page_id"}, {"names", "rights"})
            _, findings = _findings(project, owner, params, _names(params))
            rows = [{**asdict(item), "code": str(item.code)} for item in findings]
            return {"ready": not findings, "findings": rows}
        case "export":
            _fields(params, {"page_id", "destination"}, {"authors", "rights", "names", "accepted"})
            return _export(project, owner, params)
        case _:
            raise _invalid("unknown write-up action")
