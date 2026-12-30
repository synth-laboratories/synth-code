"""Four-state epistemic projection for Lean declarations and check receipts (§8.1)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from enum import StrEnum

from synth_code.notebook_evidence import claim_digest
from synth_code.notebook_lean_check import CheckRefusal, CheckStatus, warns_of_placeholder
from synth_code.notebook_outline import block_metadata
from synth_code.notebook_project import Block, NotebookProject, ProjectSnapshot
from synth_code.notebook_theory_source import TheoryError, read_sources

__all__ = [
    "STANDARD_AXIOMS",
    "AxiomState",
    "CompileState",
    "CorrespondenceState",
    "QuestionScopeState",
    "claim_block",
    "claim_changed",
    "current_judgment",
    "epistemic_summary",
    "judgment_of",
    "latest_receipt",
    "review_stale",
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
    STALE = "stale"


# What a person can answer. The other states follow from the record.
_JUDGMENTS = {
    state.value: state
    for state in (CorrespondenceState.AGREES, CorrespondenceState.DISAGREES, CorrespondenceState.UNCERTAIN)
}


class QuestionScopeState(StrEnum):
    OPEN = "open"
    OPEN_SCOPED = "open_scoped"
    CLOSED = "closed"
    UNAVAILABLE = "unavailable"


_CHECK_STATUS_TO_COMPILE = {
    CheckStatus.FAILED.value: CompileState.FAILED,
    CheckStatus.REFUSED.value: CompileState.REFUSED,
    CheckStatus.LIMITED.value: CompileState.LIMITED,
    "cancelled": CompileState.CANCELLED,
    "in_doubt": CompileState.IN_DOUBT,
    CheckStatus.UNCONFIRMED.value: CompileState.UNCONFIRMED,
    CheckStatus.UNAVAILABLE.value: CompileState.UNAVAILABLE,
    CheckStatus.STATEMENT_DIFFERS.value: CompileState.FAILED,
    CheckStatus.REFERENCE_FAILED.value: CompileState.FAILED,
}


def latest_receipt(
    records: Sequence[dict], *, file: str, name: str, block_id: str | None = None
) -> dict | None:
    """The last check of one declaration, for one claim when BLOCK_ID names it."""
    matching = [
        record
        for record in records
        if record["preview"]["target"]["file"] == file
        and record["preview"]["target"]["name"] == name
        and (block_id is None or record["preview"]["block_id"] == block_id)
    ]
    return max(matching, key=lambda item: str(item.get("created_at") or ""), default=None)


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


def claim_block(snapshot: ProjectSnapshot, block_id: str | None) -> Block | None:
    blocks = (block for page in snapshot.pages for block in page.blocks)
    return next((block for block in blocks if block.id == block_id), None)


def claim_changed(snapshot: ProjectSnapshot, preview: dict) -> bool:
    """Whether the checked claim now says something else, or holds under other assumptions.

    A receipt from before 0.0.8 has no claim digest, so any change of its notebook counts.
    """
    block = claim_block(snapshot, preview["block_id"])
    if block is None:
        return True
    if "claim_digest" not in preview:
        return preview["project_revision"] != snapshot.revision
    return preview["claim_digest"] != claim_digest(block)


def review_stale(snapshot: ProjectSnapshot, record: dict) -> bool:
    """Whether the recorded judgment is about an earlier claim."""
    reviewed = record["review"].get("claim_digest")
    if reviewed is None:
        return claim_changed(snapshot, record["preview"])
    block = claim_block(snapshot, record["preview"]["block_id"])
    return block is None or claim_digest(block) != reviewed


def judgment_of(value: object) -> CorrespondenceState | None:
    """The judgment that VALUE records, or None when it is not one that a person can give."""
    return _JUDGMENTS.get(value) if isinstance(value, str) else None


def current_judgment(snapshot: ProjectSnapshot, record: dict) -> str | None:
    """The review that a pin of this check records now, or None while no judgment is about the claim."""
    if not record.get("review") or review_stale(snapshot, record):
        return None
    said = {key: value for key, value in record["review"].items() if key != "claim_digest"}
    return json.dumps(said, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _correspondence_state(
    snapshot: ProjectSnapshot, record: dict | None, *, project_changed: bool
) -> dict:
    review = record.get("review") if record is not None else None
    history = record.get("review_history") if record is not None else None
    review_count = len(history) if isinstance(history, list) else 0
    judgment = judgment_of(review.get("correspondence")) if isinstance(review, dict) else None
    if judgment is not None:
        state = CorrespondenceState.STALE if review_stale(snapshot, record) else judgment
        return {
            "state": state.value,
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
    block = claim_block(snapshot, block_id)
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
            "correspondence": _correspondence_state(
                snapshot, record, project_changed=project_changed
            ),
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
