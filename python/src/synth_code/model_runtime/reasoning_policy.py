"""Cache-preserving reasoning effort controller (SUB-631)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .reasoning_types import (
    CacheDiagnostics,
    CacheMissReason,
    CompactionIncompatibleError,
    CompactionMode,
    CompactionOutcome,
    CompactionPlan,
    ConfigurationUpdateItem,
    EffortChangeDecision,
    EffortChangeDisposition,
    PendingEffortIntent,
    ReasoningBinding,
    ReasoningEffort,
    ReasoningPolicyError,
    RebindResult,
    RequestEffortPlan,
    RouteReasoningCapabilities,
    TelemetryAvailability,
    UnsupportedEffortError,
    UpdateSupport,
    format_effort_label,
    parse_effort,
)

__all__ = [
    "CacheDiagnostics",
    "CacheMissReason",
    "CompactionIncompatibleError",
    "CompactionMode",
    "CompactionOutcome",
    "CompactionPlan",
    "ConfigurationUpdateItem",
    "EffortChangeDecision",
    "EffortChangeDisposition",
    "PendingEffortIntent",
    "ReasoningBinding",
    "ReasoningEffort",
    "ReasoningEffortController",
    "ReasoningPolicyError",
    "RebindResult",
    "RequestEffortPlan",
    "RouteReasoningCapabilities",
    "TelemetryAvailability",
    "UnsupportedEffortError",
    "UpdateSupport",
    "format_effort_label",
    "parse_effort",
]


class ReasoningEffortController:
    """State machine enforcing cache-preserving reasoning effort changes."""

    def __init__(
        self,
        capabilities: RouteReasoningCapabilities,
        *,
        initial_effort: ReasoningEffort | str | None = None,
        has_history: bool = False,
    ) -> None:
        self._capabilities = capabilities
        chosen = (
            parse_effort(initial_effort)
            if initial_effort is not None
            else capabilities.default_effort
        )
        if chosen is None:
            raise ReasoningPolicyError(
                "missing_initial_effort",
                f"No initial or default effort available for {capabilities.binding.model_id!r}",
            )
        if chosen not in capabilities.supported_efforts:
            raise UnsupportedEffortError(
                str(chosen),
                capabilities.supported_efforts,
                model_id=capabilities.binding.model_id,
            )
        self._initial_top_level_effort: ReasoningEffort = chosen
        self._effective_effort: ReasoningEffort = chosen
        self._pending_intent: PendingEffortIntent | None = None
        self._has_history: bool = has_history
        self._in_flight_request_id: str | None = None
        self._in_flight_update: ConfigurationUpdateItem | None = None
        self._queued_update: ConfigurationUpdateItem | None = None
        self._history_contains_config_updates: bool = False
        self._config_update_history: list[ConfigurationUpdateItem] = []
        self._seq: int = 0

    @property
    def capabilities(self) -> RouteReasoningCapabilities:
        return self._capabilities

    @property
    def binding(self) -> ReasoningBinding:
        return self._capabilities.binding

    @property
    def initial_top_level_effort(self) -> ReasoningEffort:
        return self._initial_top_level_effort

    @property
    def effective_effort(self) -> ReasoningEffort:
        return self._effective_effort

    @property
    def pending_intent(self) -> PendingEffortIntent | None:
        return self._pending_intent

    @property
    def has_history(self) -> bool:
        return self._has_history

    @property
    def in_flight_request_id(self) -> str | None:
        return self._in_flight_request_id

    @property
    def history_contains_config_updates(self) -> bool:
        return self._history_contains_config_updates

    @property
    def queued_update(self) -> ConfigurationUpdateItem | None:
        return self._queued_update

    @property
    def config_update_history(self) -> tuple[ConfigurationUpdateItem, ...]:
        return tuple(self._config_update_history)

    def display_state(self) -> str:
        """Render canonical effort display state (e.g. ``'Low · High after compaction'``)."""
        current = format_effort_label(self._effective_effort)
        if self._pending_intent is not None:
            pending = format_effort_label(self._pending_intent.target_effort)
            return f"{current} · {pending} after compaction"
        return current

    def request_effort_change(self, target: ReasoningEffort | str) -> EffortChangeDecision:
        """Request an effort change, enforcing all six cache-preservation rules."""
        parsed = self._validate_supported(target)

        # Case 1: Empty history with no in-flight request -> apply immediately on first request.
        if not self._has_history and self._in_flight_request_id is None:
            self._initial_top_level_effort = parsed
            self._effective_effort = parsed
            self._pending_intent = None
            self._queued_update = None
            return EffortChangeDecision(
                disposition=EffortChangeDisposition.APPLIED_IMMEDIATELY,
                effective_effort=self._effective_effort,
                pending_effort=None,
                display_state=self.display_state(),
                forces_compaction=False,
                in_flight_mutated=False,
            )

        # Case 2: Verified standard single-agent Responses route -> stage configuration_update
        # before the next user message without mutating initial top-level effort or in-flight request.
        if self._capabilities.is_cache_safe_update_route:
            if parsed == self._effective_effort and self._queued_update is None:
                return EffortChangeDecision(
                    disposition=EffortChangeDisposition.NO_OP,
                    effective_effort=self._effective_effort,
                    pending_effort=None,
                    display_state=self.display_state(),
                    forces_compaction=False,
                    in_flight_mutated=False,
                )
            if parsed == self._effective_effort and self._queued_update is not None:
                self._queued_update = None
                return EffortChangeDecision(
                    disposition=EffortChangeDisposition.CLEARED_PENDING,
                    effective_effort=self._effective_effort,
                    pending_effort=None,
                    display_state=self.display_state(),
                    forces_compaction=False,
                    in_flight_mutated=False,
                )
            self._seq += 1
            staged = ConfigurationUpdateItem(reasoning_effort=parsed, sequence=self._seq)
            self._queued_update = staged
            self._pending_intent = None
            return EffortChangeDecision(
                disposition=EffortChangeDisposition.STAGED_CONFIGURATION_UPDATE,
                effective_effort=self._effective_effort,
                pending_effort=None,
                display_state=self.display_state(),
                forces_compaction=False,
                staged_update=staged,
                in_flight_mutated=False,
            )

        # Case 3: Unsupported or unknown update support -> defer until next successful compaction.
        if parsed == self._effective_effort:
            disposition = (
                EffortChangeDisposition.CLEARED_PENDING
                if self._pending_intent is not None
                else EffortChangeDisposition.NO_OP
            )
            self._pending_intent = None
            return EffortChangeDecision(
                disposition=disposition,
                effective_effort=self._effective_effort,
                pending_effort=None,
                display_state=self.display_state(),
                forces_compaction=False,
                in_flight_mutated=False,
            )

        self._seq += 1
        self._pending_intent = PendingEffortIntent(
            target_effort=parsed,
            binding=self._capabilities.binding,
            requested_at_seq=self._seq,
        )
        return EffortChangeDecision(
            disposition=EffortChangeDisposition.DEFERRED_UNTIL_COMPACTION,
            effective_effort=self._effective_effort,
            pending_effort=parsed,
            display_state=self.display_state(),
            forces_compaction=False,
            in_flight_mutated=False,
        )

    def build_next_request_plan(
        self,
        user_message: Mapping[str, Any],
        *,
        request_id: str,
        existing_items: Sequence[Mapping[str, Any]] = (),
    ) -> RequestEffortPlan:
        """Build the wire request without mutating prior items or initial top-level effort."""
        if not request_id.strip():
            raise ReasoningPolicyError("invalid_request_id", "request_id must be non-empty")
        if self._in_flight_request_id is not None:
            raise ReasoningPolicyError(
                "request_already_in_flight",
                f"Cannot start request {request_id!r} while {self._in_flight_request_id!r} is active",
            )
        items = [dict(item) for item in existing_items]
        appended: ConfigurationUpdateItem | None = None
        if self._queued_update is not None:
            appended = self._queued_update
            self._queued_update = None
            items.append(appended.to_wire())
        items.append(dict(user_message))
        self._in_flight_request_id = request_id
        self._in_flight_update = appended
        self._has_history = True
        return RequestEffortPlan(
            request_id=request_id,
            top_level_effort=self._initial_top_level_effort,
            items=tuple(items),
            appended_update=appended,
        )

    def record_response_accepted(
        self,
        request_id: str,
        *,
        echoed_effort: ReasoningEffort | str | None = None,
    ) -> ReasoningEffort:
        """Commit an accepted in-band update; display accepted effort even if response echoes old."""
        if self._in_flight_request_id != request_id:
            raise ReasoningPolicyError(
                "stale_request_ack",
                f"Response ack for {request_id!r} does not match in-flight {self._in_flight_request_id!r}",
            )
        if echoed_effort is not None:
            parse_effort(echoed_effort)
        if self._in_flight_update is not None:
            self._effective_effort = self._in_flight_update.reasoning_effort
            self._config_update_history.append(self._in_flight_update)
            self._history_contains_config_updates = True
        self._in_flight_request_id = None
        self._in_flight_update = None
        return self._effective_effort

    def record_response_failed(self, request_id: str) -> None:
        """Abort an in-flight request without committing an unaccepted configuration update."""
        if self._in_flight_request_id != request_id:
            raise ReasoningPolicyError(
                "stale_request_failure",
                f"Failure notice for {request_id!r} does not match in-flight {self._in_flight_request_id!r}",
            )
        if self._in_flight_update is not None and self._queued_update is None:
            self._queued_update = self._in_flight_update
        self._in_flight_request_id = None
        self._in_flight_update = None

    def plan_compaction(self, mode: CompactionMode) -> CompactionPlan:
        """Validate compaction compatibility and compute post-boundary restatement."""
        if self._history_contains_config_updates and mode in (
            CompactionMode.STANDALONE,
            CompactionMode.AUTO_TRUNCATION,
        ):
            raise CompactionIncompatibleError(mode)

        commit_effort = (
            self._pending_intent.target_effort if self._pending_intent is not None else None
        )
        requires_restate = False
        restated: ConfigurationUpdateItem | None = None
        if mode == CompactionMode.EXPLICIT_IN_BAND and self._history_contains_config_updates:
            target = commit_effort if commit_effort is not None else self._effective_effort
            if target != self._initial_top_level_effort:
                requires_restate = True
                restated = ConfigurationUpdateItem(
                    reasoning_effort=target,
                    sequence=self._seq + 1,
                    restated_after_compaction=True,
                )
        return CompactionPlan(
            mode=mode,
            requires_restate_after_boundary=requires_restate,
            restated_update=restated,
            commit_pending_effort=commit_effort,
        )

    def on_compaction_result(
        self,
        *,
        succeeded: bool,
        mode: CompactionMode,
        replacement_history: Sequence[Mapping[str, Any]] = (),
        failure_reason: str | None = None,
    ) -> CompactionOutcome:
        """Apply compaction outcome: failed keeps pending; success commits once."""
        plan = self.plan_compaction(mode)
        if not succeeded:
            return CompactionOutcome(
                succeeded=False,
                effective_effort=self._effective_effort,
                pending_effort=(
                    self._pending_intent.target_effort
                    if self._pending_intent is not None
                    else None
                ),
                committed_effort=None,
                restated_update=None,
                replacement_history=(),
                failure_reason=failure_reason or "compaction_failed",
            )

        committed: ReasoningEffort | None = None
        if self._pending_intent is not None:
            if self._pending_intent.binding != self._capabilities.binding:
                raise ReasoningPolicyError(
                    "pending_binding_mismatch",
                    "Cannot commit pending effort from a different scope binding",
                )
            committed = self._validate_supported(self._pending_intent.target_effort)
            self._effective_effort = committed
            self._pending_intent = None

        history_out = [dict(item) for item in replacement_history]
        restated_out: ConfigurationUpdateItem | None = None
        if mode == CompactionMode.EXPLICIT_IN_BAND and plan.requires_restate_after_boundary:
            self._seq += 1
            restated_out = ConfigurationUpdateItem(
                reasoning_effort=self._effective_effort,
                sequence=self._seq,
                restated_after_compaction=True,
            )
            history_out.append(restated_out.to_wire())
            self._config_update_history.append(restated_out)
            self._history_contains_config_updates = True
        else:
            # Fresh replacement history starts cleanly with the committed effort at top level.
            self._initial_top_level_effort = self._effective_effort
            self._history_contains_config_updates = False
            self._config_update_history.clear()

        self._has_history = bool(history_out)
        return CompactionOutcome(
            succeeded=True,
            effective_effort=self._effective_effort,
            pending_effort=None,
            committed_effort=committed,
            restated_update=restated_out,
            replacement_history=tuple(history_out),
        )

    def revalidate_pending_intent(
        self, refreshed_capabilities: RouteReasoningCapabilities
    ) -> bool:
        """Revalidate pending intent strictly in its original binding; never transfer across scopes."""
        if self._pending_intent is None:
            return True
        if refreshed_capabilities.binding != self._pending_intent.binding:
            self._pending_intent = None
            return False
        if self._pending_intent.target_effort not in refreshed_capabilities.supported_efforts:
            self._pending_intent = None
            return False
        self._capabilities = refreshed_capabilities
        return True

    def rebind(self, new_capabilities: RouteReasoningCapabilities) -> RebindResult:
        """Switch to a new binding without transferring pending intent across bindings."""
        changed = new_capabilities.binding != self._capabilities.binding
        dropped: PendingEffortIntent | None = None
        if changed:
            dropped = self._pending_intent
            self._pending_intent = None
            self._queued_update = None
        elif (
            self._pending_intent is not None
            and self._pending_intent.target_effort not in new_capabilities.supported_efforts
        ):
            dropped = self._pending_intent
            self._pending_intent = None

        self._capabilities = new_capabilities
        valid = self._effective_effort in new_capabilities.supported_efforts
        reason: str | None = None
        if dropped is not None:
            reason = (
                "pending_intent_not_transferred_across_binding"
                if changed
                else "pending_intent_no_longer_supported"
            )
        if not valid:
            reason = f"effective_effort_{self._effective_effort}_unsupported_in_new_binding"
        return RebindResult(
            binding_changed=changed,
            dropped_pending_intent=dropped,
            effective_effort=self._effective_effort if valid else None,
            effective_effort_valid=valid,
            reason=reason,
        )

    def snapshot(self) -> dict[str, Any]:
        """Serialize controller state for durable persistence across reconnect."""
        return {
            "binding": self._capabilities.binding.to_dict(),
            "initial_top_level_effort": str(self._initial_top_level_effort),
            "effective_effort": str(self._effective_effort),
            "pending_intent": (
                None if self._pending_intent is None else self._pending_intent.to_dict()
            ),
            "has_history": self._has_history,
            "history_contains_config_updates": self._history_contains_config_updates,
            "config_update_history": [item.to_wire() for item in self._config_update_history],
            "seq": self._seq,
        }

    @classmethod
    def restore(
        cls,
        payload: Mapping[str, Any],
        capabilities: RouteReasoningCapabilities,
    ) -> ReasoningEffortController:
        """Restore persisted controller state across reconnect, revalidating binding & support."""
        stored_binding = ReasoningBinding.from_dict(payload["binding"])
        initial_effort = parse_effort(str(payload["initial_top_level_effort"]))
        effective_effort = parse_effort(str(payload["effective_effort"]))

        seed_effort = (
            effective_effort
            if effective_effort in capabilities.supported_efforts
            else capabilities.default_effort
        )
        controller = cls(
            capabilities,
            initial_effort=seed_effort,
            has_history=bool(payload.get("has_history", False)),
        )
        if initial_effort in capabilities.supported_efforts:
            controller._initial_top_level_effort = initial_effort
        if effective_effort in capabilities.supported_efforts:
            controller._effective_effort = effective_effort
        controller._history_contains_config_updates = bool(
            payload.get("history_contains_config_updates", False)
        )
        controller._config_update_history = [
            ConfigurationUpdateItem.from_dict(item)
            for item in payload.get("config_update_history", ())
        ]
        controller._seq = int(payload.get("seq", 0))

        raw_pending = payload.get("pending_intent")
        if raw_pending is not None:
            intent = PendingEffortIntent.from_dict(raw_pending)
            # Never transfer pending intent across changed binding or unsupported level.
            if (
                stored_binding == capabilities.binding
                and intent.binding == capabilities.binding
                and intent.target_effort in capabilities.supported_efforts
            ):
                controller._pending_intent = intent
        return controller

    def _validate_supported(self, target: ReasoningEffort | str) -> ReasoningEffort:
        parsed = parse_effort(target)
        if parsed not in self._capabilities.supported_efforts:
            raise UnsupportedEffortError(
                str(parsed),
                self._capabilities.supported_efforts,
                model_id=self._capabilities.binding.model_id,
            )
        return parsed
