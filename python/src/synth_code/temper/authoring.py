"""Agent-authored Temper state machine proposals, owner consent, and revision undo (SUB-636)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from .errors import (
    TemperConsentError,
    TemperValidationError,
    normalize_enum,
    validate_non_empty_text,
    validate_positive_int,
    validate_semantic_id,
    validate_sha256,
    validate_timestamp_ms,
)
from .machine import (
    AutomationSpec,
    CapabilityGrant,
    ComputeBudget,
    StateMachineRuntime,
    validate_automation_spec,
)

__all__ = [
    "ActivationPreview",
    "AuthorKind",
    "AutomationProposal",
    "OwnerConsentReceipt",
    "ProposalStatus",
    "RevisionRecord",
    "SpecDiff",
    "TemperAuthoringRegistry",
    "compute_spec_diff",
]


class AuthorKind(StrEnum):
    """Caller identity category distinguishing agent proposals from owner consent."""

    AGENT = "agent"
    OWNER = "owner"
    SYSTEM = "system"


class ProposalStatus(StrEnum):
    """Closed lifecycle of an automation review proposal."""

    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    DECLINED = "declined"
    SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class SpecDiff:
    """Structured semantic diff between a prior active AutomationSpec and a proposed one."""

    added_states: tuple[str, ...]
    removed_states: tuple[str, ...]
    added_transitions: tuple[str, ...]
    removed_transitions: tuple[str, ...]
    added_grants: tuple[CapabilityGrant, ...]
    removed_grants: tuple[CapabilityGrant, ...]
    limit_change: tuple[int | None, int | None] | None
    compute_budget_changed: bool
    added_triggers: tuple[str, ...]
    removed_triggers: tuple[str, ...]
    summary_lines: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "added_states": list(self.added_states),
            "removed_states": list(self.removed_states),
            "added_transitions": list(self.added_transitions),
            "removed_transitions": list(self.removed_transitions),
            "added_grants": [g.value for g in self.added_grants],
            "removed_grants": [g.value for g in self.removed_grants],
            "limit_change": list(self.limit_change) if self.limit_change is not None else None,
            "compute_budget_changed": self.compute_budget_changed,
            "added_triggers": list(self.added_triggers),
            "removed_triggers": list(self.removed_triggers),
            "summary_lines": list(self.summary_lines),
        }


def compute_spec_diff(prior: AutomationSpec | None, candidate: AutomationSpec) -> SpecDiff:
    """Compute a deterministic structured diff between `prior` (or None) and `candidate`."""
    prior_states = {s.name for s in prior.states} if prior is not None else set()
    cand_states = {s.name for s in candidate.states}
    added_states = tuple(sorted(cand_states - prior_states))
    removed_states = tuple(sorted(prior_states - cand_states))

    prior_transitions = {t.signature() for t in prior.transitions} if prior is not None else set()
    cand_transitions = {t.signature() for t in candidate.transitions}
    added_transitions = tuple(sorted(cand_transitions - prior_transitions))
    removed_transitions = tuple(sorted(prior_transitions - cand_transitions))

    prior_grants = set(prior.grants) if prior is not None else set()
    cand_grants = set(candidate.grants)
    added_grants = tuple(sorted((cand_grants - prior_grants), key=lambda g: g.value))
    removed_grants = tuple(sorted((prior_grants - cand_grants), key=lambda g: g.value))

    prior_limit = prior.limit.max_transitions if (prior is not None and prior.limit is not None) else None
    cand_limit = candidate.limit.max_transitions if candidate.limit is not None else None
    limit_change = (prior_limit, cand_limit) if prior_limit != cand_limit else None

    compute_budget_changed = (
        True if prior is None else prior.compute_budget != candidate.compute_budget
    )

    prior_triggers = set(prior.trigger_summaries) if prior is not None else set()
    cand_triggers = set(candidate.trigger_summaries)
    added_triggers = tuple(sorted(cand_triggers - prior_triggers))
    removed_triggers = tuple(sorted(prior_triggers - cand_triggers))

    lines: list[str] = []
    if prior is None:
        lines.append(f"New automation {candidate.automation_id!r} (rev {candidate.revision})")
    else:
        lines.append(
            f"Revise {candidate.automation_id!r}: rev {prior.revision} -> rev {candidate.revision}"
        )
    if added_states:
        lines.append("+ states: " + ", ".join(added_states))
    if removed_states:
        lines.append("- states: " + ", ".join(removed_states))
    if added_transitions:
        lines.append(f"+ transitions ({len(added_transitions)}): " + "; ".join(added_transitions))
    if removed_transitions:
        lines.append(f"- transitions ({len(removed_transitions)}): " + "; ".join(removed_transitions))
    if added_grants:
        lines.append("+ grants: " + ", ".join(g.value for g in added_grants))
    if removed_grants:
        lines.append("- grants: " + ", ".join(g.value for g in removed_grants))
    if limit_change is not None:
        lines.append(f"~ transition_limit: {limit_change[0]} -> {limit_change[1]}")
    if compute_budget_changed:
        b = candidate.compute_budget
        lines.append(
            f"~ compute_budget: runs={b.max_runs}, concurrent={b.max_concurrent}, wall={b.max_wall_seconds}s"
        )
    if added_triggers:
        lines.append("+ triggers: " + ", ".join(added_triggers))
    if removed_triggers:
        lines.append("- triggers: " + ", ".join(removed_triggers))

    return SpecDiff(
        added_states=added_states,
        removed_states=removed_states,
        added_transitions=added_transitions,
        removed_transitions=removed_transitions,
        added_grants=added_grants,
        removed_grants=removed_grants,
        limit_change=limit_change,
        compute_budget_changed=compute_budget_changed,
        added_triggers=added_triggers,
        removed_triggers=removed_triggers,
        summary_lines=tuple(lines),
    )


@dataclass(frozen=True, slots=True)
class ActivationPreview:
    """Owner-facing preview of capabilities, grants, compute, triggers, diff, and digest."""

    automation_id: str
    target_revision: int
    prior_revision: int | None
    spec_digest: str
    capabilities: tuple[CapabilityGrant, ...]
    widened_grants: tuple[CapabilityGrant, ...]
    compute_budget: ComputeBudget
    triggers: tuple[str, ...]
    diff: SpecDiff
    requires_owner_consent: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "automation_id": self.automation_id,
            "target_revision": self.target_revision,
            "prior_revision": self.prior_revision,
            "spec_digest": self.spec_digest,
            "capabilities": [g.value for g in self.capabilities],
            "widened_grants": [g.value for g in self.widened_grants],
            "compute_budget": self.compute_budget.to_dict(),
            "triggers": list(self.triggers),
            "diff": self.diff.to_dict(),
            "requires_owner_consent": self.requires_owner_consent,
        }


@dataclass(frozen=True, slots=True)
class AutomationProposal:
    """Immutable proposal awaiting explicit owner consent bound to `spec_digest`."""

    proposal_id: str
    automation_id: str
    proposed_by: str
    author_kind: AuthorKind
    rationale: str
    spec: AutomationSpec
    spec_digest: str
    prior_revision: int | None
    prior_digest: str | None
    preview: ActivationPreview
    status: ProposalStatus
    created_at_ms: int
    decided_at_ms: int | None = None
    decided_by: str | None = None
    decision_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "proposal_id", validate_semantic_id(self.proposal_id, "proposal_id"))
        object.__setattr__(
            self, "automation_id", validate_semantic_id(self.automation_id, "automation_id")
        )
        object.__setattr__(self, "proposed_by", validate_semantic_id(self.proposed_by, "proposed_by"))
        object.__setattr__(
            self, "author_kind", normalize_enum(self.author_kind, AuthorKind, "author_kind")
        )
        object.__setattr__(self, "rationale", validate_non_empty_text(self.rationale, "rationale"))
        object.__setattr__(self, "spec_digest", validate_sha256(self.spec_digest, "spec_digest"))
        if self.prior_digest is not None:
            object.__setattr__(
                self, "prior_digest", validate_sha256(self.prior_digest, "prior_digest")
            )
        object.__setattr__(self, "status", normalize_enum(self.status, ProposalStatus, "status"))
        object.__setattr__(
            self, "created_at_ms", validate_timestamp_ms(self.created_at_ms, "created_at_ms")
        )
        if self.decided_at_ms is not None:
            object.__setattr__(
                self, "decided_at_ms", validate_timestamp_ms(self.decided_at_ms, "decided_at_ms")
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "automation_id": self.automation_id,
            "proposed_by": self.proposed_by,
            "author_kind": self.author_kind.value,
            "rationale": self.rationale,
            "spec": self.spec.to_dict(),
            "spec_digest": self.spec_digest,
            "prior_revision": self.prior_revision,
            "prior_digest": self.prior_digest,
            "preview": self.preview.to_dict(),
            "status": self.status.value,
            "created_at_ms": self.created_at_ms,
            "decided_at_ms": self.decided_at_ms,
            "decided_by": self.decided_by,
            "decision_reason": self.decision_reason,
        }


@dataclass(frozen=True, slots=True)
class OwnerConsentReceipt:
    """Explicit owner consent receipt cryptographically bound to one proposal digest."""

    consent_id: str
    proposal_id: str
    automation_id: str
    approved_digest: str
    approved_by: str
    approved_at_ms: int
    actor_kind: AuthorKind = AuthorKind.OWNER
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "consent_id", validate_semantic_id(self.consent_id, "consent_id"))
        object.__setattr__(self, "proposal_id", validate_semantic_id(self.proposal_id, "proposal_id"))
        object.__setattr__(
            self, "automation_id", validate_semantic_id(self.automation_id, "automation_id")
        )
        object.__setattr__(
            self, "approved_digest", validate_sha256(self.approved_digest, "approved_digest")
        )
        object.__setattr__(self, "approved_by", validate_semantic_id(self.approved_by, "approved_by"))
        object.__setattr__(
            self, "approved_at_ms", validate_timestamp_ms(self.approved_at_ms, "approved_at_ms")
        )
        object.__setattr__(
            self, "actor_kind", normalize_enum(self.actor_kind, AuthorKind, "actor_kind")
        )
        object.__setattr__(
            self, "note", validate_non_empty_text(self.note, "note", allow_empty=True)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "consent_id": self.consent_id,
            "proposal_id": self.proposal_id,
            "automation_id": self.automation_id,
            "approved_digest": self.approved_digest,
            "approved_by": self.approved_by,
            "approved_at_ms": self.approved_at_ms,
            "actor_kind": self.actor_kind.value,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class RevisionRecord:
    """Durable record of one activated automation revision (or exact undo restoration)."""

    revision: int
    automation_id: str
    spec: AutomationSpec
    spec_digest: str
    attempt_generation: int
    activated_at_ms: int
    activated_by: str
    consent_receipt: OwnerConsentReceipt | None = None
    restored_from_revision: int | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "revision", validate_positive_int(self.revision, "revision"))
        object.__setattr__(
            self, "automation_id", validate_semantic_id(self.automation_id, "automation_id")
        )
        object.__setattr__(self, "spec_digest", validate_sha256(self.spec_digest, "spec_digest"))
        object.__setattr__(
            self,
            "attempt_generation",
            validate_positive_int(self.attempt_generation, "attempt_generation"),
        )
        object.__setattr__(
            self, "activated_at_ms", validate_timestamp_ms(self.activated_at_ms, "activated_at_ms")
        )
        object.__setattr__(
            self, "activated_by", validate_semantic_id(self.activated_by, "activated_by")
        )
        if self.restored_from_revision is not None:
            object.__setattr__(
                self,
                "restored_from_revision",
                validate_positive_int(self.restored_from_revision, "restored_from_revision"),
            )
        object.__setattr__(
            self, "reason", validate_non_empty_text(self.reason, "reason", allow_empty=True)
        )


class TemperAuthoringRegistry:
    """Manages agent-authored proposals, owner consent activation, and revision undo."""

    def __init__(self) -> None:
        self._active: dict[str, StateMachineRuntime] = {}
        self._revisions: dict[str, list[RevisionRecord]] = {}
        self._proposals: dict[str, AutomationProposal] = {}
        self._dedupe_ledgers: dict[str, set[str]] = {}
        self._generations: dict[str, int] = {}
        self._last_seqs: dict[str, int] = {}
        self._proposal_counter: int = 0

    def active_runtime(self, automation_id: str) -> StateMachineRuntime | None:
        return self._active.get(automation_id)

    def active_automations(self) -> Mapping[str, StateMachineRuntime]:
        return dict(self._active)

    def proposal(self, proposal_id: str) -> AutomationProposal | None:
        return self._proposals.get(proposal_id)

    def pending_proposals(self, automation_id: str | None = None) -> tuple[AutomationProposal, ...]:
        items = [
            p
            for p in self._proposals.values()
            if p.status is ProposalStatus.PENDING_REVIEW
            and (automation_id is None or p.automation_id == automation_id)
        ]
        return tuple(sorted(items, key=lambda p: p.created_at_ms))

    def revision_history(self, automation_id: str) -> tuple[RevisionRecord, ...]:
        return tuple(self._revisions.get(automation_id, ()))

    def _sync_runtime_ledger(self, automation_id: str) -> None:
        runtime = self._active.get(automation_id)
        if runtime is None:
            return
        ledger = self._dedupe_ledgers.setdefault(automation_id, set())
        ledger.update(runtime.committed_dedupe_keys)
        self._generations[automation_id] = max(
            self._generations.get(automation_id, 0), runtime.attempt_generation
        )
        self._last_seqs[automation_id] = max(self._last_seqs.get(automation_id, 0), runtime.seq)

    def propose(
        self,
        spec: AutomationSpec,
        *,
        proposed_by: str,
        rationale: str,
        timestamp_ms: int,
        author_kind: AuthorKind = AuthorKind.AGENT,
        allowed_grants: frozenset[CapabilityGrant] | None = None,
        proposal_id: str | None = None,
    ) -> AutomationProposal:
        """Validate a candidate spec and create a reviewable proposal without activating it."""
        validation = validate_automation_spec(spec, allowed_grants=allowed_grants)
        clean_author_kind = normalize_enum(author_kind, AuthorKind, "author_kind")
        clean_proposed_by = validate_semantic_id(proposed_by, "proposed_by")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")

        prior_runtime = self._active.get(spec.automation_id)
        prior_spec = prior_runtime.spec if prior_runtime is not None else None
        prior_rev = prior_spec.revision if prior_spec is not None else None
        prior_digest = prior_runtime.spec_digest if prior_runtime is not None else None

        if prior_rev is not None and spec.revision <= prior_rev:
            raise TemperValidationError(
                "non_monotonic_revision",
                "proposal",
                f"Proposed revision {spec.revision} must exceed active revision {prior_rev}.",
            )

        diff = compute_spec_diff(prior_spec, spec)
        preview = ActivationPreview(
            automation_id=spec.automation_id,
            target_revision=spec.revision,
            prior_revision=prior_rev,
            spec_digest=validation.spec_digest,
            capabilities=tuple(sorted(spec.grants, key=lambda g: g.value)),
            widened_grants=diff.added_grants,
            compute_budget=spec.compute_budget,
            triggers=spec.trigger_summaries,
            diff=diff,
            requires_owner_consent=True,
        )

        if proposal_id is None:
            self._proposal_counter += 1
            resolved_id = f"prop-{spec.automation_id}-r{spec.revision}-{self._proposal_counter}"
        else:
            resolved_id = validate_semantic_id(proposal_id, "proposal_id")
            if resolved_id in self._proposals:
                raise TemperValidationError(
                    "duplicate_proposal_id",
                    "proposal",
                    f"Proposal {resolved_id!r} already exists.",
                )

        proposal = AutomationProposal(
            proposal_id=resolved_id,
            automation_id=spec.automation_id,
            proposed_by=clean_proposed_by,
            author_kind=clean_author_kind,
            rationale=rationale,
            spec=spec,
            spec_digest=validation.spec_digest,
            prior_revision=prior_rev,
            prior_digest=prior_digest,
            preview=preview,
            status=ProposalStatus.PENDING_REVIEW,
            created_at_ms=clean_ts,
        )
        self._proposals[resolved_id] = proposal
        return proposal

    def approve_and_activate(
        self,
        proposal_id: str,
        *,
        consent: OwnerConsentReceipt,
        timestamp_ms: int,
        allowed_grants: frozenset[CapabilityGrant] | None = None,
    ) -> RevisionRecord:
        """Activate a pending proposal only with exact owner consent bound to its SHA-256 digest."""
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        proposal = self._proposals.get(proposal_id)
        if proposal is None:
            raise TemperConsentError(
                "proposal_not_found",
                "consent",
                f"Proposal {proposal_id!r} was not found.",
            )
        if proposal.status is not ProposalStatus.PENDING_REVIEW:
            raise TemperConsentError(
                "proposal_not_pending",
                "consent",
                f"Proposal {proposal_id!r} is in status {proposal.status.value!r}, not pending_review.",
            )
        if not isinstance(consent, OwnerConsentReceipt):
            raise TemperConsentError(
                "missing_owner_consent",
                "consent",
                "Activation requires an explicit OwnerConsentReceipt.",
            )
        if consent.actor_kind is not AuthorKind.OWNER:
            raise TemperConsentError(
                "consent_actor_forbidden",
                "consent",
                f"Only an owner may grant activation consent (got {consent.actor_kind.value!r}).",
            )
        if consent.proposal_id != proposal.proposal_id:
            raise TemperConsentError(
                "consent_proposal_mismatch",
                "consent",
                f"Consent bound to proposal {consent.proposal_id!r} cannot activate {proposal.proposal_id!r}.",
            )
        if consent.automation_id != proposal.automation_id:
            raise TemperConsentError(
                "consent_automation_mismatch",
                "consent",
                f"Consent bound to automation {consent.automation_id!r} cannot activate {proposal.automation_id!r}.",
            )
        if consent.approved_digest != proposal.spec_digest:
            raise TemperConsentError(
                "consent_digest_mismatch",
                "consent",
                "Owner consent digest does not match the proposed automation spec digest.",
                context={
                    "expected_digest": proposal.spec_digest,
                    "approved_digest": consent.approved_digest,
                },
            )

        current_runtime = self._active.get(proposal.automation_id)
        current_digest = current_runtime.spec_digest if current_runtime is not None else None
        if proposal.prior_digest != current_digest:
            raise TemperConsentError(
                "stale_prior_revision",
                "consent",
                f"Active revision for {proposal.automation_id!r} changed since proposal {proposal.proposal_id!r} was prepared.",
                context={
                    "proposal_prior_digest": proposal.prior_digest,
                    "current_active_digest": current_digest,
                },
            )

        # Re-validate against any current policy ceiling before mutating active state.
        validate_automation_spec(proposal.spec, allowed_grants=allowed_grants)

        self._sync_runtime_ledger(proposal.automation_id)
        next_gen = self._generations.get(proposal.automation_id, 0) + 1
        next_seq = self._last_seqs.get(proposal.automation_id, 0)
        ledger = frozenset(self._dedupe_ledgers.get(proposal.automation_id, set()))

        runtime = StateMachineRuntime(
            proposal.spec,
            allowed_grants=allowed_grants,
            attempt_generation=next_gen,
            initial_dedupe_keys=ledger,
            initial_seq=next_seq,
        )
        self._active[proposal.automation_id] = runtime
        self._generations[proposal.automation_id] = next_gen

        approved_proposal = replace(
            proposal,
            status=ProposalStatus.APPROVED,
            decided_at_ms=clean_ts,
            decided_by=consent.approved_by,
            decision_reason=consent.note or "approved",
        )
        self._proposals[proposal.proposal_id] = approved_proposal

        # Supersede any other pending proposals targeting the same automation.
        for pid, other in list(self._proposals.items()):
            if (
                pid != proposal.proposal_id
                and other.automation_id == proposal.automation_id
                and other.status is ProposalStatus.PENDING_REVIEW
            ):
                self._proposals[pid] = replace(
                    other,
                    status=ProposalStatus.SUPERSEDED,
                    decided_at_ms=clean_ts,
                    decided_by=consent.approved_by,
                    decision_reason=f"superseded_by:{proposal.proposal_id}",
                )

        record = RevisionRecord(
            revision=proposal.spec.revision,
            automation_id=proposal.automation_id,
            spec=proposal.spec,
            spec_digest=proposal.spec_digest,
            attempt_generation=next_gen,
            activated_at_ms=clean_ts,
            activated_by=consent.approved_by,
            consent_receipt=consent,
            reason=proposal.rationale,
        )
        self._revisions.setdefault(proposal.automation_id, []).append(record)
        return record

    def decline(
        self,
        proposal_id: str,
        *,
        declined_by: str,
        reason: str,
        timestamp_ms: int,
    ) -> AutomationProposal:
        """Decline a pending proposal, leaving any active automation completely untouched."""
        clean_declined_by = validate_semantic_id(declined_by, "declined_by")
        clean_reason = validate_non_empty_text(reason, "reason")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")

        proposal = self._proposals.get(proposal_id)
        if proposal is None:
            raise TemperConsentError(
                "proposal_not_found",
                "consent",
                f"Proposal {proposal_id!r} was not found.",
            )
        if proposal.status is not ProposalStatus.PENDING_REVIEW:
            raise TemperConsentError(
                "proposal_not_pending",
                "consent",
                f"Proposal {proposal_id!r} is already {proposal.status.value!r}.",
            )
        declined = replace(
            proposal,
            status=ProposalStatus.DECLINED,
            decided_at_ms=clean_ts,
            decided_by=clean_declined_by,
            decision_reason=clean_reason,
        )
        self._proposals[proposal_id] = declined
        return declined

    def undo(
        self,
        automation_id: str,
        *,
        restored_by: str,
        reason: str,
        timestamp_ms: int,
        target_revision: int | None = None,
    ) -> RevisionRecord:
        """Restore the exact prior revision without re-firing already committed trigger keys."""
        clean_id = validate_semantic_id(automation_id, "automation_id")
        clean_actor = validate_semantic_id(restored_by, "restored_by")
        clean_reason = validate_non_empty_text(reason, "reason")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")

        history = self._revisions.get(clean_id, [])
        if len(history) < 2 and target_revision is None:
            raise TemperConsentError(
                "no_prior_revision",
                "undo",
                f"Automation {clean_id!r} has no prior revision to restore.",
            )

        target_record: RevisionRecord | None = None
        if target_revision is None:
            current_digest = history[-1].spec_digest
            for candidate in reversed(history[:-1]):
                if candidate.spec_digest != current_digest or candidate.revision != history[-1].revision:
                    target_record = candidate
                    break
            if target_record is None:
                target_record = history[-2]
        else:
            clean_target = validate_positive_int(target_revision, "target_revision")
            for candidate in history:
                if candidate.revision == clean_target:
                    target_record = candidate
                    break
            if target_record is None:
                raise TemperConsentError(
                    "revision_not_found",
                    "undo",
                    f"Revision {clean_target} does not exist for automation {clean_id!r}.",
                )

        # Preserve durable dedupe ledger and monotonic generation/seq across rollback.
        self._sync_runtime_ledger(clean_id)
        next_gen = self._generations.get(clean_id, 0) + 1
        next_seq = self._last_seqs.get(clean_id, 0)
        ledger = frozenset(self._dedupe_ledgers.get(clean_id, set()))

        restored_runtime = StateMachineRuntime(
            target_record.spec,
            attempt_generation=next_gen,
            initial_dedupe_keys=ledger,
            initial_seq=next_seq,
        )
        self._active[clean_id] = restored_runtime
        self._generations[clean_id] = next_gen

        restoration = RevisionRecord(
            revision=target_record.revision,
            automation_id=clean_id,
            spec=target_record.spec,
            spec_digest=target_record.spec_digest,
            attempt_generation=next_gen,
            activated_at_ms=clean_ts,
            activated_by=clean_actor,
            consent_receipt=target_record.consent_receipt,
            restored_from_revision=target_record.revision,
            reason=clean_reason,
        )
        history.append(restoration)
        return restoration

    def remove(self, automation_id: str) -> bool:
        """Remove an active automation cleanly while preserving its dedupe ledger."""
        clean_id = validate_semantic_id(automation_id, "automation_id")
        self._sync_runtime_ledger(clean_id)
        return self._active.pop(clean_id, None) is not None
