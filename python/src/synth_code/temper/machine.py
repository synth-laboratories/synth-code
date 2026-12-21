"""Attempt-fenced Temper state machine runtime and durable transition log (SUB-635)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .errors import (
    TEMPER_LIMITS,
    TemperTransitionError,
    TemperValidationError,
    normalize_enum,
    validate_non_empty_text,
    validate_non_negative_int,
    validate_positive_int,
    validate_semantic_id,
    validate_sha256,
    validate_timestamp_ms,
)
from .machine_spec import (
    TEMPER_MACHINE_SCHEMA,
    AutomationSpec,
    ValidationReport,
    validate_automation_spec,
)
from .machine_types import (
    ActionKind,
    ActionSpec,
    AutomationKind,
    CapabilityGrant,
    ComputeBudget,
    GuardOp,
    GuardSpec,
    MachineLifecycle,
    StateSpec,
    TransitionDisposition,
    TransitionLimit,
    TransitionSpec,
    reject_unknown_fields,
)

__all__ = [
    "TEMPER_MACHINE_SCHEMA",
    "ActionKind",
    "ActionSpec",
    "AutomationKind",
    "AutomationSpec",
    "CapabilityGrant",
    "ComputeBudget",
    "GuardOp",
    "GuardSpec",
    "MachineLifecycle",
    "StateMachineRuntime",
    "StateSpec",
    "TransitionDisposition",
    "TransitionLimit",
    "TransitionRecord",
    "TransitionSpec",
    "ValidationReport",
    "validate_automation_spec",
]


@dataclass(frozen=True, slots=True)
class TransitionRecord:
    """Durable, immutable execution log entry for one state-machine evaluation."""

    seq: int
    automation_id: str
    spec_revision: int
    spec_digest: str
    attempt_generation: int
    from_state: str
    to_state: str
    event_kind: str
    trigger_seq: int
    action_kind: ActionKind
    action_target: str
    reason: str
    timestamp_ms: int
    transition_count: int
    transition_limit: int | None
    disposition: TransitionDisposition
    dedupe_key: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "seq", validate_positive_int(self.seq, "record.seq"))
        object.__setattr__(
            self, "automation_id", validate_semantic_id(self.automation_id, "record.automation_id")
        )
        object.__setattr__(
            self, "spec_revision", validate_positive_int(self.spec_revision, "record.spec_revision")
        )
        object.__setattr__(
            self, "spec_digest", validate_sha256(self.spec_digest, "record.spec_digest")
        )
        object.__setattr__(
            self,
            "attempt_generation",
            validate_positive_int(self.attempt_generation, "record.attempt_generation"),
        )
        object.__setattr__(
            self, "from_state", validate_semantic_id(self.from_state, "record.from_state")
        )
        object.__setattr__(
            self, "to_state", validate_semantic_id(self.to_state, "record.to_state")
        )
        object.__setattr__(
            self, "event_kind", validate_semantic_id(self.event_kind, "record.event_kind")
        )
        object.__setattr__(
            self, "trigger_seq", validate_non_negative_int(self.trigger_seq, "record.trigger_seq")
        )
        object.__setattr__(
            self, "action_kind", normalize_enum(self.action_kind, ActionKind, "record.action_kind")
        )
        object.__setattr__(
            self, "action_target", validate_semantic_id(self.action_target, "record.action_target")
        )
        object.__setattr__(
            self,
            "reason",
            validate_non_empty_text(self.reason, "record.reason", allow_empty=True),
        )
        object.__setattr__(
            self, "timestamp_ms", validate_timestamp_ms(self.timestamp_ms, "record.timestamp_ms")
        )
        object.__setattr__(
            self,
            "transition_count",
            validate_non_negative_int(self.transition_count, "record.transition_count"),
        )
        if self.transition_limit is not None:
            object.__setattr__(
                self,
                "transition_limit",
                validate_positive_int(self.transition_limit, "record.transition_limit"),
            )
        object.__setattr__(
            self,
            "disposition",
            normalize_enum(self.disposition, TransitionDisposition, "record.disposition"),
        )
        if self.dedupe_key is not None:
            object.__setattr__(
                self, "dedupe_key", validate_semantic_id(self.dedupe_key, "record.dedupe_key")
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "automation_id": self.automation_id,
            "spec_revision": self.spec_revision,
            "spec_digest": self.spec_digest,
            "attempt_generation": self.attempt_generation,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "event_kind": self.event_kind,
            "trigger_seq": self.trigger_seq,
            "action_kind": self.action_kind.value,
            "action_target": self.action_target,
            "reason": self.reason,
            "timestamp_ms": self.timestamp_ms,
            "transition_count": self.transition_count,
            "transition_limit": self.transition_limit,
            "disposition": self.disposition.value,
            "dedupe_key": self.dedupe_key,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TransitionRecord:
        allowed = {
            "seq",
            "automation_id",
            "spec_revision",
            "spec_digest",
            "attempt_generation",
            "from_state",
            "to_state",
            "event_kind",
            "trigger_seq",
            "action_kind",
            "action_target",
            "reason",
            "timestamp_ms",
            "transition_count",
            "transition_limit",
            "disposition",
            "dedupe_key",
        }
        reject_unknown_fields(raw, allowed, "transition_record")
        return cls(**raw)


class StateMachineRuntime:
    """Attempt-fenced, receipt-backed Temper state machine runtime."""

    def __init__(
        self,
        spec: AutomationSpec,
        *,
        allowed_grants: frozenset[CapabilityGrant] | None = None,
        attempt_generation: int = 1,
        initial_dedupe_keys: frozenset[str] = frozenset(),
        initial_seq: int = 0,
    ) -> None:
        self._validation = validate_automation_spec(spec, allowed_grants=allowed_grants)
        self._spec = spec
        self._spec_digest = self._validation.spec_digest
        self._states_by_name: dict[str, StateSpec] = {s.name: s for s in spec.states}
        self._current_state = spec.initial_state
        self._lifecycle = MachineLifecycle.ACTIVE
        self._transition_count = 0
        self._state_visits: dict[str, int] = {spec.initial_state: 1}
        self._attempt_generation = validate_positive_int(attempt_generation, "attempt_generation")
        self._seq = validate_non_negative_int(initial_seq, "initial_seq")
        self._history: list[TransitionRecord] = []
        self._dedupe_keys: set[str] = set(initial_dedupe_keys)
        self._paused_reason: str | None = None
        self._failed_reason: str | None = None
        self._last_event_at_ms: int | None = None

    @property
    def spec(self) -> AutomationSpec:
        return self._spec

    @property
    def spec_digest(self) -> str:
        return self._spec_digest

    @property
    def validation_report(self) -> ValidationReport:
        return self._validation

    @property
    def current_state(self) -> str:
        return self._current_state

    @property
    def lifecycle(self) -> MachineLifecycle:
        return self._lifecycle

    @property
    def transition_count(self) -> int:
        return self._transition_count

    @property
    def transition_limit(self) -> int | None:
        return self._spec.limit.max_transitions if self._spec.limit is not None else None

    @property
    def attempt_generation(self) -> int:
        return self._attempt_generation

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def history(self) -> tuple[TransitionRecord, ...]:
        return tuple(self._history)

    @property
    def committed_dedupe_keys(self) -> frozenset[str]:
        return frozenset(self._dedupe_keys)

    @property
    def paused_reason(self) -> str | None:
        return self._paused_reason

    @property
    def failed_reason(self) -> str | None:
        return self._failed_reason

    def _append_record(self, record: TransitionRecord) -> TransitionRecord:
        self._history.append(record)
        if len(self._history) > TEMPER_LIMITS.history_entries_max:
            del self._history[: len(self._history) - TEMPER_LIMITS.history_entries_max]
        return record

    def _make_record(
        self,
        *,
        from_state: str,
        to_state: str,
        event_kind: str,
        trigger_seq: int,
        action_kind: ActionKind,
        action_target: str,
        reason: str,
        timestamp_ms: int,
        disposition: TransitionDisposition,
        dedupe_key: str | None,
    ) -> TransitionRecord:
        self._seq += 1
        return self._append_record(
            TransitionRecord(
                seq=self._seq,
                automation_id=self._spec.automation_id,
                spec_revision=self._spec.revision,
                spec_digest=self._spec_digest,
                attempt_generation=self._attempt_generation,
                from_state=from_state,
                to_state=to_state,
                event_kind=event_kind,
                trigger_seq=trigger_seq,
                action_kind=action_kind,
                action_target=action_target,
                reason=reason,
                timestamp_ms=timestamp_ms,
                transition_count=self._transition_count,
                transition_limit=self.transition_limit,
                disposition=disposition,
                dedupe_key=dedupe_key,
            )
        )

    def apply_event(
        self,
        event_kind: str,
        payload: Mapping[str, Any] | None = None,
        *,
        trigger_seq: int,
        timestamp_ms: int,
        dedupe_key: str | None = None,
        expected_generation: int | None = None,
    ) -> TransitionRecord:
        """Evaluate an event against the current state and append a durable TransitionRecord."""
        clean_event = validate_semantic_id(event_kind, "event_kind")
        clean_trigger_seq = validate_non_negative_int(trigger_seq, "trigger_seq")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        clean_dedupe = (
            validate_semantic_id(dedupe_key, "dedupe_key") if dedupe_key is not None else None
        )
        event_payload: Mapping[str, Any] = payload if payload is not None else {}

        if expected_generation is not None and expected_generation != self._attempt_generation:
            raise TemperTransitionError(
                "stale_generation",
                "transition",
                f"Expected attempt_generation {self._attempt_generation}, got {expected_generation}.",
                context={"expected": self._attempt_generation, "provided": expected_generation},
            )

        if clean_dedupe is not None and clean_dedupe in self._dedupe_keys:
            return self._make_record(
                from_state=self._current_state,
                to_state=self._current_state,
                event_kind=clean_event,
                trigger_seq=clean_trigger_seq,
                action_kind=ActionKind.NOOP,
                action_target=self._spec.automation_id,
                reason=f"duplicate_event:{clean_dedupe}",
                timestamp_ms=clean_ts,
                disposition=TransitionDisposition.DEDUPLICATED,
                dedupe_key=clean_dedupe,
            )

        if self._lifecycle is not MachineLifecycle.ACTIVE:
            disposition = (
                TransitionDisposition.LIMIT_REACHED
                if self._lifecycle is MachineLifecycle.LIMIT_REACHED
                else TransitionDisposition.REFUSED_INACTIVE
            )
            return self._make_record(
                from_state=self._current_state,
                to_state=self._current_state,
                event_kind=clean_event,
                trigger_seq=clean_trigger_seq,
                action_kind=ActionKind.NOOP,
                action_target=self._spec.automation_id,
                reason=f"lifecycle_{self._lifecycle.value}",
                timestamp_ms=clean_ts,
                disposition=disposition,
                dedupe_key=clean_dedupe,
            )

        candidates = [
            t
            for t in self._spec.transitions
            if t.from_state == self._current_state and t.on_event == clean_event
        ]
        if not candidates:
            return self._make_record(
                from_state=self._current_state,
                to_state=self._current_state,
                event_kind=clean_event,
                trigger_seq=clean_trigger_seq,
                action_kind=ActionKind.NOOP,
                action_target=self._spec.automation_id,
                reason=f"no_transition_for_event:{clean_event}",
                timestamp_ms=clean_ts,
                disposition=TransitionDisposition.NO_MATCH,
                dedupe_key=clean_dedupe,
            )

        matched = next(
            (c for c in candidates if c.guard is None or c.guard.evaluate(event_payload)),
            None,
        )
        if matched is None:
            return self._make_record(
                from_state=self._current_state,
                to_state=self._current_state,
                event_kind=clean_event,
                trigger_seq=clean_trigger_seq,
                action_kind=ActionKind.NOOP,
                action_target=self._spec.automation_id,
                reason="guard_evaluated_false",
                timestamp_ms=clean_ts,
                disposition=TransitionDisposition.GUARD_FALSE,
                dedupe_key=clean_dedupe,
            )

        limit = self._spec.limit
        next_visits = self._state_visits.get(matched.to_state, 0) + 1
        if (
            limit is not None
            and limit.max_per_state_visits is not None
            and next_visits > limit.max_per_state_visits
        ):
            self._lifecycle = MachineLifecycle.LIMIT_REACHED
            self._last_event_at_ms = clean_ts
            if clean_dedupe is not None:
                self._dedupe_keys.add(clean_dedupe)
            return self._make_record(
                from_state=self._current_state,
                to_state=self._current_state,
                event_kind=clean_event,
                trigger_seq=clean_trigger_seq,
                action_kind=ActionKind.BLOCK,
                action_target=matched.to_state,
                reason=f"per_state_visit_limit_reached:{limit.max_per_state_visits}",
                timestamp_ms=clean_ts,
                disposition=TransitionDisposition.LIMIT_REACHED,
                dedupe_key=clean_dedupe,
            )

        prior_state = self._current_state
        self._current_state = matched.to_state
        self._transition_count += 1
        self._state_visits[matched.to_state] = next_visits
        self._last_event_at_ms = clean_ts
        if clean_dedupe is not None:
            self._dedupe_keys.add(clean_dedupe)

        target_state_spec = self._states_by_name[matched.to_state]
        if target_state_spec.terminal:
            self._lifecycle = MachineLifecycle.COMPLETED
            disposition = (
                TransitionDisposition.BLOCKED
                if matched.action.kind is ActionKind.BLOCK
                else TransitionDisposition.APPLIED
            )
            reason = matched.description or f"reached_terminal:{matched.to_state}"
        elif limit is not None and self._transition_count >= limit.max_transitions:
            self._lifecycle = MachineLifecycle.LIMIT_REACHED
            disposition = TransitionDisposition.LIMIT_REACHED
            reason = f"transition_limit_reached:{self._transition_count}/{limit.max_transitions}"
        elif matched.action.kind is ActionKind.BLOCK:
            disposition = TransitionDisposition.BLOCKED
            reason = matched.description or "transition_blocked"
        else:
            disposition = TransitionDisposition.APPLIED
            reason = matched.description or f"event:{clean_event}"

        return self._make_record(
            from_state=prior_state,
            to_state=self._current_state,
            event_kind=clean_event,
            trigger_seq=clean_trigger_seq,
            action_kind=matched.action.kind,
            action_target=matched.action.target,
            reason=reason,
            timestamp_ms=clean_ts,
            disposition=disposition,
            dedupe_key=clean_dedupe,
        )

    def pause(self, *, reason: str = "owner_paused", timestamp_ms: int) -> None:
        clean_reason = validate_non_empty_text(reason, "pause.reason")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._lifecycle is not MachineLifecycle.ACTIVE:
            raise TemperTransitionError(
                "cannot_pause",
                "lifecycle",
                f"Cannot pause automation {self._spec.automation_id!r} in lifecycle {self._lifecycle.value!r}.",
            )
        self._lifecycle = MachineLifecycle.PAUSED
        self._paused_reason = clean_reason
        self._last_event_at_ms = clean_ts

    def resume(self, *, timestamp_ms: int) -> None:
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._lifecycle is not MachineLifecycle.PAUSED:
            raise TemperTransitionError(
                "cannot_resume",
                "lifecycle",
                f"Cannot resume automation {self._spec.automation_id!r} in lifecycle {self._lifecycle.value!r}.",
            )
        self._lifecycle = MachineLifecycle.ACTIVE
        self._paused_reason = None
        self._attempt_generation += 1
        self._last_event_at_ms = clean_ts

    def cancel(self, *, reason: str = "owner_cancelled", timestamp_ms: int) -> None:
        clean_reason = validate_non_empty_text(reason, "cancel.reason")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._lifecycle in {
            MachineLifecycle.COMPLETED,
            MachineLifecycle.CANCELLED,
            MachineLifecycle.LIMIT_REACHED,
        }:
            raise TemperTransitionError(
                "cannot_cancel",
                "lifecycle",
                f"Automation {self._spec.automation_id!r} is already terminal ({self._lifecycle.value}).",
            )
        self._lifecycle = MachineLifecycle.CANCELLED
        self._paused_reason = clean_reason
        self._attempt_generation += 1
        self._last_event_at_ms = clean_ts

    def mark_failed(self, *, reason: str, timestamp_ms: int) -> None:
        clean_reason = validate_non_empty_text(reason, "failed.reason")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        self._lifecycle = MachineLifecycle.FAILED
        self._failed_reason = clean_reason
        self._attempt_generation += 1
        self._last_event_at_ms = clean_ts

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self._spec.to_dict(),
            "spec_digest": self._spec_digest,
            "current_state": self._current_state,
            "lifecycle": self._lifecycle.value,
            "transition_count": self._transition_count,
            "state_visits": dict(self._state_visits),
            "attempt_generation": self._attempt_generation,
            "seq": self._seq,
            "history": [r.to_dict() for r in self._history],
            "dedupe_keys": sorted(self._dedupe_keys),
            "paused_reason": self._paused_reason,
            "failed_reason": self._failed_reason,
            "last_event_at_ms": self._last_event_at_ms,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> StateMachineRuntime:
        allowed = {
            "spec",
            "spec_digest",
            "current_state",
            "lifecycle",
            "transition_count",
            "state_visits",
            "attempt_generation",
            "seq",
            "history",
            "dedupe_keys",
            "paused_reason",
            "failed_reason",
            "last_event_at_ms",
        }
        reject_unknown_fields(raw, allowed, "state_machine_runtime")
        spec = AutomationSpec.from_dict(raw["spec"])
        expected_digest = validate_sha256(raw["spec_digest"], "spec_digest")
        if spec.content_digest() != expected_digest:
            raise TemperValidationError(
                "spec_digest_mismatch",
                "restore",
                "Persisted state machine spec does not match its recorded content digest.",
            )
        runtime = cls(
            spec,
            attempt_generation=raw["attempt_generation"],
            initial_dedupe_keys=frozenset(raw.get("dedupe_keys", ())),
            initial_seq=raw["seq"],
        )
        current_state = validate_semantic_id(raw["current_state"], "current_state")
        if current_state not in runtime._states_by_name:
            raise TemperValidationError(
                "unknown_current_state",
                "restore",
                f"Persisted current_state {current_state!r} does not exist in spec.",
            )
        runtime._current_state = current_state
        runtime._lifecycle = normalize_enum(raw["lifecycle"], MachineLifecycle, "lifecycle")
        runtime._transition_count = validate_non_negative_int(
            raw["transition_count"], "transition_count"
        )
        runtime._state_visits = {
            validate_semantic_id(k, "state_visits.key"): validate_non_negative_int(
                v, "state_visits.value"
            )
            for k, v in raw["state_visits"].items()
        }
        runtime._history = [TransitionRecord.from_dict(item) for item in raw["history"]]
        runtime._paused_reason = raw.get("paused_reason")
        runtime._failed_reason = raw.get("failed_reason")
        runtime._last_event_at_ms = raw.get("last_event_at_ms")
        return runtime
