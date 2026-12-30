"""Tie an experiment review and its dependents to the file the reviewer saw."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from synth_code.notebook_policy import PolicyError, pin_input
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_workflow_templates import (
    StageKind,
    StageState,
    WorkflowError,
    upstream_stages,
)

__all__ = ("binding_changed", "carried_artifact", "checked_design", "pending_design")


def binding_changed(previous: dict | None, current: dict | None) -> bool:
    """Only a change to the evidence invalidates an open review."""
    if previous is None or current is None:
        return previous is not current
    old, new = previous.copy(), current.copy()
    for view in (old, new):
        view.pop("last_synced_at", None)
    # Before the first sync, older experiments stored just availability and digest.
    prior, live = old.get("live"), new.get("live")
    if (
        new.get("kind") == "experiment"
        and isinstance(prior, dict)
        and prior.keys() == {"available", "sha256"}
        and isinstance(live, dict)
    ):
        derived = {"bytes", "status", "status_unavailable"}
        new["live"] = {key: value for key, value in live.items() if key not in derived}
    return old != new


def carried_artifact(stage: Mapping[str, Any], parents: Mapping[str, str]) -> str | None:
    """A note can amend an existing result only for the same set of inputs."""
    if stage["kind"] == StageKind.EXPERIMENT_RUN and stage.get("artifact_sha256"):
        # A system staleness entry may describe the input that changed.
        for attempt in reversed(stage["attempts"]):
            if attempt["state"] != StageState.STALE:
                if attempt["parent_digests"] != parents:
                    return None
                break
        else:
            return None
    return stage.get("artifact_sha256")


def pending_design(stage: Mapping[str, Any]) -> str | None:
    """The missing review is distinct from the reason the old one expired."""
    if _design_file(stage) is None:
        return None
    live = stage["binding"].get("last_digest")
    return f"Review pending · {live[:12]}" if live else "Design file unavailable"


def _design_file(stage: Mapping[str, Any]) -> str | None:
    binding = stage.get("binding")
    if stage["kind"] != StageKind.EXPERIMENT_DESIGN or not binding:
        return None
    if binding["kind"] not in {"file", "experiment"}:
        return None
    return binding["file"]


def _current_digest(project: NotebookProject, stage: Mapping[str, Any], path: str) -> str:
    try:
        live = pin_input(project.root, path).sha256
    except (PolicyError, OSError) as error:
        raise WorkflowError("workflow_changed", "Experiment design unavailable") from error
    if live != stage["binding"]["last_digest"]:
        raise WorkflowError("workflow_changed", "Experiment design changed since the last check")
    return live


def checked_design(
    project: NotebookProject,
    stages: Mapping[str, Mapping[str, Any]],
    stage_id: str,
    state: StageState,
    digest: str | None,
    evidence_ref: str | None,
) -> tuple[str | None, str | None]:
    """Recheck bound designs inside the workflow lock. A failure can always be recorded."""
    if state not in {StageState.PASSED, StageState.SKIPPED, StageState.IN_PROGRESS}:
        return digest, evidence_ref

    for parent_id in sorted(upstream_stages(stages, stage_id)):
        parent = stages[parent_id]
        path = _design_file(parent)
        if path is None:
            continue
        if parent["state"] not in {StageState.PASSED, StageState.SKIPPED}:
            raise WorkflowError("workflow_changed", "Experiment design awaits review")
        if parent["artifact_sha256"] != _current_digest(project, parent, path):
            raise WorkflowError("workflow_changed", "Experiment design changed since review")

    stage = stages[stage_id]
    path = _design_file(stage)
    if path is None or state is StageState.IN_PROGRESS:
        return digest, evidence_ref
    live = _current_digest(project, stage, path)
    if state is StageState.SKIPPED:
        # A skip records a choice. It cannot transfer a completed review to new bytes.
        previous = next(
            (
                item
                for item in reversed(stage["attempts"])
                if item["state"] in {StageState.PASSED, StageState.SKIPPED}
            ),
            None,
        )
        if previous is not None and previous["artifact_sha256"] != live:
            raise WorkflowError("workflow_changed", "Changed experiment design awaits review")
    if digest is not None and digest != live:
        raise WorkflowError("workflow_changed", "The review refers to a different design")
    return live, path if evidence_ref is None else evidence_ref
