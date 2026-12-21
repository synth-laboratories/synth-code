"""Complete bundled & inline research integration inventory against `plugin_registry` (SUB-600)."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from synth_code_plugins._sdk.contracts import Activation

from synth_code.edition import Edition
from synth_code.plugin_registry import (
    DEVELOPMENT_ONLY_PACKS,
    EXPERIMENTAL_PLUGINS,
    PUBLIC_BUNDLED_PACKS,
    EditionScope,
    EligibilityState,
    PluginRecord,
    RegistryContext,
    list_plugins,
)

from ._catalog import (
    BUNDLED_INTEGRATION_INVENTORY,
    DOCUMENTED_PATH_INTEGRATION_IDS,
    MIGRATED_INTEGRATION_IDS,
)
from ._inventory_types import (
    DEVELOPMENT_ONLY_INTEGRATIONS,
    SOURCE_ONLY_SUB402_404_PATHS,
    ActivationDefault,
    IntegrationInventoryEntry,
    IntegrationKind,
    InventoryAuditReport,
    InventoryDiscrepancy,
    InventoryError,
    MigrationCompatibilityPath,
    MigrationStatus,
)

__all__ = (
    "BUNDLED_INTEGRATION_INVENTORY",
    "DEVELOPMENT_ONLY_INTEGRATIONS",
    "DOCUMENTED_PATH_INTEGRATION_IDS",
    "MIGRATED_INTEGRATION_IDS",
    "SOURCE_ONLY_SUB402_404_PATHS",
    "ActivationDefault",
    "IntegrationInventoryEntry",
    "IntegrationKind",
    "InventoryAuditReport",
    "InventoryDiscrepancy",
    "InventoryError",
    "MigrationCompatibilityPath",
    "MigrationStatus",
    "audit_bundled_inventory",
    "get_inventory_entry",
    "load_pyproject_bundled_packs",
    "resolve_integration_alias",
)

_INVENTORY_BY_ID: Final[dict[str, IntegrationInventoryEntry]] = {
    entry.integration_id: entry for entry in BUNDLED_INTEGRATION_INVENTORY
}

_ALIAS_TO_ID: Final[dict[str, str]] = {}
for _entry in BUNDLED_INTEGRATION_INVENTORY:
    _ALIAS_TO_ID[_entry.integration_id] = _entry.integration_id
    for _alias in _entry.legacy_aliases:
        _ALIAS_TO_ID[_alias] = _entry.integration_id


def resolve_integration_alias(name: str) -> str:
    """Resolve an integration ID or explicit legacy alias; refuse unknown identifiers."""
    if type(name) is not str or not name.strip():
        raise InventoryError("invalid_integration_name", f"integration name must be a non-empty string, got {name!r}")
    normalized = name.strip().lower()
    target = _ALIAS_TO_ID.get(normalized)
    if target is None:
        raise InventoryError("unknown_integration", f"unknown integration or alias {name!r}")
    return target


def get_inventory_entry(name: str) -> IntegrationInventoryEntry:
    """Look up an IntegrationInventoryEntry by canonical ID or explicit legacy alias."""
    return _INVENTORY_BY_ID[resolve_integration_alias(name)]


def load_pyproject_bundled_packs(pyproject_path: Path | None = None) -> Mapping[str, str]:
    """Read `[project.entry-points."synth_code.bundled_packs"]` directly from `pyproject.toml`."""
    resolved = (
        pyproject_path
        if pyproject_path is not None
        else Path(__file__).resolve().parents[3] / "pyproject.toml"
    )
    if not resolved.is_file():
        raise InventoryError("pyproject_not_found", f"pyproject.toml not found at {resolved}")
    data = tomllib.loads(resolved.read_text(encoding="utf-8"))
    ep_groups = data.get("project", {}).get("entry-points", {})
    bundled = ep_groups.get("synth_code.bundled_packs")
    if not isinstance(bundled, dict) or not bundled:
        raise InventoryError(
            "bundled_entry_points_missing",
            'pyproject.toml lacks [project.entry-points."synth_code.bundled_packs"]',
        )
    return {str(k): str(v) for k, v in sorted(bundled.items())}


def _expected_activation_default(record: PluginRecord) -> ActivationDefault:
    if record.declared_activation is Activation.ALWAYS:
        return ActivationDefault.ALWAYS_ON
    if record.declared_activation is Activation.DEFAULT_ON:
        return ActivationDefault.DEFAULT_ON
    if record.identity.experimental or record.id in EXPERIMENTAL_PLUGINS:
        return ActivationDefault.EXPERIMENTAL
    return ActivationDefault.OPT_IN


def audit_bundled_inventory(
    context: RegistryContext,
    *,
    pyproject_path: Path | None = None,
) -> InventoryAuditReport:
    """Reconcile pyproject.toml entry points, plugin_registry, and SUB-600 inventory (metadata-only)."""
    bundled_eps = load_pyproject_bundled_packs(pyproject_path)
    listed = list_plugins(context)
    registry_by_id = listed.by_id()
    edition = listed.edition
    discrepancies: list[InventoryDiscrepancy] = []

    inventory_bundled_ids = {
        e.entry_point_name
        for e in BUNDLED_INTEGRATION_INVENTORY
        if e.kind is IntegrationKind.BUNDLED_PACK and e.entry_point_name is not None
    }
    ep_ids = set(bundled_eps)

    for missing_from_inv in sorted(ep_ids - inventory_bundled_ids):
        discrepancies.append(
            InventoryDiscrepancy(
                "missing_from_inventory",
                missing_from_inv,
                f"bundled pack {missing_from_inv!r} declared in pyproject.toml is missing from inventory",
            )
        )
    for extra_in_inv in sorted(inventory_bundled_ids - ep_ids):
        discrepancies.append(
            InventoryDiscrepancy(
                "missing_from_pyproject",
                extra_in_inv,
                f"inventory bundled pack {extra_in_inv!r} is absent from pyproject.toml entry points",
            )
        )
    for missing_from_reg in sorted(ep_ids - set(registry_by_id)):
        discrepancies.append(
            InventoryDiscrepancy(
                "missing_from_registry",
                missing_from_reg,
                f"bundled pack {missing_from_reg!r} is absent from plugin_registry.list_plugins",
            )
        )

    unavailable_ids: list[str] = []
    for entry in BUNDLED_INTEGRATION_INVENTORY:
        if not entry.is_available_in(edition):
            unavailable_ids.append(entry.integration_id)

        if entry.kind is IntegrationKind.BUNDLED_PACK:
            expected_scope = (
                EditionScope.DEVELOPMENT
                if entry.integration_id in DEVELOPMENT_ONLY_PACKS
                else EditionScope.PUBLIC
            )
            if entry.edition_scope is not expected_scope:
                discrepancies.append(
                    InventoryDiscrepancy(
                        "edition_scope_mismatch",
                        entry.integration_id,
                        f"inventory edition_scope={entry.edition_scope.value} != {expected_scope.value}",
                    )
                )
            if (
                entry.edition_scope is EditionScope.PUBLIC
                and entry.integration_id not in PUBLIC_BUNDLED_PACKS
            ):
                discrepancies.append(
                    InventoryDiscrepancy(
                        "public_pack_set_mismatch",
                        entry.integration_id,
                        f"{entry.integration_id!r} marked PUBLIC in inventory but absent from PUBLIC_BUNDLED_PACKS",
                    )
                )

        if entry.registry_id is not None:
            record = registry_by_id.get(entry.registry_id)
            if record is None:
                discrepancies.append(
                    InventoryDiscrepancy(
                        "registry_record_missing",
                        entry.integration_id,
                        f"expected registry_id={entry.registry_id!r} not found in list_plugins",
                    )
                )
                continue
            if record.identity.edition_scope is not entry.edition_scope:
                discrepancies.append(
                    InventoryDiscrepancy(
                        "registry_edition_scope_mismatch",
                        entry.integration_id,
                        f"registry edition_scope={record.identity.edition_scope.value} != {entry.edition_scope.value}",
                    )
                )
            expected_act = _expected_activation_default(record)
            if entry.activation_default is not expected_act:
                discrepancies.append(
                    InventoryDiscrepancy(
                        "activation_default_mismatch",
                        entry.integration_id,
                        f"inventory activation={entry.activation_default.value} != registry {expected_act.value}",
                    )
                )
            if edition is Edition.PUBLIC and entry.edition_scope is EditionScope.DEVELOPMENT:
                if record.eligibility is not EligibilityState.EDITION_UNAVAILABLE or record.enabled:
                    discrepancies.append(
                        InventoryDiscrepancy(
                            "public_dev_leak",
                            entry.integration_id,
                            f"dev-only plugin {entry.integration_id!r} was not refused in Edition.PUBLIC",
                        )
                    )

    return InventoryAuditReport(
        edition=edition,
        entries=BUNDLED_INTEGRATION_INVENTORY,
        bundled_entry_points=tuple(sorted(ep_ids)),
        registry_plugin_ids=tuple(sorted(registry_by_id)),
        migrated_ids=MIGRATED_INTEGRATION_IDS,
        documented_path_ids=DOCUMENTED_PATH_INTEGRATION_IDS,
        edition_unavailable_ids=tuple(sorted(unavailable_ids)),
        discrepancies=tuple(discrepancies),
        metadata_only=True,
    )
