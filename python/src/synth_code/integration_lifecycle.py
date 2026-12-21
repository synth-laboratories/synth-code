"""Unified integration lifecycle manager (SUB-260) and reversible Codex host registration (SUB-258).

This module provides:

1. **Trusted Versioned Integration Catalog (`IntegrationDescriptor`)**:
   Declarative, versioned, digest-pinned descriptors across ``standard``
   (``gepa-ai``, ``skills``, ``memory``), ``experimental`` (``hillclimb-gepa``,
   ``local-index`` — strictly off by default), and ``external_host``
   (``codex-host``) channels.

2. **Observational Preview & Owner-Controlled Activation (`IntegrationLifecycleStore`)**:
   - ``preview_enable`` is strictly observational (zero disk writes, zero state mutations)
     and discloses exact rights, roots, destination, cost basis, and unified config diff.
   - ``enable_integration`` requires explicit owner confirmation and atomically commits
     a durable ``0o600`` JSON ``ActivationReceipt``; any activation or persistence failure
     leaves prior in-memory and on-disk state untouched.
   - ``check_effective_capability`` enforces generation validity and fresh consent: any
     change in descriptor ``digest``, any widened ``permissions``, or any changed
     ``destination`` raises ``FreshConsentRequiredError`` and denies stale capability handles.
   - ``disable_integration`` revokes the active generation and invalidates stale approvals,
     unused grants, queued starts, and triggers while preserving active job recovery records
     and never deleting findings.
   - ``uninstall_integration`` refuses bundled non-removable items (``NotRemovableError``),
     discloses shared multi-workspace impact, revokes capability handles across restarts,
     and never deletes findings.

3. **Reversible Scoped Codex Host Registration (`CodexHostRegistrar`)**:
   - Operates strictly on an explicit ``codex_config_path`` (never defaults to ``~/.codex``).
   - ``preview_codex_registration`` returns an observational unified TOML diff with zero
     disk writes.
   - ``register_codex_workspace`` atomically updates ONLY ``[mcp_servers.<server_name>]``
     while preserving all unrelated TOML tables, comments, and host entries, and performs
     SHA-256 compare-and-swap (CAS) to raise ``ConcurrentConfigEditError`` on concurrent edits.
   - ``remove_codex_workspace`` revokes the binding generation FIRST, cancels active
     subscriptions, removes ONLY the owned TOML entry, and verifies clean absence/reconnect.
"""

from __future__ import annotations

import contextlib
import copy
import difflib
import errno
import hashlib
import json
import os
import re
import stat
import threading
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from .limits import LIMITS

__all__ = [
    "CODEX_INTEGRATION_ID",
    "DEFAULT_INTEGRATION_CATALOG",
    "LIFECYCLE_STORE_SCHEMA",
    "ActivationReceipt",
    "ApprovalRecord",
    "CapabilityDeniedError",
    "CapabilityHandle",
    "CapabilityRevokedError",
    "CodexHostBinding",
    "CodexHostRegistrar",
    "CodexRegistrationPreview",
    "CodexRemovalReceipt",
    "CodexVerificationReport",
    "ConcurrentConfigEditError",
    "ConfigFormatError",
    "DisableReceipt",
    "EnablePreview",
    "FindingRecord",
    "FreshConsentRequiredError",
    "GrantRecord",
    "IntegrationChannel",
    "IntegrationDescriptor",
    "IntegrationLifecycleError",
    "IntegrationLifecycleStore",
    "IntegrationNotFoundError",
    "IntegrationStorageError",
    "IntegrationValidationError",
    "JobRecoveryRecord",
    "NotRemovableError",
    "OwnerConfirmationRequiredError",
    "QueuedTriggerRecord",
    "UninstallPreview",
    "UninstallReceipt",
    "compute_descriptor_digest",
    "default_integration_catalog",
]

LIFECYCLE_STORE_SCHEMA = "synth.integration-lifecycle.v1"
CODEX_INTEGRATION_ID = "codex-host"

_ABSENT_SHA256 = "absent"
_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ID_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$")
_MANAGED_COMMENT_PREFIX = "# synth-code managed mcp_server: "
_store_bytes_max = LIMITS.runtime_registry_credential_bytes_max


class IntegrationChannel(StrEnum):
    """Trust and lifecycle channel for an integration descriptor."""

    STANDARD = "standard"
    EXPERIMENTAL = "experimental"
    EXTERNAL_HOST = "external_host"


# ---------------------------------------------------------------- errors


class IntegrationLifecycleError(ValueError):
    """Base typed error for integration lifecycle and host registration operations."""

    code = "integration_lifecycle_error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")


class IntegrationValidationError(IntegrationLifecycleError):
    """Raised when a descriptor, workspace ID, server name, or parameter is invalid."""

    code = "integration_validation_error"


class IntegrationNotFoundError(IntegrationLifecycleError):
    """Raised when an integration or activation record does not exist."""

    code = "integration_not_found"


class IntegrationStorageError(IntegrationLifecycleError):
    """Raised when durable lifecycle storage is corrupt, symlinked, or unreadable."""

    code = "integration_storage_error"


class OwnerConfirmationRequiredError(IntegrationLifecycleError):
    """Raised when an owner-controlled activation lacks explicit owner confirmation."""

    code = "owner_confirmation_required"


class FreshConsentRequiredError(IntegrationLifecycleError):
    """Raised when digest, permissions, or destination changed since activation consent."""

    code = "fresh_consent_required"

    def __init__(
        self,
        *,
        activation_id: str,
        integration_id: str,
        reasons: Sequence[str],
        widened_permissions: Sequence[str] = (),
        previous_digest: str = "",
        current_digest: str = "",
        previous_destination: str = "",
        current_destination: str = "",
    ) -> None:
        self.activation_id = activation_id
        self.integration_id = integration_id
        self.reasons = tuple(reasons)
        self.widened_permissions = tuple(widened_permissions)
        self.previous_digest = previous_digest
        self.current_digest = current_digest
        self.previous_destination = previous_destination
        self.current_destination = current_destination
        detail = (
            f"activation {activation_id!r} for integration {integration_id!r} requires fresh consent "
            f"({', '.join(self.reasons)})"
        )
        super().__init__(detail)


class CapabilityRevokedError(IntegrationLifecycleError):
    """Raised when a capability handle or activation generation has been revoked."""

    code = "capability_revoked"

    def __init__(self, activation_id: str, integration_id: str, reason: str) -> None:
        self.activation_id = activation_id
        self.integration_id = integration_id
        self.reason = reason
        super().__init__(
            f"capability handle for activation {activation_id!r} ({integration_id!r}) is revoked: {reason}"
        )


class CapabilityDeniedError(IntegrationLifecycleError):
    """Raised when a valid activation lacks one or more requested permissions."""

    code = "capability_denied"

    def __init__(self, activation_id: str, integration_id: str, missing_permissions: Sequence[str]) -> None:
        self.activation_id = activation_id
        self.integration_id = integration_id
        self.missing_permissions = tuple(sorted(set(missing_permissions)))
        super().__init__(
            f"activation {activation_id!r} ({integration_id!r}) lacks permissions: "
            f"{', '.join(self.missing_permissions)}"
        )


class NotRemovableError(IntegrationLifecycleError):
    """Raised when uninstall is attempted on a bundled non-removable integration."""

    code = "integration_not_removable"

    def __init__(self, integration_id: str) -> None:
        self.integration_id = integration_id
        super().__init__(
            f"integration {integration_id!r} is bundled and non-removable; disable it instead of uninstalling"
        )


class ConcurrentConfigEditError(IntegrationLifecycleError):
    """Raised when an external host config file changed concurrently before commit."""

    code = "concurrent_config_edit"

    def __init__(self, config_path: Path | str, expected_sha256: str, actual_sha256: str) -> None:
        self.config_path = str(config_path)
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        super().__init__(
            f"concurrent edit detected on {self.config_path}: expected sha256 {expected_sha256}, "
            f"observed {actual_sha256}"
        )


class ConfigFormatError(IntegrationLifecycleError):
    """Raised when an external host TOML config file is malformed or incompatible."""

    code = "config_format_error"


# ---------------------------------------------------------------- helpers


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _require_non_empty(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntegrationValidationError(f"{field_name} must be a non-empty string")
    return value.strip()


def _require_identifier(value: object, field_name: str) -> str:
    text = _require_non_empty(value, field_name)
    if not _ID_SLUG_RE.match(text):
        raise IntegrationValidationError(f"{field_name} contains invalid characters: {text!r}")
    return text


def _normalize_str_tuple(values: Iterable[str], field_name: str, *, deduplicate: bool = True) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise IntegrationValidationError(f"{field_name} must be a sequence of strings, not a bare string")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        clean = _require_non_empty(item, f"{field_name} entry")
        if deduplicate:
            if clean in seen:
                continue
            seen.add(clean)
        out.append(clean)
    return tuple(out)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise IntegrationStorageError(f"{label} must not be a symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise IntegrationStorageError(f"{label} must be a regular file: {path}")


def _read_regular_file_bytes(path: Path, label: str, *, max_bytes: int | None = None) -> bytes | None:
    """Read a regular file safely without following symlinks; returns None if absent."""
    _reject_symlink(path, label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise IntegrationStorageError(f"{label} must not be a symlink: {path}") from exc
        raise IntegrationStorageError(f"failed to open {label} {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise IntegrationStorageError(f"{label} must be a regular file: {path}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise IntegrationStorageError(f"{label} exceeds maximum permitted size ({st.st_size} bytes)")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _atomic_write_bytes(
    path: Path,
    payload: bytes,
    *,
    mode: int = 0o600,
    label: str = "state file",
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Atomically write bytes with fsync, exclusive temp file, and no symlink following."""
    _reject_symlink(path, label)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path = parent / f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(tmp_path, flags, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        if before_replace is not None:
            before_replace()
        os.replace(tmp_path, path)
        os.chmod(path, mode)
        dir_fd = -1
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            if dir_fd >= 0:
                os.close(dir_fd)
    except Exception:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _unified_diff(before: str, after: str, *, fromfile: str, tofile: str) -> str:
    lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=fromfile,
            tofile=tofile,
        )
    )
    return "".join(lines)


# ---------------------------------------------------------------- descriptor catalog


def compute_descriptor_digest(
    *,
    integration_id: str,
    provenance: str,
    version: str,
    channel: IntegrationChannel | str,
    capability: str,
    effect: str,
    inputs: Sequence[str],
    roots: Sequence[str],
    eligible_roles: Sequence[str],
    permissions: Sequence[str],
    destination: str,
    cost_basis: str,
    removable: bool,
) -> str:
    """Compute a deterministic canonical SHA-256 digest for an integration descriptor."""
    canonical = {
        "id": integration_id,
        "provenance": provenance,
        "version": version,
        "channel": IntegrationChannel(channel).value,
        "capability": capability,
        "effect": effect,
        "inputs": list(inputs),
        "roots": list(roots),
        "eligible_roles": list(eligible_roles),
        "permissions": sorted(set(permissions)),
        "destination": destination,
        "cost_basis": cost_basis,
        "removable": bool(removable),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{_sha256_bytes(raw)}"


@dataclass(frozen=True, slots=True)
class IntegrationDescriptor:
    """Trusted versioned declaration of an integration's provenance, scope, rights, and cost."""

    id: str
    provenance: str
    version: str
    digest: str
    channel: IntegrationChannel
    capability: str
    effect: str
    inputs: tuple[str, ...]
    roots: tuple[str, ...]
    eligible_roles: tuple[str, ...]
    permissions: tuple[str, ...]
    destination: str
    cost_basis: str
    removable: bool
    default_enabled: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _require_identifier(self.id, "id"))
        object.__setattr__(self, "provenance", _require_non_empty(self.provenance, "provenance"))
        object.__setattr__(self, "version", _require_non_empty(self.version, "version"))
        object.__setattr__(self, "digest", _require_non_empty(self.digest, "digest"))
        try:
            channel = IntegrationChannel(self.channel)
        except ValueError as exc:
            raise IntegrationValidationError(
                f"channel must be one of {[c.value for c in IntegrationChannel]}, got {self.channel!r}"
            ) from exc
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "capability", _require_non_empty(self.capability, "capability"))
        object.__setattr__(self, "effect", _require_non_empty(self.effect, "effect"))
        object.__setattr__(self, "inputs", _normalize_str_tuple(self.inputs, "inputs"))
        object.__setattr__(self, "roots", _normalize_str_tuple(self.roots, "roots"))
        object.__setattr__(self, "eligible_roles", _normalize_str_tuple(self.eligible_roles, "eligible_roles"))
        object.__setattr__(self, "permissions", _normalize_str_tuple(self.permissions, "permissions"))
        object.__setattr__(self, "destination", _require_non_empty(self.destination, "destination"))
        object.__setattr__(self, "cost_basis", _require_non_empty(self.cost_basis, "cost_basis"))
        if not isinstance(self.removable, bool):
            raise IntegrationValidationError("removable must be a bool")
        if not isinstance(self.default_enabled, bool):
            raise IntegrationValidationError("default_enabled must be a bool")
        if channel is IntegrationChannel.EXPERIMENTAL and self.default_enabled:
            raise IntegrationValidationError(
                f"experimental integration {self.id!r} must be off by default (default_enabled=False)"
            )

    def with_updates(self, **kwargs: Any) -> IntegrationDescriptor:
        """Return a new descriptor with updated fields."""
        return replace(self, **kwargs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "provenance": self.provenance,
            "version": self.version,
            "digest": self.digest,
            "channel": self.channel.value,
            "capability": self.capability,
            "effect": self.effect,
            "inputs": list(self.inputs),
            "roots": list(self.roots),
            "eligible_roles": list(self.eligible_roles),
            "permissions": list(self.permissions),
            "destination": self.destination,
            "cost_basis": self.cost_basis,
            "removable": self.removable,
            "default_enabled": self.default_enabled,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> IntegrationDescriptor:
        return cls(
            id=raw["id"],
            provenance=raw["provenance"],
            version=raw["version"],
            digest=raw["digest"],
            channel=IntegrationChannel(raw["channel"]),
            capability=raw["capability"],
            effect=raw["effect"],
            inputs=tuple(raw.get("inputs", ())),
            roots=tuple(raw.get("roots", ())),
            eligible_roles=tuple(raw.get("eligible_roles", ())),
            permissions=tuple(raw.get("permissions", ())),
            destination=raw["destination"],
            cost_basis=raw["cost_basis"],
            removable=bool(raw["removable"]),
            default_enabled=bool(raw.get("default_enabled", False)),
        )


def _make_default_descriptor(
    *,
    integration_id: str,
    provenance: str,
    version: str,
    channel: IntegrationChannel,
    capability: str,
    effect: str,
    inputs: tuple[str, ...],
    roots: tuple[str, ...],
    eligible_roles: tuple[str, ...],
    permissions: tuple[str, ...],
    destination: str,
    cost_basis: str,
    removable: bool,
    default_enabled: bool = False,
) -> IntegrationDescriptor:
    digest = compute_descriptor_digest(
        integration_id=integration_id,
        provenance=provenance,
        version=version,
        channel=channel,
        capability=capability,
        effect=effect,
        inputs=inputs,
        roots=roots,
        eligible_roles=eligible_roles,
        permissions=permissions,
        destination=destination,
        cost_basis=cost_basis,
        removable=removable,
    )
    return IntegrationDescriptor(
        id=integration_id,
        provenance=provenance,
        version=version,
        digest=digest,
        channel=channel,
        capability=capability,
        effect=effect,
        inputs=inputs,
        roots=roots,
        eligible_roles=eligible_roles,
        permissions=permissions,
        destination=destination,
        cost_basis=cost_basis,
        removable=removable,
        default_enabled=default_enabled,
    )


def default_integration_catalog() -> dict[str, IntegrationDescriptor]:
    """Return a fresh copy of the default versioned integration catalog."""
    entries = (
        _make_default_descriptor(
            integration_id="gepa-ai",
            provenance="bundled:synth-code",
            version="1.0.0",
            channel=IntegrationChannel.STANDARD,
            capability="prompt_optimization",
            effect="observe_and_write_optimization_artifacts",
            inputs=("workspace_eval_spec", "seed_prompt"),
            roots=("workspace", "state:artifacts"),
            eligible_roles=("core", "advisor"),
            permissions=("artifacts:read", "artifacts:write", "callbacks:observe"),
            destination="local:workspace",
            cost_basis="metered_provider_usage",
            removable=False,
            default_enabled=False,
        ),
        _make_default_descriptor(
            integration_id="skills",
            provenance="bundled:synth-code",
            version="1.0.0",
            channel=IntegrationChannel.STANDARD,
            capability="workspace_skills",
            effect="load_declared_skill_instructions",
            inputs=("skill_manifest",),
            roots=("workspace", "state:skills"),
            eligible_roles=("core", "advisor", "subagent"),
            permissions=("skills:read",),
            destination="local:workspace",
            cost_basis="included",
            removable=False,
            default_enabled=False,
        ),
        _make_default_descriptor(
            integration_id="memory",
            provenance="bundled:synth-code",
            version="1.0.0",
            channel=IntegrationChannel.STANDARD,
            capability="persistent_memory",
            effect="read_and_write_scoped_memory_entries",
            inputs=("workspace_id", "memory_query"),
            roots=("workspace", "state:memory"),
            eligible_roles=("core", "advisor"),
            permissions=("memory:read", "memory:write"),
            destination="local:memory_store",
            cost_basis="included",
            removable=False,
            default_enabled=False,
        ),
        _make_default_descriptor(
            integration_id="hillclimb-gepa",
            provenance="bundled:synth-code-experimental",
            version="0.6.0",
            channel=IntegrationChannel.EXPERIMENTAL,
            capability="hillclimb_optimization",
            effect="launch_bounded_optimization_jobs",
            inputs=("experiment_spec", "evaluation_dataset"),
            roots=("workspace", "state:jobs"),
            eligible_roles=("owner", "core"),
            permissions=("jobs:launch", "artifacts:read", "artifacts:write"),
            destination="local:job_runner",
            cost_basis="metered_provider_and_compute",
            removable=True,
            default_enabled=False,
        ),
        _make_default_descriptor(
            integration_id="local-index",
            provenance="bundled:synth-code-experimental",
            version="0.6.0",
            channel=IntegrationChannel.EXPERIMENTAL,
            capability="readonly_local_index",
            effect="build_and_query_readonly_workspace_index",
            inputs=("workspace_root", "query_text"),
            roots=("workspace",),
            eligible_roles=("core", "advisor", "subagent"),
            permissions=("workspace:read", "index:query"),
            destination="local:index_store",
            cost_basis="local_compute_only",
            removable=True,
            default_enabled=False,
        ),
        _make_default_descriptor(
            integration_id=CODEX_INTEGRATION_ID,
            provenance="external:codex-cli",
            version="1.0.0",
            channel=IntegrationChannel.EXTERNAL_HOST,
            capability="codex_mcp_host",
            effect="register_scoped_mcp_server_in_codex_config",
            inputs=("workspace_id", "server_name", "command", "args"),
            roots=("external:codex_config", "workspace"),
            eligible_roles=("owner",),
            permissions=("codex_config:mcp_servers:write", "mcp_bridge:expose_workspace"),
            destination="external:codex_config_toml",
            cost_basis="external_host_subscription",
            removable=True,
            default_enabled=False,
        ),
    )
    return {entry.id: entry for entry in entries}


DEFAULT_INTEGRATION_CATALOG: Mapping[str, IntegrationDescriptor] = default_integration_catalog()


# ---------------------------------------------------------------- lifecycle records


@dataclass(frozen=True, slots=True)
class CapabilityHandle:
    """Immutable capability handle issued for one active activation generation."""

    activation_id: str
    generation: int
    integration_id: str
    workspace_id: str
    digest: str
    permissions: tuple[str, ...]
    destination: str


@dataclass(frozen=True, slots=True)
class ActivationReceipt:
    """Durable atomic receipt for an owner-confirmed integration activation."""

    activation_id: str
    generation: int
    integration_id: str
    version: str
    digest: str
    permissions: tuple[str, ...]
    destination: str
    roots: tuple[str, ...]
    cost_basis: str
    workspace_id: str
    active: bool
    activated_at: str
    revoked_at: str | None = None
    revocation_reason: str | None = None

    def capability_handle(self) -> CapabilityHandle:
        return CapabilityHandle(
            activation_id=self.activation_id,
            generation=self.generation,
            integration_id=self.integration_id,
            workspace_id=self.workspace_id,
            digest=self.digest,
            permissions=self.permissions,
            destination=self.destination,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "activation_id": self.activation_id,
            "generation": self.generation,
            "integration_id": self.integration_id,
            "version": self.version,
            "digest": self.digest,
            "permissions": list(self.permissions),
            "destination": self.destination,
            "roots": list(self.roots),
            "cost_basis": self.cost_basis,
            "workspace_id": self.workspace_id,
            "active": self.active,
            "activated_at": self.activated_at,
            "revoked_at": self.revoked_at,
            "revocation_reason": self.revocation_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ActivationReceipt:
        return cls(
            activation_id=str(raw["activation_id"]),
            generation=int(raw["generation"]),
            integration_id=str(raw["integration_id"]),
            version=str(raw["version"]),
            digest=str(raw["digest"]),
            permissions=tuple(str(p) for p in raw.get("permissions", ())),
            destination=str(raw["destination"]),
            roots=tuple(str(r) for r in raw.get("roots", ())),
            cost_basis=str(raw["cost_basis"]),
            workspace_id=str(raw["workspace_id"]),
            active=bool(raw["active"]),
            activated_at=str(raw["activated_at"]),
            revoked_at=None if raw.get("revoked_at") is None else str(raw["revoked_at"]),
            revocation_reason=(
                None if raw.get("revocation_reason") is None else str(raw["revocation_reason"])
            ),
        )


@dataclass(frozen=True, slots=True)
class EnablePreview:
    """Strictly observational preview of enabling an integration in a workspace."""

    integration_id: str
    workspace_id: str
    version: str
    digest: str
    channel: IntegrationChannel
    capability: str
    effect: str
    inputs: tuple[str, ...]
    rights: tuple[str, ...]
    roots: tuple[str, ...]
    eligible_roles: tuple[str, ...]
    destination: str
    cost_basis: str
    removable: bool
    requires_owner_confirmation: bool
    experimental_opt_in: bool
    already_active: bool
    requires_fresh_consent: bool
    widened_permissions: tuple[str, ...]
    config_diff: str
    observational: bool = True


@dataclass(frozen=True, slots=True)
class UninstallPreview:
    """Strictly observational preview of uninstalling an integration."""

    integration_id: str
    removable: bool
    affected_workspaces: tuple[str, ...]
    active_activation_ids: tuple[str, ...]
    preserved_job_ids: tuple[str, ...]
    preserved_finding_ids: tuple[str, ...]
    shared_impact_disclosure: str
    observational: bool = True


@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """Approval bound to a specific integration activation generation."""

    approval_id: str
    activation_id: str
    generation: int
    integration_id: str
    workspace_id: str
    scope: str
    valid: bool = True
    invalidated_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "activation_id": self.activation_id,
            "generation": self.generation,
            "integration_id": self.integration_id,
            "workspace_id": self.workspace_id,
            "scope": self.scope,
            "valid": self.valid,
            "invalidated_reason": self.invalidated_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ApprovalRecord:
        return cls(
            approval_id=str(raw["approval_id"]),
            activation_id=str(raw["activation_id"]),
            generation=int(raw["generation"]),
            integration_id=str(raw["integration_id"]),
            workspace_id=str(raw["workspace_id"]),
            scope=str(raw["scope"]),
            valid=bool(raw["valid"]),
            invalidated_reason=(
                None if raw.get("invalidated_reason") is None else str(raw["invalidated_reason"])
            ),
        )


@dataclass(frozen=True, slots=True)
class GrantRecord:
    """Scoped grant bound to an integration activation generation."""

    grant_id: str
    activation_id: str
    generation: int
    integration_id: str
    workspace_id: str
    scope: str
    used: bool = False
    revoked: bool = False
    revoked_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "activation_id": self.activation_id,
            "generation": self.generation,
            "integration_id": self.integration_id,
            "workspace_id": self.workspace_id,
            "scope": self.scope,
            "used": self.used,
            "revoked": self.revoked,
            "revoked_reason": self.revoked_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> GrantRecord:
        return cls(
            grant_id=str(raw["grant_id"]),
            activation_id=str(raw["activation_id"]),
            generation=int(raw["generation"]),
            integration_id=str(raw["integration_id"]),
            workspace_id=str(raw["workspace_id"]),
            scope=str(raw["scope"]),
            used=bool(raw.get("used", False)),
            revoked=bool(raw.get("revoked", False)),
            revoked_reason=None if raw.get("revoked_reason") is None else str(raw["revoked_reason"]),
        )


@dataclass(frozen=True, slots=True)
class QueuedTriggerRecord:
    """Queued integration start or scheduled trigger bound to an activation generation."""

    trigger_id: str
    activation_id: str
    generation: int
    integration_id: str
    workspace_id: str
    kind: str  # "queued_start" | "trigger"
    status: str = "queued"  # "queued" | "invalidated" | "completed"
    invalidated_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger_id": self.trigger_id,
            "activation_id": self.activation_id,
            "generation": self.generation,
            "integration_id": self.integration_id,
            "workspace_id": self.workspace_id,
            "kind": self.kind,
            "status": self.status,
            "invalidated_reason": self.invalidated_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> QueuedTriggerRecord:
        return cls(
            trigger_id=str(raw["trigger_id"]),
            activation_id=str(raw["activation_id"]),
            generation=int(raw["generation"]),
            integration_id=str(raw["integration_id"]),
            workspace_id=str(raw["workspace_id"]),
            kind=str(raw["kind"]),
            status=str(raw["status"]),
            invalidated_reason=(
                None if raw.get("invalidated_reason") is None else str(raw["invalidated_reason"])
            ),
        )


@dataclass(frozen=True, slots=True)
class JobRecoveryRecord:
    """Inspection and recovery record for an active job; preserved across disable/uninstall."""

    job_id: str
    activation_id: str
    generation: int
    integration_id: str
    workspace_id: str
    status: str
    recoverable: bool = True
    checkpoint_ref: str | None = None
    preserved_on_disable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "activation_id": self.activation_id,
            "generation": self.generation,
            "integration_id": self.integration_id,
            "workspace_id": self.workspace_id,
            "status": self.status,
            "recoverable": self.recoverable,
            "checkpoint_ref": self.checkpoint_ref,
            "preserved_on_disable": self.preserved_on_disable,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> JobRecoveryRecord:
        return cls(
            job_id=str(raw["job_id"]),
            activation_id=str(raw["activation_id"]),
            generation=int(raw["generation"]),
            integration_id=str(raw["integration_id"]),
            workspace_id=str(raw["workspace_id"]),
            status=str(raw["status"]),
            recoverable=bool(raw.get("recoverable", True)),
            checkpoint_ref=None if raw.get("checkpoint_ref") is None else str(raw["checkpoint_ref"]),
            preserved_on_disable=bool(raw.get("preserved_on_disable", False)),
        )


@dataclass(frozen=True, slots=True)
class FindingRecord:
    """Research finding record; never deleted by integration disable or uninstall."""

    finding_id: str
    workspace_id: str
    integration_id: str
    summary: str
    artifact_ref: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "workspace_id": self.workspace_id,
            "integration_id": self.integration_id,
            "summary": self.summary,
            "artifact_ref": self.artifact_ref,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FindingRecord:
        return cls(
            finding_id=str(raw["finding_id"]),
            workspace_id=str(raw["workspace_id"]),
            integration_id=str(raw["integration_id"]),
            summary=str(raw["summary"]),
            artifact_ref=None if raw.get("artifact_ref") is None else str(raw["artifact_ref"]),
            created_at=str(raw.get("created_at", "")),
        )


@dataclass(frozen=True, slots=True)
class DisableReceipt:
    """Durable receipt emitted when disabling an integration for a workspace."""

    integration_id: str
    workspace_id: str
    previous_generation: int
    new_generation: int
    revoked_activation_ids: tuple[str, ...]
    invalidated_approval_ids: tuple[str, ...]
    revoked_grant_ids: tuple[str, ...]
    invalidated_trigger_ids: tuple[str, ...]
    preserved_job_ids: tuple[str, ...]
    preserved_finding_ids: tuple[str, ...]
    disabled_at: str


@dataclass(frozen=True, slots=True)
class UninstallReceipt:
    """Durable receipt emitted when uninstalling a removable integration."""

    integration_id: str
    affected_workspaces: tuple[str, ...]
    shared_impact_disclosure: str
    revoked_activation_ids: tuple[str, ...]
    invalidated_approval_ids: tuple[str, ...]
    revoked_grant_ids: tuple[str, ...]
    invalidated_trigger_ids: tuple[str, ...]
    preserved_job_ids: tuple[str, ...]
    preserved_finding_ids: tuple[str, ...]
    uninstalled_at: str


# ---------------------------------------------------------------- lifecycle store


def _scope_key(workspace_id: str, integration_id: str) -> str:
    return f"{workspace_id}::{integration_id}"


def _empty_state() -> dict[str, Any]:
    return {
        "schema": LIFECYCLE_STORE_SCHEMA,
        "generations": {},
        "activations": {},
        "approvals": {},
        "grants": {},
        "triggers": {},
        "jobs": {},
        "findings": {},
        "uninstalled": [],
    }


class IntegrationLifecycleStore:
    """Durable ``0o600`` atomic JSON store for integration preview, activation, disable, and uninstall."""

    def __init__(
        self,
        state_path: Path | str,
        *,
        catalog: Mapping[str, IntegrationDescriptor] | None = None,
    ) -> None:
        self._path = Path(state_path)
        self._lock = threading.RLock()
        self._catalog: dict[str, IntegrationDescriptor] = (
            dict(catalog) if catalog is not None else default_integration_catalog()
        )
        # Never write on __init__ so observational previews on a fresh path write 0 bytes.
        self._state: dict[str, Any] = self._load_state_from_disk()

    @property
    def path(self) -> Path:
        return self._path

    def _load_state_from_disk(self) -> dict[str, Any]:
        raw_bytes = _read_regular_file_bytes(
            self._path, "integration lifecycle store", max_bytes=_store_bytes_max
        )
        if raw_bytes is None:
            return _empty_state()
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrationStorageError(f"corrupt integration lifecycle store {self._path}: {exc}") from exc
        if not isinstance(parsed, dict) or parsed.get("schema") != LIFECYCLE_STORE_SCHEMA:
            raise IntegrationStorageError(
                f"unexpected integration lifecycle schema in {self._path}: {parsed.get('schema') if isinstance(parsed, dict) else type(parsed).__name__}"
            )
        state = _empty_state()
        for key in ("generations", "activations", "approvals", "grants", "triggers", "jobs", "findings"):
            section = parsed.get(key, {})
            if not isinstance(section, dict):
                raise IntegrationStorageError(f"corrupt section {key!r} in {self._path}")
            state[key] = copy.deepcopy(section)
        uninstalled = parsed.get("uninstalled", [])
        if not isinstance(uninstalled, list):
            raise IntegrationStorageError(f"corrupt uninstalled section in {self._path}")
        state["uninstalled"] = [str(item) for item in uninstalled]
        return state

    def _persist_state(self, candidate: Mapping[str, Any]) -> None:
        encoded = (json.dumps(candidate, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(self._path, encoded, mode=0o600, label="integration lifecycle store")

    def reload(self) -> None:
        """Reload durable state from disk."""
        with self._lock:
            self._state = self._load_state_from_disk()

    # ---- catalog management

    def register_descriptor(self, descriptor: IntegrationDescriptor) -> None:
        """Register or update a trusted versioned integration descriptor in the catalog."""
        if not isinstance(descriptor, IntegrationDescriptor):
            raise IntegrationValidationError("descriptor must be an IntegrationDescriptor")
        with self._lock:
            self._catalog[descriptor.id] = descriptor

    def get_descriptor(self, integration_id: str) -> IntegrationDescriptor:
        clean_id = _require_identifier(integration_id, "integration_id")
        with self._lock:
            descriptor = self._catalog.get(clean_id)
        if descriptor is None:
            raise IntegrationNotFoundError(f"unknown integration descriptor {clean_id!r}")
        return descriptor

    def list_descriptors(
        self,
        *,
        channel: IntegrationChannel | str | None = None,
    ) -> tuple[IntegrationDescriptor, ...]:
        target_channel = None if channel is None else IntegrationChannel(channel)
        with self._lock:
            items = list(self._catalog.values())
        if target_channel is not None:
            items = [d for d in items if d.channel is target_channel]
        items.sort(key=lambda d: d.id)
        return tuple(items)

    def is_uninstalled(self, integration_id: str) -> bool:
        clean_id = _require_identifier(integration_id, "integration_id")
        with self._lock:
            state = self._load_state_from_disk()
            return clean_id in state["uninstalled"]

    # ---- internal helpers

    def _resolve_descriptor(
        self,
        integration_id: str,
        descriptor: IntegrationDescriptor | None,
    ) -> IntegrationDescriptor:
        clean_id = _require_identifier(integration_id, "integration_id")
        if descriptor is not None:
            if not isinstance(descriptor, IntegrationDescriptor):
                raise IntegrationValidationError("descriptor must be an IntegrationDescriptor")
            if descriptor.id != clean_id:
                raise IntegrationValidationError(
                    f"descriptor id {descriptor.id!r} does not match integration_id {clean_id!r}"
                )
            return descriptor
        return self.get_descriptor(clean_id)

    @staticmethod
    def _active_receipt_in_state(
        state: Mapping[str, Any],
        workspace_id: str,
        integration_id: str,
    ) -> ActivationReceipt | None:
        matches = [
            ActivationReceipt.from_dict(raw)
            for raw in state["activations"].values()
            if raw.get("workspace_id") == workspace_id
            and raw.get("integration_id") == integration_id
            and raw.get("active") is True
        ]
        if not matches:
            return None
        matches.sort(key=lambda r: r.generation, reverse=True)
        return matches[0]

    @staticmethod
    def _consent_deltas(
        receipt: ActivationReceipt,
        descriptor: IntegrationDescriptor,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        reasons: list[str] = []
        widened = tuple(sorted(set(descriptor.permissions) - set(receipt.permissions)))
        if descriptor.digest != receipt.digest:
            reasons.append("digest_changed")
        if widened:
            reasons.append("permissions_widened")
        if descriptor.destination != receipt.destination:
            reasons.append("destination_changed")
        return tuple(reasons), widened

    # ---- observational preview

    def preview_enable(
        self,
        integration_id: str,
        workspace_id: str,
        *,
        descriptor: IntegrationDescriptor | None = None,
        extra_config: Mapping[str, Any] | None = None,
    ) -> EnablePreview:
        """Strictly observational preview of enabling an integration (zero disk writes)."""
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        desc = self._resolve_descriptor(integration_id, descriptor)
        with self._lock:
            state = self._load_state_from_disk()
            existing = self._active_receipt_in_state(state, clean_ws, desc.id)
            key = _scope_key(clean_ws, desc.id)
            current_gen = int(state["generations"].get(key, 0))
            next_gen = current_gen + 1

            before_view: dict[str, Any]
            if existing is None:
                before_view = {
                    "workspace_id": clean_ws,
                    "integration_id": desc.id,
                    "active": False,
                    "generation": current_gen,
                }
                reasons: tuple[str, ...] = ()
                widened: tuple[str, ...] = ()
            else:
                before_view = {
                    "workspace_id": existing.workspace_id,
                    "integration_id": existing.integration_id,
                    "active": existing.active,
                    "generation": existing.generation,
                    "version": existing.version,
                    "digest": existing.digest,
                    "permissions": list(existing.permissions),
                    "destination": existing.destination,
                    "roots": list(existing.roots),
                    "cost_basis": existing.cost_basis,
                }
                reasons, widened = self._consent_deltas(existing, desc)

            after_view: dict[str, Any] = {
                "workspace_id": clean_ws,
                "integration_id": desc.id,
                "active": True,
                "generation": next_gen,
                "version": desc.version,
                "digest": desc.digest,
                "permissions": list(desc.permissions),
                "destination": desc.destination,
                "roots": list(desc.roots),
                "cost_basis": desc.cost_basis,
            }
            if extra_config:
                after_view["config"] = dict(extra_config)

            diff_text = _unified_diff(
                json.dumps(before_view, indent=2, sort_keys=True) + "\n",
                json.dumps(after_view, indent=2, sort_keys=True) + "\n",
                fromfile=f"a/integrations/{clean_ws}/{desc.id}.json",
                tofile=f"b/integrations/{clean_ws}/{desc.id}.json",
            )
            return EnablePreview(
                integration_id=desc.id,
                workspace_id=clean_ws,
                version=desc.version,
                digest=desc.digest,
                channel=desc.channel,
                capability=desc.capability,
                effect=desc.effect,
                inputs=desc.inputs,
                rights=desc.permissions,
                roots=desc.roots,
                eligible_roles=desc.eligible_roles,
                destination=desc.destination,
                cost_basis=desc.cost_basis,
                removable=desc.removable,
                requires_owner_confirmation=True,
                experimental_opt_in=desc.channel is IntegrationChannel.EXPERIMENTAL,
                already_active=existing is not None,
                requires_fresh_consent=bool(reasons),
                widened_permissions=widened,
                config_diff=diff_text,
                observational=True,
            )

    # ---- owner-controlled activation

    def enable_integration(
        self,
        integration_id: str,
        workspace_id: str,
        *,
        owner_confirmed: bool = True,
        descriptor: IntegrationDescriptor | None = None,
        experimental_acknowledged: bool | None = None,
        commit_hook: Callable[[ActivationReceipt], None] | None = None,
    ) -> ActivationReceipt:
        """Atomically activate an integration after owner confirmation.

        If ``commit_hook`` or atomic persistence fails, both in-memory and on-disk state
        remain completely untouched.
        """
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        desc = self._resolve_descriptor(integration_id, descriptor)
        if not owner_confirmed:
            raise OwnerConfirmationRequiredError(
                f"enabling integration {desc.id!r} for workspace {clean_ws!r} requires explicit owner confirmation"
            )
        if desc.channel is IntegrationChannel.EXPERIMENTAL and experimental_acknowledged is False:
            raise OwnerConfirmationRequiredError(
                f"experimental integration {desc.id!r} requires explicit experimental opt-in acknowledgement"
            )

        with self._lock:
            current_state = self._load_state_from_disk()
            candidate = copy.deepcopy(current_state)
            now = _utc_now()
            key = _scope_key(clean_ws, desc.id)
            next_generation = int(candidate["generations"].get(key, 0)) + 1
            candidate["generations"][key] = next_generation

            # Supersede any prior active receipt for this (workspace, integration) pair.
            for act_id, raw in candidate["activations"].items():
                if (
                    raw.get("workspace_id") == clean_ws
                    and raw.get("integration_id") == desc.id
                    and raw.get("active") is True
                ):
                    raw["active"] = False
                    raw["revoked_at"] = now
                    raw["revocation_reason"] = f"superseded_by_generation_{next_generation}"
                    candidate["activations"][act_id] = raw

            # Re-enabling a previously uninstalled removable integration clears the uninstalled flag.
            if desc.id in candidate["uninstalled"]:
                candidate["uninstalled"] = [item for item in candidate["uninstalled"] if item != desc.id]

            receipt = ActivationReceipt(
                activation_id=f"act-{uuid4().hex}",
                generation=next_generation,
                integration_id=desc.id,
                version=desc.version,
                digest=desc.digest,
                permissions=desc.permissions,
                destination=desc.destination,
                roots=desc.roots,
                cost_basis=desc.cost_basis,
                workspace_id=clean_ws,
                active=True,
                activated_at=now,
            )
            candidate["activations"][receipt.activation_id] = receipt.to_dict()

            # Run commit_hook BEFORE persisting so any failure leaves state untouched.
            if commit_hook is not None:
                commit_hook(receipt)

            self._persist_state(candidate)
            self._state = candidate
            return receipt

    # ---- capability verification & fresh consent enforcement

    def check_effective_capability(
        self,
        activation_id: str | CapabilityHandle | ActivationReceipt,
        current_descriptor: IntegrationDescriptor | None = None,
        *,
        required_permissions: Sequence[str] = (),
        expected_generation: int | None = None,
    ) -> ActivationReceipt:
        """Verify that an activation/capability handle is active, current-generation, and consented.

        Raises:
            CapabilityRevokedError: if unknown, inactive, disabled, uninstalled, or superseded.
            FreshConsentRequiredError: if descriptor digest changed, permissions widened,
                or destination changed relative to the consented activation receipt.
            CapabilityDeniedError: if ``required_permissions`` are not covered by the receipt.
        """
        handle_generation: int | None = expected_generation
        if isinstance(activation_id, (CapabilityHandle, ActivationReceipt)):
            target_id = activation_id.activation_id
            if handle_generation is None:
                handle_generation = activation_id.generation
        else:
            target_id = _require_non_empty(activation_id, "activation_id")

        with self._lock:
            state = self._load_state_from_disk()
            raw = state["activations"].get(target_id)
            if raw is None:
                raise CapabilityRevokedError(target_id, "<unknown>", "activation_not_found")
            receipt = ActivationReceipt.from_dict(raw)

            if receipt.integration_id in state["uninstalled"]:
                raise CapabilityRevokedError(
                    receipt.activation_id, receipt.integration_id, "integration_uninstalled"
                )
            if not receipt.active:
                reason = receipt.revocation_reason or "activation_inactive"
                raise CapabilityRevokedError(receipt.activation_id, receipt.integration_id, reason)

            key = _scope_key(receipt.workspace_id, receipt.integration_id)
            current_gen = int(state["generations"].get(key, 0))
            if receipt.generation != current_gen:
                raise CapabilityRevokedError(
                    receipt.activation_id,
                    receipt.integration_id,
                    f"stale_generation_{receipt.generation}_current_{current_gen}",
                )
            if handle_generation is not None and handle_generation != receipt.generation:
                raise CapabilityRevokedError(
                    receipt.activation_id,
                    receipt.integration_id,
                    f"generation_mismatch_{handle_generation}_expected_{receipt.generation}",
                )

            desc = self._resolve_descriptor(receipt.integration_id, current_descriptor)

        reasons, widened = self._consent_deltas(receipt, desc)
        if reasons:
            raise FreshConsentRequiredError(
                activation_id=receipt.activation_id,
                integration_id=receipt.integration_id,
                reasons=reasons,
                widened_permissions=widened,
                previous_digest=receipt.digest,
                current_digest=desc.digest,
                previous_destination=receipt.destination,
                current_destination=desc.destination,
            )

        if required_permissions:
            requested = _normalize_str_tuple(required_permissions, "required_permissions")
            missing = tuple(sorted(set(requested) - set(receipt.permissions)))
            if missing:
                raise CapabilityDeniedError(receipt.activation_id, receipt.integration_id, missing)

        return receipt

    def get_active_receipt(self, integration_id: str, workspace_id: str) -> ActivationReceipt | None:
        clean_id = _require_identifier(integration_id, "integration_id")
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        with self._lock:
            state = self._load_state_from_disk()
            return self._active_receipt_in_state(state, clean_ws, clean_id)

    def current_generation(self, integration_id: str, workspace_id: str) -> int:
        clean_id = _require_identifier(integration_id, "integration_id")
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        with self._lock:
            state = self._load_state_from_disk()
            return int(state["generations"].get(_scope_key(clean_ws, clean_id), 0))

    # ---- associated lifecycle artifacts (approvals, grants, triggers, jobs, findings)

    def record_approval(
        self,
        activation: ActivationReceipt | str,
        *,
        scope: str,
        approval_id: str | None = None,
    ) -> ApprovalRecord:
        clean_scope = _require_non_empty(scope, "scope")
        receipt = self.check_effective_capability(activation)
        with self._lock:
            candidate = copy.deepcopy(self._load_state_from_disk())
            record = ApprovalRecord(
                approval_id=approval_id or f"apr-{uuid4().hex}",
                activation_id=receipt.activation_id,
                generation=receipt.generation,
                integration_id=receipt.integration_id,
                workspace_id=receipt.workspace_id,
                scope=clean_scope,
                valid=True,
            )
            candidate["approvals"][record.approval_id] = record.to_dict()
            self._persist_state(candidate)
            self._state = candidate
            return record

    def record_grant(
        self,
        activation: ActivationReceipt | str,
        *,
        scope: str,
        used: bool = False,
        grant_id: str | None = None,
    ) -> GrantRecord:
        clean_scope = _require_non_empty(scope, "scope")
        receipt = self.check_effective_capability(activation)
        with self._lock:
            candidate = copy.deepcopy(self._load_state_from_disk())
            record = GrantRecord(
                grant_id=grant_id or f"grt-{uuid4().hex}",
                activation_id=receipt.activation_id,
                generation=receipt.generation,
                integration_id=receipt.integration_id,
                workspace_id=receipt.workspace_id,
                scope=clean_scope,
                used=bool(used),
                revoked=False,
            )
            candidate["grants"][record.grant_id] = record.to_dict()
            self._persist_state(candidate)
            self._state = candidate
            return record

    def enqueue_trigger(
        self,
        activation: ActivationReceipt | str,
        *,
        kind: str = "trigger",
        trigger_id: str | None = None,
    ) -> QueuedTriggerRecord:
        if kind not in ("queued_start", "trigger"):
            raise IntegrationValidationError(f"kind must be 'queued_start' or 'trigger', got {kind!r}")
        receipt = self.check_effective_capability(activation)
        with self._lock:
            candidate = copy.deepcopy(self._load_state_from_disk())
            record = QueuedTriggerRecord(
                trigger_id=trigger_id or f"trg-{uuid4().hex}",
                activation_id=receipt.activation_id,
                generation=receipt.generation,
                integration_id=receipt.integration_id,
                workspace_id=receipt.workspace_id,
                kind=kind,
                status="queued",
            )
            candidate["triggers"][record.trigger_id] = record.to_dict()
            self._persist_state(candidate)
            self._state = candidate
            return record

    def record_active_job(
        self,
        activation: ActivationReceipt | str,
        *,
        job_id: str | None = None,
        status: str = "running",
        checkpoint_ref: str | None = None,
    ) -> JobRecoveryRecord:
        clean_status = _require_non_empty(status, "status")
        receipt = self.check_effective_capability(activation)
        with self._lock:
            candidate = copy.deepcopy(self._load_state_from_disk())
            record = JobRecoveryRecord(
                job_id=job_id or f"job-{uuid4().hex}",
                activation_id=receipt.activation_id,
                generation=receipt.generation,
                integration_id=receipt.integration_id,
                workspace_id=receipt.workspace_id,
                status=clean_status,
                recoverable=True,
                checkpoint_ref=checkpoint_ref,
                preserved_on_disable=False,
            )
            candidate["jobs"][record.job_id] = record.to_dict()
            self._persist_state(candidate)
            self._state = candidate
            return record

    def record_finding(
        self,
        *,
        workspace_id: str,
        integration_id: str,
        summary: str,
        artifact_ref: str | None = None,
        finding_id: str | None = None,
    ) -> FindingRecord:
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        clean_id = _require_identifier(integration_id, "integration_id")
        clean_summary = _require_non_empty(summary, "summary")
        with self._lock:
            candidate = copy.deepcopy(self._load_state_from_disk())
            record = FindingRecord(
                finding_id=finding_id or f"fnd-{uuid4().hex}",
                workspace_id=clean_ws,
                integration_id=clean_id,
                summary=clean_summary,
                artifact_ref=artifact_ref,
                created_at=_utc_now(),
            )
            candidate["findings"][record.finding_id] = record.to_dict()
            self._persist_state(candidate)
            self._state = candidate
            return record

    def list_approvals(
        self,
        *,
        workspace_id: str | None = None,
        integration_id: str | None = None,
    ) -> tuple[ApprovalRecord, ...]:
        with self._lock:
            state = self._load_state_from_disk()
            rows = [ApprovalRecord.from_dict(r) for r in state["approvals"].values()]
        if workspace_id is not None:
            rows = [r for r in rows if r.workspace_id == workspace_id]
        if integration_id is not None:
            rows = [r for r in rows if r.integration_id == integration_id]
        return tuple(rows)

    def list_grants(
        self,
        *,
        workspace_id: str | None = None,
        integration_id: str | None = None,
    ) -> tuple[GrantRecord, ...]:
        with self._lock:
            state = self._load_state_from_disk()
            rows = [GrantRecord.from_dict(r) for r in state["grants"].values()]
        if workspace_id is not None:
            rows = [r for r in rows if r.workspace_id == workspace_id]
        if integration_id is not None:
            rows = [r for r in rows if r.integration_id == integration_id]
        return tuple(rows)

    def list_triggers(
        self,
        *,
        workspace_id: str | None = None,
        integration_id: str | None = None,
    ) -> tuple[QueuedTriggerRecord, ...]:
        with self._lock:
            state = self._load_state_from_disk()
            rows = [QueuedTriggerRecord.from_dict(r) for r in state["triggers"].values()]
        if workspace_id is not None:
            rows = [r for r in rows if r.workspace_id == workspace_id]
        if integration_id is not None:
            rows = [r for r in rows if r.integration_id == integration_id]
        return tuple(rows)

    def list_jobs(
        self,
        *,
        workspace_id: str | None = None,
        integration_id: str | None = None,
    ) -> tuple[JobRecoveryRecord, ...]:
        with self._lock:
            state = self._load_state_from_disk()
            rows = [JobRecoveryRecord.from_dict(r) for r in state["jobs"].values()]
        if workspace_id is not None:
            rows = [r for r in rows if r.workspace_id == workspace_id]
        if integration_id is not None:
            rows = [r for r in rows if r.integration_id == integration_id]
        return tuple(rows)

    def list_findings(
        self,
        *,
        workspace_id: str | None = None,
        integration_id: str | None = None,
    ) -> tuple[FindingRecord, ...]:
        with self._lock:
            state = self._load_state_from_disk()
            rows = [FindingRecord.from_dict(r) for r in state["findings"].values()]
        if workspace_id is not None:
            rows = [r for r in rows if r.workspace_id == workspace_id]
        if integration_id is not None:
            rows = [r for r in rows if r.integration_id == integration_id]
        return tuple(rows)

    def is_approval_valid(self, approval_id: str) -> bool:
        with self._lock:
            state = self._load_state_from_disk()
            raw = state["approvals"].get(approval_id)
            if raw is None or not raw.get("valid"):
                return False
            act = state["activations"].get(raw["activation_id"])
            if act is None or not act.get("active"):
                return False
            key = _scope_key(raw["workspace_id"], raw["integration_id"])
            return int(raw["generation"]) == int(state["generations"].get(key, 0))

    def is_grant_valid(self, grant_id: str) -> bool:
        with self._lock:
            state = self._load_state_from_disk()
            raw = state["grants"].get(grant_id)
            if raw is None or raw.get("revoked"):
                return False
            act = state["activations"].get(raw["activation_id"])
            if act is None or not act.get("active"):
                return False
            key = _scope_key(raw["workspace_id"], raw["integration_id"])
            return int(raw["generation"]) == int(state["generations"].get(key, 0))

    def is_trigger_valid(self, trigger_id: str) -> bool:
        with self._lock:
            state = self._load_state_from_disk()
            raw = state["triggers"].get(trigger_id)
            if raw is None or raw.get("status") != "queued":
                return False
            act = state["activations"].get(raw["activation_id"])
            if act is None or not act.get("active"):
                return False
            key = _scope_key(raw["workspace_id"], raw["integration_id"])
            return int(raw["generation"]) == int(state["generations"].get(key, 0))

    # ---- disable

    def _revoke_scope_in_candidate(
        self,
        candidate: dict[str, Any],
        *,
        workspace_id: str,
        integration_id: str,
        reason: str,
        now: str,
    ) -> dict[str, Any]:
        key = _scope_key(workspace_id, integration_id)
        previous_generation = int(candidate["generations"].get(key, 0))
        new_generation = previous_generation + 1
        candidate["generations"][key] = new_generation

        revoked_activations: list[str] = []
        for act_id, raw in candidate["activations"].items():
            if (
                raw.get("workspace_id") == workspace_id
                and raw.get("integration_id") == integration_id
                and raw.get("active") is True
            ):
                raw["active"] = False
                raw["revoked_at"] = now
                raw["revocation_reason"] = reason
                revoked_activations.append(act_id)

        invalidated_approvals: list[str] = []
        for apr_id, raw in candidate["approvals"].items():
            if (
                raw.get("workspace_id") == workspace_id
                and raw.get("integration_id") == integration_id
                and raw.get("valid") is True
            ):
                raw["valid"] = False
                raw["invalidated_reason"] = reason
                invalidated_approvals.append(apr_id)

        revoked_grants: list[str] = []
        for grt_id, raw in candidate["grants"].items():
            if (
                raw.get("workspace_id") == workspace_id
                and raw.get("integration_id") == integration_id
                and not raw.get("used")
                and not raw.get("revoked")
            ):
                raw["revoked"] = True
                raw["revoked_reason"] = reason
                revoked_grants.append(grt_id)

        invalidated_triggers: list[str] = []
        for trg_id, raw in candidate["triggers"].items():
            if (
                raw.get("workspace_id") == workspace_id
                and raw.get("integration_id") == integration_id
                and raw.get("status") == "queued"
            ):
                raw["status"] = "invalidated"
                raw["invalidated_reason"] = reason
                invalidated_triggers.append(trg_id)

        # Preserve active job inspection/recovery records (never deleted).
        preserved_jobs: list[str] = []
        for job_id, raw in candidate["jobs"].items():
            if raw.get("workspace_id") == workspace_id and raw.get("integration_id") == integration_id:
                raw["recoverable"] = True
                raw["preserved_on_disable"] = True
                preserved_jobs.append(job_id)

        # Findings are strictly immutable and NEVER deleted.
        preserved_findings = [
            fnd_id
            for fnd_id, raw in candidate["findings"].items()
            if raw.get("workspace_id") == workspace_id and raw.get("integration_id") == integration_id
        ]

        return {
            "previous_generation": previous_generation,
            "new_generation": new_generation,
            "revoked_activations": revoked_activations,
            "invalidated_approvals": invalidated_approvals,
            "revoked_grants": revoked_grants,
            "invalidated_triggers": invalidated_triggers,
            "preserved_jobs": preserved_jobs,
            "preserved_findings": preserved_findings,
        }

    def disable_integration(
        self,
        integration_id: str,
        workspace_id: str,
        *,
        reason: str = "owner_disabled",
    ) -> DisableReceipt:
        """Disable an integration for one workspace.

        Increments/revokes the scope generation, invalidates stale approvals, unused grants,
        queued starts and triggers, while preserving active job recovery records and never
        deleting findings.
        """
        clean_id = _require_identifier(integration_id, "integration_id")
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        clean_reason = _require_non_empty(reason, "reason")
        with self._lock:
            candidate = copy.deepcopy(self._load_state_from_disk())
            now = _utc_now()
            summary = self._revoke_scope_in_candidate(
                candidate,
                workspace_id=clean_ws,
                integration_id=clean_id,
                reason=clean_reason,
                now=now,
            )
            self._persist_state(candidate)
            self._state = candidate
            return DisableReceipt(
                integration_id=clean_id,
                workspace_id=clean_ws,
                previous_generation=summary["previous_generation"],
                new_generation=summary["new_generation"],
                revoked_activation_ids=tuple(sorted(summary["revoked_activations"])),
                invalidated_approval_ids=tuple(sorted(summary["invalidated_approvals"])),
                revoked_grant_ids=tuple(sorted(summary["revoked_grants"])),
                invalidated_trigger_ids=tuple(sorted(summary["invalidated_triggers"])),
                preserved_job_ids=tuple(sorted(summary["preserved_jobs"])),
                preserved_finding_ids=tuple(sorted(summary["preserved_findings"])),
                disabled_at=now,
            )

    # ---- uninstall

    @staticmethod
    def _affected_workspaces_for_integration(
        state: Mapping[str, Any],
        integration_id: str,
        extra_workspace: str | None = None,
    ) -> tuple[str, ...]:
        workspaces: set[str] = set()
        if extra_workspace is not None:
            workspaces.add(extra_workspace)
        for section_name in ("activations", "approvals", "grants", "triggers", "jobs", "findings"):
            for raw in state[section_name].values():
                if raw.get("integration_id") == integration_id and raw.get("workspace_id"):
                    workspaces.add(str(raw["workspace_id"]))
        for scope_key in state["generations"]:
            if "::" in scope_key:
                ws, integ = scope_key.split("::", 1)
                if integ == integration_id:
                    workspaces.add(ws)
        return tuple(sorted(workspaces))

    @staticmethod
    def _build_shared_impact_disclosure(
        integration_id: str,
        affected_workspaces: Sequence[str],
        active_activation_count: int,
        preserved_job_count: int,
        preserved_finding_count: int,
    ) -> str:
        if len(affected_workspaces) > 1:
            ws_list = ", ".join(affected_workspaces)
            return (
                f"Uninstalling shared integration {integration_id!r} affects {len(affected_workspaces)} "
                f"workspaces ({ws_list}), revoking {active_activation_count} active activation(s); "
                f"{preserved_job_count} job recovery record(s) and {preserved_finding_count} finding(s) are preserved."
            )
        if len(affected_workspaces) == 1:
            return (
                f"Uninstalling integration {integration_id!r} affects workspace {affected_workspaces[0]!r}, "
                f"revoking {active_activation_count} active activation(s); "
                f"{preserved_job_count} job recovery record(s) and {preserved_finding_count} finding(s) are preserved."
            )
        return (
            f"Uninstalling integration {integration_id!r} affects no active workspaces; "
            f"{preserved_finding_count} finding(s) are preserved."
        )

    def preview_uninstall(
        self,
        integration_id: str,
        *,
        descriptor: IntegrationDescriptor | None = None,
    ) -> UninstallPreview:
        """Strictly observational preview of uninstalling an integration (zero disk writes)."""
        desc = self._resolve_descriptor(integration_id, descriptor)
        with self._lock:
            state = self._load_state_from_disk()
            affected = self._affected_workspaces_for_integration(state, desc.id)
            active_ids = tuple(
                sorted(
                    act_id
                    for act_id, raw in state["activations"].items()
                    if raw.get("integration_id") == desc.id and raw.get("active") is True
                )
            )
            job_ids = tuple(
                sorted(
                    job_id
                    for job_id, raw in state["jobs"].items()
                    if raw.get("integration_id") == desc.id
                )
            )
            finding_ids = tuple(
                sorted(
                    fnd_id
                    for fnd_id, raw in state["findings"].items()
                    if raw.get("integration_id") == desc.id
                )
            )
        disclosure = self._build_shared_impact_disclosure(
            desc.id, affected, len(active_ids), len(job_ids), len(finding_ids)
        )
        return UninstallPreview(
            integration_id=desc.id,
            removable=desc.removable,
            affected_workspaces=affected,
            active_activation_ids=active_ids,
            preserved_job_ids=job_ids,
            preserved_finding_ids=finding_ids,
            shared_impact_disclosure=disclosure,
            observational=True,
        )

    def uninstall_integration(
        self,
        integration_id: str,
        workspace_id: str | None = None,
        *,
        descriptor: IntegrationDescriptor | None = None,
        reason: str = "owner_uninstalled",
    ) -> UninstallReceipt:
        """Uninstall a removable integration, disclosing shared multi-workspace impact.

        Refuses non-removable bundled items with ``NotRemovableError``, revokes all
        capability handles durably across restarts, and never deletes findings.
        """
        desc = self._resolve_descriptor(integration_id, descriptor)
        if not desc.removable:
            raise NotRemovableError(desc.id)
        clean_ws = None if workspace_id is None else _require_identifier(workspace_id, "workspace_id")
        clean_reason = _require_non_empty(reason, "reason")

        with self._lock:
            candidate = copy.deepcopy(self._load_state_from_disk())
            now = _utc_now()
            affected = self._affected_workspaces_for_integration(candidate, desc.id, extra_workspace=clean_ws)

            revoked_activations: list[str] = []
            invalidated_approvals: list[str] = []
            revoked_grants: list[str] = []
            invalidated_triggers: list[str] = []
            preserved_jobs: list[str] = []
            preserved_findings: list[str] = []

            for ws in affected:
                summary = self._revoke_scope_in_candidate(
                    candidate,
                    workspace_id=ws,
                    integration_id=desc.id,
                    reason=clean_reason,
                    now=now,
                )
                revoked_activations.extend(summary["revoked_activations"])
                invalidated_approvals.extend(summary["invalidated_approvals"])
                revoked_grants.extend(summary["revoked_grants"])
                invalidated_triggers.extend(summary["invalidated_triggers"])
                preserved_jobs.extend(summary["preserved_jobs"])
                preserved_findings.extend(summary["preserved_findings"])

            if desc.id not in candidate["uninstalled"]:
                candidate["uninstalled"].append(desc.id)
                candidate["uninstalled"].sort()

            disclosure = self._build_shared_impact_disclosure(
                desc.id,
                affected,
                len(revoked_activations),
                len(preserved_jobs),
                len(preserved_findings),
            )

            self._persist_state(candidate)
            self._state = candidate
            return UninstallReceipt(
                integration_id=desc.id,
                affected_workspaces=affected,
                shared_impact_disclosure=disclosure,
                revoked_activation_ids=tuple(sorted(set(revoked_activations))),
                invalidated_approval_ids=tuple(sorted(set(invalidated_approvals))),
                revoked_grant_ids=tuple(sorted(set(revoked_grants))),
                invalidated_trigger_ids=tuple(sorted(set(invalidated_triggers))),
                preserved_job_ids=tuple(sorted(set(preserved_jobs))),
                preserved_finding_ids=tuple(sorted(set(preserved_findings))),
                uninstalled_at=now,
            )


# ---------------------------------------------------------------- TOML surgical editor


def _format_toml_key(key: str) -> str:
    if _BARE_TOML_KEY_RE.match(key):
        return key
    return json.dumps(key)


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_toml_value(item) for item in value) + "]"
    raise IntegrationValidationError(f"unsupported TOML value type: {type(value).__name__}")


def _extract_table_header_path(line: str) -> tuple[str, ...] | None:
    """Parse a TOML table header line into its exact nested key path tuple."""
    stripped = line.lstrip()
    if not stripped.startswith("["):
        return None
    try:
        parsed = tomllib.loads(stripped + "\n")
    except tomllib.TOMLDecodeError:
        return None
    path: list[str] = []
    node: Any = parsed
    while isinstance(node, dict) and len(node) == 1:
        key, child = next(iter(node.items()))
        path.append(key)
        if isinstance(child, list) and len(child) == 1 and isinstance(child[0], dict):
            node = child[0]
        else:
            node = child
    return tuple(path) if path else None


def _advance_multiline_state(line: str, state: str | None) -> str | None:
    """Track TOML multiline string delimiters (triple quotes) across lines."""
    i = 0
    n = len(line)
    in_single_basic = False
    in_single_literal = False

    while i < n:
        if state == '"""':
            if line[i] == "\\":
                i += 2
                continue
            if line.startswith('"""', i):
                state = None
                i += 3
                continue
            i += 1
            continue
        if state == "'''":
            if line.startswith("'''", i):
                state = None
                i += 3
                continue
            i += 1
            continue
        if in_single_basic:
            if line[i] == "\\":
                i += 2
                continue
            if line[i] == '"':
                in_single_basic = False
            i += 1
            continue
        if in_single_literal:
            if line[i] == "'":
                in_single_literal = False
            i += 1
            continue

        ch = line[i]
        if ch == "#":
            break
        if line.startswith('"""', i):
            state = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            state = "'''"
            i += 3
            continue
        if ch == '"':
            in_single_basic = True
            i += 1
            continue
        if ch == "'":
            in_single_literal = True
            i += 1
            continue
        i += 1

    return state


def _split_toml_sections(text: str) -> list[tuple[tuple[str, ...], list[str]]]:
    """Split a TOML document into ordered `(table_key_path, lines)` sections."""
    lines = text.splitlines(keepends=True)
    sections: list[tuple[tuple[str, ...], list[str]]] = []
    current_path: tuple[str, ...] = ()
    current_lines: list[str] = []
    multiline_state: str | None = None

    for line in lines:
        if multiline_state is None:
            header_path = _extract_table_header_path(line)
            if header_path is not None:
                if current_lines or current_path:
                    sections.append((current_path, current_lines))
                current_path = header_path
                current_lines = [line]
                continue
        current_lines.append(line)
        multiline_state = _advance_multiline_state(line, multiline_state)

    if current_lines or current_path:
        sections.append((current_path, current_lines))
    return sections


def _is_owned_mcp_section(key_path: tuple[str, ...], server_name: str) -> bool:
    return len(key_path) >= 2 and key_path[0] == "mcp_servers" and key_path[1] == server_name


def _render_codex_mcp_section(
    *,
    server_name: str,
    command: str,
    args: tuple[str, ...],
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    enabled: bool = True,
) -> str:
    formatted_server = _format_toml_key(server_name)
    lines = [
        f"{_MANAGED_COMMENT_PREFIX}{server_name}",
        f"[mcp_servers.{formatted_server}]",
        f"command = {_format_toml_value(command)}",
        f"args = {_format_toml_value(list(args))}",
        f"enabled = {_format_toml_value(enabled)}",
    ]
    if cwd is not None:
        lines.append(f"cwd = {_format_toml_value(cwd)}")
    if env:
        lines.append("")
        lines.append(f"[mcp_servers.{formatted_server}.env]")
        for key in sorted(env):
            lines.append(f"{_format_toml_key(key)} = {_format_toml_value(env[key])}")
    return "\n".join(lines) + "\n"


def _strip_trailing_managed_comment(lines: list[str], server_name: str) -> list[str]:
    """Remove our exact managed comment marker if it immediately precedes an owned table."""
    marker = f"{_MANAGED_COMMENT_PREFIX}{server_name}"
    out = list(lines)
    while out and out[-1].strip() == "":
        # Keep track of blank lines; only pop managed comment if directly above.
        break
    idx = len(out) - 1
    while idx >= 0 and out[idx].strip() == "":
        idx -= 1
    if idx >= 0 and out[idx].strip() == marker:
        del out[idx]
    return out


def _normalize_section_join(chunks: Sequence[str]) -> str:
    non_empty = [chunk for chunk in chunks if chunk]
    if not non_empty:
        return ""
    result = ""
    for chunk in non_empty:
        if not result:
            result = chunk.lstrip("\n")
        else:
            result = result.rstrip("\n") + "\n\n" + chunk.lstrip("\n")
    return result.rstrip("\n") + "\n"


def _apply_codex_toml_upsert(
    original_text: str,
    *,
    server_name: str,
    rendered_section: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Surgically upsert `[mcp_servers.<server_name>]` while preserving all unrelated content."""
    try:
        original_parsed = tomllib.loads(original_text) if original_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise ConfigFormatError(f"existing Codex config.toml is invalid TOML: {exc}") from exc

    sections = _split_toml_sections(original_text)
    chunks: list[str] = []
    inserted = False

    for key_path, sec_lines in sections:
        if _is_owned_mcp_section(key_path, server_name):
            # Remove managed marker comment attached to the tail of the prior section.
            if chunks:
                prior_lines = _strip_trailing_managed_comment(chunks[-1].splitlines(keepends=True), server_name)
                chunks[-1] = "".join(prior_lines)
            if not inserted:
                chunks.append(rendered_section)
                inserted = True
            continue
        chunks.append("".join(sec_lines))

    if not inserted:
        chunks.append(rendered_section)

    candidate_text = _normalize_section_join(chunks)
    try:
        candidate_parsed = tomllib.loads(candidate_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigFormatError(
            f"unable to safely update [mcp_servers.{server_name}] without TOML conflict: {exc}"
        ) from exc

    _verify_unrelated_toml_preserved(original_parsed, candidate_parsed, server_name=server_name)
    return candidate_text, original_parsed, candidate_parsed


def _apply_codex_toml_remove(
    original_text: str,
    *,
    server_name: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Surgically remove ONLY `[mcp_servers.<server_name>]` (and subtables) from TOML text."""
    try:
        original_parsed = tomllib.loads(original_text) if original_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise ConfigFormatError(f"existing Codex config.toml is invalid TOML: {exc}") from exc

    sections = _split_toml_sections(original_text)
    chunks: list[str] = []
    for key_path, sec_lines in sections:
        if _is_owned_mcp_section(key_path, server_name):
            if chunks:
                prior_lines = _strip_trailing_managed_comment(chunks[-1].splitlines(keepends=True), server_name)
                chunks[-1] = "".join(prior_lines)
            continue
        chunks.append("".join(sec_lines))

    candidate_text = _normalize_section_join(chunks) if any(c.strip() for c in chunks) else ""
    try:
        candidate_parsed = tomllib.loads(candidate_text) if candidate_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise ConfigFormatError(f"removing [mcp_servers.{server_name}] produced invalid TOML: {exc}") from exc

    if server_name in candidate_parsed.get("mcp_servers", {}):
        raise ConfigFormatError(
            f"entry mcp_servers.{server_name!r} remained present after section removal (check inline table form)"
        )
    _verify_unrelated_toml_preserved(original_parsed, candidate_parsed, server_name=server_name)
    return candidate_text, original_parsed, candidate_parsed


def _verify_unrelated_toml_preserved(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    server_name: str,
) -> None:
    before_other = {k: v for k, v in before.items() if k != "mcp_servers"}
    after_other = {k: v for k, v in after.items() if k != "mcp_servers"}
    if before_other != after_other:
        raise ConfigFormatError("unrelated TOML top-level tables or settings would be altered")

    before_mcp = before.get("mcp_servers", {})
    after_mcp = after.get("mcp_servers", {})
    if not isinstance(before_mcp, Mapping) or not isinstance(after_mcp, Mapping):
        raise ConfigFormatError("mcp_servers must be a TOML table")
    before_other_servers = {k: v for k, v in before_mcp.items() if k != server_name}
    after_other_servers = {k: v for k, v in after_mcp.items() if k != server_name}
    if before_other_servers != after_other_servers:
        raise ConfigFormatError("unrelated [mcp_servers.*] entries would be altered")


# ---------------------------------------------------------------- Codex host registrar


@dataclass(frozen=True, slots=True)
class CodexRegistrationPreview:
    """Strictly observational preview of a scoped Codex MCP host registration."""

    workspace_id: str
    server_name: str
    codex_config_path: str
    config_exists: bool
    config_sha256: str
    rendered_section: str
    toml_diff: str
    preserved_servers: tuple[str, ...]
    replaces_existing: bool
    observational: bool = True


@dataclass(frozen=True, slots=True)
class CodexHostBinding:
    """Active or revoked binding record for one scoped Codex MCP host registration."""

    binding_id: str
    workspace_id: str
    server_name: str
    generation: int
    activation_id: str | None
    codex_config_path: str
    config_sha256: str
    command: str
    args: tuple[str, ...]
    active: bool
    registered_at: str
    revoked_at: str | None = None


@dataclass(frozen=True, slots=True)
class CodexVerificationReport:
    """Verification result after inspecting `codex_config_path` and binding state."""

    server_name: str
    present_in_config: bool
    binding_active: bool
    current_generation: int
    preserved_servers: tuple[str, ...]
    config_sha256: str
    clean_for_reconnect: bool


@dataclass(frozen=True, slots=True)
class CodexRemovalReceipt:
    """Audit receipt proving revocation-first removal of a Codex MCP host registration."""

    workspace_id: str
    server_name: str
    revoked_binding_id: str | None
    previous_generation: int
    revoked_generation: int
    cancelled_subscription_ids: tuple[str, ...]
    ordered_steps: tuple[str, ...]
    removed_from_toml: bool
    preserved_servers: tuple[str, ...]
    config_sha256: str
    verification: CodexVerificationReport
    removed_at: str


@dataclass(slots=True)
class _HostSubscription:
    subscription_id: str
    server_name: str
    binding_id: str
    cancel_callback: Callable[[], None] | None
    cancelled: bool = False


class CodexHostRegistrar:
    """Reversible, CAS-protected Codex MCP host registration manager (SUB-258 / SUB-214).

    Always requires an explicit ``codex_config_path`` and never defaults to the user's
    real ``~/.codex`` directory.
    """

    def __init__(
        self,
        codex_config_path: Path | str,
        *,
        lifecycle_store: IntegrationLifecycleStore | None = None,
    ) -> None:
        if not codex_config_path:
            raise IntegrationValidationError("codex_config_path must be explicitly provided")
        self._config_path = Path(codex_config_path)
        self._lifecycle_store = lifecycle_store
        self._lock = threading.RLock()
        self._generations: dict[str, int] = {}
        self._bindings: dict[str, CodexHostBinding] = {}
        self._bindings_by_server: dict[str, str] = {}
        self._subscriptions: dict[str, _HostSubscription] = {}

    @property
    def codex_config_path(self) -> Path:
        return self._config_path

    def _read_config_with_sha(self) -> tuple[bool, str, str]:
        raw_bytes = _read_regular_file_bytes(
            self._config_path, "codex config.toml", max_bytes=_store_bytes_max
        )
        if raw_bytes is None:
            return False, "", _ABSENT_SHA256
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ConfigFormatError(f"codex config.toml is not valid UTF-8: {exc}") from exc
        return True, text, _sha256_bytes(raw_bytes)

    def _existing_file_mode(self) -> int:
        try:
            st = os.lstat(self._config_path)
        except FileNotFoundError:
            return 0o600
        return stat.S_IMODE(st.st_mode)

    def _validate_registration_args(
        self,
        workspace_id: str,
        server_name: str,
        command: str,
        args: Sequence[str],
        env: Mapping[str, str] | None,
        cwd: str | None,
    ) -> tuple[str, str, str, tuple[str, ...], dict[str, str] | None, str | None]:
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        clean_server = _require_non_empty(server_name, "server_name")
        if not _BARE_TOML_KEY_RE.match(clean_server):
            raise IntegrationValidationError(
                f"server_name must contain only ASCII letters, digits, '_' or '-', got {clean_server!r}"
            )
        clean_cmd = _require_non_empty(command, "command")
        if isinstance(args, (str, bytes)):
            raise IntegrationValidationError("args must be a sequence of strings, not a bare string")
        clean_args = tuple(str(a) for a in args)
        clean_env: dict[str, str] | None = None
        if env is not None:
            clean_env = {}
            for k, v in env.items():
                clean_k = _require_non_empty(k, "env key")
                if not isinstance(v, str):
                    raise IntegrationValidationError(f"env value for {clean_k!r} must be a string")
                clean_env[clean_k] = v
        clean_cwd = None if cwd is None else _require_non_empty(cwd, "cwd")
        return clean_ws, clean_server, clean_cmd, clean_args, clean_env, clean_cwd

    def preview_codex_registration(
        self,
        workspace_id: str,
        server_name: str,
        command: str,
        args: Sequence[str] = (),
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        enabled: bool = True,
    ) -> CodexRegistrationPreview:
        """Strictly observational TOML diff preview for Codex MCP registration (zero disk writes)."""
        clean_ws, clean_server, clean_cmd, clean_args, clean_env, clean_cwd = (
            self._validate_registration_args(workspace_id, server_name, command, args, env, cwd)
        )
        with self._lock:
            exists, original_text, sha = self._read_config_with_sha()
            rendered = _render_codex_mcp_section(
                server_name=clean_server,
                command=clean_cmd,
                args=clean_args,
                env=clean_env,
                cwd=clean_cwd,
                enabled=bool(enabled),
            )
            candidate_text, original_parsed, _ = _apply_codex_toml_upsert(
                original_text,
                server_name=clean_server,
                rendered_section=rendered,
            )
            existing_mcp = original_parsed.get("mcp_servers", {})
            preserved = tuple(sorted(k for k in existing_mcp if k != clean_server))
            diff_text = _unified_diff(
                original_text,
                candidate_text,
                fromfile=f"a/{self._config_path.name}",
                tofile=f"b/{self._config_path.name}",
            )
            return CodexRegistrationPreview(
                workspace_id=clean_ws,
                server_name=clean_server,
                codex_config_path=str(self._config_path),
                config_exists=exists,
                config_sha256=sha,
                rendered_section=rendered,
                toml_diff=diff_text,
                preserved_servers=preserved,
                replaces_existing=clean_server in existing_mcp,
                observational=True,
            )

    def register_codex_workspace(
        self,
        workspace_id: str,
        server_name: str,
        command: str,
        args: Sequence[str] = (),
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        enabled: bool = True,
        owner_confirmed: bool = True,
        expected_sha256: str | None = None,
        before_write_hook: Callable[[], None] | None = None,
    ) -> CodexHostBinding:
        """Atomically register ONLY `[mcp_servers.<server_name>]` with SHA-256 CAS protection."""
        clean_ws, clean_server, clean_cmd, clean_args, clean_env, clean_cwd = (
            self._validate_registration_args(workspace_id, server_name, command, args, env, cwd)
        )
        if not owner_confirmed:
            raise OwnerConfirmationRequiredError(
                f"registering Codex MCP server {clean_server!r} requires explicit owner confirmation"
            )

        with self._lock:
            _, original_text, before_sha = self._read_config_with_sha()
            if expected_sha256 is not None and before_sha != expected_sha256:
                raise ConcurrentConfigEditError(self._config_path, expected_sha256, before_sha)

            rendered = _render_codex_mcp_section(
                server_name=clean_server,
                command=clean_cmd,
                args=clean_args,
                env=clean_env,
                cwd=clean_cwd,
                enabled=bool(enabled),
            )
            candidate_text, _, _ = _apply_codex_toml_upsert(
                original_text,
                server_name=clean_server,
                rendered_section=rendered,
            )
            encoded = candidate_text.encode("utf-8")
            mode = self._existing_file_mode()

            def _cas_before_replace() -> None:
                if before_write_hook is not None:
                    before_write_hook()
                _, _, current_sha = self._read_config_with_sha()
                if current_sha != before_sha:
                    raise ConcurrentConfigEditError(self._config_path, before_sha, current_sha)

            _atomic_write_bytes(
                self._config_path,
                encoded,
                mode=mode,
                label="codex config.toml",
                before_replace=_cas_before_replace,
            )

            activation_id: str | None = None
            if self._lifecycle_store is not None:
                receipt = self._lifecycle_store.enable_integration(
                    CODEX_INTEGRATION_ID,
                    clean_ws,
                    owner_confirmed=True,
                )
                activation_id = receipt.activation_id
                generation = max(self._generations.get(clean_server, 0) + 1, receipt.generation)
            else:
                generation = self._generations.get(clean_server, 0) + 1

            self._generations[clean_server] = generation
            now = _utc_now()

            # Supersede any previous active binding for this server.
            prev_id = self._bindings_by_server.get(clean_server)
            if prev_id is not None and prev_id in self._bindings:
                prev = self._bindings[prev_id]
                if prev.active:
                    self._bindings[prev_id] = replace(prev, active=False, revoked_at=now)

            binding = CodexHostBinding(
                binding_id=f"cdx-{uuid4().hex}",
                workspace_id=clean_ws,
                server_name=clean_server,
                generation=generation,
                activation_id=activation_id,
                codex_config_path=str(self._config_path),
                config_sha256=_sha256_bytes(encoded),
                command=clean_cmd,
                args=clean_args,
                active=True,
                registered_at=now,
            )
            self._bindings[binding.binding_id] = binding
            self._bindings_by_server[clean_server] = binding.binding_id
            return binding

    def register_subscription(
        self,
        binding: CodexHostBinding | str,
        *,
        subscription_id: str | None = None,
        cancel_callback: Callable[[], None] | None = None,
    ) -> str:
        """Attach an active host subscription to a Codex binding so removal cancels it."""
        binding_id = binding.binding_id if isinstance(binding, CodexHostBinding) else _require_non_empty(
            binding, "binding"
        )
        with self._lock:
            record = self._bindings.get(binding_id)
            if record is None or not record.active:
                raise CapabilityRevokedError(binding_id, CODEX_INTEGRATION_ID, "binding_not_active")
            sub_id = subscription_id or f"sub-{uuid4().hex}"
            self._subscriptions[sub_id] = _HostSubscription(
                subscription_id=sub_id,
                server_name=record.server_name,
                binding_id=binding_id,
                cancel_callback=cancel_callback,
            )
            return sub_id

    def is_binding_active(self, binding: CodexHostBinding | str) -> bool:
        """Check whether a Codex host binding and its generation remain active."""
        binding_id = binding.binding_id if isinstance(binding, CodexHostBinding) else binding
        expected_gen = binding.generation if isinstance(binding, CodexHostBinding) else None
        with self._lock:
            record = self._bindings.get(binding_id)
            if record is None or not record.active:
                return False
            current_gen = self._generations.get(record.server_name, 0)
            if record.generation != current_gen:
                return False
            if expected_gen is not None and expected_gen != current_gen:
                return False
            if self._lifecycle_store is not None and record.activation_id is not None:
                try:
                    self._lifecycle_store.check_effective_capability(record.activation_id)
                except IntegrationLifecycleError:
                    return False
            return True

    def verify_binding(self, binding: CodexHostBinding | str) -> CodexHostBinding:
        """Raise ``CapabilityRevokedError`` if a Codex host binding is revoked or stale."""
        binding_id = binding.binding_id if isinstance(binding, CodexHostBinding) else binding
        if not self.is_binding_active(binding):
            raise CapabilityRevokedError(binding_id, CODEX_INTEGRATION_ID, "codex_binding_revoked")
        with self._lock:
            return self._bindings[binding_id]

    def verify_codex_workspace(self, server_name: str) -> CodexVerificationReport:
        """Inspect `codex_config_path` and binding state to verify presence or clean absence."""
        clean_server = _require_non_empty(server_name, "server_name")
        with self._lock:
            exists, text, sha = self._read_config_with_sha()
            parsed = tomllib.loads(text) if exists and text.strip() else {}
            mcp_servers = parsed.get("mcp_servers", {})
            if not isinstance(mcp_servers, Mapping):
                raise ConfigFormatError("mcp_servers must be a TOML table")
            present = clean_server in mcp_servers
            preserved = tuple(sorted(k for k in mcp_servers if k != clean_server))
            binding_id = self._bindings_by_server.get(clean_server)
            binding_active = False if binding_id is None else self.is_binding_active(binding_id)
            current_gen = self._generations.get(clean_server, 0)
            return CodexVerificationReport(
                server_name=clean_server,
                present_in_config=present,
                binding_active=binding_active,
                current_generation=current_gen,
                preserved_servers=preserved,
                config_sha256=sha,
                clean_for_reconnect=(not present and not binding_active),
            )

    def remove_codex_workspace(
        self,
        workspace_id: str,
        server_name: str,
        *,
        expected_sha256: str | None = None,
        on_revoke_generation: Callable[[CodexHostBinding | None, int], None] | None = None,
        on_cancel_subscriptions: Callable[[tuple[str, ...]], None] | None = None,
        before_write_hook: Callable[[], None] | None = None,
    ) -> CodexRemovalReceipt:
        """Reversibly remove a Codex workspace MCP registration in strict revocation-first order.

        Exact step order:
        1. ``revoke_generation``: increment/revoke binding generation (and lifecycle activation) FIRST.
        2. ``cancel_subscriptions``: cancel all active subscriptions bound to this server.
        3. ``remove_toml_entry``: CAS-checked surgical removal of ONLY ``[mcp_servers.<server_name>]``.
        4. ``verify_absence``: re-read TOML and confirm clean absence and preserved unrelated entries.
        """
        clean_ws = _require_identifier(workspace_id, "workspace_id")
        clean_server = _require_non_empty(server_name, "server_name")
        if not _BARE_TOML_KEY_RE.match(clean_server):
            raise IntegrationValidationError(
                f"server_name must contain only ASCII letters, digits, '_' or '-', got {clean_server!r}"
            )

        ordered_steps: list[str] = []
        with self._lock:
            now = _utc_now()
            binding_id = self._bindings_by_server.get(clean_server)
            existing_binding = None if binding_id is None else self._bindings.get(binding_id)
            previous_generation = self._generations.get(clean_server, 0)
            revoked_generation = previous_generation + 1

            # Step 1: Revoke binding generation FIRST (before touching config.toml).
            self._generations[clean_server] = revoked_generation
            if existing_binding is not None:
                revoked_binding = replace(existing_binding, active=False, revoked_at=now)
                self._bindings[existing_binding.binding_id] = revoked_binding
            else:
                revoked_binding = None

            if self._lifecycle_store is not None:
                self._lifecycle_store.disable_integration(
                    CODEX_INTEGRATION_ID,
                    clean_ws,
                    reason="codex_workspace_removed",
                )

            if on_revoke_generation is not None:
                on_revoke_generation(revoked_binding, revoked_generation)
            ordered_steps.append("revoke_generation")

            # Step 2: Cancel active subscriptions.
            cancelled_ids: list[str] = []
            for sub in list(self._subscriptions.values()):
                if sub.server_name == clean_server and not sub.cancelled:
                    sub.cancelled = True
                    cancelled_ids.append(sub.subscription_id)
                    if sub.cancel_callback is not None:
                        sub.cancel_callback()
            cancelled_tuple = tuple(sorted(cancelled_ids))
            if on_cancel_subscriptions is not None:
                on_cancel_subscriptions(cancelled_tuple)
            ordered_steps.append("cancel_subscriptions")

            # Step 3: Remove ONLY the owned [mcp_servers.<server_name>] entry with CAS protection.
            exists, original_text, before_sha = self._read_config_with_sha()
            if expected_sha256 is not None and before_sha != expected_sha256:
                raise ConcurrentConfigEditError(self._config_path, expected_sha256, before_sha)

            removed_from_toml = False
            final_sha = before_sha
            if exists:
                candidate_text, original_parsed, _ = _apply_codex_toml_remove(
                    original_text,
                    server_name=clean_server,
                )
                removed_from_toml = clean_server in original_parsed.get("mcp_servers", {})
                encoded = candidate_text.encode("utf-8")
                mode = self._existing_file_mode()

                def _cas_before_replace() -> None:
                    if before_write_hook is not None:
                        before_write_hook()
                    _, _, current_sha = self._read_config_with_sha()
                    if current_sha != before_sha:
                        raise ConcurrentConfigEditError(self._config_path, before_sha, current_sha)

                _atomic_write_bytes(
                    self._config_path,
                    encoded,
                    mode=mode,
                    label="codex config.toml",
                    before_replace=_cas_before_replace,
                )
                final_sha = _sha256_bytes(encoded)
            ordered_steps.append("remove_toml_entry")

            # Step 4: Verify clean absence and preserved unrelated host entries.
            verification = self.verify_codex_workspace(clean_server)
            if verification.present_in_config or verification.binding_active:
                raise ConfigFormatError(
                    f"verification failed after removing Codex server {clean_server!r}"
                )
            ordered_steps.append("verify_absence")

            return CodexRemovalReceipt(
                workspace_id=clean_ws,
                server_name=clean_server,
                revoked_binding_id=None if existing_binding is None else existing_binding.binding_id,
                previous_generation=previous_generation,
                revoked_generation=revoked_generation,
                cancelled_subscription_ids=cancelled_tuple,
                ordered_steps=tuple(ordered_steps),
                removed_from_toml=removed_from_toml,
                preserved_servers=verification.preserved_servers,
                config_sha256=final_sha,
                verification=verification,
                removed_at=now,
            )
