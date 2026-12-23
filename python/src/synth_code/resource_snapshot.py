"""Typed, source-qualified resource facts shared by authority and renderers."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from hashlib import sha256

from .resource_dispute import (
    AlertChannel,
    ApprovalCapDecision,
    DisputeErrorCode,
    ProjectScope,
    ResourceDispute,
    ScopedMeter,
    WorkloadKind,
    _canon,
    _each,
    _enum,
    _err,
    _ident,
    _int,
    _is_canonical_uuid,
    _short,
    _StrictRecord,
    _utc,
    filter_scoped_meters,
)

__all__ = [
    "RESOURCE_SNAPSHOT_SCHEMA",
    "ResourceReplayState",
    "ResourceViewSnapshot",
    "apply_replay_update",
    "reattach_snapshot",
]

RESOURCE_SNAPSHOT_SCHEMA = "synth.resource-view-snapshot.v1"


class ResourceReplayState(StrEnum):
    OBSERVING = "observing"
    QUEUED = "queued"
    APPROVAL_REQUIRED = "approval_required"
    STALE = "stale"
    DENIED = "denied"
    OVER_BUDGET = "over_budget"
    INVESTIGATING_DISPUTE = "investigating_dispute"
    SETTLED = "settled"


@dataclass(frozen=True, slots=True)
class ResourceViewSnapshot(_StrictRecord):
    """Source-qualified Glyph resource view snapshot supporting 7-state replay."""

    schema: str
    scope: ProjectScope
    run_id: str
    job_id: str
    workload: WorkloadKind
    provider_capability: str
    replay_state: ResourceReplayState
    seq: int
    decisive_limit: str
    available_action: str
    selected_trial_id: str | None = None
    selected_decision_id: str | None = None
    approval_custody_id: str | None = None
    approval_replayed: bool = False
    queued_seconds: int | None = None
    capacity_holder: str | None = None
    stop_cause: str | None = None
    reset_at_utc: str | None = None
    active_allocation: str | None = None
    outstanding_usd_micros: int | None = None
    confirmed_usd_micros: int | None = None
    cap_usd_micros: int | None = None
    spend_unavailable_reason: str | None = None
    receipt_id: str | None = None
    receipt_source: str | None = None
    approval_decision: ApprovalCapDecision | None = None
    meters: tuple[ScopedMeter, ...] = ()
    disputes: tuple[ResourceDispute, ...] = ()
    candidate_id: str | None = None
    evaluator_feedback_ref: str | None = None
    worker_id: str | None = None
    experiment_id: str | None = None
    observed_only: bool = False
    alert_channel: AlertChannel = AlertChannel.SLTOP

    def __post_init__(self) -> None:
        if self.schema != RESOURCE_SNAPSHOT_SCHEMA:
            raise _err(
                DisputeErrorCode.INVALID_SCHEMA, f"expected {RESOURCE_SNAPSHOT_SCHEMA}"
            )
        if not isinstance(self.scope, ProjectScope):
            raise _err(
                DisputeErrorCode.INVALID_FIELD, "snapshot.scope must be ProjectScope"
            )
        _each(self, "snapshot", _ident, "run_id", "job_id")
        _enum(WorkloadKind, self.workload, "snapshot.workload")
        _enum(ResourceReplayState, self.replay_state, "snapshot.replay_state")
        _enum(AlertChannel, self.alert_channel, "snapshot.alert_channel")
        _int(self.seq, "snapshot.seq")
        _each(
            self,
            "snapshot",
            _short,
            "provider_capability",
            "decisive_limit",
            "available_action",
        )
        _each(
            self,
            "snapshot",
            _int,
            "queued_seconds",
            "outstanding_usd_micros",
            "confirmed_usd_micros",
            "cap_usd_micros",
            optional=True,
        )
        _each(self, "snapshot", _utc, "reset_at_utc", optional=True)
        if self.receipt_id is not None and not _is_canonical_uuid(self.receipt_id):
            _short(self.receipt_id, "snapshot.receipt_id")
        _each(
            self,
            "snapshot",
            _short,
            "selected_trial_id",
            "selected_decision_id",
            "approval_custody_id",
            "capacity_holder",
            "stop_cause",
            "active_allocation",
            "spend_unavailable_reason",
            "receipt_source",
            "candidate_id",
            "evaluator_feedback_ref",
            "worker_id",
            "experiment_id",
            optional=True,
        )
        if (
            type(self.approval_replayed) is not bool
            or type(self.observed_only) is not bool
        ):
            raise _err(
                DisputeErrorCode.INVALID_FIELD, "boolean flag must be exact bool"
            )

    def scoped_disputes(self) -> tuple[tuple[ResourceDispute, ...], tuple[str, ...]]:
        return (
            tuple(d for d in self.disputes if d.scope.matches(self.scope)),
            tuple(
                d.dispute_id for d in self.disputes if not d.scope.matches(self.scope)
            ),
        )

    def scoped_meters(self) -> tuple[tuple[ScopedMeter, ...], tuple[str, ...]]:
        return filter_scoped_meters(self.meters, self.scope)

    def digest_sha256(self) -> str:
        return sha256(_canon(self.to_dict()).encode("utf-8")).hexdigest()


def apply_replay_update(
    current: ResourceViewSnapshot, incoming: ResourceViewSnapshot
) -> tuple[ResourceViewSnapshot, str]:
    """Apply update preserving selection, receipt, and approval custody on delayed/duplicate frames."""
    if not current.scope.matches(incoming.scope):
        raise _err(
            DisputeErrorCode.SCOPE_MISMATCH, "cross-project replay update refused"
        )
    if incoming.run_id != current.run_id:
        raise _err(DisputeErrorCode.INVALID_FIELD, "replay update run_id mismatch")
    if incoming.seq < current.seq:
        return current, "ignored_delayed"
    if incoming.seq == current.seq:
        if (
            incoming.receipt_id != current.receipt_id
            or incoming.replay_state is not current.replay_state
        ):
            raise _err(
                DisputeErrorCode.DUPLICATE_EVENT,
                f"conflicting replay frame at seq={incoming.seq}",
            )
        return current, "ignored_duplicate"
    return replace(
        incoming,
        selected_trial_id=incoming.selected_trial_id or current.selected_trial_id,
        selected_decision_id=incoming.selected_decision_id
        or current.selected_decision_id,
        approval_custody_id=incoming.approval_custody_id or current.approval_custody_id,
        receipt_id=incoming.receipt_id or current.receipt_id,
        approval_replayed=False,
    ), "applied"


def reattach_snapshot(
    snapshot: ResourceViewSnapshot,
    *,
    expected_scope: ProjectScope,
    expected_run_id: str,
) -> ResourceViewSnapshot:
    """Reattach read-only to the same run, trial, and decision without replaying approval."""
    if not snapshot.scope.matches(expected_scope):
        raise _err(DisputeErrorCode.SCOPE_MISMATCH, "reattach scope mismatch")
    if snapshot.run_id != expected_run_id:
        raise _err(DisputeErrorCode.INVALID_FIELD, "reattach run_id mismatch")
    return replace(snapshot, approval_replayed=False)
