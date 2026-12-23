"""Which installed packages can run together, decided from their manifests alone.

The client's service registry and the runtime's plugin host both decide through here, so a
package the client shows as blocked is one the runtime refuses to serve. Nothing here runs
plugin code or remembers a decision: the package store is the only record.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from ..plugin_sdk.approvals import approves
from ..plugin_sdk.bundle import DEFAULT_HOST_DEPS
from ..plugin_sdk.bundle_models import InstalledPackageRecord
from ..plugin_sdk.contracts import (
    DependencySpec,
    PluginManifest,
    validate_version_range,
    version_satisfies,
)
from ..plugin_sdk.harness_interfaces import StepInterface
from ._service_contracts import (
    ResolutionIssue,
    ResolutionIssueCode,
    ResolutionPlan,
    SemVer,
    SemVerRange,
    ServiceContractError,
    ServicePluginSpec,
    ServiceProvision,
    ServiceRequirement,
    ServiceScope,
    resolve_service_graph,
)

__all__ = (
    "Admission",
    "BlockCode",
    "BlockedPackage",
    "InstalledPackage",
    "PackageAvailability",
    "admit",
    "availability_of",
    "package_interface",
    "service_spec",
)

_PACKAGE_PREFIX = "package."


class PackageAvailability(StrEnum):
    RUNNABLE = "runnable"
    OFF = "off"
    UNAPPROVED = "not approved"
    REVOKED = "revoked"
    INVALID = "invalid"


class BlockCode(StrEnum):
    """Why an enabled package cannot run. Each cause has its own code."""

    PROVIDER_NOT_INSTALLED = "provider_not_installed"
    PROVIDER_OFF = "provider_off"
    PROVIDER_UNAPPROVED = "provider_unapproved"
    PROVIDER_REVOKED = "provider_revoked"
    PROVIDER_INVALID = "provider_invalid"
    PROVIDER_BLOCKED = "provider_blocked"
    PROVIDER_INCOMPATIBLE = "provider_incompatible"
    PROVIDER_AMBIGUOUS = "provider_ambiguous"
    PROVIDER_SCOPE = "provider_scope"
    DEPENDENCY_CYCLE = "dependency_cycle"
    START_FAILED = "service_start_failed"


_ABSENCE: Mapping[PackageAvailability, BlockCode] = {
    PackageAvailability.OFF: BlockCode.PROVIDER_OFF,
    PackageAvailability.UNAPPROVED: BlockCode.PROVIDER_UNAPPROVED,
    PackageAvailability.REVOKED: BlockCode.PROVIDER_REVOKED,
    PackageAvailability.INVALID: BlockCode.PROVIDER_INVALID,
}

_ISSUES: Mapping[ResolutionIssueCode, BlockCode] = {
    ResolutionIssueCode.INCOMPATIBLE_VERSION: BlockCode.PROVIDER_INCOMPATIBLE,
    ResolutionIssueCode.AMBIGUOUS_BINDING: BlockCode.PROVIDER_AMBIGUOUS,
    ResolutionIssueCode.SCOPE_MISMATCH: BlockCode.PROVIDER_SCOPE,
    ResolutionIssueCode.DEPENDENCY_CYCLE: BlockCode.DEPENDENCY_CYCLE,
}


@dataclass(frozen=True, slots=True)
class InstalledPackage:
    """One installed package. ``spec`` is absent when its manifest cannot be read."""

    plugin_id: str
    availability: PackageAvailability
    spec: ServicePluginSpec | None

    def __post_init__(self) -> None:
        if self.availability is PackageAvailability.RUNNABLE and self.spec is None:
            raise ServiceContractError(f"runnable package {self.plugin_id!r} has no service spec")


@dataclass(frozen=True, slots=True)
class BlockedPackage:
    plugin_id: str
    code: BlockCode
    needs: str
    detail: str
    providers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Admission:
    """The packages that run, in start order, and the enabled ones that cannot."""

    plan: ResolutionPlan
    specs: Mapping[str, ServicePluginSpec]
    blocked: Mapping[str, BlockedPackage]


def package_interface(plugin_id: str) -> str:
    """The interface every package provides at its own version, so a dependency can name it."""
    return f"{_PACKAGE_PREFIX}{plugin_id}"


def availability_of(record: InstalledPackageRecord, *, enabled: bool) -> PackageAvailability:
    """What this person decided about it. An enabled package that nobody approved here does not run."""
    if record.trust_decision is None:
        return PackageAvailability.UNAPPROVED
    if not approves(record):
        return PackageAvailability.REVOKED
    return PackageAvailability.RUNNABLE if enabled else PackageAvailability.OFF


def service_spec(manifest: PluginManifest, *, revision: str) -> ServicePluginSpec:
    """What a manifest provides and requires. Raises ``ServiceContractError`` when it is unusable."""
    provides = [
        ServiceProvision.create(package_interface(manifest.id), manifest.version, ServiceScope.PROJECT)
    ]
    for service in manifest.services:
        if service.interface.startswith(_PACKAGE_PREFIX):
            raise ServiceContractError(f"interface {service.interface!r} uses the reserved package prefix")
        provides.append(
            ServiceProvision(service.interface, SemVer(service.version, 0, 0), _scope(service.scope))
        )
    requires = [
        ServiceRequirement.create(
            package_interface(dependency.package_id),
            _range(dependency.version_range),
            ServiceScope.PROJECT,
            required=not dependency.optional,
        )
        for dependency in manifest.dependencies
        if not _host_supplies(dependency)
    ]
    requires.extend(
        ServiceRequirement.create(
            need.interface,
            _range(need.version_range),
            _scope(need.scope),
            required=not need.optional,
            preferred_provider=need.provider,
            allow_broader_scope=True,
        )
        for need in manifest.requires
    )
    return ServicePluginSpec(manifest.id, revision, tuple(provides), tuple(requires))


def _host_supplies(dependency: DependencySpec) -> bool:
    version = DEFAULT_HOST_DEPS.get(dependency.package_id)
    return version is not None and version_satisfies(version, dependency.version_range)


def _range(sdk_range: str) -> SemVerRange:
    """The public SDK writes an exact version as ``==``; the resolver's grammar writes ``=``."""
    clauses = validate_version_range(sdk_range)
    return SemVerRange.parse(",".join(f"{'=' if op == '==' else op}{version}" for op, version in clauses))


def _scope(value: str) -> ServiceScope:
    try:
        return ServiceScope(value)
    except ValueError as error:
        raise ServiceContractError(f"unknown service scope {value!r}") from error


def admit(packages: Iterable[InstalledPackage]) -> Admission:
    """Resolve the whole graph before anything starts.

    A package that cannot be resolved is taken out and the rest is resolved again, so its
    dependents are blocked by name and unrelated packages still run. Every pass removes at
    least one package, so this ends.
    """
    installed = {package.plugin_id: package for package in packages}
    specs = {
        plugin_id: package.spec
        for plugin_id, package in installed.items()
        if package.availability is PackageAvailability.RUNNABLE and package.spec is not None
    }
    blocked: dict[str, BlockedPackage] = dict(_contested(specs))
    specs = {plugin_id: spec for plugin_id, spec in specs.items() if plugin_id not in blocked}
    while True:
        plan = resolve_service_graph(specs)
        if plan.ok:
            return Admission(plan, specs, blocked)
        for issue in plan.issues:
            for plugin_id in issue.cycle_path or (issue.consumer_id,):
                if plugin_id not in blocked:
                    blocked[plugin_id] = _blocked(plugin_id, issue, installed, blocked)
        specs = {plugin_id: spec for plugin_id, spec in specs.items() if plugin_id not in blocked}


def _contested(specs: Mapping[str, ServicePluginSpec]) -> Iterable[tuple[str, BlockedPackage]]:
    """The agent has one of each harness service, so two packages that replace it block each other."""
    for interface in StepInterface:
        providers = tuple(sorted(
            plugin_id for plugin_id, spec in specs.items()
            if any(provision.interface_name == interface for provision in spec.provides)
        ))
        if len(providers) > 1:
            for plugin_id in providers:
                yield plugin_id, BlockedPackage(
                    plugin_id, BlockCode.PROVIDER_AMBIGUOUS, interface.value,
                    f"{interface.label} · {', '.join(providers)}", providers,
                )


def _blocked(
    plugin_id: str,
    issue: ResolutionIssue,
    installed: Mapping[str, InstalledPackage],
    blocked: Mapping[str, BlockedPackage],
) -> BlockedPackage:
    needs = _need(issue)
    if issue.code is ResolutionIssueCode.DEPENDENCY_CYCLE:
        cycle = " → ".join(issue.cycle_path)
        return BlockedPackage(plugin_id, BlockCode.DEPENDENCY_CYCLE, needs, cycle, issue.cycle_path[:-1])
    if issue.code is not ResolutionIssueCode.MISSING_PROVIDER:
        found = issue.available_versions or issue.candidates
        return BlockedPackage(
            plugin_id, _ISSUES[issue.code], needs, f"Needs {needs} · has {', '.join(found)}", issue.candidates
        )
    for name, package in sorted(installed.items()):
        if name == plugin_id or not _provides(package, issue.interface_name):
            continue
        if name in blocked:
            return BlockedPackage(
                plugin_id, BlockCode.PROVIDER_BLOCKED, needs, f"Needs {needs} · {name} blocked", (name,)
            )
        if package.availability in _ABSENCE:
            return BlockedPackage(
                plugin_id, _ABSENCE[package.availability], needs,
                f"Needs {needs} · {name} {package.availability.value}", (name,),
            )
    return BlockedPackage(
        plugin_id, BlockCode.PROVIDER_NOT_INSTALLED, needs, f"Needs {needs} · not installed"
    )


def _need(issue: ResolutionIssue) -> str:
    name = issue.interface_name.removeprefix(_PACKAGE_PREFIX)
    return name if issue.expected_range is None else f"{name} {issue.expected_range}"


def _provides(package: InstalledPackage, interface: str) -> bool:
    if package.spec is None:
        return package_interface(package.plugin_id) == interface
    return any(provision.interface_name == interface for provision in package.spec.provides)
