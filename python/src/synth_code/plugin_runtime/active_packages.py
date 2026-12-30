"""The packages a project has turned on, read from its store and settings in one capture.

Nothing here runs plugin code. A caller keeps the ``Activation`` it decided from and asks for the
same one again just before it dispatches, so a package that was revoked in between is not run.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..companion.storage import decode
from ..plugin_sdk.approvals import ApprovalBook
from ..plugin_sdk.bundle import verify_bundle
from ..plugin_sdk.bundle_models import InstalledPackageRecord, VerifiedBundle
from ..plugin_sdk.contracts import PluginManifest
from ..plugin_sdk.manifest import parse_plugin_manifest
from ..plugin_sdk.store_layout import StoreLayout
from ..project_file import open_folder
from .package_files import (
    capture_at,
    capture_file,
    copy_package,
    read_views,
)
from .package_graph import (
    Admission,
    InstalledPackage,
    PackageAvailability,
    admit,
    availability_of,
    service_spec,
)

__all__ = (
    "Activation",
    "ActivePackages",
    "decode_store",
    "read_activation",
    "stage_package",
    "store_folder",
    "unique_keys",
)

_STORE = ".synth/plugins"
_STORE_SCHEMA = "synth-plugin-store/v1"
_ACTIVE_MAX = 32


@dataclass(frozen=True, slots=True)
class Activation:
    """The exact bytes of the store, the settings and the person's approvals a decision was made from."""

    store: bytes
    config: bytes
    approvals: bytes | None
    incarnation: tuple[int, int, int]
    approval_incarnation: tuple[int, int, int] | None


def read_activation(workspace: Path) -> Activation | None:
    """``None`` when the project has no store or has turned nothing on."""
    try:
        store = capture_file(workspace, f"{_STORE}/state.json")
        with open_folder(workspace, (".synth",)) as directory:
            config, revision = capture_at(directory, "plugins.toml")
    except FileNotFoundError:
        return None
    approvals, stamp = ApprovalBook.of_person().capture(_layout(workspace).root)
    return Activation(store, config, approvals, (revision.st_dev, revision.st_ino, revision.st_ctime_ns), stamp)


def _layout(workspace: Path) -> StoreLayout:
    return StoreLayout(workspace / _STORE)


def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def store_folder(record: InstalledPackageRecord) -> str:
    """Where the store keeps this exact revision, relative to the workspace."""
    return f"{_STORE}/versions/{record.plugin_id}/{record.version}-{record.content_digest[:12]}"


def stage_package(
    workspace: Path, record: InstalledPackageRecord, target: Path, installed: Mapping[str, str]
) -> VerifiedBundle:
    """Copy the approved revision to ``target`` and check that its bytes are still the approved ones."""
    target.mkdir(mode=0o700)
    copy_package(workspace, store_folder(record), target)
    return verify_bundle(
        target, expected_digest=record.content_digest, available_dependencies=dict(installed)
    )


@dataclass(frozen=True, slots=True)
class ActivePackages:
    """Every installed package of the project, and which of them may run together."""

    records: Mapping[str, InstalledPackageRecord]
    manifests: Mapping[str, PluginManifest]
    enabled: frozenset[str]
    admission: Admission

    @classmethod
    def decode(cls, workspace: Path, activation: Activation) -> ActivePackages:
        records = decode_store(workspace, activation)
        config = tomllib.loads(activation.config.decode("utf-8"))
        enabled = frozenset(name for name in records if config.get(name, {}).get("enabled") is True)
        manifests: dict[str, PluginManifest] = {}
        packages: list[InstalledPackage] = []
        for name, record in records.items():
            availability = availability_of(record, enabled=name in enabled)
            spec = None
            try:
                folder = store_folder(record)
                manifests[name] = parse_plugin_manifest(
                    capture_file(workspace, f"{folder}/plugin.toml").decode("utf-8"),
                    views_toml=read_views(workspace, folder),
                )
                spec = service_spec(manifests[name], revision=record.content_digest)
            except (OSError, ValueError):
                # An unreadable package provides nothing; its dependents are blocked with it.
                availability = PackageAvailability.INVALID
            packages.append(InstalledPackage(name, availability, spec))
        return cls(records, manifests, enabled, admit(packages))

    @property
    def versions(self) -> dict[str, str]:
        """The version of each enabled package whose requirements other enabled packages meet."""
        return {name: self.records[name].version for name in self.admission.specs}


def decode_store(workspace: Path, activation: Activation) -> dict[str, InstalledPackageRecord]:
    """Each installed package, with the approval this person gave it here and no other."""
    state = decode(activation.store)
    active = state.get("active")
    if state.get("schema") != _STORE_SCHEMA or not isinstance(active, dict):
        raise ValueError("invalid local package activation state")
    if len(active) > _ACTIVE_MAX:
        raise ValueError("active package count exceeded its bound")
    layout = _layout(workspace)
    approvals = ApprovalBook.of_person().of(layout.root, activation.approvals)
    return {name: approvals.applied(layout.record(name, raw)) for name, raw in active.items()}
