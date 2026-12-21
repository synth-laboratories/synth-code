"""Typed contracts and models for community plugin discovery and local marketplace distribution (SUB-606)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from synth_code.plugin_sdk.bundle_models import (
    InstallPreview,
    PackageProvenance,
)
from synth_code.plugin_sdk.compat import CompatibilityReport
from synth_code.plugin_sdk.contracts import (
    Capability,
    ClientSurface,
    ComputeMode,
    GrantRequestSpec,
    PlatformTarget,
    PluginKind,
    WorkspaceAccess,
)

__all__ = (
    "MARKETPLACE_CACHE_SCHEMA",
    "MARKETPLACE_CATALOG_SCHEMA",
    "PUBLIC_LAUNCH_HELD",
    "BrowseResult",
    "CatalogFilter",
    "CatalogListing",
    "CatalogRequest",
    "ImpactAction",
    "ImpactSeverity",
    "InstalledImpactNotice",
    "ListingArtifactKind",
    "MarketplaceError",
    "MarketplaceErrorCode",
    "MarketplaceInstallPreview",
    "MarketplaceState",
    "OutboundPrivacyAudit",
    "PackageSourceKind",
    "PublisherIdentity",
    "RequestedPermissionsSummary",
    "ResearchEnvironmentMeta",
    "ReviewDecision",
    "SubmissionStatus",
)

MARKETPLACE_CATALOG_SCHEMA = "synth-marketplace-catalog/v1"
MARKETPLACE_CACHE_SCHEMA = "synth-marketplace-cache/v1"
PUBLIC_LAUNCH_HELD = True

_PUBLISHER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_FORBIDDEN_READ_ONLY_CAPS: frozenset[Capability] = frozenset(
    {
        Capability.WORKSPACE_WRITE,
        Capability.NETWORK,
        Capability.SUBPROCESS,
        Capability.SECRETS_REF,
    }
)


class PackageSourceKind(StrEnum):
    BUNDLED = "bundled"
    LOCAL = "local"
    COMMUNITY = "community"


class ListingArtifactKind(StrEnum):
    PLUGIN = "plugin"
    RESEARCH_ENVIRONMENT = "research_environment"


class SubmissionStatus(StrEnum):
    SUBMITTED = "submitted"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    DEPRECATED = "deprecated"
    WITHDRAWN = "withdrawn"


class ImpactSeverity(StrEnum):
    NONE = "none"
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class ImpactAction(StrEnum):
    NO_ACTION = "no_action"
    UPGRADE_RECOMMENDED = "upgrade_recommended"
    DISABLE_OR_REMOVE_REQUIRED = "disable_or_remove_required"
    REVERIFY_REQUIRED = "reverify_required"


class MarketplaceState(StrEnum):
    ONLINE = "online"
    OFFLINE_CACHED = "offline_cached"
    OFFLINE_EMPTY = "offline_empty"
    DISABLED = "disabled"


class MarketplaceErrorCode(StrEnum):
    CATALOG_INVALID = "catalog_invalid"
    PUBLISHER_INVALID = "publisher_invalid"
    SUBMISSION_EXISTS = "submission_exists"
    LISTING_NOT_FOUND = "listing_not_found"
    INVALID_TRANSITION = "invalid_transition"
    COMPATIBILITY_REQUIRED = "compatibility_required"
    COMPATIBILITY_FAILED = "compatibility_failed"
    ARTIFACT_TAMPERED = "artifact_tampered"
    ARTIFACT_WITHDRAWN = "artifact_withdrawn"
    ARTIFACT_NOT_APPROVED = "artifact_not_approved"
    APPROVAL_DIGEST_MISMATCH = "approval_digest_mismatch"
    MARKETPLACE_DISABLED = "marketplace_disabled"
    MARKETPLACE_OFFLINE = "marketplace_offline"
    PRIVACY_VIOLATION = "privacy_violation"
    PUBLIC_LAUNCH_HELD = "public_launch_held"
    GRANT_SCOPE_EXCEEDED = "grant_scope_exceeded"
    EXTERNAL_PUBLICATION_FORBIDDEN = "external_publication_forbidden"


class MarketplaceError(ValueError):
    """Typed fail-closed error for local marketplace catalog, review, and client operations."""

    def __init__(
        self,
        code: MarketplaceErrorCode,
        subject: str,
        detail: str,
        *,
        expected: str | None = None,
        actual: str | None = None,
    ) -> None:
        self.code = code
        self.subject = subject
        self.detail = detail
        self.expected = expected
        self.actual = actual
        super().__init__(f"[{code.value}] {subject}: {detail}")

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code.value,
            "subject": self.subject,
            "detail": self.detail,
            "expected": self.expected,
            "actual": self.actual,
        }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_enum(enum_cls: type[StrEnum], raw: Any, *, field: str, subject: str) -> Any:
    if not isinstance(raw, str):
        raise MarketplaceError(
            MarketplaceErrorCode.CATALOG_INVALID,
            subject,
            f"field {field!r} must be a string, got {type(raw).__name__}",
        )
    try:
        return enum_cls(raw)
    except ValueError as exc:
        raise MarketplaceError(
            MarketplaceErrorCode.CATALOG_INVALID,
            subject,
            f"unknown {field} value {raw!r}",
            actual=raw,
        ) from exc


@dataclass(frozen=True, slots=True)
class PublisherIdentity:
    publisher_id: str
    display_name: str
    verified: bool = False
    contact: str | None = None
    key_fingerprint: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.publisher_id, str) or not _PUBLISHER_ID_RE.fullmatch(
            self.publisher_id
        ):
            raise MarketplaceError(
                MarketplaceErrorCode.PUBLISHER_INVALID,
                str(self.publisher_id),
                "publisher_id must match ^[a-z0-9][a-z0-9._-]{1,63}$",
            )
        if not isinstance(self.display_name, str) or not self.display_name.strip():
            raise MarketplaceError(
                MarketplaceErrorCode.PUBLISHER_INVALID,
                self.publisher_id,
                "publisher display_name must be non-empty",
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "publisher_id": self.publisher_id,
            "display_name": self.display_name,
            "verified": self.verified,
            "contact": self.contact,
            "key_fingerprint": self.key_fingerprint,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PublisherIdentity:
        return cls(
            publisher_id=str(data["publisher_id"]),
            display_name=str(data["display_name"]),
            verified=bool(data.get("verified", False)),
            contact=str(data["contact"]) if data.get("contact") is not None else None,
            key_fingerprint=(
                str(data["key_fingerprint"]) if data.get("key_fingerprint") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class RequestedPermissionsSummary:
    capabilities: frozenset[Capability]
    workspace_access: WorkspaceAccess
    network: bool
    compute_mode: ComputeMode
    max_seeds: int | None = None
    max_steps: int | None = None
    max_compute_usd: float | None = None

    @property
    def is_read_only_local(self) -> bool:
        return (
            self.workspace_access in (WorkspaceAccess.NONE, WorkspaceAccess.READ_ONLY)
            and not self.network
            and self.compute_mode is not ComputeMode.AUTO_BOUNDED
            and not (self.capabilities & _FORBIDDEN_READ_ONLY_CAPS)
        )

    @classmethod
    def from_grant_spec(cls, spec: GrantRequestSpec) -> RequestedPermissionsSummary:
        return cls(
            capabilities=frozenset(spec.capabilities),
            workspace_access=spec.workspace_access,
            network=spec.network,
            compute_mode=spec.compute_mode,
            max_seeds=spec.max_seeds,
            max_steps=spec.max_steps,
            max_compute_usd=spec.max_compute_usd,
        )

    def to_grant_spec(self) -> GrantRequestSpec:
        return GrantRequestSpec(
            capabilities=self.capabilities,
            workspace_access=self.workspace_access,
            network=self.network,
            compute_mode=self.compute_mode,
            max_seeds=self.max_seeds,
            max_steps=self.max_steps,
            max_compute_usd=self.max_compute_usd,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "capabilities": sorted(c.value for c in self.capabilities),
            "workspace_access": self.workspace_access.value,
            "network": self.network,
            "compute_mode": self.compute_mode.value,
            "max_seeds": self.max_seeds,
            "max_steps": self.max_steps,
            "max_compute_usd": self.max_compute_usd,
        }

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, subject: str = "permissions"
    ) -> RequestedPermissionsSummary:
        caps = frozenset(
            _parse_enum(Capability, c, field="capability", subject=subject)
            for c in data["capabilities"]
        )
        return cls(
            capabilities=caps,
            workspace_access=_parse_enum(
                WorkspaceAccess,
                data["workspace_access"],
                field="workspace_access",
                subject=subject,
            ),
            network=bool(data["network"]),
            compute_mode=_parse_enum(
                ComputeMode, data["compute_mode"], field="compute_mode", subject=subject
            ),
            max_seeds=int(data["max_seeds"]) if data.get("max_seeds") is not None else None,
            max_steps=int(data["max_steps"]) if data.get("max_steps") is not None else None,
            max_compute_usd=(
                float(data["max_compute_usd"])
                if data.get("max_compute_usd") is not None
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    decision_id: str
    reviewer: str
    from_status: SubmissionStatus
    to_status: SubmissionStatus
    artifact_digest: str
    decided_at: str
    reason: str
    replacement_version: str | None = None
    compatibility_report_digest: str | None = None
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "decision_id": self.decision_id,
            "reviewer": self.reviewer,
            "from_status": self.from_status.value,
            "to_status": self.to_status.value,
            "artifact_digest": self.artifact_digest,
            "decided_at": self.decided_at,
            "reason": self.reason,
            "replacement_version": self.replacement_version,
            "compatibility_report_digest": self.compatibility_report_digest,
            "notes": list(self.notes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, subject: str = "review") -> ReviewDecision:
        return cls(
            decision_id=str(data["decision_id"]),
            reviewer=str(data["reviewer"]),
            from_status=_parse_enum(
                SubmissionStatus, data["from_status"], field="from_status", subject=subject
            ),
            to_status=_parse_enum(
                SubmissionStatus, data["to_status"], field="to_status", subject=subject
            ),
            artifact_digest=str(data["artifact_digest"]),
            decided_at=str(data["decided_at"]),
            reason=str(data["reason"]),
            replacement_version=(
                str(data["replacement_version"])
                if data.get("replacement_version") is not None
                else None
            ),
            compatibility_report_digest=(
                str(data["compatibility_report_digest"])
                if data.get("compatibility_report_digest") is not None
                else None
            ),
            notes=tuple(str(n) for n in data.get("notes", ())),
        )


@dataclass(frozen=True, slots=True)
class ResearchEnvironmentMeta:
    environment_id: str
    included_plugins: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    views: tuple[str, ...] = ()
    workflows: tuple[str, ...] = ()
    evaluators: tuple[str, ...] = ()
    fixture_refs: tuple[str, ...] = ()
    max_seeds: int | None = None
    max_steps: int | None = None
    replay_mode: str = "recorded_replay"

    def __post_init__(self) -> None:
        if not self.environment_id or not self.environment_id.strip():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                "research_environment",
                "environment_id must be non-empty",
            )
        if self.replay_mode not in ("recorded_replay", "fresh_scoring"):
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                self.environment_id,
                f"invalid replay_mode {self.replay_mode!r}; expected 'recorded_replay' or 'fresh_scoring'",
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "environment_id": self.environment_id,
            "included_plugins": list(self.included_plugins),
            "roles": list(self.roles),
            "skills": list(self.skills),
            "views": list(self.views),
            "workflows": list(self.workflows),
            "evaluators": list(self.evaluators),
            "fixture_refs": list(self.fixture_refs),
            "max_seeds": self.max_seeds,
            "max_steps": self.max_steps,
            "replay_mode": self.replay_mode,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ResearchEnvironmentMeta:
        return cls(
            environment_id=str(data["environment_id"]),
            included_plugins=tuple(str(x) for x in data.get("included_plugins", ())),
            roles=tuple(str(x) for x in data.get("roles", ())),
            skills=tuple(str(x) for x in data.get("skills", ())),
            views=tuple(str(x) for x in data.get("views", ())),
            workflows=tuple(str(x) for x in data.get("workflows", ())),
            evaluators=tuple(str(x) for x in data.get("evaluators", ())),
            fixture_refs=tuple(str(x) for x in data.get("fixture_refs", ())),
            max_seeds=int(data["max_seeds"]) if data.get("max_seeds") is not None else None,
            max_steps=int(data["max_steps"]) if data.get("max_steps") is not None else None,
            replay_mode=str(data.get("replay_mode", "recorded_replay")),
        )


@dataclass(frozen=True, slots=True)
class CatalogListing:
    package_id: str
    version: str
    display_name: str
    description: str
    artifact_kind: ListingArtifactKind
    plugin_kind: PluginKind
    source_kind: PackageSourceKind
    status: SubmissionStatus
    publisher: PublisherIdentity
    content_digest: str
    archive_relpath: str
    executable: bool
    capabilities: frozenset[Capability]
    requested_permissions: RequestedPermissionsSummary
    compatibility_report: CompatibilityReport | None
    provenance: PackageProvenance
    surfaces: tuple[ClientSurface, ...]
    platforms: tuple[PlatformTarget, ...]
    tags: tuple[str, ...] = ()
    submitted_at: str = ""
    updated_at: str = ""
    approved_digest: str | None = None
    approval_id: str | None = None
    deprecated_reason: str | None = None
    replacement_version: str | None = None
    withdrawn_reason: str | None = None
    research_environment: ResearchEnvironmentMeta | None = None
    review_history: tuple[ReviewDecision, ...] = ()

    def __post_init__(self) -> None:
        if not self.package_id or not self.package_id.strip():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                "<listing>",
                "package_id must be non-empty",
            )
        if not _SHA256_RE.fullmatch(self.content_digest):
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                f"{self.package_id}@{self.version}",
                "content_digest must be a 64-character lowercase SHA-256 hex digest",
                actual=self.content_digest,
            )
        if not self.submitted_at:
            object.__setattr__(self, "submitted_at", _now_iso())
        if not self.updated_at:
            object.__setattr__(self, "updated_at", self.submitted_at)

    @property
    def is_compatible(self) -> bool:
        return bool(
            self.compatibility_report is not None
            and self.compatibility_report.compatible
            and self.compatibility_report.package_digest == self.content_digest
        )

    def to_ui_card(self) -> dict[str, object]:
        """Compact label/state payload for TUI and desktop views without instructional prose."""
        return {
            "package_id": self.package_id,
            "version": self.version,
            "display_name": self.display_name,
            "artifact_kind": self.artifact_kind.value,
            "source_kind": self.source_kind.value,
            "status": self.status.value,
            "publisher": self.publisher.display_name,
            "publisher_id": self.publisher.publisher_id,
            "publisher_verified": self.publisher.verified,
            "content_digest_short": self.content_digest[:12],
            "executable": self.executable,
            "capabilities": sorted(c.value for c in self.capabilities),
            "workspace_access": self.requested_permissions.workspace_access.value,
            "network": self.requested_permissions.network,
            "compute_mode": self.requested_permissions.compute_mode.value,
            "surfaces": [s.value for s in self.surfaces],
            "compatible": self.is_compatible,
            "replacement_version": self.replacement_version,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "package_id": self.package_id,
            "version": self.version,
            "display_name": self.display_name,
            "description": self.description,
            "artifact_kind": self.artifact_kind.value,
            "plugin_kind": self.plugin_kind.value,
            "source_kind": self.source_kind.value,
            "status": self.status.value,
            "publisher": self.publisher.to_dict(),
            "content_digest": self.content_digest,
            "archive_relpath": self.archive_relpath,
            "executable": self.executable,
            "capabilities": sorted(c.value for c in self.capabilities),
            "requested_permissions": self.requested_permissions.to_dict(),
            "compatibility_report": (
                self.compatibility_report.to_dict() if self.compatibility_report is not None else None
            ),
            "provenance": self.provenance.to_dict(),
            "surfaces": [s.value for s in self.surfaces],
            "platforms": [p.value for p in self.platforms],
            "tags": list(self.tags),
            "submitted_at": self.submitted_at,
            "updated_at": self.updated_at,
            "approved_digest": self.approved_digest,
            "approval_id": self.approval_id,
            "deprecated_reason": self.deprecated_reason,
            "replacement_version": self.replacement_version,
            "withdrawn_reason": self.withdrawn_reason,
            "research_environment": (
                self.research_environment.to_dict()
                if self.research_environment is not None
                else None
            ),
            "review_history": [r.to_dict() for r in self.review_history],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CatalogListing:
        subject = f"{data.get('package_id', '<unknown>')}@{data.get('version', '<unknown>')}"
        compat_raw = data.get("compatibility_report")
        compat_report: CompatibilityReport | None = None
        if compat_raw is not None:
            compat_report = CompatibilityReport.from_json(json.dumps(compat_raw))
        env_raw = data.get("research_environment")
        return cls(
            package_id=str(data["package_id"]),
            version=str(data["version"]),
            display_name=str(data["display_name"]),
            description=str(data["description"]),
            artifact_kind=_parse_enum(
                ListingArtifactKind, data["artifact_kind"], field="artifact_kind", subject=subject
            ),
            plugin_kind=_parse_enum(
                PluginKind, data["plugin_kind"], field="plugin_kind", subject=subject
            ),
            source_kind=_parse_enum(
                PackageSourceKind, data["source_kind"], field="source_kind", subject=subject
            ),
            status=_parse_enum(
                SubmissionStatus, data["status"], field="status", subject=subject
            ),
            publisher=PublisherIdentity.from_dict(data["publisher"]),
            content_digest=str(data["content_digest"]),
            archive_relpath=str(data.get("archive_relpath", "")),
            executable=bool(data["executable"]),
            capabilities=frozenset(
                _parse_enum(Capability, c, field="capability", subject=subject)
                for c in data["capabilities"]
            ),
            requested_permissions=RequestedPermissionsSummary.from_dict(
                data["requested_permissions"], subject=subject
            ),
            compatibility_report=compat_report,
            provenance=PackageProvenance.from_dict(data["provenance"]),
            surfaces=tuple(
                _parse_enum(ClientSurface, s, field="surface", subject=subject)
                for s in data["surfaces"]
            ),
            platforms=tuple(
                _parse_enum(PlatformTarget, p, field="platform", subject=subject)
                for p in data["platforms"]
            ),
            tags=tuple(str(t) for t in data.get("tags", ())),
            submitted_at=str(data["submitted_at"]),
            updated_at=str(data["updated_at"]),
            approved_digest=(
                str(data["approved_digest"]) if data.get("approved_digest") is not None else None
            ),
            approval_id=str(data["approval_id"]) if data.get("approval_id") is not None else None,
            deprecated_reason=(
                str(data["deprecated_reason"])
                if data.get("deprecated_reason") is not None
                else None
            ),
            replacement_version=(
                str(data["replacement_version"])
                if data.get("replacement_version") is not None
                else None
            ),
            withdrawn_reason=(
                str(data["withdrawn_reason"]) if data.get("withdrawn_reason") is not None else None
            ),
            research_environment=(
                ResearchEnvironmentMeta.from_dict(env_raw) if env_raw is not None else None
            ),
            review_history=tuple(
                ReviewDecision.from_dict(r, subject=subject)
                for r in data.get("review_history", ())
            ),
        )


@dataclass(frozen=True, slots=True)
class InstalledImpactNotice:
    package_id: str
    installed_version: str
    installed_digest: str
    catalog_status: SubmissionStatus
    severity: ImpactSeverity
    recommended_action: ImpactAction
    summary: str
    reason: str
    replacement_version: str | None = None
    affected_capabilities: frozenset[Capability] = frozenset()
    can_continue_offline: bool = True
    digest_mismatch: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "package_id": self.package_id,
            "installed_version": self.installed_version,
            "installed_digest": self.installed_digest,
            "catalog_status": self.catalog_status.value,
            "severity": self.severity.value,
            "recommended_action": self.recommended_action.value,
            "summary": self.summary,
            "reason": self.reason,
            "replacement_version": self.replacement_version,
            "affected_capabilities": sorted(c.value for c in self.affected_capabilities),
            "can_continue_offline": self.can_continue_offline,
            "digest_mismatch": self.digest_mismatch,
        }


@dataclass(frozen=True, slots=True)
class CatalogFilter:
    query: str | None = None
    source_kind: PackageSourceKind | None = None
    artifact_kind: ListingArtifactKind | None = None
    surface: ClientSurface | None = None
    capability: Capability | None = None
    status: SubmissionStatus | None = None
    publisher_id: str | None = None
    compatible_only: bool = False
    include_unapproved: bool = False


@dataclass(frozen=True, slots=True)
class CatalogRequest:
    """Strictly allow-listed outbound catalog request carrying zero private project data."""

    operation: str
    request_id: str
    client_sdk_api: int
    host_version: str
    platform: PlatformTarget
    query: str | None = None
    source_kind: PackageSourceKind | None = None
    artifact_kind: ListingArtifactKind | None = None
    surface: ClientSurface | None = None
    capability: Capability | None = None
    status: SubmissionStatus | None = None
    package_id: str | None = None
    version: str | None = None
    cached_revision: int | None = None

    def to_wire_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "operation": self.operation,
            "request_id": self.request_id,
            "client_sdk_api": self.client_sdk_api,
            "host_version": self.host_version,
            "platform": self.platform.value,
        }
        if self.query is not None:
            payload["query"] = self.query
        if self.source_kind is not None:
            payload["source_kind"] = self.source_kind.value
        if self.artifact_kind is not None:
            payload["artifact_kind"] = self.artifact_kind.value
        if self.surface is not None:
            payload["surface"] = self.surface.value
        if self.capability is not None:
            payload["capability"] = self.capability.value
        if self.status is not None:
            payload["status"] = self.status.value
        if self.package_id is not None:
            payload["package_id"] = self.package_id
        if self.version is not None:
            payload["version"] = self.version
        if self.cached_revision is not None:
            payload["cached_revision"] = self.cached_revision
        return payload


@dataclass(frozen=True, slots=True)
class OutboundPrivacyAudit:
    requests_inspected: int
    blocked_requests: int
    checked_markers: tuple[str, ...]
    leaked_findings: tuple[str, ...]
    passed: bool


@dataclass(frozen=True, slots=True)
class BrowseResult:
    state: MarketplaceState
    public_launch_held: bool
    catalog_revision: int | None
    from_cache: bool
    listings: tuple[CatalogListing, ...]
    source_counts: Mapping[str, int]
    status_label: str


@dataclass(frozen=True, slots=True)
class MarketplaceInstallPreview:
    listing: CatalogListing
    install_preview: InstallPreview
    compatibility_report: CompatibilityReport | None
    compatibility_valid: bool
    compatibility_reasons: tuple[str, ...]
    read_only_local_compatible: bool
    warnings: tuple[str, ...]
