"""Manuscript drafting, evidence-to-LaTeX snippets, and ev:<id> consistency (§9.2)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

from .limits import LIMITS
from .notebook_conjecture import validate_notes
from .notebook_evidence import EvidenceError, EvidencePin, EvidenceStatus, EvidenceStore
from .notebook_links import plain_annotation
from .notebook_outline import block_metadata
from .notebook_paper import (
    _MAX_SOURCE,
    PaperError,
    _private_json,
    _read_json,
    _static_source,
    canonical,
    decode,
    digest,
    directory,
    read_file,
    relative,
    require_id,
)
from .notebook_project import Block, NotebookProject

__all__ = [
    "citations",
    "evidence_consistency",
    "evidence_snippet",
    "inspect_evidence_consistency",
    "manuscript",
    "manuscript_checks",
    "manuscript_preview",
]

_FIGURE_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,120}\.pdf")
_GRAPHIC_EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".eps"})
_SAFE_GRAPHIC_PATH = re.compile(r"[A-Za-z0-9_./-]{1,256}")
_NUMBER = re.compile(r"(?<![\w.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[Ee][+-]?\d+)?(?!\w)")
_CLAIM = re.compile(r"\\label\s*\{\s*(claim:[a-zA-Z0-9_-]{1,128})\s*\}")
_EV_REF = re.compile(r"(?<![a-zA-Z0-9_-])ev:([a-zA-Z0-9_-]{4,128})(?![a-zA-Z0-9_-])")
_MAX_EV_REFS = LIMITS.notebook_paper_evidence_max_ev_refs

_TEX_SPECIAL = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "$": r"\$",
    "&": r"\&",
    "#": r"\#",
    "%": r"\%",
    "_": r"\_",
    "^": r"\textasciicircum{}",
    "~": r"\textasciitilde{}",
    "−": r"\ensuremath{-}",
}
_TEX_MATH_COMMANDS = {
    "≤": "leq", "≥": "geq", "≠": "neq", "≈": "approx", "≡": "equiv", "±": "pm",
    "×": "times", "∝": "propto", "→": "to", "↦": "mapsto", "⇒": "Rightarrow",
    "↔": "leftrightarrow", "⇔": "Leftrightarrow", "∞": "infty", "∫": "int",
    "∇": "nabla", "∂": "partial", "∑": "sum", "∈": "in", "∉": "notin",
    "⊆": "subseteq", "∧": "land", "∨": "lor", "∀": "forall", "∃": "exists",
    "¬": "neg", "∅": "emptyset", "α": "alpha", "β": "beta", "γ": "gamma",
    "δ": "delta", "ε": "epsilon", "θ": "theta", "λ": "lambda", "μ": "mu",
    "π": "pi", "σ": "sigma", "ρ": "rho", "τ": "tau", "φ": "phi", "ω": "omega",
    "Δ": "Delta", "Σ": "Sigma", "Ω": "Omega",
}
_TEX_MAP = {
    **_TEX_SPECIAL,
    **{sym: r"\ensuremath{" + "\\" + cmd + "}" for sym, cmd in _TEX_MATH_COMMANDS.items()},
}


def _tex(text: str) -> str:
    # Emit only known macros. Notebook text must never become a TeX preamble.
    return "".join(_TEX_MAP.get(character, character) for character in text)


def _record_path(state: Path, path: str) -> Path:
    return state / ("manuscript-" + digest(relative(path).encode()) + ".json")


def _scope(pin: EvidencePin) -> tuple[str, bool]:
    """A compiler receipt does not establish that the sentence matches its theorem."""
    if pin.kind == "formal":
        try:
            review = json.loads(pin.review)
            if not isinstance(review, dict) or review.get("correspondence") not in {
                "agrees",
                "disagrees",
                "uncertain",
            }:
                raise ValueError("no correspondence")
            judgment = review["correspondence"]
            author = review["author"]
            rationale = review["rationale"]
            return (
                f"Correspondence ({author}, {judgment}). {rationale}",
                judgment == "agrees" and bool(author and rationale),
            )
        except (ValueError, KeyError, TypeError):
            return "Correspondence review pending.", False
    if pin.decision:
        return f"Decision: {pin.decision}. Evidence: {pin.empirical_grade or 'ungraded'}.", bool(
            pin.empirical_grade and pin.empirical_grade != "untested"
        )
    return pin.review, bool(pin.review)


def _figure(pin: EvidencePin) -> dict[str, Any] | None:
    if (
        pin.method != "reviewed static cell figure"
        or pin.kind != "experiment"
        or pin.review != "owner reviewed"
        or not _FIGURE_PATH.fullmatch(pin.source_path)
    ):
        return None
    try:
        data = json.loads(pin.outcome)
        if (
            data["format"] != "synth.figure.v1"
            or data["figure_digest"] != pin.source_digest
            or data["run"]["action_id"] != pin.run_id
            or not pin.run_id
            or not isinstance(data["caption"], str)
            or not isinstance(data["selection"]["rows"], list)
        ):
            return None
        return {
            "path": pin.source_path,
            "sha256": pin.source_digest,
            "caption": data["caption"],
            "observations": len(data["selection"]["rows"]),
        }
    except (KeyError, ValueError, TypeError):
        return None


def _figure_asset(pin: EvidencePin) -> dict[str, Any] | None:
    cell_fig = _figure(pin)
    if cell_fig is not None:
        return cell_fig
    suffix = PurePosixPath(pin.source_path).suffix.lower()
    if suffix not in _GRAPHIC_EXTENSIONS or not _SAFE_GRAPHIC_PATH.fullmatch(pin.source_path):
        return None
    try:
        safe_path = relative(pin.source_path)
    except PaperError:
        return None
    return {
        "path": safe_path,
        "sha256": pin.source_digest,
        "caption": plain_annotation(pin.outcome.strip() or pin.claim),
        "observations": None,
    }


def _short_identity(text: str) -> str:
    # Keep the complete digest in the citation key and machine-readable receipt.
    return re.sub(r"\b[a-f0-9]{40,64}\b", lambda m: m[0][:12], text)


def _qualifications(block: Block) -> list[dict[str, str]]:
    """Keep the explicit limits of this claim without opening references or proof sketches."""
    metadata = block_metadata(block)
    question = metadata.get("question", {})
    if not isinstance(question, dict):
        raise PaperError("invalid question metadata")
    result = []
    for key, label in (("assumptions", "Assumption"), ("change_conditions", "Reconsider if")):
        values = question.get(key, [])
        if not isinstance(values, list) or any(not isinstance(text, str) for text in values):
            raise PaperError("invalid question qualifications")
        for text in values:
            if text.strip():
                result.append({"label": label, "text": plain_annotation(text)})
    notes = validate_notes(metadata.get("proof_notes", {}))
    for key, label in (
        ("scope", "Scope"),
        ("quantifiers", "Quantifiers"),
        ("definitions", "Definitions"),
        ("obligations", "Open obligations"),
    ):
        if notes[key].strip():
            result.append({"label": label, "text": plain_annotation(notes[key])})
    return result


def _bibitem_text(pin: EvidencePin, status: str) -> str:
    cite_key = "ev:" + require_id(pin.revision)
    return (
        r"\bibitem{"
        + cite_key
        + "} "
        + _tex(
            plain_annotation(
                f"{pin.author}. {_short_identity(pin.method)}. {pin.source_path}, "
                f"{_short_identity(pin.locator)}. Evidence revision {pin.revision[:12]}. {status}."
            )
        )
    )


def _passage(pin: EvidencePin, status: str, claim: str) -> tuple[dict[str, Any], list[str]]:
    figure = _figure(pin)
    scope, assessed = _scope(pin)
    review = []
    if pin.claim_start is not None:
        review.append("Evidence covers only the quoted passage")
    elif pin.claim != claim:
        review.append("Finding changed since the evidence was pinned")
    if status != "current":
        review.append(f"Evidence is {status}")
    if not assessed:
        review.append("Scope requires human review")
    if pin.relation != "supporting":
        review.append("Contrary or qualifying evidence")
    summary = pin.outcome
    if pin.method == "reviewed static cell figure":
        if figure is None:
            review.append("Figure receipt unavailable")
            summary = "Figure receipt unavailable"
        else:
            summary = f"{figure['observations']} plotted observations"
    lines = [
        _tex(
            plain_annotation(
                f"{pin.relation.capitalize()}: {summary.rstrip('.')}. "
                f"{pin.author}, {_short_identity(pin.method)}. [{status}]"
            )
        ),
        r"\cite{ev:" + require_id(pin.revision) + "}",
    ]
    if pin.claim_start is not None:
        lines.insert(0, r"\emph{Quoted passage.} " + _tex(plain_annotation(pin.claim)))
    if scope:
        lines.append(_tex(plain_annotation(scope)))
    if figure and status == "current":
        lines.extend(
            [
                r"\begin{figure}[htbp]",
                r"\centering",
                r"\includegraphics[width=0.9\linewidth]{" + figure["path"] + "}",
                r"\caption{" + _tex(plain_annotation(figure["caption"])) + "}",
                r"\label{fig:" + require_id(pin.revision) + "}",
                r"\end{figure}",
            ]
        )
    if review:
        lines.append(r"\emph{Needs review. " + _tex(". ".join(review)) + ".}")
    lines.append("")
    return {
        "revision": pin.revision,
        "status": status,
        "relation": pin.relation,
        "claim": plain_annotation(pin.claim),
        "claim_start": pin.claim_start,
        "outcome": pin.outcome,
        "review_required": bool(review),
        "review_reasons": review,
        "figure": figure if status == "current" else None,
    }, lines


def evidence_snippet(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    """Generate an inspectable, provenance-tagged LaTeX snippet without modifying disk."""
    revision = params.get("revision")
    if not isinstance(revision, str) or not revision.strip():
        raise PaperError("missing evidence revision")
    mode = params.get("mode", "auto")
    if mode not in {"auto", "citation", "figure"}:
        raise PaperError("unknown snippet mode")
    caption = params.get("caption")
    if caption is not None and (
        not isinstance(caption, str) or "\0" in caption or len(caption) > 2048
    ):
        raise PaperError("invalid snippet caption")
    try:
        store = EvidenceStore(project)
        pin = next((item for item in store.pins() if item.revision == revision), None)
        if pin is None:
            raise PaperError("unknown evidence revision")
        status = store.status(pin).value
    except EvidenceError as exc:
        raise PaperError("evidence store unavailable") from exc
    if status == EvidenceStatus.WITHDRAWN.value:
        raise PaperError("withdrawn evidence cannot be inserted")
    figure = _figure_asset(pin)
    if mode == "figure" and figure is None:
        raise PaperError("evidence item has no figure asset")
    effective_mode = "figure" if (mode == "figure" or (mode == "auto" and figure)) else "citation"
    short_id = pin.revision[:12]
    cite_key = "ev:" + require_id(pin.revision)
    tag = "% ev:" + short_id
    _, assessed = _scope(pin)
    review_reasons: list[str] = []
    if status != EvidenceStatus.CURRENT.value:
        review_reasons.append(f"Evidence is {status}")
    if not assessed:
        review_reasons.append("Scope requires human review")
    if pin.relation != "supporting":
        review_reasons.append("Contrary or qualifying evidence")
    if pin.claim_start is not None:
        review_reasons.append("Evidence covers only the quoted passage")
    if pin.method == "reviewed static cell figure" and _figure(pin) is None:
        review_reasons.append("Figure receipt unavailable")
    if effective_mode == "figure":
        assert figure is not None
        raw_caption = caption.strip() if caption is not None else str(figure["caption"]).strip()
        escaped_caption = _tex(plain_annotation(raw_caption or pin.claim))
        latex = "\n".join(
            [
                tag,
                r"\begin{figure}[htbp]",
                r"\centering",
                r"\includegraphics[width=0.9\linewidth]{" + figure["path"] + "}",
                r"\caption{" + escaped_caption + r"~\cite{" + cite_key + "}}",
                r"\label{fig:" + short_id + "}",
                r"\end{figure}",
            ]
        )
    else:
        raw_body = (
            plain_annotation(caption.strip())
            if caption is not None and caption.strip()
            else plain_annotation(pin.claim).strip()
        )
        raw_outcome = plain_annotation(pin.outcome).strip()
        if (
            caption is None
            and raw_outcome
            and raw_outcome != raw_body
            and pin.method != "reviewed static cell figure"
        ):
            line = f"{raw_body.rstrip('.')} ({raw_outcome.rstrip('.')})."
        else:
            line = raw_body
        latex = "\n".join([tag, _tex(line) + r"~\cite{" + cite_key + "}"])
    return {
        "revision": pin.revision,
        "short_id": short_id,
        "evidence_id": pin.evidence_id,
        "mode": effective_mode,
        "kind": pin.kind,
        "relation": pin.relation,
        "status": status,
        "cite_key": cite_key,
        "tag": tag,
        "latex": latex,
        "bibitem": _bibitem_text(pin, status),
        "figure": figure,
        "review_required": bool(review_reasons),
        "review_reasons": review_reasons,
    }


def _pin_status_map(project: NotebookProject) -> tuple[tuple[EvidencePin, ...], dict[str, str]]:
    try:
        rows = EvidenceStore(project).statuses()
    except EvidenceError as exc:
        raise PaperError("evidence store unavailable") from exc
    return tuple(pin for pin, _ in rows), {pin.revision: status.value for pin, status in rows}


def _consistency_bucket(exact_status: str) -> str:
    # Unpinned evidence still matches its digest. The exact status travels beside this one.
    if exact_status in {EvidenceStatus.CURRENT.value, EvidenceStatus.UNPINNED.value}:
        return "current"
    if exact_status in {EvidenceStatus.STALE.value, EvidenceStatus.SUPERSEDED.value}:
        return "stale"
    return "missing"


def evidence_consistency(
    project: NotebookProject,
    path: str,
    text: str,
    *,
    pins_cache: tuple[tuple[EvidencePin, ...], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Detect every ev:<id> reference in a TeX file and report current/stale/missing."""
    pins, statuses = pins_cache if pins_cache is not None else _pin_status_map(project)
    by_revision = {pin.revision: pin for pin in pins}
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    seen_hits = 0
    for line_no, line_text in enumerate(text.splitlines(), start=1):
        for match in _EV_REF.finditer(line_text):
            seen_hits += 1
            if seen_hits > _MAX_EV_REFS:
                raise PaperError("manuscript evidence reference limit")
            ref_id = match.group(1)
            pin = by_revision.get(ref_id)
            if pin is not None:
                exact_status = statuses[pin.revision]
            elif len(ref_id) >= 8:
                prefix_matches = [item for item in pins if item.revision.startswith(ref_id)]
                if len(prefix_matches) == 1:
                    pin = prefix_matches[0]
                    exact_status = statuses[pin.revision]
                elif len(prefix_matches) > 1:
                    exact_status = "ambiguous"
                else:
                    exact_status = "missing"
            else:
                exact_status = "missing"
            group_key = f"rev:{pin.revision}" if pin is not None else f"raw:{ref_id}"
            token = f"ev:{ref_id}"
            if group_key not in grouped:
                order.append(group_key)
                grouped[group_key] = {
                    "key": "ev:" + (pin.revision if pin is not None else ref_id),
                    "ref_id": ref_id,
                    "short_id": pin.revision[:12] if pin is not None else ref_id[:12],
                    "revision": pin.revision if pin is not None else None,
                    "evidence_id": pin.evidence_id if pin is not None else None,
                    "block_id": pin.block_id if pin is not None else None,
                    "source_path": pin.source_path if pin is not None else None,
                    "locator": pin.locator if pin is not None else None,
                    "kind": pin.kind if pin is not None else None,
                    "relation": pin.relation if pin is not None else None,
                    "status": _consistency_bucket(exact_status),
                    "evidence_status": exact_status,
                    "line": line_no,
                    "lines": [line_no],
                    "refs": [token],
                }
            else:
                entry = grouped[group_key]
                if line_no not in entry["lines"]:
                    entry["lines"].append(line_no)
                if token not in entry["refs"]:
                    entry["refs"].append(token)
    items = [grouped[key] for key in order]
    counts = {
        "total": len(items),
        "current": sum(1 for item in items if item["status"] == "current"),
        "stale": sum(1 for item in items if item["status"] == "stale"),
        "missing": sum(1 for item in items if item["status"] == "missing"),
    }
    overall = (
        "none"
        if counts["total"] == 0
        else "missing"
        if counts["missing"]
        else "stale"
        if counts["stale"]
        else "current"
    )
    return {"path": path, "status": overall, "counts": counts, "items": items}


def inspect_evidence_consistency(
    project: NotebookProject, tex_sources: dict[str, str]
) -> dict[str, Any]:
    """Aggregate ev:<id> consistency across all decoded TeX files in the project."""
    pins_cache = _pin_status_map(project)
    by_file: dict[str, dict[str, Any]] = {}
    all_items: list[dict[str, Any]] = []
    counts = {"total": 0, "current": 0, "stale": 0, "missing": 0}
    for path in sorted(tex_sources):
        report = evidence_consistency(project, path, tex_sources[path], pins_cache=pins_cache)
        if report["counts"]["total"] == 0:
            continue
        by_file[path] = report
        for key in counts:
            counts[key] += report["counts"][key]
        all_items.extend({**item, "path": path} for item in report["items"])
    overall = (
        "none"
        if counts["total"] == 0
        else "missing"
        if counts["missing"]
        else "stale"
        if counts["stale"]
        else "current"
    )
    return {"status": overall, "counts": counts, "by_file": by_file, "items": all_items}


def manuscript_preview(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    snapshot = project.read()
    blocks = {block.id: block for page in snapshot.pages for block in page.blocks}
    selected = params["blocks"]
    if not selected or len(selected) > 128 or len(set(selected)) != len(selected):
        raise PaperError("select distinct manuscript blocks")
    store = EvidenceStore(project)
    pins = store.pins()
    draft_path = relative(params["draft_path"])
    if not draft_path.endswith(".tex"):
        raise PaperError("draft must be TeX")
    title = str(params["title"])
    author = str(params["author"])
    lines = [
        r"\documentclass{article}",
        r"\usepackage[T1]{fontenc}",
        r"\usepackage{lmodern}",
        r"\usepackage{graphicx}",
        r"\title{" + _tex(title) + "}",
        r"\author{" + _tex(author) + "}",
        r"\begin{document}",
        r"\maketitle",
    ]
    claims = []
    bibliography = {}
    for block_id in selected:
        if block_id not in blocks:
            raise PaperError("unknown manuscript block")
        block = blocks[block_id]
        label = "claim:" + require_id(block_id)
        kinds = {pin.kind for pin in pins if pin.block_id == block_id}
        heading = {"formal": "Formal result", "experiment": "Experiment"}.get(
            next(iter(kinds)) if len(kinds) == 1 else "", "Finding"
        )
        lines.extend(
            [
                "% synth-begin " + label,
                r"\section{" + heading + "}",
                r"\label{" + label + "}",
                _tex(plain_annotation(block.text)),
                "",
            ]
        )
        qualifications = _qualifications(block)
        for item in qualifications:
            lines.append(
                r"\noindent\textbf{" + item["label"] + ".} " + _tex(item["text"]) + r"\par"
            )
        records = []
        for pin in pins:
            if pin.block_id != block_id:
                continue
            status = store.status(pin)
            if status == "superseded":
                continue
            item, passage = _passage(pin, str(status), block.text)
            lines.extend(passage)
            cite_key = "ev:" + require_id(pin.revision)
            bibliography[cite_key] = _bibitem_text(pin, str(status)).split("} ", 1)[1]
            records.append(item)
        if not records:
            lines.append(r"\emph{Evidence unavailable. Scope requires review.}")
        lines.append("% synth-end " + label)
        claims.append(
            {
                "label": label,
                "block_id": block_id,
                "qualifications": qualifications,
                "evidence": records,
                "review_required": not records or any(r["review_required"] for r in records),
            }
        )
    if bibliography:
        lines.append(r"\begin{thebibliography}{99}")
        lines.extend(r"\bibitem{" + key + "} " + content for key, content in bibliography.items())
        lines.append(r"\end{thebibliography}")
    lines.append(r"\end{document}")
    body = {
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "path": draft_path,
        "text": "\n".join(lines) + "\n",
        "claims": claims,
    }
    if len(body["text"].encode()) > _MAX_SOURCE or len(canonical(body)) > 15 * 1024 * 1024:
        raise PaperError("manuscript exceeds the local editor limit")
    return {**body, "approval_digest": digest(canonical(body))}


def manuscript(project: NotebookProject, state: Path, params: dict[str, Any]) -> dict[str, Any]:
    preview = manuscript_preview(project, params)
    if preview["approval_digest"] != params["approval_digest"]:
        raise PaperError("stale manuscript preview")
    with directory(project, preview["path"]) as (descriptor, filename):
        fd = os.open(
            filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=descriptor
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(preview["text"].encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(descriptor)
    _private_json(_record_path(state, preview["path"]), preview)
    return {
        "path": preview["path"],
        "sha256": digest(preview["text"].encode()),
        "claims": preview["claims"],
    }


def _locations(text: str) -> tuple[dict[str, list[int]], dict[str, tuple[int, int]]]:
    """Match literal, non-comment labels and independent generated passage boundaries."""
    labels: dict[str, list[int]] = {}
    for match in _CLAIM.finditer(_static_source(text)):
        labels.setdefault(match[1], []).append(match.start())
    boundaries: dict[str, dict[str, list[int]]] = {}
    for match in re.finditer(r"(?m)^% synth-(begin|end) (claim:[a-zA-Z0-9_-]{1,128})\s*$", text):
        boundaries.setdefault(match[2], {}).setdefault(match[1], []).append(match.start())
    spans = {}
    for label, marks in boundaries.items():
        starts = marks.get("begin", [])
        stops = marks.get("end", [])
        if len(starts) == len(stops) == 1 and starts[0] < stops[0]:
            spans[label] = (starts[0], stops[0])
    return labels, spans


def _numbers(passage: str) -> list[str]:
    prose = re.sub(r"\\(?:label|cite|includegraphics)(?:\[[^]\n]*\])?\{[^{}\n]*\}", "", passage)
    return _NUMBER.findall(prose)


def _anchor_review(label, original, text, before, after) -> tuple[list[str], int | None]:
    positions = after[0].get(label, [])
    if len(positions) != 1:
        return ["Ambiguous label" if positions else "Missing label"], None
    point = positions[0]
    line = text.count("\n", 0, point) + 1
    if label not in before[1]:
        return (["Earlier draft changed"] if original != text else []), line
    if label not in after[1]:
        return ["Missing or ambiguous passage boundary"], line
    start, end = before[1][label]
    left, right = after[1][label]
    old = original[start:end]
    new = text[left:right]
    reasons = []
    was_before = {other for other, (a, _) in before[1].items() if a < start}
    now_before = {other for other, (a, _) in after[1].items() if a < left}
    common = before[1].keys() & after[1].keys()
    if (
        not left <= point < right
        or point - left != before[0][label][0] - start
        or was_before & common != now_before & common
    ):
        reasons.append("Label moved")
    if old != new:
        if _numbers(old) != _numbers(new):
            reasons.append("Numbers changed from the pinned passage")
        reasons.append("Passage changed. Scope requires human review")
    return reasons, line


def citations(project: NotebookProject, state: Path, path: str) -> dict[str, Any]:
    record = _read_json(_record_path(state, path))
    snapshot = project.read()
    blocks = {block.id: block for page in snapshot.pages for block in page.blocks}
    if record["project_id"] != snapshot.project_id or record["path"] != path:
        raise PaperError("foreign manuscript")
    text = decode(read_file(project, path))
    original = record["text"]
    before, after = _locations(original), _locations(text)
    store = EvidenceStore(project)
    pins = {pin.revision: pin for pin in store.pins()}
    results = []
    for claim in record["claims"]:
        reasons, line = _anchor_review(claim["label"], original, text, before, after)
        block = blocks.get(claim["block_id"])
        if block is None:
            reasons.append("Finding unavailable")
        elif _qualifications(block) != claim.get("qualifications", []):
            reasons.append("Qualifications changed since drafting")
        evidence = []
        if not claim["evidence"]:
            reasons.append("Evidence unavailable")
        for item in claim["evidence"]:
            pin = pins.get(item["revision"])
            status = str(store.status(pin)) if pin else "missing"
            reasons.extend(item.get("review_reasons", []))
            if status != "current":
                reasons.append(f"{'Figure' if item.get('figure') else 'Evidence'} is {status}")
            evidence.append({**item, "status": status})
        results.append(
            {
                **claim,
                "line": line,
                "evidence": evidence,
                "review_reasons": list(dict.fromkeys(reasons)),
                "review_required": bool(reasons) or claim["review_required"],
            }
        )
    return {"path": path, "claims": results}


def manuscript_checks(
    project: NotebookProject, state: Path, reachable: set[str], inputs: dict[str, str]
) -> list[dict[str, Any]]:
    """Never compile a substituted PDF in place of an approved generated figure."""
    issues = []
    for path in sorted(reachable):
        if not path.endswith(".tex") or not _record_path(state, path).is_file():
            continue
        for claim in citations(project, state, path)["claims"]:
            for item in claim["evidence"]:
                figure = item.get("figure")
                if figure and inputs.get(figure["path"]) != figure["sha256"]:
                    raise PaperError(f"pinned figure changed or missing: {figure['path']}")
            if claim["review_required"]:
                issues.append(
                    {
                        "path": path,
                        "line": claim["line"],
                        "label": claim["label"],
                        "reasons": claim["review_reasons"],
                    }
                )
    return issues
