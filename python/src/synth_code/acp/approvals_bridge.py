"""Opaque ACP permission handles bridged onto Synth's ApprovalCoordinator (SUB-603).

Enforces single settlement, stale-answer / changed-digest rejection, complete multi-page
review proof, standing-approval boundaries, and fail-closed deferral to the native
owner whenever the connected ACP host lacks preview or approval authority.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from ..client import Rejected
from ..edition import Edition
from ..session_client import RunIdentity
from ..standing_approvals import button_label
from ..structured_approvals import (
    ApprovalAudience,
    ApprovalChoice,
    ApprovalContractError,
    ApprovalCoordinator,
    ApprovalDecision,
    ApprovalPreview,
    ApprovalScope,
    DecisionKind,
    SettlementOutcome,
    compute_allowed_choices,
)
from .host_questions import DecidedElsewhere, Unanswered
from .protocol import (
    AcpMethod,
    AcpProtocolError,
    ClientCapabilities,
    PermissionAuthority,
)
from .refusals import as_protocol_error
from .runtime import AcpSessionRuntime, ClientRequester, NotificationEmitter

__all__ = [
    "AcpApprovalBridge",
    "PendingPermissionRecord",
    "approval_card_id",
    "emit_answer_refused",
]

# How a settled approval's card reads to the host. An unconfirmed delivery changes no status.
_SETTLED_STATUS = {
    SettlementOutcome.APPROVED: "completed",
    SettlementOutcome.ANSWERED: "completed",
    SettlementOutcome.DENIED: "failed",
    SettlementOutcome.DEFERRED: "failed",
}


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


def approval_card_id(effect_id: str) -> str:
    """The host's tool call id for the approval of EFFECT_ID."""
    return f"approval:{effect_id}"


def _emit_card(
    session_id: str,
    tool_call_id: str,
    meta: Mapping[str, Any],
    emit_notification: NotificationEmitter,
    **fields: str,
) -> None:
    emit_notification(
        AcpMethod.SESSION_UPDATE.value,
        {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "tool_call_update", "toolCallId": tool_call_id, **fields, "_meta": dict(meta),
            },
        },
    )


def emit_answer_refused(
    session_id: str,
    tool_call_id: str,
    code: str,
    detail: str,
    emit_notification: NotificationEmitter,
    *,
    still_waiting: bool = False,
) -> None:
    """Say the host's answer decided nothing. STILL_WAITING leaves the effect to the native owner."""
    owner = {"approvalOwner": "native_owner"} if still_waiting else {}
    _emit_card(
        session_id,
        tool_call_id,
        {"approvalRefused": True, "refusalCode": code, "detail": detail, **owner},
        emit_notification,
    )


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
        standing=candidate.standing,
    )
    specs = (
        (ApprovalChoice.APPROVE, ApprovalScope.ONCE, "allow_once", "Approve once"),
        (ApprovalChoice.DENY, ApprovalScope.ONCE, "reject_once", "Deny"),
        (ApprovalChoice.GRANT_TOOL, ApprovalScope.TOOL, "allow_always",
         " · ".join(filter(None, (button_label(preview.source_tool), preview.standing_covers)))),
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
                if record.session_id == session_id:
                    record.cancelled = True

    def close_card(
        self, *, session_id: str, effect_id: str, approved: bool, emit_notification: NotificationEmitter
    ) -> None:
        """Show the decision the runtime recorded, whoever made it."""
        _emit_card(
            session_id,
            approval_card_id(effect_id),
            {"approvalDecided": True, "effectId": effect_id},
            emit_notification,
            status="completed" if approved else "failed",
        )

    def handle_proposal(
        self,
        *,
        session_id: str,
        run: RunIdentity,
        preview: ApprovalPreview,
        decided: DecidedElsewhere | None,
        capabilities: ClientCapabilities,
        emit_notification: NotificationEmitter,
        request_client: ClientRequester,
    ) -> None:
        """Ask the host about one waiting effect and settle it at most once."""
        # Fail closed when ACP host lacks explicit preview or approval authority -> defer to native owner.
        if (
            capabilities.permission_authority is not PermissionAuthority.SCOPED_PREVIEW
            or not capabilities.structured_approval_preview
        ):
            self._defer(session_id, preview, "acp_host_lacks_preview_or_approval_authority", emit_notification)
            return

        if preview.persons_own:
            self._defer(session_id, preview, "approval_person_required", emit_notification)
            return

        options = _build_opaque_permission_options(preview)
        record = PendingPermissionRecord(
            handle_id=f"perm-{uuid4().hex[:16]}",
            session_id=session_id,
            preview=preview,
            options_by_id={opt.option_id: opt for opt in options},
        )
        with self._lock:
            self._pending[record.handle_id] = record
        try:
            response = request_client(
                AcpMethod.SESSION_REQUEST_PERMISSION.value, _permission_request(record, options), decided=decided
            )
            self._settle_answer(record, response, run, capabilities, emit_notification)
        except Unanswered:
            return  # The runtime's own record of the turn says what became of the effect.
        except AcpProtocolError as exc:
            self._defer(session_id, preview, exc.error_code, emit_notification, cause=exc.message)
        finally:
            with self._lock:
                del self._pending[record.handle_id]

    def _settle_answer(
        self,
        record: PendingPermissionRecord,
        response: Mapping[str, Any],
        run: RunIdentity,
        capabilities: ClientCapabilities,
        emit_notification: NotificationEmitter,
    ) -> None:
        session_id, preview = record.session_id, record.preview
        tool_call_id = approval_card_id(preview.effect_id)

        def refuse(code: str, detail: str, *, still_waiting: bool = True) -> None:
            emit_answer_refused(
                session_id, tool_call_id, code, detail, emit_notification, still_waiting=still_waiting
            )

        outcome = response.get("outcome")
        if not isinstance(outcome, Mapping):
            return refuse("invalid_permission_response", "Missing outcome")
        outcome_kind = outcome.get("outcome")
        if outcome_kind == "cancelled":
            if not record.cancelled:
                self._defer(session_id, preview, "acp_host_dismissed_request", emit_notification)
            return None
        if outcome_kind != "selected":
            return refuse("invalid_permission_outcome", f"Unsupported permission outcome {outcome_kind!r}")
        if record.cancelled:
            return refuse("approval_cancelled", "The turn was cancelled before this answer", still_waiting=False)

        option_id = outcome.get("optionId")
        chosen = record.options_by_id.get(option_id) if isinstance(option_id, str) else None
        if chosen is None:
            return refuse(
                "unknown_permission_option",
                f"Opaque optionId {option_id!r} is not valid for decision {record.handle_id}",
            )

        raw_meta = response.get("_meta")
        resp_meta = raw_meta if isinstance(raw_meta, Mapping) else {}
        try:
            latest_preview = self._runtime.get_approval_preview(run, preview.effect_id)
            if latest_preview is None:
                return refuse(
                    "approval_already_settled", "This approval was decided elsewhere", still_waiting=False
                )
            if resp_meta.get("digestSha256") not in (None, preview.digest_sha256):
                return refuse("approval_changed", "Client answered a stale digest")
            settled = self._coordinator.settle(
                None,
                latest_preview,
                ApprovalDecision(
                    decision_kind=preview.decision_kind,
                    run_id=preview.run_id,
                    effect_id=preview.effect_id,
                    digest_sha256=preview.digest_sha256,
                    choice=chosen.choice.value,
                    scope=chosen.scope,
                    audience=ApprovalAudience.OWNER,
                    edition=self._edition,
                    client_id=f"acp:{capabilities.client_name or 'client'}",
                    reviewed_pages=_reviewed_pages(resp_meta, preview),
                ),
                executor=lambda _c, eff, dec: self._runtime.settle_approval(run, eff, dec),
            )
        except ApprovalContractError as exc:
            return refuse(exc.code, exc.detail, still_waiting=exc.code != "approval_already_settled")
        except Rejected as exc:
            refusal = as_protocol_error(exc, stage=AcpMethod.SESSION_REQUEST_PERMISSION.value)
            return refuse(refusal.error_code, refusal.message)

        status = _SETTLED_STATUS.get(settled.outcome)
        _emit_card(
            session_id,
            tool_call_id,
            {
                "approvalSettled": settled.outcome is not SettlementOutcome.DELIVERY_UNCERTAIN,
                "outcome": settled.outcome.value,
                "effectId": settled.effect_id,
                "digestSha256": settled.digest_sha256,
                "detail": settled.status,
            },
            emit_notification,
            **({} if status is None else {"status": status}),
        )
        return None

    @staticmethod
    def _defer(
        session_id: str,
        preview: ApprovalPreview,
        reason: str,
        emit_notification: NotificationEmitter,
        *,
        cause: str | None = None,
    ) -> None:
        """Say that the native owner decides this effect, and why the host does not."""
        _emit_card(
            session_id,
            approval_card_id(preview.effect_id),
            {
                "approvalRequired": True,
                "approvalOwner": "native_owner",
                "effectId": preview.effect_id,
                "reason": reason,
                **({} if cause is None else {"cause": cause}),
            },
            emit_notification,
            title=preview.action_summary,
            status="pending",
        )


def _reviewed_pages(meta: Mapping[str, Any], preview: ApprovalPreview) -> tuple[int, ...]:
    raw = meta.get("reviewedPages")
    if isinstance(raw, list) and all(type(page) is int and page >= 1 for page in raw):
        return tuple(sorted(set(raw)))
    return preview.reviewed_pages


def _permission_request(
    record: PendingPermissionRecord, options: list[_OpaquePermissionOption]
) -> dict[str, Any]:
    preview = record.preview
    return {
        "sessionId": record.session_id,
        "toolCall": {
            "toolCallId": approval_card_id(preview.effect_id),
            "title": preview.action_summary,
            "kind": "edit" if preview.decision_kind is DecisionKind.EFFECT else "other",
            "status": "pending",
            "locations": [{"path": preview.target_path}],
        },
        "options": [{"optionId": opt.option_id, "name": opt.name, "kind": opt.acp_kind} for opt in options],
        "_meta": {
            "decisionHandle": record.handle_id,
            "effectId": preview.effect_id,
            "digestSha256": preview.digest_sha256,
            "decisionKind": preview.decision_kind.value,
            "totalPages": preview.total_pages,
            "diffPages": [page.to_dict() for page in preview.diff_pages],
            "spendCap": preview.spend_cap,
        },
    }
