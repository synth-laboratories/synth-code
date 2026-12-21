"""Structured native approval previews, decisions, and single-settlement coordination (SUB-623).

Replaces terminal-grid (88x42) rendering with a shared typed contract across Rex TUI,
Mac Desktop, Pill, and push-bridge streams. All validation is fail-closed: if complete
review cannot be proved (truncated or unviewed pages, missing/invalid digest, fault,
or unavailable spend cap), approval remains disabled.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from .approval_errors import ApprovalFailed, DeliveryState
from .approval_marks import visible
from .approvals import (
    OWNER,
    ApprovalCard,
    ApprovalScope,
    ApprovalStale,
    _HILLCLIMB_LAUNCH,
    approve_with_receipt,
    decided_message,
    deny,
    effect_target_label,
)
from .edition import Edition, auto_approve_available

__all__ = [
    "DEFAULT_PAGE_LINES",
    "MAX_PREVIEW_LINES",
    "MAX_SETTLED_CACHE",
    "ApprovalAudience",
    "ApprovalChoice",
    "ApprovalContractError",
    "ApprovalCoordinator",
    "ApprovalDecision",
    "ApprovalPreview",
    "DecisionKind",
    "DiffPage",
    "SettlementEvent",
    "SettlementOutcome",
    "build_effect_preview",
    "build_question_preview",
    "build_structured_preview",
    "compute_allowed_choices",
    "is_valid_sha256",
    "paginate_lines",
]

DEFAULT_PAGE_LINES = 40
MAX_PREVIEW_LINES = 4000
MAX_SETTLED_CACHE = 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SPEND_CAP_UNAVAILABLE = "Max charge unavailable"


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


class SettlementOutcome(StrEnum):
    """Observed outcome of a settled or in-doubt decision."""

    APPROVED = "approved"
    DENIED = "denied"
    ANSWERED = "answered"
    DELIVERY_UNCERTAIN = "delivery_uncertain"


_APPROVING_CHOICES = frozenset({
    ApprovalChoice.APPROVE.value,
    ApprovalChoice.GRANT_TOOL.value,
    ApprovalChoice.GRANT_ALL.value,
})
_STANDING_GRANT_CHOICES = frozenset({ApprovalChoice.GRANT_TOOL.value, ApprovalChoice.GRANT_ALL.value})
_UNCERTAIN_PHASES = frozenset({"dispatching", "in_doubt"})


class ApprovalContractError(ValueError):
    """Typed refusal for structured approval validation or settlement."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def is_valid_sha256(value: object) -> bool:
    """True only for an exact lowercase 64-hex SHA-256 digest."""
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _require_nonempty_str(data: Mapping[str, Any], key: str, *, code: str = "approval_invalid_decision") -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ApprovalContractError(code, f"missing or invalid {key}")
    return value


def _require_int(value: object, name: str) -> int:
    if type(value) is not int:
        raise ApprovalContractError("approval_invalid_decision", f"{name} must be an integer")
    return value


def _normalize_reviewed_pages(pages: Iterable[int], total_pages: int) -> tuple[int, ...]:
    normalized: set[int] = set()
    for page in pages:
        if type(page) is not int or page < 1 or page > total_pages:
            raise ApprovalContractError("approval_invalid_decision", f"reviewed page {page!r} outside 1..{total_pages}")
        normalized.add(page)
    return tuple(sorted(normalized))


def _parse_enum(enum_cls: Any, raw: object, name: str) -> Any:
    if not isinstance(raw, str):
        raise ApprovalContractError("approval_invalid_decision", f"invalid {name}")
    try:
        return enum_cls(raw)
    except ValueError as error:
        raise ApprovalContractError("approval_invalid_decision", f"unknown {name}: {raw!r}") from error


@dataclass(frozen=True, slots=True)
class DiffPage:
    """One bounded, deterministic page of a structured approval preview."""

    page: int
    line_start: int
    line_end: int
    lines: tuple[str, ...]
    truncated: bool = False

    def __post_init__(self) -> None:
        if type(self.page) is not int or self.page < 1:
            raise ApprovalContractError("approval_invalid_preview", "page must be >= 1")
        if type(self.line_start) is not int or self.line_start < 0:
            raise ApprovalContractError("approval_invalid_preview", "line_start must be >= 0")
        if type(self.line_end) is not int or self.line_end < self.line_start:
            raise ApprovalContractError("approval_invalid_preview", "line_end must be >= line_start")
        if not isinstance(self.truncated, bool):
            raise ApprovalContractError("approval_invalid_preview", "truncated must be bool")

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "lines": list(self.lines),
            "truncated": self.truncated,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DiffPage:
        expected = {"page", "line_start", "line_end", "lines", "truncated"}
        if not isinstance(data, Mapping) or set(data) != expected:
            raise ApprovalContractError("approval_invalid_preview", "diff page keys mismatch")
        raw_lines = data["lines"]
        if not isinstance(raw_lines, list) or not all(isinstance(line, str) for line in raw_lines):
            raise ApprovalContractError("approval_invalid_preview", "diff page lines must be strings")
        return cls(
            page=_require_int(data["page"], "page"),
            line_start=_require_int(data["line_start"], "line_start"),
            line_end=_require_int(data["line_end"], "line_end"),
            lines=tuple(raw_lines),
            truncated=data["truncated"],
        )


def paginate_lines(
    lines: Iterable[str],
    *,
    page_lines: int = DEFAULT_PAGE_LINES,
    max_lines: int = MAX_PREVIEW_LINES,
) -> tuple[tuple[DiffPage, ...], bool]:
    """Split preview lines into fixed-size pages; mark overflow as truncated (fail-closed)."""
    if type(page_lines) is not int or page_lines < 1 or type(max_lines) is not int or max_lines < 1:
        raise ApprovalContractError("approval_invalid_preview", "page_lines and max_lines must be >= 1")

    materialized = [visible(line) for line in lines]
    truncated = len(materialized) > max_lines
    bounded = materialized[:max_lines]
    if not bounded:
        return (DiffPage(page=1, line_start=0, line_end=0, lines=(), truncated=truncated),), truncated

    pages: list[DiffPage] = []
    for index in range(0, len(bounded), page_lines):
        chunk = tuple(bounded[index : index + page_lines])
        pages.append(
            DiffPage(
                page=(index // page_lines) + 1,
                line_start=index + 1,
                line_end=index + len(chunk),
                lines=chunk,
                truncated=truncated and (index + page_lines >= len(bounded)),
            )
        )
    return tuple(pages), truncated


def _prove_complete_review(
    *,
    decision_kind: DecisionKind,
    run_id: str,
    effect_id: str,
    digest_sha256: str,
    diff_pages: tuple[DiffPage, ...],
    total_pages: int,
    reviewed_pages: tuple[int, ...],
    fault: str | None,
    phase: str,
    spend_cap: str | None,
) -> bool:
    """Fail-closed proof that the full proposal identity and every page were shown cleanly."""
    if fault is not None or phase in _UNCERTAIN_PHASES:
        return False
    if not run_id or not effect_id or not is_valid_sha256(digest_sha256):
        return False
    if total_pages < 1 or len(diff_pages) != total_pages or any(page.truncated for page in diff_pages):
        return False
    if [page.page for page in diff_pages] != list(range(1, total_pages + 1)):
        return False
    if set(reviewed_pages) != set(range(1, total_pages + 1)):
        return False
    if decision_kind is DecisionKind.PAID_PROPOSAL and (not spend_cap or spend_cap == _SPEND_CAP_UNAVAILABLE):
        return False
    return True


def compute_allowed_choices(
    *,
    decision_kind: DecisionKind,
    audience: ApprovalAudience,
    edition: Edition,
    complete_review_proved: bool,
    phase: str = "proposed",
    question_choices: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Compute permitted actions strictly from authority, edition, phase, and review proof."""
    if audience is not ApprovalAudience.OWNER or phase in _UNCERTAIN_PHASES:
        return ()
    if decision_kind is DecisionKind.QUESTION:
        return tuple(c for c in question_choices if isinstance(c, str) and c) if complete_review_proved else ()

    choices: list[str] = [ApprovalChoice.DENY.value]
    if not complete_review_proved:
        return tuple(choices)
    choices.insert(0, ApprovalChoice.APPROVE.value)
    # Public edition NEVER permits standing grants. Paid proposals, provider requests,
    # and already-approved awaiting-apply effects never permit standing grants either.
    if (
        decision_kind is DecisionKind.EFFECT
        and edition is Edition.BETA
        and auto_approve_available(edition)
        and phase == "proposed"
    ):
        choices.extend((ApprovalChoice.GRANT_TOOL.value, ApprovalChoice.GRANT_ALL.value))
    return tuple(choices)


@dataclass(frozen=True, slots=True)
class ApprovalPreview:
    """Shared structured preview contract across Rex TUI, Desktop, Pill, and bridge streams."""

    decision_kind: DecisionKind
    run_id: str
    effect_id: str
    digest_sha256: str
    audience: ApprovalAudience
    edition: Edition
    scope: ApprovalScope
    target_path: str
    action_summary: str
    diff_pages: tuple[DiffPage, ...]
    total_pages: int
    reviewed_pages: tuple[int, ...]
    complete_review_proved: bool
    allowed_choices: tuple[str, ...]
    source_tool: str | None = None
    source_turn: str | None = None
    phase: str = "proposed"
    fault: str | None = None
    spend_cap: str | None = None
    question_choices: tuple[str, ...] = ()

    def page(self, page_number: int) -> DiffPage:
        if type(page_number) is not int or page_number < 1 or page_number > len(self.diff_pages):
            raise ApprovalContractError("approval_invalid_preview", f"page {page_number!r} out of range")
        return self.diff_pages[page_number - 1]

    def with_reviewed_pages(self, reviewed_pages: Iterable[int]) -> ApprovalPreview:
        """Return a preview reflecting additional reviewed pages, recomputing completeness."""
        merged = _normalize_reviewed_pages((*self.reviewed_pages, *reviewed_pages), self.total_pages)
        proved = _prove_complete_review(
            decision_kind=self.decision_kind, run_id=self.run_id, effect_id=self.effect_id,
            digest_sha256=self.digest_sha256, diff_pages=self.diff_pages, total_pages=self.total_pages,
            reviewed_pages=merged, fault=self.fault, phase=self.phase, spend_cap=self.spend_cap,
        )
        allowed = compute_allowed_choices(
            decision_kind=self.decision_kind, audience=self.audience, edition=self.edition,
            complete_review_proved=proved, phase=self.phase, question_choices=self.question_choices,
        )
        return replace(self, reviewed_pages=merged, complete_review_proved=proved, allowed_choices=allowed)

    def render_plain_text(self) -> str:
        """Human-readable structured text summary built without any fixed terminal grid."""
        digest_label = self.digest_sha256[:12] if self.digest_sha256 else "(missing)"
        header = [
            self.action_summary,
            f"Effect {self.effect_id} · Run {self.run_id} · SHA-256 {digest_label}",
            f"Target: {self.target_path} · Kind: {self.decision_kind.value} · "
            f"Pages {len(self.reviewed_pages)}/{self.total_pages}",
        ]
        if self.spend_cap:
            header.append(f"Spend cap: {self.spend_cap}")
        if self.fault:
            header.append(f"Fault: {self.fault} (approve disabled)")
        reviewed_set = set(self.reviewed_pages)
        body_lines = [line for page in self.diff_pages if page.page in reviewed_set for line in page.lines]
        if not self.complete_review_proved:
            remaining = self.total_pages - len(self.reviewed_pages)
            if remaining > 0:
                body_lines.append(f"… {remaining} unreviewed page(s) remaining · approve disabled")
            elif any(page.truncated for page in self.diff_pages):
                body_lines.append("… preview truncated · approve disabled")
        return "\n".join([*header, "", *body_lines])

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "decision_kind": self.decision_kind.value,
            "run_id": self.run_id,
            "effect_id": self.effect_id,
            "digest_sha256": self.digest_sha256,
            "audience": self.audience.value,
            "edition": self.edition.value,
            "scope": self.scope.value,
            "target_path": self.target_path,
            "action_summary": self.action_summary,
            "diff_pages": [page.to_dict() for page in self.diff_pages],
            "total_pages": self.total_pages,
            "reviewed_pages": list(self.reviewed_pages),
            "complete_review_proved": self.complete_review_proved,
            "allowed_choices": list(self.allowed_choices),
            "phase": self.phase,
        }
        for key, value in (
            ("source_tool", self.source_tool),
            ("source_turn", self.source_turn),
            ("fault", self.fault),
            ("spend_cap", self.spend_cap),
        ):
            if value is not None:
                payload[key] = value
        if self.question_choices:
            payload["question_choices"] = list(self.question_choices)
        return payload

    def to_desktop_dict(self) -> dict[str, Any]:
        """Structured wire payload plus legacy desktop compatibility fields."""
        return {
            **self.to_dict(),
            "effect": self.effect_id,
            "digest": self.digest_sha256,
            "preview": self.render_plain_text(),
            "complete": self.complete_review_proved,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ApprovalPreview:
        """Strictly decode a preview and recompute `complete_review_proved` + `allowed_choices`."""
        required = {
            "decision_kind", "run_id", "effect_id", "digest_sha256", "audience", "edition", "scope",
            "target_path", "action_summary", "diff_pages", "total_pages", "reviewed_pages",
            "complete_review_proved", "allowed_choices",
        }
        optional = {"phase", "source_tool", "source_turn", "fault", "spend_cap", "question_choices"}
        if not isinstance(data, Mapping) or not required.issubset(data) or not set(data).issubset(required | optional):
            raise ApprovalContractError("approval_invalid_preview", "unexpected or missing preview fields")
        if not isinstance(data["complete_review_proved"], bool):
            raise ApprovalContractError("approval_invalid_preview", "complete_review_proved must be bool")

        decision_kind = _parse_enum(DecisionKind, data["decision_kind"], "decision_kind")
        audience = _parse_enum(ApprovalAudience, data["audience"], "audience")
        edition = _parse_enum(Edition, data["edition"], "edition")
        scope = _parse_enum(ApprovalScope, data["scope"], "scope")
        run_id = _require_nonempty_str(data, "run_id", code="approval_invalid_preview")
        effect_id = _require_nonempty_str(data, "effect_id", code="approval_invalid_preview")
        digest_sha256, target_path, action_summary = data["digest_sha256"], data["target_path"], data["action_summary"]
        if not all(isinstance(v, str) for v in (digest_sha256, target_path, action_summary)):
            raise ApprovalContractError("approval_invalid_preview", "digest/target/summary must be str")
        if not isinstance(data["diff_pages"], list) or not isinstance(data["reviewed_pages"], list):
            raise ApprovalContractError("approval_invalid_preview", "diff_pages and reviewed_pages must be lists")
        diff_pages = tuple(DiffPage.from_dict(page) for page in data["diff_pages"])
        total_pages = _require_int(data["total_pages"], "total_pages")
        if total_pages < 1:
            raise ApprovalContractError("approval_invalid_preview", "total_pages must be >= 1")
        reviewed_pages = _normalize_reviewed_pages(data["reviewed_pages"], total_pages)
        phase = data.get("phase", "proposed")
        fault, spend_cap = data.get("fault"), data.get("spend_cap")
        raw_q = data.get("question_choices", ())
        if not isinstance(phase, str) or not phase or (fault is not None and not isinstance(fault, str)) or (
            spend_cap is not None and not isinstance(spend_cap, str)
        ) or not isinstance(raw_q, (list, tuple)) or not all(isinstance(c, str) for c in raw_q):
            raise ApprovalContractError("approval_invalid_preview", "invalid optional preview fields")
        question_choices = tuple(raw_q)

        proved = _prove_complete_review(
            decision_kind=decision_kind, run_id=run_id, effect_id=effect_id, digest_sha256=digest_sha256,
            diff_pages=diff_pages, total_pages=total_pages, reviewed_pages=reviewed_pages,
            fault=fault, phase=phase, spend_cap=spend_cap,
        )
        allowed = compute_allowed_choices(
            decision_kind=decision_kind, audience=audience, edition=edition,
            complete_review_proved=proved, phase=phase, question_choices=question_choices,
        )
        return cls(
            decision_kind=decision_kind, run_id=run_id, effect_id=effect_id, digest_sha256=digest_sha256,
            audience=audience, edition=edition, scope=scope, target_path=target_path, action_summary=action_summary,
            diff_pages=diff_pages, total_pages=total_pages, reviewed_pages=reviewed_pages,
            complete_review_proved=proved, allowed_choices=allowed,
            source_tool=data.get("source_tool") if isinstance(data.get("source_tool"), str) else None,
            source_turn=data.get("source_turn") if isinstance(data.get("source_turn"), str) else None,
            phase=phase, fault=fault, spend_cap=spend_cap, question_choices=question_choices,
        )


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """Client-submitted decision bound to an exact (run_id, effect_id, digest_sha256)."""

    decision_kind: DecisionKind
    run_id: str
    effect_id: str
    digest_sha256: str
    choice: str
    scope: ApprovalScope = ApprovalScope.ONCE
    audience: ApprovalAudience = ApprovalAudience.OWNER
    edition: Edition = Edition.BETA
    client_id: str = "desktop"
    reviewed_pages: tuple[int, ...] = ()

    @property
    def settlement_key(self) -> tuple[str, str, str]:
        return (self.run_id, self.effect_id, self.digest_sha256)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_kind": self.decision_kind.value, "run_id": self.run_id, "effect_id": self.effect_id,
            "digest_sha256": self.digest_sha256, "choice": self.choice, "scope": self.scope.value,
            "audience": self.audience.value, "edition": self.edition.value,
            "client_id": self.client_id, "reviewed_pages": list(self.reviewed_pages),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ApprovalDecision:
        required = {"decision_kind", "run_id", "effect_id", "digest_sha256", "choice"}
        optional = {"scope", "audience", "edition", "client_id", "reviewed_pages"}
        if not isinstance(data, Mapping) or not required.issubset(data) or not set(data).issubset(required | optional):
            raise ApprovalContractError("approval_invalid_decision", "unexpected or missing decision fields")
        raw_reviewed = data.get("reviewed_pages", [])
        client_id = data.get("client_id", "desktop")
        if not isinstance(raw_reviewed, list) or not all(type(p) is int and p >= 1 for p in raw_reviewed):
            raise ApprovalContractError("approval_invalid_decision", "reviewed_pages must be positive integers")
        if not isinstance(client_id, str) or not client_id:
            raise ApprovalContractError("approval_invalid_decision", "client_id must be non-empty str")
        return cls(
            decision_kind=_parse_enum(DecisionKind, data["decision_kind"], "decision_kind"),
            run_id=_require_nonempty_str(data, "run_id"),
            effect_id=_require_nonempty_str(data, "effect_id"),
            digest_sha256=data["digest_sha256"] if isinstance(data["digest_sha256"], str) else "",
            choice=_require_nonempty_str(data, "choice"),
            scope=_parse_enum(ApprovalScope, data.get("scope", ApprovalScope.ONCE.value), "scope"),
            audience=_parse_enum(ApprovalAudience, data.get("audience", ApprovalAudience.OWNER.value), "audience"),
            edition=_parse_enum(Edition, data.get("edition", Edition.BETA.value), "edition"),
            client_id=client_id,
            reviewed_pages=tuple(sorted(set(raw_reviewed))),
        )


@dataclass(frozen=True, slots=True)
class SettlementEvent:
    """Broadcast event removing a settled approval card from every connected view."""

    decision_kind: DecisionKind
    run_id: str
    effect_id: str
    digest_sha256: str
    choice: str
    scope: ApprovalScope
    outcome: SettlementOutcome
    actor: str
    client_id: str
    recorded: bool
    status: str
    settled_at_seq: int | None = None
    event: str = "approval.settled"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": self.event, "decision_kind": self.decision_kind.value, "run_id": self.run_id,
            "effect_id": self.effect_id, "digest_sha256": self.digest_sha256, "choice": self.choice,
            "scope": self.scope.value, "outcome": self.outcome.value, "actor": self.actor,
            "client_id": self.client_id, "recorded": self.recorded, "status": self.status,
        }
        if self.settled_at_seq is not None:
            payload["settled_at_seq"] = self.settled_at_seq
        return payload


def build_structured_preview(
    *,
    decision_kind: DecisionKind,
    run_id: str,
    effect_id: str,
    digest_sha256: str,
    target_path: str,
    action_summary: str,
    lines: Iterable[str],
    edition: Edition,
    audience: ApprovalAudience = ApprovalAudience.OWNER,
    scope: ApprovalScope = ApprovalScope.ONCE,
    reviewed_pages: Iterable[int] | None = None,
    page_lines: int = DEFAULT_PAGE_LINES,
    max_lines: int = MAX_PREVIEW_LINES,
    source_tool: str | None = None,
    source_turn: str | None = None,
    phase: str = "proposed",
    fault: str | None = None,
    spend_cap: str | None = None,
    question_choices: tuple[str, ...] = (),
) -> ApprovalPreview:
    """Construct a typed `ApprovalPreview` with deterministic pagination and fail-closed proof."""
    diff_pages, _ = paginate_lines(lines, page_lines=page_lines, max_lines=max_lines)
    total_pages = len(diff_pages)
    normalized_reviewed = (1,) if reviewed_pages is None else _normalize_reviewed_pages(reviewed_pages, total_pages)
    proved = _prove_complete_review(
        decision_kind=decision_kind, run_id=run_id, effect_id=effect_id, digest_sha256=digest_sha256,
        diff_pages=diff_pages, total_pages=total_pages, reviewed_pages=normalized_reviewed,
        fault=fault, phase=phase, spend_cap=spend_cap,
    )
    allowed = compute_allowed_choices(
        decision_kind=decision_kind, audience=audience, edition=edition,
        complete_review_proved=proved, phase=phase, question_choices=question_choices,
    )
    return ApprovalPreview(
        decision_kind=decision_kind, run_id=run_id, effect_id=effect_id, digest_sha256=digest_sha256,
        audience=audience, edition=edition, scope=scope, target_path=target_path, action_summary=action_summary,
        diff_pages=diff_pages, total_pages=total_pages, reviewed_pages=normalized_reviewed,
        complete_review_proved=proved, allowed_choices=allowed, source_tool=source_tool, source_turn=source_turn,
        phase=phase, fault=fault, spend_cap=spend_cap, question_choices=question_choices,
    )


def build_effect_preview(
    card: ApprovalCard,
    *,
    run_id: str,
    edition: Edition,
    audience: ApprovalAudience = ApprovalAudience.OWNER,
    reviewed_pages: Iterable[int] | None = None,
    page_lines: int = DEFAULT_PAGE_LINES,
    max_lines: int = MAX_PREVIEW_LINES,
) -> ApprovalPreview:
    """Convert an `ApprovalCard` from the daemon into a structured `ApprovalPreview`."""
    kind = DecisionKind.PAID_PROPOSAL if card.source_action == _HILLCLIMB_LAUNCH else DecisionKind.EFFECT
    target = effect_target_label(card.path) or card.path
    return build_structured_preview(
        decision_kind=kind, run_id=run_id, effect_id=card.effect, digest_sha256=card.digest,
        target_path=visible(target), action_summary=visible(card.summary), lines=card.body(),
        edition=edition, audience=audience, scope=ApprovalScope.ONCE, reviewed_pages=reviewed_pages,
        page_lines=page_lines, max_lines=max_lines, source_tool=card.tool, source_turn=card.source_turn,
        phase=card.phase, fault=card.fault.value if card.fault is not None else None, spend_cap=card.spend_cap,
    )


def build_question_preview(
    *,
    run_id: str,
    question_id: str,
    digest_sha256: str,
    prompt: str,
    consequence: str,
    choices: Iterable[str],
    edition: Edition,
    audience: ApprovalAudience = ApprovalAudience.OWNER,
    reviewed_pages: Iterable[int] | None = None,
) -> ApprovalPreview:
    """Build a structured preview for a human question decision."""
    offered = tuple(c for c in choices if isinstance(c, str) and c)
    lines = [prompt, *((f"Consequence: {consequence}",) if consequence else ()), "Choices: " + ", ".join(offered)]
    return build_structured_preview(
        decision_kind=DecisionKind.QUESTION, run_id=run_id, effect_id=question_id, digest_sha256=digest_sha256,
        target_path=f"question:{question_id}", action_summary=visible(prompt), lines=lines,
        edition=edition, audience=audience, scope=ApprovalScope.ONCE,
        reviewed_pages=reviewed_pages, question_choices=offered,
    )


class ApprovalCoordinator:
    """Thread-safe single-settlement guard and cross-client settlement broadcaster."""

    def __init__(self, *, max_settled: int = MAX_SETTLED_CACHE) -> None:
        if type(max_settled) is not int or max_settled < 1:
            raise ValueError("max_settled must be >= 1")
        self._max_settled = max_settled
        self._lock = threading.Lock()
        self._in_flight: set[tuple[str, str, str]] = set()
        self._settled: OrderedDict[tuple[str, str, str], SettlementEvent] = OrderedDict()
        self._listeners: dict[str, Callable[[SettlementEvent], None]] = {}
        self.listener_errors: list[tuple[str, str]] = []

    def subscribe(self, listener_id: str, callback: Callable[[SettlementEvent], None]) -> None:
        if not listener_id:
            raise ValueError("listener_id must be non-empty")
        with self._lock:
            self._listeners[listener_id] = callback

    def unsubscribe(self, listener_id: str) -> None:
        with self._lock:
            self._listeners.pop(listener_id, None)

    def settled_event(self, run_id: str, effect_id: str, digest_sha256: str) -> SettlementEvent | None:
        with self._lock:
            return self._settled.get((run_id, effect_id, digest_sha256))

    def validate_decision(self, preview: ApprovalPreview, decision: ApprovalDecision) -> ApprovalPreview:
        """Fail-closed validation of DECISION against PREVIEW; returns effective preview."""
        if preview.audience is not ApprovalAudience.OWNER or decision.audience is not ApprovalAudience.OWNER:
            raise ApprovalContractError("approval_audience_forbidden", "only the local owner may decide")
        if preview.decision_kind is not decision.decision_kind or (preview.run_id, preview.effect_id) != (
            decision.run_id, decision.effect_id
        ):
            raise ApprovalContractError("approval_changed", "preview identity does not match decision")
        if not is_valid_sha256(decision.digest_sha256):
            raise ApprovalContractError("approval_digest_required", "valid 64-hex sha256 digest required")
        if preview.digest_sha256 != decision.digest_sha256:
            raise ApprovalContractError("approval_changed", "content digest changed since preview")

        is_standing = decision.scope is not ApprovalScope.ONCE or decision.choice in _STANDING_GRANT_CHOICES
        if (decision.choice == ApprovalChoice.GRANT_TOOL.value and decision.scope is not ApprovalScope.TOOL) or (
            decision.choice == ApprovalChoice.GRANT_ALL.value and decision.scope is not ApprovalScope.ALL
        ) or (decision.choice == ApprovalChoice.DENY.value and decision.scope is not ApprovalScope.ONCE):
            raise ApprovalContractError("approval_invalid_decision", "choice and scope combination invalid")
        if is_standing and (
            preview.edition is Edition.PUBLIC
            or decision.edition is Edition.PUBLIC
            or not auto_approve_available(preview.edition)
            or not auto_approve_available(decision.edition)
            or preview.decision_kind is not DecisionKind.EFFECT
        ):
            raise ApprovalContractError(
                "standing_grant_forbidden",
                "standing grants are refused in public edition and for non-effect decisions",
            )

        effective = preview.with_reviewed_pages(decision.reviewed_pages) if decision.reviewed_pages else preview
        if (decision.choice in _APPROVING_CHOICES or decision.decision_kind is DecisionKind.QUESTION) and (
            not effective.complete_review_proved
        ):
            raise ApprovalContractError(
                "approval_preview_incomplete",
                "complete review of all pages and valid digest must be proved before approving",
            )
        if decision.choice not in effective.allowed_choices:
            raise ApprovalContractError("approval_choice_disallowed", f"choice {decision.choice!r} disallowed")
        return effective

    def settle(
        self,
        client: Any,
        preview: ApprovalPreview,
        decision: ApprovalDecision,
        *,
        executor: Callable[[Any, ApprovalPreview, ApprovalDecision], SettlementEvent] | None = None,
    ) -> SettlementEvent:
        """Atomically claim and settle one decision, then broadcast `approval.settled`."""
        effective = self.validate_decision(preview, decision)
        key = decision.settlement_key

        with self._lock:
            if key in self._settled or key in self._in_flight:
                raise ApprovalContractError(
                    "approval_already_settled",
                    f"decision {decision.effect_id} ({decision.digest_sha256[:12]}) is already settled",
                )
            self._in_flight.add(key)

        try:
            event = (
                executor(client, effective, decision)
                if executor is not None
                else _execute_native_effect(client, effective, decision)
            )
        except ApprovalStale as error:
            with self._lock:
                self._in_flight.discard(key)
            raise ApprovalContractError("approval_changed", str(error)) from error
        except ApprovalFailed as error:
            with self._lock:
                self._in_flight.discard(key)
            if error.uncertain:
                return SettlementEvent(
                    decision_kind=effective.decision_kind, run_id=effective.run_id, effect_id=effective.effect_id,
                    digest_sha256=effective.digest_sha256, choice=decision.choice, scope=decision.scope,
                    outcome=SettlementOutcome.DELIVERY_UNCERTAIN, actor=OWNER, client_id=decision.client_id,
                    recorded=False, status=str(error), settled_at_seq=error.cursor,
                )
            raise ApprovalContractError(error.code or "approval_failed", str(error)) from error
        except BaseException:
            with self._lock:
                self._in_flight.discard(key)
            raise

        with self._lock:
            self._in_flight.discard(key)
            if event.outcome is not SettlementOutcome.DELIVERY_UNCERTAIN:
                self._settled[key] = event
                self._settled.move_to_end(key)
                while len(self._settled) > self._max_settled:
                    self._settled.popitem(last=False)
            listeners = list(self._listeners.items())

        if event.outcome is not SettlementOutcome.DELIVERY_UNCERTAIN:
            for listener_id, callback in listeners:
                try:
                    callback(event)
                except Exception as error:
                    with self._lock:
                        self.listener_errors.append((listener_id, f"{type(error).__name__}: {error}"))
                        if len(self.listener_errors) > 64:
                            self.listener_errors = self.listener_errors[-64:]
        return event


def _execute_native_effect(client: Any, preview: ApprovalPreview, decision: ApprovalDecision) -> SettlementEvent:
    """Execute a validated native effect/paid-proposal decision against the daemon."""
    if decision.choice == ApprovalChoice.DENY.value:
        status = deny(client, preview.effect_id, preview.digest_sha256)
        return SettlementEvent(
            decision_kind=preview.decision_kind, run_id=preview.run_id, effect_id=preview.effect_id,
            digest_sha256=preview.digest_sha256, choice=decision.choice, scope=ApprovalScope.ONCE,
            outcome=SettlementOutcome.DENIED, actor=OWNER, client_id=decision.client_id,
            recorded=status == decided_message("Denied", preview.target_path), status=status,
        )

    outcome = approve_with_receipt(client, preview.effect_id, preview.digest_sha256, decision.scope)
    receipt = outcome.receipt
    if receipt is not None and receipt.delivery_state == DeliveryState.DELIVERY_UNCERTAIN.value:
        return SettlementEvent(
            decision_kind=preview.decision_kind, run_id=preview.run_id, effect_id=preview.effect_id,
            digest_sha256=preview.digest_sha256, choice=decision.choice, scope=decision.scope,
            outcome=SettlementOutcome.DELIVERY_UNCERTAIN, actor=OWNER, client_id=decision.client_id,
            recorded=False, status=outcome.message, settled_at_seq=receipt.seq,
        )
    return SettlementEvent(
        decision_kind=preview.decision_kind, run_id=preview.run_id, effect_id=preview.effect_id,
        digest_sha256=preview.digest_sha256, choice=decision.choice, scope=decision.scope,
        outcome=SettlementOutcome.APPROVED, actor=OWNER, client_id=decision.client_id,
        recorded=outcome.message == decided_message("Approved", preview.target_path),
        status=outcome.message, settled_at_seq=receipt.seq if receipt is not None else None,
    )
