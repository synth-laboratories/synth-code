"""First-class Research Workflow State Machines & DAG engine.

Provides immutable attempt history, independent reviewer separation, automatic downstream
staleness propagation, failure-routing edges, topological remaining-work projections, and
owner-only atomic persistence (`workflow-dags.json`).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synth_code import notebook_person as person
from synth_code.limits import LIMITS
from synth_code.notebook_lock import let_go
from synth_code.notebook_project import NotebookProject, _read, _write
from synth_code.notebook_workflow_inputs import (
    binding_changed,
    carried_artifact,
    checked_design,
    pending_design,
)
from synth_code.notebook_workflow_templates import (
    INDEPENDENT_REVIEW_STAGES,
    ArgumentVerdict,
    LearnerKind,
    StageAttempt,
    StageKind,
    StageSpec,
    StageState,
    WorkflowError,
    WorkflowTemplate,
    downstream_stages,
    parse_custom_stages,
    template_stages,
    topological_layers,
    topological_order,
    upstream_stages,
)

__all__ = (
    "INDEPENDENT_REVIEW_STAGES",
    "ArgumentVerdict",
    "LearnerKind",
    "StageAttempt",
    "StageKind",
    "StageSpec",
    "StageState",
    "WorkflowError",
    "WorkflowTemplate",
    "advance_stage",
    "create_workflow",
    "delete_workflow",
    "get_workflow",
    "is_system_actor",
    "list_workflows",
    "remaining_work",
    "template_stages",
    "topological_layers",
    "topological_order",
    "update_stage_binding",
)

_WORKFLOWS_FILE = "workflow-dags.json"
_DIGEST_RE = re.compile(r"^[a-f0-9]{64}\Z")
_MAX_WORKFLOWS = LIMITS.notebook_workflows_max
_MAX_ATTEMPTS_PER_STAGE = LIMITS.notebook_workflow_attempts_kept
_MAX_TITLE_CHARS = LIMITS.notebook_workflow_title_chars_max
_MAX_NOTE_CHARS = LIMITS.notebook_workflow_note_chars_max
_MAX_ACTOR_CHARS = LIMITS.notebook_workflow_actor_chars_max
_DONE_STATES = frozenset({StageState.PASSED.value, StageState.SKIPPED.value})
_ACTIONABLE_STATES = frozenset(
    {StageState.PENDING.value, StageState.STALE.value, StageState.IN_PROGRESS.value}
)
_STALE_TRIGGER_STATES = frozenset(
    {
        StageState.FAILED.value,
        StageState.IN_PROGRESS.value,
        StageState.STALE.value,
        StageState.BLOCKED.value,
        StageState.PENDING.value,
    }
)
_AUTHOR_STAGE_KINDS = frozenset(
    {
        StageKind.NL_ARGUMENT.value,
        StageKind.LEAN_FORMALIZE.value,
        StageKind.MANUSCRIPT_WRITEUP.value,
        StageKind.EXPERIMENT_DESIGN.value,
        StageKind.EXPERIMENT_RUN.value,
    }
)


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _validate_owner(project: NotebookProject, owner: Path) -> Path:
    root = project.root.resolve(strict=True)
    resolved = owner.absolute()
    if resolved.resolve(strict=True) != resolved or root.is_relative_to(resolved) or resolved.is_relative_to(root):
        raise WorkflowError("unsafe_owner", "owner directory must be separate from project root")
    info = resolved.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise WorkflowError("unsafe_owner", "owner directory must be private (0700)")
    return resolved


def _validate_store(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("workflows"), dict):
        raise WorkflowError("corrupt_workflow_store", "invalid workflow store shape")
    return payload


def _load_store(descriptor: int, owner: Path) -> dict[str, Any]:
    if not (owner / _WORKFLOWS_FILE).is_file():
        return {"version": 1, "workflows": {}}
    try:
        parsed = json.loads(_read(descriptor, _WORKFLOWS_FILE))
    except (json.JSONDecodeError, ValueError) as exc:
        raise WorkflowError("corrupt_workflow_store", "corrupt workflow-dags.json") from exc
    return _validate_store(parsed)


def _save_verified_store(descriptor: int, payload: dict[str, Any]) -> None:
    _validate_store(payload)
    _write(descriptor, _WORKFLOWS_FILE, _json_bytes(payload))
    _validate_store(json.loads(_read(descriptor, _WORKFLOWS_FILE)))


def _read_store(project: NotebookProject, owner: Path) -> dict[str, Any]:
    safe_owner = _validate_owner(project, owner)
    descriptor = os.open(safe_owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        return _load_store(descriptor, safe_owner)
    finally:
        let_go(descriptor)


def _validate_digest(digest: str | None, *, field: str = "artifact_sha256") -> str | None:
    if digest is None:
        return None
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise WorkflowError("invalid_digest", f"{field} must be 64 lowercase hex chars")
    return digest


def _clean_text(value: object, *, field: str, max_chars: int, required: bool = False) -> str:
    if value is None:
        if required:
            raise WorkflowError(f"missing_{field}", f"missing {field}")
        return ""
    if not isinstance(value, str):
        raise WorkflowError(f"invalid_{field}", f"{field} must be a string")
    cleaned = value.strip()
    if required and not cleaned:
        raise WorkflowError(f"missing_{field}", f"missing {field}")
    if len(cleaned) > max_chars:
        raise WorkflowError(f"invalid_{field}", f"{field} exceeds {max_chars} chars")
    return cleaned


def _parent_digests(stages: Mapping[str, Mapping[str, Any]], stage_id: str) -> dict[str, str]:
    return {
        dep: str(stages[dep]["artifact_sha256"])
        for dep in stages[stage_id]["depends_on"]
        if isinstance(stages[dep].get("artifact_sha256"), str)
    }


def _make_attempt(
    stage: Mapping[str, Any],
    *,
    state: StageState,
    actor: str,
    artifact_sha256: str | None,
    parent_digests: dict[str, str],
    verdict_note: str,
    objection: str | None,
    evidence_ref: str | None,
    now: str,
    independent: bool | None = None,
    override_reason: str | None = None,
    verdict: str | None = None,
    learner_kind: str | None = None,
) -> dict[str, Any]:
    attempts = stage["attempts"]
    if len(attempts) >= _MAX_ATTEMPTS_PER_STAGE:
        raise WorkflowError("attempt_limit_reached", f"attempt limit reached for {stage['stage_id']}")
    index = len(attempts) + 1
    suffix = hashlib.sha256(
        _json_bytes([stage["stage_id"], index, state.value, actor, artifact_sha256, now])
    ).hexdigest()[:8]
    return StageAttempt(
        attempt_id=f"att-{index:04d}-{suffix}",
        state=state,
        actor=actor,
        artifact_sha256=artifact_sha256,
        parent_digests=parent_digests,
        verdict_note=verdict_note,
        objection=objection,
        recorded_at=now,
        evidence_ref=evidence_ref,
        independent=independent,
        override_reason=override_reason,
        verdict=verdict,
        learner_kind=learner_kind,
    ).to_dict()


def is_system_actor(actor: str) -> bool:
    return actor.strip().casefold().startswith(("system:", "sync:", "import:"))


def _upstream_author_actors(stages: Mapping[str, Mapping[str, Any]], stage_id: str) -> set[str]:
    """Collect normalized non-system actors from upstream authoring/predecessor stages."""
    relevant = set(stages[stage_id]["depends_on"])
    for anc in upstream_stages(stages, stage_id):
        if stages[anc].get("kind") in _AUTHOR_STAGE_KINDS:
            relevant.add(anc)
    actors: set[str] = set()
    for uid in relevant:
        for att in reversed(stages[uid].get("attempts") or ()):
            raw_actor = att.get("actor")
            if isinstance(raw_actor, str) and raw_actor.strip() and not is_system_actor(raw_actor):
                actors.add(raw_actor.strip().casefold())
                break
    return actors


def _check_reviewer_independence(
    stages: Mapping[str, Mapping[str, Any]],
    stage_id: str,
    *,
    actor: str,
    new_state: StageState,
    override_reason: str | None,
    is_auto: bool,
) -> bool | None:
    try:
        kind = StageKind(stages[stage_id]["kind"])
    except ValueError:
        return None
    if kind not in INDEPENDENT_REVIEW_STAGES or is_auto or is_system_actor(actor):
        return None
    if new_state not in {StageState.PASSED, StageState.FAILED, StageState.IN_PROGRESS}:
        return None
    author_actors = _upstream_author_actors(stages, stage_id)
    matches = actor.strip().casefold() in author_actors
    if matches or person.is_unverified(actor):
        if not override_reason:
            if matches:
                raise WorkflowError(
                    "reviewer_matches_author",
                    f"reviewer actor {actor!r} matches upstream author on {stage_id}; pass override_reason to force",
                )
            raise WorkflowError(
                "reviewer_unverified",
                f"{actor!r} is a name that nobody checked; record {stage_id} in Synth Code, or pass override_reason",
            )
        return False
    return True


def create_workflow(
    project: NotebookProject,
    owner: Path,
    *,
    title: str,
    template: WorkflowTemplate | str = WorkflowTemplate.THEORY_PROOF,
    stages: Sequence[Mapping[str, Any]] | None = None,
    description: str = "",
) -> dict[str, Any]:
    """Create and persist a validated research workflow DAG for the project."""
    clean_title = _clean_text(title, field="title", max_chars=_MAX_TITLE_CHARS, required=True)
    clean_desc = _clean_text(description, field="description", max_chars=_MAX_NOTE_CHARS)
    try:
        resolved = WorkflowTemplate(template)
    except ValueError as exc:
        raise WorkflowError("unknown_template", f"unknown template {template!r}") from exc
    specs = parse_custom_stages(stages or ()) if resolved is WorkflowTemplate.CUSTOM else template_stages(resolved)
    project_id = project.read().project_id
    safe_owner = _validate_owner(project, owner)
    now = datetime.now(UTC).isoformat()

    descriptor = os.open(safe_owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, safe_owner)
        workflows = store["workflows"]
        if sum(1 for wf in workflows.values() if isinstance(wf, dict) and wf.get("project_id") == project_id) >= _MAX_WORKFLOWS:
            raise WorkflowError("workflow_limit_reached", f"maximum {_MAX_WORKFLOWS} workflows reached")
        wf_hash = hashlib.sha256(
            _json_bytes([project_id, clean_title, resolved.value, now, len(workflows)])
        ).hexdigest()[:12]
        workflow_id = f"wf-{wf_hash}"
        workflow = {
            "workflow_id": workflow_id,
            "project_id": project_id,
            "title": clean_title,
            "description": clean_desc,
            "template": resolved.value,
            "created_at": now,
            "updated_at": now,
            "stages": {
                spec.stage_id: {
                    **spec.to_dict(),
                    "state": StageState.PENDING.value,
                    "artifact_sha256": None,
                    "stale_reason": None,
                    "stale_source": None,
                    "last_objection": None,
                    "rework_target": None,
                    "rework_requested_by": None,
                    "independent": None,
                    "verdict": None,
                    "learner_kind": None,
                    "binding": None,
                    "attempts": [],
                }
                for spec in specs
            },
        }
        workflows[workflow_id] = workflow
        _save_verified_store(descriptor, store)
        return workflow
    finally:
        let_go(descriptor)


def list_workflows(project: NotebookProject, owner: Path) -> list[dict[str, Any]]:
    """Return all workflows belonging to the current project, newest first."""
    project_id = project.read().project_id
    store = _read_store(project, owner)
    rows = [wf for wf in store["workflows"].values() if isinstance(wf, dict) and wf.get("project_id") == project_id]
    rows.sort(key=lambda wf: str(wf.get("updated_at") or ""), reverse=True)
    return rows


def get_workflow(project: NotebookProject, owner: Path, workflow_id: str) -> dict[str, Any]:
    """Load one workflow scoped to the current project or fail closed."""
    clean_id = _clean_text(workflow_id, field="workflow_id", max_chars=128, required=True)
    project_id = project.read().project_id
    workflow = _read_store(project, owner)["workflows"].get(clean_id)
    if not isinstance(workflow, dict) or workflow.get("project_id") != project_id:
        raise WorkflowError("unknown_workflow", f"unknown workflow {clean_id!r}")
    return workflow


def delete_workflow(project: NotebookProject, owner: Path, workflow_id: str) -> dict[str, Any]:
    """Delete a workflow belonging to the current project."""
    clean_id = _clean_text(workflow_id, field="workflow_id", max_chars=128, required=True)
    project_id = project.read().project_id
    safe_owner = _validate_owner(project, owner)
    descriptor = os.open(safe_owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, safe_owner)
        workflow = store["workflows"].get(clean_id)
        if not isinstance(workflow, dict) or workflow.get("project_id") != project_id:
            raise WorkflowError("unknown_workflow", f"unknown workflow {clean_id!r}")
        del store["workflows"][clean_id]
        _save_verified_store(descriptor, store)
        return {"deleted": True, "workflow_id": clean_id}
    finally:
        let_go(descriptor)


def update_stage_binding(
    project: NotebookProject,
    owner: Path,
    workflow_id: str,
    stage_id: str,
    binding: dict[str, Any] | None,
    *,
    expected_updated_at: str | None = None,
) -> dict[str, Any]:
    """Persist live evidence binding metadata on a stage."""
    clean_id = _clean_text(workflow_id, field="workflow_id", max_chars=128, required=True)
    project_id = project.read().project_id
    safe_owner = _validate_owner(project, owner)
    descriptor = os.open(safe_owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, safe_owner)
        workflow = store["workflows"].get(clean_id)
        if not isinstance(workflow, dict) or workflow.get("project_id") != project_id:
            raise WorkflowError("unknown_workflow", f"unknown workflow {clean_id!r}")
        if expected_updated_at is not None and workflow["updated_at"] != expected_updated_at:
            raise WorkflowError("workflow_changed", "Workflow changed during sync")
        if stage_id not in workflow["stages"]:
            raise WorkflowError("unknown_stage", f"unknown stage {stage_id!r}")
        stage = workflow["stages"][stage_id]
        if binding_changed(stage.get("binding"), binding):
            workflow["updated_at"] = datetime.now(UTC).isoformat()
        stage["binding"] = binding
        _save_verified_store(descriptor, store)
        return workflow
    finally:
        let_go(descriptor)


def advance_stage(
    project: NotebookProject,
    owner: Path,
    workflow_id: str,
    *,
    stage_id: str,
    state: StageState | str,
    actor: str | None = None,
    artifact_sha256: str | None = None,
    verdict_note: str = "",
    objection: str | None = None,
    evidence_ref: str | None = None,
    override_reason: str | None = None,
    verdict: ArgumentVerdict | str | None = None,
    learner_kind: LearnerKind | str | None = None,
    expected_package_sha256: str | None = None,
    expected_updated_at: str | None = None,
    is_auto: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record an immutable attempt, enforce invariants, route failures, and propagate staleness."""
    clean_id = _clean_text(workflow_id, field="workflow_id", max_chars=128, required=True)
    clean_actor = _clean_text(person.NOT_RECORDED if actor is None else actor, field="actor", max_chars=_MAX_ACTOR_CHARS, required=True)
    clean_note = _clean_text(verdict_note, field="verdict_note", max_chars=_MAX_NOTE_CHARS)
    clean_obj = _clean_text(objection, field="objection", max_chars=_MAX_NOTE_CHARS) if objection is not None else None
    clean_ref = _clean_text(evidence_ref, field="evidence_ref", max_chars=512) if evidence_ref is not None else None
    clean_override = (
        _clean_text(override_reason, field="override_reason", max_chars=_MAX_NOTE_CHARS)
        if override_reason is not None
        else None
    ) or None
    clean_sha = _validate_digest(artifact_sha256)
    expected_pkg = _validate_digest(expected_package_sha256, field="expected_package_sha256")
    try:
        new_state = StageState(state)
    except ValueError as exc:
        raise WorkflowError("invalid_state", f"unknown stage state {state!r}") from exc
    resolved_verdict: str | None = None
    if verdict is not None:
        try:
            resolved_verdict = ArgumentVerdict(verdict).value
        except ValueError as exc:
            raise WorkflowError("invalid_verdict", f"unknown verdict {verdict!r}") from exc
    resolved_learner: str | None = None
    if learner_kind is not None:
        try:
            resolved_learner = LearnerKind(learner_kind).value
        except ValueError as exc:
            raise WorkflowError("invalid_learner_kind", f"unknown learner_kind {learner_kind!r}") from exc

    project_id = project.read().project_id
    safe_owner = _validate_owner(project, owner)
    now = datetime.now(UTC).isoformat()

    descriptor = os.open(safe_owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, safe_owner)
        workflow = store["workflows"].get(clean_id)
        if not isinstance(workflow, dict) or workflow.get("project_id") != project_id:
            raise WorkflowError("unknown_workflow", f"unknown workflow {clean_id!r}")
        if expected_updated_at is not None and workflow["updated_at"] != expected_updated_at:
            raise WorkflowError("workflow_changed", "Workflow changed since this stage was opened")
        stages = workflow["stages"]
        if stage_id not in stages:
            raise WorkflowError("unknown_stage", f"unknown stage {stage_id!r}")
        stage = stages[stage_id]

        by_person = not is_auto and person.is_owner(clean_actor)
        if not by_person and new_state is StageState.PASSED and not stage.get("auto_pass_allowed", True):
            raise WorkflowError("human_signoff_required", f"stage {stage_id} is signed off by the owner in Synth Code, Plan, Workflow DAG")
        if new_state is StageState.SKIPPED and not stage.get("auto_pass_allowed", True):
            raise WorkflowError("human_signoff_required", f"stage {stage_id} cannot be skipped")
        if new_state is StageState.PASSED:
            unmet = [dep for dep in stage["depends_on"] if stages[dep]["state"] not in _DONE_STATES]
            if unmet:
                raise WorkflowError("unmet_dependencies", f"stage {stage_id} requires: {', '.join(unmet)}")
            if stage["kind"] == StageKind.HUMAN_RELEASE_SIGNOFF.value and "package_archive" in stage["depends_on"]:
                pkg_sha = stages["package_archive"].get("artifact_sha256")
                if expected_pkg is not None and pkg_sha != expected_pkg:
                    raise WorkflowError("package_digest_mismatch", "package_archive SHA-256 mismatch")
                if clean_sha is None and isinstance(pkg_sha, str):
                    clean_sha = pkg_sha

        independent = _check_reviewer_independence(
            stages,
            stage_id,
            actor=clean_actor,
            new_state=new_state,
            override_reason=clean_override,
            is_auto=is_auto,
        )

        clean_sha, clean_ref = checked_design(
            project, stages, stage_id, new_state, clean_sha, clean_ref
        )
        prev_state = stage["state"]
        prev_sha = stage.get("artifact_sha256")
        parents = _parent_digests(stages, stage_id)
        effective_sha = clean_sha if clean_sha is not None else carried_artifact(stage, parents)
        digest_changed = clean_sha is not None and prev_sha is not None and clean_sha != prev_sha
        repassed_new_sha = (
            prev_state == StageState.PASSED.value
            and new_state is StageState.PASSED
            and clean_sha is not None
            and clean_sha != prev_sha
        )
        effective_objection = clean_obj or (clean_note if new_state is StageState.FAILED else None)
        attempt = _make_attempt(
            stage,
            state=new_state,
            actor=clean_actor,
            artifact_sha256=effective_sha,
            parent_digests=parents,
            verdict_note=clean_note,
            objection=effective_objection,
            evidence_ref=clean_ref,
            now=now,
            independent=independent,
            override_reason=clean_override,
            verdict=resolved_verdict,
            learner_kind=resolved_learner,
        )
        stage["attempts"].append(attempt)
        stage["state"] = new_state.value
        stage["artifact_sha256"] = effective_sha
        if independent is not None:
            stage["independent"] = independent
        if resolved_verdict is not None:
            stage["verdict"] = resolved_verdict
        if resolved_learner is not None:
            stage["learner_kind"] = resolved_learner

        rework_target: str | None = None
        if new_state is StageState.PASSED:
            stage["stale_reason"] = None
            stage["stale_source"] = None
            stage["rework_target"] = None
            stage["rework_requested_by"] = None
            if clean_obj is None:
                stage["last_objection"] = None
        elif new_state is StageState.FAILED:
            stage["last_objection"] = effective_objection
            target_id = stage.get("failure_target")
            if isinstance(target_id, str) and target_id in stages:
                rework_target = target_id
                stage["rework_target"] = target_id
                target_stage = stages[target_id]
                target_stage["rework_requested_by"] = stage_id
                if target_stage["state"] == StageState.PASSED.value:
                    reason = (
                        f"rework requested by {stage_id}: {effective_objection}"
                        if effective_objection
                        else f"rework requested by {stage_id}"
                    )
                    target_stage["state"] = StageState.STALE.value
                    target_stage["stale_reason"] = reason
                    target_stage["stale_source"] = {
                        "stage_id": stage_id,
                        "artifact_sha256": effective_sha,
                        "state": new_state.value,
                    }
                    target_stage["attempts"].append(
                        _make_attempt(
                            target_stage,
                            state=StageState.STALE,
                            actor="system:failure_route",
                            artifact_sha256=target_stage.get("artifact_sha256"),
                            parent_digests=_parent_digests(stages, target_id),
                            verdict_note=reason,
                            objection=effective_objection,
                            evidence_ref=attempt["attempt_id"],
                            now=now,
                        )
                    )
        elif new_state is StageState.BLOCKED:
            stage["last_objection"] = effective_objection or clean_note or None
        elif new_state is StageState.STALE:
            if is_auto and prev_state == StageState.BLOCKED and stage["kind"] == StageKind.EXPERIMENT_DESIGN:
                stage["last_objection"] = None
            stage["stale_reason"] = clean_note or stage.get("stale_reason") or f"{stage_id} marked stale"

        staled: list[str] = []
        if digest_changed or repassed_new_sha or new_state.value in _STALE_TRIGGER_STATES:
            digest_tag = f" digest {effective_sha[:12]}" if effective_sha else ""
            stale_msg = f"upstream {stage_id} {new_state.value}{digest_tag}"
            for down_id in downstream_stages(stages, stage_id):
                down = stages[down_id]
                design_run = (
                    stage["kind"] == StageKind.EXPERIMENT_DESIGN
                    and down["kind"] == StageKind.EXPERIMENT_RUN
                    and stage_id in down["depends_on"]
                )
                if down["state"] == StageState.PASSED or (design_run and down["state"] == StageState.SKIPPED):
                    # Keep the result attached to its inputs. The new source lives in stale_source.
                    inputs = _parent_digests(stages, down_id)
                    if design_run and down["attempts"]:
                        inputs = down["attempts"][-1]["parent_digests"]
                    down["state"] = StageState.STALE.value
                    down["stale_reason"] = stale_msg
                    down["stale_source"] = {
                        "stage_id": stage_id,
                        "artifact_sha256": effective_sha,
                        "state": new_state.value,
                    }
                    down["attempts"].append(
                        _make_attempt(
                            down,
                            state=StageState.STALE,
                            actor="system:staleness",
                            artifact_sha256=down.get("artifact_sha256"),
                            parent_digests=inputs,
                            verdict_note=stale_msg,
                            objection=None,
                            evidence_ref=attempt["attempt_id"],
                            now=now,
                        )
                    )
                    staled.append(down_id)

        workflow["updated_at"] = now
        _save_verified_store(descriptor, store)
        transition = {
            "stage_id": stage_id,
            "previous_state": prev_state,
            "state": new_state.value,
            "attempt": attempt,
            "rework_target": rework_target,
            "staled_stages": staled,
        }
        return workflow, transition
    finally:
        let_go(descriptor)


def _missing_evidence(
    stage: Mapping[str, Any], *, blocked_by: list[str], rework_from: list[str]
) -> list[str]:
    reasons: list[str] = []
    state = stage["state"]
    if blocked_by:
        reasons.append(f"upstream incomplete: {', '.join(blocked_by)}")
    if rework_from:
        reasons.append(f"rework requested by {', '.join(rework_from)}")
    if stage.get("stale_reason") and state == StageState.STALE.value:
        reasons.append(pending_design(stage) or str(stage["stale_reason"]))
    if stage.get("last_objection") and state in {StageState.FAILED.value, StageState.BLOCKED.value}:
        reasons.append(str(stage["last_objection"]))
    if not stage.get("auto_pass_allowed", True) and state != StageState.PASSED.value:
        reasons.append("explicit human release signoff required")
    return reasons or ["no passing attempt recorded"]


def remaining_work(workflow: Mapping[str, Any]) -> dict[str, Any]:
    """Pure topological projection of remaining work, actionable frontier, and next unmet gate."""
    stages = workflow["stages"]
    order = topological_order(stages)
    layers_by_id = topological_layers(stages)
    rework_sources: dict[str, list[str]] = {sid: [] for sid in order}
    for sid in order:
        st = stages[sid]
        target = st.get("failure_target")
        if st["state"] == StageState.FAILED.value and isinstance(target, str) and target in rework_sources:
            rework_sources[target].append(sid)

    counts = {state.value: 0 for state in StageState}
    layer_buckets: dict[int, list[dict[str, Any]]] = {}
    actionable_frontier: list[dict[str, Any]] = []
    remaining_stages: list[dict[str, Any]] = []

    for sid in order:
        stage = stages[sid]
        state = stage["state"]
        counts[state] = counts.get(state, 0) + 1
        unmet_deps = [dep for dep in stage["depends_on"] if stages[dep]["state"] not in _DONE_STATES]
        rework_from = rework_sources[sid]
        is_actionable = not unmet_deps and state in _ACTIONABLE_STATES
        node = {
            "stage_id": sid,
            "kind": stage["kind"],
            "label": stage["label"],
            "state": state,
            "layer": layers_by_id[sid],
            "depends_on": list(stage["depends_on"]),
            "failure_target": stage.get("failure_target"),
            "auto_pass_allowed": bool(stage.get("auto_pass_allowed", True)),
            "actionable": is_actionable,
            "artifact_sha256": stage.get("artifact_sha256"),
            "stale_reason": stage.get("stale_reason"),
            "last_objection": stage.get("last_objection"),
            "rework_target": stage.get("failure_target") if state == StageState.FAILED.value else None,
            "rework_from": rework_from,
            "independent": stage.get("independent"),
            "verdict": stage.get("verdict"),
            "learner_kind": stage.get("learner_kind"),
            "binding": stage.get("binding"),
            "attempt_count": len(stage.get("attempts") or ()),
        }
        layer_buckets.setdefault(layers_by_id[sid], []).append(node)
        if state not in _DONE_STATES:
            blocked_by = list(unmet_deps)
            if state == StageState.BLOCKED.value and sid not in blocked_by:
                blocked_by.append(sid)
            item = {
                **node,
                "blocked_by": blocked_by,
                "missing_evidence": _missing_evidence(stage, blocked_by=unmet_deps, rework_from=rework_from),
            }
            remaining_stages.append(item)
            if is_actionable:
                actionable_frontier.append(item)

    total_count = len(order)
    completed_count = counts[StageState.PASSED.value] + counts[StageState.SKIPPED.value]
    remaining_count = total_count - completed_count
    immediate_blockers = [
        item
        for item in remaining_stages
        if item["state"] in {StageState.BLOCKED.value, StageState.FAILED.value}
        and not [dep for dep in item["depends_on"] if stages[dep]["state"] not in _DONE_STATES]
    ]
    if immediate_blockers:
        next_unmet_gate: dict[str, Any] | None = immediate_blockers[0]
    elif actionable_frontier:
        def _rank(item: dict[str, Any]) -> tuple[int, int, int, str]:
            st_rank = 0 if item["state"] == StageState.STALE.value else (1 if item["state"] == StageState.IN_PROGRESS.value else 2)
            return (0 if item["rework_from"] else 1, item["layer"], st_rank, item["stage_id"])
        next_unmet_gate = min(actionable_frontier, key=_rank)
    else:
        next_unmet_gate = remaining_stages[0] if remaining_stages else None

    track_kinds = {
        "theory": {
            "nl_argument", "independent_referee", "statement_lock",
            "lean_formalize", "offline_verify", "correspondence_audit",
            "economic_review", "math_review",
        },
        "empirical": {
            "experiment_design", "destructive_control", "experiment_run", "numerical_audit",
        },
    }
    tracks: dict[str, dict[str, Any]] = {}
    for track_name in ("theory", "empirical", "shared"):
        members = [
            sid for sid in order
            if (
                stages[sid]["kind"] in track_kinds[track_name]
                if track_name in track_kinds
                else stages[sid]["kind"] not in track_kinds["theory"] | track_kinds["empirical"]
            )
        ]
        if members:
            done_m = sum(1 for sid in members if stages[sid]["state"] in _DONE_STATES)
            tracks[track_name] = {
                "completed_count": done_m,
                "total_count": len(members),
                "remaining_count": len(members) - done_m,
                "remaining_stage_ids": [sid for sid in members if stages[sid]["state"] not in _DONE_STATES],
            }

    return {
        "workflow_id": workflow["workflow_id"],
        "title": workflow["title"],
        "template": workflow["template"],
        "completed_count": completed_count,
        "total_count": total_count,
        "remaining_count": remaining_count,
        "passed_count": counts[StageState.PASSED.value],
        "skipped_count": counts[StageState.SKIPPED.value],
        "in_progress_count": counts[StageState.IN_PROGRESS.value],
        "pending_count": counts[StageState.PENDING.value],
        "stale_count": counts[StageState.STALE.value],
        "blocked_count": counts[StageState.BLOCKED.value],
        "failed_count": counts[StageState.FAILED.value],
        "percent_complete": round(100 * completed_count / total_count) if total_count else 100,
        "complete": remaining_count == 0,
        "tracks": tracks,
        "actionable_frontier": actionable_frontier,
        "remaining_stages": remaining_stages,
        "next_unmet_gate": next_unmet_gate,
        "layers": [{"layer": i, "stages": layer_buckets[i]} for i in sorted(layer_buckets)],
    }
