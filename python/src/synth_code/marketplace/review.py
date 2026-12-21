"""Submission review state machine, anti-tamper approval binding, and installed-impact analysis."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from pathlib import Path

from synth_code.plugin_sdk.bundle_models import InstalledPackageRecord
from synth_code.plugin_sdk.compat import (
    COMPAT_REPORT_SCHEMA_VERSION,
    CompatibilityReport,
    HostCompatibilityProfile,
)

from .models import (
    CatalogListing,
    ImpactAction,
    ImpactSeverity,
    InstalledImpactNotice,
    MarketplaceError,
    MarketplaceErrorCode,
    SubmissionStatus,
)

__all__ = (
    "ALLOWED_TRANSITIONS",
    "assert_no_private_export_files",
    "compute_installed_impact",
    "recompute_report_digest",
    "validate_approval_binding",
    "validate_transition",
    "verify_compatibility_evidence",
)

ALLOWED_TRANSITIONS: Mapping[SubmissionStatus, frozenset[SubmissionStatus]] = {
    SubmissionStatus.SUBMITTED: frozenset(
        {SubmissionStatus.IN_REVIEW, SubmissionStatus.REJECTED, SubmissionStatus.WITHDRAWN}
    ),
    SubmissionStatus.IN_REVIEW: frozenset(
        {SubmissionStatus.APPROVED, SubmissionStatus.REJECTED, SubmissionStatus.WITHDRAWN}
    ),
    SubmissionStatus.APPROVED: frozenset(
        {SubmissionStatus.DEPRECATED, SubmissionStatus.WITHDRAWN}
    ),
    SubmissionStatus.DEPRECATED: frozenset({SubmissionStatus.WITHDRAWN}),
    SubmissionStatus.REJECTED: frozenset({SubmissionStatus.WITHDRAWN}),
    SubmissionStatus.WITHDRAWN: frozenset(),
}

_FORBIDDEN_EXPORT_FILENAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        "credentials.json",
        "secrets.json",
        "secrets.toml",
        "tokens.json",
        "id_rsa",
        "id_ed25519",
    }
)
_FORBIDDEN_EXPORT_SUFFIXES: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})
_FORBIDDEN_EXPORT_DIRS: frozenset[str] = frozenset({"sessions", ".synth-state", ".git"})
_SECRET_VALUE_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)


def validate_transition(
    from_status: SubmissionStatus, to_status: SubmissionStatus, subject: str
) -> None:
    """Enforce legal marketplace submission lifecycle transitions (withdrawn is terminal)."""
    allowed = ALLOWED_TRANSITIONS.get(from_status, frozenset())
    if to_status not in allowed:
        raise MarketplaceError(
            MarketplaceErrorCode.INVALID_TRANSITION,
            subject,
            f"cannot transition from {from_status.value!r} to {to_status.value!r}",
            expected=", ".join(sorted(s.value for s in allowed)) or "none (terminal)",
            actual=to_status.value,
        )


def recompute_report_digest(report: CompatibilityReport) -> str:
    """Recompute the canonical SHA-256 digest of a CompatibilityReport to detect tampering."""
    canonical = {
        "schema": report.schema,
        "plugin_id": report.plugin_id,
        "plugin_version": report.plugin_version,
        "plugin_kind": report.plugin_kind.value,
        "package_digest": report.package_digest,
        "host_versions": dict(report.host_versions),
        "tested_surfaces": [s.value for s in report.tested_surfaces],
        "tested_platforms": [p.value for p in report.tested_platforms],
        "fixture_revisions": dict(report.fixture_revisions),
        "compatible": report.compatible,
        "checks": [c.to_dict() for c in report.checks],
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def verify_compatibility_evidence(
    report: CompatibilityReport | None,
    *,
    subject: str,
    expected_digest: str,
    profile: HostCompatibilityProfile | None = None,
    require_compatible: bool = True,
) -> None:
    """Fail closed if compatibility evidence is absent, tampered, incompatible, or bound to another digest."""
    if report is None:
        raise MarketplaceError(
            MarketplaceErrorCode.COMPATIBILITY_REQUIRED,
            subject,
            "attached CompatibilityReport evidence is required",
        )
    if report.schema != COMPAT_REPORT_SCHEMA_VERSION:
        raise MarketplaceError(
            MarketplaceErrorCode.COMPATIBILITY_FAILED,
            subject,
            f"unsupported compatibility report schema {report.schema!r}",
            expected=COMPAT_REPORT_SCHEMA_VERSION,
            actual=report.schema,
        )
    recomputed = recompute_report_digest(report)
    if not hmac.compare_digest(recomputed, report.report_digest):
        raise MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_TAMPERED,
            subject,
            "CompatibilityReport digest mismatch; compatibility evidence was altered",
            expected=recomputed,
            actual=report.report_digest,
        )
    if not hmac.compare_digest(report.package_digest, expected_digest):
        raise MarketplaceError(
            MarketplaceErrorCode.APPROVAL_DIGEST_MISMATCH,
            subject,
            "CompatibilityReport is bound to a different package digest",
            expected=expected_digest,
            actual=report.package_digest,
        )
    if require_compatible and not report.compatible:
        failed = [c.check_id for c in report.checks if not c.passed]
        raise MarketplaceError(
            MarketplaceErrorCode.COMPATIBILITY_FAILED,
            subject,
            f"compatibility checks failed: {', '.join(failed) or 'unknown failure'}",
        )
    if profile is not None:
        validity = report.is_valid_for(
            package_digest=expected_digest,
            host_versions=profile.host_versions_map(),
            fixture_revisions=profile.fixture_revisions,
        )
        if not validity.valid:
            raise MarketplaceError(
                MarketplaceErrorCode.COMPATIBILITY_FAILED,
                subject,
                f"compatibility report invalidated for host profile: {'; '.join(validity.reasons)}",
            )


def validate_approval_binding(
    listing: CatalogListing,
    *,
    actual_digest: str,
    profile: HostCompatibilityProfile | None = None,
    allow_deprecated: bool = False,
) -> None:
    """Enforce anti-tamper and withdrawal guarantees before any installation or upgrade."""
    subject = f"{listing.package_id}@{listing.version}"
    if listing.status is SubmissionStatus.WITHDRAWN:
        reason = listing.withdrawn_reason or "release withdrawn by publisher or reviewer"
        raise MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_WITHDRAWN,
            subject,
            f"withdrawn artifact cannot be installed under any prior approval: {reason}",
        )
    if listing.status is SubmissionStatus.DEPRECATED and not allow_deprecated:
        reason = listing.deprecated_reason or "release deprecated"
        replacement = (
            f" (upgrade to {listing.replacement_version})" if listing.replacement_version else ""
        )
        raise MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_NOT_APPROVED,
            subject,
            f"deprecated artifact requires explicit allow_deprecated=True: {reason}{replacement}",
        )
    if listing.status not in (SubmissionStatus.APPROVED, SubmissionStatus.DEPRECATED):
        raise MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_NOT_APPROVED,
            subject,
            f"artifact status is {listing.status.value!r}; only approved releases may be installed",
            expected=SubmissionStatus.APPROVED.value,
            actual=listing.status.value,
        )
    if not listing.approved_digest:
        raise MarketplaceError(
            MarketplaceErrorCode.APPROVAL_DIGEST_MISMATCH,
            subject,
            "listing is missing pinned approved_digest",
        )
    if not hmac.compare_digest(listing.approved_digest, listing.content_digest):
        raise MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_TAMPERED,
            subject,
            "listing content_digest diverged from approved_digest; fresh review is required",
            expected=listing.approved_digest,
            actual=listing.content_digest,
        )
    if not hmac.compare_digest(actual_digest, listing.approved_digest):
        raise MarketplaceError(
            MarketplaceErrorCode.ARTIFACT_TAMPERED,
            subject,
            "artifact bytes on disk do not match approved SHA-256 digest; refusing install under old approval",
            expected=listing.approved_digest,
            actual=actual_digest,
        )
    verify_compatibility_evidence(
        listing.compatibility_report,
        subject=subject,
        expected_digest=listing.approved_digest,
        profile=profile,
        require_compatible=True,
    )


def compute_installed_impact(
    installed: InstalledPackageRecord,
    listing: CatalogListing | None,
    *,
    actual_installed_digest: str | None = None,
    newer_approved_version: str | None = None,
) -> InstalledImpactNotice:
    """Produce an explicit InstalledImpactNotice showing how an installed version is affected."""
    if actual_installed_digest is not None and not hmac.compare_digest(
        actual_installed_digest, installed.content_digest
    ):
        return InstalledImpactNotice(
            package_id=installed.plugin_id,
            installed_version=installed.version,
            installed_digest=installed.content_digest,
            catalog_status=listing.status if listing is not None else SubmissionStatus.APPROVED,
            severity=ImpactSeverity.CRITICAL,
            recommended_action=ImpactAction.REVERIFY_REQUIRED,
            summary=(
                f"Installed {installed.plugin_id}@{installed.version} failed on-disk SHA-256 "
                "verification and cannot be trusted."
            ),
            reason=(
                f"Expected digest {installed.content_digest[:12]}, "
                f"observed {actual_installed_digest[:12]}."
            ),
            replacement_version=newer_approved_version,
            affected_capabilities=installed.approved_grants,
            can_continue_offline=False,
            digest_mismatch=True,
        )

    if listing is None:
        return InstalledImpactNotice(
            package_id=installed.plugin_id,
            installed_version=installed.version,
            installed_digest=installed.content_digest,
            catalog_status=SubmissionStatus.APPROVED,
            severity=ImpactSeverity.INFO,
            recommended_action=ImpactAction.NO_ACTION,
            summary=f"{installed.plugin_id}@{installed.version} is installed locally without a community listing.",
            reason="No matching community catalog entry.",
            replacement_version=newer_approved_version,
            affected_capabilities=installed.approved_grants,
            can_continue_offline=True,
        )

    if listing.status is SubmissionStatus.WITHDRAWN:
        reason = listing.withdrawn_reason or "Withdrawn from catalog."
        replacement = listing.replacement_version or newer_approved_version
        repl_note = f" Replacement available: {replacement}." if replacement else ""
        return InstalledImpactNotice(
            package_id=installed.plugin_id,
            installed_version=installed.version,
            installed_digest=installed.content_digest,
            catalog_status=SubmissionStatus.WITHDRAWN,
            severity=ImpactSeverity.CRITICAL,
            recommended_action=ImpactAction.DISABLE_OR_REMOVE_REQUIRED,
            summary=(
                f"Installed {installed.plugin_id}@{installed.version} was WITHDRAWN: "
                f"{reason}{repl_note}"
            ),
            reason=reason,
            replacement_version=replacement,
            affected_capabilities=installed.approved_grants,
            can_continue_offline=False,
        )

    if listing.approved_digest and not hmac.compare_digest(
        installed.content_digest, listing.approved_digest
    ):
        return InstalledImpactNotice(
            package_id=installed.plugin_id,
            installed_version=installed.version,
            installed_digest=installed.content_digest,
            catalog_status=listing.status,
            severity=ImpactSeverity.CRITICAL,
            recommended_action=ImpactAction.DISABLE_OR_REMOVE_REQUIRED,
            summary=(
                f"Installed {installed.plugin_id}@{installed.version} digest does not match "
                "catalog approved digest."
            ),
            reason=(
                f"Installed {installed.content_digest[:12]} != approved "
                f"{listing.approved_digest[:12]}."
            ),
            replacement_version=listing.replacement_version or newer_approved_version,
            affected_capabilities=installed.approved_grants,
            can_continue_offline=False,
            digest_mismatch=True,
        )

    if listing.status is SubmissionStatus.DEPRECATED:
        reason = listing.deprecated_reason or "Release deprecated."
        replacement = listing.replacement_version or newer_approved_version
        repl_note = f" Upgrade to {replacement}." if replacement else ""
        return InstalledImpactNotice(
            package_id=installed.plugin_id,
            installed_version=installed.version,
            installed_digest=installed.content_digest,
            catalog_status=SubmissionStatus.DEPRECATED,
            severity=ImpactSeverity.WARNING,
            recommended_action=ImpactAction.UPGRADE_RECOMMENDED,
            summary=(
                f"Installed {installed.plugin_id}@{installed.version} is DEPRECATED: "
                f"{reason}{repl_note}"
            ),
            reason=reason,
            replacement_version=replacement,
            affected_capabilities=installed.approved_grants,
            can_continue_offline=True,
        )

    if listing.status is SubmissionStatus.REJECTED:
        return InstalledImpactNotice(
            package_id=installed.plugin_id,
            installed_version=installed.version,
            installed_digest=installed.content_digest,
            catalog_status=SubmissionStatus.REJECTED,
            severity=ImpactSeverity.CRITICAL,
            recommended_action=ImpactAction.DISABLE_OR_REMOVE_REQUIRED,
            summary=f"Installed {installed.plugin_id}@{installed.version} was REJECTED in review.",
            reason="Release did not pass marketplace review.",
            replacement_version=newer_approved_version,
            affected_capabilities=installed.approved_grants,
            can_continue_offline=False,
        )

    if newer_approved_version is not None and newer_approved_version != installed.version:
        return InstalledImpactNotice(
            package_id=installed.plugin_id,
            installed_version=installed.version,
            installed_digest=installed.content_digest,
            catalog_status=listing.status,
            severity=ImpactSeverity.INFO,
            recommended_action=ImpactAction.UPGRADE_RECOMMENDED,
            summary=(
                f"Update available for {installed.plugin_id}: "
                f"{installed.version} -> {newer_approved_version}."
            ),
            reason=f"Approved version {newer_approved_version} is available in catalog.",
            replacement_version=newer_approved_version,
            affected_capabilities=installed.approved_grants,
            can_continue_offline=True,
        )

    return InstalledImpactNotice(
        package_id=installed.plugin_id,
        installed_version=installed.version,
        installed_digest=installed.content_digest,
        catalog_status=listing.status,
        severity=ImpactSeverity.NONE,
        recommended_action=ImpactAction.NO_ACTION,
        summary=f"{installed.plugin_id}@{installed.version} is current and verified.",
        reason="No catalog advisories affect this installation.",
        replacement_version=None,
        affected_capabilities=installed.approved_grants,
        can_continue_offline=True,
    )


def assert_no_private_export_files(source_dir: Path, *, subject: str) -> None:
    """Reject submissions containing credentials, private keys, or session files."""
    root = source_dir.resolve()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts:
            continue
        if any(part in _FORBIDDEN_EXPORT_DIRS for part in rel.parts):
            raise MarketplaceError(
                MarketplaceErrorCode.PRIVACY_VIOLATION,
                subject,
                f"submission contains forbidden private directory {rel.as_posix()!r}",
            )
        if path.is_dir():
            continue
        lower_name = path.name.lower()
        if (
            lower_name in _FORBIDDEN_EXPORT_FILENAMES
            or lower_name.startswith(".env.")
            or path.suffix.lower() in _FORBIDDEN_EXPORT_SUFFIXES
        ):
            raise MarketplaceError(
                MarketplaceErrorCode.PRIVACY_VIOLATION,
                subject,
                f"submission contains forbidden private credential file {rel.as_posix()!r}",
            )
        if path.is_file() and path.stat().st_size <= 2 * 1024 * 1024:
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if _SECRET_VALUE_RE.search(text):
                raise MarketplaceError(
                    MarketplaceErrorCode.PRIVACY_VIOLATION,
                    subject,
                    f"submission file {rel.as_posix()!r} appears to contain embedded secret material",
                )
