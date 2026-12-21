"""Isolation boundary guard for executable plugin extensions and multi-channel dispatch (SUB-591)."""

from __future__ import annotations

import sys
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Generic, TypeVar

from ._permission_contracts import (
    DecisionCode,
    DecisionReceipt,
    DispatchChannel,
    DispatchRequest,
    PermissionContractError,
    PermissionScope,
    canonical_path,
    non_empty,
    path_contained_in_any,
    redact_detail,
)
from .permissions import PermissionEnforcer

__all__ = (
    "ExecutionTier",
    "ExtensionRegistration",
    "ExtensionSandboxProfile",
    "IsolatedDispatchResult",
    "IsolationBoundaryError",
    "IsolationGuard",
    "IsolationMechanism",
    "IsolationStatus",
    "probe_host_isolation",
)

T = TypeVar("T")

_HOST_CREDENTIAL_SEGMENTS: tuple[tuple[str, ...], ...] = (
    (".config", "synth"),
    (".codex",),
    (".ssh",),
    (".aws",),
    (".gnupg",),
)


class ExecutionTier(StrEnum):
    DECLARATIVE = "declarative"
    TRUSTED_FIXTURE = "trusted_fixture"
    ISOLATED_EXECUTABLE = "isolated_executable"


class IsolationMechanism(StrEnum):
    SEATBELT = "seatbelt"
    BWRAP = "bwrap"
    CONTAINER = "container"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class IsolationStatus:
    available: bool
    mechanism: IsolationMechanism
    detail: str


def probe_host_isolation(
    *,
    platform: str | None = None,
    sandbox_exec_path: Path = Path("/usr/bin/sandbox-exec"),
    bwrap_path: Path = Path("/usr/bin/bwrap"),
) -> IsolationStatus:
    """Detect whether an OS process isolation backend is available on this host."""
    target = sys.platform if platform is None else platform
    if target == "darwin":
        if sandbox_exec_path.is_file():
            return IsolationStatus(True, IsolationMechanism.SEATBELT, f"seatbelt:{sandbox_exec_path}")
        return IsolationStatus(
            False, IsolationMechanism.UNAVAILABLE, f"seatbelt binary missing at {sandbox_exec_path}"
        )
    if target == "linux":
        if bwrap_path.is_file():
            return IsolationStatus(True, IsolationMechanism.BWRAP, f"bwrap:{bwrap_path}")
        return IsolationStatus(
            False, IsolationMechanism.UNAVAILABLE, f"bwrap binary missing at {bwrap_path}"
        )
    return IsolationStatus(
        False, IsolationMechanism.UNAVAILABLE, f"unsupported host platform for isolation: {target!r}"
    )


@dataclass(frozen=True, slots=True)
class ExtensionRegistration:
    package_id: str
    execution_tier: ExecutionTier
    state_dir: str
    project_root: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "package_id", non_empty(self.package_id, "package_id"))
        if not isinstance(self.execution_tier, ExecutionTier):
            raise PermissionContractError("execution_tier must be ExecutionTier")
        object.__setattr__(self, "state_dir", canonical_path(self.state_dir))
        object.__setattr__(self, "project_root", canonical_path(self.project_root))


@dataclass(frozen=True, slots=True)
class ExtensionSandboxProfile:
    package_id: str
    package_revision: str
    project_root: str
    state_dir: str
    read_roots: tuple[str, ...]
    write_roots: tuple[str, ...]
    network_enabled: bool
    allowed_hosts: tuple[str, ...]
    allow_subprocess: bool
    secret_refs: tuple[str, ...]
    mechanism: IsolationMechanism


class IsolationBoundaryError(PermissionError):
    """Typed boundary refusal raised when isolation or runtime permission fails closed."""

    def __init__(self, receipt: DecisionReceipt) -> None:
        self.receipt = receipt
        self.code = receipt.code
        super().__init__(f"{receipt.code.value}: {receipt.detail}")


@dataclass(frozen=True, slots=True)
class IsolatedDispatchResult(Generic[T]):
    receipt: DecisionReceipt
    profile: ExtensionSandboxProfile | None = None
    value: T | None = None


@dataclass(frozen=True, slots=True)
class _DeferredTrigger:
    trigger_id: str
    request: DispatchRequest
    runner: Callable[[ExtensionSandboxProfile | None], object]


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a, b = Path(path_a).resolve(strict=False), Path(path_b).resolve(strict=False)
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _touches_host_credentials(path_str: str) -> bool:
    resolved = Path(path_str).resolve(strict=False)
    parts = resolved.parts
    for segments in _HOST_CREDENTIAL_SEGMENTS:
        seg_len = len(segments)
        for idx in range(len(parts) - seg_len + 1):
            if parts[idx : idx + seg_len] == segments:
                return True
    return False


class IsolationGuard:
    """Enforces isolation availability, inter-extension separation, and per-dispatch grant checks."""

    def __init__(
        self,
        enforcer: PermissionEnforcer,
        *,
        isolation_probe: Callable[[], IsolationStatus] = probe_host_isolation,
    ) -> None:
        self._enforcer = enforcer
        self._probe = isolation_probe
        self._extensions: dict[str, ExtensionRegistration] = {}
        self._deferred: dict[str, _DeferredTrigger] = {}

    @property
    def enforcer(self) -> PermissionEnforcer:
        return self._enforcer

    def register_extension(
        self,
        package_id: str,
        *,
        execution_tier: ExecutionTier,
        state_dir: str | Path,
        project_root: str | Path,
    ) -> ExtensionRegistration:
        reg = ExtensionRegistration(
            package_id=package_id,
            execution_tier=execution_tier,
            state_dir=str(state_dir),
            project_root=str(project_root),
        )
        if _touches_host_credentials(reg.state_dir):
            raise PermissionContractError(
                f"extension {package_id!r} state_dir cannot target host credential directory"
            )
        for other_id, other in self._extensions.items():
            if other_id != package_id and _paths_overlap(reg.state_dir, other.state_dir):
                raise PermissionContractError(
                    f"extension {package_id!r} state_dir overlaps sibling extension {other_id!r}"
                )
        self._extensions[package_id] = reg
        return reg

    def execute(
        self,
        request: DispatchRequest,
        runner: Callable[[ExtensionSandboxProfile | None], T],
        *,
        now_s: float | None = None,
        secret_values_to_redact: Collection[str] = (),
        raise_on_deny: bool = False,
    ) -> IsolatedDispatchResult[T]:
        """Re-check isolation and runtime permissions before invoking runner."""
        ts = time.time() if now_s is None else now_s
        reg = self._extensions.get(request.package_id)

        def fail_closed(code: DecisionCode, detail: str) -> IsolatedDispatchResult[T]:
            clean, redacted = redact_detail(detail, extra_secrets=secret_values_to_redact)
            receipt = DecisionReceipt(
                receipt_id=f"iso-{uuid.uuid4().hex[:12]}",
                dispatch_id=request.dispatch_id,
                channel=request.channel,
                allowed=False,
                code=code,
                package_id=request.package_id,
                package_revision=request.package_revision,
                project_root=request.project_root,
                role=request.role,
                session_id=request.session_id,
                action=request.action,
                detail=clean,
                redacted_fields=redacted,
                external_effect_executed=False,
                charged_usd_micros=0,
                timestamp_s=ts,
            )
            self._enforcer.record_receipt(receipt)
            if raise_on_deny:
                raise IsolationBoundaryError(receipt)
            return IsolatedDispatchResult(receipt=receipt, profile=None, value=None)

        # Fail closed if an executable extension is unregistered or isolation is unavailable
        tier = ExecutionTier.ISOLATED_EXECUTABLE if reg is None else reg.execution_tier
        iso_status = self._probe()
        if tier is ExecutionTier.ISOLATED_EXECUTABLE and not iso_status.available:
            return fail_closed(
                DecisionCode.DENIED_ISOLATION_UNAVAILABLE,
                f"required isolation unavailable for executable extension {request.package_id}: {iso_status.detail}",
            )

        # Enforce host credential protection and inter-extension separation
        for path_str in (*request.read_paths, *request.write_paths):
            resolved = canonical_path(path_str)
            if _touches_host_credentials(resolved):
                return fail_closed(
                    DecisionCode.DENIED_ISOLATION_VIOLATION,
                    f"path {resolved} targets protected host credential store",
                )
            for other_id, other in self._extensions.items():
                if other_id != request.package_id and path_contained_in_any(resolved, (other.state_dir,)):
                    return fail_closed(
                        DecisionCode.DENIED_ISOLATION_VIOLATION,
                        f"extension {request.package_id} attempted access to sibling {other_id} state_dir",
                    )

        # Re-check runtime grant, policy narrowing, paths, network, secrets, tools, compute, and budget
        eval_receipt, grant, effective = self._enforcer.evaluate(
            request, now_s=ts, secret_values_to_redact=secret_values_to_redact
        )
        if not eval_receipt.allowed or grant is None or effective is None:
            self._enforcer.record_receipt(eval_receipt)
            if raise_on_deny:
                raise IsolationBoundaryError(eval_receipt)
            return IsolatedDispatchResult(receipt=eval_receipt, profile=None, value=None)

        profile: ExtensionSandboxProfile | None = None
        if tier is ExecutionTier.ISOLATED_EXECUTABLE:
            state_dir = reg.state_dir if reg is not None else canonical_path(
                Path(request.project_root) / ".synth" / "plugin-state" / request.package_id
            )
            profile = self._build_profile(request, effective, state_dir, iso_status.mechanism)

        dispatch_res = self._enforcer.dispatch(
            request,
            lambda: runner(profile),
            now_s=ts,
            secret_values_to_redact=secret_values_to_redact,
            raise_on_deny=False,
        )
        if not dispatch_res.receipt.allowed:
            if raise_on_deny:
                raise IsolationBoundaryError(dispatch_res.receipt)
            return IsolatedDispatchResult(receipt=dispatch_res.receipt, profile=None, value=None)
        return IsolatedDispatchResult(
            receipt=dispatch_res.receipt, profile=profile, value=dispatch_res.value
        )

    def schedule_deferred(
        self,
        request: DispatchRequest,
        runner: Callable[[ExtensionSandboxProfile | None], T],
        *,
        trigger_id: str | None = None,
    ) -> str:
        """Queue a deferred trigger; permissions and isolation are re-checked when fired."""
        deferred_request = replace(request, channel=DispatchChannel.DEFERRED_TRIGGER)
        resolved_id = trigger_id or f"trg-{uuid.uuid4().hex[:12]}"
        self._deferred[resolved_id] = _DeferredTrigger(
            trigger_id=resolved_id, request=deferred_request, runner=runner
        )
        return resolved_id

    def fire_deferred(
        self,
        trigger_id: str,
        *,
        now_s: float | None = None,
        secret_values_to_redact: Collection[str] = (),
        raise_on_deny: bool = False,
    ) -> IsolatedDispatchResult[object]:
        """Fire a previously scheduled trigger, re-checking all grants and isolation at execution time."""
        trigger = self._deferred.pop(trigger_id, None)
        if trigger is None:
            raise PermissionContractError(f"unknown deferred trigger {trigger_id!r}")
        return self.execute(
            trigger.request,
            trigger.runner,
            now_s=now_s,
            secret_values_to_redact=secret_values_to_redact,
            raise_on_deny=raise_on_deny,
        )

    def dispatch_mcp_call(
        self,
        request: DispatchRequest,
        runner: Callable[[ExtensionSandboxProfile | None], T],
        *,
        now_s: float | None = None,
        secret_values_to_redact: Collection[str] = (),
        raise_on_deny: bool = False,
    ) -> IsolatedDispatchResult[T]:
        """Enforce full runtime permission and isolation boundary on an MCP tool/resource call."""
        mcp_request = replace(request, channel=DispatchChannel.MCP_CALL)
        return self.execute(
            mcp_request,
            runner,
            now_s=now_s,
            secret_values_to_redact=secret_values_to_redact,
            raise_on_deny=raise_on_deny,
        )

    def dispatch_client_rpc(
        self,
        request: DispatchRequest,
        runner: Callable[[ExtensionSandboxProfile | None], T],
        *,
        now_s: float | None = None,
        secret_values_to_redact: Collection[str] = (),
        raise_on_deny: bool = False,
    ) -> IsolatedDispatchResult[T]:
        """Enforce full runtime permission and isolation boundary on a client RPC call."""
        rpc_request = replace(request, channel=DispatchChannel.CLIENT_RPC)
        return self.execute(
            rpc_request,
            runner,
            now_s=now_s,
            secret_values_to_redact=secret_values_to_redact,
            raise_on_deny=raise_on_deny,
        )

    @staticmethod
    def _build_profile(
        request: DispatchRequest,
        effective: PermissionScope,
        state_dir: str,
        mechanism: IsolationMechanism,
    ) -> ExtensionSandboxProfile:
        return ExtensionSandboxProfile(
            package_id=request.package_id,
            package_revision=request.package_revision,
            project_root=request.project_root,
            state_dir=state_dir,
            read_roots=tuple(sorted(effective.read_roots)),
            write_roots=tuple(sorted(effective.write_roots)),
            network_enabled=effective.network.enabled,
            allowed_hosts=tuple(sorted(effective.network.allowed_hosts)),
            allow_subprocess=effective.compute.allow_subprocess,
            secret_refs=tuple(sorted(effective.secret_refs)),
            mechanism=mechanism,
        )
