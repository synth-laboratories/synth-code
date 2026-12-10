"""Deterministic Temper workflow attribution, 5-outcome taxonomy, and read-only preview (SYN-6537)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from time import time
from typing import Any

from .limits import LIMITS
from .workflow_native import explain_native_review, native_review_overlay
from .workflow_runtime import (
    AdmissionStatus,
    CommittedEvent,
    TriggerState,
    WorkflowDefinition,
    WorkflowError,
    WorkflowLedger,
    WorkflowRefusalCode,
    WorkflowRunRecord,
    WorkspacePolicy,
    canonical_digest,
    resolve_workspace_policy,
)

__all__ = [
    "AlternativeRunRequest",
    "CommunicationView",
    "DeliveryState",
    "DependencyView",
    "DraftSnapshot",
    "EventExplanation",
    "EventLifecycleState",
    "EvidenceSufficiency",
    "ExplanationPanelSession",
    "InspectMode",
    "OwnershipView",
    "PreviewComparison",
    "RuleOutcome",
    "SilenceCategory",
    "adopt_previewed_revision",
    "diff_revisions",
    "explain_event",
    "explain_native_review",
    "explain_run_record",
    "native_review_overlay",
    "preview_revision_pair",
    "request_alternative_run",
    "revert_to_revision",
]

_MAX_PREVIEW_EVENTS = LIMITS.artifact_comparison_events_max


class RuleOutcome(StrEnum):
    """Canonical 5-outcome taxonomy for workflow trigger and interruption attribution."""

    FIRED = "fired"
    PREDICATE_MISSED = "predicate_missed"
    COOLDOWN = "cooldown"
    UNREAD = "unread"
    UNCONFIRMED_DELIVERY = "unconfirmed_delivery"


class EventLifecycleState(StrEnum):
    """Retained input event lifecycle status."""

    ACTIVE = "active"
    RETRACTED = "retracted"
    SUPERSEDED = "superseded"


class DeliveryState(StrEnum):
    """Recipient/Core delivery receipt status, keeping overdue distinct from confirmed."""

    CONFIRMED = "confirmed"
    PENDING = "pending"
    OVERDUE = "overdue"
    UNCONFIRMED = "unconfirmed"
    NOT_APPLICABLE = "not_applicable"


class SilenceCategory(StrEnum):
    """Distinguishes deliberate silence from unread, unmet, blocked, overdue, or retracted states."""

    NONE = "none"
    DELIBERATE_SILENCE = "deliberate_silence"
    UNREAD_EVENT = "unread_event"
    UNMET_CONDITION = "unmet_condition"
    BLOCKED_ACTION = "blocked_action"
    UNCONFIRMED_DELIVERY = "unconfirmed_delivery"
    OVERDUE_DELIVERY = "overdue_delivery"
    RETRACTED_EVENT = "retracted_event"


class EvidenceSufficiency(StrEnum):
    """Whether the retained journal/event data is sufficient for deterministic attribution."""

    SUFFICIENT = "sufficient"
    INSUFFICIENT = "insufficient"


class InspectMode(StrEnum):
    """Separates viewing history, previewing a deterministic rule, and running a fresh alternative."""

    HISTORY_VIEW = "history_view"
    RULE_PREVIEW = "rule_preview"
    ALTERNATIVE_RUN = "alternative_run"


@dataclass(frozen=True, slots=True)
class OwnershipView:
    """Who owns the evaluated workflow step or delegated check."""

    step_id: str
    owner_role: str
    delegated_to: str | None
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {"step_id": self.step_id, "owner_role": self.owner_role, "delegated_to": self.delegated_to, "status": self.status}


@dataclass(frozen=True, slots=True)
class DependencyView:
    """Which upstream results are blocking a decision vs already satisfied."""

    blocking_results: tuple[str, ...]
    satisfied_results: tuple[str, ...]
    ready: bool | None

    def to_dict(self) -> dict[str, Any]:
        return {"blocking_results": list(self.blocking_results), "satisfied_results": list(self.satisfied_results), "ready": self.ready}


@dataclass(frozen=True, slots=True)
class CommunicationView:
    """Whether Core received the emitted workflow notice or handoff."""

    sender: str
    recipient: str
    message_seq: int | None
    received_by_core: bool | None
    delivery_state: DeliveryState
    overdue: bool
    sent_at_seconds: int | None
    deadline_seconds: int | None
    confirmed_at_seconds: int | None
    receipt_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sender": self.sender, "recipient": self.recipient, "message_seq": self.message_seq,
            "received_by_core": self.received_by_core, "delivery_state": self.delivery_state.value,
            "overdue": self.overdue, "sent_at_seconds": self.sent_at_seconds,
            "deadline_seconds": self.deadline_seconds, "confirmed_at_seconds": self.confirmed_at_seconds,
            "receipt_id": self.receipt_id,
        }


@dataclass(frozen=True, slots=True)
class EventExplanation:
    """Deterministic explanation answering 'Why did Advisor interrupt me?' / 'Why didn't it?'."""

    mode: InspectMode
    question: str
    workflow_id: str
    workflow_revision: str
    event_cursor: int
    event_kind: str
    event_source: str
    event_sha256: str
    outcome: RuleOutcome
    silence_category: SilenceCategory
    reason: str
    lifecycle_state: EventLifecycleState
    retraction_reason: str | None
    superseded_by_seq: int | None
    evidence_sufficiency: EvidenceSufficiency
    missing_evidence: tuple[str, ...]
    visible_inputs: Mapping[str, Any]
    evaluated_conditions: tuple[dict[str, Any], ...]
    cooldown: Mapping[str, Any]
    grants: Mapping[str, Any]
    ownership: OwnershipView
    dependencies: DependencyView
    communication: CommunicationView
    blocked_refusal_code: str | None = None
    workflow_run_id: str | None = None
    committed_status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value, "question": self.question, "workflow_id": self.workflow_id,
            "workflow_revision": self.workflow_revision, "event_cursor": self.event_cursor,
            "event_kind": self.event_kind, "event_source": self.event_source,
            "event_sha256": self.event_sha256, "outcome": self.outcome.value,
            "silence_category": self.silence_category.value, "reason": self.reason,
            "lifecycle_state": self.lifecycle_state.value, "retraction_reason": self.retraction_reason,
            "superseded_by_seq": self.superseded_by_seq,
            "evidence_sufficiency": self.evidence_sufficiency.value,
            "missing_evidence": list(self.missing_evidence), "visible_inputs": dict(self.visible_inputs),
            "evaluated_conditions": list(self.evaluated_conditions), "cooldown": dict(self.cooldown),
            "grants": dict(self.grants), "ownership": self.ownership.to_dict(),
            "dependencies": self.dependencies.to_dict(), "communication": self.communication.to_dict(),
            "blocked_refusal_code": self.blocked_refusal_code, "workflow_run_id": self.workflow_run_id,
            "committed_status": self.committed_status,
        }


def _scope_visible(payload: Mapping[str, Any], visible_fields: Sequence[str] | None) -> dict[str, Any]:
    if visible_fields is None:
        return {k: v for k, v in payload.items() if "sealed" not in str(k).lower()}
    return {k: payload[k] for k in visible_fields if k in payload}


def _lifecycle_for(event: CommittedEvent) -> EventLifecycleState:
    if event.superseded_by_seq is not None:
        return EventLifecycleState.SUPERSEDED
    return EventLifecycleState.RETRACTED if event.retracted else EventLifecycleState.ACTIVE


def _check_grants(definition: WorkflowDefinition, policy: WorkspacePolicy | None, grant_ws: str | None) -> tuple[dict[str, Any], str | None]:
    required = {g.role: sorted(g.capabilities) for g in definition.role_grants}
    if policy is None:
        return {"required": required, "available": None, "missing": None, "satisfied": None}, None
    available = {r: sorted(caps) for r, caps in policy.granted_roles.items()}
    try:
        resolved = resolve_workspace_policy(definition, policy, grant_workspace_id=grant_ws)
        return {"required": required, "available": available, "missing": {}, "satisfied": True, "effective_max_runs": resolved["effective_max_runs"], "effective_max_effects": resolved["effective_max_effects"]}, None
    except WorkflowError as err:
        return {"required": required, "available": available, "missing": err.context.get("missing_grants", {}), "satisfied": False, "refusal_detail": err.detail}, err.code.value


def explain_event(
    *,
    definition: WorkflowDefinition,
    event: CommittedEvent,
    policy: WorkspacePolicy | None = None,
    question: str = "Why did Advisor interrupt me?",
    mode: InspectMode = InspectMode.HISTORY_VIEW,
    trigger_state: TriggerState = TriggerState.ACTIVE,
    prior_fired_timestamp_seconds: int | None = None,
    prior_fired_seq: int | None = None,
    prior_fired_run_id: str | None = None,
    now_seconds: int | None = None,
    role_visible_fields: Sequence[str] | None = None,
    step_id: str | None = None,
    delegated_to: str | None = None,
    blocking_results: Sequence[str] = (),
    satisfied_results: Sequence[str] = (),
    message_seq: int | None = None,
    confirmed_at_seconds: int | None = None,
    receipt_id: str | None = None,
    workflow_run_id: str | None = None,
    committed_status: str | None = None,
    missing_evidence: Sequence[str] = (),
) -> EventExplanation:
    """Deterministically attribute one event under one exact workflow revision."""
    rev = definition.revision()
    lifecycle = _lifecycle_for(event)
    visible = _scope_visible(event.payload, role_visible_fields)
    grants_info, refusal_code = _check_grants(definition, policy, event.grant_workspace_id)
    missing = list(missing_evidence)
    if policy is None:
        missing.append("workspace_policy")
    if event.source_is_probe and definition.trigger.require_approved_probe:
        ap = event.probe_approval
        if policy is None or ap is None or not ap.approved or ap.workspace_id != policy.workspace_id or ap.probe_digest not in policy.approved_probe_digests:
            refusal_code = refusal_code or WorkflowRefusalCode.UNAPPROVED_PROBE.value
    if policy is not None and event.workspace_id != policy.workspace_id:
        refusal_code = WorkflowRefusalCode.FOREIGN_WORKSPACE_GRANT.value

    evaluated: list[dict[str, Any]] = []
    kind_ok = event.normalized_kind == definition.trigger.on
    all_matched = kind_ok
    if kind_ok:
        for pred in definition.trigger.predicates:
            ok, obs, p_reason = pred.evaluate(event.payload)
            evaluated.append({"field": pred.field, "op": pred.op.value, "expected": pred.value, "actual": obs, "matched": ok, "reason": p_reason})
            all_matched = all_matched and ok

    cd = definition.stopping_conditions.cooldown_seconds
    elapsed: int | None = None
    remaining = 0
    cd_active = False
    if cd > 0 and prior_fired_timestamp_seconds is not None:
        elapsed = event.timestamp_seconds - prior_fired_timestamp_seconds
        if elapsed < cd:
            cd_active, remaining = True, cd - max(0, elapsed)
    elif cd > 0 and prior_fired_seq is not None:
        missing.append("prior_fired_timestamp_seconds")

    sent_at = event.timestamp_seconds if event.delivery_sent_at_seconds is None else event.delivery_sent_at_seconds
    check_time = event.timestamp_seconds if now_seconds is None else now_seconds
    overdue = bool(not event.delivery_confirmed and event.delivery_deadline_seconds is not None and check_time > event.delivery_deadline_seconds)
    delivery_state, received = DeliveryState.NOT_APPLICABLE, False

    if lifecycle is not EventLifecycleState.ACTIVE:
        outcome, silence, reason = RuleOutcome.PREDICATE_MISSED, SilenceCategory.RETRACTED_EVENT, event.retraction_reason or f"event_{lifecycle.value}"
    elif not event.read_by_role:
        outcome, silence, reason = RuleOutcome.UNREAD, SilenceCategory.UNREAD_EVENT, "event_not_yet_read_by_role"
    elif trigger_state is TriggerState.PAUSED:
        outcome, silence, reason = RuleOutcome.PREDICATE_MISSED, SilenceCategory.BLOCKED_ACTION, "trigger_paused"
    elif refusal_code is not None:
        outcome, silence, reason = RuleOutcome.PREDICATE_MISSED, SilenceCategory.BLOCKED_ACTION, f"action_blocked:{refusal_code}"
    elif not kind_ok:
        outcome, silence, reason = RuleOutcome.PREDICATE_MISSED, SilenceCategory.DELIBERATE_SILENCE, "event_kind_mismatch"
    elif not all_matched:
        outcome, silence, reason = RuleOutcome.PREDICATE_MISSED, SilenceCategory.UNMET_CONDITION, "predicate_unmet"
    elif cd_active:
        outcome, silence, reason = RuleOutcome.COOLDOWN, SilenceCategory.DELIBERATE_SILENCE, "cooldown_active"
    elif not event.delivery_confirmed:
        outcome = RuleOutcome.UNCONFIRMED_DELIVERY
        if overdue:
            delivery_state, silence, reason = DeliveryState.OVERDUE, SilenceCategory.OVERDUE_DELIVERY, "delivery_overdue_unconfirmed"
        else:
            delivery_state, silence, reason = DeliveryState.UNCONFIRMED, SilenceCategory.UNCONFIRMED_DELIVERY, "delivery_receipt_unconfirmed"
    else:
        outcome, delivery_state, received, silence, reason = RuleOutcome.FIRED, DeliveryState.CONFIRMED, True, SilenceCategory.NONE, "matched_and_delivered"

    chosen = next((s for s in definition.steps if s.step_id == step_id), definition.steps[0]) if step_id else definition.steps[0]
    emitted = outcome in (RuleOutcome.FIRED, RuleOutcome.UNCONFIRMED_DELIVERY)
    return EventExplanation(
        mode=mode, question=question, workflow_id=definition.workflow_id, workflow_revision=rev,
        event_cursor=event.seq, event_kind=event.normalized_kind, event_source=event.source,
        event_sha256=event.payload_sha256(), outcome=outcome, silence_category=silence,
        reason=reason, lifecycle_state=lifecycle, retraction_reason=event.retraction_reason,
        superseded_by_seq=event.superseded_by_seq,
        evidence_sufficiency=EvidenceSufficiency.INSUFFICIENT if missing else EvidenceSufficiency.SUFFICIENT,
        missing_evidence=tuple(sorted(set(missing))), visible_inputs=visible,
        evaluated_conditions=tuple(evaluated),
        cooldown={"active": cd_active, "cooldown_seconds": cd, "elapsed_seconds": elapsed, "remaining_seconds": remaining, "prior_fired_seq": prior_fired_seq, "prior_fired_run_id": prior_fired_run_id},
        grants=grants_info,
        ownership=OwnershipView(chosen.step_id, chosen.owner_role, delegated_to, outcome.value),
        dependencies=DependencyView(tuple(blocking_results), tuple(satisfied_results), not blocking_results),
        communication=CommunicationView(chosen.owner_role, "core", message_seq, received, delivery_state, overdue, sent_at if emitted else None, event.delivery_deadline_seconds, confirmed_at_seconds if received else None, receipt_id if emitted else None),
        blocked_refusal_code=refusal_code, workflow_run_id=workflow_run_id, committed_status=committed_status,
    )


def explain_run_record(
    ledger: WorkflowLedger,
    workflow_run_id: str,
    event: CommittedEvent,
    *,
    policy: WorkspacePolicy | None = None,
    question: str = "Why did Advisor interrupt me?",
    now_seconds: int | None = None,
    role_visible_fields: Sequence[str] | None = None,
    blocking_results: Sequence[str] = (),
    satisfied_results: Sequence[str] = (),
    delegated_to: str | None = None,
) -> EventExplanation:
    """Explain a persisted workflow run using the exact revision pinned when it executed."""
    record: WorkflowRunRecord = ledger.open_run(workflow_run_id)
    definition = ledger.get_revision(record.revision)
    prior_ts = prior_seq = None
    if record.prior_fired_run_id is not None:
        prior = ledger.open_run(record.prior_fired_run_id)
        prior_ts, prior_seq = prior.timestamp_seconds, prior.event_seq
    event_identity = (event.workspace_id, event.run_id, event.seq, event.normalized_kind,
                      event.source, event.timestamp_seconds, event.payload_sha256())
    record_identity = (record.workspace_id, record.source_run_id, record.event_seq, record.event_kind,
                       record.event_source, record.timestamp_seconds, record.event_sha256)
    if event_identity != record_identity:
        raise WorkflowError(
            WorkflowRefusalCode.DUPLICATE_CONFLICT,
            f"Retained event does not match workflow run {record.workflow_run_id}.",
        )

    receipt = record.delivery_receipt or {}
    retracted = record.input_status in ("retracted", "superseded")
    effective_event = replace(
        event, read_by_role=record.status is not AdmissionStatus.UNREAD, source_is_probe=False,
        retracted=retracted, retraction_reason=record.retraction_reason,
        superseded_by_seq=record.superseded_by_seq, delivery_confirmed=receipt.get("confirmed", False),
        delivery_sent_at_seconds=receipt.get("sent_at_seconds"),
        delivery_deadline_seconds=receipt.get("deadline_seconds"), grant_workspace_id=None,
    )
    emitted = record.status in (AdmissionStatus.FIRED, AdmissionStatus.UNCONFIRMED_DELIVERY)
    missing = ["delivery_receipt"] if emitted and not receipt else []
    result = explain_event(
        definition=definition, event=effective_event, question=question,
        mode=InspectMode.HISTORY_VIEW, prior_fired_timestamp_seconds=prior_ts,
        prior_fired_seq=prior_seq, prior_fired_run_id=record.prior_fired_run_id,
        now_seconds=int(time()) if now_seconds is None else now_seconds,
        role_visible_fields=role_visible_fields, delegated_to=delegated_to,
        blocking_results=blocking_results, satisfied_results=satisfied_results,
        message_seq=receipt.get("message_seq"), confirmed_at_seconds=receipt.get("confirmed_at_seconds"),
        receipt_id=receipt.get("receipt_id"), workflow_run_id=record.workflow_run_id,
        committed_status=record.status.value, missing_evidence=missing,
    )
    communication = result.communication
    if emitted and receipt.get("confirmed") and (
        communication.message_seq is None or communication.confirmed_at_seconds is None
    ):
        missing.append("core_message_receipt")
        communication = replace(communication, received_by_core=None)
    dependencies = result.dependencies
    if any(step.depends_on for step in definition.steps) and not (blocking_results or satisfied_results):
        missing.append("dependency_results")
        dependencies = replace(dependencies, ready=None)
    grants = dict(result.grants)
    recorded_grants = record.resolved_policy.get("resolved_grants")
    if recorded_grants is not None:
        grants |= {
            "available": recorded_grants, "missing": {}, "satisfied": True,
            "effective_max_runs": record.resolved_policy.get("effective_max_runs"),
            "effective_max_effects": record.resolved_policy.get("effective_max_effects"),
        }
    else:
        missing.append("recorded_workspace_grants")
    conditions = tuple({
        key: value for key, value in row.items()
        if key != "actual" or row["field"].split(".", 1)[0] in result.visible_inputs
    } for row in record.predicate_results)
    return replace(
        result, grants=grants, evaluated_conditions=conditions, missing_evidence=tuple(missing),
        communication=communication, dependencies=dependencies,
        evidence_sufficiency=EvidenceSufficiency.INSUFFICIENT if missing else EvidenceSufficiency.SUFFICIENT,
    )


@dataclass(frozen=True, slots=True)
class DraftSnapshot:
    """User composer draft preserved intact while opening and closing an explanation panel."""

    text: str
    cursor: int


class ExplanationPanelSession:
    """Read-only explanation overlay state preserving draft text and ledger bytes."""

    def __init__(self, *, draft: DraftSnapshot, explanation: EventExplanation, ledger: WorkflowLedger | None = None) -> None:
        self._draft = draft
        self.explanation = explanation
        self._ledger = ledger
        self._before = {} if ledger is None else ledger.snapshot_digests()
        self.is_open = True

    @property
    def draft(self) -> DraftSnapshot:
        return self._draft

    def close(self) -> dict[str, Any]:
        """Close the explanation panel, asserting zero mutation of ledger bytes or user draft."""
        self.is_open = False
        after = {} if self._ledger is None else self._ledger.snapshot_digests()
        if after != self._before:
            raise WorkflowError(WorkflowRefusalCode.REVISION_CONFLICT, "Explanation panel violated read-only guarantee.")
        return {"closed": True, "draft_preserved": True, "draft": {"text": self._draft.text, "cursor": self._draft.cursor}, "ledger_unchanged": True}


def diff_revisions(base: WorkflowDefinition, candidate: WorkflowDefinition) -> dict[str, Any]:
    """Produce a deterministic field-level diff between two workflow revisions."""
    b_body, c_body = base.body_dict(), candidate.body_dict()
    changes = {
        field: {"before": b_body[field], "after": c_body[field]}
        for field in ("name", "goal", "inputs", "trigger", "steps", "stopping_conditions", "role_grants", "effects")
        if b_body[field] != c_body[field]
    }
    return {
        "workflow_id": base.workflow_id, "base_revision": base.revision(),
        "candidate_revision": candidate.revision(), "candidate_parent": candidate.parent,
        "is_direct_child": candidate.parent == base.revision(),
        "changed_field_names": sorted(changes), "changes": changes,
    }


@dataclass(frozen=True, slots=True)
class PreviewComparison:
    """Side-effect-free dual-revision rule evaluation over retained events."""

    mode: InspectMode
    workflow_id: str
    base_revision: str
    candidate_revision: str
    diff: Mapping[str, Any]
    events_evaluated: int
    added_wakes: tuple[dict[str, Any], ...]
    removed_wakes: tuple[dict[str, Any], ...]
    newly_missed_events: tuple[dict[str, Any], ...]
    changed_outcomes: tuple[dict[str, Any], ...]
    unchanged_events: tuple[dict[str, Any], ...]
    external_effects_dispatched: int
    policy_outcome_requires_fresh_run: bool
    ledger_bytes_unchanged: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value, "workflow_id": self.workflow_id,
            "base_revision": self.base_revision, "candidate_revision": self.candidate_revision,
            "diff": dict(self.diff), "events_evaluated": self.events_evaluated,
            "added_wakes": list(self.added_wakes), "removed_wakes": list(self.removed_wakes),
            "newly_missed_events": list(self.newly_missed_events),
            "changed_outcomes": list(self.changed_outcomes),
            "unchanged_events": list(self.unchanged_events),
            "external_effects_dispatched": self.external_effects_dispatched,
            "policy_outcome_requires_fresh_run": self.policy_outcome_requires_fresh_run,
            "ledger_bytes_unchanged": self.ledger_bytes_unchanged,
        }


def _dedup_preview_events(events: Sequence[CommittedEvent]) -> tuple[list[CommittedEvent], int]:
    """Preserve first delivery of identical (workspace, run, seq); fail closed on digest conflict."""
    seen: dict[tuple[str, str, int], str] = {}
    unique: list[CommittedEvent] = []
    duplicates = 0
    for event in sorted(events, key=lambda ev: (ev.timestamp_seconds, ev.seq)):
        key = (event.workspace_id, event.run_id, event.seq)
        sha = event.payload_sha256()
        if key in seen:
            if seen[key] != sha:
                raise WorkflowError(WorkflowRefusalCode.DUPLICATE_CONFLICT, f"Duplicate event {key!r} carries conflicting payload digest.")
            duplicates += 1
            continue
        seen[key] = sha
        unique.append(event)
    return unique, duplicates


def _simulate_sequence(definition: WorkflowDefinition, events: Sequence[CommittedEvent], policy: WorkspacePolicy, *, now_seconds: int | None) -> list[EventExplanation]:
    results: list[EventExplanation] = []
    last_ts = last_seq = None
    for event in events:
        exp = explain_event(
            definition=definition, event=event, policy=policy, question="Deterministic rule preview",
            mode=InspectMode.RULE_PREVIEW, prior_fired_timestamp_seconds=last_ts,
            prior_fired_seq=last_seq, now_seconds=now_seconds,
        )
        if exp.outcome in (RuleOutcome.FIRED, RuleOutcome.UNCONFIRMED_DELIVERY):
            last_ts, last_seq = event.timestamp_seconds, event.seq
        results.append(exp)
    return results


def preview_revision_pair(
    base: WorkflowDefinition,
    candidate: WorkflowDefinition,
    retained_events: Sequence[CommittedEvent],
    policy: WorkspacePolicy,
    *,
    ledger: WorkflowLedger | None = None,
    now_seconds: int | None = None,
) -> PreviewComparison:
    """Preview two revisions on identical retained input with zero external effects or disk writes."""
    if len(retained_events) > _MAX_PREVIEW_EVENTS:
        raise WorkflowError(WorkflowRefusalCode.RUN_LIMIT_EXCEEDED, f"Preview accepts at most {_MAX_PREVIEW_EVENTS} events.")
    before = {} if ledger is None else ledger.snapshot_digests()
    ordered, _ = _dedup_preview_events(retained_events)
    base_res = _simulate_sequence(base, ordered, policy, now_seconds=now_seconds)
    cand_res = _simulate_sequence(candidate, ordered, policy, now_seconds=now_seconds)
    added, removed, newly_missed, changed, unchanged = [], [], [], [], []
    wake_set = {RuleOutcome.FIRED, RuleOutcome.UNCONFIRMED_DELIVERY}
    for event, b_exp, c_exp in zip(ordered, base_res, cand_res, strict=True):
        row = {
            "event_seq": event.seq, "run_id": event.run_id, "event_kind": event.normalized_kind,
            "source": event.source, "payload_sha256": event.payload_sha256(),
            "lifecycle_state": b_exp.lifecycle_state.value,
            "base_outcome": b_exp.outcome.value, "base_reason": b_exp.reason,
            "candidate_outcome": c_exp.outcome.value, "candidate_reason": c_exp.reason,
        }
        if b_exp.outcome == c_exp.outcome and b_exp.reason == c_exp.reason:
            unchanged.append(row)
            continue
        changed.append(row)
        if b_exp.outcome not in wake_set and c_exp.outcome in wake_set:
            added.append(row)
        elif b_exp.outcome in wake_set and c_exp.outcome not in wake_set:
            removed.append(row)
            if c_exp.outcome in (RuleOutcome.PREDICATE_MISSED, RuleOutcome.COOLDOWN):
                newly_missed.append(row)
    if (ledger.snapshot_digests() if ledger is not None else {}) != before:
        raise WorkflowError(WorkflowRefusalCode.REVISION_CONFLICT, "Preview mutated ledger files on disk.")
    return PreviewComparison(
        mode=InspectMode.RULE_PREVIEW, workflow_id=base.workflow_id,
        base_revision=base.revision(), candidate_revision=candidate.revision(),
        diff=diff_revisions(base, candidate), events_evaluated=len(ordered),
        added_wakes=tuple(added), removed_wakes=tuple(removed),
        newly_missed_events=tuple(newly_missed), changed_outcomes=tuple(changed),
        unchanged_events=tuple(unchanged), external_effects_dispatched=0,
        policy_outcome_requires_fresh_run=bool(changed), ledger_bytes_unchanged=True,
    )


def adopt_previewed_revision(ledger: WorkflowLedger, candidate: WorkflowDefinition, *, expected_active_revision: str, actor: str = "owner", reason: str = "adopt_previewed_revision") -> dict[str, Any]:
    """Commit and activate a previewed revision at an explicit boundary, keeping prior runs pinned."""
    current = ledger.active_revision()
    if current != expected_active_revision:
        raise WorkflowError(WorkflowRefusalCode.STALE_REVISION, f"Active revision is {current}, expected {expected_active_revision}.", context={"current": current, "expected": expected_active_revision})
    saved = ledger.save_revision(candidate, activate=False, actor=actor, reason="stage_candidate")
    return ledger.set_active_revision(saved["revision"], expected_active_revision=expected_active_revision, action="adopt", actor=actor, reason=reason) | {"path": saved["path"], "workflow_id": candidate.workflow_id}


def revert_to_revision(ledger: WorkflowLedger, target_revision: str, *, expected_active_revision: str, actor: str = "owner", reason: str = "revert_revision") -> dict[str, Any]:
    """Revert active workflow pointer to an exact pinned prior SHA-256 without altering history."""
    return ledger.set_active_revision(target_revision, expected_active_revision=expected_active_revision, action="revert", actor=actor, reason=reason)


@dataclass(frozen=True, slots=True)
class AlternativeRunRequest:
    """Typed boundary record separating a fresh alternative policy run from read-only rule preview."""

    mode: InspectMode
    workflow_revision: str
    run_id: str
    executable_checkpoint: str | None
    authorized_budget_usd_micros: int
    approval_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value, "workflow_revision": self.workflow_revision,
            "run_id": self.run_id, "executable_checkpoint": self.executable_checkpoint,
            "authorized_budget_usd_micros": self.authorized_budget_usd_micros,
            "approval_digest": self.approval_digest,
        }


def request_alternative_run(*, workflow_revision: str, fresh_run_id: str | None, executable_checkpoint: str | None, authorized_budget_usd_micros: int | None) -> AlternativeRunRequest:
    """Require an executable checkpoint or fresh run ID + authorized budget for policy changes."""
    if not fresh_run_id and not executable_checkpoint:
        raise WorkflowError(WorkflowRefusalCode.INVALID_DEFINITION, "A changed policy outcome requires executable_checkpoint or matched fresh_run_id.")
    if type(authorized_budget_usd_micros) is not int or authorized_budget_usd_micros < 0:
        raise WorkflowError(WorkflowRefusalCode.INVALID_DEFINITION, "Alternative run requires non-negative integer authorized_budget_usd_micros.")
    resolved_run = fresh_run_id or f"alt-{canonical_digest({'rev': workflow_revision, 'ckpt': executable_checkpoint})}"
    approval = canonical_digest({"workflow_revision": workflow_revision, "run_id": resolved_run, "executable_checkpoint": executable_checkpoint, "authorized_budget_usd_micros": authorized_budget_usd_micros})
    return AlternativeRunRequest(InspectMode.ALTERNATIVE_RUN, workflow_revision, resolved_run, executable_checkpoint, authorized_budget_usd_micros, approval)
