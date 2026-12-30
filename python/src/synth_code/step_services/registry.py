"""The one registry of a step's harness services.

An interface that no enabled package claims is served by the shipped default. One that a package
claims is served by that package or the step is refused: the default never stands in for a package
that is broken, blocked or slow, because the owner would not see that their choice was dropped.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TypeVar

from ..plugin_runtime.active_packages import (
    Activation,
    ActivePackages,
    decode_store,
    read_activation,
    stage_package,
)
from ..plugin_sdk.approvals import approves
from ..plugin_sdk.bundle_models import InstalledPackageRecord
from ..plugin_sdk.contracts import (
    Capability,
    JsonObject,
    PluginManifest,
    ServiceContract,
)
from ..plugin_sdk.harness_interfaces import step_interface
from .contracts import (
    ANSWER_BYTES_MAX,
    INTERFACE_VERSION,
    LoopPlan,
    LoopStep,
    ModelAnswer,
    ModelStep,
    PromptText,
    ServiceUse,
    StepInterface,
    StepServiceCode,
    StepServiceRefused,
    ToolOffers,
    UnofferedTool,
)
from .sandbox import ServiceEntry, call_service

__all__ = ("StepServices",)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class _Claim:
    package: str
    service: ServiceContract


class StepServices:
    """Built once per step from the project's store. ``scratch`` is a private folder of the step."""

    def __init__(
        self, workspace: Path, scratch: Path, activation: Activation | None, entries: Mapping[StepInterface, ServiceEntry]
    ) -> None:
        self._workspace = workspace
        self._state = scratch / "state"
        self._activation = activation
        self._entries = entries
        self._uses: list[ServiceUse] = []

    @classmethod
    def none(cls, workspace: Path, scratch: Path) -> StepServices:
        """The shipped prompt, tools, loop and model, whatever the project has."""
        return cls(workspace, scratch, None, MappingProxyType({}))

    @classmethod
    def open(cls, workspace: Path, scratch: Path) -> StepServices:
        workspace, scratch = workspace.resolve(), scratch.resolve()
        try:
            activation = read_activation(workspace)
            records = {} if activation is None else decode_store(workspace, activation)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise StepServiceRefused(
                StepServiceCode.STORE_UNREADABLE, None, (), type(error).__name__
            ) from error
        granted = {name for name, record in records.items() if approves(record, Capability.HARNESS_SERVICE)}
        if activation is None or not granted:
            return cls(workspace, scratch, None, MappingProxyType({}))
        entries = _entries(workspace, scratch, activation, granted)
        return cls(workspace, scratch, activation, entries)

    @property
    def uses(self) -> tuple[ServiceUse, ...]:
        """The packages that answered on this step, in the order they were asked."""
        return tuple(self._uses)

    def replaced(self, interface: StepInterface) -> ServiceEntry | None:
        return self._entries.get(interface)

    def prompt(self, text: PromptText) -> PromptText:
        entry = self.replaced(StepInterface.PROMPT)
        return text if entry is None else self._ask(entry, text.wire(), text.answered)

    def tools(self, offers: ToolOffers) -> ToolOffers:
        entry = self.replaced(StepInterface.TOOLS)
        return offers if entry is None else self._ask(entry, offers.wire(), offers.answered)

    def loop(self, step: LoopStep) -> LoopPlan:
        entry = self.replaced(StepInterface.LOOP)
        return LoopPlan() if entry is None else self._ask(entry, step.wire(), LoopPlan.decode)

    def model(self, entry: ServiceEntry, step: ModelStep) -> ModelAnswer:
        """Ask the package that replaced the model. A refusal it names is reported as it named it."""
        answer = self._ask(entry, step.wire(), ModelAnswer.decode)
        if isinstance(answer, ModelAnswer):
            return answer
        refusal, detail = answer
        raise StepServiceRefused(
            StepServiceCode.MODEL_REFUSED, entry.interface, (entry.package,), f"{refusal.value}: {detail}"
        )

    def _ask(self, entry: ServiceEntry, payload: JsonObject, decode: Callable[[JsonObject], T]) -> T:
        if read_activation(self._workspace) != self._activation:
            raise StepServiceRefused(
                StepServiceCode.REVOKED, entry.interface, (entry.package,), "plugin settings changed during the step"
            )
        answer = call_service(entry, payload, self._state)
        try:
            if len(json.dumps(answer, ensure_ascii=False).encode()) > ANSWER_BYTES_MAX:
                raise ValueError(f"the answer is larger than {ANSWER_BYTES_MAX} bytes")
            decoded = decode(answer)
        except UnofferedTool as error:
            raise StepServiceRefused(
                StepServiceCode.TOOL_NOT_OFFERED, entry.interface, (entry.package,), str(error)
            ) from error
        except (ValueError, KeyError) as error:
            raise StepServiceRefused(
                StepServiceCode.ANSWER_INVALID, entry.interface, (entry.package,), str(error)
            ) from error
        self._uses.append(ServiceUse(entry.interface, entry.package, entry.version, entry.revision))
        return decoded


def _entries(
    workspace: Path, scratch: Path, activation: Activation, granted: set[str]
) -> Mapping[StepInterface, ServiceEntry]:
    try:
        active = ActivePackages.decode(workspace, activation)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise StepServiceRefused(
            StepServiceCode.STORE_UNREADABLE, None, sorted(granted), type(error).__name__
        ) from error
    entries: dict[StepInterface, ServiceEntry] = {}
    staged: dict[str, Path] = {}
    for interface, claims in _claims(active, granted).items():
        names = [claim.package for claim in claims]
        if len(claims) != 1:
            raise StepServiceRefused(StepServiceCode.AMBIGUOUS, interface, names, "more than one package is on")
        claim = claims[0]
        if claim.service.version != INTERFACE_VERSION:
            raise StepServiceRefused(
                StepServiceCode.VERSION_UNSUPPORTED, interface, names,
                f"version {claim.service.version} · this release has {INTERFACE_VERSION}",
            )
        if (blocked := active.admission.blocked.get(claim.package)) is not None:
            raise StepServiceRefused(
                StepServiceCode.PACKAGE_BLOCKED, interface, names, f"{blocked.code.value}: {blocked.detail}"
            )
        record = active.records[claim.package]
        if claim.package not in staged:
            staged[claim.package] = _stage(workspace, scratch, record, active, interface)
        entries[interface] = ServiceEntry(
            interface, claim.package, record.version, record.content_digest, claim.service.id,
            staged[claim.package],
            network=interface is StepInterface.MODEL and _network(record, active.manifests[claim.package]),
        )
    return MappingProxyType(entries)


def _claims(active: ActivePackages, granted: set[str]) -> dict[StepInterface, list[_Claim]]:
    claims: dict[StepInterface, list[_Claim]] = {}
    for name in sorted(granted & active.enabled):
        manifest = active.manifests.get(name)
        if manifest is None:
            raise StepServiceRefused(
                StepServiceCode.PACKAGE_UNREADABLE, None, (name,), "its manifest cannot be read"
            )
        for service in manifest.services:
            if (interface := step_interface(service.interface)) is not None:
                claims.setdefault(interface, []).append(_Claim(name, service))
    return claims


def _stage(
    workspace: Path, scratch: Path, record: InstalledPackageRecord, active: ActivePackages, interface: StepInterface
) -> Path:
    folder = scratch / "packages" / record.plugin_id
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        stage_package(workspace, record, folder, active.versions)
    except (OSError, ValueError) as error:
        raise StepServiceRefused(
            StepServiceCode.PACKAGE_CHANGED, interface, (record.plugin_id,), type(error).__name__
        ) from error
    return folder


def _network(record: InstalledPackageRecord, manifest: PluginManifest) -> bool:
    return manifest.grants.network and approves(record, Capability.NETWORK)
