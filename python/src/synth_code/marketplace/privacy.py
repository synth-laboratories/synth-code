"""Outbound privacy guard, atomic local persistence, and read-only bundled/local source discovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synth_code.plugin_registry import list_plugins as list_registry_plugins
from synth_code.plugin_registry_types import PluginOrigin, RegistryContext
from synth_code.plugin_sdk.bundle_models import PackageProvenance
from synth_code.plugin_sdk.contracts import (
    Capability,
    ClientSurface,
    ComputeMode,
    PlatformTarget,
    PluginKind,
    WorkspaceAccess,
)
from synth_code.plugin_sdk.runtime import compute_plugin_tree_digest, discover_plugins

from .models import (
    CatalogListing,
    CatalogRequest,
    ListingArtifactKind,
    MarketplaceError,
    MarketplaceErrorCode,
    OutboundPrivacyAudit,
    PackageSourceKind,
    PublisherIdentity,
    RequestedPermissionsSummary,
    SubmissionStatus,
)

__all__ = (
    "PrivacyGuard",
    "atomic_write_json",
    "discover_bundled_listings",
    "discover_local_listings",
)

_MACOS_HOME_PREFIX = "/" + "Users" + "/"
_LINUX_HOME_PREFIX = "/" + "home" + "/"

_FORBIDDEN_OUTBOUND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unix_home_path", re.compile(rf"(?:{_MACOS_HOME_PREFIX}|{_LINUX_HOME_PREFIX})[^\s\"']+")),
    ("windows_home_path", re.compile(r"[A-Za-z]:\\Users\\[^\s\"']+")),
    ("api_key_sk", re.compile(r"sk-[A-Za-z0-9_-]{12,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}")),
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{12,}")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
)


def atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """Persist JSON atomically via mkstemp + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _sha256_or_derive(candidate: str | None, seed: str) -> str:
    if candidate and len(candidate) == 64 and all(c in "0123456789abcdef" for c in candidate):
        return candidate
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class PrivacyGuard:
    """Enforces zero private project paths, files, credentials, or session text in catalog requests."""

    def __init__(self, sensitive_markers: Sequence[str] = ()) -> None:
        cleaned = tuple(
            sorted({m for m in sensitive_markers if isinstance(m, str) and len(m) >= 4})
        )
        self._markers: tuple[str, ...] = cleaned
        self._recorded: list[CatalogRequest] = []
        self._blocked_count = 0

    @property
    def checked_markers(self) -> tuple[str, ...]:
        return self._markers

    @property
    def recorded_requests(self) -> tuple[CatalogRequest, ...]:
        return tuple(self._recorded)

    def _scan_payload(self, serialized: str) -> list[str]:
        findings: list[str] = []
        lowered = serialized.lower()
        for marker in self._markers:
            if marker in serialized or marker.lower() in lowered:
                marker_hash = hashlib.sha256(marker.encode("utf-8")).hexdigest()[:8]
                findings.append(f"sensitive_marker:{marker_hash}")
        for name, pattern in _FORBIDDEN_OUTBOUND_PATTERNS:
            if pattern.search(serialized):
                findings.append(f"pattern:{name}")
        return findings

    def inspect_and_record(self, request: CatalogRequest) -> bytes:
        """Validate outbound CatalogRequest before dispatch; fail closed on any leakage."""
        wire = request.to_wire_dict()
        serialized = json.dumps(wire, sort_keys=True, separators=(",", ":"))
        findings = self._scan_payload(serialized)
        if findings:
            self._blocked_count += 1
            raise MarketplaceError(
                MarketplaceErrorCode.PRIVACY_VIOLATION,
                request.operation,
                f"outbound catalog request blocked due to private data match ({', '.join(findings)})",
            )
        self._recorded.append(request)
        return serialized.encode("utf-8")

    def audit(self) -> OutboundPrivacyAudit:
        leaked: list[str] = []
        for req in self._recorded:
            serialized = json.dumps(req.to_wire_dict(), sort_keys=True, separators=(",", ":"))
            for finding in self._scan_payload(serialized):
                leaked.append(f"{req.request_id}:{finding}")
        return OutboundPrivacyAudit(
            requests_inspected=len(self._recorded),
            blocked_requests=self._blocked_count,
            checked_markers=self._markers,
            leaked_findings=tuple(leaked),
            passed=not leaked,
        )


def discover_bundled_listings(workspace: Path) -> tuple[CatalogListing, ...]:
    """Project bundled packs from the unified plugin registry (metadata-only, zero code exec)."""
    result = list_registry_plugins(
        RegistryContext(workspace=workspace),
        origin=PluginOrigin.BUILT_IN,
        include_unavailable=True,
    )
    publisher = PublisherIdentity(
        publisher_id="synth-bundled",
        display_name="Synth Bundled",
        verified=True,
    )
    now = datetime.now(UTC).isoformat()
    listings: list[CatalogListing] = []
    for rec in result.plugins:
        digest = _sha256_or_derive(
            rec.identity.revision,
            f"bundled:{rec.id}:{rec.identity.version}:{rec.identity.revision or ''}",
        )
        caps: set[Capability] = set()
        for perm in rec.permissions:
            try:
                caps.add(Capability(perm))
            except ValueError:
                continue
        perms = RequestedPermissionsSummary(
            capabilities=frozenset(caps),
            workspace_access=(
                WorkspaceAccess.READ_ONLY
                if Capability.WORKSPACE_READ in caps
                else WorkspaceAccess.NONE
            ),
            network=Capability.NETWORK in caps,
            compute_mode=(
                ComputeMode.ON_REQUEST
                if Capability.COMPUTE_REQUEST in caps
                else ComputeMode.DISABLED
            ),
        )
        listings.append(
            CatalogListing(
                package_id=rec.id,
                version=rec.identity.version,
                display_name=rec.id,
                description=f"Bundled Synth Code package ({rec.identity.packaging.value})",
                artifact_kind=ListingArtifactKind.PLUGIN,
                plugin_kind=PluginKind.MULTI_CLIENT,
                source_kind=PackageSourceKind.BUNDLED,
                status=SubmissionStatus.APPROVED,
                publisher=publisher,
                content_digest=digest,
                archive_relpath="",
                executable=True,
                capabilities=frozenset(caps),
                requested_permissions=perms,
                compatibility_report=None,
                provenance=PackageProvenance(
                    source_type="bundled",
                    source_uri=f"bundled://{rec.id}@{rec.identity.version}",
                    publisher=publisher.publisher_id,
                    built_at=now,
                ),
                surfaces=(ClientSurface.HEADLESS, ClientSurface.TUI, ClientSurface.DESKTOP),
                platforms=(PlatformTarget.ANY,),
                tags=("bundled", rec.identity.edition_scope.value),
                submitted_at=now,
                updated_at=now,
                approved_digest=digest,
            )
        )
    return tuple(listings)


def discover_local_listings(
    project_root: Path, *, user_root: Path | None = None
) -> tuple[CatalogListing, ...]:
    """Discover local project and user plugins without executing checkout code."""
    discovered = discover_plugins(project_root, user_root=user_root)
    now = datetime.now(UTC).isoformat()
    listings: list[CatalogListing] = []
    for item in discovered:
        manifest = item.manifest
        digest = compute_plugin_tree_digest(item.path)
        pub_id = (
            re.sub(r"[^a-z0-9._-]+", "-", manifest.author.strip().lower()).strip("-")
            or "local-author"
        )
        if len(pub_id) < 2:
            pub_id = f"{pub_id}-local"
        publisher = PublisherIdentity(
            publisher_id=pub_id[:64],
            display_name=manifest.author,
            verified=False,
        )
        listings.append(
            CatalogListing(
                package_id=manifest.id,
                version=manifest.version,
                display_name=manifest.id,
                description=manifest.description,
                artifact_kind=ListingArtifactKind.PLUGIN,
                plugin_kind=manifest.kind,
                source_kind=PackageSourceKind.LOCAL,
                status=SubmissionStatus.APPROVED,
                publisher=publisher,
                content_digest=digest,
                archive_relpath="",
                executable=manifest.executable,
                capabilities=frozenset(manifest.grants.capabilities),
                requested_permissions=RequestedPermissionsSummary.from_grant_spec(manifest.grants),
                compatibility_report=None,
                provenance=PackageProvenance(
                    source_type="local_directory",
                    source_uri=f"local-scope://{item.scope.value}/{manifest.id}",
                    publisher=publisher.publisher_id,
                    built_at=now,
                ),
                surfaces=manifest.surfaces,
                platforms=manifest.platforms,
                tags=("local", item.scope.value),
                submitted_at=now,
                updated_at=now,
                approved_digest=digest,
            )
        )
    return tuple(listings)
