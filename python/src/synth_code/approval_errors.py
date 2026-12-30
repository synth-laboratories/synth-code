"""Typed failures of an owner's approval decision."""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import TYPE_CHECKING

from .labels import is_code, known_refusal

if TYPE_CHECKING:
    from .client import Rejected


def __getattr__(name: str):
    if name == "Rejected":
        from .client import Rejected

        return Rejected
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


DELIVERY_UNCERTAIN_LEAD = "Approved · delivery uncertain"
FRESH_PROPOSAL_RECOVERY = "fresh_proposal_required"
ALREADY_DECIDED = "effect_already_decided"
# The decision a settled effect holds, by the phase the runtime reports for it.
_DECIDED = {
    "succeeded": "approved",
    "denied": "denied",
    "deferred": "put off",
    "refused": "refused",
    "superseded": "superseded",
    "dispatching": "dispatching",
    "in_doubt": "delivery uncertain",
    "claimed": "claimed",
}
_UNCERTAIN_PHASES = frozenset({"dispatching", "in_doubt", "claimed"})
RECONCILE_RECOVERY = "reconcile_operation"


class DecisionStage(Enum):
    """Which daemon step of a decision failed."""

    CHECK = "check"  # re-reading the preview before deciding
    APPROVE = "approve"
    EXECUTE = "execute"
    DENY = "deny"
    LATER = "later"


class DeliveryState(Enum):
    """Observed delivery state attached to an approval outcome or failure."""

    NOT_DISPATCHED = "not_dispatched"
    REFUSED = "refused"
    DELIVERY_UNCERTAIN = "delivery_uncertain"
    APPROVED = "approved"
    SUCCEEDED = "succeeded"
    DENIED = "denied"


class ApprovalFailed(RuntimeError):
    """A decision the daemon refused or could not confirm; the card stays queued."""

    def __init__(
        self,
        stage: DecisionStage,
        code: str,
        path: str,
        detail: str,
        *,
        retryable: bool = True,
        delivery_state: DeliveryState | None = None,
        effect_id: str | None = None,
        operation_id: str | None = None,
        cursor: int | None = None,
        recovery: str | None = None,
    ):
        if delivery_state is None:
            if stage is DecisionStage.EXECUTE:
                delivery_state = (
                    DeliveryState.DELIVERY_UNCERTAIN if code == "daemon_unreachable" else DeliveryState.REFUSED
                )
            else:
                delivery_state = DeliveryState.NOT_DISPATCHED
        if delivery_state is DeliveryState.DELIVERY_UNCERTAIN:
            lead = DELIVERY_UNCERTAIN_LEAD
            retryable = False
            recovery = recovery or RECONCILE_RECOVERY
            locators = [
                *(("effect " + effect_id,) if effect_id else ()),
                *(("op " + operation_id,) if operation_id else ()),
                *((f"cursor {cursor}",) if cursor is not None else ()),
            ]
            suffix = f" · {' · '.join(locators)}" if locators else ""
        else:
            lead = {
                DecisionStage.CHECK: "Could not re-check",
                DecisionStage.APPROVE: "Approve refused",
                DecisionStage.EXECUTE: "Approved but not applied",
                DecisionStage.DENY: "Deny refused",
                DecisionStage.LATER: "Later refused",
            }[stage]
            if stage is DecisionStage.EXECUTE and code == "target_revision_conflict" and not retryable:
                recovery = recovery or FRESH_PROPOSAL_RECOVERY
                suffix = " · fresh proposal required"
            elif stage is DecisionStage.EXECUTE and retryable:
                suffix = " · press a to retry the write"
            else:
                suffix = ""
        # The code is `self.code`: the line says it in words, then what the runtime met.
        words = known_refusal(code)
        parts = (lead, path, words, "" if is_code(detail) or detail == words else detail)
        super().__init__(" · ".join(filter(None, parts)) + suffix)
        self.stage = stage
        self.code = code
        self.retryable = retryable
        self.delivery_state = delivery_state
        self.effect_id = effect_id
        self.operation_id = operation_id
        self.cursor = cursor
        self.recovery = recovery

    @property
    def uncertain(self) -> bool:
        """True when dispatch began and no definite durable settlement was received."""
        return self.delivery_state is DeliveryState.DELIVERY_UNCERTAIN

    @classmethod
    def from_error(
        cls,
        stage: DecisionStage,
        path: str,
        error: Rejected | OSError,
        *,
        effect_id: str | None = None,
        operation_id: str | None = None,
        cursor: int | None = None,
    ) -> ApprovalFailed:
        from .client import Rejected

        has_refusal = isinstance(error, Rejected) and isinstance(error.refusal, Mapping)
        if isinstance(error, OSError):
            code = "daemon_unreachable"
        elif has_refusal and isinstance(error.refusal.get("code"), str):
            code = error.refusal["code"]
        else:
            code = "rejected"
        if stage is DecisionStage.EXECUTE and not has_refusal:
            # No definite durable refusal receipt reached the client after execute was issued.
            delivery_state = DeliveryState.DELIVERY_UNCERTAIN
            retryable = False
            recovery = RECONCILE_RECOVERY
        elif stage is DecisionStage.EXECUTE:
            delivery_state = DeliveryState.REFUSED
            retryable = error.refusal.get("retryable") is not False
            recovery = FRESH_PROPOSAL_RECOVERY if code == "target_revision_conflict" and not retryable else None
        else:
            delivery_state = DeliveryState.NOT_DISPATCHED
            retryable = not (has_refusal and error.refusal.get("retryable") is False)
            recovery = None
        return cls(
            stage,
            code,
            path,
            str(error) or type(error).__name__,
            retryable=retryable,
            delivery_state=delivery_state,
            effect_id=effect_id,
            operation_id=operation_id,
            cursor=cursor,
            recovery=recovery,
        )


def refuse_second_answer(stage: DecisionStage, path: str, *, effect: str, phase: str, cursor: int | None) -> None:
    """Refuse an answer to an effect another answer already settled.

    The runtime replays a settled effect's own result, so without this check a late answer from
    a second surface reads as if it had decided.
    """
    decided = _DECIDED.get(phase)
    if decided is not None:
        if phase == "succeeded":
            delivery = DeliveryState.SUCCEEDED
        elif phase in _UNCERTAIN_PHASES:
            delivery = DeliveryState.DELIVERY_UNCERTAIN
        else:
            delivery = DeliveryState.DENIED
        raise ApprovalFailed(
            stage, ALREADY_DECIDED, path, f"already {decided}", retryable=False, effect_id=effect, cursor=cursor,
            delivery_state=delivery,
        )
