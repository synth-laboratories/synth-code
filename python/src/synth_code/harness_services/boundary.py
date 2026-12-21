"""Trusted runtime enforcement boundary for the replaceable Synth harness (SUB-593).

Owns `PermissionEnforcer` (SUB-591), the immutable append-only session journal,
budget enforcement, and runtime session records. Replaceable harness services
interact with this boundary through typed dispatch requests and never bypass grants
or mutate journal history directly.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from synth_code.model_runtime.code_mode import CancellationToken
from synth_code.plugin_runtime.permissions import (
    BudgetLimit,
    DecisionCode,
    DispatchChannel,
    DispatchRequest,
    GrantBinding,
    NetworkPolicy,
    PermissionEnforcer,
    PermissionScope,
    RuntimeGrant,
    build_consent_preview,
)

from .contracts import (
    HARNESS_SERVICE_VERSION,
    ChatMessage,
    HarnessBoundaryError,
    ModelCallReceipt,
    ModelCallStatus,
    ModelProviderError,
    ModelProviderService,
    ModelRequest,
    ProviderFailureReason,
    ServiceProvenance,
    SessionEventKind,
    SessionJournalEntry,
    ToolCallOutcome,
    ToolCallRequest,
    ToolInvocationReceipt,
    ToolRegistryService,
    require_non_empty,
)

__all__ = (
    "SessionRecord",
    "TrustedRuntimeBoundary",
)


@dataclass(slots=True)
class SessionRecord:
    """Runtime-owned session state preserved across profile swaps and default restoration."""

    session_id: str
    role: str
    project_root: str
    history: list[ChatMessage] = field(default_factory=list)
    turn_ids: list[str] = field(default_factory=list)


class TrustedRuntimeBoundary:
    """Trusted runtime authority owning permissions, immutable journal, budgets, and sessions."""

    def __init__(
        self,
        *,
        project_root: str = "/tmp/synth-harness-workspace",
        runtime_package_id: str = "synth.harness.runtime",
        runtime_revision: str = HARNESS_SERVICE_VERSION,
        enforcer: PermissionEnforcer | None = None,
    ) -> None:
        self._project_root = require_non_empty(project_root, "project_root")
        self._runtime_package_id = require_non_empty(runtime_package_id, "runtime_package_id")
        self._runtime_revision = require_non_empty(runtime_revision, "runtime_revision")
        self._enforcer = enforcer or PermissionEnforcer()
        self._journal: list[SessionJournalEntry] = []
        self._sessions: dict[str, SessionRecord] = {}
        self._sequence: int = 0

    @property
    def project_root(self) -> str:
        return self._project_root

    @property
    def runtime_package_id(self) -> str:
        return self._runtime_package_id

    @property
    def runtime_revision(self) -> str:
        return self._runtime_revision

    @property
    def enforcer(self) -> PermissionEnforcer:
        return self._enforcer

    def create_session(
        self,
        session_id: str,
        *,
        role: str = "core",
        profile_name: str = "default",
        provenance: Sequence[ServiceProvenance] = (),
    ) -> SessionRecord:
        sid = require_non_empty(session_id, "session_id")
        if sid in self._sessions:
            raise HarnessBoundaryError("duplicate_session", f"session {sid!r} already exists")
        record = SessionRecord(session_id=sid, role=role, project_root=self._project_root)
        self._sessions[sid] = record
        self.append_journal(
            session_id=sid,
            turn_id=None,
            kind=SessionEventKind.SESSION_CREATED,
            profile_name=profile_name,
            payload={"role": role, "project_root": self._project_root},
            service_provenance=tuple(provenance),
        )
        return record

    def has_session(self, session_id: str) -> bool:
        return session_id in self._sessions

    def session_ids(self) -> tuple[str, ...]:
        return tuple(self._sessions.keys())

    def get_session(self, session_id: str) -> SessionRecord:
        record = self._sessions.get(session_id)
        if record is None:
            raise HarnessBoundaryError("unknown_session", f"unknown session {session_id!r}")
        return record

    def session_history(self, session_id: str) -> tuple[ChatMessage, ...]:
        return tuple(self.get_session(session_id).history)

    def session_turn_ids(self, session_id: str) -> tuple[str, ...]:
        return tuple(self.get_session(session_id).turn_ids)

    def grant_session_access(
        self,
        *,
        session_id: str,
        role: str = "core",
        allowed_tools: Sequence[str] = (),
        max_spend_usd_micros: int = 1_000_000,
        max_calls: int | None = 100,
        max_tokens: int | None = 1_000_000,
        network: NetworkPolicy | None = None,
        approved_by: str = "owner",
    ) -> tuple[RuntimeGrant, RuntimeGrant]:
        """Issue runtime-approved model.invoke and tool.invoke grants for a session."""
        budget = BudgetLimit(
            max_spend_usd_micros=max_spend_usd_micros,
            max_calls=max_calls,
            max_tokens=max_tokens,
        )
        model_grant = self._register_action_grant(
            session_id=session_id,
            role=role,
            action="model.invoke",
            scope=PermissionScope(network=network or NetworkPolicy(enabled=False), budget=budget),
            approved_by=approved_by,
        )
        tool_grant = self._register_action_grant(
            session_id=session_id,
            role=role,
            action="tool.invoke",
            scope=PermissionScope(tools=frozenset(allowed_tools), budget=budget),
            approved_by=approved_by,
        )
        return model_grant, tool_grant

    def append_journal(
        self,
        *,
        session_id: str,
        turn_id: str | None,
        kind: SessionEventKind,
        profile_name: str,
        payload: Mapping[str, Any],
        service_provenance: Sequence[ServiceProvenance],
    ) -> SessionJournalEntry:
        self._sequence += 1
        entry = SessionJournalEntry(
            sequence=self._sequence,
            session_id=session_id,
            turn_id=turn_id,
            kind=kind,
            profile_name=profile_name,
            payload=MappingProxyType(dict(payload)),
            service_provenance=tuple(service_provenance),
        )
        self._journal.append(entry)
        return entry

    def journal_entries(self, *, session_id: str | None = None) -> tuple[SessionJournalEntry, ...]:
        if session_id is None:
            return tuple(self._journal)
        return tuple(entry for entry in self._journal if entry.session_id == session_id)

    @property
    def journal_cursor(self) -> int:
        return self._sequence

    def record_turn_messages(
        self, session_id: str, turn_id: str, messages: Sequence[ChatMessage]
    ) -> None:
        record = self.get_session(session_id)
        record.history.extend(messages)
        if turn_id not in record.turn_ids:
            record.turn_ids.append(turn_id)

    def execute_model_call(
        self,
        *,
        provider_service: ModelProviderService,
        model_request: ModelRequest,
        turn_id: str,
        profile_name: str,
        active_provenance: Sequence[ServiceProvenance],
        grant_id: str | None = None,
        cancellation: CancellationToken | None = None,
    ) -> tuple[ModelCallReceipt, Any | None]:
        """Enforce permissions, validate capabilities before charge, and dispatch model call."""
        dispatch_req = DispatchRequest(
            dispatch_id=f"disp-model-{model_request.request_id}",
            channel=DispatchChannel.DIRECT,
            package_id=self._runtime_package_id,
            package_revision=self._runtime_revision,
            project_root=self._project_root,
            role=model_request.role,
            session_id=model_request.session_id,
            action="model.invoke",
            grant_id=grant_id,
            estimated_spend_usd_micros=model_request.estimated_spend_usd_micros,
            estimated_tokens=model_request.estimated_tokens,
        )

        eval_receipt, _grant, _effective = self._enforcer.evaluate(dispatch_req)
        if not eval_receipt.allowed:
            self._enforcer.record_receipt(eval_receipt)
            self._record_model_refusal(
                model_request,
                turn_id,
                profile_name,
                active_provenance,
                {"decision_code": eval_receipt.code.value, "detail": eval_receipt.detail},
            )
            return (
                ModelCallReceipt(
                    request_id=model_request.request_id,
                    provider_id=model_request.provider_id,
                    model_id=model_request.model_id,
                    billing_source=model_request.billing_source or "unassigned",
                    approval_policy=model_request.approval_policy,
                    status=ModelCallStatus.REFUSED,
                    usage=None,
                    decision_receipt=eval_receipt,
                    provider_provenance=provider_service.provenance,
                    failure_detail=f"{eval_receipt.code.value}: {eval_receipt.detail}",
                ),
                None,
            )

        try:
            capability = provider_service.validate_request(model_request)
        except ModelProviderError as exc:
            self._record_model_refusal(
                model_request,
                turn_id,
                profile_name,
                active_provenance,
                {
                    "failure_reason": exc.reason.value,
                    "capability": exc.capability,
                    "detail": exc.detail,
                    "rerouted": False,
                    "charged_usd_micros": 0,
                },
            )
            return (
                ModelCallReceipt(
                    request_id=model_request.request_id,
                    provider_id=model_request.provider_id,
                    model_id=model_request.model_id,
                    billing_source=exc.billing_source or model_request.billing_source or "unassigned",
                    approval_policy=model_request.approval_policy,
                    status=ModelCallStatus.REFUSED,
                    usage=None,
                    decision_receipt=eval_receipt,
                    provider_provenance=provider_service.provenance,
                    failure_reason=exc.reason,
                    failure_detail=exc.detail,
                ),
                None,
            )

        if cancellation is not None and cancellation.is_cancelled:
            response = provider_service.invoke(model_request, cancellation=cancellation)
            self._record_model_refusal(
                model_request,
                turn_id,
                profile_name,
                active_provenance,
                {
                    "failure_reason": ProviderFailureReason.CANCELLED.value,
                    "detail": response.failure_detail or "cancelled",
                },
            )
            return (
                ModelCallReceipt(
                    request_id=model_request.request_id,
                    provider_id=response.provider_id,
                    model_id=response.model_id,
                    billing_source=response.billing_source,
                    approval_policy=response.approval_policy,
                    status=ModelCallStatus.CANCELLED,
                    usage=response.usage,
                    decision_receipt=eval_receipt,
                    provider_provenance=provider_service.provenance,
                    replay_record=response.replay_record,
                    failure_reason=ProviderFailureReason.CANCELLED,
                    failure_detail=response.failure_detail,
                ),
                response,
            )

        try:
            dispatch_result = self._enforcer.dispatch(
                dispatch_req,
                lambda: provider_service.invoke(model_request, cancellation=cancellation),
            )
        except ModelProviderError as exc:
            self._record_model_refusal(
                model_request,
                turn_id,
                profile_name,
                active_provenance,
                {"failure_reason": exc.reason.value, "detail": exc.detail, "rerouted": False},
            )
            return (
                ModelCallReceipt(
                    request_id=model_request.request_id,
                    provider_id=model_request.provider_id,
                    model_id=model_request.model_id,
                    billing_source=exc.billing_source or capability.billing_source,
                    approval_policy=model_request.approval_policy,
                    status=ModelCallStatus.FAILED,
                    usage=None,
                    decision_receipt=eval_receipt,
                    provider_provenance=provider_service.provenance,
                    failure_reason=exc.reason,
                    failure_detail=exc.detail,
                ),
                None,
            )

        if not dispatch_result.receipt.allowed or dispatch_result.value is None:
            return (
                ModelCallReceipt(
                    request_id=model_request.request_id,
                    provider_id=model_request.provider_id,
                    model_id=model_request.model_id,
                    billing_source=capability.billing_source,
                    approval_policy=model_request.approval_policy,
                    status=ModelCallStatus.REFUSED,
                    usage=None,
                    decision_receipt=dispatch_result.receipt,
                    provider_provenance=provider_service.provenance,
                    failure_detail=f"{dispatch_result.receipt.code.value}: {dispatch_result.receipt.detail}",
                ),
                None,
            )

        response = dispatch_result.value
        self.append_journal(
            session_id=model_request.session_id,
            turn_id=turn_id,
            kind=SessionEventKind.MODEL_DISPATCHED,
            profile_name=profile_name,
            payload={
                "request_id": model_request.request_id,
                "provider_id": response.provider_id,
                "model_id": response.model_id,
                "billing_source": response.billing_source,
                "status": response.status.value,
                "usage": response.usage.to_dict(),
                "replay_key": response.replay_record.replay_key,
            },
            service_provenance=active_provenance,
        )
        return (
            ModelCallReceipt(
                request_id=model_request.request_id,
                provider_id=response.provider_id,
                model_id=response.model_id,
                billing_source=response.billing_source,
                approval_policy=response.approval_policy,
                status=response.status,
                usage=response.usage,
                decision_receipt=dispatch_result.receipt,
                provider_provenance=provider_service.provenance,
                replay_record=response.replay_record,
                failure_reason=response.failure_reason,
                failure_detail=response.failure_detail,
            ),
            response,
        )

    def execute_tool_call(
        self,
        *,
        tool_registry: ToolRegistryService,
        call: ToolCallRequest,
        session_id: str,
        role: str,
        turn_id: str,
        profile_name: str,
        active_provenance: Sequence[ServiceProvenance],
    ) -> ToolInvocationReceipt:
        """Enforce runtime permissions for a tool call before invoking the registered handler."""
        tool_def = tool_registry.get_tool(call.tool_name)
        if tool_def is None:
            self.append_journal(
                session_id=session_id,
                turn_id=turn_id,
                kind=SessionEventKind.TOOL_DENIED,
                profile_name=profile_name,
                payload={"call_id": call.call_id, "tool_name": call.tool_name, "reason": "unknown_tool"},
                service_provenance=active_provenance,
            )
            return ToolInvocationReceipt(
                call_id=call.call_id,
                tool_name=call.tool_name,
                outcome=ToolCallOutcome.UNKNOWN_TOOL,
                output=None,
                error_detail=f"tool {call.tool_name!r} is not registered",
                decision_receipt=None,
                tool_provenance=tool_registry.provenance,
            )

        dispatch_req = DispatchRequest(
            dispatch_id=f"disp-tool-{call.call_id}",
            channel=DispatchChannel.TOOL_CALL,
            package_id=self._runtime_package_id,
            package_revision=self._runtime_revision,
            project_root=self._project_root,
            role=role,
            session_id=session_id,
            action="tool.invoke",
            tool_name=tool_def.name,
            estimated_spend_usd_micros=tool_def.estimated_spend_usd_micros,
        )
        result = self._enforcer.dispatch(dispatch_req, lambda: tool_def.handler(dict(call.arguments)))
        if not result.receipt.allowed:
            self.append_journal(
                session_id=session_id,
                turn_id=turn_id,
                kind=SessionEventKind.TOOL_DENIED,
                profile_name=profile_name,
                payload={
                    "call_id": call.call_id,
                    "tool_name": tool_def.name,
                    "decision_code": result.receipt.code.value,
                    "detail": result.receipt.detail,
                },
                service_provenance=active_provenance,
            )
            return ToolInvocationReceipt(
                call_id=call.call_id,
                tool_name=tool_def.name,
                outcome=ToolCallOutcome.DENIED,
                output=None,
                error_detail=f"{result.receipt.code.value}: {result.receipt.detail}",
                decision_receipt=result.receipt,
                tool_provenance=tool_registry.provenance,
            )

        self.append_journal(
            session_id=session_id,
            turn_id=turn_id,
            kind=SessionEventKind.TOOL_INVOKED,
            profile_name=profile_name,
            payload={
                "call_id": call.call_id,
                "tool_name": tool_def.name,
                "decision_code": DecisionCode.ALLOWED.value,
            },
            service_provenance=active_provenance,
        )
        return ToolInvocationReceipt(
            call_id=call.call_id,
            tool_name=tool_def.name,
            outcome=ToolCallOutcome.COMPLETED,
            output=result.value,
            error_detail=None,
            decision_receipt=result.receipt,
            tool_provenance=tool_registry.provenance,
        )

    def _register_action_grant(
        self,
        *,
        session_id: str,
        role: str,
        action: str,
        scope: PermissionScope,
        approved_by: str,
    ) -> RuntimeGrant:
        binding = GrantBinding(
            package_id=self._runtime_package_id,
            package_revision=self._runtime_revision,
            project_root=self._project_root,
            role=role,
            session_id=session_id,
            action=action,
        )
        preview = build_consent_preview(binding, scope)
        grant = RuntimeGrant(
            grant_id=f"grant-{action.split('.')[0]}-{session_id}-{uuid.uuid4().hex[:8]}",
            binding=binding,
            scope=scope,
            consent_digest=preview.preview_digest,
            approved_by=approved_by,
        )
        self._enforcer.register_grant(grant, preview=preview)
        return grant

    def _record_model_refusal(
        self,
        model_request: ModelRequest,
        turn_id: str,
        profile_name: str,
        active_provenance: Sequence[ServiceProvenance],
        extra: Mapping[str, Any],
    ) -> None:
        self.append_journal(
            session_id=model_request.session_id,
            turn_id=turn_id,
            kind=SessionEventKind.MODEL_REFUSED,
            profile_name=profile_name,
            payload={
                "request_id": model_request.request_id,
                "provider_id": model_request.provider_id,
                "model_id": model_request.model_id,
                **extra,
            },
            service_provenance=active_provenance,
        )
