"""Cache-preserving reasoning effort controller and prompt-cache diagnostics (SUB-631).

Implements all six effort-change acceptance cases from ``MODEL_CAPABILITY_MATRIX.md``:
1. Empty history applies a supported level immediately on the first request.
2. Verified standard single-agent Responses routes append ``configuration_update``
   before the next user message while keeping initial top-level effort and prior
   items unchanged, never mutating in-flight requests, and displaying the accepted
   level even if the provider response echoes the initial level.
3. Unsupported or unknown update routes defer until the next successful compaction,
   rendering ``"<Current> · <Pending> after compaction"`` (e.g.
   ``"Low · High after compaction"``), persisting intent across reconnect, letting
   the latest choice win, clearing on revert, and never forcing compaction.
4. Failed compaction keeps current effort effective and pending intent intact,
   committing once with replacement history after compaction succeeds.
5. Unsupported levels are rejected before dispatch with an explicit explanation;
   pending intent is revalidated strictly in its original ``(account, role, model, mode)``
   binding and never transferred across bindings.
6. Histories containing ``configuration_update`` items track that state so standalone
   compact and auto-truncation are rejected in favor of explicit in-band compaction
   that restates changed settings after the boundary.

Also provides a separate ``CacheDiagnostics`` model that keeps missing telemetry
distinct from measured zero.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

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
    "RebindResult",
    "ReasoningBinding",
    "ReasoningEffort",
    "ReasoningPolicyError",
    "RequestEffortPlan",
    "RouteReasoningCapabilities",
    "TelemetryAvailability",
    "UnsupportedEffortError",
    "UpdateSupport",
    "format_effort_label",
    "parse_effort",
]


class ReasoningEffort(StrEnum):
    """Canonical reasoning effort vocabulary across supported providers."""

    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


_EFFORT_LABELS: Mapping[ReasoningEffort, str] = {
    ReasoningEffort.NONE: "None",
    ReasoningEffort.MINIMAL: "Minimal",
    ReasoningEffort.LOW: "Low",
    ReasoningEffort.MEDIUM: "Medium",
    ReasoningEffort.HIGH: "High",
    ReasoningEffort.XHIGH: "XHigh",
    ReasoningEffort.MAX: "Max",
}


class UpdateSupport(StrEnum):
    """Whether a route has verified cache-safe in-band ``configuration_update`` support."""

    VERIFIED_CACHE_SAFE = "verified_cache_safe"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class EffortChangeDisposition(StrEnum):
    """How a requested effort change was resolved."""

    APPLIED_IMMEDIATELY = "applied_immediately"
    STAGED_CONFIGURATION_UPDATE = "staged_configuration_update"
    DEFERRED_UNTIL_COMPACTION = "deferred_until_compaction"
    CLEARED_PENDING = "cleared_pending"
    NO_OP = "no_op"


class CompactionMode(StrEnum):
    """Compaction mechanism requested for conversation history."""

    STANDALONE = "standalone"
    AUTO_TRUNCATION = "auto_truncation"
    EXPLICIT_IN_BAND = "explicit_in_band"


class TelemetryAvailability(StrEnum):
    """Explicit telemetry presence state (never coalesced to zero)."""

    MEASURED = "measured"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class CacheMissReason(StrEnum):
    """Classified prompt-cache miss reasons from provider diagnostics."""

    PREFIX_MISMATCH = "prefix_mismatch"
    TTL_EXPIRED = "ttl_expired"
    COLD_CACHE = "cold_cache"
    BELOW_MIN_TOKENS = "below_min_tokens"
    ROUTING_SHIFT = "routing_shift"
    CONFIGURATION_MISMATCH = "configuration_mismatch"
    UNKNOWN_PROVIDER_REASON = "unknown_provider_reason"


class ReasoningPolicyError(ValueError):
    """Typed base error for reasoning effort policy violations."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class UnsupportedEffortError(ReasoningPolicyError):
    """Raised before sending when an effort level is invalid or unsupported on the route."""

    def __init__(
        self,
        requested: str,
        supported: frozenset[ReasoningEffort],
        *,
        model_id: str,
        reason: str | None = None,
    ) -> None:
        allowed = ", ".join(sorted(str(item) for item in supported)) or "none"
        detail = reason or (
            f"Effort {requested!r} is not supported for {model_id!r} "
            f"(supported: {allowed})"
        )
        super().__init__("unsupported_reasoning_effort", detail)
        self.requested = requested
        self.supported = supported
        self.model_id = model_id


class CompactionIncompatibleError(ReasoningPolicyError):
    """Raised when standalone compact or auto-truncation is attempted on updated history."""

    def __init__(self, mode: CompactionMode) -> None:
        super().__init__(
            "compaction_incompatible_with_configuration_update",
            f"Compaction mode {mode!r} rejects histories containing configuration_update items; "
            "route to explicit_in_band compaction and restate changed settings after the boundary",
        )
        self.mode = mode
        self.required_mode = CompactionMode.EXPLICIT_IN_BAND


def parse_effort(value: ReasoningEffort | str) -> ReasoningEffort:
    """Strictly parse a reasoning effort level without implicit coercion."""
    if isinstance(value, ReasoningEffort):
        return value
    if not isinstance(value, str):
        raise ReasoningPolicyError(
            "invalid_reasoning_effort",
            f"Reasoning effort must be a string, got {type(value).__name__}",
        )
    try:
        return ReasoningEffort(value)
    except ValueError as exc:
        valid = ", ".join(str(item) for item in ReasoningEffort)
        raise ReasoningPolicyError(
            "invalid_reasoning_effort",
            f"Unrecognized reasoning effort {value!r} (valid: {valid})",
        ) from exc


def format_effort_label(effort: ReasoningEffort) -> str:
    """Format a reasoning effort for UI display."""
    return _EFFORT_LABELS[effort]


@dataclass(frozen=True, slots=True)
class ReasoningBinding:
    """Exact scope binding for a reasoning policy controller."""

    account_id: str
    role: str
    model_id: str
    mode: str = "standard"
    transport: str = "responses"

    def __post_init__(self) -> None:
        for field_name in ("account_id", "role", "model_id", "mode", "transport"):
            val = getattr(self, field_name)
            if not isinstance(val, str) or not val.strip():
                raise ReasoningPolicyError(
                    "invalid_binding", f"{field_name} must be a non-empty string"
                )

    def to_dict(self) -> dict[str, str]:
        return {
            "account_id": self.account_id,
            "role": self.role,
            "model_id": self.model_id,
            "mode": self.mode,
            "transport": self.transport,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ReasoningBinding:
        required = ("account_id", "role", "model_id", "mode", "transport")
        missing = [k for k in required if k not in payload]
        if missing:
            raise ReasoningPolicyError("invalid_binding_payload", f"Missing fields: {missing}")
        return cls(**{k: str(payload[k]) for k in required})


@dataclass(frozen=True, slots=True)
class RouteReasoningCapabilities:
    """Verified reasoning capabilities for one exact route binding."""

    binding: ReasoningBinding
    supported_efforts: frozenset[ReasoningEffort]
    default_effort: ReasoningEffort | None
    update_support: UpdateSupport = UpdateSupport.UNKNOWN
    single_agent_responses: bool = False

    def __post_init__(self) -> None:
        if self.default_effort is not None and self.default_effort not in self.supported_efforts:
            raise ReasoningPolicyError(
                "invalid_route_capabilities",
                f"default_effort {self.default_effort!r} is not in supported_efforts",
            )

    @property
    def is_cache_safe_update_route(self) -> bool:
        return (
            self.update_support == UpdateSupport.VERIFIED_CACHE_SAFE
            and self.single_agent_responses
            and self.binding.transport == "responses"
            and self.binding.mode == "standard"
        )


@dataclass(frozen=True, slots=True)
class ConfigurationUpdateItem:
    """In-band Responses ``configuration_update`` item emitted before a user message."""

    reasoning_effort: ReasoningEffort
    sequence: int
    restated_after_compaction: bool = False

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "type": "configuration_update",
            "reasoning": {"effort": str(self.reasoning_effort)},
            "sequence": self.sequence,
        }
        if self.restated_after_compaction:
            wire["restated_after_compaction"] = True
        return wire

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ConfigurationUpdateItem:
        reasoning = payload.get("reasoning")
        if not isinstance(reasoning, Mapping) or "effort" not in reasoning:
            raise ReasoningPolicyError("invalid_config_update", "Missing reasoning.effort")
        return cls(
            reasoning_effort=parse_effort(str(reasoning["effort"])),
            sequence=int(payload["sequence"]),
            restated_after_compaction=bool(payload.get("restated_after_compaction", False)),
        )


@dataclass(frozen=True, slots=True)
class PendingEffortIntent:
    """Deferred effort change waiting for the next successful compaction in its original binding."""

    target_effort: ReasoningEffort
    binding: ReasoningBinding
    requested_at_seq: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_effort": str(self.target_effort),
            "binding": self.binding.to_dict(),
            "requested_at_seq": self.requested_at_seq,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PendingEffortIntent:
        return cls(
            target_effort=parse_effort(str(payload["target_effort"])),
            binding=ReasoningBinding.from_dict(payload["binding"]),
            requested_at_seq=int(payload["requested_at_seq"]),
        )


@dataclass(frozen=True, slots=True)
class EffortChangeDecision:
    """Typed outcome returned when requesting an effort level change."""

    disposition: EffortChangeDisposition
    effective_effort: ReasoningEffort
    pending_effort: ReasoningEffort | None
    display_state: str
    forces_compaction: bool = False
    staged_update: ConfigurationUpdateItem | None = None
    in_flight_mutated: bool = False


@dataclass(frozen=True, slots=True)
class RequestEffortPlan:
    """Wire plan for the next model request preserving prefix cache eligibility."""

    request_id: str
    top_level_effort: ReasoningEffort
    items: tuple[dict[str, Any], ...]
    appended_update: ConfigurationUpdateItem | None


@dataclass(frozen=True, slots=True)
class CompactionPlan:
    """Validated compaction plan respecting ``configuration_update`` history rules."""

    mode: CompactionMode
    requires_restate_after_boundary: bool
    restated_update: ConfigurationUpdateItem | None
    commit_pending_effort: ReasoningEffort | None


@dataclass(frozen=True, slots=True)
class CompactionOutcome:
    """Result after a compaction attempt succeeds or fails."""

    succeeded: bool
    effective_effort: ReasoningEffort
    pending_effort: ReasoningEffort | None
    committed_effort: ReasoningEffort | None
    restated_update: ConfigurationUpdateItem | None
    replacement_history: tuple[dict[str, Any], ...]
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class RebindResult:
    """Outcome of moving the controller to a new ``(account, role, model, mode)`` binding."""

    binding_changed: bool
    dropped_pending_intent: PendingEffortIntent | None
    effective_effort: ReasoningEffort | None
    effective_effort_valid: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class CacheDiagnostics:
    """Prompt-cache diagnostics kept strictly separate from effort policy.

    Missing token measurements remain ``None`` and are never coerced to ``0``.
    """

    cached_read_tokens: int | None
    cache_write_tokens: int | None
    input_tokens: int | None
    miss_reason: CacheMissReason | None = None
    telemetry_status: TelemetryAvailability = TelemetryAvailability.UNAVAILABLE
    telemetry_unavailable_reason: str | None = None
    prefix_verified: bool | None = None
    journal_verified: bool | None = None

    def __post_init__(self) -> None:
        for name in ("cached_read_tokens", "cache_write_tokens", "input_tokens"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ReasoningPolicyError(
                    "invalid_cache_diagnostic",
                    f"{name} must be a non-negative integer or None, got {value!r}",
                )

    @classmethod
    def from_usage(
        cls,
        usage: Mapping[str, Any] | None,
        *,
        miss_reason: CacheMissReason | str | None = None,
        unavailable_reason: str | None = None,
        prefix_verified: bool | None = None,
        journal_verified: bool | None = None,
    ) -> CacheDiagnostics:
        parsed_miss: CacheMissReason | None = None
        if miss_reason is not None:
            parsed_miss = (
                miss_reason
                if isinstance(miss_reason, CacheMissReason)
                else CacheMissReason(str(miss_reason))
            )
        if usage is None:
            return cls(
                cached_read_tokens=None,
                cache_write_tokens=None,
                input_tokens=None,
                miss_reason=parsed_miss,
                telemetry_status=TelemetryAvailability.UNAVAILABLE,
                telemetry_unavailable_reason=unavailable_reason or "provider_usage_absent",
                prefix_verified=prefix_verified,
                journal_verified=journal_verified,
            )
        read_tok = usage.get("cached_read_tokens")
        write_tok = usage.get("cache_write_tokens")
        input_tok = usage.get("input_tokens")
        present = sum(v is not None for v in (read_tok, write_tok, input_tok))
        if present == 0:
            status = TelemetryAvailability.UNAVAILABLE
            reason = unavailable_reason or "cache_fields_absent"
        elif present == 3:
            status = TelemetryAvailability.MEASURED
            reason = None
        else:
            status = TelemetryAvailability.PARTIAL
            reason = unavailable_reason or "partial_cache_telemetry"
        return cls(
            cached_read_tokens=read_tok,
            cache_write_tokens=write_tok,
            input_tokens=input_tok,
            miss_reason=parsed_miss,
            telemetry_status=status,
            telemetry_unavailable_reason=reason,
            prefix_verified=prefix_verified,
            journal_verified=journal_verified,
        )

    def cache_hit_ratio(self) -> float | None:
        """Return measured cached-read fraction, or ``None`` when measurements are unavailable."""
        if self.cached_read_tokens is None or self.input_tokens is None or self.input_tokens == 0:
            return None
        return self.cached_read_tokens / self.input_tokens
