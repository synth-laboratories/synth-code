"""Versioned local marketplace catalog with submission, review, deprecation, and withdrawal (SUB-606)."""

from __future__ import annotations

import hmac
import json
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synth_code.plugin_sdk.bundle import build_bundle, verify_bundle
from synth_code.plugin_sdk.bundle_models import (
    BundleFormat,
    InstalledPackageRecord,
    PackageError,
    PackageErrorCode,
    PackageProvenance,
    VerifiedBundle,
)
from synth_code.plugin_sdk.compat import (
    CompatibilityReport,
    HostCompatibilityProfile,
    check_plugin_compatibility,
)
from synth_code.plugin_sdk.contracts import (
    PluginManifest,
    SdkValidationError,
    parse_semver,
)
from synth_code.plugin_sdk.manifest import load_plugin_manifest
from synth_code.plugin_sdk.packaging import PackageManager
from synth_code.plugin_sdk.runtime import compute_plugin_tree_digest
from synth_code.plugin_sdk.schemas import assert_no_private_sdk_imports

from .models import (
    MARKETPLACE_CATALOG_SCHEMA,
    PUBLIC_LAUNCH_HELD,
    CatalogListing,
    InstalledImpactNotice,
    ListingArtifactKind,
    MarketplaceError,
    MarketplaceErrorCode,
    PackageSourceKind,
    PublisherIdentity,
    RequestedPermissionsSummary,
    ResearchEnvironmentMeta,
    ReviewDecision,
    SubmissionStatus,
)
from .privacy import atomic_write_json
from .review import (
    assert_no_private_export_files,
    compute_installed_impact,
    validate_approval_binding,
    validate_transition,
    verify_compatibility_evidence,
)

__all__ = ("LocalMarketplaceCatalog",)

_REMOTE_SCHEME_PREFIXES = ("http://", "https://", "s3://", "gs://", "ssh://", "ftp://")
_EPHEMERAL_CACHE_DIRS: frozenset[str] = frozenset({"__pycache__", ".pytest_cache"})
_EPHEMERAL_FILES: frozenset[str] = frozenset({".DS_Store"})


def _stage_clean_submission(source_dir: Path, dest_dir: Path, subject: str) -> None:
    """Copy submission files to a clean staging tree, excluding ephemeral test caches."""
    root = source_dir.resolve()
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root)
        if any(part in _EPHEMERAL_CACHE_DIRS for part in rel.parts):
            continue
        if item.name in _EPHEMERAL_FILES or item.suffix == ".pyc":
            continue
        if item.is_symlink():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                subject,
                f"symlink {rel.as_posix()!r} is forbidden in marketplace submissions",
            )
        if item.is_dir():
            continue
        if not item.is_file():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                subject,
                f"special file {rel.as_posix()!r} is forbidden in marketplace submissions",
            )
        target = dest_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.read_bytes())


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _assert_local_root(root: Path | str) -> Path:
    raw = str(root)
    if raw.strip().lower().startswith(_REMOTE_SCHEME_PREFIXES):
        raise MarketplaceError(
            MarketplaceErrorCode.EXTERNAL_PUBLICATION_FORBIDDEN,
            raw,
            "external marketplace publication is held; only local filesystem catalogs are permitted",
        )
    return Path(root).resolve()


def _translate_package_error(exc: PackageError, subject: str) -> MarketplaceError:
    if exc.code is PackageErrorCode.RELEASE_REVOKED:
        return MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_WITHDRAWN,
            subject,
            f"artifact is revoked in catalog revocation list: {exc.detail}",
        )
    if exc.code in (PackageErrorCode.DIGEST_MISMATCH, PackageErrorCode.BUNDLE_INVALID):
        return MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_TAMPERED,
            subject,
            f"artifact failed integrity verification: {exc.detail}",
            expected=exc.expected,
            actual=exc.actual,
        )
    return MarketplaceError(
        MarketplaceErrorCode.COMPATIBILITY_FAILED,
        subject,
        str(exc),
        expected=exc.expected,
        actual=exc.actual,
    )


class LocalMarketplaceCatalog:
    """Offline, strictly local versioned catalog for plugins and research environments."""

    def __init__(
        self,
        root: Path | str,
        *,
        catalog_id: str | None = None,
        default_profile: HostCompatibilityProfile | None = None,
    ) -> None:
        self.root = _assert_local_root(root)
        self.catalog_id = catalog_id or self.root.name or "local-marketplace"
        self.default_profile = default_profile or HostCompatibilityProfile()
        self.root.mkdir(parents=True, exist_ok=True)
        self._catalog_path = self.root / "catalog.json"
        self._revocations_path = self.root / "revocations.json"
        if not self._catalog_path.exists():
            atomic_write_json(
                self._catalog_path,
                {
                    "schema": MARKETPLACE_CATALOG_SCHEMA,
                    "catalog_id": self.catalog_id,
                    "catalog_revision": 0,
                    "public_launch_held": PUBLIC_LAUNCH_HELD,
                    "listings": [],
                },
            )
        if not self._revocations_path.exists():
            atomic_write_json(
                self._revocations_path,
                {"schema": "synth-marketplace-revocations/v1", "revocations": []},
            )

    def _read_catalog_doc(self) -> dict[str, Any]:
        doc = json.loads(self._catalog_path.read_text(encoding="utf-8"))
        if doc.get("schema") != MARKETPLACE_CATALOG_SCHEMA:
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                str(self._catalog_path),
                f"unsupported catalog schema {doc.get('schema')!r}",
                expected=MARKETPLACE_CATALOG_SCHEMA,
                actual=str(doc.get("schema")),
            )
        return doc

    def _write_catalog_doc(self, doc: dict[str, Any]) -> None:
        doc["catalog_revision"] = int(doc.get("catalog_revision", 0)) + 1
        doc["public_launch_held"] = PUBLIC_LAUNCH_HELD
        doc["listings"] = sorted(
            doc["listings"], key=lambda item: (str(item["package_id"]), str(item["version"]))
        )
        atomic_write_json(self._catalog_path, doc)

    def _read_revocations_doc(self) -> dict[str, Any]:
        return json.loads(self._revocations_path.read_text(encoding="utf-8"))

    @property
    def catalog_revision(self) -> int:
        return int(self._read_catalog_doc().get("catalog_revision", 0))

    @property
    def public_launch_held(self) -> bool:
        return PUBLIC_LAUNCH_HELD

    def revocation_sets(self) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
        doc = self._read_revocations_doc()
        digests = {str(i["content_digest"]) for i in doc.get("revocations", ()) if i.get("content_digest")}
        releases = {
            (str(i["package_id"]), str(i["version"]))
            for i in doc.get("revocations", ())
            if i.get("package_id") and i.get("version")
        }
        return frozenset(digests), frozenset(releases)

    def _append_revocation(
        self, *, package_id: str, version: str, content_digest: str, reason: str, actor: str
    ) -> None:
        doc = self._read_revocations_doc()
        doc["revocations"].append(
            {
                "package_id": package_id,
                "version": version,
                "content_digest": content_digest,
                "reason": reason,
                "actor": actor,
                "revoked_at": _now_iso(),
            }
        )
        atomic_write_json(self._revocations_path, doc)

    def _find_listing_in_doc(
        self, doc: Mapping[str, Any], package_id: str, version: str
    ) -> tuple[int, CatalogListing]:
        for idx, raw in enumerate(doc.get("listings", ())):
            if raw.get("package_id") == package_id and raw.get("version") == version:
                return idx, CatalogListing.from_dict(raw)
        raise MarketplaceError(
            MarketplaceErrorCode.LISTING_NOT_FOUND,
            f"{package_id}@{version}",
            "listing not found in local marketplace catalog",
        )

    def _verify_archive_on_disk(
        self,
        listing: CatalogListing,
        *,
        expected_digest: str | None = None,
        profile: HostCompatibilityProfile | None = None,
    ) -> VerifiedBundle:
        subject = f"{listing.package_id}@{listing.version}"
        archive_path = self.root / listing.archive_relpath
        if not archive_path.is_file():
            raise MarketplaceError(
                MarketplaceErrorCode.ARTIFACT_TAMPERED,
                subject,
                f"catalog archive {listing.archive_relpath!r} is missing",
            )
        prof = profile or self.default_profile
        rev_digests, rev_releases = self.revocation_sets()
        try:
            return verify_bundle(
                archive_path,
                expected_digest=expected_digest or listing.content_digest,
                revoked_digests=rev_digests,
                revoked_releases=rev_releases,
                host_api_version=prof.sdk_api_version,
                host_version=prof.host_version,
                available_dependencies=prof.available_dependencies,
            )
        except PackageError as exc:
            raise _translate_package_error(exc, subject) from exc

    def _submit_artifact(
        self,
        source_dir: Path,
        *,
        artifact_kind: ListingArtifactKind,
        publisher: PublisherIdentity,
        compatibility_report: CompatibilityReport | None = None,
        profile: HostCompatibilityProfile | None = None,
        run_compat_check: bool = True,
        display_name: str | None = None,
        tags: Sequence[str] = (),
        git_commit: str | None = None,
        bundle_format: BundleFormat = BundleFormat.TAR_GZ,
        research_environment: ResearchEnvironmentMeta | None = None,
    ) -> CatalogListing:
        resolved_dir = source_dir.resolve()
        if not resolved_dir.is_dir():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                str(source_dir),
                "submission source must be an existing directory",
            )
        try:
            manifest: PluginManifest = load_plugin_manifest(resolved_dir, enforce_current_api=False)
            assert_no_private_sdk_imports(resolved_dir, plugin_id=manifest.id)
        except SdkValidationError as exc:
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                resolved_dir.name,
                f"manifest or SDK validation failed: {exc}",
            ) from exc

        subject = f"{manifest.id}@{manifest.version}"
        assert_no_private_export_files(resolved_dir, subject=subject)

        doc = self._read_catalog_doc()
        for existing in doc.get("listings", ()):
            if existing["package_id"] == manifest.id and existing["version"] == manifest.version:
                raise MarketplaceError(
                    MarketplaceErrorCode.SUBMISSION_EXISTS,
                    subject,
                    "version slot already exists in catalog; submit a new version rather than overwriting",
                )

        prof = profile or self.default_profile
        ext = ".tar.gz" if bundle_format is BundleFormat.TAR_GZ else ".zip"
        rel = f"packages/{manifest.id}/{manifest.version}{ext}"
        archive_path = self.root / rel
        now = _now_iso()
        provenance = PackageProvenance(
            source_type="local_marketplace",
            source_uri=f"local-catalog://{self.catalog_id}/{rel}",
            publisher=publisher.publisher_id,
            built_at=now,
            git_commit=git_commit,
        )
        try:
            with tempfile.TemporaryDirectory(prefix="synth_mkt_stage_") as tmp:
                staged_dir = Path(tmp) / manifest.id
                staged_dir.mkdir(parents=True, exist_ok=True)
                _stage_clean_submission(resolved_dir, staged_dir, subject)
                meta = build_bundle(
                    staged_dir,
                    archive_path,
                    bundle_format=bundle_format,
                    provenance=provenance,
                    available_dependencies=prof.available_dependencies,
                )
        except PackageError as exc:
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID, subject, f"bundle packaging failed: {exc}"
            ) from exc

        attached_report = compatibility_report
        if attached_report is None and run_compat_check:
            attached_report = check_plugin_compatibility(
                archive_path, profile=prof, authorized=False, run_behavioral_suite=False
            )
        if attached_report is not None:
            verify_compatibility_evidence(
                attached_report,
                subject=subject,
                expected_digest=meta.content_digest,
                profile=None,
                require_compatible=False,
            )

        listing = CatalogListing(
            package_id=manifest.id,
            version=manifest.version,
            display_name=display_name or manifest.id,
            description=manifest.description,
            artifact_kind=artifact_kind,
            plugin_kind=manifest.kind,
            source_kind=PackageSourceKind.COMMUNITY,
            status=SubmissionStatus.SUBMITTED,
            publisher=publisher,
            content_digest=meta.content_digest,
            archive_relpath=rel,
            executable=meta.executable,
            capabilities=frozenset(meta.requested_grants.capabilities),
            requested_permissions=RequestedPermissionsSummary.from_grant_spec(meta.requested_grants),
            compatibility_report=attached_report,
            provenance=meta.provenance,
            surfaces=meta.compatibility.surfaces,
            platforms=meta.compatibility.platforms,
            tags=tuple(sorted({t.strip().lower() for t in tags if t.strip()})),
            submitted_at=now,
            updated_at=now,
            research_environment=research_environment,
        )
        doc["listings"].append(listing.to_dict())
        self._write_catalog_doc(doc)
        return listing

    def submit_plugin(
        self,
        plugin_dir: Path,
        *,
        publisher: PublisherIdentity,
        compatibility_report: CompatibilityReport | None = None,
        profile: HostCompatibilityProfile | None = None,
        run_compat_check: bool = True,
        display_name: str | None = None,
        tags: Sequence[str] = (),
        git_commit: str | None = None,
        bundle_format: BundleFormat = BundleFormat.TAR_GZ,
    ) -> CatalogListing:
        """Submit a versioned community plugin package for local catalog review."""
        return self._submit_artifact(
            plugin_dir,
            artifact_kind=ListingArtifactKind.PLUGIN,
            publisher=publisher,
            compatibility_report=compatibility_report,
            profile=profile,
            run_compat_check=run_compat_check,
            display_name=display_name,
            tags=tags,
            git_commit=git_commit,
            bundle_format=bundle_format,
        )

    def submit_research_environment(
        self,
        env_dir: Path,
        *,
        publisher: PublisherIdentity,
        environment_meta: ResearchEnvironmentMeta,
        compatibility_report: CompatibilityReport | None = None,
        profile: HostCompatibilityProfile | None = None,
        run_compat_check: bool = True,
        display_name: str | None = None,
        tags: Sequence[str] = (),
        git_commit: str | None = None,
        bundle_format: BundleFormat = BundleFormat.TAR_GZ,
    ) -> CatalogListing:
        """Submit a versioned reproducible research environment bundle for local review."""
        return self._submit_artifact(
            env_dir,
            artifact_kind=ListingArtifactKind.RESEARCH_ENVIRONMENT,
            publisher=publisher,
            compatibility_report=compatibility_report,
            profile=profile,
            run_compat_check=run_compat_check,
            display_name=display_name,
            tags=("research-environment", *tags),
            git_commit=git_commit,
            bundle_format=bundle_format,
            research_environment=environment_meta,
        )

    def _apply_transition(
        self,
        package_id: str,
        version: str,
        *,
        target_status: SubmissionStatus,
        prefix: str,
        actor: str,
        reason: str,
        replacement_version: str | None = None,
        notes: Sequence[str] = (),
        verify_archive: bool = False,
        extra_updates: Mapping[str, Any] | None = None,
    ) -> CatalogListing:
        doc = self._read_catalog_doc()
        idx, listing = self._find_listing_in_doc(doc, package_id, version)
        subject = f"{package_id}@{version}"
        validate_transition(listing.status, target_status, subject)
        if verify_archive:
            self._verify_archive_on_disk(listing)

        now = _now_iso()
        decision = ReviewDecision(
            decision_id=f"{prefix}-{uuid.uuid4().hex[:12]}",
            reviewer=actor,
            from_status=listing.status,
            to_status=target_status,
            artifact_digest=listing.content_digest,
            decided_at=now,
            reason=reason,
            replacement_version=replacement_version,
            compatibility_report_digest=(
                listing.compatibility_report.report_digest
                if listing.compatibility_report is not None
                else None
            ),
            notes=tuple(notes),
        )
        updates: dict[str, Any] = {
            "status": target_status,
            "updated_at": now,
            "review_history": (*listing.review_history, decision),
        }
        if extra_updates:
            updates.update(extra_updates)
        updated = replace(listing, **updates)
        doc["listings"][idx] = updated.to_dict()
        self._write_catalog_doc(doc)
        return updated

    def begin_review(
        self, package_id: str, version: str, *, reviewer: str, notes: Sequence[str] = ()
    ) -> CatalogListing:
        """Transition a submitted package to IN_REVIEW after confirming archive integrity."""
        return self._apply_transition(
            package_id,
            version,
            target_status=SubmissionStatus.IN_REVIEW,
            prefix="rev",
            actor=reviewer,
            reason="review started",
            notes=notes,
            verify_archive=True,
        )

    def approve(
        self,
        package_id: str,
        version: str,
        *,
        reviewer: str,
        compatibility_report: CompatibilityReport | None = None,
        profile: HostCompatibilityProfile | None = None,
        reason: str = "approved after compatibility and permission review",
        notes: Sequence[str] = (),
    ) -> CatalogListing:
        """Approve an IN_REVIEW package, binding approval to the verified SHA-256 digest."""
        doc = self._read_catalog_doc()
        idx, listing = self._find_listing_in_doc(doc, package_id, version)
        subject = f"{package_id}@{version}"
        validate_transition(listing.status, SubmissionStatus.APPROVED, subject)

        prof = profile or self.default_profile
        verified = self._verify_archive_on_disk(listing, profile=prof)
        effective_report = compatibility_report or listing.compatibility_report
        verify_compatibility_evidence(
            effective_report,
            subject=subject,
            expected_digest=verified.metadata.content_digest,
            profile=prof,
            require_compatible=True,
        )
        assert effective_report is not None

        now = _now_iso()
        approval_id = f"appr-{uuid.uuid4().hex[:12]}"
        decision = ReviewDecision(
            decision_id=approval_id,
            reviewer=reviewer,
            from_status=listing.status,
            to_status=SubmissionStatus.APPROVED,
            artifact_digest=verified.metadata.content_digest,
            decided_at=now,
            reason=reason,
            compatibility_report_digest=effective_report.report_digest,
            notes=tuple(notes),
        )
        updated = replace(
            listing,
            status=SubmissionStatus.APPROVED,
            compatibility_report=effective_report,
            approved_digest=verified.metadata.content_digest,
            approval_id=approval_id,
            updated_at=now,
            review_history=(*listing.review_history, decision),
        )
        doc["listings"][idx] = updated.to_dict()
        self._write_catalog_doc(doc)
        return updated

    def reject(
        self,
        package_id: str,
        version: str,
        *,
        reviewer: str,
        reason: str,
        notes: Sequence[str] = (),
    ) -> CatalogListing:
        """Reject a submitted or in-review package with explicit diagnostic reason."""
        if not reason or not reason.strip():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                f"{package_id}@{version}",
                "rejection reason must be non-empty",
            )
        return self._apply_transition(
            package_id,
            version,
            target_status=SubmissionStatus.REJECTED,
            prefix="rej",
            actor=reviewer,
            reason=reason,
            notes=notes,
        )

    def deprecate(
        self,
        package_id: str,
        version: str,
        *,
        actor: str,
        reason: str,
        replacement_version: str | None = None,
        notes: Sequence[str] = (),
    ) -> CatalogListing:
        """Mark an approved release as DEPRECATED and record user impact guidance."""
        if not reason or not reason.strip():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                f"{package_id}@{version}",
                "deprecation reason must be non-empty",
            )
        return self._apply_transition(
            package_id,
            version,
            target_status=SubmissionStatus.DEPRECATED,
            prefix="dep",
            actor=actor,
            reason=reason,
            replacement_version=replacement_version,
            notes=notes,
            extra_updates={
                "deprecated_reason": reason,
                "replacement_version": replacement_version,
            },
        )

    def withdraw(
        self,
        package_id: str,
        version: str,
        *,
        actor: str,
        reason: str,
        replacement_version: str | None = None,
        notes: Sequence[str] = (),
    ) -> CatalogListing:
        """Terminally withdraw a release and append it to the revocation list."""
        if not reason or not reason.strip():
            raise MarketplaceError(
                MarketplaceErrorCode.CATALOG_INVALID,
                f"{package_id}@{version}",
                "withdrawal reason must be non-empty",
            )
        existing = self.get_listing(package_id, version)
        updated = self._apply_transition(
            package_id,
            version,
            target_status=SubmissionStatus.WITHDRAWN,
            prefix="wdr",
            actor=actor,
            reason=reason,
            replacement_version=replacement_version,
            notes=notes,
            extra_updates={
                "withdrawn_reason": reason,
                "replacement_version": replacement_version or existing.replacement_version,
            },
        )
        self._append_revocation(
            package_id=package_id,
            version=version,
            content_digest=updated.content_digest,
            reason=reason,
            actor=actor,
        )
        return updated

    def get_listing(self, package_id: str, version: str) -> CatalogListing:
        doc = self._read_catalog_doc()
        _, listing = self._find_listing_in_doc(doc, package_id, version)
        return listing

    def list_listings(self, *, include_unapproved: bool = True) -> tuple[CatalogListing, ...]:
        doc = self._read_catalog_doc()
        results: list[CatalogListing] = []
        for raw in doc.get("listings", ()):
            listing = CatalogListing.from_dict(raw)
            if not include_unapproved and listing.status not in (
                SubmissionStatus.APPROVED,
                SubmissionStatus.DEPRECATED,
            ):
                continue
            results.append(listing)
        return tuple(results)

    def latest_approved_version(self, package_id: str) -> str | None:
        approved = [
            item.version
            for item in self.list_listings(include_unapproved=False)
            if item.package_id == package_id and item.status is SubmissionStatus.APPROVED
        ]
        if not approved:
            return None
        return max(approved, key=lambda v: parse_semver(v, plugin_id=package_id))

    def resolve_verified_artifact(
        self,
        package_id: str,
        version: str,
        *,
        profile: HostCompatibilityProfile | None = None,
        allow_deprecated: bool = False,
    ) -> tuple[Path, CatalogListing, VerifiedBundle]:
        """Resolve and fail-closed verify an approved artifact before install or upgrade."""
        listing = self.get_listing(package_id, version)
        if listing.status is SubmissionStatus.WITHDRAWN or listing.status not in (
            SubmissionStatus.APPROVED,
            SubmissionStatus.DEPRECATED,
        ):
            validate_approval_binding(
                listing, actual_digest=listing.content_digest, allow_deprecated=allow_deprecated
            )
        if listing.status is SubmissionStatus.DEPRECATED and not allow_deprecated:
            validate_approval_binding(
                listing, actual_digest=listing.content_digest, allow_deprecated=False
            )

        prof = profile or self.default_profile
        verified = self._verify_archive_on_disk(
            listing, expected_digest=listing.approved_digest, profile=prof
        )
        validate_approval_binding(
            listing,
            actual_digest=verified.metadata.content_digest,
            profile=prof,
            allow_deprecated=allow_deprecated,
        )
        return self.root / listing.archive_relpath, listing, verified

    def export_public_snapshot(self) -> dict[str, Any]:
        """Export sanitized catalog metadata and revocations for offline client caching."""
        doc = self._read_catalog_doc()
        rev_doc = self._read_revocations_doc()
        return {
            "schema": MARKETPLACE_CATALOG_SCHEMA,
            "catalog_id": doc.get("catalog_id", self.catalog_id),
            "catalog_revision": int(doc.get("catalog_revision", 0)),
            "public_launch_held": PUBLIC_LAUNCH_HELD,
            "exported_at": _now_iso(),
            "listings": list(doc.get("listings", ())),
            "revocations": list(rev_doc.get("revocations", ())),
        }

    def impact_notices_for(
        self,
        installed_records: Sequence[InstalledPackageRecord],
        *,
        package_manager: PackageManager | None = None,
    ) -> tuple[InstalledImpactNotice, ...]:
        """Compute explicit impact notices for installed packages against catalog state."""
        listings_by_key = {
            (item.package_id, item.version): item
            for item in self.list_listings(include_unapproved=True)
        }
        notices: list[InstalledImpactNotice] = []
        for rec in installed_records:
            listing = listings_by_key.get((rec.plugin_id, rec.version))
            newer = self.latest_approved_version(rec.plugin_id)
            if newer is not None and parse_semver(newer) <= parse_semver(rec.version):
                newer = None
            actual_digest: str | None = None
            install_dir = Path(rec.install_dir)
            if package_manager is not None and install_dir.is_dir():
                try:
                    verified = package_manager.verify_installed(rec.plugin_id)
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
