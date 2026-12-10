"""Shipped Core bounded-comparison caller bridging selection provenance and BriefStore (SYN-6506).

Executes preview-or-dispatch matched comparisons via ``bounded_comparison``, anchoring strictly
to a validated ``SharedSelectionPacket``, ``SelectionTarget``, or explicit
``(selection_id, run_id, trial_id, revision)`` tuple. Enforces explicit trial, wall-time, and
cost ceilings, refuses cross-metric comparisons and incompatible restore semantics fail-closed,
and persists proof-carrying provenance through ``BriefStore``.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .bounded_comparison import (
    AblationDescriptor,
    BoundedComparisonCoordinator,
    CheckpointDescriptor,
    ClassificationReport,
    ComparisonDescriptor,
    ComparisonRefusalCode,
    ComparisonRefused,
    DecisionKind,
    ExecutionMode,
    OutcomeClassification,
    PredictionSpec,
    ResourceEnvelope,
    RivalHypothesis,
    SplitManifest,
    SplitMeasurement,
    SplitRole,
    WorktreeDescriptor,
    check_budget_envelope,
    classify_comparison_outcome,
    validate_confirmation_split,
    validate_measurement_binding,
)
from .brief_store import (
    INSIGHT_BRIEF_SCHEMA,
    Audience,
    AuthorKind,
    BriefErrorCode,
    BriefStore,
    BriefStoreError,
    EvidenceKind,
    StoredBriefReceipt,
    compute_brief_proof_sha256,
)
from .cohort_selection import (
    CohortRefused,
    SelectionTarget,
    canonical_digest,
    parse_selection,
    require_keys,
    require_nonempty_str,
    require_sha256,
)
from .limits import LIMITS
from .selection_provenance import SelectionError, SharedSelectionPacket

__all__ = [
    "RUN_BOUNDED_COMPARISON_TOOL_SCHEMA",
    "BoundedComparisonRunnerError",
    "ComparisonArtifactReceipt",
    "SelectionAnchor",
    "dispatch_run_bounded_comparison",
    "run_bounded_comparison",
    "to_rust_tool_arguments",
]

_micros_per_usd = Decimal(10) ** Decimal(6)
_tranche_cap_usd_micros = int(Decimal(50) * _micros_per_usd)
_restore_none = "none"

_ANCHOR_KEYS = frozenset({"selection_id", "run_id", "trial_id", "revision"})
_DISPATCH_REQ = frozenset({
    "operation_id", "anchor", "recipe_id", "recipe_sha256", "baseline_policy_sha256",
    "candidate_policy_sha256", "evaluator_id", "evaluator_sha256", "metric", "unit",
    "discovery_split", "worktree", "checkpoint", "hypotheses", "restore_semantics",
    "max_trials", "max_wall_seconds", "estimated_wall_seconds",
})
_DISPATCH_OPT = frozenset({
    "confirmation_split", "ablation", "expected_restore_semantics", "max_cost_usd_micros",
    "max_cost_usd", "estimated_cost_usd_micros", "estimated_cost_usd", "grant_remaining_micros",
    "grant_max_wall_seconds", "decision", "expected_preview_digest", "current_selection_revision",
    "actor_id", "reason", "discovery_measurement", "confirmation_measurement", "min_effect_delta",
    "min_pairs", "audience", "title",
})

RUN_BOUNDED_COMPARISON_TOOL_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": sorted(_DISPATCH_REQ),
    "properties": {
        "operation_id": {"type": "string", "minLength": 1},
        "anchor": {"type": "object"},
        "recipe_id": {"type": "string", "minLength": 1},
        "recipe_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        "baseline_policy_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        "candidate_policy_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        "evaluator_id": {"type": "string", "minLength": 1},
        "evaluator_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        "metric": {"type": "string", "minLength": 1},
        "unit": {"type": "string", "minLength": 1},
        "discovery_split": {"type": "object"},
        "confirmation_split": {"type": ["object", "null"]},
        "worktree": {"type": "object"},
        "checkpoint": {"type": "object"},
        "ablation": {"type": ["object", "null"]},
        "hypotheses": {"type": "array", "minItems": 1},
        "restore_semantics": {"type": "string", "minLength": 1},
        "expected_restore_semantics": {"type": ["string", "null"]},
        "max_trials": {"type": "integer", "minimum": 1, "maximum": LIMITS.hillclimb_glyph_heldout_pairs_max},
        "max_wall_seconds": {"type": "integer", "minimum": 1, "maximum": LIMITS.research_job_timeout_seconds_max},
        "estimated_wall_seconds": {"type": "integer", "minimum": 1, "maximum": LIMITS.research_job_timeout_seconds_max},
        "max_cost_usd_micros": {"type": "integer", "minimum": 0},
        "max_cost_usd": {"type": "number", "minimum": 0},
        "estimated_cost_usd_micros": {"type": ["integer", "null"], "minimum": 0},
        "estimated_cost_usd": {"type": ["number", "null"], "minimum": 0},
        "grant_remaining_micros": {"type": "integer", "minimum": 0},
        "grant_max_wall_seconds": {"type": "integer", "minimum": 1},
        "decision": {"type": "string", "enum": [d.value for d in DecisionKind]},
        "expected_preview_digest": {"type": "string", "minLength": 64, "maxLength": 64},
        "current_selection_revision": {"type": "string", "minLength": 64, "maxLength": 64},
        "actor_id": {"type": "string", "minLength": 1},
        "reason": {"type": "string"},
        "discovery_measurement": {"type": "object"},
        "confirmation_measurement": {"type": "object"},
        "min_effect_delta": {"type": "number", "minimum": 0},
        "min_pairs": {"type": "integer", "minimum": 1},
        "audience": {"type": "string", "enum": [a.value for a in Audience]},
        "title": {"type": "string", "minLength": 1},
    },
}


class BoundedComparisonRunnerError(ValueError):
    """Typed fail-closed refusal raised before any comparison dispatch executes."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "code": self.code, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class SelectionAnchor:
    """Validated failure or checkpoint selection anchor binding run, trial, and revision SHA-256."""

    selection_id: str
    run_id: str
    trial_id: str
    revision: str

    def __post_init__(self) -> None:
        try:
            require_nonempty_str(self.selection_id, "selection_id")
            require_nonempty_str(self.run_id, "run_id")
            require_nonempty_str(self.trial_id, "trial_id")
            require_sha256(self.revision, "revision")
        except CohortRefused as exc:
            raise BoundedComparisonRunnerError(exc.code.value, exc.detail) from exc


@dataclass(frozen=True, slots=True)
class ComparisonArtifactReceipt:
    """Typed comparison provenance receipt referencing the persisted ``InsightBrief``."""

    operation_id: str
    selection_id: str
    run_id: str
    trial_id: str
    selection_revision_sha256: str
    preview_digest_sha256: str
    status: str
    metric: str
    unit: str
    execution_mode: str
    restore_semantics: str
    bounds: Mapping[str, Any]
    dispatch_count: int
    classification: Mapping[str, Any] | None
    view_payload: Mapping[str, Any] | None
    brief_ref: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "operation_id": self.operation_id,
            "selection_id": self.selection_id,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "selection_revision_sha256": self.selection_revision_sha256,
            "preview_digest_sha256": self.preview_digest_sha256,
            "status": self.status,
            "metric": self.metric,
            "unit": self.unit,
            "execution_mode": self.execution_mode,
            "restore_semantics": self.restore_semantics,
            "bounds": dict(self.bounds),
            "dispatch_count": self.dispatch_count,
            "classification": dict(self.classification) if self.classification is not None else None,
            "view_payload": dict(self.view_payload) if self.view_payload is not None else None,
            "brief_ref": dict(self.brief_ref),
        }


def _resolve_anchor(raw: SelectionAnchor | SharedSelectionPacket | Mapping[str, Any]) -> SelectionAnchor:
    if isinstance(raw, SelectionAnchor):
        return raw
    if isinstance(raw, SharedSelectionPacket):
        verified = SharedSelectionPacket.from_payload(raw.to_payload())
        return SelectionAnchor(verified.packet_id, verified.run_id, verified.trial_id, verified.revision_sha256)
    if not isinstance(raw, Mapping):
        raise BoundedComparisonRunnerError(ComparisonRefusalCode.INVALID_SCHEMA.value, "anchor must be an object")
    if "format" in raw:
        try:
            pkt = SharedSelectionPacket.from_payload(raw)
        except SelectionError as exc:
            raise BoundedComparisonRunnerError(exc.code.value, exc.detail) from exc
        return SelectionAnchor(pkt.packet_id, pkt.run_id, pkt.trial_id, pkt.revision_sha256)
    if "kind" in raw:
        try:
            target: SelectionTarget = parse_selection(raw)
        except CohortRefused as exc:
            raise BoundedComparisonRunnerError(exc.code.value, exc.detail) from exc
        payload = target.to_payload()
        rev = str(payload.get("source_revision_sha256") or payload.get("head_revision_sha256"))
        return SelectionAnchor(f"{target.kind.value}-{target.source_id}", target.run_id, target.source_id, rev)
    try:
        data = require_keys(raw, required=_ANCHOR_KEYS, label="SelectionAnchor")
    except CohortRefused as exc:
        raise BoundedComparisonRunnerError(exc.code.value, exc.detail) from exc
    return SelectionAnchor(data["selection_id"], data["run_id"], data["trial_id"], data["revision"])


def _usd_to_micros(raw_usd: Any, label: str) -> int:
    if isinstance(raw_usd, bool) or not isinstance(raw_usd, (int, float)):
        raise BoundedComparisonRunnerError(ComparisonRefusalCode.INVALID_SCHEMA.value, f"{label} must be finite number")
    try:
        dec = Decimal(str(raw_usd))
    except InvalidOperation as exc:
        raise BoundedComparisonRunnerError(ComparisonRefusalCode.INVALID_SCHEMA.value, f"{label} invalid decimal") from exc
    if not dec.is_finite() or dec < 0:
        raise BoundedComparisonRunnerError(ComparisonRefusalCode.BUDGET_REFUSED.value, f"{label} must be >= 0")
    scaled = dec * _micros_per_usd
    if scaled != int(scaled):
        raise BoundedComparisonRunnerError(ComparisonRefusalCode.INVALID_SCHEMA.value, f"{label} exceeds micro-USD precision")
    return int(scaled)


def _resolve_cost_micros(
    args: Mapping[str, Any], *, micros_key: str, usd_key: str, allow_none: bool
) -> int | None:
    has_micros = micros_key in args and args[micros_key] is not None
    has_usd = usd_key in args and args[usd_key] is not None
    if has_micros and has_usd:
        raise BoundedComparisonRunnerError(
            ComparisonRefusalCode.INVALID_SCHEMA.value, f"specify only one of {micros_key} or {usd_key}"
        )
    if has_micros:
        val = args[micros_key]
        if type(val) is not int or val < 0:
            raise BoundedComparisonRunnerError(ComparisonRefusalCode.INVALID_SCHEMA.value, f"{micros_key} invalid")
        return val
    if has_usd:
        return _usd_to_micros(args[usd_key], usd_key)
    if allow_none:
        return None
    raise BoundedComparisonRunnerError(ComparisonRefusalCode.BUDGET_REFUSED.value, f"{micros_key} is required")


def _build_comparison_brief(
    *,
    anchor: SelectionAnchor,
    descriptor: ComparisonDescriptor,
    restore_semantics: str,
    status: str,
    title: str,
    audience: Audience,
    report: ClassificationReport | None,
    discovery: SplitMeasurement | None,
    confirmation: SplitMeasurement | None,
    created_at_ns: int,
) -> dict[str, Any]:
    planned = len(descriptor.discovery_split.seed_ids) + (
        len(descriptor.confirmation_split.seed_ids) if descriptor.confirmation_split is not None else 0
    )
    if confirmation is not None and discovery is not None:
        ended = discovery.total_count + confirmation.total_count
        judged = discovery.paired_count + confirmation.paired_count
    else:
        ended = 0
        judged = 0
    if report is not None and report.confirmation_delta is not None:
        vkind, value, unav_reason = "measured", float(report.confirmation_delta), None
    else:
        vkind, value, unav_reason = "unavailable", None, "unmeasured_or_preview_only"
    summary = (
        f"Comparison {descriptor.operation_id} ({descriptor.checkpoint.execution_mode.value}, "
        f"restore={restore_semantics}): {report.classification.value if report is not None else status}"
    )
    claim_basis = {
        "operation_id": descriptor.operation_id,
        "preview_digest_sha256": descriptor.preview_digest_sha256,
        "status": status,
        "classification": None if report is None else report.revision_sha256,
        "discovery": None if discovery is None else asdict(discovery),
        "confirmation": None if confirmation is None else asdict(confirmation),
    }
    unsigned: dict[str, Any] = {
        "schema": INSIGHT_BRIEF_SCHEMA,
        "title": title,
        "created_at_ns": created_at_ns,
        "author": {"kind": AuthorKind.AGENT.value, "identity": "core"},
        "audience": audience.value,
        "sources": [
            {
                "run_id": anchor.run_id,
                "source_sha256": anchor.revision,
                "manifest_sha256": descriptor.preview_digest_sha256,
                "stream_sha256": descriptor.recipe_sha256,
                "engine_sha256": descriptor.evaluator_sha256,
                "fold_version": "bounded-comparison-v1",
                "restore_semantics": restore_semantics,
                "model_requested": None,
                "model_returned": None,
                "coverage": {"planned": planned, "ended": ended, "judged": judged, "unavailable": {}},
                "cost_usd_micros": descriptor.envelope.estimated_cost_micros,
                "cost_basis": (
                    "estimated_envelope_micros"
                    if descriptor.envelope.estimated_cost_micros is not None
                    else "unavailable_unpriced"
                ),
            }
        ],
        "claims": [
            {
                "claim_id": "claim-comparison",
                "summary": summary,
                "query_sql": f"SELECT {descriptor.metric} FROM measurements WHERE trial_id = '{anchor.trial_id}'",
                "query_result_sha256": canonical_digest(claim_basis),
                "pinned_cursor": {
                    "trial": anchor.trial_id,
                    "attempt_id": None,
                    "state_id": anchor.selection_id,
                    "step": descriptor.checkpoint.checkpoint_step,
                    "x_axis": None,
                    "panel_id": None,
                },
                "evidence_refs": [
                    {
                        "ref_id": "ev-comparison",
                        "run_id": anchor.run_id,
                        "source_sha256": anchor.revision,
                        "kind": EvidenceKind.TABLE_ROW.value,
                        "table": "measurements",
                        "event_id": descriptor.operation_id,
                        "query_sql": None,
                        "query_result_sha256": None,
                        "relative_path": None,
                        "artifact_sha256": None,
                        "column": descriptor.metric,
                        "value_kind": vkind,
                        "value": value,
                        "units": descriptor.unit,
                        "tolerance": 0.0,
                        "unavailable_reason": unav_reason,
                        "finality": "sealed" if report is not None else "provisional",
                    }
                ],
                "audience": audience.value,
                "leaks_ground_truth": False,
                "metric_name": descriptor.metric,
                "finality": "sealed" if report is not None else "provisional",
            }
        ],
        "replay_command": f"synth-code review-selection bounded-compare --operation {descriptor.operation_id}",
    }
    semantic_body = {key: value for key, value in unsigned.items() if key != "created_at_ns"}
    unsigned["brief_id"] = f"cmp-{canonical_digest(semantic_body)}"
    return {**unsigned, "proof_sha256": compute_brief_proof_sha256(unsigned)}


def _retain_comparison_brief(
    store: BriefStore, signed: dict[str, Any], now_ns: int
) -> StoredBriefReceipt:
    brief_id = signed["brief_id"]
    try:
        receipt, prior = store.get_by_id(brief_id)
    except BriefStoreError as exc:
        if exc.code is not BriefErrorCode.NOT_FOUND:
            raise
        try:
            return store.put(signed, now_ns=now_ns)
        except BriefStoreError as race:
            if race.code is not BriefErrorCode.CONFLICT:
                raise
            receipt, prior = store.get_by_id(brief_id)

    current = {key: value for key, value in signed.items() if key != "proof_sha256"}
    current["created_at_ns"] = prior.created_at_ns
    if compute_brief_proof_sha256(current) != receipt.proof_sha256:
        raise BriefStoreError(BriefErrorCode.CONFLICT, brief_id)
    return receipt


def run_bounded_comparison(
    *,
    operation_id: str,
    anchor: SelectionAnchor | SharedSelectionPacket | Mapping[str, Any],
    recipe_id: str,
    recipe_sha256: str,
    baseline_policy_sha256: str,
    candidate_policy_sha256: str,
    evaluator_id: str,
    evaluator_sha256: str,
    metric: str,
    unit: str,
    discovery_split: SplitManifest,
    worktree: WorktreeDescriptor,
    checkpoint: CheckpointDescriptor,
    hypotheses: Sequence[RivalHypothesis],
    restore_semantics: str,
    max_trials: int,
    max_wall_seconds: int,
    estimated_wall_seconds: int,
    max_cost_usd_micros: int,
    estimated_cost_usd_micros: int | None,
    brief_store: BriefStore,
    confirmation_split: SplitManifest | None = None,
    ablation: AblationDescriptor | None = None,
    expected_restore_semantics: str | None = None,
    grant_remaining_micros: int | None = None,
    grant_max_wall_seconds: int | None = None,
    decision: DecisionKind | None = None,
    expected_preview_digest: str | None = None,
    current_selection_revision: str | None = None,
    actor_id: str = "core",
    reason: str = "",
    coordinator: BoundedComparisonCoordinator | None = None,
    dispatch_fn: Callable[[ComparisonDescriptor], Mapping[str, Any]] | None = None,
    discovery_measurement: SplitMeasurement | None = None,
    confirmation_measurement: SplitMeasurement | None = None,
    min_effect_delta: float = 0.0,
    min_pairs: int = 1,
    audience: Audience = Audience.HUMAN,
    title: str | None = None,
    now_ns: int | None = None,
) -> ComparisonArtifactReceipt:
    """Validate bounds, anchor, metric, and restore semantics; stage/dispatch and store provenance."""
    resolved_anchor = _resolve_anchor(anchor)
    try:
        clean_restore = require_nonempty_str(restore_semantics, "restore_semantics")
        if expected_restore_semantics is not None:
            clean_expected = require_nonempty_str(expected_restore_semantics, "expected_restore_semantics")
            if clean_restore != clean_expected:
                raise BoundedComparisonRunnerError(
                    ComparisonRefusalCode.INCOMPARABLE.value,
                    f"restore_semantics mismatch ({clean_restore!r} != {clean_expected!r})",
                )
        if checkpoint.execution_mode is ExecutionMode.CHECKPOINT_CONTINUATION and clean_restore.strip().lower() == _restore_none:
            raise BoundedComparisonRunnerError(
                ComparisonRefusalCode.INCOMPARABLE.value,
                "checkpoint_continuation requires restore_semantics != 'none'",
            )
        if type(max_trials) is not int or not (1 <= max_trials <= LIMITS.hillclimb_glyph_heldout_pairs_max):
            raise BoundedComparisonRunnerError(
                ComparisonRefusalCode.BUDGET_REFUSED.value,
                f"max_trials must be in 1..{LIMITS.hillclimb_glyph_heldout_pairs_max}",
            )
        trial_count = len(discovery_split.seed_ids) + (
            len(confirmation_split.seed_ids) if confirmation_split is not None else 0
        )
        if trial_count > max_trials:
            raise BoundedComparisonRunnerError(
                ComparisonRefusalCode.BUDGET_REFUSED.value,
                f"trial_count {trial_count} exceeds max_trials {max_trials}",
            )
        for hyp in hypotheses:
            if hyp.prediction.metric != metric:
                raise BoundedComparisonRunnerError(
                    ComparisonRefusalCode.INCOMPARABLE.value,
                    f"hypothesis {hyp.hypothesis_id!r} targets {hyp.prediction.metric!r}, expected {metric!r}",
                )
        envelope = ResourceEnvelope(
            estimated_cost_micros=estimated_cost_usd_micros,
            max_cost_micros=max_cost_usd_micros,
            estimated_wall_seconds=estimated_wall_seconds,
            max_wall_seconds=max_wall_seconds,
        )
        if confirmation_split is not None:
            validate_confirmation_split(discovery_split, confirmation_split)
        descriptor = ComparisonDescriptor.create(
            operation_id=operation_id,
            selection_revision_sha256=resolved_anchor.revision,
            recipe_id=recipe_id,
            recipe_sha256=recipe_sha256,
            baseline_policy_sha256=baseline_policy_sha256,
            candidate_policy_sha256=candidate_policy_sha256,
            evaluator_id=evaluator_id,
            evaluator_sha256=evaluator_sha256,
            metric=metric,
            unit=unit,
            discovery_split=discovery_split,
            confirmation_split=confirmation_split,
            worktree=worktree,
            checkpoint=checkpoint,
            ablation=ablation,
            hypotheses=hypotheses,
            envelope=envelope,
        )
        eff_grant_micros = min(max_cost_usd_micros, _tranche_cap_usd_micros) if grant_remaining_micros is None else grant_remaining_micros
        eff_grant_wall = max_wall_seconds if grant_max_wall_seconds is None else grant_max_wall_seconds
        check_budget_envelope(
            envelope,
            grant_remaining_micros=eff_grant_micros,
            grant_max_wall_seconds=eff_grant_wall,
        )
        if (discovery_measurement is None) != (confirmation_measurement is None):
            raise BoundedComparisonRunnerError(
                ComparisonRefusalCode.INVALID_SCHEMA.value,
                "supply both discovery_measurement and confirmation_measurement together",
            )
        validate_measurement_binding(
            descriptor, discovery_measurement, discovery_split, label="discovery_measurement"
        )
        validate_measurement_binding(
            descriptor, confirmation_measurement, confirmation_split, label="confirmation_measurement"
        )
        active_coord = BoundedComparisonCoordinator() if coordinator is None else coordinator
        preview = active_coord.preview(descriptor)
        status = str(preview["status"])
        dispatch_count = 0
        if decision is not None:
            rec = active_coord.decide_and_dispatch(
                descriptor,
                decision=decision,
                current_selection_revision=(
                    resolved_anchor.revision if current_selection_revision is None else current_selection_revision
                ),
                expected_preview_digest=(
                    descriptor.preview_digest_sha256 if expected_preview_digest is None else expected_preview_digest
                ),
                grant_remaining_micros=eff_grant_micros,
                grant_max_wall_seconds=eff_grant_wall,
                actor_id=actor_id,
                reason=reason,
                dispatch_fn=dispatch_fn,
            )
            status = rec.status.value
            dispatch_count = rec.dispatch_count
            if rec.result is not None:
                if discovery_measurement is None and "discovery" in rec.result:
                    discovery_measurement = _parse_measurement(rec.result["discovery"])
                if confirmation_measurement is None and "confirmation" in rec.result:
                    confirmation_measurement = _parse_measurement(rec.result["confirmation"])

        report: ClassificationReport | None = None
        view_payload: dict[str, Any] | None = None
        resolved_title = f"Bounded comparison {operation_id}" if title is None else title
        if (discovery_measurement is None) != (confirmation_measurement is None):
            raise BoundedComparisonRunnerError(
                ComparisonRefusalCode.INVALID_SCHEMA.value,
                "supply both discovery_measurement and confirmation_measurement together",
            )
        if discovery_measurement is not None and confirmation_measurement is not None:
            validate_measurement_binding(
                descriptor, discovery_measurement, discovery_split, label="discovery_measurement"
            )
            validate_measurement_binding(
                descriptor, confirmation_measurement, confirmation_split,
                label="confirmation_measurement",
            )
            report = classify_comparison_outcome(
                discovery_measurement,
                confirmation_measurement,
                min_effect_delta=min_effect_delta,
                min_pairs=min_pairs,
                hypotheses=descriptor.hypotheses,
                discovery_split=discovery_split,
                confirmation_split=confirmation_split,
            )
            if report.classification is OutcomeClassification.INCOMPARABLE:
                raise BoundedComparisonRunnerError(ComparisonRefusalCode.INCOMPARABLE.value, report.reason)
            view_payload = report.to_view_payload(
                title=resolved_title,
                hypotheses=descriptor.hypotheses,
                discovery=discovery_measurement,
                confirmation=confirmation_measurement,
                decision=None if decision is None else decision.value,
            )
        ts = time.time_ns() if now_ns is None else now_ns
        signed_brief = _build_comparison_brief(
            anchor=resolved_anchor,
            descriptor=descriptor,
            restore_semantics=clean_restore,
            status=status,
            title=resolved_title,
            audience=audience,
            report=report,
            discovery=discovery_measurement,
            confirmation=confirmation_measurement,
            created_at_ns=ts,
        )
        stored = _retain_comparison_brief(brief_store, signed_brief, ts)
    except (ComparisonRefused, CohortRefused, SelectionError, BriefStoreError) as exc:
        raise BoundedComparisonRunnerError(exc.code.value, exc.detail) from exc

    classification_dict = (
        None
        if report is None
        else {
            "classification": report.classification.value,
            "reason": report.reason,
            "discovery_delta": report.discovery_delta,
            "confirmation_delta": report.confirmation_delta,
            "metric": report.metric,
            "execution_mode_observed": report.execution_mode_observed.value,
            "winning_hypothesis_ids": list(report.winning_hypothesis_ids),
            "refuted_hypothesis_ids": list(report.refuted_hypothesis_ids),
            "preserve_negative_result": report.preserve_negative_result,
            "revision_sha256": report.revision_sha256,
        }
    )
    return ComparisonArtifactReceipt(
        operation_id=descriptor.operation_id,
        selection_id=resolved_anchor.selection_id,
        run_id=resolved_anchor.run_id,
        trial_id=resolved_anchor.trial_id,
        selection_revision_sha256=resolved_anchor.revision,
        preview_digest_sha256=descriptor.preview_digest_sha256,
        status=status,
        metric=descriptor.metric,
        unit=descriptor.unit,
        execution_mode=descriptor.checkpoint.execution_mode.value,
        restore_semantics=clean_restore,
        bounds={
            "max_trials": max_trials,
            "trial_count": trial_count,
            "max_wall_seconds": max_wall_seconds,
            "estimated_wall_seconds": estimated_wall_seconds,
            "max_cost_usd_micros": max_cost_usd_micros,
            "estimated_cost_usd_micros": estimated_cost_usd_micros,
        },
        dispatch_count=dispatch_count,
        classification=classification_dict,
        view_payload=view_payload,
        brief_ref={
            "brief_id": stored.brief_id,
            "proof_sha256": stored.proof_sha256,
            "content_sha256": stored.content_sha256,
            "blob_relative_path": stored.blob_relative_path,
        },
    )


def _parse_split(raw: Any, label: str) -> SplitManifest:
    if isinstance(raw, SplitManifest):
        return raw
    d = require_keys(raw, required=frozenset({"split_id", "role", "seed_ids"}), optional=frozenset({"exposed_seed_ids"}), label=label)
    try:
        role = SplitRole(d["role"])
    except ValueError as exc:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, f"invalid {label}.role") from exc
    return SplitManifest.create(split_id=d["split_id"], role=role, seed_ids=d["seed_ids"], exposed_seed_ids=d.get("exposed_seed_ids", ()))


def _parse_measurement(raw: Any) -> SplitMeasurement:
    if isinstance(raw, SplitMeasurement):
        return raw
    req = frozenset({
        "split_role", "split_id", "evaluator_id", "evaluator_sha256", "metric", "unit",
        "baseline_mean", "candidate_mean", "delta", "paired_count", "total_count",
        "execution_mode_observed",
    })
    d = require_keys(raw, required=req, optional=frozenset({"replicate_deltas"}), label="SplitMeasurement")
    try:
        role, mode = SplitRole(d["split_role"]), ExecutionMode(d["execution_mode_observed"])
    except ValueError as exc:
        raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, str(exc)) from exc
    return SplitMeasurement(
        split_role=role, split_id=d["split_id"], evaluator_id=d["evaluator_id"],
        evaluator_sha256=d["evaluator_sha256"], metric=d["metric"], unit=d["unit"],
        baseline_mean=d["baseline_mean"], candidate_mean=d["candidate_mean"], delta=d["delta"],
        paired_count=d["paired_count"], total_count=d["total_count"],
        execution_mode_observed=mode, replicate_deltas=tuple(d.get("replicate_deltas", ())),
    )


def _parse_hypothesis(raw: Any) -> RivalHypothesis:
    if isinstance(raw, RivalHypothesis):
        return raw
    req = frozenset({"hypothesis_id", "title", "explanation", "proposed_by", "is_leading", "distinguishing_test", "prediction", "evidence_record_ids"})
    d = require_keys(raw, required=req, label="RivalHypothesis")
    p_req = frozenset({"hypothesis_id", "metric", "unit", "expected_direction", "min_effect_delta", "distinguishing_signal"})
    pd = require_keys(d["prediction"], required=p_req, label="PredictionSpec")
    return RivalHypothesis.create(
        hypothesis_id=d["hypothesis_id"],
        title=d["title"],
        explanation=d["explanation"],
        proposed_by=d["proposed_by"],
        is_leading=d["is_leading"],
        distinguishing_test=d["distinguishing_test"],
        prediction=PredictionSpec(**pd),
        evidence_record_ids=d["evidence_record_ids"],
    )


def dispatch_run_bounded_comparison(
    args: Mapping[str, Any],
    *,
    brief_store: BriefStore,
    coordinator: BoundedComparisonCoordinator | None = None,
    dispatch_fn: Callable[[ComparisonDescriptor], Mapping[str, Any]] | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Strictly decode Core tool arguments and execute ``run_bounded_comparison`` fail-closed."""
    try:
        data = require_keys(args, required=_DISPATCH_REQ, optional=_DISPATCH_OPT, label="run_bounded_comparison")
        max_cost = _resolve_cost_micros(data, micros_key="max_cost_usd_micros", usd_key="max_cost_usd", allow_none=False)
        assert max_cost is not None
        est_cost = _resolve_cost_micros(data, micros_key="estimated_cost_usd_micros", usd_key="estimated_cost_usd", allow_none=True)
        wt_d = require_keys(
            data["worktree"],
            required=frozenset({"worktree_id", "base_commit_sha", "source_worktree_path", "isolated_path", "branch_name"}),
            optional=frozenset({"read_only_preview"}),
            label="WorktreeDescriptor",
        )
        cp_d = require_keys(
            data["checkpoint"],
            required=frozenset({"execution_mode", "matched_seed_roster"}),
            optional=frozenset({"checkpoint_sha256", "checkpoint_step"}),
            label="CheckpointDescriptor",
        )
        try:
            cp_mode = ExecutionMode(cp_d["execution_mode"])
        except ValueError as exc:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "invalid checkpoint.execution_mode") from exc
        checkpoint = CheckpointDescriptor(
            execution_mode=cp_mode,
            matched_seed_roster=tuple(cp_d["matched_seed_roster"]),
            checkpoint_sha256=cp_d.get("checkpoint_sha256"),
            checkpoint_step=cp_d.get("checkpoint_step"),
        )
        ablation = None
        if data.get("ablation") is not None:
            ab_d = require_keys(
                data["ablation"],
                required=frozenset({"ablation_id", "parameter_name", "baseline_value", "candidate_value", "changed_keys"}),
                label="AblationDescriptor",
            )
            ablation = AblationDescriptor(**{**ab_d, "changed_keys": tuple(ab_d["changed_keys"])})
        raw_dec = data.get("decision")
        try:
            decision = None if raw_dec is None else DecisionKind(raw_dec)
            audience = Audience(data.get("audience", Audience.HUMAN.value))
        except ValueError as exc:
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, str(exc)) from exc
        raw_hyps = data["hypotheses"]
        if not isinstance(raw_hyps, list):
            raise ComparisonRefused(ComparisonRefusalCode.INVALID_SCHEMA, "hypotheses must be a list")
        receipt = run_bounded_comparison(
            operation_id=data["operation_id"], anchor=data["anchor"], recipe_id=data["recipe_id"],
            recipe_sha256=data["recipe_sha256"], baseline_policy_sha256=data["baseline_policy_sha256"],
            candidate_policy_sha256=data["candidate_policy_sha256"], evaluator_id=data["evaluator_id"],
            evaluator_sha256=data["evaluator_sha256"], metric=data["metric"], unit=data["unit"],
            discovery_split=_parse_split(data["discovery_split"], "discovery_split"),
            confirmation_split=None if data.get("confirmation_split") is None else _parse_split(data["confirmation_split"], "confirmation_split"),
            worktree=WorktreeDescriptor(**wt_d), checkpoint=checkpoint, ablation=ablation,
            hypotheses=[_parse_hypothesis(h) for h in raw_hyps], restore_semantics=data["restore_semantics"],
            expected_restore_semantics=data.get("expected_restore_semantics"), max_trials=data["max_trials"],
            max_wall_seconds=data["max_wall_seconds"], estimated_wall_seconds=data["estimated_wall_seconds"],
            max_cost_usd_micros=max_cost, estimated_cost_usd_micros=est_cost,
            grant_remaining_micros=data.get("grant_remaining_micros"),
            grant_max_wall_seconds=data.get("grant_max_wall_seconds"), decision=decision,
            expected_preview_digest=data.get("expected_preview_digest"),
            current_selection_revision=data.get("current_selection_revision"),
            actor_id=data.get("actor_id", "core"), reason=data.get("reason", ""),
            coordinator=coordinator, dispatch_fn=dispatch_fn,
            discovery_measurement=None if "discovery_measurement" not in data else _parse_measurement(data["discovery_measurement"]),
            confirmation_measurement=None if "confirmation_measurement" not in data else _parse_measurement(data["confirmation_measurement"]),
            min_effect_delta=data.get("min_effect_delta", 0.0), min_pairs=data.get("min_pairs", 1),
            audience=audience, title=data.get("title"), brief_store=brief_store, now_ns=now_ns,
        )
    except BoundedComparisonRunnerError as exc:
        return exc.to_dict()
    except (ComparisonRefused, CohortRefused, SelectionError, BriefStoreError) as exc:
        return BoundedComparisonRunnerError(exc.code.value, exc.detail).to_dict()
    return receipt.to_dict()


def to_rust_tool_arguments(receipt: ComparisonArtifactReceipt) -> dict[str, Any]:
    """Project a verified ``ComparisonArtifactReceipt`` into the Rust ``run_bounded_comparison`` schema."""
    return {
        "operation_id": receipt.operation_id,
        "selection_id": receipt.selection_id,
        "trial_id": receipt.trial_id,
        "selection_revision_sha256": receipt.selection_revision_sha256,
        "preview_digest_sha256": receipt.preview_digest_sha256,
        "metric": receipt.metric,
        "unit": receipt.unit,
        "execution_mode": receipt.execution_mode,
        "restore_semantics": receipt.restore_semantics,
        "max_trials": receipt.bounds["max_trials"],
        "trial_count": receipt.bounds["trial_count"],
        "max_wall_seconds": receipt.bounds["max_wall_seconds"],
        "estimated_wall_seconds": receipt.bounds["estimated_wall_seconds"],
        "max_cost_usd_micros": receipt.bounds["max_cost_usd_micros"],
        "estimated_cost_usd_micros": receipt.bounds["estimated_cost_usd_micros"],
        "brief_ref": {
            "brief_id": receipt.brief_ref["brief_id"],
            "proof_sha256": receipt.brief_ref["proof_sha256"],
            "blob_relative_path": receipt.brief_ref["blob_relative_path"],
        },
    }
