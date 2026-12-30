"""Marketplace discovery client, offline/disabled handling, and clean-project install lifecycle (SUB-606)."""

from __future__ import annotations

import hmac
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synth_code.plugin_runtime.confined import ConfinedPluginHost
from synth_code.plugin_sdk.approvals import ApprovalBook, approves
from synth_code.plugin_sdk.bundle import verify_bundle
from synth_code.plugin_sdk.bundle_models import (
    InstalledPackageRecord,
    PackageError,
    PackageErrorCode,
    RemovalReceipt,
    TrustDecision,
    VerifiedBundle,
)
from synth_code.plugin_sdk.compat import HostCompatibilityProfile
from synth_code.plugin_sdk.contracts import (
    Capability,
    ClientSurface,
    PlatformTarget,
    parse_semver,
)
from synth_code.plugin_sdk.packaging import PackageManager
from synth_code.plugin_sdk.runtime import (
    PluginLoadReceipt,
    compute_plugin_tree_digest,
)

from .catalog import LocalMarketplaceCatalog
from .models import (
    MARKETPLACE_CACHE_SCHEMA,
    PUBLIC_LAUNCH_HELD,
    BrowseResult,
    CatalogFilter,
    CatalogListing,
    CatalogRequest,
    InstalledImpactNotice,
    ListingArtifactKind,
    MarketplaceError,
    MarketplaceErrorCode,
    MarketplaceInstallPreview,
    MarketplaceState,
    OutboundPrivacyAudit,
    PackageSourceKind,
    SubmissionStatus,
)
from .privacy import (
    PrivacyGuard,
    atomic_write_json,
    discover_bundled_listings,
    discover_local_listings,
)
from .review import compute_installed_impact

__all__ = (
    "MarketplaceClient",
    "PrivacyGuard",
    "discover_bundled_listings",
    "discover_local_listings",
)

_FORBIDDEN_READ_ONLY_CAPS: frozenset[Capability] = frozenset(
    {
        Capability.WORKSPACE_WRITE,
        Capability.NETWORK,
        Capability.SUBPROCESS,
        Capability.SECRETS_REF,
    }
)


def _matches_filter(listing: CatalogListing, filt: CatalogFilter) -> bool:
    if (
        not filt.include_unapproved
        and listing.source_kind is PackageSourceKind.COMMUNITY
        and filt.status is None
        and listing.status not in (SubmissionStatus.APPROVED, SubmissionStatus.DEPRECATED)
    ):
        return False
    if filt.source_kind is not None and listing.source_kind is not filt.source_kind:
        return False
    if filt.artifact_kind is not None and listing.artifact_kind is not filt.artifact_kind:
        return False
    if filt.surface is not None and filt.surface not in listing.surfaces:
        return False
    if filt.capability is not None and filt.capability not in listing.capabilities:
        return False
    if filt.status is not None and listing.status is not filt.status:
        return False
    if filt.publisher_id is not None and listing.publisher.publisher_id != filt.publisher_id:
        return False
    if filt.compatible_only and not listing.is_compatible:
        return False
    if filt.query:
        needle = filt.query.strip().lower()
        haystack = " ".join(
            [
                listing.package_id,
                listing.display_name,
                listing.description,
                listing.publisher.publisher_id,
                listing.publisher.display_name,
                *listing.tags,
            ]
        ).lower()
        if needle not in haystack:
            return False
    return True


class MarketplaceClient:
    """Clean-project marketplace client with offline cache, disabled mode, and privacy guard."""

    def __init__(
        self,
        project_root: Path,
        *,
        catalog: LocalMarketplaceCatalog | None = None,
        store_root: Path,
        cache_dir: Path | None = None,
        enabled: bool = True,
        offline: bool = False,
        profile: HostCompatibilityProfile | None = None,
        bundled_listings: Sequence[CatalogListing] = (),
        auto_discover_bundled: bool = False,
        user_plugins_root: Path | None = None,
        sensitive_markers: Sequence[str] = (),
        platform: PlatformTarget = PlatformTarget.DARWIN_ARM64,
    ) -> None:
        self.project_root = project_root.resolve()
        self.store_root = store_root.resolve()
        self.cache_dir = (
            cache_dir.resolve()
            if cache_dir is not None
            else (self.store_root / "cache").resolve()
        )
        self._cache_path = self.cache_dir / "catalog_cache.json"
        self._catalog = catalog
        self._enabled = enabled
        self._offline = offline
        self.profile = profile or HostCompatibilityProfile()
        self.platform = platform
        self._bundled_listings = tuple(bundled_listings)
        self._auto_discover_bundled = auto_discover_bundled
        self._user_plugins_root = user_plugins_root
        self.package_manager = PackageManager(
            self.store_root,
            host_version=self.profile.host_version,
            host_api_version=self.profile.sdk_api_version,
            available_dependencies=self.profile.available_dependencies,
        )

        auto_markers: list[str] = [str(self.project_root), str(Path.home())]
        if len(self.project_root.name) >= 4:
            auto_markers.append(self.project_root.name)
        auto_markers.extend(sensitive_markers)
        self._privacy_guard = PrivacyGuard(auto_markers)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def offline(self) -> bool:
        return self._offline

    @property
    def public_launch_held(self) -> bool:
        return PUBLIC_LAUNCH_HELD

    @property
    def recorded_requests(self) -> tuple[CatalogRequest, ...]:
        return self._privacy_guard.recorded_requests

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled

    def set_offline(self, offline: bool) -> None:
        self._offline = offline

    def privacy_audit(self) -> OutboundPrivacyAudit:
        return self._privacy_guard.audit()

    def user_data_dir(self, package_id: str) -> Path:
        return self.package_manager.user_data_dir(package_id)

    def _read_cache(self) -> dict[str, Any] | None:
        if not self._cache_path.is_file():
            return None
        doc = json.loads(self._cache_path.read_text(encoding="utf-8"))
        if doc.get("schema") != MARKETPLACE_CACHE_SCHEMA:
            return None
        return doc

    def _write_cache(self, snapshot: Mapping[str, Any]) -> None:
        atomic_write_json(
            self._cache_path,
            {
                "schema": MARKETPLACE_CACHE_SCHEMA,
                "cached_at": datetime.now(UTC).isoformat(),
                "snapshot": dict(snapshot),
            },
        )

    def _make_request(
        self,
        operation: str,
        *,
        filt: CatalogFilter | None = None,
        package_id: str | None = None,
        version: str | None = None,
    ) -> CatalogRequest:
        cached = self._read_cache()
        cached_rev = (
            int(cached["snapshot"]["catalog_revision"])
            if cached is not None and "snapshot" in cached
            else None
        )
        req = CatalogRequest(
            operation=operation,
            request_id=f"mkt-{uuid.uuid4().hex[:12]}",
            client_sdk_api=self.profile.sdk_api_version,
            host_version=self.profile.host_version,
            platform=self.platform,
            query=filt.query if filt else None,
            source_kind=filt.source_kind if filt else None,
            artifact_kind=filt.artifact_kind if filt else None,
            surface=filt.surface if filt else None,
            capability=filt.capability if filt else None,
            status=filt.status if filt else None,
            package_id=package_id,
            version=version,
            cached_revision=cached_rev,
        )
        self._privacy_guard.inspect_and_record(req)
        return req

    def _bundled_and_local_listings(self) -> list[CatalogListing]:
        items: list[CatalogListing] = list(self._bundled_listings)
        if self._auto_discover_bundled and not items:
            items.extend(discover_bundled_listings(self.project_root))
        items.extend(
            discover_local_listings(self.project_root, user_root=self._user_plugins_root)
        )
        return items

    def _load_community_snapshot(
        self, *, operation: str, filt: CatalogFilter | None = None
    ) -> tuple[MarketplaceState, dict[str, Any] | None, bool]:
        if not self._enabled:
            return MarketplaceState.DISABLED, None, False
        if self._offline or self._catalog is None:
            cached = self._read_cache()
            if cached is not None and isinstance(cached.get("snapshot"), dict):
                return MarketplaceState.OFFLINE_CACHED, cached["snapshot"], True
            return MarketplaceState.OFFLINE_EMPTY, None, False

        self._make_request(operation, filt=filt)
        snapshot = self._catalog.export_public_snapshot()
        self._write_cache(snapshot)
        return MarketplaceState.ONLINE, snapshot, False

    def browse(self, filter_spec: CatalogFilter | None = None) -> BrowseResult:
        """Browse bundled, local, and community listings with offline and disabled support."""
        filt = filter_spec or CatalogFilter()
        state, snapshot, from_cache = self._load_community_snapshot(operation="browse", filt=filt)
        combined = self._bundled_and_local_listings()
        revision: int | None = None
        if snapshot is not None:
            revision = int(snapshot.get("catalog_revision", 0))
            for raw in snapshot.get("listings", ()):
                combined.append(CatalogListing.from_dict(raw))

        filtered = tuple(
            sorted(
                (item for item in combined if _matches_filter(item, filt)),
                key=lambda item: (item.source_kind.value, item.package_id, item.version),
            )
        )
        counts = {
            kind.value: sum(1 for x in filtered if x.source_kind is kind)
            for kind in (PackageSourceKind.BUNDLED, PackageSourceKind.LOCAL, PackageSourceKind.COMMUNITY)
        }
        labels = {
            MarketplaceState.ONLINE: "Online (local catalog · public launch held)",
            MarketplaceState.OFFLINE_CACHED: "Offline (cached catalog)",
            MarketplaceState.OFFLINE_EMPTY: "Offline (no cache)",
            MarketplaceState.DISABLED: "Marketplace disabled",
        }
        return BrowseResult(
            state=state,
            public_launch_held=PUBLIC_LAUNCH_HELD,
            catalog_revision=revision,
            from_cache=from_cache,
            listings=filtered,
            source_counts=counts,
            status_label=labels[state],
        )

    def search(
        self,
        query: str,
        *,
        source_kind: PackageSourceKind | None = None,
        artifact_kind: ListingArtifactKind | None = None,
        surface: ClientSurface | None = None,
        capability: Capability | None = None,
        status: SubmissionStatus | None = None,
        publisher_id: str | None = None,
        compatible_only: bool = False,
        include_unapproved: bool = False,
    ) -> BrowseResult:
        return self.browse(
            CatalogFilter(
                query=query,
                source_kind=source_kind,
                artifact_kind=artifact_kind,
                surface=surface,
                capability=capability,
                status=status,
                publisher_id=publisher_id,
                compatible_only=compatible_only,
                include_unapproved=include_unapproved,
            )
        )

    def inspect(
        self,
        package_id: str,
        version: str | None = None,
        *,
        source_kind: PackageSourceKind | None = None,
        include_unapproved: bool = True,
    ) -> CatalogListing:
        result = self.browse(
            CatalogFilter(source_kind=source_kind, include_unapproved=include_unapproved)
        )
        matches = [
            item
            for item in result.listings
            if item.package_id == package_id and (version is None or item.version == version)
        ]
        if not matches:
            raise MarketplaceError(
                MarketplaceErrorCode.LISTING_NOT_FOUND,
                f"{package_id}@{version or 'latest'}",
                f"no plugin in the marketplace is named {package_id}",
            )
        return max(matches, key=lambda item: parse_semver(item.version, plugin_id=item.package_id))

    def _require_online_catalog(self, subject: str) -> LocalMarketplaceCatalog:
        if not self._enabled:
            raise MarketplaceError(
                MarketplaceErrorCode.MARKETPLACE_DISABLED,
                subject,
                "community marketplace is disabled",
            )
        if self._offline or self._catalog is None:
            raise MarketplaceError(
                MarketplaceErrorCode.MARKETPLACE_OFFLINE,
                subject,
                "community marketplace is offline; cannot fetch new artifacts",
            )
        return self._catalog

    def preview_install(
        self,
        package_id: str,
        version: str,
        *,
        allow_deprecated: bool = False,
    ) -> MarketplaceInstallPreview:
        """Preview permissions, grant diff, and compatibility evidence before installing."""
        subject = f"{package_id}@{version}"
        catalog = self._require_online_catalog(subject)
        self._make_request("preview", package_id=package_id, version=version)
        archive_path, listing, _ = catalog.resolve_verified_artifact(
            package_id, version, profile=self.profile, allow_deprecated=allow_deprecated
        )
        install_preview = self.package_manager.preview_install(
            archive_path, expected_digest=listing.approved_digest
        )
        compat_valid = False
        compat_reasons: tuple[str, ...] = ("missing compatibility report",)
        if listing.compatibility_report is not None:
            validity = listing.compatibility_report.is_valid_for(
                package_digest=listing.content_digest,
                host_versions=self.profile.host_versions_map(),
                fixture_revisions=self.profile.fixture_revisions,
            )
            compat_valid = listing.compatibility_report.compatible and validity.valid
            compat_reasons = validity.reasons
        warnings: list[str] = []
        if listing.status is SubmissionStatus.DEPRECATED:
            warnings.append(
                f"Release {subject} is deprecated: {listing.deprecated_reason or 'deprecated'}"
            )
        if not listing.requested_permissions.is_read_only_local:
            warnings.append("Package requests permissions beyond read-only local access")
        return MarketplaceInstallPreview(
            listing=listing,
            install_preview=install_preview,
            compatibility_report=listing.compatibility_report,
            compatibility_valid=compat_valid,
            compatibility_reasons=compat_reasons,
            read_only_local_compatible=listing.requested_permissions.is_read_only_local,
            warnings=tuple(warnings),
        )

    @staticmethod
    def create_read_only_trust_decision(
        preview: MarketplaceInstallPreview, *, reviewer: str
    ) -> TrustDecision:
        """Create a digest-bound TrustDecision strictly scoped to read-only local access."""
        subject = f"{preview.listing.package_id}@{preview.listing.version}"
        if not preview.read_only_local_compatible:
            raise MarketplaceError(
                MarketplaceErrorCode.GRANT_SCOPE_EXCEEDED,
                subject,
                "package requests write, network, subprocess, secrets, or auto-bounded compute access",
            )
        return TrustDecision(
            approved=True,
            expected_digest=preview.install_preview.content_digest,
            approved_capabilities=frozenset(preview.listing.requested_permissions.capabilities),
            reviewer=reviewer,
        )

    @staticmethod
    def _enforce_read_only_scope(listing: CatalogListing, trust: TrustDecision | None) -> None:
        subject = f"{listing.package_id}@{listing.version}"
        if not listing.requested_permissions.is_read_only_local:
            raise MarketplaceError(
                MarketplaceErrorCode.GRANT_SCOPE_EXCEEDED,
                subject,
                "refused install: package exceeds read-only local access scope",
            )
        if trust is not None and (trust.approved_capabilities & _FORBIDDEN_READ_ONLY_CAPS):
            raise MarketplaceError(
                MarketplaceErrorCode.GRANT_SCOPE_EXCEEDED,
                subject,
                "refused install: TrustDecision grants capabilities outside read-only local scope",
            )

    def install(
        self,
        package_id: str,
        version: str,
        *,
        trust: TrustDecision | None = None,
        read_only_local_only: bool = False,
        allow_deprecated: bool = False,
    ) -> InstalledPackageRecord:
        """Install an approved, digest-verified community package into this project."""
        subject = f"{package_id}@{version}"
        catalog = self._require_online_catalog(subject)
        self._make_request("install", package_id=package_id, version=version)
        archive_path, listing, _ = catalog.resolve_verified_artifact(
            package_id, version, profile=self.profile, allow_deprecated=allow_deprecated
        )
        if read_only_local_only:
            self._enforce_read_only_scope(listing, trust)
        record = self.package_manager.install(
            archive_path, trust=trust, expected_digest=listing.approved_digest
        )
        self._write_cache(catalog.export_public_snapshot())
        return record

    def upgrade(
        self,
        package_id: str,
        version: str,
        *,
        trust: TrustDecision | None = None,
        read_only_local_only: bool = False,
        allow_deprecated: bool = False,
    ) -> InstalledPackageRecord:
        """Upgrade an installed package to a newly verified, approved community version."""
        subject = f"{package_id}@{version}"
        catalog = self._require_online_catalog(subject)
        self._make_request("upgrade", package_id=package_id, version=version)
        archive_path, listing, _ = catalog.resolve_verified_artifact(
            package_id, version, profile=self.profile, allow_deprecated=allow_deprecated
        )
        if read_only_local_only:
            self._enforce_read_only_scope(listing, trust)
        record = self.package_manager.upgrade(
            package_id, archive_path, trust=trust, expected_digest=listing.approved_digest
        )
        self._write_cache(catalog.export_public_snapshot())
        return record

    def _effective_revocation_sets(self) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
        if self._enabled and not self._offline and self._catalog is not None:
            return self._catalog.revocation_sets()
        cached = self._read_cache()
        if cached is None or not isinstance(cached.get("snapshot"), dict):
            return frozenset(), frozenset()
        revs = cached["snapshot"].get("revocations", ())
        digests = {str(i["content_digest"]) for i in revs if i.get("content_digest")}
        releases = {
            (str(i["package_id"]), str(i["version"]))
            for i in revs
            if i.get("package_id") and i.get("version")
        }
        return frozenset(digests), frozenset(releases)

    def rollback(
        self, package_id: str, *, trust: TrustDecision | None = None
    ) -> InstalledPackageRecord:
        """Roll back to the previous verified version, refusing withdrawn targets."""
        target = self.package_manager.previous_installed(package_id)
        if target is not None:
            rev_digests, rev_releases = self._effective_revocation_sets()
            if (
                target.content_digest in rev_digests
                or (target.plugin_id, target.version) in rev_releases
            ):
                raise MarketplaceError(
                    MarketplaceErrorCode.ARTIFACT_WITHDRAWN,
                    f"{target.plugin_id}@{target.version}",
                    "cannot roll back to a withdrawn release",
                )
        return self.package_manager.rollback(package_id, trust=trust)

    def remove(
        self, package_id: str, *, preserve_user_data: bool = True
    ) -> RemovalReceipt:
        return self.package_manager.remove(package_id, preserve_user_data=preserve_user_data)

    def get_installed(self, package_id: str) -> InstalledPackageRecord | None:
        return self.package_manager.get_installed(package_id)

    def list_installed(self) -> tuple[InstalledPackageRecord, ...]:
        return self.package_manager.list_installed()

    def check_installed_impacts(self) -> tuple[InstalledImpactNotice, ...]:
        """Show how every installed version is affected by catalog deprecation, withdrawal, or tampering."""
        installed = self.list_installed()
        if self._enabled and not self._offline and self._catalog is not None:
            self._make_request("impact_check")
            self._write_cache(self._catalog.export_public_snapshot())
            return self._catalog.impact_notices_for(installed, package_manager=self.package_manager)

        cached = self._read_cache()
        listings_by_key: dict[tuple[str, str], CatalogListing] = {}
        approved_versions: dict[str, list[str]] = {}
        if cached is not None and isinstance(cached.get("snapshot"), dict):
            for raw in cached["snapshot"].get("listings", ()):
                listing = CatalogListing.from_dict(raw)
                listings_by_key[(listing.package_id, listing.version)] = listing
                if listing.status is SubmissionStatus.APPROVED:
                    approved_versions.setdefault(listing.package_id, []).append(listing.version)

        notices: list[InstalledImpactNotice] = []
        for rec in installed:
            listing = listings_by_key.get((rec.plugin_id, rec.version))
            candidates = approved_versions.get(rec.plugin_id, [])
            newer = (
                max(candidates, key=lambda v: parse_semver(v, plugin_id=rec.plugin_id))
                if candidates
                else None
            )
            if newer is not None and parse_semver(newer) <= parse_semver(rec.version):
                newer = None
            actual_digest: str | None = None
            install_dir = Path(rec.install_dir)
            if install_dir.is_dir():
                try:
                    verified = self.package_manager.verify_installed(rec.plugin_id)
                    actual_digest = verified.metadata.content_digest
                except PackageError:
                    actual_digest = compute_plugin_tree_digest(install_dir)
                    if hmac.compare_digest(actual_digest, rec.content_digest):
                        actual_digest = "0" * 64
            notices.append(
                compute_installed_impact(
                    rec,
                    listing,
                    actual_installed_digest=actual_digest,
                    newer_approved_version=newer,
                )
            )
        return tuple(notices)

    def verify_installed_offline(self, package_id: str) -> VerifiedBundle:
        """Verify an installed package's SHA-256 integrity and revocation status completely offline."""
        rec = self.get_installed(package_id)
        if rec is None:
            raise MarketplaceError(
                MarketplaceErrorCode.LISTING_NOT_FOUND,
                package_id,
                "package is not installed in this project",
            )
        rev_digests, rev_releases = self._effective_revocation_sets()
        try:
            install_dir = self.package_manager.layout.confined(Path(rec.install_dir))
            return verify_bundle(
                install_dir,
                expected_digest=rec.content_digest,
                revoked_digests=rev_digests,
                revoked_releases=rev_releases,
                host_api_version=self.profile.sdk_api_version,
                host_version=self.profile.host_version,
                available_dependencies=self.profile.available_dependencies,
            )
        except PackageError as exc:
            if exc.code is PackageErrorCode.RELEASE_REVOKED:
                raise MarketplaceError(
                    MarketplaceErrorCode.ARTIFACT_WITHDRAWN,
                    f"{rec.plugin_id}@{rec.version}",
                    "installed release has been withdrawn and cannot run",
                ) from exc
            if exc.code in (
                PackageErrorCode.DIGEST_MISMATCH,
                PackageErrorCode.BUNDLE_INVALID,
                PackageErrorCode.UNSAFE_PATH,
            ):
                raise MarketplaceError(
                    MarketplaceErrorCode.ARTIFACT_TAMPERED,
                    f"{rec.plugin_id}@{rec.version}",
                    f"installed package failed offline SHA-256 verification: {exc.detail}",
                    expected=exc.expected,
                    actual=exc.actual,
                ) from exc
            raise MarketplaceError(
                MarketplaceErrorCode.COMPATIBILITY_FAILED,
                f"{rec.plugin_id}@{rec.version}",
                str(exc),
            ) from exc

    def load_installed_into_host(
        self, package_id: str, *, host: ConfinedPluginHost | None = None
    ) -> tuple[ConfinedPluginHost, PluginLoadReceipt]:
        """Pin a local install and its personal approval for every sandbox crossing."""
        if host is not None and not isinstance(host, ConfinedPluginHost):
            raise MarketplaceError(
                MarketplaceErrorCode.ARTIFACT_NOT_APPROVED, package_id, "installed packages require confinement"
            )
        authority = self.package_manager.approvals.capture(self.store_root)
        verified = self.verify_installed_offline(package_id)
        rec = self.get_installed(package_id)
        if (
            rec is None or rec.content_digest != verified.metadata.content_digest
            or not approves(rec, *verified.metadata.requested_grants.capabilities)
        ):
            raise MarketplaceError(
                MarketplaceErrorCode.ARTIFACT_NOT_APPROVED, package_id, "installed package needs a fresh review"
            )

        def current() -> bool:
            try:
                return (
                    self.get_installed(package_id) == rec
                    and self.verify_installed_offline(package_id).metadata.content_digest == rec.content_digest
                    and ApprovalBook.of_person().capture(self.store_root) == authority
                )
            except (ValueError, OSError):
                return False

        target_host = host or ConfinedPluginHost()
        install_dir = self.package_manager.layout.confined(Path(rec.install_dir))
        receipt = target_host.load_installed(
            install_dir, plugin_id=package_id, approved_grants=rec.approved_grants,
            expected_digest=rec.content_digest, current=current,
        )
        return target_host, receipt
