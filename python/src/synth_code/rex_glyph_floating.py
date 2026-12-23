"""Glyph floating-panel controller and plain-text fallback cards over Rex.

Builds comparison and pending-question floating panels on top of ``rex_layers`` and
``rex_client_ops`` with:
- immutable evidence identities (never keyed by row index or screen coordinates),
- deterministic plain-text fallback cards (with mismatched-seed warnings and
  regressed-case retention),
- idempotent, non-focus-stealing native floating layers where the server lists their methods,
- job-preserving dismiss/reopen via ``session.detach_block`` / ``session.move_block`` /
  ``session.float_block``,
- strict label resolution via ``target.resolve``,
- a plain-text card where the server lists no floating layers.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Final

from .cells import sanitize_text
from .limits import LIMITS
from .rex_client_ops import (
    RexApiCaller as RexClientApiCaller,
)
from .rex_client_ops import (
    call_rex_api,
    close_block_undoable,
    reverse_focus_history,
    undo_last_close,
)
from .rex_layers import (
    Bounds,
    LayerState,
    ResolvedTarget,
    RevisionResult,
    RexLayerClient,
    RexLayerValidationError,
    RexUnsupportedCapabilityError,
    SplitDirection,
    SplitSide,
    TargetKind,
    compute_layer_idempotency_key,
    validate_block_label,
)

__all__ = [
    "DEFAULT_GLYPH_PANEL_BOUNDS",
    "GLYPH_PANEL_LABEL_PREFIX",
    "ComparisonCard",
    "EvidenceIdentity",
    "FailingCase",
    "FallbackMode",
    "GlyphFloatingPanelController",
    "GlyphPanelDismissResult",
    "GlyphPanelHandle",
    "GlyphPanelReopenResult",
    "MetricDelta",
    "PanelKind",
    "PanelState",
    "QuestionCard",
    "QuestionChoice",
    "build_glyph_panel_label",
    "compute_content_sha256",
    "render_comparison_card_text",
    "render_question_card_text",
]

DEFAULT_GLYPH_PANEL_BOUNDS: Final[Bounds] = Bounds(0.52, 0.04, 0.45, 0.88)
GLYPH_PANEL_LABEL_PREFIX: Final[str] = "synth-glyph"

_MAX_IDENTITY_CHARS: Final[int] = LIMITS.plugin_host_identity_chars_max
_MAX_LABEL_CHARS: Final[int] = LIMITS.rex_pick_choice_chars_max
_SHORT_SHA_CHARS: Final[int] = LIMITS.approval_hash_chars_shown
_MAX_CHOICES: Final[int] = LIMITS.rex_pick_choices_max
_DEFAULT_UNDOABLE_CLOSE_SECS: Final[int] = LIMITS.rex_artifacts_copy_timeout_seconds
_DEFAULT_TIMEOUT_SECONDS: Final[float] = float(LIMITS.rex_view_cli_timeout_seconds)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_EPHEMERAL_POSITION_ID_RE = re.compile(
    r"^(?:\d+|row[:#_-]?\d+|\(\s*\d+\s*,\s*\d+\s*\)|\d+\s*,\s*\d+|x=\d+[,;]y=\d+)$",
    re.IGNORECASE,
)


class PanelKind(StrEnum):
    """Supported Glyph floating panel kinds."""

    COMPARISON = "comparison"
    QUESTION = "question"


class PanelState(StrEnum):
    """Lifecycle state tracked for a Glyph panel handle."""

    FLOATING = "floating"
    MINIMIZED = "minimized"
    DETACHED = "detached"
    DOCKED = "docked"
    CLOSED = "closed"
    FALLBACK_TEXT = "fallback_text"


class FallbackMode(StrEnum):
    """Rendering transport selected for a Glyph panel."""

    NATIVE = "native"
    TEXT = "text"


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def _validate_identity_field(value: object, field_name: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{field_name} must be a non-empty string (got {type(value).__name__}).")
    if not value or any(ch.isspace() for ch in value) or _has_control_chars(value):
        raise ValueError(f"{field_name} must be non-empty without whitespace or control characters.")
    if len(value) > _MAX_IDENTITY_CHARS:
        raise ValueError(f"{field_name} exceeds {_MAX_IDENTITY_CHARS} characters.")
    return value


def _validate_display_text(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str:
        raise ValueError(f"{field_name} must be a string (got {type(value).__name__}).")
    cleaned = sanitize_text(value).strip()
    if not allow_empty and not cleaned:
        raise ValueError(f"{field_name} must not be empty.")
    return cleaned


def _validate_optional_finite_number(value: object, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a finite number or None.")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite.")
    return numeric


def compute_content_sha256(payload: Any) -> str:
    """Compute a deterministic lowercase SHA-256 hex digest for card or evidence payloads."""
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class EvidenceIdentity:
    """Immutable semantic identity for a Glyph comparison or question panel.

    Keyed by workspace, run, semantic item ID, revision, content digest, and panel
    kind — never by row index or screen coordinate.
    """

    workspace_id: str
    run_id: str
    item_id: str
    revision: str
    content_sha256: str
    kind: PanelKind

    def __post_init__(self) -> None:
        _validate_identity_field(self.workspace_id, "workspace_id")
        _validate_identity_field(self.run_id, "run_id")
        item = _validate_identity_field(self.item_id, "item_id")
        if _EPHEMERAL_POSITION_ID_RE.fullmatch(item):
            raise ValueError(
                "item_id must be a stable semantic identifier, not a row number or screen coordinate."
            )
        _validate_identity_field(self.revision, "revision")
        if type(self.content_sha256) is not str or not _SHA256_HEX_RE.fullmatch(
            self.content_sha256
        ):
            raise ValueError("content_sha256 must be a 64-character lowercase hexadecimal digest.")
        if isinstance(self.kind, PanelKind):
            normalized_kind = self.kind
        elif type(self.kind) is str and self.kind in {
            PanelKind.COMPARISON.value,
            PanelKind.QUESTION.value,
        }:
            normalized_kind = PanelKind(self.kind)
        else:
            raise ValueError(
                f"kind must be 'comparison' or 'question' (got {self.kind!r})."
            )
        object.__setattr__(self, "kind", normalized_kind)

    @property
    def short_sha256(self) -> str:
        return self.content_sha256[:_SHORT_SHA_CHARS]

    def block_label(self) -> str:
        """Return the deterministic Rex block label for this evidence identity."""
        return build_glyph_panel_label(self)

    def canonical_key(self) -> str:
        """Return a deterministic canonical JSON string over all identity fields."""
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def to_dict(self) -> dict[str, str]:
        return {
            "workspace_id": self.workspace_id,
            "run_id": self.run_id,
            "item_id": self.item_id,
            "revision": self.revision,
            "content_sha256": self.content_sha256,
            "kind": self.kind.value,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EvidenceIdentity:
        if not isinstance(raw, Mapping):
            raise TypeError("EvidenceIdentity payload must be a mapping.")
        required = {"workspace_id", "run_id", "item_id", "revision", "content_sha256", "kind"}
        missing = sorted(required - set(raw.keys()))
        if missing:
            raise ValueError(f"EvidenceIdentity missing required fields: {', '.join(missing)}.")
        extra = sorted(set(raw.keys()) - required)
        if extra:
            raise ValueError(f"EvidenceIdentity received unknown fields: {', '.join(extra)}.")
        return cls(
            workspace_id=raw["workspace_id"],
            run_id=raw["run_id"],
            item_id=raw["item_id"],
            revision=raw["revision"],
            content_sha256=raw["content_sha256"],
            kind=raw["kind"],
        )


def build_glyph_panel_label(evidence: EvidenceIdentity) -> str:
    """Build deterministic block label ``synth-glyph:<kind>:<run_id>:<item_id>`` <= 128 chars."""
    if not isinstance(evidence, EvidenceIdentity):
        raise TypeError("evidence must be an EvidenceIdentity instance.")
    prefix = f"{GLYPH_PANEL_LABEL_PREFIX}:{evidence.kind.value}:"
    body = f"{evidence.run_id}:{evidence.item_id}"
    full = f"{prefix}{body}"
    if len(full) <= _MAX_LABEL_CHARS:
        return validate_block_label(full, stage="glyph_label")
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:_SHORT_SHA_CHARS]
    budget = _MAX_LABEL_CHARS - len(prefix) - len(digest) - 1
    trimmed_body = body[:budget].rstrip(":")
    compact = f"{prefix}{trimmed_body}:{digest}"
    return validate_block_label(compact, stage="glyph_label")


@dataclass(frozen=True, slots=True)
class MetricDelta:
    """Single baseline vs candidate metric delta for a comparison card."""

    label: str
    baseline: float | int | None
    candidate: float | int | None
    unit: str = ""
    delta: float | None = None
    higher_is_better: bool = True

    def __post_init__(self) -> None:
        cleaned_label = _validate_display_text(self.label, "metric.label")
        cleaned_unit = _validate_display_text(self.unit, "metric.unit", allow_empty=True)
        base = _validate_optional_finite_number(self.baseline, "metric.baseline")
        cand = _validate_optional_finite_number(self.candidate, "metric.candidate")
        explicit_delta = _validate_optional_finite_number(self.delta, "metric.delta")
        if type(self.higher_is_better) is not bool:
            raise ValueError("metric.higher_is_better must be a boolean.")
        object.__setattr__(self, "label", cleaned_label)
        object.__setattr__(self, "unit", cleaned_unit)
        object.__setattr__(self, "baseline", base)
        object.__setattr__(self, "candidate", cand)
        object.__setattr__(self, "delta", explicit_delta)

    @property
    def computed_delta(self) -> float | None:
        if self.delta is not None:
            return self.delta
        if self.baseline is not None and self.candidate is not None:
            return float(self.candidate) - float(self.baseline)
        return None

    @property
    def is_regression(self) -> bool:
        change = self.computed_delta
        if change is None or change == 0.0:
            return False
        return change < 0.0 if self.higher_is_better else change > 0.0


@dataclass(frozen=True, slots=True)
class FailingCase:
    """Failing or regressed case retained on a comparison card."""

    case_id: str
    summary: str
    baseline_outcome: str | None = None
    candidate_outcome: str | None = None
    regressed: bool = True

    def __post_init__(self) -> None:
        cleaned_id = _validate_display_text(self.case_id, "failing_case.case_id")
        cleaned_summary = _validate_display_text(self.summary, "failing_case.summary")
        base_out = (
            _validate_display_text(self.baseline_outcome, "failing_case.baseline_outcome")
            if self.baseline_outcome is not None
            else None
        )
        cand_out = (
            _validate_display_text(self.candidate_outcome, "failing_case.candidate_outcome")
            if self.candidate_outcome is not None
            else None
        )
        if type(self.regressed) is not bool:
            raise ValueError("failing_case.regressed must be a boolean.")
        object.__setattr__(self, "case_id", cleaned_id)
        object.__setattr__(self, "summary", cleaned_summary)
        object.__setattr__(self, "baseline_outcome", base_out)
        object.__setattr__(self, "candidate_outcome", cand_out)


@dataclass(frozen=True, slots=True)
class ComparisonCard:
    """Compact baseline-vs-candidate comparison card backed by immutable evidence."""

    evidence: EvidenceIdentity
    title: str
    baseline_label: str
    candidate_label: str
    deltas: tuple[MetricDelta, ...]
    first_failing_case: FailingCase | None = None
    regressed_cases: tuple[FailingCase, ...] = ()
    baseline_seed: str | int | None = None
    candidate_seed: str | int | None = None
    seeds_matched: bool | None = None
    cost_usd: float | None = None
    status: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.evidence, EvidenceIdentity):
            raise TypeError("comparison card requires an EvidenceIdentity.")
        if self.evidence.kind is not PanelKind.COMPARISON:
            raise ValueError("ComparisonCard evidence.kind must be 'comparison'.")
        title = _validate_display_text(self.title, "comparison.title")
        baseline = _validate_display_text(self.baseline_label, "comparison.baseline_label")
        candidate = _validate_display_text(self.candidate_label, "comparison.candidate_label")
        deltas_tuple = tuple(self.deltas)
        if not deltas_tuple or not all(isinstance(d, MetricDelta) for d in deltas_tuple):
            raise ValueError("comparison.deltas must contain at least one MetricDelta.")
        regressed_tuple = tuple(self.regressed_cases)
        if not all(isinstance(item, FailingCase) for item in regressed_tuple):
            raise ValueError("comparison.regressed_cases must contain FailingCase instances.")
        if self.first_failing_case is not None and not isinstance(
            self.first_failing_case, FailingCase
        ):
            raise ValueError("comparison.first_failing_case must be a FailingCase or None.")
        if self.seeds_matched is not None and type(self.seeds_matched) is not bool:
            raise ValueError("comparison.seeds_matched must be a boolean or None.")
        cost = _validate_optional_finite_number(self.cost_usd, "comparison.cost_usd")
        if cost is not None and cost < 0.0:
            raise ValueError("comparison.cost_usd must be non-negative.")
        status = (
            _validate_display_text(self.status, "comparison.status")
            if self.status is not None
            else None
        )
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "baseline_label", baseline)
        object.__setattr__(self, "candidate_label", candidate)
        object.__setattr__(self, "deltas", deltas_tuple)
        object.__setattr__(self, "regressed_cases", regressed_tuple)
        object.__setattr__(self, "cost_usd", cost)
        object.__setattr__(self, "status", status)

    @property
    def has_seed_mismatch(self) -> bool:
        if self.seeds_matched is False:
            return True
        if self.baseline_seed is not None and self.candidate_seed is not None:
            return str(self.baseline_seed) != str(self.candidate_seed)
        return False

    @property
    def effective_first_failing_case(self) -> FailingCase | None:
        if self.first_failing_case is not None:
            return self.first_failing_case
        return self.regressed_cases[0] if self.regressed_cases else None

    @property
    def retained_regressed_cases(self) -> tuple[FailingCase, ...]:
        retained: list[FailingCase] = []
        seen_ids: set[str] = set()
        if self.first_failing_case is not None and self.first_failing_case.regressed:
            retained.append(self.first_failing_case)
            seen_ids.add(self.first_failing_case.case_id)
        for item in self.regressed_cases:
            if item.regressed and item.case_id not in seen_ids:
                retained.append(item)
                seen_ids.add(item.case_id)
        return tuple(retained)


@dataclass(frozen=True, slots=True)
class QuestionChoice:
    """One selectable option on a pending question card."""

    choice_id: str
    label: str
    detail: str = ""
    recommended: bool = False

    def __post_init__(self) -> None:
        cid = _validate_identity_field(self.choice_id, "choice.choice_id")
        label = _validate_display_text(self.label, "choice.label")
        detail = _validate_display_text(self.detail, "choice.detail", allow_empty=True)
        if type(self.recommended) is not bool:
            raise ValueError("choice.recommended must be a boolean.")
        object.__setattr__(self, "choice_id", cid)
        object.__setattr__(self, "label", label)
        object.__setattr__(self, "detail", detail)


@dataclass(frozen=True, slots=True)
class QuestionCard:
    """Compact pending-question card backed by immutable evidence."""

    evidence: EvidenceIdentity
    title: str
    prompt: str
    choices: tuple[QuestionChoice, ...]
    cost_usd: float | None = None
    urgency: str = "decision_needed"
    context_note: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.evidence, EvidenceIdentity):
            raise TypeError("question card requires an EvidenceIdentity.")
        if self.evidence.kind is not PanelKind.QUESTION:
            raise ValueError("QuestionCard evidence.kind must be 'question'.")
        title = _validate_display_text(self.title, "question.title")
        prompt = _validate_display_text(self.prompt, "question.prompt")
        choices_tuple = tuple(self.choices)
        if not choices_tuple or len(choices_tuple) > _MAX_CHOICES:
            raise ValueError(f"question.choices must contain 1..{_MAX_CHOICES} QuestionChoice items.")
        if not all(isinstance(item, QuestionChoice) for item in choices_tuple):
            raise ValueError("question.choices must contain QuestionChoice instances.")
        if len({item.choice_id for item in choices_tuple}) != len(choices_tuple):
            raise ValueError("question.choices must have unique choice_id values.")
        cost = _validate_optional_finite_number(self.cost_usd, "question.cost_usd")
        if cost is not None and cost < 0.0:
            raise ValueError("question.cost_usd must be non-negative.")
        urgency = _validate_display_text(self.urgency, "question.urgency")
        context = (
            _validate_display_text(self.context_note, "question.context_note")
            if self.context_note is not None
            else None
        )
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "prompt", prompt)
        object.__setattr__(self, "choices", choices_tuple)
        object.__setattr__(self, "cost_usd", cost)
        object.__setattr__(self, "urgency", urgency)
        object.__setattr__(self, "context_note", context)


def _format_metric_value(value: float | None, unit: str) -> str:
    if value is None:
        return "unavailable"
    formatted = f"{value:g}"
    return f"{formatted} {unit}" if unit else formatted


def _format_signed_delta(value: float | None, unit: str) -> str:
    if value is None:
        return "unavailable"
    sign = "+" if value > 0 else "-" if value < 0 else ""
    formatted = f"{sign}{abs(value):g}"
    return f"{formatted} {unit}" if unit else formatted


def _format_cost_usd(cost_usd: float | None) -> str:
    if cost_usd is None:
        return "unavailable"
    if cost_usd == 0.0:
        return "$0.00"
    if abs(cost_usd) < 0.01:
        return f"${cost_usd:.4f}"
    return f"${cost_usd:.2f}"


def _format_evidence_footer(evidence: EvidenceIdentity) -> str:
    return (
        f"Evidence: workspace={evidence.workspace_id} "
        f"run={evidence.run_id} "
        f"item={evidence.item_id} "
        f"rev={evidence.revision} "
        f"sha256={evidence.short_sha256}"
    )


def render_comparison_card_text(card: ComparisonCard) -> str:
    """Render a deterministic, ANSI-free plain-text fallback comparison card (SUB-263)."""
    if not isinstance(card, ComparisonCard):
        raise TypeError("card must be a ComparisonCard instance.")

    header = f"[comparison] {card.title}"
    if card.status:
        header = f"{header} | {card.status}"

    lines: list[str] = [
        header,
        f"Baseline: {card.baseline_label} | Candidate: {card.candidate_label}",
    ]

    if card.has_seed_mismatch:
        base_seed = "unknown" if card.baseline_seed is None else sanitize_text(str(card.baseline_seed))
        cand_seed = "unknown" if card.candidate_seed is None else sanitize_text(str(card.candidate_seed))
        lines.append(
            f"WARNING: Mismatched seeds (baseline={base_seed}, candidate={cand_seed}) "
            "- comparison may be incomparable"
        )

    lines.append("Deltas:")
    for item in card.deltas:
        base_txt = _format_metric_value(item.baseline, item.unit)
        cand_txt = _format_metric_value(item.candidate, item.unit)
        delta_txt = _format_signed_delta(item.computed_delta, item.unit)
        marker = " [regression]" if item.is_regression else ""
        lines.append(f"  - {item.label}: {base_txt} -> {cand_txt} (delta {delta_txt}){marker}")

    first_fail = card.effective_first_failing_case
    if first_fail is not None:
        outcome_parts: list[str] = []
        if first_fail.baseline_outcome is not None:
            outcome_parts.append(f"baseline={first_fail.baseline_outcome}")
        if first_fail.candidate_outcome is not None:
            outcome_parts.append(f"candidate={first_fail.candidate_outcome}")
        outcome_suffix = f" ({', '.join(outcome_parts)})" if outcome_parts else ""
        lines.append(
            f"First failing case: {first_fail.case_id} - {first_fail.summary}{outcome_suffix}"
        )

    retained = card.retained_regressed_cases
    if retained:
        ids_csv = ", ".join(item.case_id for item in retained)
        lines.append(f"Regressed cases retained ({len(retained)}): {ids_csv}")
        for item in retained:
            if first_fail is not None and item.case_id == first_fail.case_id:
                continue
            lines.append(f"  - regressed {item.case_id}: {item.summary}")

    lines.append(f"Cost to date: {_format_cost_usd(card.cost_usd)}")
    lines.append(_format_evidence_footer(card.evidence))
    return "\n".join(lines)


def render_question_card_text(card: QuestionCard) -> str:
    """Render a deterministic, ANSI-free plain-text fallback pending-question card (SUB-263)."""
    if not isinstance(card, QuestionCard):
        raise TypeError("card must be a QuestionCard instance.")

    lines: list[str] = [
        f"[question] {card.title} ({card.urgency})",
        f"Question: {card.prompt}",
    ]
    if card.context_note is not None:
        lines.append(f"Context: {card.context_note}")

    lines.append("Choices:")
    for idx, choice in enumerate(card.choices, start=1):
        rec = " (recommended)" if choice.recommended else ""
        detail = f" - {choice.detail}" if choice.detail else ""
        lines.append(f"  {idx}. [{choice.choice_id}] {choice.label}{rec}{detail}")

    lines.append(f"Cost to date: {_format_cost_usd(card.cost_usd)}")
    lines.append(_format_evidence_footer(card.evidence))
    return "\n".join(lines)


def _render_generic_fallback_text(evidence: EvidenceIdentity, label: str, reason: str) -> str:
    return "\n".join(
        [
            f"[{evidence.kind.value}] {label}",
            f"Fallback: plain text ({sanitize_text(reason)})",
            _format_evidence_footer(evidence),
        ]
    )


@dataclass(frozen=True, slots=True)
class GlyphPanelHandle:
    """Handle describing a native floating Glyph panel or its plain-text card."""

    session_id: str
    evidence: EvidenceIdentity
    label: str
    bounds: Bounds
    idempotency_key: str
    fallback_mode: FallbackMode
    state: PanelState
    block_id: str | None = None
    layer_id: str | None = None
    revision: int | None = None
    attempts: int = 1
    fallback_text: str | None = None
    fallback_reason: str | None = None
    api_revision: int | None = None

    @property
    def is_native(self) -> bool:
        return self.fallback_mode is FallbackMode.NATIVE

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "evidence": self.evidence.to_dict(),
            "label": self.label,
            "bounds": self.bounds.to_list(),
            "idempotency_key": self.idempotency_key,
            "fallback_mode": self.fallback_mode.value,
            "state": self.state.value,
            "attempts": self.attempts,
        }
        if self.block_id is not None:
            payload["block_id"] = self.block_id
        if self.layer_id is not None:
            payload["layer_id"] = self.layer_id
        if self.revision is not None:
            payload["revision"] = self.revision
        if self.fallback_text is not None:
            payload["fallback_text"] = self.fallback_text
        if self.fallback_reason is not None:
            payload["fallback_reason"] = self.fallback_reason
        if self.api_revision is not None:
            payload["api_revision"] = self.api_revision
        return payload


@dataclass(frozen=True, slots=True)
class GlyphPanelDismissResult:
    """Result of dismissing a floating panel while preserving its underlying process."""

    session_id: str
    block_id: str
    revision: int
    placement: str = "detached"
    label: str | None = None
    evidence: EvidenceIdentity | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "session_id": self.session_id,
            "block_id": self.block_id,
            "revision": self.revision,
            "placement": self.placement,
        }
        if self.label is not None:
            out["label"] = self.label
        if self.evidence is not None:
            out["evidence"] = self.evidence.to_dict()
        return out


@dataclass(frozen=True, slots=True)
class GlyphPanelReopenResult:
    """Result of reopening a detached Glyph panel into a split or floating layer."""

    session_id: str
    block_id: str
    created_split_id: str
    revision: int
    layer_id: str | None = None
    bounds: Bounds | None = None
    label: str | None = None
    evidence: EvidenceIdentity | None = None
    placement: str = "placed"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "session_id": self.session_id,
            "block_id": self.block_id,
            "created_split_id": self.created_split_id,
            "revision": self.revision,
            "placement": self.placement,
        }
        if self.layer_id is not None:
            out["layer_id"] = self.layer_id
        if self.bounds is not None:
            out["bounds"] = self.bounds.to_list()
        if self.label is not None:
            out["label"] = self.label
        if self.evidence is not None:
            out["evidence"] = self.evidence.to_dict()
        return out


class GlyphFloatingPanelController:
    """Shared comparison & question floating-panel controller on Rex."""

    def __init__(
        self,
        *,
        layer_client: RexLayerClient | None = None,
        server: str | None = None,
        rex_bin: str = "rex",
        client_id: str | None = None,
        ops_caller: RexClientApiCaller | None = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._server = server
        self._rex_bin = rex_bin
        self._client_id = client_id
        self._ops_caller = ops_caller
        self._timeout_seconds = float(timeout_seconds)
        self.layer_client = (
            layer_client
            if layer_client is not None
            else RexLayerClient(
                server=server,
                rex_bin=rex_bin,
                timeout_seconds=self._timeout_seconds,
                environ=environ,
            )
        )
        self._panels_by_block: dict[str, GlyphPanelHandle] = {}

    def _effective_ops_caller(self) -> RexClientApiCaller | None:
        if self._ops_caller is not None:
            return self._ops_caller
        if self._rex_bin == "rex":
            return None

        def _caller(method: str, params: Mapping[str, Any] | None) -> Mapping[str, Any]:
            session = None
            if isinstance(params, Mapping):
                raw_sid = params.get("session_id")
                if isinstance(raw_sid, str) and raw_sid.startswith("session:"):
                    session = raw_sid
            return call_rex_api(
                method,
                params,
                server=self._server,
                client=self._client_id,
                session=session,
                timeout=self._timeout_seconds,
                rex_bin=self._rex_bin,
            )

        return _caller

    def get_panel(self, block_id: str) -> GlyphPanelHandle | None:
        """Return the tracked handle for ``block_id`` if opened through this controller."""
        return self._panels_by_block.get(block_id)

    def evidence_for_block(self, block_id: str) -> EvidenceIdentity | None:
        """Return the immutable ``EvidenceIdentity`` bound to ``block_id``, if tracked."""
        handle = self._panels_by_block.get(block_id)
        return handle.evidence if handle is not None else None

    def _find_by_layer_id(self, layer_id: str) -> GlyphPanelHandle | None:
        for handle in self._panels_by_block.values():
            if handle.layer_id == layer_id:
                return handle
        return None

    def open_panel(
        self,
        session_id: str,
        evidence: EvidenceIdentity,
        *,
        command: Sequence[str],
        bounds: Bounds | Sequence[float] | Mapping[str, float] = DEFAULT_GLYPH_PANEL_BOUNDS,
        operation_id: str | None = None,
        focus: bool = False,
        window_id: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str | int | float | bool | None] | None = None,
        keep_open: bool | None = True,
        card: ComparisonCard | QuestionCard | None = None,
        check_capability: bool = True,
    ) -> GlyphPanelHandle:
        """Open a floating Glyph panel without stealing focus, or return its plain-text card where the server has no layers."""
        if not isinstance(evidence, EvidenceIdentity):
            raise RexLayerValidationError(
                "invalid_evidence",
                "glyph.open_panel",
                "evidence must be an EvidenceIdentity instance.",
            )
        if card is not None:
            if not isinstance(card, (ComparisonCard, QuestionCard)):
                raise RexLayerValidationError(
                    "invalid_card",
                    "glyph.open_panel",
                    "card must be a ComparisonCard or QuestionCard.",
                )
            if card.evidence != evidence:
                raise RexLayerValidationError(
                    "evidence_mismatch",
                    "glyph.open_panel",
                    "card.evidence must match the supplied evidence identity.",
                )
        if not isinstance(focus, bool):
            raise RexLayerValidationError(
                "invalid_focus",
                "glyph.open_panel",
                "focus must be a boolean.",
            )

        valid_bounds = Bounds.from_any(bounds)
        label = build_glyph_panel_label(evidence)
        resolved_op = (
            operation_id
            if operation_id is not None
            else f"glyph-panel:{evidence.kind.value}:{evidence.run_id}:{evidence.item_id}:{evidence.revision}"
        )
        idempotency_key = compute_layer_idempotency_key(
            resolved_op,
            session_id,
            label,
            window_id=window_id,
            bounds=valid_bounds,
            extra={"evidence": evidence.canonical_key()},
        )

        if check_capability:
            try:
                self.layer_client.require_floating_layers_supported()
            except RexUnsupportedCapabilityError as exc:
                if isinstance(card, ComparisonCard):
                    fallback_text = render_comparison_card_text(card)
                elif isinstance(card, QuestionCard):
                    fallback_text = render_question_card_text(card)
                else:
                    fallback_text = _render_generic_fallback_text(evidence, label, exc.detail)
                return GlyphPanelHandle(
                    session_id=session_id,
                    evidence=evidence,
                    label=label,
                    bounds=valid_bounds,
                    idempotency_key=idempotency_key,
                    fallback_mode=FallbackMode.TEXT,
                    state=PanelState.FALLBACK_TEXT,
                    block_id=None,
                    layer_id=None,
                    revision=None,
                    attempts=0,
                    fallback_text=fallback_text,
                    fallback_reason=exc.detail,
                    api_revision=exc.version.api_revision,
                )

        opened = self.layer_client.open_floating_layer(
            session_id,
            valid_bounds,
            command=command,
            label=label,
            window_id=window_id,
            cwd=cwd,
            env=env,
            keep_open=keep_open,
            focus=focus,
            idempotency_key=idempotency_key,
            check_capability=False,
        )
        if not opened.block_ids:
            raise RexLayerValidationError(
                "empty_layer",
                "glyph.open_panel",
                "session.new_layer returned no block_ids.",
            )
        block_id = opened.block_ids[0]
        label_res = self.layer_client.set_block_label(session_id, block_id, label)
        handle = GlyphPanelHandle(
            session_id=session_id,
            evidence=evidence,
            label=label,
            bounds=valid_bounds,
            idempotency_key=opened.idempotency_key,
            fallback_mode=FallbackMode.NATIVE,
            state=PanelState.FLOATING,
            block_id=block_id,
            layer_id=opened.layer_id,
            revision=label_res.revision,
            attempts=opened.attempts,
        )
        self._panels_by_block[block_id] = handle
        return handle

    def dismiss_preserving_job(
        self,
        session_id: str,
        block_id: str,
        *,
        check_capability: bool = True,
    ) -> GlyphPanelDismissResult:
        """Dismiss the floating view via ``session.detach_block``, keeping the process alive."""
        res = self.layer_client.detach_block(
            session_id, block_id, check_capability=check_capability
        )
        existing = self._panels_by_block.get(block_id)
        if existing is not None:
            self._panels_by_block[block_id] = replace(
                existing,
                state=PanelState.DETACHED,
                layer_id=None,
                revision=res.revision,
            )
        return GlyphPanelDismissResult(
            session_id=session_id,
            block_id=block_id,
            revision=res.revision,
            placement="detached",
            label=existing.label if existing is not None else None,
            evidence=existing.evidence if existing is not None else None,
        )

    def reopen_detached(
        self,
        session_id: str,
        block_id: str,
        anchor_id: str,
        *,
        direction: SplitDirection | str = SplitDirection.HORIZONTAL,
        side: SplitSide | str = SplitSide.AFTER,
        ratio: float | None = None,
        refloat_bounds: Bounds | Sequence[float] | Mapping[str, float] | None = None,
        check_capability: bool = True,
    ) -> GlyphPanelReopenResult:
        """Reopen a detached block via ``session.move_block`` and optional ``session.float_block``."""
        moved = self.layer_client.attach_detached_block(
            session_id,
            block_id,
            anchor_id,
            direction=direction,
            side=side,
            ratio=ratio,
            check_capability=check_capability,
        )
        layer_id: str | None = None
        final_bounds: Bounds | None = None
        revision = moved.revision
        new_state = PanelState.DOCKED
        if refloat_bounds is not None:
            final_bounds = Bounds.from_any(refloat_bounds)
            floated = self.layer_client.float_existing_block(
                session_id,
                block_id,
                final_bounds,
                check_capability=check_capability,
            )
            layer_id = floated.layer_id
            revision = floated.revision
            new_state = PanelState.FLOATING

        existing = self._panels_by_block.get(block_id)
        if existing is not None:
            self._panels_by_block[block_id] = replace(
                existing,
                state=new_state,
                layer_id=layer_id,
                bounds=final_bounds if final_bounds is not None else existing.bounds,
                revision=revision,
            )
        return GlyphPanelReopenResult(
            session_id=session_id,
            block_id=block_id,
            created_split_id=moved.created_split_id,
            revision=revision,
            layer_id=layer_id,
            bounds=final_bounds,
            label=existing.label if existing is not None else None,
            evidence=existing.evidence if existing is not None else None,
            placement="placed",
        )

    def minimize_panel(
        self,
        session_id: str,
        layer_id: str,
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        """Minimize a floating Glyph layer via ``session.set_layer_state``."""
        res = self.layer_client.set_floating_layer_state(
            session_id,
            layer_id,
            LayerState.MINIMIZED,
            focus=False,
            check_capability=check_capability,
        )
        existing = self._find_by_layer_id(layer_id)
        if existing is not None and existing.block_id is not None:
            self._panels_by_block[existing.block_id] = replace(
                existing, state=PanelState.MINIMIZED, revision=res.revision
            )
        return res

    def restore_panel(
        self,
        session_id: str,
        layer_id: str,
        *,
        focus: bool = False,
        check_capability: bool = True,
    ) -> RevisionResult:
        """Restore a minimized floating Glyph layer via ``session.set_layer_state``."""
        res = self.layer_client.set_floating_layer_state(
            session_id,
            layer_id,
            LayerState.NORMAL,
            focus=focus,
            check_capability=check_capability,
        )
        existing = self._find_by_layer_id(layer_id)
        if existing is not None and existing.block_id is not None:
            self._panels_by_block[existing.block_id] = replace(
                existing, state=PanelState.FLOATING, revision=res.revision
            )
        return res

    def resize_panel(
        self,
        session_id: str,
        layer_id: str,
        bounds: Bounds | Sequence[float] | Mapping[str, float],
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        """Resize a floating Glyph layer via ``session.resize_layer``."""
        valid_bounds = Bounds.from_any(bounds)
        res = self.layer_client.resize_floating_layer(
            session_id,
            layer_id,
            valid_bounds,
            check_capability=check_capability,
        )
        existing = self._find_by_layer_id(layer_id)
        if existing is not None and existing.block_id is not None:
            self._panels_by_block[existing.block_id] = replace(
                existing, bounds=valid_bounds, revision=res.revision
            )
        return res

    def return_focus(
        self,
        *,
        session_id: str | None = None,
        window_id: str | None = None,
        not_session_id: str | None = None,
        not_window_id: str | None = None,
        cursor: int | None = None,
    ) -> dict[str, Any]:
        """Return focus to the previous block via ``focus_history.reverse``."""
        return reverse_focus_history(
            session_id=session_id,
            window_id=window_id,
            not_session_id=not_session_id,
            not_window_id=not_window_id,
            cursor=cursor,
            server=self._server,
            client=self._client_id,
            caller=self._effective_ops_caller(),
            timeout=self._timeout_seconds,
        )

    def resolve_panel_by_label(self, session_id: str, label: str) -> ResolvedTarget:
        """Resolve a Glyph panel block by exact label via ``target.resolve`` (refuses ambiguity)."""
        valid_label = validate_block_label(label, stage="glyph.resolve_panel_by_label")
        return self.layer_client.resolve_one_target(
            TargetKind.BLOCK,
            valid_label,
            scope={"session": session_id},
        )

    def close_panel_undoable(
        self,
        session_id: str,
        block_id: str,
        *,
        undoable_for_secs: int = _DEFAULT_UNDOABLE_CLOSE_SECS,
        keep_last: bool = False,
    ) -> dict[str, Any]:
        """Close a Glyph panel block via ``block.close`` with an undo grace window."""
        reply = close_block_undoable(
            session_id,
            block_id,
            undo=self.layer_client.schema().undo_close_field,
            undoable_for_secs=undoable_for_secs,
            keep_last=keep_last,
            server=self._server,
            client=self._client_id,
            caller=self._effective_ops_caller(),
            timeout=self._timeout_seconds,
        )
        existing = self._panels_by_block.get(block_id)
        if existing is not None:
            self._panels_by_block[block_id] = replace(existing, state=PanelState.CLOSED)
        return reply

    def undo_last_close(self) -> dict[str, Any]:
        """Reopen the calling client's most recent undoable close via ``client.undo_close``."""
        return undo_last_close(
            server=self._server,
            client=self._client_id,
            caller=self._effective_ops_caller(),
            timeout=self._timeout_seconds,
        )

    def close_floating_layer(
        self,
        session_id: str,
        layer_id: str,
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        """Close a floating Glyph layer cleanly via ``session.close_layer``."""
        res = self.layer_client.close_floating_layer(
            session_id, layer_id, check_capability=check_capability
        )
        existing = self._find_by_layer_id(layer_id)
        if existing is not None and existing.block_id is not None:
            self._panels_by_block[existing.block_id] = replace(
                existing, state=PanelState.CLOSED, layer_id=None, revision=res.revision
            )
        return res
