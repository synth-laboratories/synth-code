"""Pure service contracts, semver matching, and pre-activation graph resolution (SUB-590)."""

from __future__ import annotations

import heapq
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

__all__ = (
    "DisposableResource",
    "DisposalRecord",
    "EffectOutcome",
    "EffectReceipt",
    "FaultKind",
    "FaultRecord",
    "OptionalResolution",
    "RecoveryErrorCode",
    "ResolutionIssue",
    "ResolutionIssueCode",
    "ResolutionPlan",
    "ResourceKind",
    "RestoreReceipt",
    "RuntimeConfigurationSnapshot",
    "SemVer",
    "SemVerRange",
    "ServiceActivationContext",
    "ServiceBinding",
    "ServiceContractError",
    "ServiceFaultError",
    "ServiceHooks",
    "ServiceLifecycleError",
    "ServiceLifecycleState",
    "ServicePluginSpec",
    "ServiceProvision",
    "ServiceRecoveryError",
    "ServiceRequirement",
    "ServiceResolutionError",
    "ServiceScope",
    "SubscriptionRecord",
    "UnloadReceipt",
    "resolve_service_graph",
)

_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9._-]{0,127}$")
_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_COMPARATOR_RE = re.compile(r"^(>=|<=|!=|>|<|=|\^|~)?(\S+)$")


class ServiceScope(StrEnum):
    GLOBAL = "global"
    USER = "user"
    PROJECT = "project"
    SESSION = "session"


_SCOPE_PRECEDENCE: dict[ServiceScope, tuple[ServiceScope, ...]] = {
    ServiceScope.GLOBAL: (ServiceScope.GLOBAL,),
    ServiceScope.USER: (ServiceScope.USER, ServiceScope.GLOBAL),
    ServiceScope.PROJECT: (ServiceScope.PROJECT, ServiceScope.USER, ServiceScope.GLOBAL),
    ServiceScope.SESSION: (
        ServiceScope.SESSION,
        ServiceScope.PROJECT,
        ServiceScope.USER,
        ServiceScope.GLOBAL,
    ),
}


class ServiceLifecycleState(StrEnum):
    REGISTERED = "registered"
    STARTING = "starting"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CRASHED = "crashed"
    IN_DOUBT = "in_doubt"
    UNLOADED = "unloaded"


class ResolutionIssueCode(StrEnum):
    MISSING_PROVIDER = "missing_provider"
    AMBIGUOUS_BINDING = "ambiguous_binding"
    INCOMPATIBLE_VERSION = "incompatible_version"
    SCOPE_MISMATCH = "scope_mismatch"
    DEPENDENCY_CYCLE = "dependency_cycle"
    DUPLICATE_PLUGIN = "duplicate_plugin"
    DUPLICATE_PROVISION = "duplicate_provision"


class ResourceKind(StrEnum):
    HOOK = "hook"
    VIEW = "view"
    SUBSCRIPTION = "subscription"
    HANDLE = "handle"


class EffectOutcome(StrEnum):
    IN_FLIGHT = "in_flight"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    IN_DOUBT = "in_doubt"
    UNRESOLVED = "unresolved"


class FaultKind(StrEnum):
    STARTUP_FAILED = "startup_failed"
    STARTUP_TIMEOUT = "startup_timeout"
    PROCESS_CRASH = "process_crash"
    INTERRUPTED_UPGRADE = "interrupted_upgrade"


class RecoveryErrorCode(StrEnum):
    UNRESOLVED_IN_FLIGHT_EFFECT = "unresolved_in_flight_effect"
    NO_LAST_VALID_CONFIG = "no_last_valid_config"
    UNKNOWN_RECEIPT = "unknown_receipt"
    UNKNOWN_PLUGIN = "unknown_plugin"


class ServiceContractError(ValueError):
    """Invalid service declaration, identifier, or semver specification."""


class ServiceResolutionError(RuntimeError):
    """Typed resolution failure raised before any partial activation."""

    def __init__(self, issues: tuple[ResolutionIssue, ...]) -> None:
        self.issues = issues
        summary = "; ".join(
            f"{item.code.value}({item.consumer_id}:{item.interface_name})" for item in issues
        )
        super().__init__(f"service_resolution_failed: {summary}")


class ServiceLifecycleError(RuntimeError):
    """Invalid lifecycle operation on a registered service plugin."""


class ServiceFaultError(RuntimeError):
    """Typed runtime fault during startup, timeout, crash, or upgrade."""

    def __init__(self, fault: FaultRecord) -> None:
        self.fault = fault
        super().__init__(
            f"service_fault({fault.kind.value}) plugin={fault.plugin_id} "
            f"in_doubt={fault.in_doubt} receipt={fault.receipt_id}: {fault.detail}"
        )


class ServiceRecoveryError(RuntimeError):
    """Recovery or retry refused because an in-flight effect remains unresolved."""

    def __init__(self, code: RecoveryErrorCode, detail: str, *, receipt_id: str | None = None) -> None:
        self.code = code
        self.detail = detail
        self.receipt_id = receipt_id
        super().__init__(f"{code.value}: {detail}")


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER_RE.fullmatch(value) is None:
        raise ServiceContractError(f"invalid {field_name}: {value!r}")
    return value


@dataclass(frozen=True, slots=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int

    def __post_init__(self) -> None:
        for name, part in (("major", self.major), ("minor", self.minor), ("patch", self.patch)):
            if type(part) is not int or part < 0:
                raise ServiceContractError(f"invalid semver {name}: {part!r}")

    @classmethod
    def parse(cls, raw: str) -> SemVer:
        if not isinstance(raw, str):
            raise ServiceContractError(f"semver must be str, got {type(raw).__name__}")
        match = _SEMVER_RE.fullmatch(raw.strip())
        if match is None:
            raise ServiceContractError(f"invalid semver string: {raw!r}")
        return cls(int(match.group(1)), int(match.group(2)), int(match.group(3)))

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True, slots=True)
class _Comparator:
    op: str
    target: SemVer

    def matches(self, version: SemVer) -> bool:
        if self.op == "=":
            return version == self.target
        if self.op == "!=":
            return version != self.target
        if self.op == ">=":
            return version >= self.target
        if self.op == "<=":
            return version <= self.target
        if self.op == ">":
            return version > self.target
        if self.op == "<":
            return version < self.target
        if self.op == "^":
            if version < self.target:
                return False
            if self.target.major > 0:
                upper = SemVer(self.target.major + 1, 0, 0)
            elif self.target.minor > 0:
                upper = SemVer(0, self.target.minor + 1, 0)
            else:
                upper = SemVer(0, 0, self.target.patch + 1)
            return version < upper
        if self.op == "~":
            return self.target <= version < SemVer(self.target.major, self.target.minor + 1, 0)
        raise ServiceContractError(f"unsupported comparator operator: {self.op!r}")


@dataclass(frozen=True, slots=True)
class SemVerRange:
    raw: str
    _comparators: tuple[_Comparator, ...]

    @classmethod
    def parse(cls, raw: str) -> SemVerRange:
        if not isinstance(raw, str) or not raw.strip():
            raise ServiceContractError(f"invalid empty semver range: {raw!r}")
        normalized = raw.strip()
        if normalized == "*":
            return cls(raw="*", _comparators=())
        tokens = [tok for tok in re.split(r"[\s,]+", normalized) if tok]
        if not tokens:
            raise ServiceContractError(f"invalid semver range: {raw!r}")
        comparators: list[_Comparator] = []
        for token in tokens:
            match = _COMPARATOR_RE.fullmatch(token)
            if match is None:
                raise ServiceContractError(f"invalid semver comparator: {token!r}")
            comparators.append(_Comparator(match.group(1) or "=", SemVer.parse(match.group(2))))
        return cls(raw=normalized, _comparators=tuple(comparators))

    def matches(self, version: SemVer) -> bool:
        return all(comp.matches(version) for comp in self._comparators)


@dataclass(frozen=True, slots=True)
class ServiceProvision:
    interface_name: str
    version: SemVer
    scope: ServiceScope

    def __post_init__(self) -> None:
        _validate_identifier(self.interface_name, "interface_name")
        if not isinstance(self.version, SemVer):
            raise ServiceContractError("version must be a SemVer instance")
        if not isinstance(self.scope, ServiceScope):
            raise ServiceContractError("scope must be a ServiceScope enum")

    @classmethod
    def create(cls, interface_name: str, version: str | SemVer, scope: ServiceScope) -> ServiceProvision:
        return cls(
            interface_name=interface_name,
            version=version if isinstance(version, SemVer) else SemVer.parse(version),
            scope=scope,
        )


@dataclass(frozen=True, slots=True)
class ServiceRequirement:
    interface_name: str
    version_range: SemVerRange
    scope: ServiceScope
    required: bool = True
    preferred_provider: str | None = None
    allow_broader_scope: bool = False

    def __post_init__(self) -> None:
        _validate_identifier(self.interface_name, "interface_name")
        if not isinstance(self.version_range, SemVerRange):
            raise ServiceContractError("version_range must be a SemVerRange instance")
        if not isinstance(self.scope, ServiceScope):
            raise ServiceContractError("scope must be a ServiceScope enum")
        if type(self.required) is not bool:
            raise ServiceContractError("required must be bool")
        if self.preferred_provider is not None:
            _validate_identifier(self.preferred_provider, "preferred_provider")

    @classmethod
    def create(
        cls,
        interface_name: str,
        version_range: str | SemVerRange,
        scope: ServiceScope,
        *,
        required: bool = True,
        preferred_provider: str | None = None,
        allow_broader_scope: bool = False,
    ) -> ServiceRequirement:
        parsed = version_range if isinstance(version_range, SemVerRange) else SemVerRange.parse(version_range)
        return cls(
            interface_name=interface_name,
            version_range=parsed,
            scope=scope,
            required=required,
            preferred_provider=preferred_provider,
            allow_broader_scope=allow_broader_scope,
        )


@dataclass(frozen=True, slots=True)
class ServicePluginSpec:
    plugin_id: str
    revision: str
    provides: tuple[ServiceProvision, ...] = ()
    requires: tuple[ServiceRequirement, ...] = ()
    startup_timeout_s: float = 5.0

    def __post_init__(self) -> None:
        _validate_identifier(self.plugin_id, "plugin_id")
        if not isinstance(self.revision, str) or not self.revision.strip():
            raise ServiceContractError("revision must be a non-empty string")
        if not isinstance(self.startup_timeout_s, (int, float)) or self.startup_timeout_s <= 0:
            raise ServiceContractError("startup_timeout_s must be positive")
        seen: set[tuple[str, ServiceScope]] = set()
        for provision in self.provides:
            key = (provision.interface_name, provision.scope)
            if key in seen:
                raise ServiceContractError(
                    f"duplicate provision {provision.interface_name}@{provision.scope.value} in {self.plugin_id}"
                )
            seen.add(key)


@dataclass(frozen=True, slots=True)
class ServiceBinding:
    consumer_id: str
    provider_id: str
    interface_name: str
    required: bool
    requested_scope: ServiceScope
    resolved_scope: ServiceScope
    resolved_version: SemVer


@dataclass(frozen=True, slots=True)
class OptionalResolution:
    consumer_id: str
    interface_name: str
    scope: ServiceScope
    reason: str


@dataclass(frozen=True, slots=True)
class ResolutionIssue:
    code: ResolutionIssueCode
    consumer_id: str
    interface_name: str
    scope: ServiceScope | None
    detail: str
    candidates: tuple[str, ...] = ()
    cycle_path: tuple[str, ...] = ()
    expected_range: str | None = None
    available_versions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolutionPlan:
    activation_order: tuple[str, ...]
    bindings: tuple[ServiceBinding, ...]
    unresolved_optional: tuple[OptionalResolution, ...]
    issues: tuple[ResolutionIssue, ...]

    @property
    def ok(self) -> bool:
        return len(self.issues) == 0


@dataclass(frozen=True, slots=True)
class DisposableResource:
    resource_id: str
    plugin_id: str
    kind: ResourceKind
    dispose: Callable[[], None]
    provider_id: str | None = None
    interface_name: str | None = None


@dataclass(frozen=True, slots=True)
class DisposalRecord:
    resource_id: str
    plugin_id: str
    kind: ResourceKind
    provider_id: str | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SubscriptionRecord:
    subscription_id: str
    consumer_id: str
    provider_id: str
    interface_name: str
    generation: int
    active: bool


@dataclass(frozen=True, slots=True)
class EffectReceipt:
    receipt_id: str
    plugin_id: str
    operation: str
    revision: str
    attempt: int
    outcome: EffectOutcome
    detail: str = ""
    reconciled_from_receipt_id: str | None = None


@dataclass(frozen=True, slots=True)
class FaultRecord:
    kind: FaultKind
    plugin_id: str
    revision: str
    detail: str
    in_doubt: bool
    receipt_id: str | None = None
    retained_revision: str | None = None


@dataclass(frozen=True, slots=True)
class UnloadReceipt:
    target_plugin_id: str
    disposed_plugins_order: tuple[str, ...]
    disposed_resources: tuple[DisposalRecord, ...]
    suspended_plugins: tuple[str, ...]
    in_doubt_effects: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RestoreReceipt:
    target_plugin_id: str
    restored_plugins_order: tuple[str, ...]
    active_subscriptions: tuple[SubscriptionRecord, ...]


@dataclass(frozen=True, slots=True)
class RuntimeConfigurationSnapshot:
    snapshot_id: str
    specs: Mapping[str, ServicePluginSpec]
    plan: ResolutionPlan
    active_plugins: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ServiceHooks:
    on_start: Callable[[ServiceActivationContext], object] | None = None
    on_stop: Callable[[str], None] | None = None
    on_dependency_removed: Callable[[str, str, str], None] | None = None
    on_dependency_restored: Callable[[ServiceActivationContext, str, str], None] | None = None


@dataclass(slots=True)
class ServiceActivationContext:
    plugin_id: str
    revision: str
    bindings: Mapping[str, ServiceBinding]
    resolved_services: Mapping[str, object]
    _register_resource: Callable[[str, ResourceKind, Callable[[], None], str | None, str | None], None]
    _register_subscription: Callable[[str, str, Callable[[], None]], SubscriptionRecord]

    def attach_hook(self, hook_id: str, dispose: Callable[[], None], *, provider_id: str | None = None) -> None:
        self._register_resource(hook_id, ResourceKind.HOOK, dispose, provider_id, None)

    def attach_view(self, view_id: str, dispose: Callable[[], None], *, provider_id: str | None = None) -> None:
        self._register_resource(view_id, ResourceKind.VIEW, dispose, provider_id, None)

    def attach_handle(self, handle_id: str, dispose: Callable[[], None], *, provider_id: str | None = None) -> None:
        self._register_resource(handle_id, ResourceKind.HANDLE, dispose, provider_id, None)

    def subscribe(self, provider_id: str, interface_name: str, dispose: Callable[[], None]) -> SubscriptionRecord:
        return self._register_subscription(provider_id, interface_name, dispose)


def _find_cycle_paths(nodes: Sequence[str], edges: Mapping[str, set[str]]) -> list[tuple[str, ...]]:
    state: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(edges.get(node, ())):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 0:
                dfs(nxt)
            elif nxt_state == 1:
                idx = stack.index(nxt)
                cycle = tuple(stack[idx:] + [nxt])
                core = cycle[:-1]
                pos = core.index(min(core))
                canonical = core[pos:] + core[:pos]
                if canonical not in seen:
                    seen.add(canonical)
                    cycles.append(cycle)
        stack.pop()
        state[node] = 2

    for node in sorted(nodes):
        if state.get(node, 0) == 0:
            dfs(node)
    return cycles


def resolve_service_graph(specs: Mapping[str, ServicePluginSpec]) -> ResolutionPlan:
    """Resolve all service bindings and topological order without executing any plugin code."""
    by_interface: dict[str, list[tuple[str, ServiceProvision]]] = {}
    for plugin_id in sorted(specs):
        for provision in specs[plugin_id].provides:
            by_interface.setdefault(provision.interface_name, []).append((plugin_id, provision))

    issues: list[ResolutionIssue] = []
    bindings: list[ServiceBinding] = []
    unresolved_optional: list[OptionalResolution] = []
    dependents: dict[str, set[str]] = {pid: set() for pid in specs}
    in_degree: dict[str, int] = {pid: 0 for pid in specs}

    for consumer_id in sorted(specs):
        for req in specs[consumer_id].requires:
            raw = [(pid, p) for pid, p in by_interface.get(req.interface_name, ()) if pid != consumer_id]
            if not raw:
                if req.required:
                    issues.append(
                        ResolutionIssue(
                            ResolutionIssueCode.MISSING_PROVIDER,
                            consumer_id,
                            req.interface_name,
                            req.scope,
                            f"no provider registered for {req.interface_name!r}",
                            expected_range=req.version_range.raw,
                        )
                    )
                else:
                    unresolved_optional.append(
                        OptionalResolution(consumer_id, req.interface_name, req.scope, "missing_provider")
                    )
                continue

            allowed_scopes = _SCOPE_PRECEDENCE[req.scope] if req.allow_broader_scope else (req.scope,)
            scope_matched = [(pid, p) for pid, p in raw if p.scope in allowed_scopes]
            if not scope_matched:
                if req.required:
                    issues.append(
                        ResolutionIssue(
                            ResolutionIssueCode.SCOPE_MISMATCH,
                            consumer_id,
                            req.interface_name,
                            req.scope,
                            f"providers exist for {req.interface_name!r} but none match scope {req.scope.value!r}",
                            candidates=tuple(pid for pid, _ in raw),
                            expected_range=req.version_range.raw,
                        )
                    )
                else:
                    unresolved_optional.append(
                        OptionalResolution(consumer_id, req.interface_name, req.scope, "scope_mismatch")
                    )
                continue

            matched = [(pid, p) for pid, p in scope_matched if req.version_range.matches(p.version)]
            if not matched:
                avail = tuple(f"{pid}@{p.version}" for pid, p in scope_matched)
                if req.required:
                    issues.append(
                        ResolutionIssue(
                            ResolutionIssueCode.INCOMPATIBLE_VERSION,
                            consumer_id,
                            req.interface_name,
                            req.scope,
                            f"no provider satisfies {req.interface_name!r} {req.version_range.raw} in scope {req.scope.value}",
                            candidates=tuple(pid for pid, _ in scope_matched),
                            expected_range=req.version_range.raw,
                            available_versions=avail,
                        )
                    )
                else:
                    unresolved_optional.append(
                        OptionalResolution(consumer_id, req.interface_name, req.scope, "incompatible_version")
                    )
                continue

            if req.allow_broader_scope:
                for scope_level in allowed_scopes:
                    at_level = [(pid, p) for pid, p in matched if p.scope is scope_level]
                    if at_level:
                        matched = at_level
                        break

            if req.preferred_provider is not None:
                preferred = [(pid, p) for pid, p in matched if pid == req.preferred_provider]
                if not preferred and not req.required:
                    unresolved_optional.append(
                        OptionalResolution(consumer_id, req.interface_name, req.scope, "missing_provider")
                    )
                    continue
                if not preferred:
                    issues.append(
                        ResolutionIssue(
                            ResolutionIssueCode.MISSING_PROVIDER,
                            consumer_id,
                            req.interface_name,
                            req.scope,
                            f"preferred provider {req.preferred_provider!r} does not satisfy {req.interface_name!r}",
                            candidates=tuple(pid for pid, _ in matched),
                            expected_range=req.version_range.raw,
                        )
                    )
                    continue
                matched = preferred

            if len(matched) > 1:
                issues.append(
                    ResolutionIssue(
                        ResolutionIssueCode.AMBIGUOUS_BINDING,
                        consumer_id,
                        req.interface_name,
                        req.scope,
                        f"multiple compatible providers for {req.interface_name!r}: {', '.join(pid for pid, _ in matched)}",
                        candidates=tuple(pid for pid, _ in matched),
                        expected_range=req.version_range.raw,
                    )
                )
                continue

            provider_id, provision = matched[0]
            bindings.append(
                ServiceBinding(
                    consumer_id=consumer_id,
                    provider_id=provider_id,
                    interface_name=req.interface_name,
                    required=req.required,
                    requested_scope=req.scope,
                    resolved_scope=provision.scope,
                    resolved_version=provision.version,
                )
            )
            if consumer_id not in dependents[provider_id]:
                dependents[provider_id].add(consumer_id)
                in_degree[consumer_id] += 1

    heap = [pid for pid, deg in in_degree.items() if deg == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        node = heapq.heappop(heap)
        order.append(node)
        for dep in sorted(dependents[node]):
            in_degree[dep] -= 1
            if in_degree[dep] == 0:
                heapq.heappush(heap, dep)

    if len(order) < len(specs):
        remaining = [pid for pid in specs if pid not in set(order)]
        sub_edges = {pid: dependents[pid] & set(remaining) for pid in remaining}
        for cycle in _find_cycle_paths(remaining, sub_edges):
            issues.append(
                ResolutionIssue(
                    ResolutionIssueCode.DEPENDENCY_CYCLE,
                    cycle[0],
                    "*",
                    None,
                    f"dependency cycle detected: {' -> '.join(cycle)}",
                    cycle_path=cycle,
                )
            )

    return ResolutionPlan(
        activation_order=tuple(order) if not issues else (),
        bindings=tuple(bindings),
        unresolved_optional=tuple(unresolved_optional),
        issues=tuple(issues),
    )
