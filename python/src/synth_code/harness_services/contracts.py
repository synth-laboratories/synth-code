"""Typed contracts and service protocols for the replaceable Synth harness (SUB-593).

Separates the six replaceable harness services (prompt construction, context selection,
tool registration, agent turn execution, model providers, derived session state) from
trusted runtime enforcement (permissions, journal, budget).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from synth_code.model_runtime.code_mode import CancellationToken
from synth_code.plugin_runtime.permissions import DecisionReceipt

__all__ = (
    "HARNESS_SERVICE_VERSION",
    "INTERFACE_AGENT_TURN_EXECUTOR",
    "INTERFACE_CONTEXT_SELECTOR",
    "INTERFACE_DERIVED_SESSION_STATE",
    "INTERFACE_MODEL_PROVIDER",
    "INTERFACE_PROMPT_BUILDER",
    "INTERFACE_TOOL_REGISTRY",
    "ALL_HARNESS_INTERFACES",
    "AgentTurnExecutorService",
    "ChatMessage",
    "ContextItem",
    "ContextSelection",
    "ContextSelectorService",
    "DerivedSessionSnapshot",
    "DerivedSessionStateService",
    "HarnessBoundaryError",
    "HarnessError",
    "HarnessProfileError",
    "MessageRole",
    "ModelCallReceipt",
    "ModelCallStatus",
    "ModelCapability",
    "ModelProviderError",
    "ModelProviderService",
    "ModelRequest",
    "ModelResponse",
    "ModelStreamChunk",
    "PromptBuildResult",
    "PromptBuilderService",
    "ProviderFailureReason",
    "ProviderReplayRecord",
    "ServiceProvenance",
    "SessionEventKind",
    "SessionJournalEntry",
    "ToolCallOutcome",
    "ToolCallRequest",
    "ToolDefinition",
    "ToolInvocationReceipt",
    "ToolRegistryService",
    "TurnRequest",
    "TurnReceipt",
    "UsageAttribution",
    "UsageMeasurementState",
    "compute_provenance_digest",
    "require_non_empty",
)

HARNESS_SERVICE_VERSION = "1.0.0"

INTERFACE_PROMPT_BUILDER = "harness.prompt_builder"
INTERFACE_CONTEXT_SELECTOR = "harness.context_selector"
INTERFACE_TOOL_REGISTRY = "harness.tool_registry"
INTERFACE_AGENT_TURN_EXECUTOR = "harness.agent_turn_executor"
INTERFACE_MODEL_PROVIDER = "harness.model_provider"
INTERFACE_DERIVED_SESSION_STATE = "harness.derived_session_state"

ALL_HARNESS_INTERFACES: tuple[str, ...] = (
    INTERFACE_PROMPT_BUILDER,
    INTERFACE_CONTEXT_SELECTOR,
    INTERFACE_TOOL_REGISTRY,
    INTERFACE_MODEL_PROVIDER,
    INTERFACE_DERIVED_SESSION_STATE,
    INTERFACE_AGENT_TURN_EXECUTOR,
)


class HarnessError(RuntimeError):
    """Typed base error for replaceable harness composition and execution."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class HarnessProfileError(HarnessError):
    """Raised when a harness profile definition or swap violates contract invariants."""


class HarnessBoundaryError(HarnessError):
    """Raised when a replaceable service attempts to cross a trusted runtime boundary."""


class MessageRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ProviderFailureReason(StrEnum):
    """Exact typed refusal and failure reasons for model provider dispatch."""

    PROVIDER_DISABLED = "provider_disabled"
    CREDENTIALS_MISSING = "credentials_missing"
    PROVIDER_FAULT = "provider_fault"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    MODEL_NOT_FOUND = "model_not_found"
    MODEL_REVOKED = "model_revoked"
    CANCELLED = "cancelled"
    REPLAY_MISMATCH = "replay_mismatch"


class ModelCallStatus(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    REFUSED = "refused"


class UsageMeasurementState(StrEnum):
    """Explicit measurement status; missing measurements are never coerced to 0."""

    MEASURED = "measured"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class ToolCallOutcome(StrEnum):
    COMPLETED = "completed"
    DENIED = "denied"
    FAILED = "failed"
    UNKNOWN_TOOL = "unknown_tool"


class SessionEventKind(StrEnum):
    SESSION_CREATED = "session_created"
    PROFILE_APPLIED = "profile_applied"
    TURN_STARTED = "turn_started"
    MODEL_DISPATCHED = "model_dispatched"
    MODEL_REFUSED = "model_refused"
    TOOL_INVOKED = "tool_invoked"
    TOOL_DENIED = "tool_denied"
    TURN_COMPLETED = "turn_completed"
    TURN_FAILED = "turn_failed"


class ModelProviderError(HarnessError):
    """Fail-closed typed provider error; never silently reroutes or changes policy/billing."""

    def __init__(
        self,
        reason: ProviderFailureReason,
        *,
        provider_id: str,
        model_id: str,
        detail: str,
        capability: str | None = None,
        billing_source: str | None = None,
        approval_policy: str | None = None,
        charged_usd_micros: int = 0,
    ) -> None:
        self.reason = reason
        self.provider_id = provider_id
        self.model_id = model_id
        self.capability = capability
        self.billing_source = billing_source
        self.approval_policy = approval_policy
        self.charged_usd_micros = charged_usd_micros
        self.rerouted = False
        super().__init__(
            reason.value,
            f"provider={provider_id} model={model_id}: {detail}",
        )


def require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HarnessError("invalid_field", f"{field_name} must be a non-empty string")
    return value.strip()


def compute_provenance_digest(
    *,
    service_id: str,
    interface_name: str,
    package_id: str,
    version: str,
    contract_metadata: Mapping[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest over interface and package contract metadata."""
    payload = {
        "service_id": require_non_empty(service_id, "service_id"),
        "interface_name": require_non_empty(interface_name, "interface_name"),
        "package_id": require_non_empty(package_id, "package_id"),
        "version": require_non_empty(version, "version"),
        "contract_metadata": dict(sorted((contract_metadata or {}).items())),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@dataclass(frozen=True, slots=True)
class ServiceProvenance:
    """Immutable provenance record stamped onto receipts and journal entries."""

    service_id: str
    package_id: str
    version: str
    digest: str
    profile_name: str
    interface_name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "service_id", require_non_empty(self.service_id, "service_id"))
        object.__setattr__(self, "package_id", require_non_empty(self.package_id, "package_id"))
        object.__setattr__(self, "version", require_non_empty(self.version, "version"))
        object.__setattr__(self, "digest", require_non_empty(self.digest, "digest"))
        object.__setattr__(self, "profile_name", require_non_empty(self.profile_name, "profile_name"))

    def to_dict(self) -> dict[str, str]:
        return {
            "service_id": self.service_id,
            "interface_name": self.interface_name,
            "package_id": self.package_id,
            "version": self.version,
            "digest": self.digest,
            "profile_name": self.profile_name,
        }


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: MessageRole
    content: str
    tool_call_id: str | None = None
    tool_name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.role, MessageRole):
            raise HarnessError("invalid_message_role", f"role must be MessageRole, got {self.role!r}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role.value, "content": self.content}
        if self.tool_call_id is not None:
            out["tool_call_id"] = self.tool_call_id
        if self.tool_name is not None:
            out["tool_name"] = self.tool_name
        return out


@dataclass(frozen=True, slots=True)
class ContextItem:
    item_id: str
    source: str
    content: str
    priority: int = 0
    token_estimate: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", require_non_empty(self.item_id, "item_id"))
        object.__setattr__(self, "source", require_non_empty(self.source, "source"))
        if self.token_estimate is not None and (
            type(self.token_estimate) is not int or self.token_estimate < 0
        ):
            raise HarnessError("invalid_token_estimate", "token_estimate must be non-negative int or None")


@dataclass(frozen=True, slots=True)
class ContextSelection:
    selected_items: tuple[ContextItem, ...]
    dropped_item_ids: tuple[str, ...]
    provenance: ServiceProvenance


@dataclass(frozen=True, slots=True)
class PromptBuildResult:
    system_prompt: str
    messages: tuple[ChatMessage, ...]
    provenance: ServiceProvenance


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Declarative tool contract exposed by ToolRegistryService."""

    name: str
    description: str
    handler: Callable[[Mapping[str, Any]], Any]
    mutating: bool = False
    estimated_spend_usd_micros: int = 0
    package_id: str = "synth.builtin.tools"
    version: str = HARNESS_SERVICE_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", require_non_empty(self.name, "name"))
        object.__setattr__(self, "description", require_non_empty(self.description, "description"))
        if type(self.estimated_spend_usd_micros) is not int or self.estimated_spend_usd_micros < 0:
            raise HarnessError("invalid_spend", "estimated_spend_usd_micros must be non-negative int")


@dataclass(frozen=True, slots=True)
class ToolCallRequest:
    call_id: str
    tool_name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "call_id", require_non_empty(self.call_id, "call_id"))
        object.__setattr__(self, "tool_name", require_non_empty(self.tool_name, "tool_name"))


@dataclass(frozen=True, slots=True)
class ToolInvocationReceipt:
    call_id: str
    tool_name: str
    outcome: ToolCallOutcome
    output: Any
    error_detail: str | None
    decision_receipt: DecisionReceipt | None
    tool_provenance: ServiceProvenance


@dataclass(frozen=True, slots=True)
class UsageAttribution:
    """Provider usage attribution keeping missing measurements distinct from measured zero."""

    provider_id: str
    model_id: str
    billing_source: str
    measurement_state: UsageMeasurementState
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_read_tokens: int | None = None
    cost_usd_micros: int | None = None
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_id", require_non_empty(self.provider_id, "provider_id"))
        object.__setattr__(self, "model_id", require_non_empty(self.model_id, "model_id"))
        object.__setattr__(
            self, "billing_source", require_non_empty(self.billing_source, "billing_source")
        )
        if not isinstance(self.measurement_state, UsageMeasurementState):
            raise HarnessError("invalid_measurement_state", "measurement_state must be UsageMeasurementState")
        for attr in (
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "cached_read_tokens",
            "cost_usd_micros",
        ):
            val = getattr(self, attr)
            if val is not None and (type(val) is not int or val < 0):
                raise HarnessError("invalid_usage_value", f"{attr} must be non-negative int or None")
        if self.measurement_state is UsageMeasurementState.UNAVAILABLE and not self.unavailable_reason:
            raise HarnessError(
                "missing_unavailable_reason",
                "unavailable_reason is required when measurement_state is unavailable",
            )

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "billing_source": self.billing_source,
            "measurement_state": self.measurement_state.value,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cached_read_tokens": self.cached_read_tokens,
            "cost_usd_micros": self.cost_usd_micros,
            "unavailable_reason": self.unavailable_reason,
        }


@dataclass(frozen=True, slots=True)
class ModelCapability:
    """Discovered capability descriptor for one model exposed by a ModelProviderService."""

    provider_id: str
    model_id: str
    display_name: str
    supported_efforts: frozenset[str] = frozenset()
    default_effort: str | None = None
    supported_tiers: frozenset[str] = frozenset({"standard"})
    default_tier: str = "standard"
    supports_streaming: bool = True
    supports_tools: bool = True
    eligible: bool = True
    billing_source: str = "standard"
    requires_paid_or_restricted_auth: bool = False
    availability_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_id", require_non_empty(self.provider_id, "provider_id"))
        object.__setattr__(self, "model_id", require_non_empty(self.model_id, "model_id"))
        object.__setattr__(self, "display_name", require_non_empty(self.display_name, "display_name"))
        if self.default_effort is not None and self.default_effort not in self.supported_efforts:
            raise HarnessError(
                "invalid_capability",
                f"default_effort {self.default_effort!r} not in supported_efforts for {self.model_id!r}",
            )
        if self.default_tier not in self.supported_tiers:
            raise HarnessError(
                "invalid_capability",
                f"default_tier {self.default_tier!r} not in supported_tiers for {self.model_id!r}",
            )


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """Normalized model invocation request bound to explicit route, policy, and billing."""

    request_id: str
    session_id: str
    role: str
    provider_id: str
    model_id: str
    system_prompt: str
    messages: tuple[ChatMessage, ...]
    effort: str | None = None
    service_tier: str = "standard"
    stream: bool = False
    tools: tuple[str, ...] = ()
    billing_source: str | None = None
    approval_policy: str = "runtime_enforced"
    estimated_spend_usd_micros: int = 0
    estimated_tokens: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "request_id", require_non_empty(self.request_id, "request_id"))
        object.__setattr__(self, "session_id", require_non_empty(self.session_id, "session_id"))
        object.__setattr__(self, "role", require_non_empty(self.role, "role"))
        object.__setattr__(self, "provider_id", require_non_empty(self.provider_id, "provider_id"))
        object.__setattr__(self, "model_id", require_non_empty(self.model_id, "model_id"))
        object.__setattr__(self, "service_tier", require_non_empty(self.service_tier, "service_tier"))
        object.__setattr__(
            self, "approval_policy", require_non_empty(self.approval_policy, "approval_policy")
        )
        if type(self.stream) is not bool:
            raise HarnessError("invalid_request", "stream must be bool")

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "role": self.role,
            "system_prompt": self.system_prompt,
            "messages": [m.to_dict() for m in self.messages],
            "effort": self.effort,
            "service_tier": self.service_tier,
            "stream": self.stream,
            "tools": list(self.tools),
            "billing_source": self.billing_source,
            "approval_policy": self.approval_policy,
        }

    def replay_key(self) -> str:
        encoded = json.dumps(
            self.canonical_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@dataclass(frozen=True, slots=True)
class ModelStreamChunk:
    index: int
    delta_text: str


@dataclass(frozen=True, slots=True)
class ProviderReplayRecord:
    """Deterministic replay artifact produced by every ModelProviderService invocation."""

    replay_key: str
    provider_id: str
    model_id: str
    billing_source: str
    approval_policy: str
    status: ModelCallStatus
    output_text: str
    chunks: tuple[ModelStreamChunk, ...]
    tool_calls: tuple[ToolCallRequest, ...]
    usage: UsageAttribution
    provenance: ServiceProvenance
    failure_reason: ProviderFailureReason | None = None
    failure_detail: str | None = None


@dataclass(frozen=True, slots=True)
class ModelResponse:
    """Result of one ModelProviderService invocation (live or deterministic replay)."""

    request_id: str
    provider_id: str
    model_id: str
    billing_source: str
    approval_policy: str
    status: ModelCallStatus
    output_text: str
    chunks: tuple[ModelStreamChunk, ...]
    tool_calls: tuple[ToolCallRequest, ...]
    usage: UsageAttribution
    provenance: ServiceProvenance
    replay_record: ProviderReplayRecord
    replayed: bool = False
    failure_reason: ProviderFailureReason | None = None
    failure_detail: str | None = None


@dataclass(frozen=True, slots=True)
class ModelCallReceipt:
    request_id: str
    provider_id: str
    model_id: str
    billing_source: str
    approval_policy: str
    status: ModelCallStatus
    usage: UsageAttribution | None
    decision_receipt: DecisionReceipt | None
    provider_provenance: ServiceProvenance
    replay_record: ProviderReplayRecord | None = None
    failure_reason: ProviderFailureReason | None = None
    failure_detail: str | None = None


@dataclass(frozen=True, slots=True)
class SessionJournalEntry:
    """Immutable runtime-owned journal entry; replaceable services only read it."""

    sequence: int
    session_id: str
    turn_id: str | None
    kind: SessionEventKind
    profile_name: str
    payload: Mapping[str, Any]
    service_provenance: tuple[ServiceProvenance, ...]


@dataclass(frozen=True, slots=True)
class DerivedSessionSnapshot:
    """Derived read-only state projected from the runtime journal."""

    session_id: str
    journal_cursor: int
    turn_count: int
    last_turn_id: str | None
    last_profile_name: str | None
    last_model_id: str | None
    last_provider_id: str | None
    tool_invocations: int
    denied_actions: int
    messages: tuple[ChatMessage, ...]
    provenance: ServiceProvenance


@dataclass(frozen=True, slots=True)
class TurnRequest:
    turn_id: str
    session_id: str
    role: str
    user_input: str
    provider_id: str
    model_id: str
    effort: str | None = None
    service_tier: str = "standard"
    stream: bool = False
    enable_tools: bool = True
    context_items: tuple[ContextItem, ...] = ()
    max_context_items: int = 8
    billing_source: str | None = None
    approval_policy: str = "runtime_enforced"
    estimated_spend_usd_micros: int = 0
    estimated_tokens: int = 0
    grant_id: str | None = None
    cancellation: CancellationToken | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "turn_id", require_non_empty(self.turn_id, "turn_id"))
        object.__setattr__(self, "session_id", require_non_empty(self.session_id, "session_id"))
        object.__setattr__(self, "role", require_non_empty(self.role, "role"))
        object.__setattr__(self, "provider_id", require_non_empty(self.provider_id, "provider_id"))
        object.__setattr__(self, "model_id", require_non_empty(self.model_id, "model_id"))


@dataclass(frozen=True, slots=True)
class TurnReceipt:
    """Complete auditable receipt for one agent turn with full service provenance."""

    turn_id: str
    session_id: str
    profile_name: str
    status: ModelCallStatus
    assistant_output: str
    prompt_result: PromptBuildResult
    context_selection: ContextSelection
    model_receipt: ModelCallReceipt
    tool_receipts: tuple[ToolInvocationReceipt, ...]
    session_snapshot: DerivedSessionSnapshot
    service_provenance: Mapping[str, ServiceProvenance]
    journal_cursor: int
    failure_reason: ProviderFailureReason | None = None
    failure_detail: str | None = None


@runtime_checkable
class PromptBuilderService(Protocol):
    @property
    def provenance(self) -> ServiceProvenance: ...

    def build_prompt(
        self,
        *,
        role: str,
        user_input: str,
        history: Sequence[ChatMessage],
        context: ContextSelection,
        tools: Sequence[ToolDefinition],
    ) -> PromptBuildResult: ...


@runtime_checkable
class ContextSelectorService(Protocol):
    @property
    def provenance(self) -> ServiceProvenance: ...

    def select_context(
        self,
        *,
        session_id: str,
        role: str,
        user_input: str,
        candidates: Sequence[ContextItem],
        max_items: int,
    ) -> ContextSelection: ...


@runtime_checkable
class ToolRegistryService(Protocol):
    @property
    def provenance(self) -> ServiceProvenance: ...

    def list_tools(self) -> tuple[ToolDefinition, ...]: ...

    def get_tool(self, name: str) -> ToolDefinition | None: ...


@runtime_checkable
class ModelProviderService(Protocol):
    @property
    def provenance(self) -> ServiceProvenance: ...

    def discover_models(self, *, provider_id: str | None = None) -> tuple[ModelCapability, ...]: ...

    def validate_request(self, request: ModelRequest) -> ModelCapability: ...

    def invoke(
        self,
        request: ModelRequest,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ModelResponse: ...

    def replay(
        self,
        record: ProviderReplayRecord,
        request: ModelRequest,
    ) -> ModelResponse: ...


@runtime_checkable
class DerivedSessionStateService(Protocol):
    @property
    def provenance(self) -> ServiceProvenance: ...

    def derive(
        self,
        *,
        session_id: str,
        journal_entries: Sequence[SessionJournalEntry],
        history: Sequence[ChatMessage],
    ) -> DerivedSessionSnapshot: ...


@runtime_checkable
class AgentTurnExecutorService(Protocol):
    @property
    def provenance(self) -> ServiceProvenance: ...

    def execute_turn(
        self,
        request: TurnRequest,
        *,
        boundary: Any,
        profile_name: str,
        active_provenance: Mapping[str, ServiceProvenance],
    ) -> TurnReceipt: ...
