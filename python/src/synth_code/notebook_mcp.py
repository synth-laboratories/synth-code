"""Scoped, fail-closed MCP and runtime tools for local notebook access (SUB-1144).

Every call revalidates an owner-created grant in the private owner store before
reading or proposing anything. Ungranted sessions expose zero tools and perform
zero filesystem reads. Personal notes and native source files are never mutated
directly; edits only enter the owner review queue via ``ReviewStore.propose``.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import notebook_access as access
from . import notebook_experiment as experiment
from . import notebook_paper as paper
from . import notebook_theory as theory
from .limits import LIMITS
from .notebook_access_refusal import AccessKind
from .notebook_evidence import EvidenceError, EvidenceStore
from .notebook_grant_binding import (
    NotebookGrantBinding,
    NotebookMCPError,
    NotebookMCPErrorCode,
    require_text,
)
from .notebook_graph_mcp import GraphToolName, graph_tools
from .notebook_graph_shared import GraphShare
from .notebook_handoff_reader import HandoffReader, reader_tools
from .notebook_paper_scope import named_questions
from .notebook_project import NotebookProject, ProjectError
from .notebook_review import ReviewError, ReviewErrorCode, ReviewStore
from .notebook_tool_host import NotebookTool, ToolHost, ToolSource
from .notebook_view_tools import view_tools
from .notebook_views_agent import ViewToolName
from .notebook_widgets_agent import WidgetToolName, widget_tools
from .notebook_workspace import CodeFolder
from .notebook_writeup_agent import DraftReviewer, WriteupToolName, writeup_tools

__all__ = (
    "NOTEBOOK_MCP_TOOLS",
    "NotebookGrantBinding",
    "NotebookMCPError",
    "NotebookMCPErrorCode",
    "NotebookTool",
    "ToolHost",
    "bound_notebook_tools",
    "notebook_backlinks",
    "notebook_evidence_inspect",
    "notebook_propose_edit",
    "notebook_read_revision",
    "notebook_scratch_append",
    "notebook_scratch_read",
    "notebook_search",
    "register_notebook_tools",
    "verify_active_grant",
)

NOTEBOOK_MCP_TOOLS = (
    "notebook_search",
    "notebook_read_revision",
    "notebook_backlinks",
    "notebook_scratch_read",
    "notebook_scratch_append",
    "notebook_propose_edit",
    "notebook_evidence_inspect",
    *(str(name) for name in ViewToolName),
    *(str(name) for name in WidgetToolName),
    *(str(name) for name in WriteupToolName),
    *(str(name) for name in GraphToolName),
)

_HEX_64 = re.compile(r"[a-f0-9]{64}")
_ALLOWED_EDIT_KINDS = frozenset({"block", "file"})
_ALLOWED_EVIDENCE_DOMAINS = frozenset({"evidence", "experiment", "theory", "paper"})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _require_hex64(value: Any, name: str) -> str:
    if not isinstance(value, str) or _HEX_64.fullmatch(value) is None:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, f"invalid {name}")
    return value


_ACCESS_CODES = {
    AccessKind.PAUSED: NotebookMCPErrorCode.PAUSED,
    AccessKind.STALE: NotebookMCPErrorCode.STALE,
    AccessKind.LIMIT: NotebookMCPErrorCode.LIMIT,
    AccessKind.INVALID: NotebookMCPErrorCode.INVALID,
    AccessKind.DENIED: NotebookMCPErrorCode.DENIED,
}


def _translate_access_error(exc: access.AccessError) -> NotebookMCPError:
    return NotebookMCPError(_ACCESS_CODES[exc.kind], str(exc))


def _translate_review_error(exc: ReviewError) -> NotebookMCPError:
    code = {
        ReviewErrorCode.CONFLICT: NotebookMCPErrorCode.CONFLICT,
        ReviewErrorCode.REFUSED: NotebookMCPErrorCode.DENIED,
        ReviewErrorCode.REWRITE: NotebookMCPErrorCode.REWRITE,
        ReviewErrorCode.LIMIT: NotebookMCPErrorCode.LIMIT,
        ReviewErrorCode.MISSING: NotebookMCPErrorCode.UNAVAILABLE,
        ReviewErrorCode.INVALID: NotebookMCPErrorCode.INVALID,
    }.get(exc.code, NotebookMCPErrorCode.INVALID)
    return NotebookMCPError(code, exc.detail)


def verify_active_grant(
    project: NotebookProject, owner: Path, grant_id: str, agent_id: str
) -> dict[str, Any]:
    """Verify the owner-created grant is present, active, unexpired, and unpaused."""
    require_text(grant_id, "grant_id", maximum=256)
    require_text(agent_id, "agent_id", maximum=256)
    try:
        grants = access.handle(project, owner, "grant/list", {})["grants"]
        task = access.handle(project, owner, "task/status", {"agent_id": agent_id})
    except access.AccessError as exc:
        raise _translate_access_error(exc) from exc
    except ProjectError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc

    matched = next(
        (g for g in grants if g["grant_id"] == grant_id and g["agent_id"] == agent_id), None
    )
    if matched is None:
        raise NotebookMCPError(NotebookMCPErrorCode.UNGRANTED, "no active owner grant matches")
    if matched["revoked"]:
        raise NotebookMCPError(NotebookMCPErrorCode.REVOKED, "notebook grant has been revoked")
    if matched["expires"] <= time.time():
        raise NotebookMCPError(NotebookMCPErrorCode.REVOKED, "notebook grant has expired")
    if task.get("paused"):
        raise NotebookMCPError(NotebookMCPErrorCode.PAUSED, "notebook agent is paused")
    return matched


def _call_access(
    project: NotebookProject, owner: Path, action: str, params: dict[str, Any]
) -> dict[str, Any]:
    try:
        return access.handle(project, owner, action, params)
    except access.AccessError as exc:
        raise _translate_access_error(exc) from exc
    except ProjectError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc


def _envelope(snapshot: Any, grant_id: str, **extra: Any) -> dict[str, Any]:
    return {"project_id": snapshot.project_id, "project_revision": snapshot.revision, "grant_id": grant_id, **extra}


def _hit_receipt(hit: Mapping[str, Any]) -> dict[str, Any]:
    truncated = bool(hit["truncated"])
    return {
        "target": hit["target"],
        "revision": hit["revision"],
        "text": hit["text"],
        "truncated": truncated,
        "digest": None if truncated else _sha256_text(hit["text"]),
    }


def _check_revision_consistency(
    project: NotebookProject,
    snapshot: Any,
    *,
    observed_revisions: Sequence[str | None] = (),
    expected_revision: str | None = None,
    context: str,
) -> None:
    target_rev = expected_revision if expected_revision is not None else snapshot.revision
    for rev in observed_revisions:
        if rev is not None and rev != target_rev:
            raise NotebookMCPError(NotebookMCPErrorCode.STALE, f"project revision changed during {context}")
    if project.read().revision != snapshot.revision:
        raise NotebookMCPError(NotebookMCPErrorCode.STALE, f"project revision changed during {context}")


def notebook_search(
    project: NotebookProject,
    grant_id: str,
    agent_id: str,
    query: str,
    revision: str | None = None,
    *,
    owner: Path,
) -> dict[str, Any]:
    """Search strictly within authorized notebook blocks without leaking neighbors or embeds."""
    verify_active_grant(project, owner, grant_id, agent_id)
    clean_query = require_text(query, "query", maximum=512)
    params: dict[str, Any] = {"agent_id": agent_id, "grant_id": grant_id, "query": clean_query}
    if revision is not None:
        params["revision"] = _require_hex64(revision, "revision")
    snapshot = project.read()
    raw = _call_access(project, owner, "agent/search", params)
    _check_revision_consistency(
        project,
        snapshot,
        observed_revisions=[hit.get("revision") for hit in raw["hits"]],
        context="search",
    )
    verify_active_grant(project, owner, grant_id, agent_id)
    hits = [_hit_receipt(hit) for hit in raw["hits"]]
    return {
        "project_id": snapshot.project_id, "revision": snapshot.revision, "grant_id": grant_id,
        "query": clean_query, "hits": hits, "count": len(hits),
    }


def notebook_read_revision(
    project: NotebookProject,
    grant_id: str,
    agent_id: str,
    target: str,
    revision: str | None = None,
    *,
    owner: Path,
) -> dict[str, Any]:
    """Read an authorized block or native file with exact revision and digest receipts."""
    verify_active_grant(project, owner, grant_id, agent_id)
    clean_target = require_text(target, "target", maximum=1024)
    params: dict[str, Any] = {"agent_id": agent_id, "grant_id": grant_id, "target": clean_target}
    clean_rev: str | None = None
    if revision is not None:
        clean_rev = _require_hex64(revision, "revision")
        params["revision"] = clean_rev
    snapshot = project.read()
    raw = _call_access(project, owner, "agent/read", params)
    _check_revision_consistency(
        project,
        snapshot,
        observed_revisions=(raw.get("revision"),),
        expected_revision=clean_rev,
        context="read",
    )
    verify_active_grant(project, owner, grant_id, agent_id)
    is_native = "digest" in raw and "revision" not in raw
    truncated = bool(raw.get("truncated", False))
    digest = raw["digest"] if is_native else (None if truncated else _sha256_text(raw["text"]))
    return _envelope(
        snapshot, grant_id, target=raw["target"], target_kind="native" if is_native else "block",
        revision=raw.get("revision", snapshot.revision), text=raw["text"], truncated=truncated, digest=digest,
    )


def notebook_backlinks(
    project: NotebookProject, grant_id: str, agent_id: str, target: str, *, owner: Path
) -> dict[str, Any]:
    """Return only authorized backlinks and granted file references for an authorized block."""
    grant = verify_active_grant(project, owner, grant_id, agent_id)
    clean_target = require_text(target, "target", maximum=1024)
    snapshot = project.read()
    raw = _call_access(
        project, owner, "agent/backlinks", {"agent_id": agent_id, "grant_id": grant_id, "target": clean_target}
    )
    _check_revision_consistency(
        project,
        snapshot,
        observed_revisions=[hit.get("revision") for hit in raw["hits"]],
        context="backlinks",
    )
    authorized_targets = set(grant["targets"])
    block = next((b for p in snapshot.pages for b in p.blocks if b.id == clean_target), None)
    refs = (
        [ref for ref in block.references if ref in authorized_targets]
        if block is not None and "read" in grant["permissions"]
        else []
    )
    verify_active_grant(project, owner, grant_id, agent_id)
    hits = [_hit_receipt(hit) for hit in raw["hits"]]
    return {
        "project_id": snapshot.project_id, "revision": snapshot.revision, "grant_id": grant_id,
        "target": clean_target, "hits": hits, "references": refs, "count": len(hits),
    }


def notebook_scratch_read(
    project: NotebookProject, grant_id: str, agent_id: str, scratch_id: str, *, owner: Path
) -> dict[str, Any]:
    """Read an authorized scratchpad without exposing ungranted parent personal pages."""
    verify_active_grant(project, owner, grant_id, agent_id)
    clean_id = require_text(scratch_id, "scratch_id", maximum=256)
    snapshot = project.read()
    view = _call_access(
        project,
        owner,
        "agent/scratch-read",
        {"agent_id": agent_id, "grant_id": grant_id, "scratch_id": clean_id},
    )
    verify_active_grant(project, owner, grant_id, agent_id)
    return {"project_id": snapshot.project_id, "grant_id": grant_id, **view}


def notebook_scratch_append(
    project: NotebookProject,
    grant_id: str,
    agent_id: str,
    scratch_id: str,
    expected_revision: str,
    text: str,
    *,
    owner: Path,
    kind: str = "note",
    event_id: str | None = None,
    complete: bool = False,
) -> dict[str, Any]:
    """Append an expected_revision-fenced entry to an authorized scratchpad only."""
    verify_active_grant(project, owner, grant_id, agent_id)
    base_params = {
        "agent_id": agent_id,
        "grant_id": grant_id,
        "scratch_id": require_text(scratch_id, "scratch_id", maximum=256),
        "expected_revision": _require_hex64(expected_revision, "expected_revision"),
        "text": require_text(text, "text", maximum=16000),
    }
    if type(complete) is not bool:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "complete must be a boolean")
    snapshot = project.read()
    if complete:
        action, extra = "agent/scratch-complete", {"event_id": require_text(event_id, "event_id", maximum=256)}
    else:
        if event_id is not None:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "event_id requires complete=True")
        action, extra = "agent/scratch-edit", {"kind": require_text(kind, "kind", maximum=64)}
    result = _call_access(project, owner, action, {**base_params, **extra})
    verify_active_grant(project, owner, grant_id, agent_id)
    return {"project_id": snapshot.project_id, "grant_id": grant_id, "appended": True, "completed": complete, **result}


def _prepare_edit(
    project: NotebookProject, owner: Path, agent_id: str, grant_id: str, raw_edit: Any
) -> tuple[dict[str, Any], str]:
    if not isinstance(raw_edit, Mapping):
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "edit must be a mapping")
    allowed = {"kind", "target", "after", "expected_digest", "expected_text"}
    if not {"kind", "target", "after"} <= set(raw_edit) <= allowed:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "invalid edit fields")
    kind = raw_edit["kind"]
    if kind not in _ALLOWED_EDIT_KINDS:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "edit kind must be 'block' or 'file'")
    target = require_text(raw_edit["target"], "target", maximum=1024)
    after = raw_edit["after"]
    if not isinstance(after, str) or "\x00" in after:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "invalid replacement text")
    try:
        access.check_dispatch(project, owner, agent_id, grant_id, target)
        access.check_grant(project, owner, agent_id, grant_id, "propose", target)
    except access.AccessError as exc:
        raise _translate_access_error(exc) from exc
    original = _call_access(
        project, owner, "agent/read", {"agent_id": agent_id, "grant_id": grant_id, "target": target}
    )
    if original.get("truncated"):
        raise NotebookMCPError(NotebookMCPErrorCode.LIMIT, "truncated block cannot be proposed")
    current_text = original["text"]
    current_digest = original["digest"] if kind == "file" else _sha256_text(current_text)
    if (
        "expected_digest" in raw_edit
        and _require_hex64(raw_edit["expected_digest"], "expected_digest") != current_digest
    ):
        raise NotebookMCPError(NotebookMCPErrorCode.STALE, f"target digest changed: {target}")
    if "expected_text" in raw_edit and raw_edit["expected_text"] != current_text:
        raise NotebookMCPError(NotebookMCPErrorCode.STALE, f"target text changed: {target}")
    return {"kind": kind, "target": target, "after": after, "expected_text": current_text}, kind


def notebook_propose_edit(
    project: NotebookProject,
    grant_id: str,
    agent_id: str,
    *,
    owner: Path,
    groups: Sequence[Mapping[str, Any]],
    base_revision: str | None = None,
    author: str | None = None,
) -> dict[str, Any]:
    """Submit a reviewable before/after edit group via ReviewStore without direct writes."""
    verify_active_grant(project, owner, grant_id, agent_id)
    snapshot = project.read()
    if base_revision is not None and _require_hex64(base_revision, "base_revision") != snapshot.revision:
        raise NotebookMCPError(NotebookMCPErrorCode.STALE, "project base revision changed")
    if not isinstance(groups, (list, tuple)) or not 1 <= len(groups) <= LIMITS.notebook_review_max_groups:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "groups must contain 1..32 entries")
    resolved_author = (
        require_text(author, "author", maximum=256) if author is not None else agent_id
    )

    prepared_groups: list[dict[str, Any]] = []
    for raw_group in groups:
        if not isinstance(raw_group, Mapping):
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "group must be a mapping")
        if not {"id", "edits"} <= set(raw_group) <= {"id", "edits", "citations", "affected_claims"}:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "invalid proposal group fields")
        raw_edits = raw_group["edits"]
        if not isinstance(raw_edits, (list, tuple)) or not 1 <= len(raw_edits) <= LIMITS.notebook_review_max_edits:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "group edits must be 1..32 items")
        prepared_edits, block_targets = [], []
        for raw_edit in raw_edits:
            prepared, kind = _prepare_edit(project, owner, agent_id, grant_id, raw_edit)
            prepared_edits.append(prepared)
            if kind == "block":
                block_targets.append(prepared["target"])
        raw_citations = raw_group.get("citations", [])
        if not isinstance(raw_citations, (list, tuple)):
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "citations must be a list")
        citations = list(
            dict.fromkeys([*raw_citations, f"revision:{snapshot.revision}", f"grant:{grant_id}"])
        )
        raw_claims = raw_group.get("affected_claims")
        if raw_claims is None:
            affected_claims = list(dict.fromkeys(block_targets))
        elif isinstance(raw_claims, (list, tuple)):
            affected_claims = list(raw_claims)
        else:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "affected_claims must be a list")
        prepared_groups.append(
            {
                "id": raw_group["id"],
                "edits": prepared_edits,
                "citations": citations,
                "affected_claims": affected_claims,
            }
        )

    if project.read().revision != snapshot.revision:
        raise NotebookMCPError(NotebookMCPErrorCode.CONFLICT, "project changed during proposal")
    verify_active_grant(project, owner, grant_id, agent_id)

    captured_error: NotebookMCPError | None = None

    def _validated_grant_checker(
        proj: NotebookProject,
        own: Path,
        aid: str,
        gid: str,
        permission: str,
        target: str,
    ) -> None:
        nonlocal captured_error
        try:
            if proj.read().revision != snapshot.revision:
                raise NotebookMCPError(NotebookMCPErrorCode.CONFLICT, "project changed during proposal")
            verify_active_grant(proj, own, gid, aid)
        except NotebookMCPError as exc:
            captured_error = exc
            raise
        access.check_grant(proj, own, aid, gid, permission, target)

    store = ReviewStore(project, owner)
    orig_save = store._save

    def _validated_save(directory: int, candidate: Mapping[str, Any]) -> None:
        if candidate.get("base_revision") != snapshot.revision or project.read().revision != snapshot.revision:
            raise NotebookMCPError(NotebookMCPErrorCode.CONFLICT, "project changed during proposal")
        verify_active_grant(project, owner, grant_id, agent_id)
        orig_save(directory, candidate)

    store._save = _validated_save  # type: ignore[method-assign]
    try:
        proposal = store.propose(
            author=resolved_author,
            groups=prepared_groups,
            agent_id=agent_id,
            grant_id=grant_id,
            grant_checker=_validated_grant_checker,
        )
    except ReviewError as exc:
        if captured_error is not None:
            raise captured_error from exc
        raise _translate_review_error(exc) from exc

    return {
        "proposal_id": proposal["id"],
        "project_id": proposal["project_id"],
        "base_revision": proposal["base_revision"],
        "author": proposal["author"],
        "agent_id": agent_id,
        "grant_id": grant_id,
        "review_required": True,
        "groups": [
            {
                "id": g["id"], "state": g["state"],
                "citations": g["citations"], "affected_claims": g["affected_claims"],
                "edits": [
                    {k: e[k] for k in ("kind", "target", "before_sha256", "after_sha256")}
                    for e in g["edits"]
                ],
            }
            for g in proposal["groups"]
        ],
    }


def _require_dispatch_targets(
    project: NotebookProject, owner: Path, agent_id: str, grant_id: str, targets: Sequence[str]
) -> None:
    for item in targets:
        try:
            access.check_dispatch(project, owner, agent_id, grant_id, item)
        except access.AccessError as exc:
            raise _translate_access_error(exc) from exc


def _inspect_evidence_pin(
    project: NotebookProject, owner: Path, grant_id: str, agent_id: str, evidence_revision: str
) -> dict[str, Any]:
    clean_rev = _require_hex64(evidence_revision, "evidence_revision")
    authorized = _call_access(
        project,
        owner,
        "agent/evidence",
        {"agent_id": agent_id, "grant_id": grant_id, "evidence_revision": clean_rev},
    )
    try:
        pin = next((p for p in EvidenceStore(project).pins() if p.revision == clean_rev), None)
    except EvidenceError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc
    if pin is None:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, "evidence revision unavailable")
    return {
        "domain": "evidence", "grant_id": grant_id, **authorized,
        "kind": pin.kind, "relation": pin.relation, "method": pin.method, "outcome": pin.outcome,
        "empirical_grade": pin.empirical_grade, "decision": pin.decision,
        "run_id": pin.run_id, "trial_id": pin.trial_id, "created_at": pin.created_at,
    }


def _has_native_target(project: NotebookProject, block_ids: set[str], targets: Sequence[str]) -> bool:
    for item in targets:
        if item in block_ids or _HEX_64.fullmatch(item) or "\\" in item or "\x00" in item or item.startswith("/") or ".." in item.split("/"):
            continue
        candidate = project.root / item
        if candidate.is_file() and not candidate.is_symlink():
            return True
    return False


def _inspect_experiment(
    project: NotebookProject, owner: Path, grant_id: str, agent_id: str, grant: Mapping[str, Any],
    *, target: str | None, evidence_revision: str | None, action_id: str | None,
) -> dict[str, Any]:
    if sum(x is not None for x in (target, evidence_revision, action_id)) != 1:
        raise NotebookMCPError(
            NotebookMCPErrorCode.INVALID,
            "experiment inspection requires exactly one of target, evidence_revision, or action_id",
        )
    snapshot = project.read()
    try:
        if target is not None:
            clean_target = require_text(target, "target", maximum=1024)
            read_res = _call_access(
                project, owner, "agent/read", {"agent_id": agent_id, "grant_id": grant_id, "target": clean_target}
            )
            comparison = experiment.handle(project, owner, "compare", {"source_path": clean_target})
            if comparison["source_digest"] != read_res.get("digest"):
                raise NotebookMCPError(NotebookMCPErrorCode.STALE, "comparison changed during inspect")
            return _envelope(snapshot, grant_id, domain="experiment", mode="comparison", target=clean_target, comparison=comparison)
        if evidence_revision is not None:
            clean_rev = _require_hex64(evidence_revision, "evidence_revision")
            _call_access(
                project, owner, "agent/evidence",
                {"agent_id": agent_id, "grant_id": grant_id, "evidence_revision": clean_rev},
            )
            report = experiment.handle(project, owner, "comparison_status", {"revision": clean_rev})
            return _envelope(snapshot, grant_id, domain="experiment", mode="comparison_status", **report)
    except experiment.ExperimentError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc

    clean_action = require_text(action_id, "action_id", maximum=128)
    block_ids = {b.id for p in snapshot.pages for b in p.blocks}
    if "read" not in grant["permissions"] or not _has_native_target(project, block_ids, grant["targets"]):
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "cell receipt outside grant")
    if not (owner / "experiments.sqlite").is_file():
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, "cell receipt unavailable")
    try:
        report = experiment.handle(project, owner, "cell_status", {"action_id": clean_action})
    except experiment.ExperimentError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "cell receipt denied or unavailable") from exc

    request_meta = dict(report["request"])
    input_paths = [pin["relative_path"] for pin in request_meta.get("inputs", [])]
    if not input_paths:
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "cell receipt has no verifiable inputs")
    _require_dispatch_targets(project, owner, agent_id, grant_id, input_paths)
    env_meta = dict(request_meta.get("environment") or {})
    env_meta.pop("executable", None)
    request_meta["environment"] = env_meta
    return _envelope(snapshot, grant_id, domain="experiment", mode="cell_status", cell={**report, "request": request_meta})


def _inspect_theory(
    project: NotebookProject, owner: Path, grant_id: str, agent_id: str, grant: Mapping[str, Any],
    *, target: str | None, receipt_id: str | None,
) -> dict[str, Any]:
    if (target is None) == (receipt_id is None):
        raise NotebookMCPError(
            NotebookMCPErrorCode.INVALID, "theory inspection requires exactly one of target or receipt_id"
        )
    snapshot = project.read()
    if target is not None:
        clean_target = require_text(target, "target", maximum=1024)
        read_res = _call_access(
            project, owner, "agent/read", {"agent_id": agent_id, "grant_id": grant_id, "target": clean_target}
        )
        try:
            decls = theory.handle(project, owner, "declarations", {"file": clean_target})
        except theory.TheoryError as exc:
            raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc
        share = GraphShare(frozenset(grant["targets"]), frozenset())
        chautauqua_states = {
            declaration["name"]: share.proof(theory.handle(
                project, owner, "chautauqua_summary", {"file": clean_target, "name": declaration["name"]}
            ))
            for declaration in decls.get("declarations", [])
            if declaration.get("kind") in {"theorem", "lemma"}
        }
        return _envelope(
            snapshot, grant_id, domain="theory", mode="declarations",
            target=clean_target, digest=read_res.get("digest"), chautauqua=chautauqua_states, **decls,
        )
    clean_receipt = _require_hex64(receipt_id, "receipt_id")
    block_ids = {b.id for p in snapshot.pages for b in p.blocks}
    targets = grant["targets"]
    if "read" not in grant["permissions"] or not any(t in block_ids for t in targets) or not any(t.endswith(".lean") for t in targets):
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "theory receipt outside grant")
    if not (owner / f"theory-{clean_receipt}.json").is_file():
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "theory receipt denied or unavailable")
    try:
        record = theory.handle(project, owner, "get", {"receipt_id": clean_receipt})
    except theory.TheoryError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "theory receipt denied or unavailable") from exc

    preview = dict(record["preview"])
    required = [preview["block_id"], preview["target"]["file"], *preview.get("dependencies", [])]
    _require_dispatch_targets(project, owner, agent_id, grant_id, required)
    preview.pop("tool", None)
    if lean_project := preview.get("lean_project"):
        preview["lean_project"] = {key: item for key, item in lean_project.items() if key != "path"}
    return _envelope(snapshot, grant_id, domain="theory", mode="receipt", receipt={**record, "preview": preview})


def _inspect_paper(
    project: NotebookProject, owner: Path, grant_id: str, agent_id: str, *, target: str | None
) -> dict[str, Any]:
    clean_target = require_text(target, "target", maximum=1024)
    snapshot = project.read()
    read_res = _call_access(
        project, owner, "agent/read", {"agent_id": agent_id, "grant_id": grant_id, "target": clean_target}
    )
    sections: list[dict[str, Any]] = []
    if clean_target.lower().endswith(".tex"):
        try:
            sections = [
                {"line": line, "title": title}
                for line, title in paper.section_titles(read_res["text"].encode("utf-8"))
            ]
        except paper.PaperError as exc:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, str(exc)) from exc
    citations_report: dict[str, Any] | None = None
    try:
        state = paper.owner_state(project, owner, create=False)
        if paper._record_path(state, clean_target).is_file():
            report = paper.citations(project, state, clean_target)
            required = [c["block_id"] for c in report["claims"]]
            for claim in report["claims"]:
                required.extend(named_questions(claim))
                for item in claim["evidence"]:
                    required.append(item["revision"])
                    if isinstance(fig := item.get("figure"), dict) and fig.get("path"):
                        required.append(fig["path"])
                    # They quote the review, and a pin's own reader needs its sources too.
                    item.pop("qualifications", None)
            _require_dispatch_targets(project, owner, agent_id, grant_id, required)
            citations_report = report
    except paper.PaperError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc

    return _envelope(
        snapshot, grant_id, domain="paper", target=clean_target,
        digest=read_res.get("digest"), sections=sections, citations=citations_report,
    )


def notebook_evidence_inspect(
    project: NotebookProject,
    grant_id: str,
    agent_id: str,
    *,
    owner: Path,
    kind: str = "evidence",
    evidence_revision: str | None = None,
    target: str | None = None,
    receipt_id: str | None = None,
    action_id: str | None = None,
) -> dict[str, Any]:
    """Read-only inspection of authorized evidence, experiment, theory, or paper receipts."""
    grant = verify_active_grant(project, owner, grant_id, agent_id)
    if "read" not in grant["permissions"]:
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "read permission required")
    if kind not in _ALLOWED_EVIDENCE_DOMAINS:
        raise NotebookMCPError(
            NotebookMCPErrorCode.INVALID, f"unsupported evidence domain {kind!r}"
        )
    if kind == "evidence":
        if evidence_revision is None:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "evidence_revision is required")
        result = _inspect_evidence_pin(project, owner, grant_id, agent_id, evidence_revision)
    elif kind == "experiment":
        result = _inspect_experiment(
            project, owner, grant_id, agent_id, grant,
            target=target, evidence_revision=evidence_revision, action_id=action_id,
        )
    elif kind == "theory":
        result = _inspect_theory(
            project, owner, grant_id, agent_id, grant, target=target, receipt_id=receipt_id
        )
    else:
        result = _inspect_paper(project, owner, grant_id, agent_id, target=target)
    verify_active_grant(project, owner, grant_id, agent_id)
    return result


def _register_tool(
    server: Any, name: str, fn: Callable[..., dict[str, Any]], *, read_only: bool
) -> Callable[..., dict[str, Any]]:
    fn.__name__ = name
    kwargs: dict[str, Any] = {"name": name, "structured_output": True}
    try:
        from mcp.types import ToolAnnotations
    except ImportError:
        ToolAnnotations = None
    if ToolAnnotations is not None:
        kwargs["annotations"] = ToolAnnotations(
            readOnlyHint=read_only,
            destructiveHint=False,
            idempotentHint=read_only,
            openWorldHint=False,
        )
    return server.tool(**kwargs)(fn)


def register_notebook_tools(
    server: Any,
    binding: NotebookGrantBinding | None,
    *,
    require_active: Callable[[], Any] | None = None,
    workspace: Path | None = None,
    reviewer: DraftReviewer | None = None,
) -> tuple[str, ...]:
    """Register strictly scoped notebook MCP tools ONLY when an active owner grant is bound.

    When ``binding`` is ``None``, zero tools are exposed and zero filesystem reads occur.
    Mid-turn revocation of either the outer binding (``require_active``) or the notebook
    grant immediately refuses every subsequent tool call.
    """
    if binding is None:
        return ()
    tools = bound_notebook_tools(binding, require_active=require_active, workspace=workspace, reviewer=reviewer)
    for tool in tools:
        _register_tool(server, tool.name, tool.call, read_only=tool.read_only)
    return tuple(tool.name for tool in tools)


def bound_notebook_tools(
    binding: NotebookGrantBinding,
    *,
    require_active: Callable[[], Any] | None = None,
    project: NotebookProject | CodeFolder | None = None,
    workspace: Path | None = None,
    reviewer: DraftReviewer | None = None,
) -> tuple[NotebookTool, ...]:
    """Bind the tools an active grant permits. A caller of a tool cannot name another grant.

    ``project`` is for a host that already resolved it: a linked code folder keeps its notes
    outside ``project_root``, so reopening by path would miss them. ``workspace`` is the folder the
    host's agent works in; the research record of any other folder stays closed to it.
    """
    if not isinstance(binding, NotebookGrantBinding):
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "binding must be NotebookGrantBinding")
    if project is not None and project.root != binding.project_root:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "project does not match the binding")
    host = ToolHost(binding, project, require_active, workspace, reviewer)
    host.check()
    grant = verify_active_grant(host.open(), binding.owner, binding.grant_id, binding.agent_id)
    permissions = frozenset(grant["permissions"])
    if isinstance(binding, HandoffReader):
        return reader_tools(host, permissions)
    return tuple(tool for source in TOOL_SOURCES for tool in source(host, permissions))


def _note_tools(host: ToolHost, permissions: frozenset[str]) -> tuple[NotebookTool, ...]:
    binding, _run = host.binding, host.run

    def _search(query: str, revision: str | None = None) -> dict[str, Any]:
        """Search authorized notebook blocks for one exact phrase, ignoring case. Prefer a single distinctive word."""
        return _run(lambda p: notebook_search(p, binding.grant_id, binding.agent_id, query, revision, owner=binding.owner))

    def _read_revision(target: str, revision: str | None = None) -> dict[str, Any]:
        """Read an authorized block by ID, or a project file by path, with revision and digest receipts."""
        return _run(lambda p: notebook_read_revision(p, binding.grant_id, binding.agent_id, target, revision, owner=binding.owner))

    def _backlinks(target: str) -> dict[str, Any]:
        """Return only authorized backlinks and granted file references for a block."""
        return _run(lambda p: notebook_backlinks(p, binding.grant_id, binding.agent_id, target, owner=binding.owner))

    def _scratch_read(scratch_id: str) -> dict[str, Any]:
        """Read an authorized scratchpad without accessing ungranted personal pages."""
        return _run(lambda p: notebook_scratch_read(p, binding.grant_id, binding.agent_id, scratch_id, owner=binding.owner))

    def _scratch_append(
        scratch_id: str, expected_revision: str, text: str,
        kind: str = "note", event_id: str | None = None, complete: bool = False,
    ) -> dict[str, Any]:
        """Append an expected_revision-fenced entry to an authorized scratchpad."""
        return _run(lambda p: notebook_scratch_append(
            p, binding.grant_id, binding.agent_id, scratch_id, expected_revision, text,
            owner=binding.owner, kind=kind, event_id=event_id, complete=complete,
        ))

    def _propose_edit(
        groups: list[dict[str, Any]], base_revision: str, author: str | None = None
    ) -> dict[str, Any]:
        """Submit an edit for the owner to review. Nothing is written. `after` is the target's complete new text."""
        return _run(lambda p: notebook_propose_edit(
            p, binding.grant_id, binding.agent_id, owner=binding.owner,
            groups=groups, base_revision=base_revision, author=author,
        ))

    def _evidence_inspect(
        kind: str = "evidence", evidence_revision: str | None = None, target: str | None = None,
        receipt_id: str | None = None, action_id: str | None = None,
    ) -> dict[str, Any]:
        """Inspect authorized receipts (read-only). `kind` is evidence, experiment, theory or paper."""
        return _run(lambda p: notebook_evidence_inspect(
            p, binding.grant_id, binding.agent_id, owner=binding.owner,
            kind=kind, evidence_revision=evidence_revision, target=target,
            receipt_id=receipt_id, action_id=action_id,
        ))

    tool_specs = (
        ("notebook_search", _search, True, "read" in permissions),
        ("notebook_read_revision", _read_revision, True, "read" in permissions),
        ("notebook_backlinks", _backlinks, True, "read" in permissions),
        ("notebook_scratch_read", _scratch_read, True, "read" in permissions),
        ("notebook_scratch_append", _scratch_append, False, bool(permissions & {"scratch_write", "complete"})),
        ("notebook_propose_edit", _propose_edit, False, "propose" in permissions),
        ("notebook_evidence_inspect", _evidence_inspect, True, "read" in permissions),
    )
    return tuple(
        NotebookTool(name, fn, read_only) for name, fn, read_only, allowed in tool_specs if allowed
    )


# To add tools, add a module's function here. It returns the tools these permissions allow.
# To offer one in a notebook turn too, add it to ``notebook_tool_scope.TurnTool``. To offer it to a
# connected coding run, add it to ``notebook_run_tools``.
TOOL_SOURCES: tuple[ToolSource, ...] = (_note_tools, view_tools, widget_tools, writeup_tools, graph_tools)
