"""Typed preview, grant approval, installed-state, and saved-run models for environment imports (SUB-602)."""

from __future__ import annotations

import difflib
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synth_code.plugin_sdk.bundle_models import GrantDiff, LockedDependency, ResolvedDependency
from synth_code.plugin_sdk.contracts import (
    Capability,
    ComputeMode,
    GrantRequestSpec,
    WorkspaceAccess,
)
from synth_code.research_platform.evaluators import (
    EvaluationDecision,
    EvaluatorProvenance,
    TrialMeasurement,
)

from .bundle_models import ExecutionMode, PublicDatasetRef, canonical_json_bytes

__all__ = (
    "EnvFileDiff",
    "EnvGrantApproval",
    "EnvGrantRequest",
    "EnvImportPreview",
    "FreshScorer",
    "InstalledEnvRecord",
    "SavedRunRecord",
    "atomic_write_json",
    "build_file_diffs",
    "compute_grant_diff",
    "read_dir_files",
)

FreshScorer = Callable[
    [tuple[int, ...], int],
    tuple[Sequence[TrialMeasurement], Sequence[TrialMeasurement], EvaluatorProvenance],
]


def atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """Atomically write canonical UTF-8 JSON with fsync before rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = canonical_json_bytes(data)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_env_state_")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def compute_grant_diff(
    before: GrantRequestSpec | None,
    before_approved: frozenset[Capability],
    after: GrantRequestSpec,
) -> GrantDiff:
    """Compute capability and access-boundary diffs for previewing an import or update."""
    ws_before = before.workspace_access if before else WorkspaceAccess.NONE
    net_before = before.network if before else False
    comp_before = before.compute_mode if before else ComputeMode.DISABLED
    added = after.capabilities - before_approved
    removed = before_approved - after.capabilities
    unchanged = after.capabilities & before_approved
    ws_order = {WorkspaceAccess.NONE: 0, WorkspaceAccess.READ_ONLY: 1, WorkspaceAccess.READ_WRITE: 2}
    comp_order = {ComputeMode.DISABLED: 0, ComputeMode.ON_REQUEST: 1, ComputeMode.AUTO_BOUNDED: 2}
    widens = bool(
        added
        or ws_order[after.workspace_access] > ws_order[ws_before]
        or (after.network and not net_before)
        or comp_order[after.compute_mode] > comp_order[comp_before]
    )
    return GrantDiff(
        added_capabilities=added,
        removed_capabilities=removed,
        unchanged_capabilities=unchanged,
        workspace_access_before=ws_before,
        workspace_access_after=after.workspace_access,
        network_before=net_before,
        network_after=after.network,
        compute_mode_before=comp_before,
        compute_mode_after=after.compute_mode,
        widens_grants=widens,
    )


def read_dir_files(root: Path) -> dict[str, bytes]:
    """Read all regular files under a directory into a sorted relative-path byte map."""
    files: dict[str, bytes] = {}
    if not root.is_dir():
        return files
    for item in sorted(root.rglob("*")):
        if item.is_dir():
            continue
        files[item.relative_to(root).as_posix()] = item.read_bytes()
    return files


def build_file_diffs(
    before_files: Mapping[str, bytes], after_files: Mapping[str, bytes]
) -> tuple[EnvFileDiff, ...]:
    """Build deterministic unified diffs across all files before activation or update."""
    diffs: list[EnvFileDiff] = []
    for rel in sorted(set(before_files) | set(after_files)):
        old_bytes = before_files.get(rel)
        new_bytes = after_files.get(rel)
        if old_bytes == new_bytes:
            diffs.append(EnvFileDiff(relpath=rel, status="unchanged", unified_diff=""))
            continue
        old_text = old_bytes.decode("utf-8", errors="replace") if old_bytes is not None else ""
        new_text = new_bytes.decode("utf-8", errors="replace") if new_bytes is not None else ""
        udiff = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )
        status = "added" if old_bytes is None else ("removed" if new_bytes is None else "modified")
        diffs.append(EnvFileDiff(relpath=rel, status=status, unified_diff=udiff))
    return tuple(diffs)


@dataclass(frozen=True, slots=True)
class EnvFileDiff:
    """Unified diff entry previewed before environment activation or update."""

    relpath: str
    status: str
    unified_diff: str


@dataclass(frozen=True, slots=True)
class EnvGrantRequest:
    """Fresh consent prompt presented to the importing user (never inherits prior grants)."""

    env_id: str
    version: str
    bundle_digest: str
    requested_capabilities: frozenset[Capability]
    workspace_access: WorkspaceAccess
    network: bool
    compute_mode: ComputeMode
    max_seeds: int
    max_steps: int
    max_compute_usd: float
    requires_fresh_consent: bool = True
    inherited_grants_allowed: bool = False


@dataclass(frozen=True, slots=True)
class EnvImportPreview:
    """Read-only preview of file diffs, capabilities, dependencies, and defaults before activation."""

    env_id: str
    version: str
    previous_version: str | None
    bundle_digest: str
    previous_bundle_digest: str | None
    file_diffs: tuple[EnvFileDiff, ...]
    grant_diff: GrantDiff
    grant_request: EnvGrantRequest
    resolved_dependencies: tuple[ResolvedDependency, ...]
    roles: tuple[str, ...]
    views: tuple[str, ...]
    datasets: tuple[PublicDatasetRef, ...]
    execution_mode: ExecutionMode
    defaults_diff: Mapping[str, tuple[Any, Any]]
    requires_fresh_grants: bool


@dataclass(frozen=True, slots=True)
class EnvGrantApproval:
    """Fresh user grant bound strictly to `(project_id, user_id, bundle_digest)`."""

    approved: bool
    project_id: str
    user_id: str
    bundle_digest: str
    approved_capabilities: frozenset[Capability]
    workspace_access: WorkspaceAccess
    network: bool
    compute_mode: ComputeMode
    allow_fresh_scoring: bool = False
    decided_at: str = ""

    def __post_init__(self) -> None:
        if not self.decided_at:
            object.__setattr__(self, "decided_at", datetime.now(UTC).isoformat())

    @classmethod
    def from_preview(
        cls,
        preview: EnvImportPreview,
        *,
        project_id: str,
        user_id: str,
        approved: bool = True,
        allow_fresh_scoring: bool = False,
    ) -> EnvGrantApproval:
        req = preview.grant_request
        return cls(
            approved=approved,
            project_id=project_id,
            user_id=user_id,
            bundle_digest=req.bundle_digest,
            approved_capabilities=req.requested_capabilities,
            workspace_access=req.workspace_access,
            network=req.network,
            compute_mode=req.compute_mode,
            allow_fresh_scoring=allow_fresh_scoring,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "project_id": self.project_id,
            "user_id": self.user_id,
            "bundle_digest": self.bundle_digest,
            "approved_capabilities": sorted(c.value for c in self.approved_capabilities),
            "workspace_access": self.workspace_access.value,
            "network": self.network,
            "compute_mode": self.compute_mode.value,
            "allow_fresh_scoring": self.allow_fresh_scoring,
            "decided_at": self.decided_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvGrantApproval:
        return cls(
            approved=bool(data["approved"]),
            project_id=str(data["project_id"]),
            user_id=str(data["user_id"]),
            bundle_digest=str(data["bundle_digest"]),
            approved_capabilities=frozenset(
                Capability(str(c)) for c in data["approved_capabilities"]
            ),
            workspace_access=WorkspaceAccess(str(data["workspace_access"])),
            network=bool(data["network"]),
            compute_mode=ComputeMode(str(data["compute_mode"])),
            allow_fresh_scoring=bool(data.get("allow_fresh_scoring", False)),
            decided_at=str(data["decided_at"]),
        )


@dataclass(frozen=True, slots=True)
class SavedRunRecord:
    """Durable record of an executed evaluation run, preserved across env updates and rollbacks."""

    run_id: str
    env_id: str
    env_version: str
    bundle_digest: str
    execution_mode: ExecutionMode
    baseline_rev: str
    candidate_rev: str
    decision: EvaluationDecision
    mean_step_delta: float | None
    baseline_mean_steps: float | None
    candidate_mean_steps: float | None
    baseline_mean_achievements: float | None
    candidate_mean_achievements: float | None
    result_sha256: str
    dataset_sha256: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "env_id": self.env_id,
            "env_version": self.env_version,
            "bundle_digest": self.bundle_digest,
            "execution_mode": self.execution_mode.value,
            "baseline_rev": self.baseline_rev,
            "candidate_rev": self.candidate_rev,
            "decision": self.decision.value,
            "mean_step_delta": self.mean_step_delta,
            "baseline_mean_steps": self.baseline_mean_steps,
            "candidate_mean_steps": self.candidate_mean_steps,
            "baseline_mean_achievements": self.baseline_mean_achievements,
            "candidate_mean_achievements": self.candidate_mean_achievements,
            "result_sha256": self.result_sha256,
            "dataset_sha256": self.dataset_sha256,
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SavedRunRecord:
        return cls(
            run_id=str(data["run_id"]),
            env_id=str(data["env_id"]),
            env_version=str(data["env_version"]),
            bundle_digest=str(data["bundle_digest"]),
            execution_mode=ExecutionMode(str(data["execution_mode"])),
            baseline_rev=str(data["baseline_rev"]),
            candidate_rev=str(data["candidate_rev"]),
            decision=EvaluationDecision(str(data["decision"])),
            mean_step_delta=(
                float(data["mean_step_delta"]) if data.get("mean_step_delta") is not None else None
            ),
            baseline_mean_steps=(
                float(data["baseline_mean_steps"])
                if data.get("baseline_mean_steps") is not None
                else None
            ),
            candidate_mean_steps=(
                float(data["candidate_mean_steps"])
                if data.get("candidate_mean_steps") is not None
                else None
            ),
            baseline_mean_achievements=(
                float(data["baseline_mean_achievements"])
                if data.get("baseline_mean_achievements") is not None
                else None
            ),
            candidate_mean_achievements=(
                float(data["candidate_mean_achievements"])
                if data.get("candidate_mean_achievements") is not None
                else None
            ),
            result_sha256=str(data["result_sha256"]),
            dataset_sha256=str(data["dataset_sha256"]),
            recorded_at=str(data["recorded_at"]),
        )


@dataclass(frozen=True, slots=True)
class InstalledEnvRecord:
    """Authoritative active installation record inside a project."""

    env_id: str
    version: str
    bundle_digest: str
    project_id: str
    install_dir: str
    grant_approval: EnvGrantApproval
    installed_at: str
    execution_mode: ExecutionMode
    dependency_lock: tuple[LockedDependency, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "env_id": self.env_id,
            "version": self.version,
            "bundle_digest": self.bundle_digest,
            "project_id": self.project_id,
            "install_dir": self.install_dir,
            "grant_approval": self.grant_approval.to_dict(),
            "installed_at": self.installed_at,
            "execution_mode": self.execution_mode.value,
            "dependency_lock": [d.to_dict() for d in self.dependency_lock],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InstalledEnvRecord:
        return cls(
            env_id=str(data["env_id"]),
            version=str(data["version"]),
            bundle_digest=str(data["bundle_digest"]),
            project_id=str(data["project_id"]),
            install_dir=str(data["install_dir"]),
            grant_approval=EnvGrantApproval.from_dict(data["grant_approval"]),
            installed_at=str(data["installed_at"]),
            execution_mode=ExecutionMode(str(data["execution_mode"])),
            dependency_lock=tuple(LockedDependency.from_dict(d) for d in data["dependency_lock"]),
        )
