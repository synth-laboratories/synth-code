"""Direct block, claim, and evidence insertion into TeX files with provenance (§9.2)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any

from .notebook_evidence import EvidenceError, EvidencePin, EvidenceStatus, EvidenceStore
from .notebook_links import plain_annotation
from .notebook_paper import (
    PaperError,
    decode,
    digest,
    edit,
    edit_preview,
    read_file,
    relative,
    require_id,
    section_titles,
)
from .notebook_paper_evidence import _GRAPHIC_EXTENSIONS, _figure_asset, _scope, _tex
from .notebook_project import NotebookProject

__all__ = ["insert_apply", "insert_preview", "validate_figure_path"]

_SAFE_GRAPHIC_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,255}")


def validate_figure_path(project: NotebookProject, value: str) -> str:
    """Validate a strictly relative, project-local figure asset free of shell/TeX characters."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(ch in value for ch in "\0\n\r")
        or value.startswith(("/", "~"))
        or ".." in value.split("/")
        or not _SAFE_GRAPHIC_PATH.fullmatch(value)
    ):
        raise PaperError("unsafe figure asset path")
    safe = relative(value)
    if PurePosixPath(safe).suffix.lower() not in _GRAPHIC_EXTENSIONS:
        raise PaperError("unsupported figure asset extension")
    # Confirm the asset is a regular non-symlink file inside project.root.
    read_file(project, safe)
    return safe


def _insert_into_tex(
    text: str, snippet: str, *, section: str | None = None, line: int | None = None
) -> tuple[str, int]:
    crlf = "\r\n" in text and not re.search(r"(^|[^\r])\n", text)
    normalized = text.replace("\r\n", "\n")
    lines = normalized.splitlines()
    block_lines = snippet.strip().splitlines()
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


def _resolve_target(
    project: NotebookProject, params: dict[str, Any]
) -> tuple[Any | None, EvidencePin | None, str | None, str]:
    snapshot = project.read()
    block_id = params.get("block_id")
    evidence_revision = params.get("evidence_revision")
    evidence_id = params.get("evidence_id")
    if not any(isinstance(v, str) and v.strip() for v in (block_id, evidence_revision, evidence_id)):
        raise PaperError("select a block or evidence item")
    block = None
    if block_id is not None:
        if not isinstance(block_id, str) or not block_id.strip():
            raise PaperError("invalid block_id")
        block = next(
            (b for page in snapshot.pages for b in page.blocks if b.id == block_id),
            None,
        )
        if block is None:
            raise PaperError("unknown notebook block")
    try:
        store = EvidenceStore(project)
        pins = store.pins()
        pin: EvidencePin | None = None
        if evidence_revision is not None:
            if not isinstance(evidence_revision, str) or not evidence_revision.strip():
                raise PaperError("invalid evidence_revision")
            pin = next((p for p in pins if p.revision == evidence_revision), None)
            if pin is None:
                raise PaperError("unknown evidence revision")
        elif evidence_id is not None:
            if not isinstance(evidence_id, str) or not evidence_id.strip():
                raise PaperError("invalid evidence_id")
            matching = [p for p in pins if p.evidence_id == evidence_id]
            if not matching:
                raise PaperError("unknown evidence identifier")
            pin = matching[-1]
        elif block is not None:
            linked = [p for p in pins if p.block_id == block.id and not p.withdrawn]
            pin = linked[-1] if linked else None
        status = store.status(pin).value if pin is not None else None
    except EvidenceError as exc:
        raise PaperError("evidence store unavailable") from exc
    if status == EvidenceStatus.WITHDRAWN.value:
        raise PaperError("withdrawn evidence cannot be inserted")
    return block, pin, status, snapshot.revision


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
    block, pin, status, project_rev = _resolve_target(project, params)

    explicit_fig = params.get("figure_path")
    figure: dict[str, Any] | None = None
    if explicit_fig is not None:
        safe_fig = validate_figure_path(project, explicit_fig)
        raw_fig = read_file(project, safe_fig)
        default_cap = (
            caption.strip()
            if caption is not None and caption.strip()
            else plain_annotation(block.text if block is not None else pin.claim if pin else safe_fig)
        )
        figure = {"path": safe_fig, "sha256": digest(raw_fig), "caption": default_cap}
    elif pin is not None:
        asset = _figure_asset(pin)
        if asset is not None:
            validate_figure_path(project, asset["path"])
            figure = asset
    if mode == "figure" and figure is None:
        raise PaperError("no figure asset available for insertion")
    effective_mode = "figure" if (mode == "figure" or (mode == "auto" and figure)) else "citation"

    review_reasons: list[str] = []
    if pin is not None:
        provenance_tag = f"% synth-evidence: {require_id(pin.evidence_id)} rev:{pin.revision[:12]}"
        cite_key = "ev:" + require_id(pin.revision)
        _, assessed = _scope(pin)
        if status != EvidenceStatus.CURRENT.value:
            review_reasons.append(f"Evidence is {status}")
        if not assessed:
            review_reasons.append("Scope requires human review")
        if pin.relation != "supporting":
            review_reasons.append("Contrary or qualifying evidence")
    else:
        assert block is not None
        provenance_tag = f"% synth-block: {require_id(block.id)} rev:{project_rev[:12]}"
        cite_key = None
        review_reasons.append("No pinned evidence")

    snippet_lines = [provenance_tag]
    if effective_mode == "figure":
        assert figure is not None
        raw_cap = caption.strip() if caption is not None else str(figure["caption"]).strip()
        cap_text = _tex(plain_annotation(raw_cap or (block.text if block else figure["path"])))
        cite_suffix = f"~\\cite{{{cite_key}}}" if cite_key else ""
        label_id = pin.revision[:12] if pin else require_id(block.id)[:12] if block else "fig"
        snippet_lines.extend(
            [
                r"\begin{figure}[htbp]",
                r"\centering",
                r"\includegraphics[width=0.9\linewidth]{" + figure["path"] + "}",
                r"\caption{" + cap_text + cite_suffix + "}",
                r"\label{fig:" + label_id + "}",
                r"\end{figure}",
            ]
        )
    else:
        base_prose = (
            plain_annotation(caption.strip())
            if caption is not None and caption.strip()
            else plain_annotation(
                block.text if block is not None else pin.claim if pin else ""
            ).strip()
        )
        if (
            caption is None
            and pin is not None
            and pin.method != "reviewed static cell figure"
            and (outcome := plain_annotation(pin.outcome).strip())
            and outcome != base_prose
        ):
            prose_line = f"{base_prose.rstrip('.')} ({outcome.rstrip('.')})."
        else:
            prose_line = base_prose
        cite_suffix = f"~\\cite{{{cite_key}}}" if cite_key else ""
        snippet_lines.append(_tex(prose_line) + cite_suffix)
    snippet = "\n".join(snippet_lines)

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
        "mode": effective_mode,
        "block_id": block.id if block is not None else None,
        "evidence_id": pin.evidence_id if pin is not None else None,
        "evidence_revision": pin.revision if pin is not None else None,
        "evidence_status": status,
        "figure": figure,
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
