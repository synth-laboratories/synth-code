"""Opaque ACP permission handles bridged onto Synth's ApprovalCoordinator (SUB-603).

Enforces single settlement, stale-answer / changed-digest rejection, complete multi-page
review proof, edition standing-grant boundaries, and fail-closed deferral to the native
owner whenever the connected ACP host lacks preview or approval authority.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from ..edition import Edition
from ..structured_approvals import (
    ApprovalAudience,
    ApprovalChoice,
    ApprovalContractError,
    ApprovalCoordinator,
    ApprovalDecision,
    ApprovalPreview,
    ApprovalScope,
    DecisionKind,
    compute_allowed_choices,
)
from .protocol import (
    AcpMethod,
    AcpProtocolError,
    ClientCapabilities,
    PermissionAuthority,
)
from .runtime import AcpSessionRuntime, ClientRequester, NotificationEmitter

__all__ = [
    "AcpApprovalBridge",
    "PendingPermissionRecord",
]


@dataclass(frozen=True, slots=True)
class _OpaquePermissionOption:
    option_id: str
    choice: ApprovalChoice
    scope: ApprovalScope
    acp_kind: str
    name: str


@dataclass(slots=True)
class PendingPermissionRecord:
    """In-flight opaque permission handle mapped to one runtime approval preview."""

    handle_id: str
    session_id: str
    preview: ApprovalPreview
    options_by_id: dict[str, _OpaquePermissionOption]
    cancelled: bool = False
    settled: bool = False


def _build_opaque_permission_options(preview: ApprovalPreview) -> list[_OpaquePermissionOption]:
    """Map exact allowed choices onto opaque per-request option IDs without widening authority."""
    all_pages = tuple(range(1, preview.total_pages + 1))
    candidate = preview.with_reviewed_pages(all_pages)
    allowed = compute_allowed_choices(
        decision_kind=candidate.decision_kind,
        audience=ApprovalAudience.OWNER,
        edition=candidate.edition,
        complete_review_proved=candidate.complete_review_proved,
        phase=candidate.phase,
        question_choices=candidate.question_choices,
    )
    specs = (
        (ApprovalChoice.APPROVE, ApprovalScope.ONCE, "allow_once", "Approve once"),
        (ApprovalChoice.DENY, ApprovalScope.ONCE, "reject_once", "Deny"),
        (ApprovalChoice.GRANT_TOOL, ApprovalScope.TOOL, "allow_always", "Approve tool for session"),
    )
    options: list[_OpaquePermissionOption] = []
    for choice, scope, acp_kind, label in specs:
        if choice.value in allowed:
            options.append(
                _OpaquePermissionOption(
                    option_id=f"opt-{uuid4().hex[:12]}",
                    choice=choice,
                    scope=scope,
                    acp_kind=acp_kind,
                    name=label,
                )
            )
    if not any(opt.choice is ApprovalChoice.DENY for opt in options):
        options.append(
            _OpaquePermissionOption(
                option_id=f"opt-{uuid4().hex[:12]}",
                choice=ApprovalChoice.DENY,
                scope=ApprovalScope.ONCE,
                acp_kind="reject_once",
                name="Deny",
            )
        )
    return options


class AcpApprovalBridge:
    """Coordinates ACP permission requests through ``ApprovalCoordinator`` with opaque handles."""

    def __init__(
        self,
        runtime: AcpSessionRuntime,
        coordinator: ApprovalCoordinator,
        *,
        edition: Edition,
    ) -> None:
        self._runtime = runtime
        self._coordinator = coordinator
        self._edition = edition
        self._lock = threading.Lock()
        self._pending: dict[str, PendingPermissionRecord] = {}

    def cancel_session_pending(self, session_id: str) -> None:
        with self._lock:
            for record in self._pending.values():
                if record.session_id == session_id and not record.settled:
                    record.cancelled = True

    def handle_proposal(
        self,
        *,
        session_id: str,
        run_id: str,
        preview: ApprovalPreview,
        capabilities: ClientCapabilities,
        is_detached: bool,
        emit_notification: NotificationEmitter,
        request_client: ClientRequester,
    ) -> None:
        tool_call_id = f"approval:{preview.effect_id}"

        # Fail closed when ACP host lacks explicit preview or approval authority -> defer to native owner.
        if (
            capabilities.permission_authority is not PermissionAuthority.SCOPED_PREVIEW
            or not capabilities.structured_approval_preview
        ):
            emit_notification(
                AcpMethod.SESSION_UPDATE.value,
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": tool_call_id,
                        "title": preview.action_summary,
                        "status": "pending",
                        "_meta": {
                            "approvalRequired": True,
                            "approvalOwner": "native_owner",
                            "effectId": preview.effect_id,
                            "reason": "acp_host_lacks_preview_or_approval_authority",
                        },
                    },
                },
            )
            return

        options = _build_opaque_permission_options(preview)
        handle_id = f"perm-{uuid4().hex[:16]}"
        record = PendingPermissionRecord(
            handle_id=handle_id,
            session_id=session_id,
            preview=preview,
            options_by_id={opt.option_id: opt for opt in options},
        )
        with self._lock:
            self._pending[handle_id] = record

        req_params: dict[str, Any] = {
            "sessionId": session_id,
            "toolCall": {
                "toolCallId": tool_call_id,
                "title": preview.action_summary,
                "kind": "edit" if preview.decision_kind is DecisionKind.EFFECT else "other",
                "status": "pending",
                "locations": [{"path": preview.target_path}],
            },
            "options": [
                {"optionId": opt.option_id, "name": opt.name, "kind": opt.acp_kind}
                for opt in options
            ],
            "_meta": {
                "decisionHandle": handle_id,
                "effectId": preview.effect_id,
                "digestSha256": preview.digest_sha256,
                "decisionKind": preview.decision_kind.value,
                "totalPages": preview.total_pages,
                "diffPages": [page.to_dict() for page in preview.diff_pages],
                "spendCap": preview.spend_cap,
            },
        }
        try:
            response = request_client(AcpMethod.SESSION_REQUEST_PERMISSION.value, req_params)
        except AcpProtocolError:
            record.cancelled = True
            return

        if record.cancelled or is_detached:
            return

        outcome = response.get("outcome") if isinstance(response, Mapping) else None
        if not isinstance(outcome, Mapping):
            self._emit_refusal(
                session_id, tool_call_id, "invalid_permission_response", "Missing outcome", emit_notification
            )
            return

        outcome_kind = outcome.get("outcome")
        if outcome_kind == "cancelled":
            record.cancelled = True
            return
        if outcome_kind != "selected":
            self._emit_refusal(
                session_id,
                tool_call_id,
                "invalid_permission_outcome",
                f"Unsupported permission outcome {outcome_kind!r}",
                emit_notification,
            )
            return

        option_id = outcome.get("optionId")
        chosen = record.options_by_id.get(option_id) if isinstance(option_id, str) else None
        if chosen is None:
            self._emit_refusal(
                session_id,
                tool_call_id,
                "unknown_permission_option",
                f"Opaque optionId {option_id!r} is not valid for decision {handle_id}",
                emit_notification,
            )
            return

        resp_meta = response.get("_meta") if isinstance(response.get("_meta"), Mapping) else {}
        latest_preview = self._runtime.get_approval_preview(run_id, preview.effect_id) or preview
        if latest_preview.digest_sha256 != preview.digest_sha256:
            self._emit_refusal(
                session_id,
                tool_call_id,
                "approval_changed",
                "Proposal content digest changed before ACP host response arrived",
                emit_notification,
            )
            return

        client_digest = resp_meta.get("digestSha256")
        if client_digest is not None and client_digest != preview.digest_sha256:
            self._emit_refusal(
                session_id,
                tool_call_id,
                "approval_changed",
                "Client answered a stale digest",
                emit_notification,
            )
            return

        raw_reviewed = resp_meta.get("reviewedPages")
        if isinstance(raw_reviewed, list) and all(type(p) is int and p >= 1 for p in raw_reviewed):
            reviewed_pages = tuple(sorted(set(raw_reviewed)))
        else:
            reviewed_pages = preview.reviewed_pages

        decision = ApprovalDecision(
            decision_kind=preview.decision_kind,
            run_id=preview.run_id,
            effect_id=preview.effect_id,
            digest_sha256=preview.digest_sha256,
            choice=chosen.choice.value,
            scope=chosen.scope,
            audience=ApprovalAudience.OWNER,
            edition=self._edition,
            client_id=f"acp:{capabilities.client_name or 'client'}",
            reviewed_pages=reviewed_pages,
        )
        try:
            settled = self._coordinator.settle(
                None,
                latest_preview,
                decision,
                executor=lambda _c, eff, dec: self._runtime.settle_approval(run_id, eff, dec),
            )
        except ApprovalContractError as exc:
            self._emit_refusal(session_id, tool_call_id, exc.code, exc.detail, emit_notification)
            return

        record.settled = True
        emit_notification(
            AcpMethod.SESSION_UPDATE.value,
            {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": tool_call_id,
                    "status": "completed" if settled.outcome.value == "approved" else "failed",
                    "_meta": {
                        "approvalSettled": True,
                        "outcome": settled.outcome.value,
                        "effectId": settled.effect_id,
                        "digestSha256": settled.digest_sha256,
                    },
                },
            },
        )

    @staticmethod
    def _emit_refusal(
        session_id: str,
        tool_call_id: str,
        code: str,
        detail: str,
        emit_notification: NotificationEmitter,
    ) -> None:
        emit_notification(
            AcpMethod.SESSION_UPDATE.value,
            {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": tool_call_id,
                    "status": "failed",
                    "_meta": {"approvalRefused": True, "refusalCode": code, "detail": detail},
                },
            },
        )
