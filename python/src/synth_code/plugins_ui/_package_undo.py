"""Undo a package's last update: the exact earlier files and approval, or a named refusal."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from pathlib import Path

from ..plugin_sdk.approvals import NOT_APPROVED_WORDS, approves
from ..plugin_sdk.bundle_models import InstalledPackageRecord, PackageError, PackageErrorCode
from ..plugin_sdk.packaging import PackageManager
from .models import PluginsUiError
from .package_review import PackageReview, review_package

__all__ = ("UndoPreview", "preview_undo", "undo_package", "undo_version")

NOTHING_TO_UNDO = "nothing_to_undo"


@dataclass(frozen=True, slots=True)
class UndoPreview:
    blocker: str | None
    revision: str | None = None
    review: PackageReview | None = None
    permission_changes: tuple[str, ...] = ()
    version_change: tuple[str, ...] = ()


def preview_undo(store: PackageManager | None, plugin_id: str) -> UndoPreview:
    current = None if store is None else store.get_installed(plugin_id)
    earlier = None if store is None else store.previous_installed(plugin_id)
    if store is None or current is None or earlier is None:
        return UndoPreview(NOTHING_TO_UNDO)
    if not approves(earlier):
        return UndoPreview(f"{PackageErrorCode.TRUST_REQUIRED.value}: {NOT_APPROVED_WORDS}")
    try:
        review = review_package(Path(earlier.install_dir), Path(current.install_dir))
        widens = _widens(store, earlier)
    except PackageError as error:
        # The kept files changed since the owner approved them, so they are not that version.
        return UndoPreview(f"{error.code.value}: {error.detail}")
    before, after = current.approved_grants, earlier.approved_grants
    return UndoPreview(
        blocker=None,
        revision=earlier.content_digest,
        review=review,
        permission_changes=(
            *(("widening_review_required",) if widens else ()),
            *(f"+capability:{name}" for name in sorted(cap.value for cap in after - before)),
            *(f"-capability:{name}" for name in sorted(cap.value for cap in before - after)),
        ),
        version_change=(f"version:{current.version}->{earlier.version}",),
    )


def undo_version(store: PackageManager | None, plugin_id: str) -> str | None:
    """The version an undo restores now; None while `preview_undo` would refuse it."""
    if store is None or preview_undo(store, plugin_id).blocker is not None:
        return None
    earlier = store.previous_installed(plugin_id)
    return None if earlier is None else earlier.version


def undo_package(store: PackageManager | None, plugin_id: str, *, expected: str | None) -> tuple[InstalledPackageRecord, bool]:
    """Restore the version the owner was shown. The second value says it may do more than the current one."""
    current = None if store is None else store.get_installed(plugin_id)
    earlier = None if store is None else store.previous_installed(plugin_id)
    if store is None or current is None or earlier is None:
        raise PluginsUiError(NOTHING_TO_UNDO, "commit", f"{plugin_id} has no earlier version here")
    if expected is None or not hmac.compare_digest(expected, earlier.content_digest):
        raise PluginsUiError("preview_stale", "commit", "the earlier version changed since the preview")
    widens = _widens(store, earlier)
    try:
        return store.rollback(plugin_id, expected_digest=expected), widens
    except PackageError as error:
        if error.code is PackageErrorCode.DIGEST_MISMATCH and "rollback target digest changed" in error.detail:
            raise PluginsUiError("preview_stale", "commit", "the earlier version changed since the preview") from error
        raise PluginsUiError(error.code.value, "commit", error.detail) from error


def _widens(store: PackageManager, earlier: InstalledPackageRecord) -> bool:
    """Against what the owner's approval grants now: nothing once access was revoked."""
    return store.preview_install(Path(earlier.install_dir)).grant_diff.widens_grants
