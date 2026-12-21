"""Shipped default implementations of the replaceable harness services (SUB-593)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType

from .boundary import SessionRecord, TrustedRuntimeBoundary
from .contracts import (
    HARNESS_SERVICE_VERSION,
    INTERFACE_AGENT_TURN_EXECUTOR,
    INTERFACE_CONTEXT_SELECTOR,
    INTERFACE_DERIVED_SESSION_STATE,
    INTERFACE_PROMPT_BUILDER,
    INTERFACE_TOOL_REGISTRY,
    ChatMessage,
    ContextItem,
    ContextSelection,
    ContextSelectorService,
    DerivedSessionSnapshot,
    DerivedSessionStateService,
    MessageRole,
    ModelCallStatus,
    ModelProviderService,
    ModelRequest,
    PromptBuilderService,
    PromptBuildResult,
    ServiceProvenance,
    SessionEventKind,
    SessionJournalEntry,
    ToolCallOutcome,
    ToolDefinition,
    ToolInvocationReceipt,
    ToolRegistryService,
    TurnReceipt,
    TurnRequest,
    compute_provenance_digest,
)

__all__ = (
    "DefaultAgentTurnExecutorService",
    "DefaultContextSelectorService",
    "DefaultDerivedSessionStateService",
    "DefaultPromptBuilderService",
    "DefaultToolRegistryService",
    "SessionRecord",
    "TrustedRuntimeBoundary",
    "default_shipped_tools",
)


def default_shipped_tools() -> tuple[ToolDefinition, ...]:
    """Built-in deterministic local tools shipped in the default harness profile."""
    return (
        ToolDefinition(
            name="echo",
            description="Return the provided text verbatim.",
            handler=lambda args: {"echo": str(args.get("text", ""))},
            mutating=False,
        ),
        ToolDefinition(
            name="workspace_summary",
            description="Summarize structured metadata items.",
            handler=lambda args: {
                "item_count": len(args.get("items", ())),
                "summary": ", ".join(str(item) for item in args.get("items", ())),
            },
            mutating=False,
        ),
    )


class DefaultPromptBuilderService:
    """Shipped PromptBuilderService composing system instructions, context, and history."""

    def __init__(
        self,
        *,
        service_id: str = "synth.harness.prompt_builder",
        package_id: str = "synth.builtin.harness",
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
        system_prefix: str = "Synth Harness Default Prompt",
    ) -> None:
        self._system_prefix = system_prefix
        self._provenance = ServiceProvenance(
            service_id=service_id,
            interface_name=INTERFACE_PROMPT_BUILDER,
            package_id=package_id,
            version=version,
            digest=compute_provenance_digest(
                service_id=service_id,
                interface_name=INTERFACE_PROMPT_BUILDER,
                package_id=package_id,
                version=version,
                contract_metadata={"system_prefix": system_prefix},
            ),
            profile_name=profile_name,
        )

    @property
    def provenance(self) -> ServiceProvenance:
        return self._provenance

    def build_prompt(
        self,
        *,
        role: str,
        user_input: str,
        history: Sequence[ChatMessage],
        context: ContextSelection,
        tools: Sequence[ToolDefinition],
    ) -> PromptBuildResult:
        tool_names = ", ".join(sorted(tool.name for tool in tools)) or "none"
        context_block = "\n".join(
            f"[{item.source}:{item.item_id}] {item.content}" for item in context.selected_items
        )
        system_lines = [f"{self._system_prefix} | role={role} | tools={tool_names}"]
        if context_block:
            system_lines.append(f"Context:\n{context_block}")
        messages = (*history, ChatMessage(role=MessageRole.USER, content=user_input))
        return PromptBuildResult(
            system_prompt="\n".join(system_lines),
            messages=messages,
            provenance=self._provenance,
        )


class DefaultContextSelectorService:
    """Shipped ContextSelectorService selecting highest-priority items within max_items."""

    def __init__(
        self,
        *,
        service_id: str = "synth.harness.context_selector",
        package_id: str = "synth.builtin.harness",
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        self._provenance = ServiceProvenance(
            service_id=service_id,
            interface_name=INTERFACE_CONTEXT_SELECTOR,
            package_id=package_id,
            version=version,
            digest=compute_provenance_digest(
                service_id=service_id,
                interface_name=INTERFACE_CONTEXT_SELECTOR,
                package_id=package_id,
                version=version,
            ),
            profile_name=profile_name,
        )

    @property
    def provenance(self) -> ServiceProvenance:
        return self._provenance

    def select_context(
        self,
        *,
        session_id: str,
        role: str,
        user_input: str,
        candidates: Sequence[ContextItem],
        max_items: int,
    ) -> ContextSelection:
        ordered = sorted(candidates, key=lambda item: (-item.priority, item.item_id))
        limit = max(0, max_items)
        selected = tuple(ordered[:limit])
        dropped = tuple(item.item_id for item in ordered[limit:])
        return ContextSelection(
            selected_items=selected,
            dropped_item_ids=dropped,
            provenance=self._provenance,
        )


class DefaultToolRegistryService:
    """Shipped ToolRegistryService holding declarative tool contracts."""

    def __init__(
        self,
        tools: Sequence[ToolDefinition] | None = None,
        *,
        service_id: str = "synth.harness.tool_registry",
        package_id: str = "synth.builtin.harness",
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        resolved = default_shipped_tools() if tools is None else tuple(tools)
        self._tools: dict[str, ToolDefinition] = {tool.name: tool for tool in resolved}
        self._provenance = ServiceProvenance(
            service_id=service_id,
            interface_name=INTERFACE_TOOL_REGISTRY,
            package_id=package_id,
            version=version,
            digest=compute_provenance_digest(
                service_id=service_id,
                interface_name=INTERFACE_TOOL_REGISTRY,
                package_id=package_id,
                version=version,
                contract_metadata={
                    "tools": [
                        f"{t.name}@{t.package_id}:{t.version}"
                        for t in sorted(self._tools.values(), key=lambda x: x.name)
                    ]
                },
            ),
            profile_name=profile_name,
        )

    @property
    def provenance(self) -> ServiceProvenance:
        return self._provenance

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        return tuple(self._tools[name] for name in sorted(self._tools))

    def get_tool(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def with_replaced_tool(
        self,
        replacement: ToolDefinition,
        *,
        service_id: str,
        package_id: str,
        version: str,
        profile_name: str,
    ) -> DefaultToolRegistryService:
        """Create a replacement ToolRegistryService with one tool swapped and new provenance."""
        updated = dict(self._tools)
        updated[replacement.name] = replacement
        return DefaultToolRegistryService(
            tools=tuple(updated.values()),
            service_id=service_id,
            package_id=package_id,
            version=version,
            profile_name=profile_name,
        )


class DefaultDerivedSessionStateService:
    """Shipped DerivedSessionStateService reducing runtime journal entries into a read view."""

    def __init__(
        self,
        *,
        service_id: str = "synth.harness.derived_session_state",
        package_id: str = "synth.builtin.harness",
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        self._provenance = ServiceProvenance(
            service_id=service_id,
            interface_name=INTERFACE_DERIVED_SESSION_STATE,
            package_id=package_id,
            version=version,
            digest=compute_provenance_digest(
                service_id=service_id,
                interface_name=INTERFACE_DERIVED_SESSION_STATE,
                package_id=package_id,
                version=version,
            ),
            profile_name=profile_name,
        )

    @property
    def provenance(self) -> ServiceProvenance:
        return self._provenance

    def derive(
        self,
        *,
        session_id: str,
        journal_entries: Sequence[SessionJournalEntry],
        history: Sequence[ChatMessage],
    ) -> DerivedSessionSnapshot:
        cursor = 0
        turn_count = 0
        last_turn_id: str | None = None
        last_profile: str | None = None
        last_model: str | None = None
        last_provider: str | None = None
        tool_invocations = 0
        denied_actions = 0

        for entry in journal_entries:
            if entry.session_id != session_id:
                continue
            cursor = max(cursor, entry.sequence)
            last_profile = entry.profile_name
            if entry.kind is SessionEventKind.TURN_COMPLETED:
                turn_count += 1
                last_turn_id = entry.turn_id
            elif entry.kind is SessionEventKind.MODEL_DISPATCHED:
                if "model_id" in entry.payload:
                    last_model = str(entry.payload["model_id"])
                if "provider_id" in entry.payload:
                    last_provider = str(entry.payload["provider_id"])
            elif entry.kind is SessionEventKind.TOOL_INVOKED:
                tool_invocations += 1
            elif entry.kind in (SessionEventKind.TOOL_DENIED, SessionEventKind.MODEL_REFUSED):
                denied_actions += 1

        return DerivedSessionSnapshot(
            session_id=session_id,
            journal_cursor=cursor,
            turn_count=turn_count,
            last_turn_id=last_turn_id,
            last_profile_name=last_profile,
            last_model_id=last_model,
            last_provider_id=last_provider,
            tool_invocations=tool_invocations,
            denied_actions=denied_actions,
            messages=tuple(history),
            provenance=self._provenance,
        )


class DefaultAgentTurnExecutorService:
    """Shipped AgentTurnExecutorService composed purely from resolved harness services."""

    def __init__(
        self,
        *,
        prompt_builder: PromptBuilderService,
        context_selector: ContextSelectorService,
        tool_registry: ToolRegistryService,
        model_provider: ModelProviderService,
        derived_session_state: DerivedSessionStateService,
        service_id: str = "synth.harness.agent_turn_executor",
        package_id: str = "synth.builtin.harness",
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        self._prompt_builder = prompt_builder
        self._context_selector = context_selector
        self._tool_registry = tool_registry
        self._model_provider = model_provider
        self._derived_session_state = derived_session_state
        self._provenance = ServiceProvenance(
            service_id=service_id,
            interface_name=INTERFACE_AGENT_TURN_EXECUTOR,
            package_id=package_id,
            version=version,
            digest=compute_provenance_digest(
                service_id=service_id,
                interface_name=INTERFACE_AGENT_TURN_EXECUTOR,
                package_id=package_id,
                version=version,
            ),
            profile_name=profile_name,
        )

    @property
    def provenance(self) -> ServiceProvenance:
        return self._provenance

    def execute_turn(
        self,
        request: TurnRequest,
        *,
        boundary: TrustedRuntimeBoundary,
        profile_name: str,
        active_provenance: Mapping[str, ServiceProvenance],
    ) -> TurnReceipt:
        provenance_tuple = tuple(active_provenance.values())
        if not boundary.has_session(request.session_id):
            boundary.create_session(
                request.session_id,
                role=request.role,
                profile_name=profile_name,
                provenance=provenance_tuple,
            )

        boundary.append_journal(
            session_id=request.session_id,
            turn_id=request.turn_id,
            kind=SessionEventKind.TURN_STARTED,
            profile_name=profile_name,
            payload={
                "role": request.role,
                "provider_id": request.provider_id,
                "model_id": request.model_id,
            },
            service_provenance=provenance_tuple,
        )

        history = boundary.session_history(request.session_id)
        context_selection = self._context_selector.select_context(
            session_id=request.session_id,
            role=request.role,
            user_input=request.user_input,
            candidates=request.context_items,
            max_items=request.max_context_items,
        )
        tools = self._tool_registry.list_tools() if request.enable_tools else ()
        prompt_result = self._prompt_builder.build_prompt(
            role=request.role,
            user_input=request.user_input,
            history=history,
            context=context_selection,
            tools=tools,
        )

        model_request = ModelRequest(
            request_id=f"req-{request.turn_id}",
            session_id=request.session_id,
            role=request.role,
            provider_id=request.provider_id,
            model_id=request.model_id,
            system_prompt=prompt_result.system_prompt,
            messages=prompt_result.messages,
            effort=request.effort,
            service_tier=request.service_tier,
            stream=request.stream,
            tools=tuple(tool.name for tool in tools),
            billing_source=request.billing_source,
            approval_policy=request.approval_policy,
            estimated_spend_usd_micros=request.estimated_spend_usd_micros,
            estimated_tokens=request.estimated_tokens,
        )

        model_receipt, model_response = boundary.execute_model_call(
            provider_service=self._model_provider,
            model_request=model_request,
            turn_id=request.turn_id,
            profile_name=profile_name,
            active_provenance=provenance_tuple,
            grant_id=request.grant_id,
            cancellation=request.cancellation,
        )

        tool_receipts: list[ToolInvocationReceipt] = []
        new_messages: list[ChatMessage] = []
        assistant_output = ""

        if model_response is not None and model_receipt.status is ModelCallStatus.COMPLETED:
            new_messages.append(ChatMessage(role=MessageRole.USER, content=request.user_input))
            assistant_output = model_response.output_text
            for tool_call in model_response.tool_calls:
                t_receipt = boundary.execute_tool_call(
                    tool_registry=self._tool_registry,
                    call=tool_call,
                    session_id=request.session_id,
                    role=request.role,
                    turn_id=request.turn_id,
                    profile_name=profile_name,
                    active_provenance=provenance_tuple,
                )
                tool_receipts.append(t_receipt)
                if t_receipt.outcome is ToolCallOutcome.COMPLETED:
                    new_messages.append(
                        ChatMessage(
                            role=MessageRole.TOOL,
                            content=str(t_receipt.output),
                            tool_call_id=tool_call.call_id,
                            tool_name=tool_call.tool_name,
                        )
                    )
            new_messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=assistant_output))
            boundary.record_turn_messages(request.session_id, request.turn_id, new_messages)
            boundary.append_journal(
                session_id=request.session_id,
                turn_id=request.turn_id,
                kind=SessionEventKind.TURN_COMPLETED,
                profile_name=profile_name,
                payload={"tool_count": len(tool_receipts)},
                service_provenance=provenance_tuple,
            )
        else:
            boundary.append_journal(
                session_id=request.session_id,
                turn_id=request.turn_id,
                kind=SessionEventKind.TURN_FAILED,
                profile_name=profile_name,
                payload={
                    "status": model_receipt.status.value,
                    "failure_reason": (
                        model_receipt.failure_reason.value if model_receipt.failure_reason else None
                    ),
                    "failure_detail": model_receipt.failure_detail,
                },
                service_provenance=provenance_tuple,
            )

        snapshot = self._derived_session_state.derive(
            session_id=request.session_id,
            journal_entries=boundary.journal_entries(session_id=request.session_id),
            history=boundary.session_history(request.session_id),
        )

        return TurnReceipt(
            turn_id=request.turn_id,
            session_id=request.session_id,
            profile_name=profile_name,
            status=model_receipt.status,
            assistant_output=assistant_output,
            prompt_result=prompt_result,
            context_selection=context_selection,
            model_receipt=model_receipt,
            tool_receipts=tuple(tool_receipts),
            session_snapshot=snapshot,
            service_provenance=MappingProxyType(dict(active_provenance)),
            journal_cursor=boundary.journal_cursor,
            failure_reason=model_receipt.failure_reason,
            failure_detail=model_receipt.failure_detail,
        )
