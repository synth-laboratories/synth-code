"""Internal filesystem snapshot and PermissionEnforcer grant plumbing for lifecycle.py."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from synth_code.plugin_runtime.permissions import (
    BudgetLimit,
    ComputeExposure,
    GrantBinding,
    NetworkPolicy,
    PermissionEnforcer,
    PermissionScope,
    RuntimeGrant,
    build_consent_preview,
)
from synth_code.plugin_sdk import (
    Capability,
    ComputeMode,
    LocalPluginHost,
    PluginManifest,
    WorkspaceAccess,
)

from .author import build_review_packet
from .models import (
    ActivePluginState,
    AuthoringError,
    AuthoringErrorCode,
    AuthoringReviewPacket,
    BriefIntent,
    ClientOrigin,
)

__all__ = (
    "ManagedPlugin",
    "UndoEntry",
    "apply_staged_edits",
    "build_active_plugin_state",
    "build_permission_scope",
    "capture_bytes",
    "cleanup_staged_tree",
    "materialize_bytes",
    "register_revision_grant",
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


def materialize_bytes(target_dir: Path, files: Mapping[str, bytes]) -> None:
    resolved = target_dir.resolve()
    if resolved.exists():
        shutil.rmtree(resolved)
    resolved.mkdir(parents=True, exist_ok=True)
    for rel, raw in sorted(files.items()):
        dest = resolved / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)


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
    recipients: set[str] = set()
    for trig in manifest.triggers:
        recipients.update(trig.target_roles)
    for agent in manifest.agents:
        recipients.update(agent.message_targets)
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
        message_recipients=frozenset(recipients),
        compute=ComputeExposure(
            enabled=compute_enabled,
            allow_subprocess=Capability.SUBPROCESS in manifest.grants.capabilities,
            max_concurrent_jobs=1 if compute_enabled else 0,
            max_seeds=manifest.grants.max_seeds or 0,
            max_steps=manifest.grants.max_steps or 0,
        ),
        budget=BudgetLimit(max_spend_usd_micros=int(round(max_usd * 1_000_000))),
    )


def register_revision_grant(
    enforcer: PermissionEnforcer,
    *,
    project_root: Path,
    role: str,
    session_id: str,
    manifest: PluginManifest,
    revision_digest: str,
    approved_by: str,
    client: ClientOrigin,
    prior_grant: RuntimeGrant | None = None,
    re_reviewed: bool = False,
) -> tuple[RuntimeGrant, str]:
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
    enforcer.register_grant(grant, preview=preview, re_reviewed=re_reviewed)
    return grant, preview.preview_digest


def build_active_plugin_state(managed: ManagedPlugin, host: LocalPluginHost) -> ActivePluginState:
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
    if not staged_dir.is_dir():
        raise AuthoringError(
            AuthoringErrorCode.STAGING_FAILED, plugin_id, f"staged directory missing: {staged_dir}"
        )
    for rel in sorted(updated_files):
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                plugin_id,
                f"edited file path {rel!r} escapes staged directory",
            )
    prior_bytes: dict[str, bytes | None] = {}
    for rel, content in sorted(updated_files.items()):
        dest = staged_dir / rel
        prior_bytes[rel] = dest.read_bytes() if dest.is_file() else None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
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
            dest = staged_dir / rel
            if old_data is None:
                dest.unlink(missing_ok=True)
            else:
                dest.write_bytes(old_data)
        raise
