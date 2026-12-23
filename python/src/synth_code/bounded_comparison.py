"""Bounded comparisons, rival hypotheses, held-out confirmation guards, and classification (SYN-6506)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Any

from .cohort_selection import (
    CohortRefused,
    canonical_digest,
    require_nonempty_str,
    require_sha256,
)
from .limits import LIMITS
from .views.paired import unit_compatibility

__all__ = [
    "AblationDescriptor",
    "BoundedComparisonCoordinator",
    "CheckpointDescriptor",
    "ClassificationReport",
    "ComparisonDescriptor",
    "ComparisonRefusalCode",
    "ComparisonRefused",
    "DecisionKind",
    "DecisionReceipt",
    "DispatchStatus",
    "ExecutionMode",
    "OutcomeClassification",
    "PredictionSpec",
    "PublicComparisonBackend",
    "PublicComparisonOutcome",
    "ResourceEnvelope",
    "RivalHypothesis",
    "SplitManifest",
    "SplitMeasurement",
    "SplitRole",
    "WorkspaceComparisonArtifacts",
    "WorktreeDescriptor",
    "check_budget_envelope",
    "classify_comparison_outcome",
    "execute_public_bounded_comparison",
    "require_public_comparison_backend",
    "resolve_public_comparison_artifacts",
    "validate_confirmation_split",
]

_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_DISALLOWED_PUBLIC_BACKENDS = frozenset({"script_launch", "monitor_probe"})


class PublicComparisonBackend(StrEnum):
    """Approved execution backends for bounded comparisons on public builds."""

    WORKSPACE_EVALUATOR = "workspace_evaluator"
    PRECOMPUTED_PAIRED_MEASUREMENTS = "precomputed_paired_measurements"


class ComparisonRefusalCode(StrEnum):
    """Closed set of fail-closed refusal codes for SYN-6506 bounded comparisons."""

    INVALID_SCHEMA = "comparison_invalid_schema"
    UNKNOWN_FIELDS = "comparison_unknown_fields"
    INVALID_DIGEST = "comparison_invalid_digest"
    WORKTREE_NOT_ISOLATED = "comparison_worktree_not_isolated"
    ABLATION_NOT_SINGLE_CHANGE = "comparison_ablation_not_single_change"
    SPLIT_LEAKAGE_REFUSED = "split_leakage_refused"
    BUDGET_REFUSED = "comparison_budget_refused"
    GRANT_EXCEEDED = "comparison_grant_exceeded"
    SELECTION_CHANGED = "comparison_selection_changed"
    APPROVAL_DENIED = "comparison_approval_denied"
    PREVIEW_DIGEST_MISMATCH = "comparison_preview_digest_mismatch"
    OPERATION_CONFLICT = "comparison_operation_conflict"
    OPERATION_UNKNOWN = "comparison_operation_unknown"
    INCOMPARABLE = "comparison_incomparable"
    BATCH_LIMIT_EXCEEDED = "comparison_batch_limit_exceeded"
    WORKSPACE_ARTIFACT_MISSING = "comparison_workspace_artifact_missing"
    EXECUTION_BACKEND_UNAVAILABLE = "comparison_execution_backend_unavailable"


class ComparisonRefused(ValueError):
    """Typed boundary refusal ensuring refused comparisons execute zero dispatches."""

    def __init__(
        self,
        code: ComparisonRefusalCode,
        detail: str,
        *,
        stage: str = "validation",
        cause: str | None = None,
    ) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.stage = stage
        self.cause = code.value if cause is None else cause
        self.detail = detail

    def to_payload(self) -> dict[str, str]:
        return {
            "code": self.code.value,
            "stage": self.stage,
            "cause": self.cause,
            "detail": self.detail,
        }


def _req_str(value: object, field: str, *, max_chars: int = LIMITS.plugin_host_identity_chars_max) -> str:
    try:
        return require_nonempty_str(value, field, max_chars=max_chars)
    except CohortRefused as exc:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, exc.detail) from exc


def _req_sha(value: object, field: str) -> str:
    try:
        return require_sha256(value, field)
    except CohortRefused as exc:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_DIGEST, exc.detail) from exc


def _req_finite(value: object, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 1e308:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, f"Field {field!r} must be finite.")
    return value


def _req_seeds(seeds: Sequence[int], field: str, *, allow_empty: bool = False) -> tuple[int, ...]:
    if not allow_empty and not seeds:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, f"{field} must be non-empty.")
    if len(seeds) > LIMITS.hillclimb_glyph_heldout_pairs_max:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, f"{field} exceeds heldout pairs max.")
    out: list[int] = []
    seen: set[int] = set()
    for seed in seeds:
        if type(seed) is not int or seed < 0 or seed in seen:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, f"Invalid or duplicate seed in {field}.")
        seen.add(seed)
        out.append(seed)
    return tuple(sorted(out))


class SplitRole(StrEnum):
    DISCOVERY = "discovery"
    TRAIN = "train"
    DEV = "dev"
    HELD_OUT_CONFIRMATION = "held_out_confirmation"


class ExecutionMode(StrEnum):
    CHECKPOINT_CONTINUATION = "checkpoint_continuation"
    MATCHED_SEED_RERUN = "matched_seed_rerun"
    ABLATION_RERUN = "ablation_rerun"


class OutcomeClassification(StrEnum):
    CONFIRMED_GAIN = "confirmed_gain"
    GAIN_REVERSED = "gain_reversed"
    NON_REPRODUCED = "non_reproduced"
    INCOMPARABLE = "incomparable"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class DecisionKind(StrEnum):
    APPROVE = "approve"
    DENY = "deny"
    STOP_PRESERVE_NEGATIVE = "stop_preserve_negative"


class DispatchStatus(StrEnum):
    PREVIEW_ONLY = "preview_only"
    DENIED = "denied"
    STOPPED = "stopped"
    DISPATCHED = "dispatched"
    IN_DOUBT_ACK_LOST = "in_doubt_ack_lost"
    RECONCILED = "reconciled"
    COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class PredictionSpec:
    """Pre-run prediction kept distinct from post-run measured outcomes."""

    hypothesis_id: str
    metric: str
    unit: str
    expected_direction: str
    min_effect_delta: float
    distinguishing_signal: str

    def __post_init__(self) -> None:
        for k, v in (("hypothesis_id", self.hypothesis_id), ("metric", self.metric), ("unit", self.unit)):
            _req_str(v, f"prediction.{k}")
        if self.expected_direction not in {"positive", "negative", "null"}:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, f"Invalid direction {self.expected_direction!r}.")
        if _req_finite(self.min_effect_delta, "min_effect_delta") < 0:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "min_effect_delta must be >= 0.")
        _req_str(self.distinguishing_signal, "distinguishing_signal", max_chars=LIMITS.user_message_bytes_max)

    def to_payload(self) -> dict[str, Any]:
        return {"hypothesis_id": self.hypothesis_id, "metric": self.metric, "unit": self.unit, "expected_direction": self.expected_direction, "min_effect_delta": self.min_effect_delta, "distinguishing_signal": self.distinguishing_signal}


@dataclass(frozen=True, slots=True)
class RivalHypothesis:
    """Leading or rival explanation proposed before running a bounded comparison."""

    hypothesis_id: str
    title: str
    explanation: str
    proposed_by: str
    is_leading: bool
    distinguishing_test: str
    prediction: PredictionSpec
    evidence_record_ids: tuple[str, ...]
    revision_sha256: str

    @classmethod
    def create(cls, *, hypothesis_id: str, title: str, explanation: str, proposed_by: str, is_leading: bool, distinguishing_test: str, prediction: PredictionSpec, evidence_record_ids: Sequence[str]) -> RivalHypothesis:
        _req_str(hypothesis_id, "hypothesis_id")
        _req_str(title, "title", max_chars=LIMITS.notice_title_chars)
        _req_str(explanation, "explanation", max_chars=LIMITS.user_message_bytes_max)
        _req_str(proposed_by, "proposed_by")
        _req_str(distinguishing_test, "distinguishing_test", max_chars=LIMITS.user_message_bytes_max)
        if type(is_leading) is not bool or prediction.hypothesis_id != hypothesis_id:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "Invalid is_leading or prediction.hypothesis_id.")
        if not evidence_record_ids or len(evidence_record_ids) > LIMITS.sim_output_evidence_refs_max:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "Invalid evidence_record_ids count.")
        refs = tuple(sorted({_req_str(r, "evidence_record_id") for r in evidence_record_ids}))
        body = {"hypothesis_id": hypothesis_id, "title": title, "explanation": explanation, "proposed_by": proposed_by, "is_leading": is_leading, "distinguishing_test": distinguishing_test, "prediction": prediction.to_payload(), "evidence_record_ids": list(refs)}
        return cls(hypothesis_id, title, explanation, proposed_by, is_leading, distinguishing_test, prediction, refs, canonical_digest(body))

    def to_payload(self) -> dict[str, Any]:
        return {"hypothesis_id": self.hypothesis_id, "title": self.title, "explanation": self.explanation, "proposed_by": self.proposed_by, "is_leading": self.is_leading, "distinguishing_test": self.distinguishing_test, "prediction": self.prediction.to_payload(), "evidence_record_ids": list(self.evidence_record_ids), "revision_sha256": self.revision_sha256}


def _norm_posix(path: str, field: str) -> PurePosixPath:
    cleaned = _req_str(path, field, max_chars=LIMITS.wire_identifier_max)
    parsed = PurePosixPath(cleaned)
    if ".." in parsed.parts:
        raise ComparisonRefused(ComparisonRefusalCode.WORKTREE_NOT_ISOLATED, f"{field} cannot contain '..'.")
    return parsed


@dataclass(frozen=True, slots=True)
class WorktreeDescriptor:
    """Declares an isolated worktree target; never creates or mutates files on preview."""

    worktree_id: str
    base_commit_sha: str
    source_worktree_path: str
    isolated_path: str
    branch_name: str
    read_only_preview: bool = True

    def __post_init__(self) -> None:
        _req_str(self.worktree_id, "worktree_id")
        if not isinstance(self.base_commit_sha, str) or _COMMIT_SHA_RE.fullmatch(self.base_commit_sha) is None:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_DIGEST, "base_commit_sha must be 40 or 64 lowercase hex.")
        src, iso = _norm_posix(self.source_worktree_path, "source_worktree_path"), _norm_posix(self.isolated_path, "isolated_path")
        if iso == src or src.is_relative_to(iso) or iso.is_relative_to(src):
            raise ComparisonRefused(ComparisonRefusalCode.WORKTREE_NOT_ISOLATED, "isolated_path must be disjoint from source_worktree_path.")
        _req_str(self.branch_name, "branch_name")
        if type(self.read_only_preview) is not bool:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "read_only_preview must be boolean.")

    def to_payload(self) -> dict[str, Any]:
        return {"worktree_id": self.worktree_id, "base_commit_sha": self.base_commit_sha, "source_worktree_path": self.source_worktree_path, "isolated_path": self.isolated_path, "branch_name": self.branch_name, "read_only_preview": self.read_only_preview}


@dataclass(frozen=True, slots=True)
class AblationDescriptor:
    """Enforces a strict one-change ablation descriptor."""

    ablation_id: str
    parameter_name: str
    baseline_value: Any
    candidate_value: Any
    changed_keys: tuple[str, ...]

    def __post_init__(self) -> None:
        _req_str(self.ablation_id, "ablation_id")
        _req_str(self.parameter_name, "parameter_name")
        if len(self.changed_keys) != 1 or self.changed_keys[0] != self.parameter_name:
            raise ComparisonRefused(ComparisonRefusalCode.ABLATION_NOT_SINGLE_CHANGE, "One-change ablation requires exactly parameter_name in changed_keys.")
        if self.baseline_value == self.candidate_value:
            raise ComparisonRefused(ComparisonRefusalCode.ABLATION_NOT_SINGLE_CHANGE, "Ablation candidate_value must differ from baseline_value.")
        canonical_digest({"b": self.baseline_value, "c": self.candidate_value})

    def to_payload(self) -> dict[str, Any]:
        return {"ablation_id": self.ablation_id, "parameter_name": self.parameter_name, "baseline_value": self.baseline_value, "candidate_value": self.candidate_value, "changed_keys": list(self.changed_keys)}


@dataclass(frozen=True, slots=True)
class CheckpointDescriptor:
    """Distinguishes checkpoint continuation from matched-seed or ablation reruns."""

    execution_mode: ExecutionMode
    matched_seed_roster: tuple[int, ...]
    checkpoint_sha256: str | None = None
    checkpoint_step: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "matched_seed_roster", _req_seeds(self.matched_seed_roster, "matched_seed_roster"))
        if self.execution_mode is ExecutionMode.CHECKPOINT_CONTINUATION:
            _req_sha(self.checkpoint_sha256, "checkpoint_sha256")
            if type(self.checkpoint_step) is not int or self.checkpoint_step < 0:
                raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "checkpoint_step must be >= 0.")
        elif self.checkpoint_sha256 is not None:
            _req_sha(self.checkpoint_sha256, "checkpoint_sha256")

    def to_payload(self) -> dict[str, Any]:
        return {"execution_mode": self.execution_mode.value, "matched_seed_roster": list(self.matched_seed_roster), "checkpoint_sha256": self.checkpoint_sha256, "checkpoint_step": self.checkpoint_step}


@dataclass(frozen=True, slots=True)
class SplitManifest:
    """Declares a split role, immutable seed roster, and any prior exposed seeds."""

    split_id: str
    role: SplitRole
    seed_ids: tuple[int, ...]
    exposed_seed_ids: tuple[int, ...]
    split_sha256: str

    @classmethod
    def create(cls, *, split_id: str, role: SplitRole, seed_ids: Sequence[int], exposed_seed_ids: Sequence[int] = ()) -> SplitManifest:
        _req_str(split_id, "split_id")
        seeds = _req_seeds(seed_ids, "seed_ids")
        exposed = _req_seeds(exposed_seed_ids, "exposed_seed_ids", allow_empty=True)
        return cls(split_id, role, seeds, exposed, canonical_digest({"split_id": split_id, "role": role.value, "seed_ids": list(seeds)}))

    def to_payload(self) -> dict[str, Any]:
        return {"split_id": self.split_id, "role": self.role.value, "seed_ids": list(self.seed_ids), "exposed_seed_ids": list(self.exposed_seed_ids), "split_sha256": self.split_sha256}


def validate_confirmation_split(discovery_split: SplitManifest, confirmation_split: SplitManifest) -> None:
    """Fail closed with `split_leakage_refused` if confirmation reuses discovery/train/dev or exposed seeds."""
    if confirmation_split.role is not SplitRole.HELD_OUT_CONFIRMATION:
        raise ComparisonRefused(ComparisonRefusalCode.SPLIT_LEAKAGE_REFUSED, f"Confirmation requires held_out_confirmation role, got {confirmation_split.role.value!r}.")
    if confirmation_split.split_id == discovery_split.split_id or confirmation_split.split_sha256 == discovery_split.split_sha256:
        raise ComparisonRefused(ComparisonRefusalCode.SPLIT_LEAKAGE_REFUSED, "Confirmation split must differ from discovery/training split.")
    contaminated = set(discovery_split.seed_ids) | set(discovery_split.exposed_seed_ids) | set(confirmation_split.exposed_seed_ids)
    if overlap := sorted(set(confirmation_split.seed_ids) & contaminated):
        raise ComparisonRefused(ComparisonRefusalCode.SPLIT_LEAKAGE_REFUSED, f"Confirmation overlaps discovery/exposed seeds: {overlap}.")


@dataclass(frozen=True, slots=True)
class ResourceEnvelope:
    """Explicit spend (`_micros`) and wall-time (`_seconds`) bounds; None cost is never zero."""

    estimated_cost_micros: int | None
    max_cost_micros: int
    estimated_wall_seconds: int
    max_wall_seconds: int
    max_branches: int = 1

    def __post_init__(self) -> None:
        if self.estimated_cost_micros is not None and (type(self.estimated_cost_micros) is not int or self.estimated_cost_micros < 0):
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "estimated_cost_micros must be None or int >= 0.")
        if type(self.max_cost_micros) is not int or self.max_cost_micros < 0:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "max_cost_micros must be int >= 0.")
        if type(self.estimated_wall_seconds) is not int or self.estimated_wall_seconds <= 0:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "estimated_wall_seconds must be > 0.")
        if type(self.max_wall_seconds) is not int or not (0 < self.max_wall_seconds <= LIMITS.research_job_timeout_seconds_max):
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "max_wall_seconds out of bounds.")
        if type(self.max_branches) is not int or not (1 <= self.max_branches <= LIMITS.rex_pick_choices_max):
            raise ComparisonRefused(ComparisonRefusalCode.BATCH_LIMIT_EXCEEDED, "max_branches out of bounds.")

    def to_payload(self) -> dict[str, Any]:
        return {"estimated_cost_micros": self.estimated_cost_micros, "max_cost_micros": self.max_cost_micros, "estimated_wall_seconds": self.estimated_wall_seconds, "max_wall_seconds": self.max_wall_seconds, "max_branches": self.max_branches}


def check_budget_envelope(envelope: ResourceEnvelope, *, grant_remaining_micros: int, grant_max_wall_seconds: int) -> None:
    """Refuse missing, over-cap, or over-grant resource estimates without executing anything."""
    if envelope.estimated_cost_micros is None:
        raise ComparisonRefused(ComparisonRefusalCode.BUDGET_REFUSED, "Cost estimate unavailable; missing spend cannot coalesce to 0.")
    if envelope.estimated_cost_micros > envelope.max_cost_micros:
        raise ComparisonRefused(ComparisonRefusalCode.BUDGET_REFUSED, f"Cost {envelope.estimated_cost_micros} exceeds max {envelope.max_cost_micros}.")
    if envelope.estimated_wall_seconds > envelope.max_wall_seconds:
        raise ComparisonRefused(ComparisonRefusalCode.BUDGET_REFUSED, f"Wall {envelope.estimated_wall_seconds}s exceeds max {envelope.max_wall_seconds}s.")
    if envelope.estimated_cost_micros > grant_remaining_micros:
        raise ComparisonRefused(ComparisonRefusalCode.GRANT_EXCEEDED, f"Cost {envelope.estimated_cost_micros} exceeds grant {grant_remaining_micros}.")
    if envelope.estimated_wall_seconds > grant_max_wall_seconds:
        raise ComparisonRefused(ComparisonRefusalCode.GRANT_EXCEEDED, f"Wall {envelope.estimated_wall_seconds}s exceeds grant {grant_max_wall_seconds}s.")


@dataclass(frozen=True, slots=True)
class ComparisonDescriptor:
    """Immutable descriptor binding recipe, baseline, split, evaluator, worktree, caps, and operation ID."""

    operation_id: str
    selection_revision_sha256: str
    recipe_id: str
    recipe_sha256: str
    baseline_policy_sha256: str
    candidate_policy_sha256: str
    evaluator_id: str
    evaluator_sha256: str
    metric: str
    unit: str
    discovery_split: SplitManifest
    confirmation_split: SplitManifest | None
    worktree: WorktreeDescriptor
    checkpoint: CheckpointDescriptor
    ablation: AblationDescriptor | None
    hypotheses: tuple[RivalHypothesis, ...]
    envelope: ResourceEnvelope
    cheapest_informative_rank: int
    preview_digest_sha256: str

    @classmethod
    def create(cls, *, operation_id: str, selection_revision_sha256: str, recipe_id: str, recipe_sha256: str, baseline_policy_sha256: str, candidate_policy_sha256: str, evaluator_id: str, evaluator_sha256: str, metric: str, unit: str, discovery_split: SplitManifest, worktree: WorktreeDescriptor, checkpoint: CheckpointDescriptor, hypotheses: Sequence[RivalHypothesis], envelope: ResourceEnvelope, confirmation_split: SplitManifest | None = None, ablation: AblationDescriptor | None = None, cheapest_informative_rank: int = 1) -> ComparisonDescriptor:
        for k, v in (("operation_id", operation_id), ("recipe_id", recipe_id), ("evaluator_id", evaluator_id), ("metric", metric), ("unit", unit)):
            _req_str(v, k)
        for k, v in (("selection_revision_sha256", selection_revision_sha256), ("recipe_sha256", recipe_sha256), ("baseline_policy_sha256", baseline_policy_sha256), ("candidate_policy_sha256", candidate_policy_sha256), ("evaluator_sha256", evaluator_sha256)):
            _req_sha(v, k)
        if confirmation_split is not None:
            validate_confirmation_split(discovery_split, confirmation_split)
        if checkpoint.execution_mode is ExecutionMode.ABLATION_RERUN and ablation is None:
            raise ComparisonRefused(ComparisonRefusalCode.ABLATION_NOT_SINGLE_CHANGE, "ABLATION_RERUN requires an AblationDescriptor.")
        if not hypotheses or len(hypotheses) > LIMITS.rex_pick_choices_max or len({h.hypothesis_id for h in hypotheses}) != len(hypotheses):
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "Comparison requires unique, bounded hypotheses.")
        if type(cheapest_informative_rank) is not int or cheapest_informative_rank < 1:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "cheapest_informative_rank must be >= 1.")
        ordered = tuple(sorted(hypotheses, key=lambda h: h.hypothesis_id))
        body = {"operation_id": operation_id, "selection_revision_sha256": selection_revision_sha256, "recipe_id": recipe_id, "recipe_sha256": recipe_sha256, "baseline_policy_sha256": baseline_policy_sha256, "candidate_policy_sha256": candidate_policy_sha256, "evaluator_id": evaluator_id, "evaluator_sha256": evaluator_sha256, "metric": metric, "unit": unit, "discovery_split": discovery_split.to_payload(), "confirmation_split": confirmation_split.to_payload() if confirmation_split else None, "worktree": worktree.to_payload(), "checkpoint": checkpoint.to_payload(), "ablation": ablation.to_payload() if ablation else None, "hypotheses": [h.to_payload() for h in ordered], "envelope": envelope.to_payload(), "cheapest_informative_rank": cheapest_informative_rank}
        return cls(operation_id, selection_revision_sha256, recipe_id, recipe_sha256, baseline_policy_sha256, candidate_policy_sha256, evaluator_id, evaluator_sha256, metric, unit, discovery_split, confirmation_split, worktree, checkpoint, ablation, ordered, envelope, cheapest_informative_rank, canonical_digest(body))

    def to_preview_payload(self) -> dict[str, Any]:
        """Pure read-only preview payload (zero execution, zero spend, zero worktree mutation)."""
        return {"status": DispatchStatus.PREVIEW_ONLY.value, "operation_id": self.operation_id, "preview_digest_sha256": self.preview_digest_sha256, "selection_revision_sha256": self.selection_revision_sha256, "execution_mode": self.checkpoint.execution_mode.value, "worktree_isolated_path": self.worktree.isolated_path, "read_only_preview": True, "dispatches": 0, "spend_micros": 0, "metric": self.metric, "unit": self.unit, "discovery_split": self.discovery_split.split_id, "confirmation_split": self.confirmation_split.split_id if self.confirmation_split else None, "envelope": self.envelope.to_payload(), "hypotheses": [{"id": h.hypothesis_id, "title": h.title, "is_leading": h.is_leading, "prediction": h.prediction.to_payload()} for h in self.hypotheses]}


@dataclass(frozen=True, slots=True)
class SplitMeasurement:
    """Post-run measured outcome for one split; missing means stay None."""

    split_role: SplitRole
    split_id: str
    evaluator_id: str
    evaluator_sha256: str
    metric: str
    unit: str
    baseline_mean: float | None
    candidate_mean: float | None
    delta: float | None
    paired_count: int
    total_count: int
    execution_mode_observed: ExecutionMode
    replicate_deltas: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        for k, v in (("split_id", self.split_id), ("evaluator_id", self.evaluator_id), ("metric", self.metric), ("unit", self.unit)):
            _req_str(v, k)
        _req_sha(self.evaluator_sha256, "evaluator_sha256")
        if type(self.paired_count) is not int or type(self.total_count) is not int or self.paired_count < 0 or self.total_count < self.paired_count:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "Invalid paired_count/total_count.")
        for k, v in (("baseline_mean", self.baseline_mean), ("candidate_mean", self.candidate_mean), ("delta", self.delta)):
            if v is not None:
                _req_finite(v, k)
        for item in self.replicate_deltas:
            _req_finite(item, "replicate_delta")


def validate_measurement_binding(
    descriptor: ComparisonDescriptor,
    measurement: SplitMeasurement | None,
    split: SplitManifest | None,
    *,
    label: str,
) -> None:
    """Bind a measured aggregate to the split and evaluator authorized by the preview."""
    if measurement is None:
        return
    if (
        split is None
        or measurement.split_id != split.split_id
        or measurement.split_role is not split.role
        or measurement.total_count != len(split.seed_ids)
    ):
        raise ComparisonRefused(
            ComparisonRefusalCode.INCOMPARABLE,
            f"{label} does not match the planned split and seed count.",
        )
    if (
        measurement.evaluator_id != descriptor.evaluator_id
        or measurement.evaluator_sha256 != descriptor.evaluator_sha256
        or measurement.metric != descriptor.metric
        or unit_compatibility(descriptor.unit, measurement.unit) is not None
        or measurement.execution_mode_observed is not descriptor.checkpoint.execution_mode
    ):
        raise ComparisonRefused(
            ComparisonRefusalCode.INCOMPARABLE,
            f"{label} does not match the planned evaluator, metric, unit, or execution mode.",
        )


@dataclass(frozen=True, slots=True)
class ClassificationReport:
    """Explicit classification of discovery vs held-out confirmation plus hypothesis adjudication."""

    classification: OutcomeClassification
    reason: str
    discovery_delta: float | None
    confirmation_delta: float | None
    metric: str
    discovery_unit: str
    confirmation_unit: str
    execution_mode_observed: ExecutionMode
    winning_hypothesis_ids: tuple[str, ...]
    refuted_hypothesis_ids: tuple[str, ...]
    preserve_negative_result: bool
    revision_sha256: str

    def to_view_payload(self, *, title: str, hypotheses: Sequence[RivalHypothesis] = (), discovery: SplitMeasurement | None = None, confirmation: SplitMeasurement | None = None, decision: str | None = None) -> dict[str, Any]:
        return {"title": title, "classification": self.classification.value, "reason": self.reason, "execution_mode": self.execution_mode_observed.value, "metric": self.metric, "discovery_unit": self.discovery_unit, "confirmation_unit": self.confirmation_unit, "discovery_delta": self.discovery_delta, "confirmation_delta": self.confirmation_delta, "discovery_pairs": (discovery.paired_count, discovery.total_count) if discovery else None, "confirmation_pairs": (confirmation.paired_count, confirmation.total_count) if confirmation else None, "winning_hypothesis_ids": list(self.winning_hypothesis_ids), "refuted_hypothesis_ids": list(self.refuted_hypothesis_ids), "preserve_negative_result": self.preserve_negative_result, "hypotheses": [{"id": h.hypothesis_id, "title": h.title, "is_leading": h.is_leading, "direction": h.prediction.expected_direction, "min_delta": h.prediction.min_effect_delta, "unit": h.prediction.unit} for h in hypotheses], "decision": decision}


def _adjudicate(hypotheses: Sequence[RivalHypothesis], confirmation: SplitMeasurement, conf_delta: Fraction) -> tuple[tuple[str, ...], tuple[str, ...]]:
    winners: list[str] = []
    refuted: list[str] = []
    for hyp in sorted(hypotheses, key=lambda h: h.hypothesis_id):
        pred = hyp.prediction
        if pred.metric != confirmation.metric or unit_compatibility(pred.unit, confirmation.unit) is not None:
            continue
        bound = Fraction(str(pred.min_effect_delta))
        if pred.expected_direction == "positive":
            ok = conf_delta > 0 and conf_delta >= bound
        elif pred.expected_direction == "negative":
            ok = conf_delta < 0 and conf_delta <= -bound
        else:
            ok = abs(conf_delta) <= bound
        (winners if ok else refuted).append(hyp.hypothesis_id)
    return tuple(winners), tuple(refuted)


def classify_comparison_outcome(
    discovery: SplitMeasurement,
    confirmation: SplitMeasurement,
    *,
    min_effect_delta: float = 0.0,
    min_pairs: int = 1,
    hypotheses: Sequence[RivalHypothesis] = (),
    discovery_split: SplitManifest | None = None,
    confirmation_split: SplitManifest | None = None,
) -> ClassificationReport:
    """Classify discovery vs separate held-out confirmation without silently dropping incompatibilities."""
    thresh = Fraction(str(_req_finite(min_effect_delta, "min_effect_delta")))
    if thresh < 0 or type(min_pairs) is not int or min_pairs < 1:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "Invalid min_effect_delta or min_pairs.")
    if discovery_split is not None and confirmation_split is not None:
        validate_confirmation_split(discovery_split, confirmation_split)
    if confirmation.split_role is not SplitRole.HELD_OUT_CONFIRMATION or confirmation.split_id == discovery.split_id:
        raise ComparisonRefused(ComparisonRefusalCode.SPLIT_LEAKAGE_REFUSED, "Confirmation must use a separate held_out_confirmation split.")

    def _finish(kind: OutcomeClassification, reason: str, winners: tuple[str, ...] = (), refuted: tuple[str, ...] = ()) -> ClassificationReport:
        preserve = kind in (OutcomeClassification.GAIN_REVERSED, OutcomeClassification.NON_REPRODUCED)
        rev = canonical_digest({"c": kind.value, "r": reason, "m": discovery.metric, "d": discovery.delta, "h": confirmation.delta, "mode": confirmation.execution_mode_observed.value, "w": list(winners), "f": list(refuted)})
        return ClassificationReport(kind, reason, discovery.delta, confirmation.delta, discovery.metric, discovery.unit, confirmation.unit, confirmation.execution_mode_observed, winners, refuted, preserve, rev)

    if discovery.metric != confirmation.metric:
        return _finish(OutcomeClassification.INCOMPARABLE, f"metric differs ({discovery.metric!r} vs {confirmation.metric!r})")
    if discovery.evaluator_id != confirmation.evaluator_id or discovery.evaluator_sha256 != confirmation.evaluator_sha256:
        return _finish(OutcomeClassification.INCOMPARABLE, "evaluator differs between discovery and confirmation")
    if (uerr := unit_compatibility(discovery.unit, confirmation.unit)) is not None:
        return _finish(OutcomeClassification.INCOMPARABLE, f"{uerr} ({discovery.unit!r} vs {confirmation.unit!r})")
    if discovery.delta is None or confirmation.delta is None or discovery.paired_count < min_pairs or confirmation.paired_count < min_pairs:
        return _finish(OutcomeClassification.INSUFFICIENT_EVIDENCE, "unmeasured delta or paired_count below min_pairs")

    disc, conf = Fraction(str(discovery.delta)), Fraction(str(confirmation.delta))
    winners, refuted = _adjudicate(hypotheses, confirmation, conf)
    if disc > thresh:
        if conf < 0:
            return _finish(OutcomeClassification.GAIN_REVERSED, "apparent discovery gain reversed sign on holdout", winners, refuted)
        if conf <= thresh:
            return _finish(OutcomeClassification.NON_REPRODUCED, "discovery gain did not reproduce above threshold on holdout", winners, refuted)
        if confirmation.replicate_deltas:
            reps = [Fraction(str(v)) for v in confirmation.replicate_deltas]
            if sum(1 for v in reps if v > thresh) * 2 <= len(reps):
                return _finish(OutcomeClassification.NON_REPRODUCED, "effect failed majority matched-seed replication", winners, refuted)
        return _finish(OutcomeClassification.CONFIRMED_GAIN, "discovery gain confirmed on held-out split", winners, refuted)
    if disc < -thresh and conf > thresh:
        return _finish(OutcomeClassification.GAIN_REVERSED, "discovery drop reversed sign on holdout", winners, refuted)
    return _finish(OutcomeClassification.NON_REPRODUCED, "no gain exceeding threshold on discovery split", winners, refuted)


@dataclass(frozen=True, slots=True)
class DecisionReceipt:
    """Durable decision/dispatch receipt preserving negative outcomes and operation fencing."""

    operation_id: str
    preview_digest_sha256: str
    selection_revision_sha256: str
    decision: DecisionKind
    status: DispatchStatus
    actor_id: str
    reason: str
    dispatch_count: int
    in_doubt: bool
    execution_mode: ExecutionMode
    result: Mapping[str, Any] | None = None


class BoundedComparisonCoordinator:
    """Preview/approve/deny/reconcile coordinator guaranteeing zero dispatch on preview, denial, or drift."""

    def __init__(self) -> None:
        self._previews: dict[str, ComparisonDescriptor] = {}
        self._receipts: dict[str, DecisionReceipt] = {}
        self._viewers: dict[str, list[str]] = {}
        self.total_dispatches: int = 0

    def preview(self, descriptor: ComparisonDescriptor) -> dict[str, Any]:
        """Stage read-only preview with zero mutation, zero dispatch, and zero spend."""
        existing = self._previews.get(descriptor.operation_id)
        if existing is not None and existing.preview_digest_sha256 != descriptor.preview_digest_sha256:
            raise ComparisonRefused(ComparisonRefusalCode.OPERATION_CONFLICT, f"Operation {descriptor.operation_id!r} digest conflict.")
        self._previews[descriptor.operation_id] = descriptor
        return descriptor.to_preview_payload()

    def attach_viewer(self, operation_id: str, viewer_id: str) -> dict[str, Any]:
        """Second attach opens viewer against retained state with zero additional dispatch."""
        _req_str(viewer_id, "viewer_id")
        desc = self._previews.get(operation_id)
        if desc is None:
            raise ComparisonRefused(ComparisonRefusalCode.OPERATION_UNKNOWN, f"Unknown operation {operation_id!r}.")
        viewers = self._viewers.setdefault(operation_id, [])
        if viewer_id not in viewers:
            viewers.append(viewer_id)
        receipt = self._receipts.get(operation_id)
        return {"operation_id": operation_id, "preview_digest_sha256": desc.preview_digest_sha256, "status": receipt.status.value if receipt else DispatchStatus.PREVIEW_ONLY.value, "attached_viewers": tuple(viewers), "dispatch_count": receipt.dispatch_count if receipt else 0, "additional_dispatches": 0}

    def _record_non_dispatch(self, desc: ComparisonDescriptor, decision: DecisionKind, status: DispatchStatus, actor_id: str, reason: str) -> DecisionReceipt:
        receipt = DecisionReceipt(desc.operation_id, desc.preview_digest_sha256, desc.selection_revision_sha256, decision, status, actor_id, reason, 0, False, desc.checkpoint.execution_mode)
        self._receipts[desc.operation_id] = receipt
        return receipt

    def decide_and_dispatch(
        self,
        descriptor: ComparisonDescriptor,
        *,
        decision: DecisionKind,
        current_selection_revision: str,
        expected_preview_digest: str,
        grant_remaining_micros: int,
        grant_max_wall_seconds: int,
        actor_id: str,
        reason: str = "",
        dispatch_fn: Callable[[ComparisonDescriptor], Mapping[str, Any]] | None = None,
    ) -> DecisionReceipt:
        _req_str(actor_id, "actor_id")
        existing_desc = self._previews.get(descriptor.operation_id)
        if existing_desc is not None and existing_desc.preview_digest_sha256 != descriptor.preview_digest_sha256:
            raise ComparisonRefused(ComparisonRefusalCode.OPERATION_CONFLICT, "Operation ID conflict.")
        self._previews.setdefault(descriptor.operation_id, descriptor)

        prior = self._receipts.get(descriptor.operation_id)
        if decision is DecisionKind.STOP_PRESERVE_NEGATIVE:
            if prior is not None and prior.dispatch_count > 0:
                raise ComparisonRefused(ComparisonRefusalCode.OPERATION_CONFLICT, "Cannot stop an already-dispatched operation.")
            return self._record_non_dispatch(descriptor, decision, DispatchStatus.STOPPED, actor_id, reason or "stopped_preserving_negative_result")
        if decision is DecisionKind.DENY:
            if prior is not None and prior.dispatch_count > 0:
                raise ComparisonRefused(ComparisonRefusalCode.OPERATION_CONFLICT, "Cannot deny an already-dispatched operation.")
            if prior is not None and prior.status is DispatchStatus.DENIED:
                return prior
            return self._record_non_dispatch(descriptor, decision, DispatchStatus.DENIED, actor_id, reason or "owner_denied")

        if prior is not None:
            if prior.preview_digest_sha256 != expected_preview_digest:
                raise ComparisonRefused(ComparisonRefusalCode.OPERATION_CONFLICT, "Digest mismatch on existing operation.")
            if prior.status in (DispatchStatus.DENIED, DispatchStatus.STOPPED):
                raise ComparisonRefused(ComparisonRefusalCode.APPROVAL_DENIED, "Operation was already denied or stopped; create a new proposal.")
            if prior.status in (DispatchStatus.DISPATCHED, DispatchStatus.RECONCILED, DispatchStatus.COMPLETED, DispatchStatus.IN_DOUBT_ACK_LOST):
                return prior

        if current_selection_revision != descriptor.selection_revision_sha256:
            raise ComparisonRefused(ComparisonRefusalCode.SELECTION_CHANGED, "Selection revision changed after preview.")
        if expected_preview_digest != descriptor.preview_digest_sha256:
            raise ComparisonRefused(ComparisonRefusalCode.PREVIEW_DIGEST_MISMATCH, "Expected preview digest mismatch.")
        if descriptor.confirmation_split is not None:
            validate_confirmation_split(descriptor.discovery_split, descriptor.confirmation_split)
        check_budget_envelope(descriptor.envelope, grant_remaining_micros=grant_remaining_micros, grant_max_wall_seconds=grant_max_wall_seconds)
        if dispatch_fn is None:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "dispatch_fn is required for approve.")
        self.total_dispatches += 1
        try:
            outcome = dict(dispatch_fn(descriptor))
        except TimeoutError:
            receipt = DecisionReceipt(descriptor.operation_id, descriptor.preview_digest_sha256, descriptor.selection_revision_sha256, decision, DispatchStatus.IN_DOUBT_ACK_LOST, actor_id, "ack_timeout_pending_reconciliation", 1, True, descriptor.checkpoint.execution_mode)
            self._receipts[descriptor.operation_id] = receipt
            return receipt
        receipt = DecisionReceipt(descriptor.operation_id, descriptor.preview_digest_sha256, descriptor.selection_revision_sha256, decision, DispatchStatus.DISPATCHED, actor_id, reason or "approved", 1, False, descriptor.checkpoint.execution_mode, outcome)
        self._receipts[descriptor.operation_id] = receipt
        return receipt

    def reconcile_lost_ack(self, operation_id: str, *, lookup_fn: Callable[[str], Mapping[str, Any] | None]) -> DecisionReceipt:
        """Reconcile a lost acknowledgement against its original operation with zero duplicate dispatch."""
        prior = self._receipts.get(operation_id)
        if prior is None:
            raise ComparisonRefused(ComparisonRefusalCode.OPERATION_UNKNOWN, f"Unknown operation {operation_id!r}.")
        if prior.status is not DispatchStatus.IN_DOUBT_ACK_LOST:
            return prior
        found = lookup_fn(operation_id)
        if found is None:
            return prior
        reconciled = DecisionReceipt(prior.operation_id, prior.preview_digest_sha256, prior.selection_revision_sha256, prior.decision, DispatchStatus.RECONCILED, prior.actor_id, "reconciled_from_original_operation", prior.dispatch_count, False, prior.execution_mode, dict(found))
        self._receipts[operation_id] = reconciled
        return reconciled

    def approve_batch(
        self,
        descriptors: Sequence[ComparisonDescriptor],
        *,
        current_selection_revision: str,
        expected_digests: Mapping[str, str],
        grant_remaining_micros: int,
        grant_max_wall_seconds: int,
        actor_id: str,
        dispatch_fn: Callable[[ComparisonDescriptor], Mapping[str, Any]],
    ) -> tuple[DecisionReceipt, ...]:
        """Validate all candidate branches and aggregate spend BEFORE dispatching any branch."""
        if not descriptors or len(descriptors) > LIMITS.rex_pick_choices_max:
            raise ComparisonRefused(ComparisonRefusalCode.BATCH_LIMIT_EXCEEDED, "Batch size out of bounds.")
        if len({d.operation_id for d in descriptors}) != len(descriptors):
            raise ComparisonRefused(ComparisonRefusalCode.OPERATION_CONFLICT, "Duplicate operation_id in batch.")
        total_cost = 0
        for desc in descriptors:
            if desc.selection_revision_sha256 != current_selection_revision:
                raise ComparisonRefused(ComparisonRefusalCode.SELECTION_CHANGED, f"Selection changed for {desc.operation_id!r}.")
            if expected_digests.get(desc.operation_id) != desc.preview_digest_sha256:
                raise ComparisonRefused(ComparisonRefusalCode.PREVIEW_DIGEST_MISMATCH, f"Digest mismatch for {desc.operation_id!r}.")
            if desc.confirmation_split is not None:
                validate_confirmation_split(desc.discovery_split, desc.confirmation_split)
            check_budget_envelope(desc.envelope, grant_remaining_micros=grant_remaining_micros, grant_max_wall_seconds=grant_max_wall_seconds)
            assert desc.envelope.estimated_cost_micros is not None
            total_cost += desc.envelope.estimated_cost_micros
        if total_cost > grant_remaining_micros:
            raise ComparisonRefused(ComparisonRefusalCode.GRANT_EXCEEDED, f"Aggregate cost {total_cost} exceeds grant {grant_remaining_micros}.")
        remaining = grant_remaining_micros
        receipts: list[DecisionReceipt] = []
        for desc in descriptors:
            rec = self.decide_and_dispatch(desc, decision=DecisionKind.APPROVE, current_selection_revision=current_selection_revision, expected_preview_digest=expected_digests[desc.operation_id], grant_remaining_micros=remaining, grant_max_wall_seconds=grant_max_wall_seconds, actor_id=actor_id, dispatch_fn=dispatch_fn)
            assert desc.envelope.estimated_cost_micros is not None
            remaining -= desc.envelope.estimated_cost_micros
            receipts.append(rec)
        return tuple(receipts)


@dataclass(frozen=True, slots=True)
class WorkspaceComparisonArtifacts:
    """Verified, symlink-free workspace artifact paths and SHA-256 digests for bounded comparison."""

    workspace_root: str
    policy_path: str
    evaluator_path: str
    task_path: str | None
    policy_sha256: str
    evaluator_sha256: str
    task_sha256: str | None

    def to_payload(self) -> dict[str, str | None]:
        return {
            "workspace_root": self.workspace_root,
            "policy_path": self.policy_path,
            "evaluator_path": self.evaluator_path,
            "task_path": self.task_path,
            "policy_sha256": self.policy_sha256,
            "evaluator_sha256": self.evaluator_sha256,
            "task_sha256": self.task_sha256,
        }


@dataclass(frozen=True, slots=True)
class PublicComparisonOutcome:
    """Result of executing a public-compatible bounded comparison without script_launch or probes."""

    backend: PublicComparisonBackend
    receipt: DecisionReceipt
    artifacts: WorkspaceComparisonArtifacts | None = None
    classification: ClassificationReport | None = None


def require_public_comparison_backend(
    backend: PublicComparisonBackend | str,
) -> PublicComparisonBackend:
    """Admit only public-compatible comparison backends; refuse beta script_launch and probes."""
    if isinstance(backend, PublicComparisonBackend):
        return backend
    if not isinstance(backend, str) or not backend.strip():
        raise ComparisonRefused(
            ComparisonRefusalCode.EXECUTION_BACKEND_UNAVAILABLE,
            "Execution backend must be a non-empty backend identifier.",
            stage="backend_admission",
            cause="backend_missing",
        )
    cleaned = backend.strip()
    if cleaned in _DISALLOWED_PUBLIC_BACKENDS:
        raise ComparisonRefused(
            ComparisonRefusalCode.EXECUTION_BACKEND_UNAVAILABLE,
            f"Execution backend {cleaned!r} is unavailable on public bounded comparisons; "
            f"use {PublicComparisonBackend.WORKSPACE_EVALUATOR.value!r} or "
            f"{PublicComparisonBackend.PRECOMPUTED_PAIRED_MEASUREMENTS.value!r}.",
            stage="backend_admission",
            cause=f"backend_disallowed:{cleaned}",
        )
    try:
        return PublicComparisonBackend(cleaned)
    except ValueError as exc:
        raise ComparisonRefused(
            ComparisonRefusalCode.EXECUTION_BACKEND_UNAVAILABLE,
            f"Unsupported execution backend {cleaned!r}.",
            stage="backend_admission",
            cause="backend_unknown",
        ) from exc


def _read_workspace_artifact(
    workspace_root: Path,
    rel_path: str,
    *,
    required: bool,
) -> tuple[str, bytes] | None:
    cleaned = _req_str(rel_path, "artifact_path", max_chars=LIMITS.wire_identifier_max)
    if cleaned.startswith(("/", "\\", "~")) or "\\" in cleaned:
        raise ComparisonRefused(
            ComparisonRefusalCode.WORKTREE_NOT_ISOLATED,
            f"Artifact path {cleaned!r} must be relative to workspace_root.",
            stage="artifact_preflight",
            cause=f"invalid_artifact_path:{cleaned}",
        )
    segments = cleaned.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise ComparisonRefused(
            ComparisonRefusalCode.WORKTREE_NOT_ISOLATED,
            f"Artifact path {cleaned!r} contains disallowed traversal segments.",
            stage="artifact_preflight",
            cause=f"invalid_artifact_path:{cleaned}",
        )
    cursor = workspace_root
    for segment in segments:
        cursor = cursor / segment
        if cursor.is_symlink():
            raise ComparisonRefused(
                ComparisonRefusalCode.WORKTREE_NOT_ISOLATED,
                f"Artifact path {cleaned!r} cannot traverse symlinks.",
                stage="artifact_preflight",
                cause=f"symlink_artifact:{cleaned}",
            )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(cursor, flags)
    except FileNotFoundError as exc:
        if not required:
            return None
        raise ComparisonRefused(
            ComparisonRefusalCode.WORKSPACE_ARTIFACT_MISSING,
            f"Required comparison workspace artifact {cleaned!r} is missing under {workspace_root}.",
            stage="artifact_preflight",
            cause=f"missing_artifact:{cleaned}",
        ) from exc
    except OSError as exc:
        raise ComparisonRefused(
            ComparisonRefusalCode.WORKSPACE_ARTIFACT_MISSING,
            f"Comparison workspace artifact {cleaned!r} could not be opened: {exc.strerror or exc}.",
            stage="artifact_preflight",
            cause=f"unreadable_artifact:{cleaned}",
        ) from exc
    limit = LIMITS.workspace_evaluator_input_bytes_max
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode):
            raise ComparisonRefused(
                ComparisonRefusalCode.WORKSPACE_ARTIFACT_MISSING,
                f"Comparison workspace artifact {cleaned!r} must be a regular file.",
                stage="artifact_preflight",
                cause=f"not_regular_file:{cleaned}",
            )
        if meta.st_size > limit:
            raise ComparisonRefused(
                ComparisonRefusalCode.INVALID_SCHEMA,
                f"Comparison workspace artifact {cleaned!r} exceeds maximum input bytes ({limit}).",
                stage="artifact_preflight",
                cause=f"artifact_too_large:{cleaned}",
            )
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ComparisonRefused(
                ComparisonRefusalCode.INVALID_SCHEMA,
                f"Comparison workspace artifact {cleaned!r} grew past maximum input bytes ({limit}).",
                stage="artifact_preflight",
                cause=f"artifact_too_large:{cleaned}",
            )
    return cleaned, data


def resolve_public_comparison_artifacts(
    workspace_root: Path,
    *,
    policy_rel: str = "policy.py",
    evaluator_rel: str = "evaluate.py",
    task_rel: str = "task.json",
    require_task: bool = True,
) -> WorkspaceComparisonArtifacts:
    """Preflight and digest workspace artifacts needed by the public workspace evaluator."""
    if not workspace_root.exists() or not workspace_root.is_dir():
        raise ComparisonRefused(
            ComparisonRefusalCode.WORKSPACE_ARTIFACT_MISSING,
            f"Comparison workspace directory {workspace_root} does not exist.",
            stage="artifact_preflight",
            cause="missing_workspace_root",
        )
    policy = _read_workspace_artifact(workspace_root, policy_rel, required=True)
    evaluator = _read_workspace_artifact(workspace_root, evaluator_rel, required=True)
    task = _read_workspace_artifact(workspace_root, task_rel, required=require_task)
    assert policy is not None and evaluator is not None
    task_path: str | None = None
    task_sha256: str | None = None
    if task is not None:
        task_path, task_bytes = task
        try:
            parsed_task = json.loads(task_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ComparisonRefused(
                ComparisonRefusalCode.INVALID_SCHEMA,
                f"Comparison task manifest {task_path!r} is not valid UTF-8 JSON.",
                stage="artifact_preflight",
                cause=f"invalid_task_json:{task_path}",
            ) from exc
        if not isinstance(parsed_task, dict):
            raise ComparisonRefused(
                ComparisonRefusalCode.INVALID_SCHEMA,
                f"Comparison task manifest {task_path!r} must decode to a JSON object.",
                stage="artifact_preflight",
                cause=f"invalid_task_json:{task_path}",
            )
        task_sha256 = hashlib.sha256(task_bytes).hexdigest()
    return WorkspaceComparisonArtifacts(
        workspace_root=str(workspace_root.resolve()),
        policy_path=policy[0],
        evaluator_path=evaluator[0],
        task_path=task_path,
        policy_sha256=hashlib.sha256(policy[1]).hexdigest(),
        evaluator_sha256=hashlib.sha256(evaluator[1]).hexdigest(),
        task_sha256=task_sha256,
    )


def execute_public_bounded_comparison(
    descriptor: ComparisonDescriptor,
    *,
    backend: PublicComparisonBackend | str,
    decision: DecisionKind,
    current_selection_revision: str,
    expected_preview_digest: str,
    grant_remaining_micros: int,
    grant_max_wall_seconds: int,
    actor_id: str,
    coordinator: BoundedComparisonCoordinator | None = None,
    workspace_root: Path | None = None,
    policy_rel: str = "policy.py",
    evaluator_rel: str = "evaluate.py",
    task_rel: str = "task.json",
    evaluator_fn: Callable[[ComparisonDescriptor, WorkspaceComparisonArtifacts | None], Mapping[str, Any]] | None = None,
    discovery_measurement: SplitMeasurement | None = None,
    confirmation_measurement: SplitMeasurement | None = None,
    min_effect_delta: float = 0.0,
    min_pairs: int = 1,
    reason: str = "",
) -> PublicComparisonOutcome:
    """Run a bounded comparison exclusively over an approved public backend with typed preflight refusals."""
    admitted = require_public_comparison_backend(backend)
    artifacts: WorkspaceComparisonArtifacts | None = None
    if admitted is PublicComparisonBackend.WORKSPACE_EVALUATOR:
        if workspace_root is None:
            raise ComparisonRefused(
                ComparisonRefusalCode.WORKSPACE_ARTIFACT_MISSING,
                "workspace_root is required for the workspace_evaluator backend.",
                stage="artifact_preflight",
                cause="missing_workspace_root",
            )
        artifacts = resolve_public_comparison_artifacts(
            workspace_root,
            policy_rel=policy_rel,
            evaluator_rel=evaluator_rel,
            task_rel=task_rel,
            require_task=True,
        )
        if artifacts.policy_sha256 != descriptor.candidate_policy_sha256:
            raise ComparisonRefused(
                ComparisonRefusalCode.INVALID_DIGEST,
                f"Workspace policy digest does not match descriptor for {artifacts.policy_path!r}.",
                stage="artifact_preflight",
                cause=f"artifact_digest_mismatch:{artifacts.policy_path}",
            )
        if artifacts.evaluator_sha256 != descriptor.evaluator_sha256:
            raise ComparisonRefused(
                ComparisonRefusalCode.INVALID_DIGEST,
                f"Workspace evaluator digest does not match descriptor for {artifacts.evaluator_path!r}.",
                stage="artifact_preflight",
                cause=f"artifact_digest_mismatch:{artifacts.evaluator_path}",
            )
    if (discovery_measurement is None) != (confirmation_measurement is None):
        raise ComparisonRefused(
            ComparisonRefusalCode.INVALID_SCHEMA,
            "Provide both discovery_measurement and confirmation_measurement together.",
            stage="classification",
            cause="incomplete_measurement_pair",
        )
    validate_measurement_binding(
        descriptor, discovery_measurement, descriptor.discovery_split, label="discovery_measurement"
    )
    validate_measurement_binding(
        descriptor, confirmation_measurement, descriptor.confirmation_split,
        label="confirmation_measurement",
    )
    active = BoundedComparisonCoordinator() if coordinator is None else coordinator
    active.preview(descriptor)

    def _dispatch(desc: ComparisonDescriptor) -> Mapping[str, Any]:
        if evaluator_fn is not None:
            return evaluator_fn(desc, artifacts)
        if (
            admitted is PublicComparisonBackend.PRECOMPUTED_PAIRED_MEASUREMENTS
            and discovery_measurement is not None
            and confirmation_measurement is not None
        ):
            return {
                "backend": admitted.value,
                "discovery_split": discovery_measurement.split_id,
                "confirmation_split": confirmation_measurement.split_id,
            }
        raise ComparisonRefused(
            ComparisonRefusalCode.INVALID_SCHEMA,
            "An evaluator_fn (or paired discovery and confirmation measurements for precomputed mode) is required.",
            stage="dispatch",
            cause="missing_evaluator_or_measurements",
        )

    receipt = active.decide_and_dispatch(
        descriptor,
        decision=decision,
        current_selection_revision=current_selection_revision,
        expected_preview_digest=expected_preview_digest,
        grant_remaining_micros=grant_remaining_micros,
        grant_max_wall_seconds=grant_max_wall_seconds,
        actor_id=actor_id,
        reason=reason,
        dispatch_fn=_dispatch,
    )
    report: ClassificationReport | None = None
    if discovery_measurement is not None and confirmation_measurement is not None:
        report = classify_comparison_outcome(
            discovery_measurement,
            confirmation_measurement,
            min_effect_delta=min_effect_delta,
            min_pairs=min_pairs,
            hypotheses=descriptor.hypotheses,
            discovery_split=descriptor.discovery_split,
            confirmation_split=descriptor.confirmation_split,
        )
    return PublicComparisonOutcome(backend=admitted, receipt=receipt, artifacts=artifacts, classification=report)
