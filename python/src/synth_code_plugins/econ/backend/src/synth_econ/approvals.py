"""Exact-file SHA-256 approval binding, 5-way trust separation, and downstream invalidation.

Maintains five strictly orthogonal verification and governance states for a pinned
target theorem/statement file:

1. ``compilation`` (``pending | compiled_only | failed``) — Lean/LaTeX compilation
   only; **never** implies semantic verification or human publication approval.
2. ``semantic_verification`` — independent economic & mathematical audit bound to
   the exact approved target SHA-256.
3. ``provisional_understanding`` — 5-stage didactic teach-back / counterfactual
   review (never counts as verification or publication approval).
4. ``timed_credit`` — explicit contributor timed-credit attribution (tracked
   separately from verification and approval).
5. ``human_publication_approval`` — explicit human publication sign-off bound to
   the exact target SHA-256.

Any change to the pinned target file's SHA-256 digest deterministically invalidates
every affected downstream check.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

__all__ = [
    "DOWNSTREAM_INVALIDATED_CHECKS",
    "CheckStatus",
    "CompilationRecord",
    "CompilationStatus",
    "HumanPublicationApprovalRecord",
    "InvalidationEvent",
    "ProvisionalUnderstandingRecord",
    "SemanticVerificationRecord",
    "TargetApprovalBinding",
    "TimedCreditRecord",
    "TrustLayer",
    "TrustSeparationError",
    "VerificationLedger",
    "bind_target_file",
    "compute_file_sha256",
    "compute_text_sha256",
]

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

DOWNSTREAM_INVALIDATED_CHECKS: Final[tuple[str, ...]] = (
    "lean_replay",
    "independent_audit",
    "didactic_review",
    "human_publication_approval",
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_sha256(value: str, field_name: str = "sha256") -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a 64-character lowercase hex SHA-256 digest")
    return value


def _normalize_target_path(path: str | Path) -> str:
    raw = str(path).strip()
    if not raw or "\x00" in raw:
        raise ValueError("target_path must be a non-empty path without NUL bytes")
    return Path(raw).as_posix()


def compute_text_sha256(text: str) -> str:
    """Return canonical lowercase SHA-256 hex digest of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_file_sha256(path: str | Path) -> str:
    """Return canonical lowercase SHA-256 hex digest of a regular file."""
    target = Path(path)
    hasher = hashlib.sha256()
    with target.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


class CompilationStatus(StrEnum):
    """Compilation-only status (explicitly never semantic truth or approval)."""

    PENDING = "pending"
    COMPILED_ONLY = "compiled_only"
    FAILED = "failed"


class CheckStatus(StrEnum):
    """Lifecycle status for downstream verification, didactic, and approval records."""

    NOT_STARTED = "not_started"
    PASSED = "passed"
    FAILED = "failed"
    INVALIDATED = "invalidated"


class TrustLayer(StrEnum):
    """Closed 5-way orthogonal trust classification."""

    COMPILED_ONLY = "compiled_only"
    SEMANTICALLY_VERIFIED = "semantically_verified"
    PROVISIONAL_UNDERSTANDING = "provisional_understanding"
    TIMED_CREDIT = "timed_credit"
    HUMAN_APPROVED = "human_approved"


class TrustSeparationError(ValueError):
    """Raised when an operation attempts to collapse orthogonal trust states or bypass SHA binding."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class TargetApprovalBinding:
    """Exact-file SHA-256 pin for an approved economic/mathematical statement target."""

    target_path: str
    sha256: str
    approved_by: str
    approved_at: str = field(default_factory=_utc_now)
    label: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_path", _normalize_target_path(self.target_path))
        object.__setattr__(self, "sha256", _validate_sha256(self.sha256, "sha256"))
        if not isinstance(self.approved_by, str) or not self.approved_by.strip():
            raise ValueError("approved_by must be a non-empty string")
        object.__setattr__(self, "approved_by", self.approved_by.strip())

    @property
    def short_sha256(self) -> str:
        return self.sha256[:12]

    def matches_digest(self, sha256: str) -> bool:
        _validate_sha256(sha256, "sha256")
        return hmac.compare_digest(self.sha256, sha256)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_path": self.target_path,
            "sha256": self.sha256,
            "short_sha256": self.short_sha256,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "label": self.label,
            "notes": self.notes,
        }


def bind_target_file(
    path: str | Path,
    *,
    approved_by: str,
    label: str = "",
    notes: str = "",
) -> TargetApprovalBinding:
    """Compute a file's exact SHA-256 and construct a ``TargetApprovalBinding``."""
    target = Path(path)
    return TargetApprovalBinding(
        target_path=target.as_posix(),
        sha256=compute_file_sha256(target),
        approved_by=approved_by,
        label=label,
        notes=notes,
    )


@dataclass(frozen=True, slots=True)
class CompilationRecord:
    """Layer 1: compilation/isolated Lean replay status (strictly ``compiled_only``)."""

    status: CompilationStatus = CompilationStatus.PENDING
    target_sha256: str | None = None
    isolated_replay: bool = False
    toolchain: str = ""
    diagnostics: tuple[str, ...] = ()
    invalidated: bool = False
    invalidated_reason: str | None = None
    updated_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "target_sha256": self.target_sha256,
            "isolated_replay": self.isolated_replay,
            "toolchain": self.toolchain,
            "diagnostics": list(self.diagnostics),
            "invalidated": self.invalidated,
            "invalidated_reason": self.invalidated_reason,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class SemanticVerificationRecord:
    """Layer 2: independent economic & mathematical audit bound to exact target SHA-256."""

    status: CheckStatus = CheckStatus.NOT_STARTED
    target_sha256: str | None = None
    auditor: str = ""
    independent: bool = False
    summary: str = ""
    risk_flags: tuple[str, ...] = ()
    invalidated_reason: str | None = None
    updated_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "target_sha256": self.target_sha256,
            "auditor": self.auditor,
            "independent": self.independent,
            "summary": self.summary,
            "risk_flags": list(self.risk_flags),
            "invalidated_reason": self.invalidated_reason,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class ProvisionalUnderstandingRecord:
    """Layer 3: didactic 5-stage teach-back & counterfactual understanding state."""

    status: CheckStatus = CheckStatus.NOT_STARTED
    target_sha256: str | None = None
    completed_stages: tuple[int, ...] = ()
    counterfactual_passed: bool = False
    notes: str = ""
    invalidated_reason: str | None = None
    updated_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "target_sha256": self.target_sha256,
            "completed_stages": list(self.completed_stages),
            "counterfactual_passed": self.counterfactual_passed,
            "notes": self.notes,
            "invalidated_reason": self.invalidated_reason,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class TimedCreditRecord:
    """Layer 4: explicit contributor timed-credit record (independent of verification)."""

    recorded: bool = False
    contributors: tuple[str, ...] = ()
    elapsed_minutes: float = 0.0
    attribution_note: str = ""
    recorded_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recorded": self.recorded,
            "contributors": list(self.contributors),
            "elapsed_minutes": self.elapsed_minutes,
            "attribution_note": self.attribution_note,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True, slots=True)
class HumanPublicationApprovalRecord:
    """Layer 5: explicit human publication approval bound to exact target SHA-256."""

    status: CheckStatus = CheckStatus.NOT_STARTED
    target_sha256: str | None = None
    approver: str = ""
    rationale: str = ""
    invalidated_reason: str | None = None
    updated_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "target_sha256": self.target_sha256,
            "approver": self.approver,
            "rationale": self.rationale,
            "invalidated_reason": self.invalidated_reason,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class InvalidationEvent:
    """Deterministic audit record produced whenever a pinned target file changes."""

    target_path: str
    previous_sha256: str
    new_sha256: str
    invalidated_checks: tuple[str, ...]
    reason: str = "target_modified"
    timestamp: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_path": self.target_path,
            "previous_sha256": self.previous_sha256,
            "new_sha256": self.new_sha256,
            "invalidated_checks": list(self.invalidated_checks),
            "reason": self.reason,
            "timestamp": self.timestamp,
        }


class VerificationLedger:
    """Tracks five orthogonal trust layers bound to an exact ``TargetApprovalBinding``."""

    def __init__(self, binding: TargetApprovalBinding) -> None:
        self.binding: TargetApprovalBinding = binding
        self.observed_sha256: str = binding.sha256
        self.stale: bool = False
        self.compilation: CompilationRecord = CompilationRecord()
        self.semantic_verification: SemanticVerificationRecord = SemanticVerificationRecord()
        self.provisional_understanding: ProvisionalUnderstandingRecord = (
            ProvisionalUnderstandingRecord()
        )
        self.timed_credit: TimedCreditRecord = TimedCreditRecord()
        self.human_publication_approval: HumanPublicationApprovalRecord = (
            HumanPublicationApprovalRecord()
        )
        self.invalidation_history: list[InvalidationEvent] = []

    def _require_pinned_sha(self, target_sha256: str, operation: str) -> str:
        cleaned = _validate_sha256(target_sha256, "target_sha256")
        if self.stale:
            raise TrustSeparationError(
                "target_stale",
                f"Cannot record {operation}: target {self.binding.target_path!r} is stale; "
                "re-pin the updated target statement first.",
            )
        if not self.binding.matches_digest(cleaned):
            raise TrustSeparationError(
                "target_sha256_mismatch",
                f"Cannot record {operation}: digest {cleaned[:12]} does not match "
                f"pinned target SHA-256 {self.binding.short_sha256}.",
            )
        return cleaned

    def record_compilation(
        self,
        *,
        status: CompilationStatus,
        target_sha256: str,
        isolated_replay: bool = True,
        toolchain: str = "lean4",
        diagnostics: tuple[str, ...] | list[str] = (),
    ) -> CompilationRecord:
        """Record compilation / isolated replay status.

        Invariant: recording ``COMPILED_ONLY`` NEVER mutates ``semantic_verification``
        or ``human_publication_approval``.
        """
        if not isinstance(status, CompilationStatus):
            status = CompilationStatus(str(status))
        pinned = self._require_pinned_sha(target_sha256, "compilation")
        self.compilation = CompilationRecord(
            status=status,
            target_sha256=pinned,
            isolated_replay=bool(isolated_replay),
            toolchain=str(toolchain),
            diagnostics=tuple(str(item) for item in diagnostics),
            invalidated=False,
            invalidated_reason=None,
        )
        return self.compilation

    def promote_from_compilation(self, target_layer: TrustLayer | str) -> None:
        """Explicitly refuse promoting ``compiled_only`` into semantic or human approval."""
        layer = target_layer if isinstance(target_layer, TrustLayer) else TrustLayer(str(target_layer))
        if layer in (TrustLayer.SEMANTICALLY_VERIFIED, TrustLayer.HUMAN_APPROVED):
            raise TrustSeparationError(
                "compiled_only_cannot_promote",
                f"Compilation status {self.compilation.status.value!r} cannot be promoted to "
                f"{layer.value!r}; independent verification and explicit human approval are "
                "strictly separate trust layers.",
            )
        raise TrustSeparationError(
            "invalid_trust_promotion",
            f"Direct trust promotion from compilation to {layer.value!r} is forbidden.",
        )

    def record_semantic_verification(
        self,
        *,
        passed: bool,
        target_sha256: str,
        auditor: str,
        independent: bool = True,
        source: str = "independent_audit",
        summary: str = "",
        risk_flags: tuple[str, ...] | list[str] = (),
        blocking_risks: bool = False,
    ) -> SemanticVerificationRecord:
        """Record an independent economic & mathematical audit against exact target SHA-256."""
        normalized_source = source.strip().lower() if isinstance(source, str) else ""
        if not independent or normalized_source in {
            "compilation",
            "compiled_only",
            "lean_compile",
            "compiler",
        }:
            raise TrustSeparationError(
                "compilation_not_semantic_audit",
                "Semantic verification requires an independent economic/mathematical audit; "
                "compilation output alone cannot grant semantic verification.",
            )
        if not isinstance(auditor, str) or not auditor.strip():
            raise TrustSeparationError(
                "missing_auditor",
                "Semantic verification requires a non-empty independent auditor identifier.",
            )
        pinned = self._require_pinned_sha(target_sha256, "semantic_verification")
        effective_passed = bool(passed) and not bool(blocking_risks)
        self.semantic_verification = SemanticVerificationRecord(
            status=CheckStatus.PASSED if effective_passed else CheckStatus.FAILED,
            target_sha256=pinned,
            auditor=auditor.strip(),
            independent=True,
            summary=summary.strip(),
            risk_flags=tuple(str(flag) for flag in risk_flags),
            invalidated_reason=None,
        )
        return self.semantic_verification

    def record_provisional_understanding(
        self,
        *,
        target_sha256: str,
        completed_stages: tuple[int, ...] | list[int],
        counterfactual_passed: bool,
        notes: str = "",
    ) -> ProvisionalUnderstandingRecord:
        """Record 5-stage didactic review (never counts as semantic verification or approval)."""
        pinned = self._require_pinned_sha(target_sha256, "provisional_understanding")
        stages = tuple(sorted({int(stage) for stage in completed_stages if 1 <= int(stage) <= 5}))
        passed = stages == (1, 2, 3, 4, 5) and bool(counterfactual_passed)
        self.provisional_understanding = ProvisionalUnderstandingRecord(
            status=CheckStatus.PASSED if passed else CheckStatus.FAILED,
            target_sha256=pinned,
            completed_stages=stages,
            counterfactual_passed=bool(counterfactual_passed),
            notes=notes.strip(),
            invalidated_reason=None,
        )
        return self.provisional_understanding

    def record_timed_credit(
        self,
        *,
        contributors: tuple[str, ...] | list[str],
        elapsed_minutes: float,
        attribution_note: str = "",
    ) -> TimedCreditRecord:
        """Record timed-credit attribution separately from mathematical verification."""
        clean_contributors = tuple(c.strip() for c in contributors if isinstance(c, str) and c.strip())
        if not clean_contributors:
            raise ValueError("contributors must include at least one non-empty name")
        if (
            isinstance(elapsed_minutes, bool)
            or not isinstance(elapsed_minutes, (int, float))
            or not math.isfinite(float(elapsed_minutes))
            or float(elapsed_minutes) < 0
        ):
            raise ValueError("elapsed_minutes must be a finite non-negative number")
        self.timed_credit = TimedCreditRecord(
            recorded=True,
            contributors=clean_contributors,
            elapsed_minutes=float(elapsed_minutes),
            attribution_note=attribution_note.strip(),
            recorded_at=_utc_now(),
        )
        return self.timed_credit

    def record_human_publication_approval(
        self,
        *,
        approver: str,
        target_sha256: str,
        rationale: str = "",
        source: str = "human_reviewer",
    ) -> HumanPublicationApprovalRecord:
        """Record explicit human publication sign-off bound to exact target SHA-256."""
        normalized_source = source.strip().lower() if isinstance(source, str) else ""
        if normalized_source not in {"human", "human_reviewer", "human_approver"}:
            raise TrustSeparationError(
                "automated_publication_approval_forbidden",
                f"Source {source!r} cannot grant human publication approval.",
            )
        if not isinstance(approver, str) or not approver.strip():
            raise TrustSeparationError(
                "missing_human_approver",
                "Human publication approval requires a named human approver.",
            )
        pinned = self._require_pinned_sha(target_sha256, "human_publication_approval")
        self.human_publication_approval = HumanPublicationApprovalRecord(
            status=CheckStatus.PASSED,
            target_sha256=pinned,
            approver=approver.strip(),
            rationale=rationale.strip(),
            invalidated_reason=None,
        )
        return self.human_publication_approval

    def invalidate_on_target_change(
        self,
        target_path: str | Path,
        new_sha256: str,
        *,
        reason: str = "target_modified",
    ) -> InvalidationEvent | None:
        """Deterministically invalidate every downstream check when the pinned target changes."""
        normalized = _normalize_target_path(target_path)
        cleaned_sha = _validate_sha256(new_sha256, "new_sha256")
        if normalized != self.binding.target_path:
            return None
        if hmac.compare_digest(self.observed_sha256, cleaned_sha) and self.binding.matches_digest(cleaned_sha):
            return None

        previous_sha = self.observed_sha256
        self.observed_sha256 = cleaned_sha
        self.stale = True
        now = _utc_now()
        invalidated: list[str] = []

        if self.compilation.status != CompilationStatus.PENDING or self.compilation.target_sha256:
            self.compilation = replace(
                self.compilation,
                status=CompilationStatus.PENDING,
                invalidated=True,
                invalidated_reason=reason,
                updated_at=now,
            )
            invalidated.append("lean_replay")

        if self.semantic_verification.status != CheckStatus.NOT_STARTED:
            self.semantic_verification = replace(
                self.semantic_verification,
                status=CheckStatus.INVALIDATED,
                invalidated_reason=reason,
                updated_at=now,
            )
            invalidated.append("independent_audit")

        if self.provisional_understanding.status != CheckStatus.NOT_STARTED:
            self.provisional_understanding = replace(
                self.provisional_understanding,
                status=CheckStatus.INVALIDATED,
                invalidated_reason=reason,
                updated_at=now,
            )
            invalidated.append("didactic_review")

        if self.human_publication_approval.status != CheckStatus.NOT_STARTED:
            self.human_publication_approval = replace(
                self.human_publication_approval,
                status=CheckStatus.INVALIDATED,
                invalidated_reason=reason,
                updated_at=now,
            )
            invalidated.append("human_publication_approval")

        event = InvalidationEvent(
            target_path=normalized,
            previous_sha256=previous_sha,
            new_sha256=cleaned_sha,
            invalidated_checks=tuple(invalidated),
            reason=reason,
            timestamp=now,
        )
        self.invalidation_history.append(event)
        return event

    def verify_file_integrity(self, path: str | Path | None = None) -> InvalidationEvent | None:
        """Re-hash the pinned target on disk and trigger invalidation if its bytes changed."""
        target = Path(path) if path is not None else Path(self.binding.target_path)
        live_sha = compute_file_sha256(target)
        return self.invalidate_on_target_change(
            self.binding.target_path,
            live_sha,
            reason="target_file_digest_changed",
        )

    def repin_target(self, new_binding: TargetApprovalBinding) -> None:
        """Adopt a freshly approved target binding while keeping prior checks invalidated."""
        if new_binding.target_path != self.binding.target_path:
            raise ValueError("repin_target requires the same target_path")
        if not self.binding.matches_digest(new_binding.sha256):
            self.invalidate_on_target_change(
                new_binding.target_path,
                new_binding.sha256,
                reason="target_repinned",
            )
        self.binding = new_binding
        self.observed_sha256 = new_binding.sha256
        self.stale = False

    @property
    def is_semantically_verified(self) -> bool:
        return (
            not self.stale
            and self.semantic_verification.status is CheckStatus.PASSED
            and self.semantic_verification.independent
            and self.semantic_verification.target_sha256 == self.binding.sha256
        )

    @property
    def is_human_approved(self) -> bool:
        return (
            not self.stale
            and self.human_publication_approval.status is CheckStatus.PASSED
            and self.human_publication_approval.target_sha256 == self.binding.sha256
        )

    @property
    def is_compiled_only(self) -> bool:
        return (
            not self.stale
            and self.compilation.status is CompilationStatus.COMPILED_ONLY
            and not self.is_semantically_verified
            and not self.is_human_approved
        )

    def primary_trust_state(self) -> str:
        """Return the highest earned verification/approval label without ever collapsing layers."""
        if self.stale:
            return "stale"
        if self.is_human_approved:
            return TrustLayer.HUMAN_APPROVED.value
        if self.is_semantically_verified:
            return TrustLayer.SEMANTICALLY_VERIFIED.value
        if self.compilation.status is CompilationStatus.COMPILED_ONLY:
            return TrustLayer.COMPILED_ONLY.value
        if self.provisional_understanding.status is CheckStatus.PASSED:
            return TrustLayer.PROVISIONAL_UNDERSTANDING.value
        return "unverified"

    def trust_layers_summary(self) -> dict[str, Any]:
        """Return all five orthogonal trust states explicitly."""
        return {
            "compilation": self.compilation.status.value,
            "semantic_verification": self.semantic_verification.status.value,
            "provisional_understanding": self.provisional_understanding.status.value,
            "timed_credit": "recorded" if self.timed_credit.recorded else "not_recorded",
            "human_publication_approval": self.human_publication_approval.status.value,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding": self.binding.to_dict(),
            "observed_sha256": self.observed_sha256,
            "stale": self.stale,
            "primary_trust_state": self.primary_trust_state(),
            "trust_layers": self.trust_layers_summary(),
            "compilation": self.compilation.to_dict(),
            "semantic_verification": self.semantic_verification.to_dict(),
            "provisional_understanding": self.provisional_understanding.to_dict(),
            "timed_credit": self.timed_credit.to_dict(),
            "human_publication_approval": self.human_publication_approval.to_dict(),
            "invalidation_history": [event.to_dict() for event in self.invalidation_history],
        }
