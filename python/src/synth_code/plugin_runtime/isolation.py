"""Isolation boundary guard for executable plugin extensions and multi-channel dispatch (SUB-591)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Generic, TypeVar

from .. import bubblewrap
from ..bubblewrap import BWRAP
from ..credential_files import credential_directory, process_homes
from ..limits import LIMITS
from ._isolated_tool import ToolOperation, run_read_tool
from ._permission_contracts import (
    DecisionCode,
    DecisionReceipt,
    DispatchChannel,
    DispatchRequest,
    PermissionContractError,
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
    "ToolOperation",
    "probe_host_isolation",
)

T = TypeVar("T")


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


def _probe_bwrap_dry_run(bwrap_path: Path) -> tuple[bool, str]:
    if sys.platform == "linux" and bwrap_path == BWRAP:
        try:
            bubblewrap.require(bwrap_path)
        except bubblewrap.SandboxRefused as error:
            return False, f"bwrap dry-run probe failed at {bwrap_path}: {error.code.value}"
        return True, f"bwrap:{bwrap_path}"
    trial = [
        str(bwrap_path), "--unshare-all", "--cap-drop", "ALL",
        "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
        "--", str(bwrap_path), "--version",
    ]
    try:
        done = subprocess.run(
            trial,
            env={"LC_ALL": "C"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=LIMITS.sandbox_trial_timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"bwrap dry-run probe failed at {bwrap_path}: {type(error).__name__}"
    if done.returncode != 0:
        return False, f"bwrap dry-run probe exited {done.returncode} at {bwrap_path}"
    return True, f"bwrap:{bwrap_path}"


def probe_host_isolation(
    *,
    platform: str | None = None,
    sandbox_exec_path: Path = Path("/usr/bin/sandbox-exec"),
    bwrap_path: Path = BWRAP,
) -> IsolationStatus:
    """Detect whether an OS process isolation backend is available on this host."""
    target = sys.platform if platform is None else platform
    if target == "darwin":
        if not sandbox_exec_path.is_file():
            return IsolationStatus(
                False, IsolationMechanism.UNAVAILABLE, f"seatbelt binary missing at {sandbox_exec_path}"
            )
        if not os.access(sandbox_exec_path, os.X_OK):
            return IsolationStatus(
                False, IsolationMechanism.UNAVAILABLE, f"seatbelt binary not executable at {sandbox_exec_path}"
            )
        return IsolationStatus(True, IsolationMechanism.SEATBELT, f"seatbelt:{sandbox_exec_path}")
    if target == "linux":
        if not bwrap_path.is_file():
            return IsolationStatus(
                False, IsolationMechanism.UNAVAILABLE, f"bwrap binary missing at {bwrap_path}"
            )
        if not os.access(bwrap_path, os.X_OK):
            return IsolationStatus(
                False, IsolationMechanism.UNAVAILABLE, f"bwrap binary not executable at {bwrap_path}"
            )
        ok, detail = _probe_bwrap_dry_run(bwrap_path)
        if ok:
            return IsolationStatus(True, IsolationMechanism.BWRAP, detail)
        return IsolationStatus(False, IsolationMechanism.UNAVAILABLE, detail)
    return IsolationStatus(
        False, IsolationMechanism.UNAVAILABLE, f"unsupported host platform for isolation: {target!r}"
    )


@dataclass(frozen=True, slots=True)
class ExtensionRegistration:
    package_id: str
    execution_tier: ExecutionTier
    state_dir: str
    project_root: str
    package_dir: Path | None = None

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
    runner: ToolOperation | Callable[[ExtensionSandboxProfile | None], object]


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a, b = Path(path_a).resolve(strict=False), Path(path_b).resolve(strict=False)
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _touches_host_credentials(path_str: str) -> bool:
    return credential_directory(Path(path_str).resolve(strict=False), process_homes())


class IsolationGuard:
    """Enforces isolation availability, inter-extension separation, and per-dispatch grant checks."""

    def __init__(
        self,
        enforcer: PermissionEnforcer,
        *,
        python: Path | None = None,
        isolation_probe: Callable[[], IsolationStatus] = probe_host_isolation,
    ) -> None:
        self._enforcer = enforcer
        self._python = python or Path(sys.executable)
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
        package_dir: Path | None = None,
    ) -> ExtensionRegistration:
        reg = ExtensionRegistration(
            package_id=package_id,
            execution_tier=execution_tier,
            state_dir=str(state_dir),
            project_root=str(project_root),
            package_dir=package_dir.absolute() if package_dir is not None else None,
        )
        prior = self._extensions.get(reg.package_id)
        if prior is not None and prior != reg:
            raise PermissionContractError("cannot replace a registered extension or its execution tier")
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
        runner: ToolOperation | Callable[[ExtensionSandboxProfile | None], T],
        *,
        now_s: float | None = None,
        secret_values_to_redact: Collection[str] = (),
        raise_on_deny: bool = False,
    ) -> IsolatedDispatchResult[T]:
        """Only explicitly registered declarative host actions may run in-process."""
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

        if reg is None:
            return fail_closed(DecisionCode.DENIED_ISOLATION_VIOLATION, "unknown extension")
        if request.project_root != reg.project_root:
            return fail_closed(DecisionCode.DENIED_PROJECT_MISMATCH, "registered project differs")
        executable = reg.execution_tier is not ExecutionTier.DECLARATIVE
        if executable:
            # The injected probe can veto execution. It cannot choose or enable a backend.
            status = probe_host_isolation()
            if not status.available or not self._probe().available:
                return fail_closed(
                    DecisionCode.DENIED_ISOLATION_UNAVAILABLE, "required isolation unavailable"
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
        if executable:
            if type(runner) is not ToolOperation or reg.package_dir is None:
                return fail_closed(
                    DecisionCode.DENIED_ISOLATION_VIOLATION, "registered SDK tool required"
                )
            if any(
                not any(Path(path).is_relative_to(root) for root in effective.read_roots)
                for path in request.read_paths
            ):
                return fail_closed(DecisionCode.DENIED_ISOLATION_VIOLATION, "unbound read")

            # Do not silently switch to a grant issued while the worker is running.
            request = replace(
                request,
                approval_digest=grant.consent_digest,
                grant_id=request.grant_id if request.handle_id is not None else grant.grant_id,
            )

            def current() -> bool:
                return self._enforcer.evaluate(request, now_s=now_s)[0].allowed

            try:
                output = run_read_tool(
                    request, runner, reg.package_dir, current=current, python=self._python
                )
            except (ValueError, TypeError, OSError, RecursionError, OverflowError, LookupError):
                return fail_closed(DecisionCode.DENIED_ISOLATION_VIOLATION, "confined read refused")
            profile = ExtensionSandboxProfile(
                package_id=request.package_id,
                package_revision=request.package_revision,
                project_root=reg.project_root,
                state_dir=reg.state_dir,
                read_roots=tuple(request.read_paths),
                write_roots=(),
                network_enabled=False,
                allowed_hosts=(),
                allow_subprocess=False,
                secret_refs=(),
                mechanism=status.mechanism,
            )

            # The worker has no effect channel. Release its typed result only after a fresh check.
            def deliver():
                return output
        else:
            if not callable(runner):
                return fail_closed(DecisionCode.DENIED_ISOLATION_VIOLATION, "expected host action")

            def deliver():
                return runner(None)

        dispatch_res = self._enforcer.dispatch(
            request,
            deliver,
            now_s=now_s,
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
        runner: ToolOperation | Callable[[ExtensionSandboxProfile | None], T],
        *,
        trigger_id: str | None = None,
    ) -> str:
        """Queue a deferred trigger; permissions and isolation are re-checked when fired."""
        if request.package_id not in self._extensions:
            raise PermissionContractError("cannot schedule an unregistered extension")
        deferred_request = replace(request, channel=DispatchChannel.DEFERRED_TRIGGER)
        resolved_id = trigger_id or f"trg-{uuid.uuid4().hex[:12]}"
        if resolved_id in self._deferred:
            raise PermissionContractError("duplicate trigger id")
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
        runner: ToolOperation | Callable[[ExtensionSandboxProfile | None], T],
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
        runner: ToolOperation | Callable[[ExtensionSandboxProfile | None], T],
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
