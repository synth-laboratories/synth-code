"""The answers a decision may get, who may give each one, and how it ended. `structured_approvals` settles them."""

from __future__ import annotations

from enum import StrEnum

from .edition import Edition, auto_approve_available
from .standing_approvals import Standing

__all__ = [
    "APPROVING_CHOICES", "UNCERTAIN_PHASES", "ApprovalAudience", "ApprovalChoice", "ApprovalContractError",
    "DecisionKind", "SettlementOutcome", "can_wait", "compute_allowed_choices",
]


class DecisionKind(StrEnum):
    """Distinct decision types with separate validation and standing-grant rules."""

    EFFECT = "effect"
    PROVIDER_REQUEST = "provider_request"
    QUESTION = "question"
    PAID_PROPOSAL = "paid_proposal"


class ApprovalAudience(StrEnum):
    """Who is viewing the decision. Only the local owner may authorize effects."""

    OWNER = "owner"
    SCOPED = "scoped"
    VIEWER = "viewer"


class ApprovalChoice(StrEnum):
    """Structured native choices for effect, paid-proposal, and provider decisions."""

    APPROVE = "approve"
    DENY = "deny"
    GRANT_TOOL = "grant_tool"
    GRANT_ALL = "grant_all"
    LATER = "later"


class SettlementOutcome(StrEnum):
    """Observed outcome of a settled or in-doubt decision."""

    APPROVED = "approved"
    DENIED = "denied"
    DEFERRED = "deferred"
    ANSWERED = "answered"
    DELIVERY_UNCERTAIN = "delivery_uncertain"


APPROVING_CHOICES = frozenset({
    ApprovalChoice.APPROVE.value,
    ApprovalChoice.GRANT_TOOL.value,
    ApprovalChoice.GRANT_ALL.value,
})
UNCERTAIN_PHASES = frozenset({"dispatching", "in_doubt"})


class ApprovalContractError(ValueError):
    """Typed refusal for structured approval validation or settlement."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def can_wait(kind: DecisionKind, phase: str, *, offers_later: bool) -> bool:
    """Whether Later is an answer: to the open offer of a pack (`ApprovalCard.offers_later`), and to nothing else."""
    return offers_later and kind is DecisionKind.EFFECT and phase == "proposed"


def compute_allowed_choices(
    *,
    decision_kind: DecisionKind,
    audience: ApprovalAudience,
    edition: Edition,
    complete_review_proved: bool,
    phase: str = "proposed",
    question_choices: tuple[str, ...] = (),
    standing: Standing = Standing.UNREPORTED,
    offers_later: bool = False,
    persons_own: bool = False,
) -> tuple[str, ...]:
    """Compute permitted actions strictly from authority, edition, phase, and review proof."""
    if audience is not ApprovalAudience.OWNER or phase in UNCERTAIN_PHASES:
        return ()
    if decision_kind is DecisionKind.QUESTION:
        return tuple(c for c in question_choices if isinstance(c, str) and c) if complete_review_proved else ()

    choices: list[str] = [ApprovalChoice.DENY.value]
    # Like a denial, it starts nothing, so nobody has to read every page first.
    later = (ApprovalChoice.LATER.value,) if can_wait(decision_kind, phase, offers_later=offers_later) else ()
    if not complete_review_proved:
        return (*choices, *later)
    choices.insert(0, ApprovalChoice.APPROVE.value)
    # Paid proposals and already-approved awaiting-apply effects never permit a wider approval.
    if not persons_own and decision_kind is DecisionKind.EFFECT and phase == "proposed":
        if standing is Standing.ALLOWED:
            choices.append(ApprovalChoice.GRANT_TOOL.value)
        if auto_approve_available(edition):
            choices.append(ApprovalChoice.GRANT_ALL.value)
    return (*choices, *later)
