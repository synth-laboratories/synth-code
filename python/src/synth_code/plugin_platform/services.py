"""Keep the service registry in step with the package store.

The store is the record of what is installed, approved and on. This starts and stops services
to match it and says what it could not start. It never approves, schedules or runs a tool: the
runtime reads the same store and resolves the same graph for itself.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

from .. import project_file
from ..plugin_packages import project_switches, read_packages
from ..plugin_runtime.package_graph import (
    Admission,
    BlockCode,
    BlockedPackage,
    InstalledPackage,
    PackageAvailability,
    admit,
)
from ..plugin_runtime.services import (
    ServiceActivationContext,
    ServiceFaultError,
    ServiceHooks,
    ServiceLifecycleState,
    ServiceRegistry,
)
from ..plugin_sdk.packaging import STATE_BYTES_MAX, STATE_FILE, PackageManager

__all__ = ("InstalledServices", "PackageHandle", "ServiceChange")


@dataclass(frozen=True, slots=True)
class PackageHandle:
    """What a started package offers its consumers: verified bytes and its interfaces."""

    plugin_id: str
    revision: str
    interfaces: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ServiceChange:
    """What one pass did, in the order it did it."""

    stopped: tuple[str, ...] = ()
    started: tuple[str, ...] = ()
    blocked: tuple[BlockedPackage, ...] = ()


# Turning a package on also approves it, after its preview.
_TURNED_ON_BY_ENABLING = (PackageAvailability.OFF, PackageAvailability.UNAPPROVED, PackageAvailability.REVOKED)


_Seen = tuple[bytes | None, bytes | None, bytes | None, tuple[int, int, int] | None]


class InstalledServices:
    def __init__(self, workspace: Path, store: PackageManager, registry: ServiceRegistry) -> None:
        self._workspace = workspace
        self._store = store
        self._registry = registry
        self._seen: _Seen | None = None
        self._blocked: Mapping[str, BlockedPackage] = MappingProxyType({})

    def blocked(self, plugin_id: str) -> BlockedPackage | None:
        return self._blocked.get(plugin_id)

    def refusal_if_enabled(self, plugin_id: str) -> BlockedPackage | None:
        """What would keep ``plugin_id`` from running if it were turned on now."""
        packages = tuple(
            replace(package, availability=PackageAvailability.RUNNABLE)
            if package.plugin_id == plugin_id and package.availability in _TURNED_ON_BY_ENABLING
            else package
            for package in self._packages()
        )
        return admit(packages).blocked.get(plugin_id)

    def _capture(self) -> _Seen:
        return (
            project_file.read(self._store.store_root, STATE_FILE, limit=STATE_BYTES_MAX),
            project_switches(self._workspace),
            *self._store.approvals.capture(self._store.store_root),
        )

    def reconcile(self) -> ServiceChange:
        """A withdrawn approval invalidates old handles even if identical bytes return."""
        try:
            seen = self._capture()
            change = self._apply(seen)
            if seen != self._capture():
                raise ValueError("package authority changed during activation")
            return change
        except (OSError, ValueError):
            self._seen = None
            self._stop_all_but(admit(()))
            raise

    def _apply(self, seen: _Seen) -> ServiceChange:
        if seen == self._seen:
            return ServiceChange()
        packages = {package.plugin_id: package for package in self._packages()}
        admission = admit(packages.values())
        replaced = self._seen is not None and self._seen[2] == seen[2] and self._seen[3] != seen[3]
        stopped = self._stop_all_but(admit(()) if replaced else admission)
        started: list[str] = []
        failed: dict[str, BlockedPackage] = {}
        while True:
            known = self._registry.registered
            for plugin_id, spec in admission.specs.items():
                if plugin_id not in known:
                    self._registry.register(spec, ServiceHooks(on_start=self._start))
            waiting = [
                plugin_id
                for plugin_id in admission.plan.activation_order
                if self._registry.find_state(plugin_id) is not ServiceLifecycleState.ACTIVE
            ]
            try:
                self._registry.activate_all()
            except ServiceFaultError as error:
                fault = error.fault
                self._registry.forget(fault.plugin_id)
                failed[fault.plugin_id] = BlockedPackage(
                    fault.plugin_id, BlockCode.START_FAILED, fault.plugin_id, fault.detail
                )
                packages[fault.plugin_id] = replace(
                    packages[fault.plugin_id], availability=PackageAvailability.INVALID
                )
                admission = admit(packages.values())
                stopped += self._stop_all_but(admission)
                continue
            started.extend(waiting)
            break
        self._blocked = MappingProxyType({**admission.blocked, **failed})
        self._seen = seen
        return ServiceChange(stopped, tuple(started), tuple(self._blocked.values()))

    def _stop_all_but(self, admission: Admission) -> tuple[str, ...]:
        """Dependents stop before the package they use; ``unload_provider`` orders them."""
        stopped: list[str] = []
        leaving = [
            plugin_id
            for plugin_id, spec in self._registry.registered.items()
            if admission.specs.get(plugin_id) != spec
        ]
        for plugin_id in leaving:
            if self._registry.find_state(plugin_id) is ServiceLifecycleState.ACTIVE:
                stopped.extend(self._registry.unload_provider(plugin_id).disposed_plugins_order)
        for plugin_id in leaving:
            self._registry.forget(plugin_id)
        return tuple(stopped)

    def _start(self, context: ServiceActivationContext) -> PackageHandle:
        """A package starts only from the bytes the owner approved."""
        self._store.verify_installed(context.plugin_id)
        spec = self._registry.spec(context.plugin_id)
        interfaces = tuple(provision.interface_name for provision in spec.provides)
        return PackageHandle(context.plugin_id, context.revision, interfaces)

    def _packages(self) -> tuple[InstalledPackage, ...]:
        return read_packages(self._store, project_switches(self._workspace))
