"""Typed models, state enums, and boundary errors for conversational plugin authoring (SUB-601)."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from synth_code.plugin_sdk import (
    Capability,
    ComputeMode,
    PluginManifest,
    WorkspaceAccess,
)

__all__ = (
    "AUTHORING_SCHEMA_VERSION",
    "ActivationReceipt",
    "ActivePluginState",
    "ApprovalReceipt",
    "AuthoringError",
    "AuthoringErrorCode",
    "AuthoringPhase",
    "AuthoringReviewPacket",
    "BriefIntent",
    "ClientOrigin",
    "ClientPluginView",
    "ConfiguredLimits",
    "DependencySummary",
    "LifecycleAuditEntry",
    "PermissionDiffSummary",
    "ProposalRecord",
    "ProposalStatus",
    "RevocationReceipt",
    "SandboxCaseResult",
    "SandboxTestReport",
    "UndoReceipt",
)

AUTHORING_SCHEMA_VERSION: Final[str] = "synth.plugin-authoring.v1"
_HEX64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_PLUGIN_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_.-]{0,63}\Z")


class AuthoringErrorCode(StrEnum):
    """Explicit failure taxonomy for conversational plugin authoring and lifecycle."""

    INVALID_BRIEF = "invalid_brief"
    TEMPLATE_UNAVAILABLE = "template_unavailable"
    PLUGIN_NOT_FOUND = "plugin_not_found"
    STAGING_FAILED = "staging_failed"
    VALIDATION_FAILED = "validation_failed"
    PRIVATE_SDK_FORBIDDEN = "private_sdk_forbidden"
    EXECUTION_NOT_AUTHORIZED = "execution_not_authorized"
    TEST_HARNESS_FAILED = "test_harness_failed"
    TEST_NOT_RUN = "test_not_run"
    PROPOSAL_NOT_FOUND = "proposal_not_found"
    INVALID_STATE_TRANSITION = "invalid_state_transition"
    DIGEST_MISMATCH = "digest_mismatch"
    WIDENING_REVIEW_REQUIRED = "widening_review_required"
    CLIENT_CONFLICT = "client_conflict"
    NOT_ACTIVE = "not_active"
    UNDO_UNAVAILABLE = "undo_unavailable"
    REVOKED = "revoked"


class AuthoringError(ValueError):
    """Typed boundary error preserving failure mode and causal context."""

    def __init__(
        self,
        code: AuthoringErrorCode,
        plugin_id: str,
        detail: str,
        *,
        expected: str | int | None = None,
        actual: str | int | None = None,
    ) -> None:
        self.code = code
        self.plugin_id = plugin_id
        self.detail = detail
        self.expected = expected
        self.actual = actual
        super().__init__(f"[{code.value}] {plugin_id}: {detail}")

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code.value,
            "plugin_id": self.plugin_id,
            "detail": self.detail,
            "expected": self.expected,
            "actual": self.actual,
        }


class AuthoringTemplate(StrEnum):
    """The plugins authoring can write; `templates.py` says what each needs and writes."""

    CRAFTAX_PAIRED_MONITOR = "craftax_paired_monitor"


class AuthoringPhase(StrEnum):
    """Three strictly separated phases of conversational plugin authoring."""

    GENERATION = "generation"
    ISOLATED_TEST = "isolated_test"
    ACTIVATION = "activation"


class ProposalStatus(StrEnum):
    """Authoritative lifecycle state of a staged plugin proposal."""

    STAGED = "staged"
    TESTED = "tested"
    APPROVED = "approved"
    ACTIVE = "active"
    DECLINED = "declined"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"


class ClientOrigin(StrEnum):
    """Client surface originating a review, edit, approval, or lifecycle mutation."""

    DESKTOP = "desktop"
    TUI = "tui"
    CLI = "cli"


def _require_nonempty(value: object, field_name: str, plugin_id: str = "<unknown>") -> str:
    if type(value) is not str or not value.strip() or "\x00" in value:
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"{field_name} must be a non-empty string",
        )
    return value.strip()


def _require_hex64(value: object, field_name: str, plugin_id: str = "<unknown>") -> str:
    cleaned = _require_nonempty(value, field_name, plugin_id)
    if _HEX64_RE.fullmatch(cleaned) is None:
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"{field_name} must be a 64-char lowercase SHA-256 hex digest",
            actual=cleaned,
        )
    return cleaned


def require_plugin_id(plugin_id: str) -> str:
    if type(plugin_id) is not str or _PLUGIN_ID_RE.fullmatch(plugin_id) is None:
        raise AuthoringError(
            AuthoringErrorCode.INVALID_BRIEF, str(plugin_id), "plugin_id must match ^[a-z][a-z0-9_.-]{0,63}$"
        )
    return plugin_id


@dataclass(frozen=True, slots=True)
class BriefIntent:
    """Structured intent parsed from a natural-language plugin request."""

    prompt: str
    plugin_id: str
    template: AuthoringTemplate
    max_seeds: int
    max_steps: int
    confidence_level: float
    min_survival_gain: float
    target_roles: tuple[str, ...]
    trigger_events: tuple[str, ...]
    workspace_access: WorkspaceAccess = WorkspaceAccess.READ_ONLY
    network: bool = False
    compute_mode: ComputeMode = ComputeMode.ON_REQUEST
    max_compute_usd: float = 0.0

    def __post_init__(self) -> None:
        require_plugin_id(self.plugin_id)
        object.__setattr__(self, "prompt", _require_nonempty(self.prompt, "prompt", self.plugin_id))
        if type(self.max_seeds) is not int or not (1 <= self.max_seeds <= 100_000):
            raise AuthoringError(
                AuthoringErrorCode.INVALID_BRIEF,
                self.plugin_id,
                f"max_seeds must be an integer in 1..100000 (got {self.max_seeds!r})",
            )
        if type(self.max_steps) is not int or not (100 <= self.max_steps <= 10_000_000):
            raise AuthoringError(
                AuthoringErrorCode.INVALID_BRIEF,
                self.plugin_id,
                f"max_steps must be an integer in 100..10000000 (got {self.max_steps!r})",
            )
        if type(self.confidence_level) not in (int, float) or not (0.5 <= float(self.confidence_level) <= 0.999):
            raise AuthoringError(
                AuthoringErrorCode.INVALID_BRIEF,
                self.plugin_id,
                f"confidence_level must be in [0.5, 0.999] (got {self.confidence_level!r})",
            )
        if (
            type(self.min_survival_gain) not in (int, float)
            or not math.isfinite(float(self.min_survival_gain))
            or float(self.min_survival_gain) < 0.0
        ):
            raise AuthoringError(
                AuthoringErrorCode.INVALID_BRIEF,
                self.plugin_id,
                f"min_survival_gain must be a finite number >= 0 (got {self.min_survival_gain!r})",
            )
        if type(self.network) is not bool:
            raise AuthoringError(
                AuthoringErrorCode.INVALID_BRIEF, self.plugin_id, "network must be a boolean"
            )
        if (
            type(self.max_compute_usd) not in (int, float)
            or not math.isfinite(float(self.max_compute_usd))
            or float(self.max_compute_usd) < 0.0
        ):
            raise AuthoringError(
                AuthoringErrorCode.INVALID_BRIEF,
                self.plugin_id,
                "max_compute_usd must be a finite number >= 0",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            "plugin_id": self.plugin_id,
            "template": self.template.value,
            "max_seeds": self.max_seeds,
            "max_steps": self.max_steps,
            "confidence_level": self.confidence_level,
            "min_survival_gain": self.min_survival_gain,
            "target_roles": list(self.target_roles),
            "trigger_events": list(self.trigger_events),
            "workspace_access": self.workspace_access.value,
            "network": self.network,
            "compute_mode": self.compute_mode.value,
            "max_compute_usd": self.max_compute_usd,
        }


@dataclass(frozen=True, slots=True)
class DependencySummary:
    """Declared dependency package and semantic version range."""

    package_id: str
    version_range: str
    optional: bool = False
    interface_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "version_range": self.version_range,
            "optional": self.optional,
            "interface_version": self.interface_version,
        }


@dataclass(frozen=True, slots=True)
class ConfiguredLimits:
    """Bounded operational limits surfaced before owner approval."""

    max_seeds: int | None
    max_steps: int | None
    workspace_access: WorkspaceAccess
    network: bool
    compute_mode: ComputeMode
    max_compute_usd: float | None
    confidence_level: float | None
    min_survival_gain: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_seeds": self.max_seeds,
            "max_steps": self.max_steps,
            "workspace_access": self.workspace_access.value,
            "network": self.network,
            "compute_mode": self.compute_mode.value,
            "max_compute_usd": self.max_compute_usd,
            "confidence_level": self.confidence_level,
            "min_survival_gain": self.min_survival_gain,
        }


@dataclass(frozen=True, slots=True)
class PermissionDiffSummary:
    """Requested grants and exact widening diff compared to any active revision."""

    requested_capabilities: frozenset[Capability]
    added_capabilities: frozenset[Capability]
    removed_capabilities: frozenset[Capability]
    workspace_access_before: WorkspaceAccess
    workspace_access_after: WorkspaceAccess
    network_before: bool
    network_after: bool
    compute_mode_before: ComputeMode
    compute_mode_after: ComputeMode
    max_compute_usd_before: float | None
    max_compute_usd_after: float | None
    max_seeds_before: int | None
    max_seeds_after: int | None
    max_steps_before: int | None
    max_steps_after: int | None
    widens_grants: bool
    widening_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_capabilities": sorted(c.value for c in self.requested_capabilities),
            "added_capabilities": sorted(c.value for c in self.added_capabilities),
            "removed_capabilities": sorted(c.value for c in self.removed_capabilities),
            "workspace_access_before": self.workspace_access_before.value,
            "workspace_access_after": self.workspace_access_after.value,
            "network_before": self.network_before,
            "network_after": self.network_after,
            "compute_mode_before": self.compute_mode_before.value,
            "compute_mode_after": self.compute_mode_after.value,
            "max_compute_usd_before": self.max_compute_usd_before,
            "max_compute_usd_after": self.max_compute_usd_after,
            "max_seeds_before": self.max_seeds_before,
            "max_seeds_after": self.max_seeds_after,
            "max_steps_before": self.max_steps_before,
            "max_steps_after": self.max_steps_after,
            "widens_grants": self.widens_grants,
            "widening_reasons": list(self.widening_reasons),
        }


@dataclass(frozen=True, slots=True)
class AuthoringReviewPacket:
    """Complete pre-activation review packet produced without executing plugin code."""

    proposal_id: str
    plugin_id: str
    version: str
    phase: AuthoringPhase
    brief: BriefIntent
    target_dir: Path
    staged_dir: Path
    staged_files: tuple[str, ...]
    unified_diffs: Mapping[str, str]
    dependencies: tuple[DependencySummary, ...]
    configured_limits: ConfiguredLimits
    tools: tuple[str, ...]
    skills: tuple[str, ...]
    views: tuple[str, ...]
    view_ids: tuple[str, ...]
    triggers: tuple[str, ...]
    trigger_ids: tuple[str, ...]
    intended_recipients: tuple[str, ...]
    requested_permissions: PermissionDiffSummary
    max_compute_exposure: str
    max_compute_usd: float | None
    revision_digest: str
    prior_revision_digest: str | None
    manifest: PluginManifest
    executed_plugin_code: bool = False
    paid_work_initiated: bool = False
    private_sdk_imports_checked: bool = True
    schema_version: str = AUTHORING_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "proposal_id", _require_nonempty(self.proposal_id, "proposal_id", self.plugin_id))
        object.__setattr__(self, "revision_digest", _require_hex64(self.revision_digest, "revision_digest", self.plugin_id))
        if self.prior_revision_digest is not None:
            object.__setattr__(
                self,
                "prior_revision_digest",
                _require_hex64(self.prior_revision_digest, "prior_revision_digest", self.plugin_id),
            )
        if self.phase is AuthoringPhase.GENERATION and self.executed_plugin_code:
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                self.plugin_id,
                "generation/preview packet must never execute plugin code",
            )
        if self.paid_work_initiated:
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                self.plugin_id,
                "generation/preview packet must never initiate paid work",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "proposal_id": self.proposal_id,
            "plugin_id": self.plugin_id,
            "version": self.version,
            "phase": self.phase.value,
            "brief": self.brief.to_dict(),
            "target_dir": str(self.target_dir),
            "staged_dir": str(self.staged_dir),
            "staged_files": list(self.staged_files),
            "unified_diffs": dict(self.unified_diffs),
            "dependencies": [d.to_dict() for d in self.dependencies],
            "configured_limits": self.configured_limits.to_dict(),
            "tools": list(self.tools),
            "skills": list(self.skills),
            "views": list(self.views),
            "view_ids": list(self.view_ids),
            "triggers": list(self.triggers),
            "trigger_ids": list(self.trigger_ids),
            "intended_recipients": list(self.intended_recipients),
            "requested_permissions": self.requested_permissions.to_dict(),
            "max_compute_exposure": self.max_compute_exposure,
            "max_compute_usd": self.max_compute_usd,
            "revision_digest": self.revision_digest,
            "prior_revision_digest": self.prior_revision_digest,
            "executed_plugin_code": self.executed_plugin_code,
            "paid_work_initiated": self.paid_work_initiated,
            "private_sdk_imports_checked": self.private_sdk_imports_checked,
        }


@dataclass(frozen=True, slots=True)
class SandboxCaseResult:
    """Structured result for one isolated offline test harness scenario."""

    case_id: str
    label: str
    is_synthetic: bool
    passed: bool
    matched_pairs: int
    mismatch_detected: bool
    raw_baseline_survival: float | None
    raw_candidate_survival: float | None
    baseline_survival_mean: float | None
    candidate_survival_mean: float | None
    survival_delta: float | None
    ci_low: float | None
    ci_high: float | None
    confidence_level: float
    estimator: str
    pairing_keys: tuple[str, ...]
    decision_rule: Mapping[str, Any]
    decision: str
    wake_advisor: bool
    wake_disposition: str
    wake_reason: str
    overlap_note: str | None
    summary: str
    raw_output: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "label": self.label,
            "is_synthetic": self.is_synthetic,
            "passed": self.passed,
            "matched_pairs": self.matched_pairs,
            "mismatch_detected": self.mismatch_detected,
            "raw_baseline_survival": self.raw_baseline_survival,
            "raw_candidate_survival": self.raw_candidate_survival,
            "baseline_survival_mean": self.baseline_survival_mean,
            "candidate_survival_mean": self.candidate_survival_mean,
            "survival_delta": self.survival_delta,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "confidence_level": self.confidence_level,
            "estimator": self.estimator,
            "pairing_keys": list(self.pairing_keys),
            "decision_rule": dict(self.decision_rule),
            "decision": self.decision,
            "wake_advisor": self.wake_advisor,
            "wake_disposition": self.wake_disposition,
            "wake_reason": self.wake_reason,
            "overlap_note": self.overlap_note,
            "summary": self.summary,
            "raw_output": dict(self.raw_output),
        }


@dataclass(frozen=True, slots=True)
class SandboxTestReport:
    """Revision-bound report from the authorized isolated offline test harness."""

    proposal_id: str
    plugin_id: str
    revision_digest: str
    phase: AuthoringPhase
    passed: bool
    advisor_wake_count: int
    cases: tuple[SandboxCaseResult, ...]
    rendered_views: Mapping[str, str]
    isolated_workspace_cleaned: bool
    paid_work_initiated: bool = False
    schema_version: str = AUTHORING_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "revision_digest", _require_hex64(self.revision_digest, "revision_digest", self.plugin_id))
        if self.phase is not AuthoringPhase.ISOLATED_TEST:
            raise AuthoringError(
                AuthoringErrorCode.TEST_HARNESS_FAILED,
                self.plugin_id,
                f"expected phase isolated_test, got {self.phase.value!r}",
            )
        if self.paid_work_initiated:
            raise AuthoringError(
                AuthoringErrorCode.TEST_HARNESS_FAILED,
                self.plugin_id,
                "isolated offline test harness must never initiate paid work",
            )

    def case(self, case_id: str) -> SandboxCaseResult:
        for item in self.cases:
            if item.case_id == case_id:
                return item
        raise AuthoringError(
            AuthoringErrorCode.TEST_HARNESS_FAILED,
            self.plugin_id,
            f"sandbox test case {case_id!r} not found",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "proposal_id": self.proposal_id,
            "plugin_id": self.plugin_id,
            "revision_digest": self.revision_digest,
            "phase": self.phase.value,
            "passed": self.passed,
            "advisor_wake_count": self.advisor_wake_count,
            "cases": [c.to_dict() for c in self.cases],
            "rendered_views": dict(self.rendered_views),
            "isolated_workspace_cleaned": self.isolated_workspace_cleaned,
            "paid_work_initiated": self.paid_work_initiated,
        }


@dataclass(frozen=True, slots=True)
class ApprovalReceipt:
    """Digest-bound owner approval receipt from Desktop, TUI, or CLI."""

    proposal_id: str
    plugin_id: str
    revision_digest: str
    consent_digest: str
    grant_id: str
    approved_by_client: ClientOrigin
    approved_by: str
    widening_acknowledged: bool
    approved_capabilities: frozenset[Capability]


@dataclass(frozen=True, slots=True)
class ActivationReceipt:
    """Receipt proving digest-bound materialization and host activation."""

    proposal_id: str
    plugin_id: str
    version: str
    revision_digest: str
    generation: int
    hook_counts: Mapping[str, int]
    approved_grants: frozenset[Capability]
    grant_id: str
    activated_by_client: ClientOrigin
    phase: AuthoringPhase = AuthoringPhase.ACTIVATION


@dataclass(frozen=True, slots=True)
class RevocationReceipt:
    """Receipt proving plugin unload and runtime grant revocation."""

    plugin_id: str
    revoked_digest: str
    grant_id: str
    disposed_hooks: int
    revoked_by_client: ClientOrigin
    reason: str
    files_removed: bool


@dataclass(frozen=True, slots=True)
class UndoReceipt:
    """Receipt proving rollback to a prior revision or clean removal of initial install."""

    plugin_id: str
    from_digest: str
    restored_digest: str | None
    restored_version: str | None
    restored_active: bool
    hook_counts: Mapping[str, int]
    undone_by_client: ClientOrigin


@dataclass(frozen=True, slots=True)
class LifecycleAuditEntry:
    """Immutable cross-client audit log event."""

    seq: int
    action: str
    plugin_id: str
    proposal_id: str | None
    revision_digest: str | None
    client: ClientOrigin
    detail: str


@dataclass(frozen=True, slots=True)
class ProposalRecord:
    """Canonical proposal state shared identically across Desktop and TUI."""

    proposal_id: str
    plugin_id: str
    status: ProposalStatus
    review_packet: AuthoringReviewPacket
    created_by_client: ClientOrigin
    edit_count: int
    test_report: SandboxTestReport | None = None
    approval_receipt: ApprovalReceipt | None = None
    activation_receipt: ActivationReceipt | None = None
    declined_by_client: ClientOrigin | None = None
    decline_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ActivePluginState:
    """Canonical active/disabled/revoked state for a managed local plugin."""

    plugin_id: str
    version: str
    revision_digest: str
    enabled: bool
    revoked: bool
    target_dir: Path
    grant_id: str
    approved_grants: frozenset[Capability]
    hook_counts: Mapping[str, int]
    generation: int
    undo_depth: int


@dataclass(frozen=True, slots=True)
class ClientPluginView:
    """Read-only projection handed to Desktop or TUI from the single authoritative state."""

    client: ClientOrigin
    proposals: tuple[ProposalRecord, ...]
    active_plugins: tuple[ActivePluginState, ...]
    audit_count: int
