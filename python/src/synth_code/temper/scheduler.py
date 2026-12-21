"""Replay-safe event trigger router and cron re-exports (SUB-639)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .cron import (
    CronSchedule,
    CronScheduler,
    CronWakeReceipt,
    CronWakeSpec,
    format_due_badge,
)
from .errors import (
    TEMPER_LIMITS,
    TemperScheduleError,
    TemperValidationError,
    freeze_json_value,
    sha256_digest,
    thaw_json_value,
    validate_non_negative_int,
    validate_positive_int,
    validate_semantic_id,
    validate_timestamp_ms,
)
from .machine import ActionSpec, GuardSpec

__all__ = [
    "CronSchedule",
    "CronScheduler",
    "CronWakeReceipt",
    "CronWakeSpec",
    "EventTriggerRouter",
    "EventTriggerSpec",
    "TriggerDecision",
    "TriggerEvent",
    "TriggerReceipt",
    "format_due_badge",
]


class TriggerDecision(StrEnum):
    """Explicit disposition for every routed event trigger evaluation."""

    FIRED = "fired"
    DEDUPLICATED = "deduplicated"
    FILTER_MISMATCH = "filter_mismatch"
    COOLDOWN_ACTIVE = "cooldown_active"
    CONCURRENCY_CAPPED = "concurrency_capped"
    RECURSION_LIMIT_REACHED = "recursion_limit_reached"
    PAUSED = "paused"


@dataclass(frozen=True, slots=True)
class EventTriggerSpec:
    """Typed event trigger rule with filters, cooldown, concurrency cap, recursion bound, and dedup."""

    trigger_id: str
    automation_id: str
    event_kind: str
    action: ActionSpec
    filters: tuple[GuardSpec, ...] = ()
    cooldown_ms: int = 0
    max_concurrent: int = 1
    max_recursion_depth: int = 3
    dedupe_fields: tuple[str, ...] = ()
    enabled: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "trigger_id", validate_semantic_id(self.trigger_id, "trigger_id"))
        object.__setattr__(
            self, "automation_id", validate_semantic_id(self.automation_id, "automation_id")
        )
        object.__setattr__(self, "event_kind", validate_semantic_id(self.event_kind, "event_kind"))
        if not isinstance(self.action, ActionSpec):
            raise TemperValidationError("invalid_action", "validation", "action must be ActionSpec.")
        clean_filters = tuple(self.filters)
        if any(not isinstance(f, GuardSpec) for f in clean_filters):
            raise TemperValidationError(
                "invalid_filters", "validation", "filters must contain only GuardSpec instances."
            )
        object.__setattr__(self, "filters", clean_filters)
        object.__setattr__(
            self, "cooldown_ms", validate_non_negative_int(self.cooldown_ms, "cooldown_ms")
        )
        object.__setattr__(
            self,
            "max_concurrent",
            validate_positive_int(
                self.max_concurrent,
                "max_concurrent",
                maximum=TEMPER_LIMITS.event_concurrency_cap_max,
            ),
        )
        object.__setattr__(
            self,
            "max_recursion_depth",
            validate_positive_int(
                self.max_recursion_depth,
                "max_recursion_depth",
                maximum=TEMPER_LIMITS.event_recursion_depth_max,
            ),
        )
        object.__setattr__(
            self,
            "dedupe_fields",
            tuple(validate_semantic_id(f, "dedupe_fields") for f in self.dedupe_fields),
        )
        if type(self.enabled) is not bool:
            raise TemperValidationError("invalid_enabled", "validation", "enabled must be a bool.")


@dataclass(frozen=True, slots=True)
class TriggerEvent:
    """Immutable domain event routed into EventTriggerRouter."""

    event_id: str
    event_kind: str
    seq: int
    timestamp_ms: int
    payload: Mapping[str, Any] = field(default_factory=dict)
    causation_chain: tuple[str, ...] = ()
    recursion_depth: int = 0
    dedupe_key: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_id", validate_semantic_id(self.event_id, "event_id"))
        object.__setattr__(self, "event_kind", validate_semantic_id(self.event_kind, "event_kind"))
        object.__setattr__(self, "seq", validate_non_negative_int(self.seq, "event.seq"))
        object.__setattr__(
            self, "timestamp_ms", validate_timestamp_ms(self.timestamp_ms, "event.timestamp_ms")
        )
        if not isinstance(self.payload, Mapping):
            raise TemperValidationError("invalid_payload", "validation", "payload must be a mapping.")
        object.__setattr__(
            self, "payload", freeze_json_value(self.payload, field_name="event.payload")
        )
        object.__setattr__(
            self,
            "causation_chain",
            tuple(validate_semantic_id(hop, "causation_chain") for hop in self.causation_chain),
        )
        object.__setattr__(
            self,
            "recursion_depth",
            validate_non_negative_int(self.recursion_depth, "recursion_depth"),
        )
        if self.dedupe_key is not None:
            object.__setattr__(
                self, "dedupe_key", validate_semantic_id(self.dedupe_key, "dedupe_key")
            )


@dataclass(frozen=True, slots=True)
class TriggerReceipt:
    """Durable receipt recording the exact decision for one (trigger, event) evaluation."""

    trigger_id: str
    automation_id: str
    event_id: str
    event_kind: str
    event_seq: int
    dedupe_key: str
    decision: TriggerDecision
    timestamp_ms: int
    reason: str
    active_run_id: str | None = None
    next_causation_chain: tuple[str, ...] = ()
    next_recursion_depth: int = 0


class EventTriggerRouter:
    """Replay-safe event trigger router enforcing filters, cooldown, concurrency, and recursion caps."""

    def __init__(self) -> None:
        self._triggers: dict[str, EventTriggerSpec] = {}
        self._paused: set[str] = set()
        self._committed_dedupe_keys: dict[str, set[str]] = {}
        self._last_fired_ms: dict[str, int] = {}
        self._in_flight: dict[str, set[str]] = {}
        self._history: list[TriggerReceipt] = []
        self._run_counter: int = 0

    def register(self, spec: EventTriggerSpec) -> None:
        if spec.trigger_id in self._triggers:
            raise TemperScheduleError(
                "duplicate_trigger",
                "trigger",
                f"Event trigger {spec.trigger_id!r} is already registered.",
            )
        self._triggers[spec.trigger_id] = spec
        self._committed_dedupe_keys.setdefault(spec.trigger_id, set())
        self._in_flight.setdefault(spec.trigger_id, set())
        if not spec.enabled:
            self._paused.add(spec.trigger_id)

    def unregister(self, trigger_id: str) -> bool:
        self._paused.discard(trigger_id)
        self._in_flight.pop(trigger_id, None)
        return self._triggers.pop(trigger_id, None) is not None

    def pause(self, trigger_id: str) -> None:
        if trigger_id not in self._triggers:
            raise TemperScheduleError(
                "trigger_not_found", "trigger", f"Unknown trigger {trigger_id!r}."
            )
        self._paused.add(trigger_id)

    def resume(self, trigger_id: str) -> None:
        if trigger_id not in self._triggers:
            raise TemperScheduleError(
                "trigger_not_found", "trigger", f"Unknown trigger {trigger_id!r}."
            )
        self._paused.discard(trigger_id)

    def complete_run(self, trigger_id: str, run_id: str) -> bool:
        """Release a concurrency slot when the triggered wake/job finishes."""
        slots = self._in_flight.get(trigger_id)
        if slots is None or run_id not in slots:
            return False
        slots.remove(run_id)
        return True

    def in_flight_count(self, trigger_id: str) -> int:
        return len(self._in_flight.get(trigger_id, ()))

    def triggers_for_automation(self, automation_id: str) -> tuple[EventTriggerSpec, ...]:
        return tuple(t for t in self._triggers.values() if t.automation_id == automation_id)

    @property
    def history(self) -> tuple[TriggerReceipt, ...]:
        return tuple(self._history)

    def _compute_dedupe_key(self, spec: EventTriggerSpec, event: TriggerEvent) -> str:
        if event.dedupe_key is not None:
            return f"{spec.trigger_id}:{event.dedupe_key}"
        if spec.dedupe_fields:
            projected = {k: thaw_json_value(event.payload.get(k)) for k in spec.dedupe_fields}
            digest = sha256_digest({"kind": event.event_kind, "fields": projected})[:24]
            return f"{spec.trigger_id}:fields:{digest}"
        return f"{spec.trigger_id}:{event.event_id}:{event.seq}"

    def _record(
        self,
        *,
        spec: EventTriggerSpec,
        event: TriggerEvent,
        dedupe_key: str,
        decision: TriggerDecision,
        reason: str,
        active_run_id: str | None = None,
        next_causation_chain: tuple[str, ...] = (),
        next_recursion_depth: int = 0,
    ) -> TriggerReceipt:
        receipt = TriggerReceipt(
            trigger_id=spec.trigger_id,
            automation_id=spec.automation_id,
            event_id=event.event_id,
            event_kind=event.event_kind,
            event_seq=event.seq,
            dedupe_key=dedupe_key,
            decision=decision,
            timestamp_ms=event.timestamp_ms,
            reason=reason,
            active_run_id=active_run_id,
            next_causation_chain=next_causation_chain,
            next_recursion_depth=next_recursion_depth,
        )
        self._history.append(receipt)
        if len(self._history) > TEMPER_LIMITS.history_entries_max:
            del self._history[: len(self._history) - TEMPER_LIMITS.history_entries_max]
        return receipt

    def route(self, event: TriggerEvent) -> tuple[TriggerReceipt, ...]:
        """Route one domain event across all matching triggers without replay double-fires."""
        if not isinstance(event, TriggerEvent):
            raise TemperValidationError("invalid_event", "trigger", "Expected a TriggerEvent.")
        receipts: list[TriggerReceipt] = []
        for trigger_id in sorted(self._triggers):
            spec = self._triggers[trigger_id]
            if spec.event_kind != event.event_kind:
                continue
            dedupe_key = self._compute_dedupe_key(spec, event)
            seen = self._committed_dedupe_keys.setdefault(trigger_id, set())

            if trigger_id in self._paused:
                receipts.append(
                    self._record(
                        spec=spec,
                        event=event,
                        dedupe_key=dedupe_key,
                        decision=TriggerDecision.PAUSED,
                        reason="trigger_paused",
                    )
                )
                continue

            if dedupe_key in seen:
                receipts.append(
                    self._record(
                        spec=spec,
                        event=event,
                        dedupe_key=dedupe_key,
                        decision=TriggerDecision.DEDUPLICATED,
                        reason="replay_deduplicated",
                    )
                )
                continue

            if not all(guard.evaluate(event.payload) for guard in spec.filters):
                receipts.append(
                    self._record(
                        spec=spec,
                        event=event,
                        dedupe_key=dedupe_key,
                        decision=TriggerDecision.FILTER_MISMATCH,
                        reason="filter_predicate_false",
                    )
                )
                continue

            if (
                event.recursion_depth >= spec.max_recursion_depth
                or spec.automation_id in event.causation_chain
                or trigger_id in event.causation_chain
            ):
                receipts.append(
                    self._record(
                        spec=spec,
                        event=event,
                        dedupe_key=dedupe_key,
                        decision=TriggerDecision.RECURSION_LIMIT_REACHED,
                        reason=f"recursion_bound:{event.recursion_depth}/{spec.max_recursion_depth}",
                    )
                )
                continue

            in_flight = self._in_flight.setdefault(trigger_id, set())
            if len(in_flight) >= spec.max_concurrent:
                receipts.append(
                    self._record(
                        spec=spec,
                        event=event,
                        dedupe_key=dedupe_key,
                        decision=TriggerDecision.CONCURRENCY_CAPPED,
                        reason=f"concurrency_cap:{len(in_flight)}/{spec.max_concurrent}",
                    )
                )
                continue

            last_ms = self._last_fired_ms.get(trigger_id)
            if (
                spec.cooldown_ms > 0
                and last_ms is not None
                and (event.timestamp_ms - last_ms) < spec.cooldown_ms
            ):
                remaining = spec.cooldown_ms - (event.timestamp_ms - last_ms)
                receipts.append(
                    self._record(
                        spec=spec,
                        event=event,
                        dedupe_key=dedupe_key,
                        decision=TriggerDecision.COOLDOWN_ACTIVE,
                        reason=f"cooldown_remaining_ms:{remaining}",
                    )
                )
                continue

            self._run_counter += 1
            run_id = f"trig-run-{trigger_id}-{self._run_counter}"
            seen.add(dedupe_key)
            self._last_fired_ms[trigger_id] = event.timestamp_ms
            in_flight.add(run_id)
            receipts.append(
                self._record(
                    spec=spec,
                    event=event,
                    dedupe_key=dedupe_key,
                    decision=TriggerDecision.FIRED,
                    reason=f"fired:{spec.action.kind.value}:{spec.action.target}",
                    active_run_id=run_id,
                    next_causation_chain=(*event.causation_chain, spec.automation_id),
                    next_recursion_depth=event.recursion_depth + 1,
                )
            )
        return tuple(receipts)

    def snapshot(self) -> dict[str, Any]:
        return {
            "paused": sorted(self._paused),
            "committed_dedupe_keys": {
                tid: sorted(keys) for tid, keys in self._committed_dedupe_keys.items()
            },
            "last_fired_ms": dict(self._last_fired_ms),
            "in_flight": {tid: sorted(runs) for tid, runs in self._in_flight.items()},
            "run_counter": self._run_counter,
        }

    def restore_state(self, snapshot: Mapping[str, Any]) -> None:
        """Restore committed dedupe keys, cooldowns, and in-flight slots across restarts."""
        self._paused = {
            validate_semantic_id(tid, "paused")
            for tid in snapshot.get("paused", ())
            if tid in self._triggers
        }
        for tid, keys in snapshot.get("committed_dedupe_keys", {}).items():
            self._committed_dedupe_keys[tid] = {
                validate_semantic_id(k, "dedupe_key") for k in keys
            }
        self._last_fired_ms = {
            validate_semantic_id(tid, "last_fired_ms"): validate_timestamp_ms(ms, "last_fired_ms")
            for tid, ms in snapshot.get("last_fired_ms", {}).items()
        }
        self._in_flight = {tid: set(runs) for tid, runs in snapshot.get("in_flight", {}).items()}
        self._run_counter = validate_non_negative_int(
            snapshot.get("run_counter", 0), "run_counter"
        )
