"""Typed enums, research DAG templates, and cycle-checked graph utilities."""

from __future__ import annotations

import heapq
import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .limits import LIMITS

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
    "downstream_stages",
    "parse_custom_stages",
    "template_stages",
    "topological_layers",
    "topological_order",
    "upstream_stages",
)

_STAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}\Z")
_MAX_STAGES = LIMITS.notebook_workflow_stages_max
_MAX_TITLE_CHARS = LIMITS.notebook_workflow_title_chars_max


class WorkflowError(ValueError):
    """Typed fail-closed refusal for invalid workflow graphs, transitions, or storage."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {detail}" if detail else code)


class WorkflowTemplate(StrEnum):
    THEORY_PROOF = "theory_proof"
    EXPERIMENTAL_STUDY = "experimental_study"
    HYBRID_RESEARCH = "hybrid_research"
    ECON_THEORY = "econ_theory"
    TEMPER_PROOF_SWARM = "temper_proof_swarm"
    CUSTOM = "custom"


class StageState(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    PASSED = "passed"
    FAILED = "failed"
    STALE = "stale"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


class StageKind(StrEnum):
    QUESTION_SCOPE = "question_scope"
    NOVELTY_REVIEW = "novelty_review"
    NL_ARGUMENT = "nl_argument"
    STATEMENT_LOCK = "statement_lock"
    INDEPENDENT_REFEREE = "independent_referee"
    LEAN_FORMALIZE = "lean_formalize"
    TEMPER_SWARM = "temper_swarm"
    OFFLINE_VERIFY = "offline_verify"
    DOPPIO_VERIFY = "doppio_verify"
    CORRESPONDENCE_AUDIT = "correspondence_audit"
    ECONOMIC_REVIEW = "economic_review"
    MATH_REVIEW = "math_review"
    EXPERIMENT_DESIGN = "experiment_design"
    DESTRUCTIVE_CONTROL = "destructive_control"
    EXPERIMENT_RUN = "experiment_run"
    NUMERICAL_AUDIT = "numerical_audit"
    MANUSCRIPT_WRITEUP = "manuscript_writeup"
    TEACHING_TRANSFER = "teaching_transfer"
    FINAL_PRIOR_ART = "final_prior_art"
    PRIVACY_REDACTION = "privacy_redaction"
    PACKAGE_ARCHIVE = "package_archive"
    HUMAN_RELEASE_SIGNOFF = "human_release_signoff"


class ArgumentVerdict(StrEnum):
    OPEN = "open"
    PARTIAL = "partial"
    PROOF = "proof"
    DISPROOF = "disproof"
    FAILED = "failed"


class LearnerKind(StrEnum):
    MODEL_LEARNER = "model_learner"
    HUMAN_LEARNER = "human_learner"


INDEPENDENT_REVIEW_STAGES: frozenset[StageKind] = frozenset(
    {
        StageKind.INDEPENDENT_REFEREE,
        StageKind.ECONOMIC_REVIEW,
        StageKind.MATH_REVIEW,
        StageKind.CORRESPONDENCE_AUDIT,
        StageKind.TEACHING_TRANSFER,
    }
)

_STAGE_LABELS: dict[StageKind, str] = {
    StageKind.QUESTION_SCOPE: "Question scope",
    StageKind.NOVELTY_REVIEW: "Novelty review",
    StageKind.NL_ARGUMENT: "NL argument",
    StageKind.STATEMENT_LOCK: "Statement lock",
    StageKind.INDEPENDENT_REFEREE: "Independent referee",
    StageKind.LEAN_FORMALIZE: "Lean formalization",
    StageKind.TEMPER_SWARM: "Temper proof swarm",
    StageKind.OFFLINE_VERIFY: "Offline verify",
    StageKind.DOPPIO_VERIFY: "Doppio verify",
    StageKind.CORRESPONDENCE_AUDIT: "Correspondence audit",
    StageKind.ECONOMIC_REVIEW: "Economic review",
    StageKind.MATH_REVIEW: "Math review",
    StageKind.EXPERIMENT_DESIGN: "Experiment design",
    StageKind.DESTRUCTIVE_CONTROL: "Destructive control",
    StageKind.EXPERIMENT_RUN: "Experiment run",
    StageKind.NUMERICAL_AUDIT: "Numerical audit",
    StageKind.MANUSCRIPT_WRITEUP: "Manuscript writeup",
    StageKind.TEACHING_TRANSFER: "Teaching transfer",
    StageKind.FINAL_PRIOR_ART: "Final prior art",
    StageKind.PRIVACY_REDACTION: "Privacy redaction",
    StageKind.PACKAGE_ARCHIVE: "Package archive",
    StageKind.HUMAN_RELEASE_SIGNOFF: "Human release signoff",
}

_STAGE_PRIORITY: dict[StageKind, int] = {kind: idx for idx, kind in enumerate(StageKind)}


@dataclass(frozen=True, slots=True)
class StageSpec:
    """Declarative specification for one DAG stage."""

    stage_id: str
    kind: StageKind
    label: str
    depends_on: tuple[str, ...] = ()
    failure_target: str | None = None
    auto_pass_allowed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "kind": self.kind.value,
            "label": self.label,
            "depends_on": list(self.depends_on),
            "failure_target": self.failure_target,
            "auto_pass_allowed": self.auto_pass_allowed,
        }


@dataclass(frozen=True, slots=True)
class StageAttempt:
    """Immutable record of a single state transition attempt."""

    attempt_id: str
    state: StageState
    actor: str
    artifact_sha256: str | None
    parent_digests: dict[str, str]
    verdict_note: str
    objection: str | None
    recorded_at: str
    evidence_ref: str | None
    independent: bool | None = None
    override_reason: str | None = None
    verdict: str | None = None
    learner_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "attempt_id": self.attempt_id,
            "state": self.state.value,
            "actor": self.actor,
            "artifact_sha256": self.artifact_sha256,
            "parent_digests": dict(self.parent_digests),
            "verdict_note": self.verdict_note,
            "objection": self.objection,
            "recorded_at": self.recorded_at,
            "evidence_ref": self.evidence_ref,
        }
        if self.independent is not None:
            payload["independent"] = self.independent
        if self.override_reason is not None:
            payload["override_reason"] = self.override_reason
        if self.verdict is not None:
            payload["verdict"] = self.verdict
        if self.learner_kind is not None:
            payload["learner_kind"] = self.learner_kind
        return payload


def _spec(
    kind: StageKind,
    depends_on: tuple[str, ...] = (),
    *,
    failure_target: StageKind | None = None,
    auto_pass_allowed: bool = True,
) -> StageSpec:
    return StageSpec(
        stage_id=kind.value,
        kind=kind,
        label=_STAGE_LABELS[kind],
        depends_on=depends_on,
        failure_target=failure_target.value if failure_target is not None else None,
        auto_pass_allowed=(
            False if kind is StageKind.HUMAN_RELEASE_SIGNOFF else auto_pass_allowed
        ),
    )


_TEMPLATES: dict[WorkflowTemplate, tuple[StageSpec, ...]] = {
    WorkflowTemplate.THEORY_PROOF: (
        _spec(StageKind.QUESTION_SCOPE),
        _spec(StageKind.NOVELTY_REVIEW, ("question_scope",)),
        _spec(StageKind.NL_ARGUMENT, ("question_scope",)),
        _spec(StageKind.INDEPENDENT_REFEREE, ("nl_argument",), failure_target=StageKind.NL_ARGUMENT),
        _spec(StageKind.LEAN_FORMALIZE, ("independent_referee", "novelty_review")),
        _spec(StageKind.OFFLINE_VERIFY, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(StageKind.CORRESPONDENCE_AUDIT, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(StageKind.MANUSCRIPT_WRITEUP, ("offline_verify", "correspondence_audit")),
        _spec(StageKind.TEACHING_TRANSFER, ("manuscript_writeup",)),
        _spec(StageKind.FINAL_PRIOR_ART, ("manuscript_writeup",)),
        _spec(StageKind.PRIVACY_REDACTION, ("manuscript_writeup",)),
        _spec(
            StageKind.HUMAN_RELEASE_SIGNOFF,
            ("teaching_transfer", "final_prior_art", "privacy_redaction"),
            auto_pass_allowed=False,
        ),
    ),
    WorkflowTemplate.EXPERIMENTAL_STUDY: (
        _spec(StageKind.QUESTION_SCOPE),
        _spec(StageKind.NOVELTY_REVIEW, ("question_scope",)),
        _spec(StageKind.EXPERIMENT_DESIGN, ("question_scope",)),
        _spec(StageKind.DESTRUCTIVE_CONTROL, ("experiment_design",)),
        _spec(StageKind.EXPERIMENT_RUN, ("experiment_design",)),
        _spec(
            StageKind.NUMERICAL_AUDIT,
            ("destructive_control", "experiment_run"),
            failure_target=StageKind.EXPERIMENT_DESIGN,
        ),
        _spec(StageKind.MANUSCRIPT_WRITEUP, ("numerical_audit", "novelty_review")),
        _spec(StageKind.FINAL_PRIOR_ART, ("manuscript_writeup",)),
        _spec(StageKind.PRIVACY_REDACTION, ("manuscript_writeup",)),
        _spec(
            StageKind.HUMAN_RELEASE_SIGNOFF,
            ("final_prior_art", "privacy_redaction"),
            auto_pass_allowed=False,
        ),
    ),
    WorkflowTemplate.HYBRID_RESEARCH: (
        _spec(StageKind.QUESTION_SCOPE),
        _spec(StageKind.NOVELTY_REVIEW, ("question_scope",)),
        _spec(StageKind.NL_ARGUMENT, ("question_scope",)),
        _spec(StageKind.INDEPENDENT_REFEREE, ("nl_argument",), failure_target=StageKind.NL_ARGUMENT),
        _spec(StageKind.LEAN_FORMALIZE, ("independent_referee", "novelty_review")),
        _spec(StageKind.OFFLINE_VERIFY, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(StageKind.CORRESPONDENCE_AUDIT, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(StageKind.EXPERIMENT_DESIGN, ("question_scope",)),
        _spec(StageKind.DESTRUCTIVE_CONTROL, ("experiment_design",)),
        _spec(StageKind.EXPERIMENT_RUN, ("experiment_design",)),
        _spec(
            StageKind.NUMERICAL_AUDIT,
            ("destructive_control", "experiment_run"),
            failure_target=StageKind.EXPERIMENT_DESIGN,
        ),
        _spec(
            StageKind.MANUSCRIPT_WRITEUP,
            ("offline_verify", "correspondence_audit", "numerical_audit", "novelty_review"),
        ),
        _spec(StageKind.FINAL_PRIOR_ART, ("manuscript_writeup",)),
        _spec(StageKind.PRIVACY_REDACTION, ("manuscript_writeup",)),
        _spec(
            StageKind.HUMAN_RELEASE_SIGNOFF,
            ("final_prior_art", "privacy_redaction"),
            auto_pass_allowed=False,
        ),
    ),
    WorkflowTemplate.ECON_THEORY: (
        _spec(StageKind.QUESTION_SCOPE),
        _spec(StageKind.NOVELTY_REVIEW, ("question_scope",)),
        _spec(StageKind.NL_ARGUMENT, ("question_scope",)),
        _spec(StageKind.STATEMENT_LOCK, ("nl_argument",), failure_target=StageKind.NL_ARGUMENT),
        _spec(StageKind.LEAN_FORMALIZE, ("statement_lock", "novelty_review")),
        _spec(StageKind.OFFLINE_VERIFY, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(StageKind.CORRESPONDENCE_AUDIT, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(StageKind.ECONOMIC_REVIEW, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(StageKind.MATH_REVIEW, ("lean_formalize",), failure_target=StageKind.LEAN_FORMALIZE),
        _spec(
            StageKind.MANUSCRIPT_WRITEUP,
            ("offline_verify", "correspondence_audit", "economic_review", "math_review"),
        ),
        _spec(StageKind.TEACHING_TRANSFER, ("manuscript_writeup",)),
        _spec(StageKind.FINAL_PRIOR_ART, ("manuscript_writeup",)),
        _spec(StageKind.PRIVACY_REDACTION, ("manuscript_writeup",)),
        _spec(
            StageKind.PACKAGE_ARCHIVE,
            ("teaching_transfer", "final_prior_art", "privacy_redaction"),
        ),
        _spec(
            StageKind.HUMAN_RELEASE_SIGNOFF,
            ("package_archive",),
            auto_pass_allowed=False,
        ),
    ),
    WorkflowTemplate.TEMPER_PROOF_SWARM: (
        _spec(StageKind.QUESTION_SCOPE),
        _spec(StageKind.STATEMENT_LOCK, ("question_scope",)),
        _spec(StageKind.TEMPER_SWARM, ("statement_lock",)),
        _spec(StageKind.OFFLINE_VERIFY, ("temper_swarm",), failure_target=StageKind.TEMPER_SWARM),
        _spec(StageKind.DOPPIO_VERIFY, ("offline_verify",), failure_target=StageKind.TEMPER_SWARM),
        _spec(StageKind.CORRESPONDENCE_AUDIT, ("offline_verify",), failure_target=StageKind.TEMPER_SWARM),
    ),
}


def template_stages(template: WorkflowTemplate | str) -> tuple[StageSpec, ...]:
    """Return built-in stage specifications for a named workflow template."""
    try:
        resolved = WorkflowTemplate(template)
    except ValueError as exc:
        raise WorkflowError("unknown_template", f"unknown template {template!r}") from exc
    if resolved is WorkflowTemplate.CUSTOM:
        raise WorkflowError("custom_stages_required", "custom template requires explicit stages")
    return _TEMPLATES[resolved]


def parse_custom_stages(raw_stages: Sequence[Mapping[str, Any]]) -> tuple[StageSpec, ...]:
    """Validate and parse user-supplied custom DAG stages, rejecting cycles and unknown refs."""
    if not isinstance(raw_stages, Sequence) or isinstance(raw_stages, (str, bytes)):
        raise WorkflowError("invalid_stages", "stages must be a non-empty list")
    if not 1 <= len(raw_stages) <= _MAX_STAGES:
        raise WorkflowError("invalid_stages", f"stage count must be between 1 and {_MAX_STAGES}")
    parsed: list[StageSpec] = []
    seen: set[str] = set()
    for item in raw_stages:
        if not isinstance(item, Mapping):
            raise WorkflowError("invalid_stages", "each stage must be an object")
        stage_id = item.get("stage_id")
        if not isinstance(stage_id, str) or not _STAGE_ID_RE.fullmatch(stage_id):
            raise WorkflowError("invalid_stage_id", f"invalid stage_id {stage_id!r}")
        if stage_id in seen:
            raise WorkflowError("duplicate_stage", f"duplicate stage_id {stage_id!r}")
        seen.add(stage_id)
        try:
            kind = StageKind(item.get("kind"))
        except ValueError as exc:
            raise WorkflowError("invalid_stage_kind", f"unknown stage kind {item.get('kind')!r}") from exc
        raw_label = item.get("label")
        label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else _STAGE_LABELS[kind]
        if len(label) > _MAX_TITLE_CHARS:
            raise WorkflowError("invalid_stage_label", "stage label exceeds length limit")
        deps_raw = item.get("depends_on", ())
        if not isinstance(deps_raw, (list, tuple)) or any(not isinstance(d, str) for d in deps_raw):
            raise WorkflowError("invalid_dependencies", f"invalid depends_on on {stage_id}")
        failure_target = item.get("failure_target")
        if failure_target is not None and not isinstance(failure_target, str):
            raise WorkflowError("invalid_failure_target", f"invalid failure_target on {stage_id}")
        auto_pass = item.get("auto_pass_allowed", True)
        if not isinstance(auto_pass, bool):
            raise WorkflowError("invalid_stage_flag", "auto_pass_allowed must be boolean")
        if kind is StageKind.HUMAN_RELEASE_SIGNOFF:
            auto_pass = False
        parsed.append(
            StageSpec(
                stage_id=stage_id,
                kind=kind,
                label=label,
                depends_on=tuple(dict.fromkeys(deps_raw)),
                failure_target=failure_target,
                auto_pass_allowed=auto_pass,
            )
        )
    by_id = {spec.stage_id: spec for spec in parsed}
    for spec in parsed:
        for dep in spec.depends_on:
            if dep == spec.stage_id:
                raise WorkflowError("workflow_cycle", f"self-dependency on {spec.stage_id}")
            if dep not in by_id:
                raise WorkflowError("unknown_dependency", f"{spec.stage_id} depends on unknown {dep}")
        if spec.failure_target is not None:
            if spec.failure_target == spec.stage_id:
                raise WorkflowError("invalid_failure_target", "failure_target cannot be self")
            if spec.failure_target not in by_id:
                raise WorkflowError("unknown_dependency", f"unknown failure_target {spec.failure_target}")
    topological_order({spec.stage_id: spec.to_dict() for spec in parsed})
    return tuple(parsed)


def topological_order(stages: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Return deterministic topological order of stages, failing closed on any cycle."""
    in_degree: dict[str, int] = {}
    children: dict[str, list[str]] = {sid: [] for sid in stages}
    for sid, stage in stages.items():
        deps = stage.get("depends_on") or ()
        in_degree[sid] = len(deps)
        for dep in deps:
            if dep not in stages:
                raise WorkflowError("unknown_dependency", f"{sid} depends on unknown {dep}")
            children[dep].append(sid)

    def _key(sid: str) -> tuple[int, str]:
        try:
            prio = _STAGE_PRIORITY[StageKind(stages[sid].get("kind"))]
        except ValueError:
            prio = len(_STAGE_PRIORITY)
        return (prio, sid)

    heap = [_key(sid) for sid, deg in in_degree.items() if deg == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        _, current = heapq.heappop(heap)
        order.append(current)
        for nxt in children[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heapq.heappush(heap, _key(nxt))
    if len(order) != len(stages):
        raise WorkflowError("workflow_cycle", "workflow DAG contains a dependency cycle")
    return order


def topological_layers(stages: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    """Compute zero-based longest-path topological layer for every stage."""
    order = topological_order(stages)
    layers: dict[str, int] = {}
    for sid in order:
        deps = stages[sid].get("depends_on") or ()
        layers[sid] = 0 if not deps else 1 + max(layers[dep] for dep in deps)
    return layers


def downstream_stages(stages: Mapping[str, Mapping[str, Any]], start_id: str) -> list[str]:
    """Return all transitively downstream stage IDs in topological order."""
    children: dict[str, list[str]] = {sid: [] for sid in stages}
    for sid, stage in stages.items():
        for dep in stage.get("depends_on") or ():
            children[dep].append(sid)
    visited: set[str] = set()
    queue: deque[str] = deque(children.get(start_id, ()))
    while queue:
        current = queue.popleft()
        if current not in visited:
            visited.add(current)
            queue.extend(nxt for nxt in children.get(current, ()) if nxt not in visited)
    return [sid for sid in topological_order(stages) if sid in visited]


def upstream_stages(stages: Mapping[str, Mapping[str, Any]], start_id: str) -> set[str]:
    """Return all transitively upstream stage IDs."""
    visited: set[str] = set()
    queue: deque[str] = deque(stages[start_id].get("depends_on") or ())
    while queue:
        current = queue.popleft()
        if current not in visited and current in stages:
            visited.add(current)
            queue.extend(stages[current].get("depends_on") or ())
    return visited
