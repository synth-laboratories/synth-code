"""Provider transport protocol, scripted offline transport, usage normalization, and default catalogs."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from synth_code.model_runtime.code_mode import CancellationToken

from .contracts import (
    ModelCapability,
    ModelRequest,
    ModelStreamChunk,
    ToolCallRequest,
    UsageAttribution,
    UsageMeasurementState,
    require_non_empty,
)

__all__ = (
    "PROVIDER_CODEX",
    "PROVIDER_DEEPSEEK",
    "PROVIDER_LOCAL",
    "PROVIDER_SYNTH",
    "ProviderCredentials",
    "ProviderTransport",
    "ScriptedProviderTransport",
    "ScriptedTransportReply",
    "TransportFaultError",
    "TransportResult",
    "build_usage_attribution",
    "default_codex_models",
    "default_deepseek_models",
    "default_local_models",
    "default_synth_models",
)

PROVIDER_SYNTH = "synth"
PROVIDER_CODEX = "chatgpt-subscription"
PROVIDER_DEEPSEEK = "deepseek"
PROVIDER_LOCAL = "local"


class TransportFaultError(RuntimeError):
    """Typed upstream/local transport error raised by a ProviderTransport."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class ProviderCredentials:
    """Credential reference state (never stores raw secret values in receipts/catalogs)."""

    present: bool
    credential_ref: str

    def __post_init__(self) -> None:
        if type(self.present) is not bool:
            raise ValueError("present must be bool")
        object.__setattr__(
            self, "credential_ref", require_non_empty(self.credential_ref, "credential_ref")
        )


@dataclass(frozen=True, slots=True)
class TransportResult:
    """Raw transport result prior to adapter envelope and usage normalization."""

    output_text: str
    chunks: tuple[ModelStreamChunk, ...] = ()
    tool_calls: tuple[ToolCallRequest, ...] = ()
    usage_payload: Mapping[str, int | None] | None = None
    usage_unavailable_reason: str | None = None
    cancelled: bool = False
    cancel_reason: str | None = None


@runtime_checkable
class ProviderTransport(Protocol):
    @property
    def invocation_count(self) -> int: ...

    @property
    def cancel_count(self) -> int: ...

    def invoke(
        self,
        request: ModelRequest,
        capability: ModelCapability,
        *,
        cancellation: CancellationToken | None = None,
    ) -> TransportResult: ...


@dataclass(frozen=True, slots=True)
class ScriptedTransportReply:
    """Deterministic scripted reply for offline provider contract testing."""

    output_text: str = ""
    chunks: tuple[str, ...] = ()
    tool_calls: tuple[ToolCallRequest, ...] = ()
    usage_payload: Mapping[str, int | None] | None = field(default=None)
    usage_unavailable_reason: str | None = None
    fault: TransportFaultError | None = None
    cancel_after_chunks: int | None = None
    on_invoke: Callable[[ModelRequest, CancellationToken | None], None] | None = None


class ScriptedProviderTransport:
    """Offline deterministic transport with fault, streaming, and cancellation hooks."""

    def __init__(
        self,
        *,
        default_reply: ScriptedTransportReply | None = None,
        replies_by_model: Mapping[str, ScriptedTransportReply] | None = None,
        reply_queue: Sequence[ScriptedTransportReply] = (),
    ) -> None:
        self._default_reply = default_reply
        self._replies_by_model = dict(replies_by_model or {})
        self._queue: list[ScriptedTransportReply] = list(reply_queue)
        self._invocations: list[ModelRequest] = []
        self._cancel_count: int = 0

    @property
    def invocation_count(self) -> int:
        return len(self._invocations)

    @property
    def invocations(self) -> tuple[ModelRequest, ...]:
        return tuple(self._invocations)

    @property
    def cancel_count(self) -> int:
        return self._cancel_count

    def enqueue(self, reply: ScriptedTransportReply) -> None:
        self._queue.append(reply)

    def invoke(
        self,
        request: ModelRequest,
        capability: ModelCapability,
        *,
        cancellation: CancellationToken | None = None,
    ) -> TransportResult:
        self._invocations.append(request)
        if self._queue:
            reply = self._queue.pop(0)
        elif request.model_id in self._replies_by_model:
            reply = self._replies_by_model[request.model_id]
        elif self._default_reply is not None:
            reply = self._default_reply
        else:
            last_user = request.messages[-1].content if request.messages else ""
            reply = ScriptedTransportReply(
                output_text=f"[{capability.provider_id}:{capability.model_id}] {last_user}",
                chunks=(f"[{capability.provider_id}:{capability.model_id}] ", last_user),
                usage_payload={
                    "input_tokens": max(1, len(request.system_prompt) // 4 + len(last_user)),
                    "output_tokens": max(1, len(last_user) + 8),
                    "reasoning_tokens": 0 if request.effort is not None else None,
                    "cached_read_tokens": 0,
                    "cost_usd_micros": 0
                    if capability.billing_source in ("synth_free", "local_compute")
                    else 250,
                },
            )

        if reply.on_invoke is not None:
            reply.on_invoke(request, cancellation)

        if reply.fault is not None:
            raise reply.fault

        emitted: list[ModelStreamChunk] = []
        raw_chunks = reply.chunks if reply.chunks else ((reply.output_text,) if reply.output_text else ())
        for idx, text in enumerate(raw_chunks):
            if cancellation is not None and cancellation.is_cancelled:
                self._cancel_count += 1
                return TransportResult(
                    output_text="".join(chunk.delta_text for chunk in emitted),
                    chunks=tuple(emitted),
                    tool_calls=(),
                    usage_payload=None,
                    usage_unavailable_reason="cancelled_mid_stream",
                    cancelled=True,
                    cancel_reason=cancellation.reason or "cancelled",
                )
            emitted.append(ModelStreamChunk(index=idx, delta_text=text))
            if (
                reply.cancel_after_chunks is not None
                and idx + 1 >= reply.cancel_after_chunks
                and cancellation is not None
            ):
                cancellation.cancel("cancelled_mid_stream")
                self._cancel_count += 1
                return TransportResult(
                    output_text="".join(chunk.delta_text for chunk in emitted),
                    chunks=tuple(emitted),
                    tool_calls=(),
                    usage_payload=None,
                    usage_unavailable_reason="cancelled_mid_stream",
                    cancelled=True,
                    cancel_reason=cancellation.reason or "cancelled_mid_stream",
                )

        final_text = reply.output_text if reply.output_text else "".join(c.delta_text for c in emitted)
        return TransportResult(
            output_text=final_text,
            chunks=tuple(emitted) if request.stream else (),
            tool_calls=reply.tool_calls,
            usage_payload=reply.usage_payload,
            usage_unavailable_reason=reply.usage_unavailable_reason,
            cancelled=False,
        )


def build_usage_attribution(
    *,
    provider_id: str,
    model_id: str,
    billing_source: str,
    usage_payload: Mapping[str, int | None] | None,
    unavailable_reason: str | None = None,
) -> UsageAttribution:
    """Normalize provider usage telemetry without ever coalescing missing values to 0."""
    if usage_payload is None:
        return UsageAttribution(
            provider_id=provider_id,
            model_id=model_id,
            billing_source=billing_source,
            measurement_state=UsageMeasurementState.UNAVAILABLE,
            input_tokens=None,
            output_tokens=None,
            reasoning_tokens=None,
            cached_read_tokens=None,
            cost_usd_micros=None,
            unavailable_reason=unavailable_reason or "provider_usage_absent",
        )

    input_tok = usage_payload.get("input_tokens")
    output_tok = usage_payload.get("output_tokens")
    reasoning_tok = usage_payload.get("reasoning_tokens")
    cached_tok = usage_payload.get("cached_read_tokens")
    cost_micros = usage_payload.get("cost_usd_micros")

    core_fields = (input_tok, output_tok, cost_micros)
    present_core = sum(val is not None for val in core_fields)
    if present_core == 0 and reasoning_tok is None and cached_tok is None:
        return UsageAttribution(
            provider_id=provider_id,
            model_id=model_id,
            billing_source=billing_source,
            measurement_state=UsageMeasurementState.UNAVAILABLE,
            input_tokens=None,
            output_tokens=None,
            reasoning_tokens=None,
            cached_read_tokens=None,
            cost_usd_micros=None,
            unavailable_reason=unavailable_reason or "usage_fields_absent",
        )
    state = (
        UsageMeasurementState.MEASURED
        if present_core == len(core_fields)
        else UsageMeasurementState.PARTIAL
    )
    reason = None if state is UsageMeasurementState.MEASURED else (
        unavailable_reason or "partial_usage_telemetry"
    )
    return UsageAttribution(
        provider_id=provider_id,
        model_id=model_id,
        billing_source=billing_source,
        measurement_state=state,
        input_tokens=input_tok,
        output_tokens=output_tok,
        reasoning_tokens=reasoning_tok,
        cached_read_tokens=cached_tok,
        cost_usd_micros=cost_micros,
        unavailable_reason=reason,
    )


def default_synth_models() -> tuple[ModelCapability, ...]:
    return (
        ModelCapability(
            provider_id=PROVIDER_SYNTH,
            model_id="inkling-2-mini",
            display_name="Inkling 2 Mini",
            supported_efforts=frozenset(),
            default_effort=None,
            supported_tiers=frozenset({"standard"}),
            default_tier="standard",
            supports_streaming=True,
            supports_tools=True,
            eligible=True,
            billing_source="synth_free",
            requires_paid_or_restricted_auth=False,
        ),
        ModelCapability(
            provider_id=PROVIDER_SYNTH,
            model_id="ember-1.1",
            display_name="Ember 1.1",
            supported_efforts=frozenset({"low", "medium", "high"}),
            default_effort="medium",
            supported_tiers=frozenset({"standard", "fast"}),
            default_tier="standard",
            supports_streaming=True,
            supports_tools=True,
            eligible=True,
            billing_source="synth_credits",
            requires_paid_or_restricted_auth=True,
        ),
    )


def default_codex_models() -> tuple[ModelCapability, ...]:
    efforts = frozenset({"low", "medium", "high", "xhigh"})
    tiers = frozenset({"standard", "fast"})
    specs = (
        ("gpt-6.2-sol", "GPT-6.2 Sol"),
        ("gpt-6.3-astra", "GPT-6.3 Astra"),
        ("gpt-6.1-terra", "GPT-6.1 Terra"),
        ("gpt-6-luna", "GPT-6 Luna"),
        ("gpt-5.4", "GPT-5.4"),
        ("gpt-5.3-codex", "GPT-5.3 Codex"),
        ("gpt-5.2-codex", "GPT-5.2 Codex"),
        ("gpt-5-mini", "GPT-5 Mini"),
    )
    return tuple(
        ModelCapability(
            provider_id=PROVIDER_CODEX,
            model_id=model_id,
            display_name=display_name,
            supported_efforts=efforts,
            default_effort="medium",
            supported_tiers=tiers,
            default_tier="standard",
            supports_streaming=True,
            supports_tools=True,
            eligible=True,
            billing_source="chatgpt_subscription",
            requires_paid_or_restricted_auth=True,
        )
        for model_id, display_name in specs
    )


def default_deepseek_models() -> tuple[ModelCapability, ...]:
    return (
        ModelCapability(
            provider_id=PROVIDER_DEEPSEEK,
            model_id="deepseek-chat",
            display_name="DeepSeek Chat",
            supported_efforts=frozenset(),
            default_effort=None,
            supported_tiers=frozenset({"standard"}),
            default_tier="standard",
            supports_streaming=True,
            supports_tools=True,
            eligible=True,
            billing_source="deepseek_api",
            requires_paid_or_restricted_auth=True,
        ),
        ModelCapability(
            provider_id=PROVIDER_DEEPSEEK,
            model_id="deepseek-reasoner",
            display_name="DeepSeek Reasoner",
            supported_efforts=frozenset({"medium", "high"}),
            default_effort="medium",
            supported_tiers=frozenset({"standard"}),
            default_tier="standard",
            supports_streaming=True,
            supports_tools=False,
            eligible=True,
            billing_source="deepseek_api",
            requires_paid_or_restricted_auth=True,
        ),
    )


def default_local_models() -> tuple[ModelCapability, ...]:
    return (
        ModelCapability(
            provider_id=PROVIDER_LOCAL,
            model_id="local-qwen-2.5-coder",
            display_name="Local Qwen 2.5 Coder",
            supported_efforts=frozenset(),
            default_effort=None,
            supported_tiers=frozenset({"standard"}),
            default_tier="standard",
            supports_streaming=True,
            supports_tools=True,
            eligible=True,
            billing_source="local_compute",
            requires_paid_or_restricted_auth=False,
        ),
        ModelCapability(
            provider_id=PROVIDER_LOCAL,
            model_id="local-llama-3.3-70b",
            display_name="Local Llama 3.3 70B",
            supported_efforts=frozenset(),
            default_effort=None,
            supported_tiers=frozenset({"standard"}),
            default_tier="standard",
            supports_streaming=False,
            supports_tools=False,
            eligible=True,
            billing_source="local_compute",
            requires_paid_or_restricted_auth=False,
        ),
    )
