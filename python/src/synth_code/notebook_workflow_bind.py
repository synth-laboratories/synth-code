"""Live local evidence auto-binding and Studio RPC domain for Research Workflow DAGs.

Connects workflow DAG stages to live local Chautauqua Lite summaries, TeX manuscripts, and
experiment artifacts/receipts. Never auto-passes `human_release_signoff`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from synth_code import notebook_theory as theory
from synth_code.notebook_chautauqua import AdversarialRollup, FloorState, LockState
from synth_code.notebook_policy import PolicyError, _path_parts, _read_input
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_theory_source import TheoryError
from synth_code.notebook_workflow_dag import (
    INDEPENDENT_REVIEW_STAGES,
    StageKind,
    StageState,
    WorkflowError,
    advance_stage,
    create_workflow,
    delete_workflow,
    get_workflow,
    is_system_actor,
    list_workflows,
    remaining_work,
    topological_order,
    update_stage_binding,
)

__all__ = ("BindingKind", "bind_stage", "handle", "sync_workflow")

_DONE_STATES = frozenset({StageState.PASSED.value, StageState.SKIPPED.value})


class BindingKind(StrEnum):
    THEORY = "theory"
    FILE = "file"
    EXPERIMENT = "experiment"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_file_digest(project: NotebookProject, relative_path: str) -> tuple[str | None, bytes | None]:
    try:
        data = _read_input(project.root, relative_path)
    except (PolicyError, OSError):
        return None, None
    return _sha256(data), data


def _validate_relative_target(target: str) -> str:
    cleaned = target.strip()
    if not cleaned:
        raise WorkflowError("invalid_binding_target", "binding target must be non-empty")
    try:
        _path_parts(cleaned)
    except PolicyError as exc:
        raise WorkflowError("unsafe_path", f"unsafe binding path {cleaned!r}") from exc
    return cleaned


def _parse_theory_target(target: str) -> tuple[str, str]:
    if "#" not in target:
        raise WorkflowError("invalid_binding_target", "theory target must be 'file.lean#name'")
    file_part, name_part = target.split("#", 1)
    file_clean, name_clean = _validate_relative_target(file_part), name_part.strip()
    if not name_clean:
        raise WorkflowError("invalid_binding_target", "theory target requires declaration name")
    return file_clean, name_clean


def _chautauqua_snapshot(
    project: NotebookProject, owner: Path, *, file: str, name: str, block_id: str | None = None
) -> dict[str, Any]:
    params: dict[str, Any] = {"file": file, "name": name}
    if block_id:
        params["block_id"] = block_id
    try:
        summary = theory.handle(project, owner, "chautauqua_summary", params)
    except (TheoryError, PolicyError, OSError) as exc:
        return {
            "available": False,
            "error": str(exc),
            "lock_state": LockState.LOCKED_MISSING.value,
            "drifted": False,
            "statement_sha256": None,
            "adversarial_state": AdversarialRollup.UNCHECKED.value,
            "floor_state": FloorState.MISSING_OR_UNREAD.value,
            "weakest_declaration": name,
            "reason": str(exc),
        }
    lock, adv, floor = summary["statement_lock"], summary["adversarial"], summary["floor"]
    return {
        "available": True,
        "error": None,
        "lock_state": lock["state"],
        "drifted": bool(lock["drifted"]),
        "statement_sha256": lock.get("current_statement_sha256"),
        "locked_statement_sha256": lock.get("statement_sha256"),
        "adversarial_state": adv["state"],
        "floor_state": floor["state"],
        "weakest_declaration": floor.get("weakest_declaration"),
        "reason": floor.get("reason"),
        "checked_count": floor.get("checked_count", 0),
        "cone_count": floor.get("cone_count", 0),
    }


def _file_snapshot(
    project: NotebookProject, file_rel: str, kind: str
) -> tuple[str | None, dict[str, Any]]:
    live_sha, raw_bytes = _safe_file_digest(project, file_rel)
    live_info: dict[str, Any] = {"available": live_sha is not None, "sha256": live_sha}
    if kind == BindingKind.EXPERIMENT.value and raw_bytes is not None:
        live_info["bytes"] = len(raw_bytes)
        if file_rel.endswith(".json"):
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("status"), str):
                    live_info["status"] = parsed["status"]
            except (ValueError, RecursionError):
                # Malformed JSON still has a file digest but supplies no trustworthy status.
                live_info["status_unavailable"] = True
    return live_sha, live_info


def bind_stage(
    project: NotebookProject,
    owner: Path,
    workflow_id: str,
    *,
    stage_id: str,
    kind: BindingKind | str,
    target: str,
    block_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bind a workflow stage to a live local Lean declaration, manuscript file, or experiment."""
    try:
        resolved_kind = BindingKind(kind)
    except ValueError as exc:
        raise WorkflowError("invalid_binding_kind", f"unknown binding kind {kind!r}") from exc
    if not isinstance(target, str) or not target.strip():
        raise WorkflowError("invalid_binding_target", "missing binding target")
    if block_id is not None and (not isinstance(block_id, str) or not block_id.strip()):
        raise WorkflowError("invalid_block_id", "block_id must be a non-empty string")
    clean_block = block_id.strip() if isinstance(block_id, str) else None
    now = datetime.now(UTC).isoformat()

    if resolved_kind is BindingKind.THEORY:
        file_rel, decl_name = _parse_theory_target(target)
        live = _chautauqua_snapshot(project, owner, file=file_rel, name=decl_name, block_id=clean_block)
        source_sha, _ = _safe_file_digest(project, file_rel)
        binding: dict[str, Any] = {
            "kind": resolved_kind.value,
            "target": f"{file_rel}#{decl_name}",
            "file": file_rel,
            "name": decl_name,
            "block_id": clean_block,
            "last_digest": live.get("statement_sha256") or source_sha,
            "last_source_digest": source_sha,
            "last_synced_at": now,
            "live": live,
        }
    else:
        file_rel = _validate_relative_target(target)
        file_sha, live_info = _file_snapshot(project, file_rel, resolved_kind.value)
        binding = {
            "kind": resolved_kind.value,
            "target": file_rel,
            "file": file_rel,
            "name": None,
            "block_id": clean_block,
            "last_digest": file_sha,
            "last_source_digest": file_sha,
            "last_synced_at": now,
            "live": live_info,
        }
    workflow = update_stage_binding(project, owner, workflow_id, stage_id, binding)
    return workflow, binding


def _predecessors_done(workflow: Mapping[str, Any], stage_id: str) -> bool:
    stages = workflow["stages"]
    return all(stages[dep]["state"] in _DONE_STATES for dep in stages[stage_id]["depends_on"])


def _auto_advance(
    project: NotebookProject,
    owner: Path,
    workflow: Mapping[str, Any],
    *,
    stage_id: str,
    state: StageState,
    actor: str,
    artifact_sha256: str | None,
    note: str,
    evidence_ref: str,
    objection: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    return advance_stage(
        project,
        owner,
        workflow["workflow_id"],
        expected_updated_at=workflow["updated_at"],
        stage_id=stage_id,
        state=state,
        actor=actor,
        artifact_sha256=artifact_sha256,
        verdict_note=note,
        objection=objection,
        evidence_ref=evidence_ref,
        is_auto=True,
    )


def _sync_theory_stage(
    project: NotebookProject,
    owner: Path,
    workflow: dict[str, Any],
    stage_id: str,
    binding: dict[str, Any],
    now: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    stage = workflow["stages"][stage_id]
    file_rel, decl_name = str(binding["file"]), str(binding["name"])
    live = _chautauqua_snapshot(project, owner, file=file_rel, name=decl_name, block_id=binding.get("block_id"))
    source_sha, _ = _safe_file_digest(project, file_rel)
    effective_sha = live.get("statement_sha256") or source_sha
    lock_state, floor_state, adv_state = live["lock_state"], live["floor_state"], live["adversarial_state"]
    kind, prev_state = stage["kind"], stage["state"]
    prev_digest = stage.get("artifact_sha256") or binding.get("last_digest")
    ref = f"{file_rel}#{decl_name}"

    workflow = update_stage_binding(
        project,
        owner,
        workflow["workflow_id"],
        stage_id,
        {**binding, "last_digest": effective_sha, "last_source_digest": source_sha, "last_synced_at": now, "live": live},
        expected_updated_at=workflow["updated_at"],
    )
    drifted = (
        live["drifted"]
        or lock_state in {LockState.LOCKED_DRIFTED.value, LockState.LOCKED_MISSING.value}
        or floor_state == FloorState.STATEMENT_DRIFTED.value
    )
    if drifted:
        target_state = StageState.STALE if kind == StageKind.LEAN_FORMALIZE.value else StageState.BLOCKED
        note = f"Chautauqua statement drift on {ref} ({lock_state})"
        if prev_state != target_state.value or stage.get("artifact_sha256") != effective_sha:
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=target_state,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, objection=note, evidence_ref=ref,
            )
        return workflow, None

    if floor_state == FloorState.MISSING_OR_UNREAD.value or not live["available"]:
        if prev_state != StageState.BLOCKED.value:
            note = f"Chautauqua target unreadable: {ref}"
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.BLOCKED,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, objection=note, evidence_ref=ref,
            )
        return workflow, None

    if kind == StageKind.STATEMENT_LOCK.value:
        if (
            lock_state == LockState.LOCKED_CURRENT.value
            and _predecessors_done(workflow, stage_id)
            and (prev_state != StageState.PASSED.value or stage.get("artifact_sha256") != effective_sha)
        ):
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.PASSED,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=f"Statement locked on {ref}", evidence_ref=ref,
            )
        if lock_state == LockState.LOCKED_UNSURE.value and prev_state == StageState.PASSED.value:
            note = f"Text around the locked statement changed on {ref}"
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.STALE,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, evidence_ref=ref,
            )
        return workflow, None

    if floor_state == FloorState.HAS_SORRY.value:
        note = f"Chautauqua floor has_sorry at {live.get('weakest_declaration')}"
        if kind in {StageKind.OFFLINE_VERIFY.value, StageKind.CORRESPONDENCE_AUDIT.value}:
            if prev_state != StageState.BLOCKED.value:
                return _auto_advance(
                    project, owner, workflow, stage_id=stage_id, state=StageState.BLOCKED,
                    actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, objection=note, evidence_ref=ref,
                )
        elif prev_state == StageState.PASSED.value and effective_sha != prev_digest:
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.STALE,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, evidence_ref=ref,
            )
        return workflow, None

    if floor_state in {FloorState.CHECK_FAILED.value, FloorState.ADVERSARIAL_FAILED.value}:
        if kind == StageKind.OFFLINE_VERIFY.value and prev_state != StageState.FAILED.value:
            note = f"Chautauqua {floor_state} on {ref}: {live.get('reason')}"
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.FAILED,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, objection=note, evidence_ref=ref,
            )
        return workflow, None

    if floor_state == FloorState.CORRESPONDENCE_DISAGREES.value:
        if kind == StageKind.CORRESPONDENCE_AUDIT.value and prev_state != StageState.FAILED.value:
            note = f"Chautauqua correspondence disagrees on {ref}"
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.FAILED,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, objection=note, evidence_ref=ref,
            )
        return workflow, None

    if floor_state == FloorState.VERIFIED.value:
        can_auto = (
            stage.get("auto_pass_allowed", True)
            and _predecessors_done(workflow, stage_id)
            and (kind != StageKind.OFFLINE_VERIFY.value or adv_state == AdversarialRollup.PASSED.value)
        )
        if can_auto and (prev_state != StageState.PASSED.value or stage.get("artifact_sha256") != effective_sha):
            note = f"Chautauqua verified ({live.get('checked_count', 0)}/{live.get('cone_count', 0)}, adversarial={adv_state})"
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.PASSED,
                actor="sync:chautauqua", artifact_sha256=effective_sha, note=note, evidence_ref=ref,
            )
        return workflow, None

    if prev_state == StageState.PASSED.value and effective_sha and prev_digest and effective_sha != prev_digest:
        return _auto_advance(
            project, owner, workflow, stage_id=stage_id, state=StageState.STALE,
            actor="sync:chautauqua", artifact_sha256=effective_sha,
            note=f"Bound declaration changed ({floor_state}) on {ref}", evidence_ref=ref,
        )
    return workflow, None


def _sync_file_or_experiment_stage(
    project: NotebookProject,
    owner: Path,
    workflow: dict[str, Any],
    stage_id: str,
    binding: dict[str, Any],
    now: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    stage = workflow["stages"][stage_id]
    file_rel = str(binding["file"])
    live_sha, live_info = _file_snapshot(project, file_rel, binding["kind"])
    prev_state = stage["state"]
    design = stage["kind"] == StageKind.EXPERIMENT_DESIGN
    reviewed = prev_state == StageState.PASSED or (design and prev_state == StageState.SKIPPED)
    last = stage["attempts"][-1] if stage["attempts"] else {}
    from_file_sync = design and last.get("actor") in {"sync:file", "sync:experiment"}
    recorded_sha = stage.get("artifact_sha256")
    if not design and recorded_sha is None:
        recorded_sha = binding.get("last_digest")
    workflow = update_stage_binding(
        project,
        owner,
        workflow["workflow_id"],
        stage_id,
        {**binding, "last_digest": live_sha, "last_source_digest": live_sha, "last_synced_at": now, "live": live_info},
        expected_updated_at=workflow["updated_at"],
    )
    if live_sha is None:
        if reviewed or (from_file_sync and prev_state == StageState.STALE):
            note = f"Bound {binding['kind']} file missing: {file_rel}"
            return _auto_advance(
                project, owner, workflow, stage_id=stage_id, state=StageState.BLOCKED,
                actor=f"sync:{binding['kind']}", artifact_sha256=None, note=note, objection=note, evidence_ref=file_rel,
            )
        return workflow, None
    if from_file_sync and prev_state == StageState.BLOCKED:
        return _auto_advance(
            project, owner, workflow, stage_id=stage_id, state=StageState.STALE,
            actor=f"sync:{binding['kind']}", artifact_sha256=live_sha,
            note=f"{file_rel} restored", evidence_ref=file_rel,
        )
    if reviewed and (design or recorded_sha is not None) and live_sha != recorded_sha:
        # A review covers the file that the reviewer read, not the one that replaced it.
        follows = (
            stage.get("auto_pass_allowed", True)
            and stage["kind"] not in INDEPENDENT_REVIEW_STAGES
            and not design
        )
        next_state = StageState.PASSED if follows else StageState.STALE
        note = f"{file_rel} changed" if design else f"Bound {binding['kind']} updated ({file_rel} · {live_sha[:12]})"
        return _auto_advance(
            project, owner, workflow, stage_id=stage_id, state=next_state,
            actor=f"sync:{binding['kind']}", artifact_sha256=live_sha,
            note=note, evidence_ref=file_rel,
        )
    return workflow, None


def sync_workflow(
    project: NotebookProject, owner: Path, workflow_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Sync all bound stages against live local evidence in topological order."""
    workflow = get_workflow(project, owner, workflow_id)
    now = datetime.now(UTC).isoformat()
    changes: list[dict[str, Any]] = []
    for stage_id in topological_order(workflow["stages"]):
        binding = workflow["stages"][stage_id].get("binding")
        if not isinstance(binding, dict):
            continue
        if binding.get("kind") == BindingKind.THEORY.value:
            workflow, transition = _sync_theory_stage(project, owner, workflow, stage_id, binding, now)
        elif binding.get("kind") in {BindingKind.FILE.value, BindingKind.EXPERIMENT.value}:
            workflow, transition = _sync_file_or_experiment_stage(project, owner, workflow, stage_id, binding, now)
        else:
            continue
        if transition is not None:
            changes.append(transition)
    return workflow, changes


def _list_summary(wf: Mapping[str, Any]) -> dict[str, Any]:
    rem = remaining_work(wf)
    return {
        "workflow_id": wf["workflow_id"],
        "title": wf["title"],
        "template": wf["template"],
        "created_at": wf["created_at"],
        "updated_at": wf["updated_at"],
        "completed_count": rem["completed_count"],
        "total_count": rem["total_count"],
        "remaining_count": rem["remaining_count"],
        "stale_count": rem["stale_count"],
        "blocked_count": rem["blocked_count"],
        "failed_count": rem["failed_count"],
        "percent_complete": rem["percent_complete"],
        "complete": rem["complete"],
        "next_unmet_gate": rem["next_unmet_gate"],
    }


def handle(
    project: NotebookProject,
    owner: Path,
    action: str,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Studio RPC entrypoint for `workflow/*` actions."""
    if action == "list":
        rows = [_list_summary(wf) for wf in list_workflows(project, owner)]
        return {"workflows": rows, "count": len(rows)}
    if action == "create":
        wf = create_workflow(
            project, owner, title=params.get("title"), template=params.get("template", "theory_proof"),
            stages=params.get("stages"), description=params.get("description", ""),
        )
        return {"workflow": wf, "remaining": remaining_work(wf)}
    if action == "get":
        wf = get_workflow(project, owner, params.get("workflow_id"))
        return {"workflow": wf, "remaining": remaining_work(wf)}
    if action == "remaining":
        return remaining_work(get_workflow(project, owner, params.get("workflow_id")))
    if action == "advance":
        artifact_sha, artifact_path = params.get("artifact_sha256"), params.get("artifact_path")
        evidence_ref = params.get("evidence_ref")
        if artifact_sha is None and isinstance(artifact_path, str) and artifact_path.strip():
            safe_rel = _validate_relative_target(artifact_path)
            digest, _ = _safe_file_digest(project, safe_rel)
            if digest is None:
                raise WorkflowError("artifact_unavailable", f"artifact file unavailable: {safe_rel}")
            artifact_sha = digest
            evidence_ref = evidence_ref or safe_rel
        actor = params.get("actor") or None
        if isinstance(actor, str) and is_system_actor(actor):
            raise WorkflowError("invalid_actor", f"{actor} is a name of the program")
        wf, transition = advance_stage(
            project, owner, params.get("workflow_id"),
            stage_id=params.get("stage_id"), state=params.get("state"),
            actor=actor, artifact_sha256=artifact_sha,
            verdict_note=params.get("verdict_note", ""), objection=params.get("objection"),
            evidence_ref=evidence_ref, override_reason=params.get("override_reason"),
            verdict=params.get("verdict"), learner_kind=params.get("learner_kind"),
            expected_package_sha256=params.get("expected_package_sha256"),
            expected_updated_at=params.get("expected_updated_at"),
        )
        return {"workflow": wf, "remaining": remaining_work(wf), "transition": transition}
    if action == "bind":
        wf, binding = bind_stage(
            project, owner, params.get("workflow_id"), stage_id=params.get("stage_id"),
            kind=params.get("kind"), target=params.get("target"), block_id=params.get("block_id"),
        )
        return {"workflow": wf, "remaining": remaining_work(wf), "binding": binding}
    if action == "sync":
        wf, changes = sync_workflow(project, owner, params.get("workflow_id"))
        return {"workflow": wf, "remaining": remaining_work(wf), "changes": changes}
    if action == "import_case":
        from synth_code.notebook_workflow_import import import_case_bundle

        return import_case_bundle(
            project, owner, params.get("case_dir", ""),
            template=params.get("template", "econ_theory"), title=params.get("title"),
        )
    if action == "delete":
        return delete_workflow(project, owner, params.get("workflow_id"))
    raise WorkflowError("unknown_workflow_action", f"unknown workflow action {action!r}")
