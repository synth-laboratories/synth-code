"""Portable bounded Code Mode wrapper projecting role-authorized tools (SUB-629).

Provides a model-agnostic, bounded script execution tool that projects ONLY
role-authorized tools into a sandboxed script call. Every nested tool call is
individually gated by grants, approval hooks, cancellation, wall-clock timeout,
call-count limits, and output byte budgets. Tool-free roles remain strictly
tool-free, and native programmatic calls / hosted interpreters remain separate
from portable sandboxed code mode.
"""

from __future__ import annotations

import ast
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "ApprovalDecision",
    "CancellationToken",
    "CodeExecutionKind",
    "CodeModeApprovalDeniedError",
    "CodeModeBoundaryError",
    "CodeModeBudgetExceededError",
    "CodeModeBudgets",
    "CodeModeCancelledError",
    "CodeModeError",
    "CodeModeGrantDeniedError",
    "CodeModeResult",
    "CodeModeSandboxError",
    "CodeModeTimeoutError",
    "GrantDecision",
    "NestedCallReceipt",
    "PortableCodeModeExecutor",
    "ProjectedToolSpec",
    "RoleToolPolicy",
    "ToolFreeRoleViolationError",
    "ToolRiskClass",
]

_FORBIDDEN_AST_NODES: tuple[type[ast.AST], ...] = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.AsyncFunctionDef,
    ast.AsyncFor,
    ast.AsyncWith,
    ast.Await,
    ast.Yield,
    ast.YieldFrom,
    ast.ClassDef,
)
_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "delattr",
        "dir",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)
_SAFE_BUILTINS: Mapping[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "Exception": Exception,
    "float": float,
    "int": int,
    "isinstance": isinstance,
    "KeyError": KeyError,
    "len": len,
    "list": list,
    "max": max,
    "min": min,
    "range": range,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "TypeError": TypeError,
    "ValueError": ValueError,
    "zip": zip,
}


class CodeExecutionKind(StrEnum):
    """Explicit separation between portable sandboxed code mode and provider-hosted paths."""

    PORTABLE_SANDBOX = "portable_sandbox"
    NATIVE_PROGRAMMATIC = "native_programmatic"
    HOSTED_INTERPRETER = "hosted_interpreter"


class ToolRiskClass(StrEnum):
    """Risk classification for tools projected into portable code mode."""

    READ_ONLY = "read_only"
    MUTATING = "mutating"


class CodeModeError(RuntimeError):
    """Typed base error for portable code mode enforcement failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CodeModeBoundaryError(CodeModeError):
    """Raised when native programmatic or hosted interpreter traffic is conflated with portable code mode."""

    def __init__(self, kind: CodeExecutionKind) -> None:
        super().__init__(
            "execution_kind_boundary_violation",
            f"PortableCodeModeExecutor handles portable_sandbox only; keep {kind!r} separate",
        )
        self.kind = kind


class ToolFreeRoleViolationError(CodeModeError):
    """Raised when code mode is invoked for a tool-free role."""

    def __init__(self, role: str) -> None:
        super().__init__(
            "tool_free_role_violation",
            f"Role {role!r} is tool-free and must not expose or execute Code Mode",
        )
        self.role = role


class CodeModeGrantDeniedError(CodeModeError):
    """Raised when a nested tool call is refused by the live grant check."""

    def __init__(self, role: str, tool_name: str, reason: str) -> None:
        super().__init__(
            "nested_tool_grant_denied",
            f"Grant denied for role={role!r}, tool={tool_name!r}: {reason}",
        )
        self.role = role
        self.tool_name = tool_name
        self.reason = reason


class CodeModeApprovalDeniedError(CodeModeError):
    """Raised when a nested tool call is refused by the approval hook."""

    def __init__(self, role: str, tool_name: str, reason: str) -> None:
        super().__init__(
            "nested_tool_approval_denied",
            f"Approval denied for role={role!r}, tool={tool_name!r}: {reason}",
        )
        self.role = role
        self.tool_name = tool_name
        self.reason = reason


class CodeModeCancelledError(CodeModeError):
    """Raised when execution is cancelled before or during nested calls."""

    def __init__(self, reason: str = "cancelled") -> None:
        super().__init__("code_mode_cancelled", f"Code Mode execution cancelled: {reason}")
        self.reason = reason


class CodeModeTimeoutError(CodeModeError):
    """Raised when script or nested tool execution exceeds its wall-clock budget."""

    def __init__(self, limit_seconds: float) -> None:
        super().__init__(
            "code_mode_wall_clock_timeout",
            f"Code Mode exceeded wall-clock timeout of {limit_seconds:.3f}s",
        )
        self.limit_seconds = limit_seconds


class CodeModeBudgetExceededError(CodeModeError):
    """Raised when nested call count, script size, or output byte budget is exceeded."""


class CodeModeSandboxError(CodeModeError):
    """Raised when a script violates sandbox AST rules or fails during execution."""


@dataclass(frozen=True, slots=True)
class CodeModeBudgets:
    """Explicit execution budgets enforced on every portable code mode run."""

    max_wall_clock_seconds: float = 30.0
    max_nested_calls: int = 20
    max_output_bytes: int = 16_384
    max_script_bytes: int = 16_384

    def __post_init__(self) -> None:
        if self.max_wall_clock_seconds <= 0:
            raise CodeModeError("invalid_budget", "max_wall_clock_seconds must be positive")
        if self.max_nested_calls <= 0:
            raise CodeModeError("invalid_budget", "max_nested_calls must be positive")
        if self.max_output_bytes <= 0:
            raise CodeModeError("invalid_budget", "max_output_bytes must be positive")
        if self.max_script_bytes <= 0:
            raise CodeModeError("invalid_budget", "max_script_bytes must be positive")


@dataclass(frozen=True, slots=True)
class ProjectedToolSpec:
    """One host tool eligible for projection into portable code mode."""

    name: str
    risk_class: ToolRiskClass
    handler: Callable[[Mapping[str, Any]], Any]
    requires_approval: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.isidentifier():
            raise CodeModeError(
                "invalid_tool_name", f"Projected tool name must be a valid identifier: {self.name!r}"
            )
        if self.name.startswith("_"):
            raise CodeModeError(
                "invalid_tool_name", f"Projected tool name cannot start with underscore: {self.name!r}"
            )


@dataclass(frozen=True, slots=True)
class RoleToolPolicy:
    """Per-role authorization projection governing Code Mode tool exposure."""

    role: str
    authorized_tools: frozenset[str]
    tool_free: bool = False
    allow_mutating_tools: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or not self.role.strip():
            raise CodeModeError("invalid_role_policy", "role must be a non-empty string")
        if self.tool_free and self.authorized_tools:
            raise CodeModeError(
                "invalid_role_policy",
                f"Role {self.role!r} is declared tool_free=True but lists authorized_tools",
            )


@dataclass(frozen=True, slots=True)
class GrantDecision:
    """Result of evaluating a runtime grant check for one nested tool call."""

    allowed: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """Result of evaluating an approval hook for one nested tool call."""

    approved: bool
    reason: str = ""


class CancellationToken:
    """Thread-safe cooperative cancellation token checked on every boundary."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason: str = ""

    def cancel(self, reason: str = "user_cancelled") -> None:
        self._reason = reason
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason

    def check(self) -> None:
        if self._event.is_set():
            raise CodeModeCancelledError(self._reason or "cancelled")


@dataclass(frozen=True, slots=True)
class NestedCallReceipt:
    """Audit receipt for one nested tool invocation inside a portable code mode script."""

    call_index: int
    tool_name: str
    risk_class: ToolRiskClass
    granted: bool
    approved: bool
    output_bytes: int
    elapsed_seconds: float
    outcome: str


@dataclass(frozen=True, slots=True)
class CodeModeResult:
    """Bounded output and audit summary from a portable code mode execution."""

    role: str
    execution_kind: CodeExecutionKind
    projected_tool_names: tuple[str, ...]
    emitted_values: tuple[Any, ...]
    stdout: str
    output_bytes_used: int
    nested_call_count: int
    receipts: tuple[NestedCallReceipt, ...]
    elapsed_seconds: float


class _ProjectedToolsNamespace:
    """Read-only attribute container exposing ONLY role-authorized tool callables."""

    def __init__(self, callables: Mapping[str, Callable[..., Any]]) -> None:
        self._callables = dict(callables)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("_"):
            raise AttributeError(name)
        fn = self._callables.get(name)
        if fn is None:
            raise CodeModeGrantDeniedError(
                role="<projected>",
                tool_name=name,
                reason=f"Tool {name!r} is not projected for this role",
            )
        return fn

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._callables.keys()))


def _measure_bytes(value: Any) -> int:
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    try:
        return len(json.dumps(value, ensure_ascii=True, default=str).encode("utf-8"))
    except TypeError:
        return len(str(value).encode("utf-8"))


def _validate_script_ast(script: str) -> ast.Module:
    try:
        tree = ast.parse(script, filename="<code_mode>", mode="exec")
    except SyntaxError as exc:
        raise CodeModeSandboxError("script_syntax_error", f"Syntax error in script: {exc}") from exc

    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_AST_NODES):
            raise CodeModeSandboxError(
                "sandbox_ast_forbidden",
                f"Forbidden construct in portable code mode: {type(node).__name__}",
            )
        if isinstance(node, ast.Name) and (node.id in _FORBIDDEN_NAMES or node.id.startswith("__")):
            raise CodeModeSandboxError(
                "sandbox_name_forbidden",
                f"Forbidden identifier in portable code mode: {node.id!r}",
            )
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise CodeModeSandboxError(
                "sandbox_attribute_forbidden",
                f"Private/dunder attribute access is forbidden: {node.attr!r}",
            )
    return tree


class PortableCodeModeExecutor:
    """Portable bounded execution wrapper enforcing role projection and per-call guards."""

    def __init__(
        self,
        *,
        budgets: CodeModeBudgets | None = None,
        grant_checker: Callable[[str, str, Mapping[str, Any]], GrantDecision] | None = None,
        approval_hook: Callable[[str, str, Mapping[str, Any], ToolRiskClass], ApprovalDecision] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budgets = budgets or CodeModeBudgets()
        self._grant_checker = grant_checker
        self._approval_hook = approval_hook
        self._clock = clock

    @property
    def budgets(self) -> CodeModeBudgets:
        return self._budgets

    def project_tools(
        self,
        role_policy: RoleToolPolicy,
        available_tools: Sequence[ProjectedToolSpec],
    ) -> tuple[ProjectedToolSpec, ...]:
        """Project ONLY role-authorized tools; tool-free roles always get an empty projection."""
        if role_policy.tool_free or not role_policy.authorized_tools:
            return ()
        projected: list[ProjectedToolSpec] = []
        seen: set[str] = set()
        for spec in available_tools:
            if spec.name in seen:
                raise CodeModeError("duplicate_tool_spec", f"Duplicate tool spec {spec.name!r}")
            seen.add(spec.name)
            if spec.name not in role_policy.authorized_tools:
                continue
            if spec.risk_class == ToolRiskClass.MUTATING and not role_policy.allow_mutating_tools:
                continue
            projected.append(spec)
        return tuple(projected)

    def is_exposed_for_role(
        self,
        role_policy: RoleToolPolicy,
        available_tools: Sequence[ProjectedToolSpec],
    ) -> bool:
        """Return whether portable Code Mode should be advertised to ``role_policy``."""
        if role_policy.tool_free:
            return False
        return len(self.project_tools(role_policy, available_tools)) > 0

    def execute(
        self,
        *,
        role_policy: RoleToolPolicy,
        available_tools: Sequence[ProjectedToolSpec],
        script: str,
        execution_kind: CodeExecutionKind = CodeExecutionKind.PORTABLE_SANDBOX,
        cancellation: CancellationToken | None = None,
    ) -> CodeModeResult:
        """Execute a bounded script with ONLY role-authorized tools projected."""
        if execution_kind != CodeExecutionKind.PORTABLE_SANDBOX:
            raise CodeModeBoundaryError(execution_kind)
        if role_policy.tool_free:
            raise ToolFreeRoleViolationError(role_policy.role)
        projected = self.project_tools(role_policy, available_tools)
        if not projected:
            raise ToolFreeRoleViolationError(role_policy.role)

        if len(script.encode("utf-8")) > self._budgets.max_script_bytes:
            raise CodeModeBudgetExceededError(
                "script_bytes_exceeded",
                f"Script exceeds max_script_bytes={self._budgets.max_script_bytes}",
            )

        token = cancellation or CancellationToken()
        token.check()
        tree = _validate_script_ast(script)
        compiled = compile(tree, "<code_mode>", "exec")

        started_at = self._clock()
        deadline = started_at + self._budgets.max_wall_clock_seconds
        receipts: list[NestedCallReceipt] = []
        emitted: list[Any] = []
        stdout_chunks: list[str] = []
        nested_calls = 0
        output_bytes_used = 0

        def _check_deadline() -> None:
            token.check()
            if self._clock() > deadline:
                raise CodeModeTimeoutError(self._budgets.max_wall_clock_seconds)

        def _consume_output_bytes(amount: int) -> None:
            nonlocal output_bytes_used
            if output_bytes_used + amount > self._budgets.max_output_bytes:
                raise CodeModeBudgetExceededError(
                    "output_bytes_exceeded",
                    f"Output byte budget exceeded ({output_bytes_used + amount} > "
                    f"{self._budgets.max_output_bytes})",
                )
            output_bytes_used += amount

        def _make_wrapper(spec: ProjectedToolSpec) -> Callable[..., Any]:
            def _wrapped(**kwargs: Any) -> Any:
                nonlocal nested_calls
                _check_deadline()
                nested_calls += 1
                if nested_calls > self._budgets.max_nested_calls:
                    raise CodeModeBudgetExceededError(
                        "call_count_exceeded",
                        f"Nested call count exceeded max_nested_calls={self._budgets.max_nested_calls}",
                    )
                call_index = nested_calls
                call_start = self._clock()

                if self._grant_checker is not None:
                    grant = self._grant_checker(role_policy.role, spec.name, kwargs)
                    if not grant.allowed:
                        receipts.append(
                            NestedCallReceipt(
                                call_index=call_index,
                                tool_name=spec.name,
                                risk_class=spec.risk_class,
                                granted=False,
                                approved=False,
                                output_bytes=0,
                                elapsed_seconds=max(0.0, self._clock() - call_start),
                                outcome="grant_denied",
                            )
                        )
                        raise CodeModeGrantDeniedError(
                            role_policy.role, spec.name, grant.reason or "not_granted"
                        )

                needs_approval = spec.requires_approval or spec.risk_class == ToolRiskClass.MUTATING
                if self._approval_hook is not None:
                    decision = self._approval_hook(
                        role_policy.role, spec.name, kwargs, spec.risk_class
                    )
                    if not decision.approved:
                        receipts.append(
                            NestedCallReceipt(
                                call_index=call_index,
                                tool_name=spec.name,
                                risk_class=spec.risk_class,
                                granted=True,
                                approved=False,
                                output_bytes=0,
                                elapsed_seconds=max(0.0, self._clock() - call_start),
                                outcome="approval_denied",
                            )
                        )
                        raise CodeModeApprovalDeniedError(
                            role_policy.role, spec.name, decision.reason or "not_approved"
                        )
                elif needs_approval:
                    receipts.append(
                        NestedCallReceipt(
                            call_index=call_index,
                            tool_name=spec.name,
                            risk_class=spec.risk_class,
                            granted=True,
                            approved=False,
                            output_bytes=0,
                            elapsed_seconds=max(0.0, self._clock() - call_start),
                            outcome="approval_hook_missing",
                        )
                    )
                    raise CodeModeApprovalDeniedError(
                        role_policy.role,
                        spec.name,
                        "tool requires explicit approval hook",
                    )

                result = spec.handler(kwargs)
                _check_deadline()
                result_bytes = _measure_bytes(result)
                _consume_output_bytes(result_bytes)
                receipts.append(
                    NestedCallReceipt(
                        call_index=call_index,
                        tool_name=spec.name,
                        risk_class=spec.risk_class,
                        granted=True,
                        approved=True,
                        output_bytes=result_bytes,
                        elapsed_seconds=max(0.0, self._clock() - call_start),
                        outcome="ok",
                    )
                )
                return result

            return _wrapped

        def _emit(value: Any) -> None:
            _check_deadline()
            _consume_output_bytes(_measure_bytes(value))
            emitted.append(value)

        def _sandbox_print(*args: Any, sep: str = " ", end: str = "\n") -> None:
            _check_deadline()
            text = sep.join(str(a) for a in args) + end
            _consume_output_bytes(len(text.encode("utf-8")))
            stdout_chunks.append(text)

        namespace = _ProjectedToolsNamespace({spec.name: _make_wrapper(spec) for spec in projected})
        sandbox_globals: dict[str, Any] = {
            "__builtins__": dict(_SAFE_BUILTINS) | {"print": _sandbox_print},
            "tools": namespace,
            "emit": _emit,
            "check_budget": _check_deadline,
        }

        try:
            exec(compiled, sandbox_globals, {})
        except CodeModeError:
            raise
        except Exception as exc:
            raise CodeModeSandboxError(
                "script_runtime_error",
                f"Portable code mode script raised {type(exc).__name__}: {exc}",
            ) from exc

        _check_deadline()
        elapsed = max(0.0, self._clock() - started_at)
        return CodeModeResult(
            role=role_policy.role,
            execution_kind=CodeExecutionKind.PORTABLE_SANDBOX,
            projected_tool_names=tuple(spec.name for spec in projected),
            emitted_values=tuple(emitted),
            stdout="".join(stdout_chunks),
            output_bytes_used=output_bytes_used,
            nested_call_count=nested_calls,
            receipts=tuple(receipts),
            elapsed_seconds=elapsed,
        )
