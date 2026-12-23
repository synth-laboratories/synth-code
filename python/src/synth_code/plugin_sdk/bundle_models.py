"""Typed models for plugin bundles, locks, provenance, trust decisions, and install state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..versioning import HOST_RELEASE
from .contracts import (
    Capability,
    ClientSurface,
    ComputeMode,
    GrantRequestSpec,
    PlatformTarget,
    PluginKind,
    PluginManifest,
    WorkspaceAccess,
)

__all__ = (
    "BUNDLE_LOCK_FILENAME",
    "BUNDLE_SCHEMA_VERSION",
    "BundleFormat",
    "BundleMetadata",
    "GrantDiff",
    "InstallPreview",
    "InstalledPackageRecord",
    "LockedDependency",
    "PackageCompatibility",
    "PackageError",
    "PackageErrorCode",
    "PackageProvenance",
    "RecoveryReceipt",
    "RegistryEntry",
    "RemovalReceipt",
    "ResolvedDependency",
    "RevocationRecord",
    "TrustDecision",
    "VerifiedBundle",
)

BUNDLE_SCHEMA_VERSION = "synth-plugin-bundle/v1"
BUNDLE_LOCK_FILENAME = "bundle.lock.json"

class BundleFormat(StrEnum):
    DIRECTORY = "directory"
    TAR_GZ = "tar_gz"
    ZIP = "zip"
    DATA_ONLY_PACK = "data_only_pack"


class PackageErrorCode(StrEnum):
    UNSAFE_PATH = "unsafe_path"
    DIGEST_MISMATCH = "digest_mismatch"
    BUNDLE_INVALID = "bundle_invalid"
    CAPABILITY_UNKNOWN = "capability_unknown"
    PRIVATE_SDK_FORBIDDEN = "private_sdk_forbidden"
    DEPENDENCY_INCOMPATIBLE = "dependency_incompatible"
    HOST_INCOMPATIBLE = "host_incompatible"
    RELEASE_REVOKED = "release_revoked"
    TRUST_REQUIRED = "trust_required"
    GRANTS_NOT_APPROVED = "grants_not_approved"
    NOT_INSTALLED = "not_installed"
    ALREADY_INSTALLED = "already_installed"
    ROLLBACK_UNAVAILABLE = "rollback_unavailable"
    RECOVERY_FAILED = "recovery_failed"
    STORE_INVALID = "store_invalid"


class PackageError(ValueError):
    """Typed fail-closed error for packaging, verification, and installation."""

    def __init__(
        self,
        code: PackageErrorCode,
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


@dataclass(frozen=True, slots=True)
class LockedDependency:
    package_id: str
    version_range: str
    resolved_version: str | None
    optional: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "package_id": self.package_id,
            "version_range": self.version_range,
            "resolved_version": self.resolved_version,
            "optional": self.optional,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LockedDependency:
        return cls(
            package_id=str(data["package_id"]),
            version_range=str(data["version_range"]),
            resolved_version=(
                str(data["resolved_version"]) if data.get("resolved_version") is not None else None
            ),
            optional=bool(data.get("optional", False)),
        )


@dataclass(frozen=True, slots=True)
class PackageProvenance:
    source_type: str
    source_uri: str
    publisher: str
    built_at: str
    builder_version: str = f"synth-plugin-sdk/{HOST_RELEASE}"
    git_commit: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "source_type": self.source_type,
            "source_uri": self.source_uri,
            "publisher": self.publisher,
            "built_at": self.built_at,
            "builder_version": self.builder_version,
            "git_commit": self.git_commit,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PackageProvenance:
        return cls(
            source_type=str(data["source_type"]),
            source_uri=str(data["source_uri"]),
            publisher=str(data["publisher"]),
            built_at=str(data["built_at"]),
            builder_version=str(data.get("builder_version", "synth-plugin-sdk/0.0.6")),
            git_commit=str(data["git_commit"]) if data.get("git_commit") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class PackageCompatibility:
    sdk_api: int
    min_host_version: str
    surfaces: tuple[ClientSurface, ...]
    platforms: tuple[PlatformTarget, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "sdk_api": self.sdk_api,
            "min_host_version": self.min_host_version,
            "surfaces": [s.value for s in self.surfaces],
            "platforms": [p.value for p in self.platforms],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PackageCompatibility:
        return cls(
            sdk_api=int(data["sdk_api"]),
            min_host_version=str(data["min_host_version"]),
            surfaces=tuple(ClientSurface(s) for s in data["surfaces"]),
            platforms=tuple(PlatformTarget(p) for p in data["platforms"]),
        )


@dataclass(frozen=True, slots=True)
class BundleMetadata:
    schema: str
    plugin_id: str
    version: str
    kind: PluginKind
    executable: bool
    content_digest: str
    file_digests: Mapping[str, str]
    dependency_lock: tuple[LockedDependency, ...]
    provenance: PackageProvenance
    compatibility: PackageCompatibility
    requested_grants: GrantRequestSpec

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "plugin_id": self.plugin_id,
            "version": self.version,
            "kind": self.kind.value,
            "executable": self.executable,
            "content_digest": self.content_digest,
            "file_digests": dict(sorted(self.file_digests.items())),
            "dependency_lock": [d.to_dict() for d in self.dependency_lock],
            "provenance": self.provenance.to_dict(),
            "compatibility": self.compatibility.to_dict(),
            "requested_grants": {
                "capabilities": sorted(c.value for c in self.requested_grants.capabilities),
                "workspace_access": self.requested_grants.workspace_access.value,
                "network": self.requested_grants.network,
                "compute_mode": self.requested_grants.compute_mode.value,
                "max_seeds": self.requested_grants.max_seeds,
                "max_steps": self.requested_grants.max_steps,
                "max_compute_usd": self.requested_grants.max_compute_usd,
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BundleMetadata:
        if data.get("schema") != BUNDLE_SCHEMA_VERSION:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                BUNDLE_LOCK_FILENAME,
                f"unsupported bundle schema {data.get('schema')!r}",
            )
        grants_raw = data["requested_grants"]
        caps: set[Capability] = set()
        for raw_cap in grants_raw["capabilities"]:
            try:
                caps.add(Capability(raw_cap))
            except ValueError as exc:
                raise PackageError(
                    PackageErrorCode.CAPABILITY_UNKNOWN,
                    str(data.get("plugin_id", "<unknown>")),
                    f"unknown required capability {raw_cap!r}",
                    actual=str(raw_cap),
                ) from exc
        return cls(
            schema=str(data["schema"]),
            plugin_id=str(data["plugin_id"]),
            version=str(data["version"]),
            kind=PluginKind(data["kind"]),
            executable=bool(data["executable"]),
            content_digest=str(data["content_digest"]),
            file_digests=dict(data["file_digests"]),
            dependency_lock=tuple(LockedDependency.from_dict(d) for d in data["dependency_lock"]),
            provenance=PackageProvenance.from_dict(data["provenance"]),
            compatibility=PackageCompatibility.from_dict(data["compatibility"]),
            requested_grants=GrantRequestSpec(
                capabilities=frozenset(caps),
                workspace_access=WorkspaceAccess(grants_raw["workspace_access"]),
                network=bool(grants_raw["network"]),
                compute_mode=ComputeMode(grants_raw["compute_mode"]),
                max_seeds=grants_raw.get("max_seeds"),
                max_steps=grants_raw.get("max_steps"),
                max_compute_usd=grants_raw.get("max_compute_usd"),
            ),
        )


@dataclass(frozen=True, slots=True)
class VerifiedBundle:
    metadata: BundleMetadata
    manifest: PluginManifest | None
    source_format: BundleFormat
    source_path: Path
    payload_files: Mapping[str, bytes]


@dataclass(frozen=True, slots=True)
class ResolvedDependency:
    package_id: str
    version_range: str
    resolved_version: str | None
    optional: bool
    satisfied: bool


@dataclass(frozen=True, slots=True)
class GrantDiff:
    added_capabilities: frozenset[Capability]
    removed_capabilities: frozenset[Capability]
    unchanged_capabilities: frozenset[Capability]
    workspace_access_before: WorkspaceAccess
    workspace_access_after: WorkspaceAccess
    network_before: bool
    network_after: bool
    compute_mode_before: ComputeMode
    compute_mode_after: ComputeMode
    widens_grants: bool


@dataclass(frozen=True, slots=True)
class InstallPreview:
    plugin_id: str
    version: str
    previous_version: str | None
    source_format: BundleFormat
    source_ref: str
    content_digest: str
    previous_digest: str | None
    executable: bool
    kind: PluginKind
    resolved_dependencies: tuple[ResolvedDependency, ...]
    grant_diff: GrantDiff
    requires_trust_decision: bool


@dataclass(frozen=True, slots=True)
class TrustDecision:
    approved: bool
    expected_digest: str
    approved_capabilities: frozenset[Capability]
    reviewer: str
    decided_at: str = ""

    def __post_init__(self) -> None:
        if not self.decided_at:
            object.__setattr__(self, "decided_at", datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, object]:
        return {
            "approved": self.approved,
            "expected_digest": self.expected_digest,
            "approved_capabilities": sorted(c.value for c in self.approved_capabilities),
            "reviewer": self.reviewer,
            "decided_at": self.decided_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrustDecision:
        return cls(
            approved=bool(data["approved"]),
            expected_digest=str(data["expected_digest"]),
            approved_capabilities=frozenset(
                Capability(c) for c in data["approved_capabilities"]
            ),
            reviewer=str(data["reviewer"]),
            decided_at=str(data["decided_at"]),
        )


@dataclass(frozen=True, slots=True)
class InstalledPackageRecord:
    plugin_id: str
    version: str
    kind: PluginKind
    executable: bool
    content_digest: str
    install_dir: str
    source_ref: str
    approved_grants: frozenset[Capability]
    trust_decision: TrustDecision | None
    installed_at: str
    dependency_lock: tuple[LockedDependency, ...]
    # The project's store names an approval that does not count here. Read, never written.
    earlier_approval: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "plugin_id": self.plugin_id,
            "version": self.version,
            "kind": self.kind.value,
            "executable": self.executable,
            "content_digest": self.content_digest,
            "install_dir": self.install_dir,
            "source_ref": self.source_ref,
            "approved_grants": sorted(c.value for c in self.approved_grants),
            "trust_decision": self.trust_decision.to_dict() if self.trust_decision else None,
            "installed_at": self.installed_at,
            "dependency_lock": [d.to_dict() for d in self.dependency_lock],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InstalledPackageRecord:
        return cls(
            plugin_id=str(data["plugin_id"]),
            version=str(data["version"]),
            kind=PluginKind(data["kind"]),
            executable=bool(data["executable"]),
            content_digest=str(data["content_digest"]),
            install_dir=str(data["install_dir"]),
            source_ref=str(data["source_ref"]),
            approved_grants=frozenset(Capability(c) for c in data["approved_grants"]),
            trust_decision=(
                TrustDecision.from_dict(data["trust_decision"])
                if data.get("trust_decision") is not None
                else None
            ),
            installed_at=str(data["installed_at"]),
            dependency_lock=tuple(LockedDependency.from_dict(d) for d in data["dependency_lock"]),
        )


@dataclass(frozen=True, slots=True)
class RecoveryReceipt:
    tx_id: str
    plugin_id: str
    recovered_to_version: str | None
    recovered_to_digest: str | None
    interrupted_phase: str
    cleaned_staging: bool


@dataclass(frozen=True, slots=True)
class RemovalReceipt:
    plugin_id: str
    removed_version: str
    removed_digest: str
    user_data_preserved: bool
    user_data_dir: Path


@dataclass(frozen=True, slots=True)
class RevocationRecord:
    plugin_id: str
    version: str | None
    content_digest: str | None
    reason: str
    revoked_at: str


@dataclass(frozen=True, slots=True)
class RegistryEntry:
    plugin_id: str
    version: str
    content_digest: str
    archive_relpath: str
    kind: PluginKind
    executable: bool
    provenance: PackageProvenance
    compatibility: PackageCompatibility


