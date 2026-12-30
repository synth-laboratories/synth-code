"""Internal filesystem snapshot and PermissionEnforcer grant plumbing for lifecycle.py."""

from __future__ import annotations

import os
import shutil
import stat
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from synth_code.plugin_runtime.permissions import (
    BudgetLimit,
    ComputeExposure,
    ConsentPreview,
    GrantBinding,
    NetworkPolicy,
    PermissionScope,
    RuntimeGrant,
    build_consent_preview,
)
from synth_code.plugin_sdk import (
    Capability,
    ComputeMode,
    PluginManifest,
    WorkspaceAccess,
    compute_plugin_tree_digest,
)

from .author import build_review_packet, manifest_permission_diff, message_recipients
from .models import (
    ActivePluginState,
    AuthoringError,
    AuthoringErrorCode,
    AuthoringReviewPacket,
    BriefIntent,
    ClientOrigin,
)

if TYPE_CHECKING:
    from synth_code.plugin_runtime.confined import ConfinedPluginHost

__all__ = (
    "ManagedPlugin",
    "UndoEntry",
    "apply_staged_edits",
    "build_active_plugin_state",
    "build_permission_scope",
    "capture_bytes",
    "cleanup_staged_tree",
    "materialize_bytes",
    "materialize_review",
    "prepare_revision_grant",
    "replace_tree",
    "select_undo_entry",
)


@dataclass(frozen=True, slots=True)
class UndoEntry:
    existed: bool
    version: str | None
    revision_digest: str | None
    file_backup: Mapping[str, bytes]
    approved_grants: frozenset[Capability]
    manifest: PluginManifest | None
    grant_id: str | None
    enabled: bool


@dataclass(slots=True)
class ManagedPlugin:
    plugin_id: str
    version: str
    revision_digest: str
    enabled: bool
    revoked: bool
    target_dir: Path
    manifest: PluginManifest
    approved_grants: frozenset[Capability]
    grant: RuntimeGrant
    generation: int
    undo_stack: list[UndoEntry]


def select_undo_entry(managed: ManagedPlugin, revoked_digests: set[str]) -> tuple[int, UndoEntry]:
    """Undo cannot reinstate rights relinquished by a later approval."""
    for index in range(len(managed.undo_stack) - 1, -1, -1):
        candidate = managed.undo_stack[index]
        if candidate.existed:
            if candidate.revision_digest in revoked_digests:
                continue
            assert candidate.manifest is not None
            change = manifest_permission_diff(
                managed.manifest,
                candidate.manifest,
                before_approved_capabilities=managed.approved_grants,
            )
            if change.widens_grants:
                raise AuthoringError(
                    AuthoringErrorCode.WIDENING_REVIEW_REQUIRED,
                    managed.plugin_id,
                    "restore this revision through fresh review of widened permissions",
                )
        return index, candidate
    raise AuthoringError(
        AuthoringErrorCode.UNDO_UNAVAILABLE, managed.plugin_id, "no non-revoked previous revision available to undo"
    )


def capture_bytes(root: Path) -> dict[str, bytes]:
    backup: dict[str, bytes] = {}
    if not root.is_dir():
        return backup
    resolved = root.resolve()
    for path in sorted(resolved.rglob("*")):
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.is_symlink() or not path.is_file():
            continue
        backup[path.relative_to(resolved).as_posix()] = path.read_bytes()
    return backup


def _validate_contained_rel_path(root: Path, rel: str, *, plugin_id: str) -> tuple[Path, tuple[str, ...]]:
    """Reject traversal, absolute paths, NUL bytes, and symlink escapes out of `root`."""
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"file path {rel!r} is invalid or escapes plugin directory",
        )
    rel_path = Path(rel)
    if (
        rel_path.is_absolute()
        or rel_path.drive
        or rel_path.root
        or not rel_path.parts
        or ".." in rel_path.parts
        or any(part in ("", ".", "..") for part in rel_path.parts)
    ):
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"file path {rel!r} escapes plugin directory",
        )
    resolved_root = root.resolve()
    current = resolved_root
    for part in rel_path.parts:
        current = current / part
        if current.is_symlink():
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                plugin_id,
                f"file path {rel!r} traverses a symlink outside plugin directory",
            )
    resolved_dest = current.resolve()
    if resolved_dest == resolved_root or not resolved_dest.is_relative_to(resolved_root):
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"file path {rel!r} escapes plugin directory",
        )
    return current, rel_path.parts


def _ensure_contained_parents(resolved_root: Path, parts: tuple[str, ...], *, plugin_id: str, rel: str) -> None:
    current = resolved_root
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                plugin_id,
                f"file path {rel!r} traverses a symlink parent",
            )
        current.mkdir(exist_ok=True)
        if current.is_symlink() or not current.is_dir():
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                plugin_id,
                f"file path {rel!r} parent is not a safe directory",
            )


def _read_file_nofollow(dest: Path, *, plugin_id: str, rel: str) -> bytes | None:
    if dest.is_symlink():
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"file path {rel!r} is a symlink",
        )
    if not dest.exists():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(dest, flags)
    except OSError as exc:
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"cannot safely read {rel!r}: {exc}",
        ) from exc
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                plugin_id,
                f"file path {rel!r} is not a regular file",
            )
        return stream.read()


def _write_file_nofollow(resolved_root: Path, rel: str, raw: bytes, *, plugin_id: str) -> Path:
    dest, parts = _validate_contained_rel_path(resolved_root, rel, plugin_id=plugin_id)
    _ensure_contained_parents(resolved_root, parts, plugin_id=plugin_id, rel=rel)
    if dest.is_symlink():
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"file path {rel!r} is a symlink",
        )
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(dest, flags, 0o600)
    except OSError as exc:
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            plugin_id,
            f"cannot safely write {rel!r}: {exc}",
        ) from exc
    with os.fdopen(fd, "wb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                plugin_id,
                f"file path {rel!r} is not a regular file",
            )
        stream.write(raw)
    return dest


def materialize_bytes(target_dir: Path, files: Mapping[str, bytes]) -> None:
    if target_dir.is_symlink():
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED,
            target_dir.name or "<plugin>",
            f"target directory must not be a symlink: {target_dir}",
        )
    resolved = target_dir.resolve()
    # Validate all relative paths before modifying or removing target_dir.
    for rel in sorted(files):
        _validate_contained_rel_path(resolved, rel, plugin_id=target_dir.name or "<plugin>")
    if resolved.exists():
        shutil.rmtree(resolved)
    resolved.mkdir(parents=True, exist_ok=True)
    for rel, raw in sorted(files.items()):
        _write_file_nofollow(resolved, rel, raw, plugin_id=target_dir.name or "<plugin>")


@contextmanager
def materialize_review(packet: AuthoringReviewPacket, existing: ManagedPlugin | None) -> Iterator[list[UndoEntry]]:
    """A fresh session may remount identical reviewed files but never inherit grant history."""
    target = packet.target_dir
    if existing is not None and existing.revoked and not os.path.lexists(target):
        existing = None
    if existing is None and packet.prior_revision_digest is not None:
        if (packet.revision_digest != packet.prior_revision_digest or target.resolve() != target
                or os.path.lexists(target.with_name(".replacing-" + target.name))):
            raise AuthoringError(AuthoringErrorCode.DIGEST_MISMATCH, packet.plugin_id, "unmanaged plugin changed")
        # ConfinedPluginHost validates the current tree against the approved digest before mount.
        yield []
        return
    prior = existing.revision_digest if existing is not None else None
    if prior != packet.prior_revision_digest:
        raise AuthoringError(AuthoringErrorCode.DIGEST_MISMATCH, packet.plugin_id, "activation base changed")
    if existing is None:
        history = [UndoEntry(False, None, None, {}, frozenset(), None, None, False)]
    else:
        backup = UndoEntry(
            True, existing.version, existing.revision_digest, capture_bytes(target),
            existing.approved_grants, existing.manifest, existing.grant.grant_id, existing.enabled,
        )
        history = [*existing.undo_stack, backup]
    with replace_tree(target, capture_bytes(packet.staged_dir), prior):
        yield history


@contextmanager
def replace_tree(target: Path, files: Mapping[str, bytes] | None, prior: str | None) -> Iterator[None]:
    """Stage before touching the live tree. A crash leaves the original in prior."""
    if target.resolve() != target:
        raise AuthoringError(AuthoringErrorCode.VALIDATION_FAILED, target.name, "linked plugin target")
    target.parent.mkdir(parents=True, exist_ok=True)
    transaction = target.with_name(".replacing-" + target.name)
    try:
        transaction.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise AuthoringError(
            AuthoringErrorCode.STAGING_FAILED, target.name, f"busy or interrupted replacement at {transaction}"
        ) from exc
    backup = transaction / "prior"
    candidate = transaction / "candidate"
    try:
        if files is not None:
            materialize_bytes(candidate, files)
        if prior is None:
            if os.path.lexists(target):
                raise AuthoringError(AuthoringErrorCode.DIGEST_MISMATCH, target.name, "plugin appeared after review")
        else:
            if target.resolve() != target or compute_plugin_tree_digest(target) != prior:
                raise AuthoringError(AuthoringErrorCode.DIGEST_MISMATCH, target.name, "active plugin changed")
            target.rename(backup)
        try:
            # Check the tree we actually claimed, including unreviewed links and caches.
            if prior is not None and (
                backup.is_symlink() or compute_plugin_tree_digest(backup) != prior
                or any(item.is_symlink() or item.name == "__pycache__" or item.suffix == ".pyc"
                       for item in backup.rglob("*"))
            ):
                raise AuthoringError(AuthoringErrorCode.DIGEST_MISMATCH, target.name, "plugin changed during claim")
            if files is not None:
                candidate.rename(target)
            try:
                yield
            except BaseException:
                if files is not None:
                    target.rename(candidate)
                raise
        except BaseException:
            if prior is not None:
                backup.rename(target)
            raise
    except BaseException:
        # A failed restore must never remove the last copy.
        if not os.path.lexists(backup):
            shutil.rmtree(transaction)
        raise
    shutil.rmtree(transaction)


def cleanup_staged_tree(staged_dir: Path, staging_root: Path) -> None:
    staged_parent = staged_dir.parents[2]
    if staged_parent.is_relative_to(staging_root):
        shutil.rmtree(staged_parent, ignore_errors=True)


def build_permission_scope(project_root: Path, manifest: PluginManifest) -> PermissionScope:
    root_str = str(project_root.resolve())
    read_roots = (
        frozenset({root_str})
        if manifest.grants.workspace_access in {WorkspaceAccess.READ_ONLY, WorkspaceAccess.READ_WRITE}
        else frozenset()
    )
    write_roots = (
        frozenset({root_str})
        if manifest.grants.workspace_access is WorkspaceAccess.READ_WRITE
        else frozenset()
    )
    compute_enabled = manifest.grants.compute_mode is not ComputeMode.DISABLED
    max_usd = manifest.grants.max_compute_usd or 0.0
    return PermissionScope(
        read_roots=read_roots,
        write_roots=write_roots,
        network=NetworkPolicy(
            enabled=manifest.grants.network,
            allow_all_hosts=manifest.grants.network,
        ),
        tools=frozenset(t.id for t in manifest.tools),
        message_recipients=message_recipients(manifest),
        compute=ComputeExposure(
            enabled=compute_enabled,
            allow_subprocess=Capability.SUBPROCESS in manifest.grants.capabilities,
            max_concurrent_jobs=1 if compute_enabled else 0,
            max_seeds=manifest.grants.max_seeds or 0,
            max_steps=manifest.grants.max_steps or 0,
        ),
        budget=BudgetLimit(max_spend_usd_micros=round(max_usd * 1_000_000)),
    )


def prepare_revision_grant(
    *,
    project_root: Path,
    role: str,
    session_id: str,
    manifest: PluginManifest,
    revision_digest: str,
    approved_by: str,
    client: ClientOrigin,
    prior_grant: RuntimeGrant | None = None,
) -> tuple[RuntimeGrant, ConsentPreview]:
    binding = GrantBinding(
        package_id=manifest.id,
        package_revision=revision_digest,
        project_root=str(project_root),
        role=role,
        session_id=session_id,
        action="plugin.activate",
    )
    scope = build_permission_scope(project_root, manifest)
    preview = build_consent_preview(binding, scope, previous=prior_grant)
    grant = RuntimeGrant(
        grant_id=f"grt-{uuid.uuid4().hex[:12]}",
        binding=binding,
        scope=scope,
        consent_digest=preview.preview_digest,
        approved_by=f"{approved_by}@{client.value}",
    )
    return grant, preview


def build_active_plugin_state(managed: ManagedPlugin, host: ConfinedPluginHost) -> ActivePluginState:
    return ActivePluginState(
        plugin_id=managed.plugin_id,
        version=managed.version,
        revision_digest=managed.revision_digest,
        enabled=managed.enabled,
        revoked=managed.revoked,
        target_dir=managed.target_dir,
        grant_id=managed.grant.grant_id,
        approved_grants=managed.approved_grants,
        hook_counts=host.hook_counts(managed.plugin_id),
        generation=managed.generation,
        undo_depth=len(managed.undo_stack),
    )


def apply_staged_edits(
    *,
    project_root: Path,
    staged_dir: Path,
    proposal_id: str,
    plugin_id: str,
    brief: BriefIntent,
    updated_files: Mapping[str, str],
    managed: ManagedPlugin | None,
) -> AuthoringReviewPacket:
    """Validate paths, write edits to staged_dir with atomic rollback on error, and rebuild review packet."""
    if staged_dir.is_symlink() or not staged_dir.is_dir():
        raise AuthoringError(
            AuthoringErrorCode.STAGING_FAILED, plugin_id, f"staged directory missing or unsafe: {staged_dir}"
        )
    resolved_staged = staged_dir.resolve()
    validated: list[tuple[str, Path]] = []
    for rel in sorted(updated_files):
        dest, _ = _validate_contained_rel_path(resolved_staged, rel, plugin_id=plugin_id)
        validated.append((rel, dest))
    prior_bytes: dict[str, bytes | None] = {}
    for rel, dest in validated:
        prior_bytes[rel] = _read_file_nofollow(dest, plugin_id=plugin_id, rel=rel)
    for rel, _ in validated:
        _write_file_nofollow(
            resolved_staged, rel, updated_files[rel].encode("utf-8"), plugin_id=plugin_id
        )
    try:
        return build_review_packet(
            project_root,
            staged_dir,
            proposal_id=proposal_id,
            brief=brief,
            active_dir=managed.target_dir if managed is not None else None,
            active_manifest=managed.manifest if managed is not None else None,
            active_approved_capabilities=managed.approved_grants if managed is not None else None,
        )
    except AuthoringError:
        for rel, old_data in prior_bytes.items():
            dest, _ = _validate_contained_rel_path(resolved_staged, rel, plugin_id=plugin_id)
            if old_data is None:
                if not dest.is_symlink():
                    dest.unlink(missing_ok=True)
            else:
                _write_file_nofollow(resolved_staged, rel, old_data, plugin_id=plugin_id)
        raise
