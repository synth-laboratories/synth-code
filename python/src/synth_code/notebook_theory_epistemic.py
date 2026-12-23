"""Four-state epistemic projection for Lean declarations and check receipts (§8.1)."""

from __future__ import annotations

import hashlib
from enum import StrEnum

from synth_code.notebook_lean_check import CheckRefusal, warns_of_placeholder
from synth_code.notebook_outline import block_metadata
from synth_code.notebook_project import NotebookProject, ProjectSnapshot
from synth_code.notebook_theory_source import TheoryError, read_sources

__all__ = [
    "STANDARD_AXIOMS",
    "AxiomState",
    "CompileState",
    "CorrespondenceState",
    "QuestionScopeState",
    "epistemic_summary",
    "source_freshness",
]

STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})


class CompileState(StrEnum):
    UNCHECKED = "unchecked"
    COMPILED = "compiled"
    STALE = "stale"
    FAILED = "failed"
    REFUSED = "refused"
    LIMITED = "limited"
    CANCELLED = "cancelled"
    IN_DOUBT = "in_doubt"
    UNCONFIRMED = "unconfirmed"
    UNAVAILABLE = "unavailable"


class AxiomState(StrEnum):
    CLEAN = "clean"
    SORRY = "sorry"
    UNAPPROVED = "unapproved"
    UNVERIFIED = "unverified"


class CorrespondenceState(StrEnum):
    UNREVIEWED = "unreviewed"
    AGREES = "agrees"
    DISAGREES = "disagrees"
    UNCERTAIN = "uncertain"


class QuestionScopeState(StrEnum):
    OPEN = "open"
    OPEN_SCOPED = "open_scoped"
    CLOSED = "closed"
    UNAVAILABLE = "unavailable"


_CHECK_STATUS_TO_COMPILE = {
    "failed": CompileState.FAILED,
    "refused": CompileState.REFUSED,
    "limited": CompileState.LIMITED,
    "cancelled": CompileState.CANCELLED,
    "in_doubt": CompileState.IN_DOUBT,
    "unconfirmed": CompileState.UNCONFIRMED,
    "unavailable": CompileState.UNAVAILABLE,
}


def source_freshness(
    project: NotebookProject,
    source_digests: dict[str, str],
    target_file: str,
    cache: dict[str, str | None] | None = None,
) -> tuple[str, list[str], list[str], list[str]]:
    changed: list[str] = []
    missing: list[str] = []
    for path, expected in sorted(source_digests.items()):
        if cache is not None and path in cache:
            live_digest = cache[path]
        else:
            try:
                live_digest = hashlib.sha256(read_sources(project.root, path, [])[path]).hexdigest()
            except (ValueError, OSError):
                live_digest = None
            if cache is not None:
                cache[path] = live_digest
        if live_digest is None:
            missing.append(path)
        elif live_digest != expected:
            changed.append(path)
    state = "unavailable" if missing else "stale" if changed else "current"
    deps_changed = sorted({p for p in (*changed, *missing) if p != target_file})
    return state, changed, deps_changed, missing


def _compiles_state(
    project: NotebookProject,
    record: dict | None,
    target_file: str,
    link_state: str | None,
    source_cache: dict[str, str | None] | None,
) -> tuple[dict, str, bool, bool]:
    if record is None:
        src_state = (
            "current"
            if link_state in {None, "current"}
            else "stale"
            if link_state in {"source changed", "statement changed"}
            else "unavailable"
        )
        stale = src_state != "current"
        return (
            {
                "state": CompileState.UNCHECKED.value,
                "check_status": CompileState.UNCHECKED.value,
                "compiled": False,
                "stale": stale,
                "source_state": src_state,
                "changed_files": [],
                "missing_files": [],
                "dependencies_changed": [],
                "compiler_version": None,
            },
            src_state,
            stale,
            False,
        )
    src_state, changed, deps_changed, missing = source_freshness(
        project, record["preview"]["source_digests"], target_file, source_cache
    )
    sources_changed = bool(changed or missing)
    check_status = record.get("status")
    if not isinstance(check_status, str):
        raise TheoryError("invalid stored check status")
    compiled_ok = check_status in {"checked", "unapproved_axioms"}
    if src_state == "unavailable":
        state = CompileState.UNAVAILABLE
    elif src_state == "stale":
        state = CompileState.STALE
    elif compiled_ok:
        state = CompileState.COMPILED
    elif check_status in _CHECK_STATUS_TO_COMPILE:
        state = _CHECK_STATUS_TO_COMPILE[check_status]
    else:
        raise TheoryError(f"unknown check status {check_status!r}")
    return (
        {
            "state": state.value,
            "check_status": check_status,
            "compiled": compiled_ok,
            "stale": sources_changed,
            "source_state": src_state,
            "changed_files": changed,
            "missing_files": missing,
            "dependencies_changed": deps_changed,
            "compiler_version": record.get("compiler_version"),
        },
        src_state,
        sources_changed,
        compiled_ok,
    )


def _has_placeholder(record: dict) -> bool:
    """A declaration beside the target has no whole proof. Receipts from before the refusal have only Lean's words."""
    refusal = record.get("refusal") or {}
    return refusal.get("code") == CheckRefusal.UNFINISHED or warns_of_placeholder(record.get("diagnostics") or "")


def _axioms_state(record: dict | None, *, compiled_ok: bool, stale: bool) -> dict:
    allowed = (
        list(record["preview"].get("allowed_axioms", sorted(STANDARD_AXIOMS)))
        if record is not None
        else sorted(STANDARD_AXIOMS)
    )
    raw = record.get("axioms") if record is not None else None
    if not (record is not None and compiled_ok and isinstance(raw, list)):
        return {
            "state": AxiomState.UNVERIFIED.value,
            "verified": False,
            "reported": [],
            "allowed": allowed,
            "unexpected": [],
            "has_sorry": False,
            "stale": stale,
        }
    reported = [str(item) for item in raw]
    has_sorry = "sorryAx" in reported or _has_placeholder(record)
    unexpected = sorted(set(reported) - set(allowed))
    state = (
        AxiomState.SORRY
        if has_sorry
        else AxiomState.UNAPPROVED
        if unexpected
        else AxiomState.CLEAN
    )
    return {
        "state": state.value,
        "verified": True,
        "reported": reported,
        "allowed": allowed,
        "unexpected": unexpected,
        "has_sorry": has_sorry,
        "stale": stale,
    }


def _correspondence_state(record: dict | None, *, project_changed: bool) -> dict:
    review = record.get("review") if record is not None else None
    history = record.get("review_history") if record is not None else None
    review_count = len(history) if isinstance(history, list) else 0
    if isinstance(review, dict) and review.get("correspondence") in {
        "agrees",
        "disagrees",
        "uncertain",
    }:
        judgment = CorrespondenceState(review["correspondence"])
        return {
            "state": judgment.value,
            "reviewed": True,
            "judgment": judgment.value,
            "author": review.get("author"),
            "rationale": review.get("rationale"),
            "reviewed_at": review.get("reviewed_at"),
            "review_count": review_count,
            "project_changed": project_changed,
        }
    return {
        "state": CorrespondenceState.UNREVIEWED.value,
        "reviewed": False,
        "judgment": None,
        "author": None,
        "rationale": None,
        "reviewed_at": None,
        "review_count": review_count,
        "project_changed": project_changed,
    }


def _question_scope_state(
    snapshot: ProjectSnapshot,
    *,
    block_id: str | None,
    target_file: str,
    target_name: str,
    link_role: str | None,
    project_changed: bool,
) -> dict:
    block = (
        next((item for page in snapshot.pages for item in page.blocks if item.id == block_id), None)
        if block_id
        else None
    )
    if block is None:
        return {
            "state": QuestionScopeState.UNAVAILABLE.value,
            "question_status": None,
            "open": True,
            "scoped": False,
            "resolved_by_check": False,
            "link_role": link_role,
            "scope": "",
            "obligations": "",
            "assumptions": [],
            "project_changed": project_changed,
        }
    meta = block_metadata(block)
    question = meta.get("question") if isinstance(meta.get("question"), dict) else None
    notes = meta.get("proof_notes") if isinstance(meta.get("proof_notes"), dict) else {}
    links = meta.get("declaration_links") if isinstance(meta.get("declaration_links"), list) else []
    resolved_role = link_role
    if resolved_role is None and target_file and target_name:
        matched = next(
            (
                entry
                for entry in links
                if isinstance(entry, dict)
                and entry.get("file") == target_file
                and entry.get("name") == target_name
            ),
            None,
        )
        if matched is not None:
            resolved_role = matched.get("role")
    q_status = (
        question["status"]
        if question is not None and isinstance(question.get("status"), str)
        else "open"
    )
    assumptions = (
        [a for a in question.get("assumptions", []) if isinstance(a, str) and a.strip()]
        if question is not None and isinstance(question.get("assumptions"), list)
        else []
    )
    scope_text = notes.get("scope", "") if isinstance(notes.get("scope"), str) else ""
    obligations = notes.get("obligations", "") if isinstance(notes.get("obligations"), str) else ""
    scoped = bool(
        scope_text.strip()
        or obligations.strip()
        or assumptions
        or (resolved_role and resolved_role != "target")
    )
    is_open = q_status != "closed"
    state = (
        QuestionScopeState.CLOSED
        if not is_open
        else QuestionScopeState.OPEN_SCOPED
        if scoped
        else QuestionScopeState.OPEN
    )
    return {
        "state": state.value,
        "question_status": q_status,
        "open": is_open,
        "scoped": scoped,
        "resolved_by_check": False,
        "link_role": resolved_role,
        "scope": scope_text,
        "obligations": obligations,
        "assumptions": assumptions,
        "project_changed": project_changed,
    }


def epistemic_summary(
    project: NotebookProject,
    snapshot: ProjectSnapshot,
    record: dict | None,
    *,
    block_id: str | None = None,
    file: str | None = None,
    name: str | None = None,
    link_role: str | None = None,
    link_state: str | None = None,
    source_cache: dict[str, str | None] | None = None,
) -> tuple[dict, str, bool]:
    """Compute the 4 independent epistemic states for a Lean declaration or check receipt."""
    preview = record["preview"] if record is not None else None
    target_file = file or (preview["target"]["file"] if preview else "")
    target_name = name or (preview["target"]["name"] if preview else "")
    resolved_block_id = block_id or (preview["block_id"] if preview else None)
    project_changed = bool(preview and preview["project_revision"] != snapshot.revision)
    compiles, src_state, sources_changed, compiled_ok = _compiles_state(
        project, record, target_file, link_state, source_cache
    )
    return (
        {
            "compiles": compiles,
            "axioms": _axioms_state(record, compiled_ok=compiled_ok, stale=sources_changed),
            "correspondence": _correspondence_state(record, project_changed=project_changed),
            "question_scope": _question_scope_state(
                snapshot,
                block_id=resolved_block_id,
                target_file=target_file,
                target_name=target_name,
                link_role=link_role,
                project_changed=project_changed,
            ),
        },
        src_state,
        sources_changed,
    )
