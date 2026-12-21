"""Immutable contract types for the SUB-600 bundled research integration inventory."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from synth_code.edition import Edition
from synth_code.plugin_registry import EditionScope

__all__ = (
    "DEVELOPMENT_ONLY_INTEGRATIONS",
    "SOURCE_ONLY_SUB402_404_PATHS",
    "ActivationDefault",
    "IntegrationInventoryEntry",
    "IntegrationKind",
    "InventoryAuditReport",
    "InventoryDiscrepancy",
    "InventoryError",
    "MigrationCompatibilityPath",
    "MigrationStatus",
)

SOURCE_ONLY_SUB402_404_PATHS: Final[frozenset[str]] = frozenset(
    {
        "python/synth_code/companion/intent.py",
        "python/synth_code/companion/guidance.py",
        "python/synth_code/companion/priorities.py",
    }
)
DEVELOPMENT_ONLY_INTEGRATIONS: Final[frozenset[str]] = frozenset({"docker"})


class IntegrationKind(StrEnum):
    """Packaging/integration category distinct from capability kinds."""

    BUNDLED_PACK = "bundled_pack"
    INLINE_INTEGRATION = "inline_integration"
    COMPANION_INTEGRATION = "companion_integration"
    WORKFLOW_INTEGRATION = "workflow_integration"


class ActivationDefault(StrEnum):
    """Explicit default activation posture preserved across migration."""

    ALWAYS_ON = "always_on"
    DEFAULT_ON = "default_on"
    OPT_IN = "opt_in"
    EXPERIMENTAL = "experimental"


class MigrationStatus(StrEnum):
    """Migration posture onto the shared SUB-590/591/597/599 plugin contracts."""

    MIGRATED = "migrated"
    DOCUMENTED_PATH = "documented_path"


class InventoryError(ValueError):
    """Typed error raised on unknown integration IDs or malformed inventory inputs."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class MigrationCompatibilityPath:
    """Explicit legacy compatibility and target contract path for an integration."""

    legacy_commands: tuple[str, ...]
    saved_config_keys: tuple[str, ...]
    target_contracts: tuple[str, ...]
    supports_undo: bool
    supports_session_restore: bool
    notes: str

    def __post_init__(self) -> None:
        if not self.target_contracts:
            raise InventoryError("empty_target_contracts", "target_contracts must be non-empty.")
        if not self.notes or not self.notes.strip():
            raise InventoryError("empty_migration_notes", "notes must be non-empty.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "legacy_commands": list(self.legacy_commands),
            "saved_config_keys": list(self.saved_config_keys),
            "target_contracts": list(self.target_contracts),
            "supports_undo": self.supports_undo,
            "supports_session_restore": self.supports_session_restore,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class IntegrationInventoryEntry:
    """Authoritative metadata record for one bundled or inline research integration."""

    integration_id: str
    registry_id: str | None
    entry_point_name: str | None
    kind: IntegrationKind
    edition_scope: EditionScope
    activation_default: ActivationDefault
    migration_status: MigrationStatus
    declared_capabilities: tuple[str, ...]
    declared_permissions: tuple[str, ...]
    dependencies: tuple[str, ...]
    legacy_aliases: tuple[str, ...]
    compatibility: MigrationCompatibilityPath

    def __post_init__(self) -> None:
        if not self.integration_id or not self.integration_id.strip():
            raise InventoryError("empty_integration_id", "integration_id must be non-empty.")
        if not self.declared_capabilities:
            raise InventoryError(
                "empty_capabilities",
                f"{self.integration_id!r} must declare at least one capability.",
            )
        if self.kind is IntegrationKind.BUNDLED_PACK and not self.entry_point_name:
            raise InventoryError(
                "missing_entry_point_name",
                f"bundled pack {self.integration_id!r} must declare entry_point_name.",
            )

    def is_available_in(self, edition: Edition) -> bool:
        if edition is Edition.BETA:
            return True
        return self.edition_scope is EditionScope.PUBLIC

    def to_dict(self) -> dict[str, Any]:
        return {
            "integration_id": self.integration_id,
            "registry_id": self.registry_id,
            "entry_point_name": self.entry_point_name,
            "kind": self.kind.value,
            "edition_scope": self.edition_scope.value,
            "activation_default": self.activation_default.value,
            "migration_status": self.migration_status.value,
            "declared_capabilities": list(self.declared_capabilities),
            "declared_permissions": list(self.declared_permissions),
            "dependencies": list(self.dependencies),
            "legacy_aliases": list(self.legacy_aliases),
            "compatibility": self.compatibility.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class InventoryDiscrepancy:
    """Explicit mismatch detected when reconciling pyproject.toml, registry, and inventory."""

    code: str
    integration_id: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "integration_id": self.integration_id,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class InventoryAuditReport:
    """Metadata-only reconciliation report across pyproject.toml, plugin_registry, and SUB-600."""

    edition: Edition
    entries: tuple[IntegrationInventoryEntry, ...]
    bundled_entry_points: tuple[str, ...]
    registry_plugin_ids: tuple[str, ...]
    migrated_ids: tuple[str, ...]
    documented_path_ids: tuple[str, ...]
    edition_unavailable_ids: tuple[str, ...]
    discrepancies: tuple[InventoryDiscrepancy, ...]
    metadata_only: bool = True

    @property
    def ok(self) -> bool:
        return len(self.discrepancies) == 0

    def by_id(self) -> dict[str, IntegrationInventoryEntry]:
        return {entry.integration_id: entry for entry in self.entries}

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition": self.edition.value,
            "ok": self.ok,
            "metadata_only": self.metadata_only,
            "bundled_entry_points": list(self.bundled_entry_points),
            "registry_plugin_ids": list(self.registry_plugin_ids),
            "migrated_ids": list(self.migrated_ids),
            "documented_path_ids": list(self.documented_path_ids),
            "edition_unavailable_ids": list(self.edition_unavailable_ids),
            "discrepancies": [d.to_dict() for d in self.discrepancies],
            "entries": [e.to_dict() for e in self.entries],
        }
