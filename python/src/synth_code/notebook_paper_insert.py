"""Direct block, claim, and evidence insertion into TeX files with provenance (§9.2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .math_macros import NO_MACROS, manuscript_scope
from .notebook_evidence import EvidenceError, EvidencePin, EvidenceStatus, EvidenceStore
from .notebook_links import plain_annotation
from .notebook_page_blocks import holds_blocks
from .notebook_page_macros import missing_macros
from .notebook_paper import (
    PaperError,
    decode,
    digest,
    edit,
    edit_preview,
    macro_sources,
    read_file,
    relative,
    require_id,
    section_titles,
)
from .notebook_paper_blocks import block_tex, figure_lines, tex_words, validate_figure_path
from .notebook_paper_evidence import _figure_asset, passage_limits
from .notebook_paper_marks import SourceKind, source_mark
from .notebook_paper_scope import PassageScope, passage_scope, relation_review
from .notebook_project import NotebookProject, ProjectSnapshot
from .notebook_theory_epistemic import claim_block

__all__ = ["insert_apply", "insert_preview", "validate_figure_path"]

def _insert_into_tex(
    text: str, snippet: str, *, section: str | None = None, line: int | None = None
) -> tuple[str, int]:
    crlf = "\r\n" in text and not re.search(r"(^|[^\r])\n", text)
    normalized = text.replace("\r\n", "\n")
    lines = normalized.splitlines()
    block_lines = snippet.strip().split("\n")  # Another separator is a piece of the code it stands in.
    if section is not None and line is not None:
        raise PaperError("specify either section or line, not both")
    if section is not None:
        if (
            not isinstance(section, str)
            or not section.strip()
            or any(c in section for c in "\r\n\0")
        ):
            raise PaperError("invalid target section")
        headings = list(section_titles(normalized.encode("utf-8")))
        idx = next(
            (i for i, (_, title) in enumerate(headings) if title.strip() == section.strip()),
            None,
        )
        if idx is None:
            raise PaperError(f"unknown target section: {section}")
        next_line = headings[idx + 1][0] - 1 if idx + 1 < len(headings) else len(lines)
        end_doc = next(
            (i for i in range(headings[idx][0], next_line) if "\\end{document}" in lines[i]),
            None,
        )
        insert_at = end_doc if end_doc is not None else next_line
    elif line is not None:
        if type(line) is not int or not 0 <= line <= len(lines):
            raise PaperError("insertion line out of range")
        insert_at = line
    else:
        end_doc = next(
            (i for i in range(len(lines) - 1, -1, -1) if "\\end{document}" in lines[i]),
            None,
        )
        insert_at = end_doc if end_doc is not None else len(lines)

    out = list(lines[:insert_at])
    if out and out[-1].strip():
        out.append("")
    insertion_line = len(out) + 1
    out.extend(block_lines)
    after = lines[insert_at:]
    if after and after[0].strip():
        out.append("")
    out.extend(after)
    result = "\n".join(out) + ("\n" if normalized.endswith("\n") or not normalized else "")
    return (result.replace("\n", "\r\n") if crlf else result), insertion_line


@dataclass(frozen=True, slots=True)
class _Pinned:
    pin: EvidencePin
    status: EvidenceStatus


@dataclass(frozen=True, slots=True)
class _Target:
    """The claim to insert. It is the chosen block, or the claim of the chosen evidence."""

    snapshot: ProjectSnapshot
    claim_id: str
    text: str
    # What the request chose. None when it named the evidence alone.
    block_id: str | None
    evidence: _Pinned | None


def _named(params: dict[str, Any], key: str) -> str | None:
    value = params.get(key)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise PaperError(f"invalid {key}")
    return value


def _chosen_pin(pins: tuple[EvidencePin, ...], revision: str | None, evidence_id: str | None) -> EvidencePin | None:
    """The evidence that the request names, or None when it names none."""
    if revision is not None:
        pin = next((pin for pin in pins if pin.revision == revision), None)
        if pin is None:
            raise PaperError("unknown evidence revision")
        return pin
    if evidence_id is None:
        return None
    pin = next((pin for pin in reversed(pins) if pin.evidence_id == evidence_id), None)
    if pin is None:
        raise PaperError("unknown evidence identifier")
    return pin


def _resolve_target(project: NotebookProject, params: dict[str, Any]) -> _Target:
    snapshot = project.read()
    if not any(
        isinstance(value, str) and value.strip()
        for value in map(params.get, ("block_id", "evidence_revision", "evidence_id"))
    ):
        raise PaperError("select a block or evidence item")
    block_id = _named(params, "block_id")
    block = claim_block(snapshot, block_id)
    if block_id is not None and block is None:
        raise PaperError("unknown notebook block")
    revision, evidence_id = _named(params, "evidence_revision"), _named(params, "evidence_id")
    try:
        store = EvidenceStore(project)
        pins = store.pins()
        pin = _chosen_pin(pins, revision, evidence_id)
        if pin is None and block is not None:
            pin = next((pin for pin in reversed(pins) if pin.block_id == block.id and not pin.withdrawn), None)
        evidence = _Pinned(pin, store.status(pin)) if pin is not None else None
    except EvidenceError as exc:
        raise PaperError("evidence store unavailable") from exc
    if evidence is not None and evidence.status is EvidenceStatus.WITHDRAWN:
        raise PaperError("withdrawn evidence cannot be inserted")
    if block is not None:
        return _Target(snapshot, block.id, block.text, block.id, evidence)
    if evidence is None:
        raise PaperError("select a block or evidence item")
    return _Target(snapshot, evidence.pin.block_id, evidence.pin.claim, None, evidence)


def _undefined_macros(project: NotebookProject, target: _Target) -> list[str]:
    """The macros of its page that the claim needs and the paper does not have."""
    page = next((page for page in target.snapshot.pages if any(one.id == target.claim_id for one in page.blocks)), None)
    lines = [block.text for block in page.blocks] if page is not None else []
    if not (used := missing_macros(target.text, lines, NO_MACROS)):
        return []
    try:
        paper = manuscript_scope(tuple(source["text"] for source in macro_sources(project)))
    except PaperError as error:
        return [f"Macros of the paper could not be read, and the text uses {', '.join(used)}: {error}"]
    missing = missing_macros(target.text, lines, paper)
    return [f"Macro {name} is not defined in the paper" for name in missing]


def _provenance(target: _Target, scope: PassageScope) -> tuple[str, str, list[str]]:
    """The comment that names the source, the citation, and what a person still has to look at."""
    if target.evidence is None:
        project_rev = target.snapshot.revision
        return source_mark(SourceKind.BLOCK, target.claim_id, project_rev), "", ["No pinned evidence"]
    pin, status = target.evidence.pin, target.evidence.status
    reasons: list[str] = []
    if status is not EvidenceStatus.CURRENT:
        reasons.append(f"Evidence is {status}")
    if not scope.evidence[pin.revision].assessed:
        reasons.append("Scope requires human review")
    if reason := relation_review(pin):
        reasons.append(reason)
    tag = source_mark(SourceKind.EVIDENCE, pin.evidence_id, pin.revision)
    return tag, r"~\cite{ev:" + require_id(pin.revision) + "}", reasons


def _outcome(target: _Target) -> str:
    """What the evidence found, when it says more than the block."""
    if target.evidence is None or target.evidence.pin.method == "reviewed static cell figure":
        return ""
    outcome = plain_annotation(target.evidence.pin.outcome).strip()
    return "" if outcome == plain_annotation(target.text).strip() else outcome.rstrip(".")


def _passage(project: NotebookProject, target: _Target, cite: str, label: str) -> list[str]:
    """A block with code, a table or an image, as it is written."""
    outcome = _outcome(target)
    lines = block_tex(project, target.text, label=label, cite="" if outcome else cite)
    return [*lines, tex_words(f"({outcome}).") + cite] if outcome else lines


def _sentence(target: _Target, caption: str | None) -> str:
    if caption is not None and caption.strip():
        return plain_annotation(caption.strip())
    said = plain_annotation(target.text).strip()
    if caption is None and (outcome := _outcome(target)):
        return f"{said.rstrip('.')} ({outcome})."
    return said


def insert_preview(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    """Prepare a reviewed, provenance-anchored TeX insertion without mutating disk."""
    path = relative(params.get("path", ""))
    if not path.lower().endswith(".tex"):
        raise PaperError("insertion target must be a .tex file")
    mode = params.get("mode", "auto")
    if mode not in {"auto", "citation", "figure"}:
        raise PaperError("unknown insertion mode")
    caption = params.get("caption")
    if caption is not None and (
        not isinstance(caption, str) or "\0" in caption or len(caption) > 2048
    ):
        raise PaperError("invalid insertion caption")
    target = _resolve_target(project, params)
    pin = target.evidence.pin if target.evidence is not None else None
    scope = passage_scope(target.snapshot, target.claim_id, () if pin is None else (pin,))

    explicit_fig = params.get("figure_path")
    figure: dict[str, Any] | None = None
    if explicit_fig is not None:
        safe_fig = validate_figure_path(project, explicit_fig)
        raw_fig = read_file(project, safe_fig)
        default_cap = caption.strip() if caption is not None and caption.strip() else plain_annotation(target.text)
        figure = {"path": safe_fig, "sha256": digest(raw_fig), "caption": default_cap}
    elif pin is not None:
        asset = _figure_asset(pin)
        if asset is not None:
            validate_figure_path(project, asset["path"])
            figure = asset
    if mode == "figure" and figure is None:
        raise PaperError("no figure asset available for insertion")

    provenance_tag, cite, review_reasons = _provenance(target, scope)
    review_reasons += _undefined_macros(project, target)
    shown = None if mode == "citation" else figure
    label = pin.revision[:12] if pin is not None else require_id(target.claim_id)[:12]
    if shown is not None:
        words = (caption if caption is not None else str(shown["caption"])).strip() or target.text
        body = figure_lines(shown["path"], words, cite, label)
    elif (caption is None or not caption.strip()) and holds_blocks(target.text):
        body = _passage(project, target, cite, label)
    else:
        body = [tex_words(_sentence(target, caption)) + cite]
    snippet = "\n".join([provenance_tag, *body, *passage_limits(scope, pin)])

    before_text = decode(read_file(project, path))
    after_text, insertion_line = _insert_into_tex(
        before_text, snippet, section=params.get("section"), line=params.get("line")
    )
    edit_req: dict[str, Any] = {"path": path, "text": after_text}
    if "base_digest" in params:
        edit_req["base_digest"] = params["base_digest"]
    preview = edit_preview(project, edit_req)
    return {
        **preview,
        "section": params.get("section"),
        "insertion_line": insertion_line,
        "provenance_tag": provenance_tag,
        "snippet": snippet,
        "mode": "figure" if shown is not None else "citation",
        "block_id": target.block_id,
        "evidence_id": pin.evidence_id if pin is not None else None,
        "evidence_revision": pin.revision if pin is not None else None,
        "evidence_status": target.evidence.status.value if target.evidence is not None else None,
        "figure": figure,
        "scope": scope.wire(),
        "review_required": bool(review_reasons),
        "review_reasons": review_reasons,
    }


def insert_apply(project: NotebookProject, state: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Apply a previously reviewed insertion with strict approval-digest fencing."""
    preview = insert_preview(project, params)
    if preview["approval_digest"] != params.get("approval_digest"):
        raise PaperError("stale insertion preview")
    applied = edit(
        project,
        state,
        {
            "path": preview["path"],
            "text": preview["after_text"],
            "base_digest": preview["before"],
            "approval_digest": preview["approval_digest"],
        },
    )
    return {
        **applied,
        "insertion_line": preview["insertion_line"],
        "provenance_tag": preview["provenance_tag"],
    }
