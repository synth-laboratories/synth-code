"""Contract-migrated research integration runtime, receipts, undo & session restore (SUB-600)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, TypeVar

from synth_code.edition import Edition
from synth_code.plugin_runtime.permissions import (
    BudgetLimit,
    ComputeExposure,
    DecisionReceipt,
    DispatchChannel,
    DispatchRequest,
    GrantBinding,
    NetworkPolicy,
    PermissionEnforcer,
    PermissionScope,
    RuntimeGrant,
    build_consent_preview,
)
from synth_code.plugin_runtime.services import (
    EffectReceipt,
    ServiceActivationContext,
    ServiceHooks,
    ServiceLifecycleState,
    ServicePluginSpec,
    ServiceProvision,
    ServiceRegistry,
    ServiceScope,
)
from synth_code.research_platform.evaluators import MatchedEvaluator, PairedConfidenceEvaluator
from synth_code.research_platform.events import (
    EventJournal,
    EventProjection,
    RuntimeGrantAuthority,
    TriggerRouter,
)
from synth_code.research_platform.views import (
    EvidenceViewRegistry,
    EvidenceViewSpec,
    declare_achievements_view,
    declare_survival_view,
)
from synth_code.research_platform.workflows import WorkflowCheckpoint

from ._specs import (
    LEGACY_COMMAND_ALIASES,
    MIGRATED_ADAPTER_SPECS,
    AliasResolutionError,
    EditionRefusalError,
    LegacyCommandTarget,
    MigratedIntegrationSpec,
    MigrationError,
    PermissionRefusedError,
    PluginDisabledError,
    SessionRestoreError,
    UndoUnavailableError,
    build_craftax_trial_workflow,
    build_gepa_comparison_workflow,
    declare_evals_comparison_view,
    declare_gepa_comparison_view,
    declare_glyph_view,
    declare_harbor_view,
    declare_hillclimb_view,
    declare_jobs_view,
    migrate_saved_config,
    resolve_legacy_command,
)
from .inventory import (
    DEVELOPMENT_ONLY_INTEGRATIONS,
    MIGRATED_INTEGRATION_IDS,
    InventoryError,
    get_inventory_entry,
    resolve_integration_alias,
)

__all__ = (
    "LEGACY_COMMAND_ALIASES",
    "MIGRATED_ADAPTER_SPECS",
    "SESSION_SNAPSHOT_SCHEMA",
    "AdapterReceipt",
    "AliasResolutionError",
    "BundledResearchRuntime",
    "EditionRefusalError",
    "LegacyCommandTarget",
    "MigratedIntegrationSpec",
    "MigrationError",
    "PermissionRefusedError",
    "PluginDisabledError",
    "SessionRestoreError",
    "SessionSnapshot",
    "SettingHistoryEntry",
    "UndoUnavailableError",
    "build_craftax_trial_workflow",
    "build_gepa_comparison_workflow",
    "declare_achievements_view",
    "declare_evals_comparison_view",
    "declare_gepa_comparison_view",
    "declare_glyph_view",
    "declare_harbor_view",
    "declare_hillclimb_view",
    "declare_jobs_view",
    "declare_survival_view",
    "migrate_saved_config",
    "resolve_legacy_command",
)

T = TypeVar("T")
SESSION_SNAPSHOT_SCHEMA: Final[str] = "synth.bundled-session-snapshot.v1"


def _canonical_sha256(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class AdapterReceipt:
    """Revision-bound execution receipt emitted for every migrated adapter operation."""

    receipt_id: str
    integration_id: str
    revision: str
    action: str
    decision_receipt: DecisionReceipt
    effect_receipt: EffectReceipt
    value: Any
    receipt_sha256: str


@dataclass(frozen=True, slots=True)
class SettingHistoryEntry:
    """One recorded plugin setting mutation for deterministic non-toggle undo."""

    integration_id: str
    revision: str
    enabled: bool
    config: Mapping[str, Any]
    effect_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "integration_id": self.integration_id,
            "revision": self.revision,
            "enabled": self.enabled,
            "config": _thaw_value(self.config),
            "effect_id": self.effect_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SettingHistoryEntry:
        return cls(
            integration_id=str(raw["integration_id"]),
            revision=str(raw["revision"]),
            enabled=bool(raw["enabled"]),
            config=_freeze_value(dict(raw.get("config", {}))),
            effect_id=str(raw["effect_id"]),
        )


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    """Tamper-evident session snapshot enabling clean restart & session restore."""

    schema_version: str
    edition: Edition
    session_id: str
    workspace: str
    enabled_plugins: tuple[str, ...]
    disabled_plugins: tuple[str, ...]
    saved_configs: Mapping[str, Mapping[str, Any]]
    view_selections: Mapping[str, str | None]
    view_cursors: Mapping[str, str | None]
    workflow_checkpoints: Mapping[str, Mapping[str, Any]]
    setting_history: Mapping[str, tuple[SettingHistoryEntry, ...]]
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "edition": self.edition.value,
            "session_id": self.session_id,
            "workspace": self.workspace,
            "enabled_plugins": list(self.enabled_plugins),
            "disabled_plugins": list(self.disabled_plugins),
            "saved_configs": {k: _thaw_value(v) for k, v in sorted(self.saved_configs.items())},
            "view_selections": dict(sorted(self.view_selections.items())),
            "view_cursors": dict(sorted(self.view_cursors.items())),
            "workflow_checkpoints": {k: _thaw_value(v) for k, v in sorted(self.workflow_checkpoints.items())},
            "setting_history": {
                k: [item.to_dict() for item in v] for k, v in sorted(self.setting_history.items())
            },
            "snapshot_sha256": self.snapshot_sha256,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SessionSnapshot:
        if raw.get("schema_version") != SESSION_SNAPSHOT_SCHEMA:
            raise SessionRestoreError(
                "unsupported_snapshot_schema",
                f"expected {SESSION_SNAPSHOT_SCHEMA!r}, got {raw.get('schema_version')!r}",
            )
        expected_sha = str(raw.get("snapshot_sha256", ""))
        body = {k: v for k, v in raw.items() if k != "snapshot_sha256"}
        if _canonical_sha256(body) != expected_sha:
            raise SessionRestoreError(
                "session_snapshot_tampered",
                "session snapshot SHA-256 verification failed",
            )
        history = {
            str(pid): tuple(SettingHistoryEntry.from_dict(item) for item in entries)
            for pid, entries in dict(raw.get("setting_history", {})).items()
        }
        return cls(
            schema_version=SESSION_SNAPSHOT_SCHEMA,
            edition=Edition(str(raw["edition"])),
            session_id=str(raw["session_id"]),
            workspace=str(raw["workspace"]),
            enabled_plugins=tuple(str(p) for p in raw.get("enabled_plugins", ())),
            disabled_plugins=tuple(str(p) for p in raw.get("disabled_plugins", ())),
            saved_configs=MappingProxyType(
                {str(k): _freeze_value(dict(v)) for k, v in dict(raw.get("saved_configs", {})).items()}
            ),
            view_selections=MappingProxyType(dict(raw.get("view_selections", {}))),
            view_cursors=MappingProxyType(dict(raw.get("view_cursors", {}))),
            workflow_checkpoints=MappingProxyType(
                {str(k): _freeze_value(dict(v)) for k, v in dict(raw.get("workflow_checkpoints", {})).items()}
            ),
            setting_history=MappingProxyType(history),
            snapshot_sha256=expected_sha,
        )


class BundledResearchRuntime:
    """Shared-contract runtime hosting migrated bundled research integrations.

    Consumes `ServiceRegistry`, `PermissionEnforcer`, `EvidenceViewRegistry`,
    `WorkflowRunner`, and `MatchedEvaluator` directly with zero hardcoded dispatch lists.
    """

    def __init__(
        self,
        *,
        workspace: Path,
        session_id: str,
        edition: Edition = Edition.PUBLIC,
        role: str = "owner",
        evaluator: MatchedEvaluator | None = None,
        grant_defaults: bool = True,
        activate: bool = True,
    ) -> None:
        self.workspace = Path(workspace).resolve(strict=False)
        self.session_id = session_id
        self.edition = edition
        self.role = role
        self.services = ServiceRegistry()
        self.permissions = PermissionEnforcer()
        self.views = EvidenceViewRegistry()
        self.journal = EventJournal()
        self.projection = EventProjection()
        self.trigger_authority = RuntimeGrantAuthority(
            grants_by_role={"advisor": frozenset({"evaluation.read"}), "manager": frozenset({"evaluation.read"})},
            budget_limit_usd_micros=0,
        )
        self.triggers = TriggerRouter(authority=self.trigger_authority)
        self._evaluator: MatchedEvaluator = evaluator or PairedConfidenceEvaluator()
        self._saved_configs: dict[str, dict[str, Any]] = {}
        self._setting_history: dict[str, list[SettingHistoryEntry]] = {}
        self._checkpoints: dict[str, dict[str, Any]] = {}
        self._receipts: list[AdapterReceipt] = []

        self._register_migrated_integrations()
        if activate:
            self.services.activate_all()
        if grant_defaults:
            self.grant_default_permissions()

    def close(self) -> None:
        self.services.close()

    @property
    def evaluator(self) -> MatchedEvaluator:
        return self._evaluator

    @property
    def receipts(self) -> tuple[AdapterReceipt, ...]:
        return tuple(self._receipts)

    def swap_evaluator(self, evaluator: MatchedEvaluator) -> None:
        """Swap the `MatchedEvaluator` provided by the `evals` service without rebuilding."""
        if not isinstance(evaluator, MatchedEvaluator):
            raise MigrationError("invalid_evaluator", "evaluator must implement MatchedEvaluator protocol")
        self._evaluator = evaluator

    def _register_migrated_integrations(self) -> None:
        for integration_id in MIGRATED_INTEGRATION_IDS:
            spec = MIGRATED_ADAPTER_SPECS[integration_id]
            self.require_edition_eligible(integration_id)
            self.services.register(spec.service_spec, hooks=self._hooks_for(spec))
            self.permissions.set_active_package_revision(integration_id, spec.service_spec.revision)

    def _hooks_for(self, adapter_spec: MigratedIntegrationSpec) -> ServiceHooks:
        plugin_id = adapter_spec.integration_id

        def on_start(ctx: ServiceActivationContext) -> dict[str, Any]:
            for src_id in adapter_spec.source_ids:
                self.views.enable_source(src_id)
            for req in adapter_spec.service_spec.requires:
                binding = ctx.bindings.get(req.interface_name)
                if binding is not None:
                    ctx.subscribe(binding.provider_id, req.interface_name, lambda: None)
            payload: dict[str, Any] = {
                "integration_id": plugin_id,
                "revision": ctx.revision,
                "bindings": sorted(ctx.bindings),
            }
            if plugin_id == "evals":
                payload["evaluator"] = self._evaluator
            return payload

        def on_stop(_pid: str) -> None:
            for src_id in adapter_spec.source_ids:
                self.views.disable_source(src_id)

        return ServiceHooks(on_start=on_start, on_stop=on_stop)

    def require_edition_eligible(self, integration_name: str) -> str:
        """Resolve integration ID and strictly refuse development-only packs on Edition.PUBLIC."""
        try:
            integration_id = resolve_integration_alias(integration_name)
        except InventoryError as exc:
            raise MigrationError(exc.code, exc.detail) from exc
        entry = get_inventory_entry(integration_id)
        if not entry.is_available_in(self.edition):
            raise EditionRefusalError(integration_id, self.edition)
        return integration_id

    def register_dev_only_pack(self, integration_name: str) -> ServicePluginSpec:
        """Explicitly register a development-only pack (e.g. `docker`); refused on Edition.PUBLIC."""
        integration_id = self.require_edition_eligible(integration_name)
        if integration_id not in DEVELOPMENT_ONLY_INTEGRATIONS:
            raise MigrationError("not_dev_only_pack", f"{integration_id!r} is not a development-only pack")
        spec = ServicePluginSpec(
            plugin_id=integration_id,
            revision="1.0.0",
            provides=(ServiceProvision.create(f"{integration_id}.dev_runtime", "1.0.0", ServiceScope.PROJECT),),
        )
        self.services.register(spec)
        self.permissions.set_active_package_revision(integration_id, spec.revision)
        self.services.activate_all()
        return spec

    def grant_action(
        self,
        integration_name: str,
        action: str,
        *,
        role: str | None = None,
        read_roots: frozenset[str] | None = None,
        write_roots: frozenset[str] = frozenset(),
        tools: frozenset[str] | None = None,
        network: NetworkPolicy | None = None,
        compute: ComputeExposure | None = None,
        budget: BudgetLimit | None = None,
        approved_by: str = "owner",
        grant_id: str | None = None,
    ) -> RuntimeGrant:
        """Preview consent and register a revision-bound RuntimeGrant through PermissionEnforcer."""
        integration_id = self.require_edition_eligible(integration_name)
        if compute is not None and compute.allow_docker and self.edition is Edition.PUBLIC:
            raise EditionRefusalError(
                integration_id,
                self.edition,
                "Docker compute exposure is refused in public edition",
            )
        revision = self.services.spec(integration_id).revision
        adapter_spec = MIGRATED_ADAPTER_SPECS.get(integration_id)
        binding = GrantBinding(
            package_id=integration_id,
            package_revision=revision,
            project_root=str(self.workspace),
            role=role or self.role,
            session_id=self.session_id,
            action=action,
        )
        scope = PermissionScope(
            read_roots=read_roots if read_roots is not None else frozenset({str(self.workspace)}),
            write_roots=write_roots,
            network=network or NetworkPolicy(enabled=False),
            tools=tools if tools is not None else frozenset(adapter_spec.default_tools if adapter_spec else ()),
            compute=compute or ComputeExposure(enabled=False),
            budget=budget or BudgetLimit(max_spend_usd_micros=0),
        )
        preview = build_consent_preview(binding, scope)
        gid = grant_id or f"grant-{integration_id}-{action}-{uuid.uuid4().hex[:8]}"
        grant = RuntimeGrant(
            grant_id=gid,
            binding=binding,
            scope=scope,
            consent_digest=preview.preview_digest,
            approved_by=approved_by,
        )
        return self.permissions.register_grant(grant, preview=preview)

    def grant_default_permissions(self) -> tuple[RuntimeGrant, ...]:
        """Grant least-privilege read-only, network-off, $0.00 default scopes for migrated integrations."""
        return tuple(
            self.grant_action(integration_id, action)
            for integration_id, adapter_spec in MIGRATED_ADAPTER_SPECS.items()
            for action in adapter_spec.default_actions
        )

    def disable_plugin(self, integration_name: str, *, revision: str | None = None) -> SettingHistoryEntry:
        """Disable a migrated integration, unloading dependents and cleaning up views cleanly."""
        integration_id = self.require_edition_eligible(integration_name)
        spec_rev = revision or self.services.spec(integration_id).revision
        self.services.unload_provider(integration_id)
        return self._record_setting(
            integration_id, spec_rev, enabled=False, config=self._saved_configs.get(integration_id, {})
        )

    def enable_plugin(self, integration_name: str, *, revision: str | None = None) -> SettingHistoryEntry:
        """Re-enable an unloaded integration and restore suspended dependents once."""
        integration_id = self.require_edition_eligible(integration_name)
        spec_rev = revision or self.services.spec(integration_id).revision
        if self.services.state(integration_id) is not ServiceLifecycleState.ACTIVE:
            self.services.restore_provider(integration_id)
        return self._record_setting(
            integration_id, spec_rev, enabled=True, config=self._saved_configs.get(integration_id, {})
        )

    def set_plugin_setting(
        self,
        integration_name: str,
        *,
        enabled: bool,
        revision: str | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> SettingHistoryEntry:
        """Apply a validated setting change and push it onto the deterministic undo history."""
        integration_id = self.require_edition_eligible(integration_name)
        spec_rev = revision or self.services.spec(integration_id).revision
        resolved_cfg: dict[str, Any] = dict(self._saved_configs.get(integration_id, {}))
        if config is not None:
            resolved_cfg = dict(migrate_saved_config(integration_id, config, built_in_enabled=enabled).values)
        self._saved_configs[integration_id] = resolved_cfg
        if enabled:
            if self.services.state(integration_id) is not ServiceLifecycleState.ACTIVE:
                self.services.restore_provider(integration_id)
        elif self.services.state(integration_id) is ServiceLifecycleState.ACTIVE:
            self.services.unload_provider(integration_id)
        return self._record_setting(integration_id, spec_rev, enabled=enabled, config=resolved_cfg)

    def undo_plugin_setting(self, integration_name: str) -> SettingHistoryEntry:
        """Restore the exact prior recorded setting (not a blind toggle), matching SUB-600/SYN-6451."""
        integration_id = self.require_edition_eligible(integration_name)
        history = self._setting_history.get(integration_id, [])
        if not history:
            raise UndoUnavailableError(integration_id)
        history.pop()
        if history:
            target = history[-1]
            restored_enabled, restored_rev, restored_cfg = target.enabled, target.revision, dict(target.config)
        else:
            entry_meta = get_inventory_entry(integration_id)
            restored_enabled = entry_meta.activation_default.value in {"always_on", "default_on"}
            restored_rev = self.services.spec(integration_id).revision
            restored_cfg = {}

        self._saved_configs[integration_id] = restored_cfg
        if restored_enabled:
            if self.services.state(integration_id) is not ServiceLifecycleState.ACTIVE:
                self.services.restore_provider(integration_id)
        elif self.services.state(integration_id) is ServiceLifecycleState.ACTIVE:
            self.services.unload_provider(integration_id)

        return SettingHistoryEntry(
            integration_id=integration_id,
            revision=restored_rev,
            enabled=restored_enabled,
            config=_freeze_value(restored_cfg),
            effect_id=f"pack-setting-undo-{uuid.uuid4().hex[:12]}",
        )

    def _record_setting(
        self, integration_id: str, revision: str, *, enabled: bool, config: Mapping[str, Any]
    ) -> SettingHistoryEntry:
        entry = SettingHistoryEntry(
            integration_id=integration_id,
            revision=revision,
            enabled=enabled,
            config=_freeze_value(dict(config)),
            effect_id=f"pack-setting-{uuid.uuid4().hex[:12]}",
        )
        self._setting_history.setdefault(integration_id, []).append(entry)
        return entry

    def require_active(self, integration_name: str) -> ServicePluginSpec:
        """Assert the integration is edition-eligible AND currently ACTIVE in ServiceRegistry."""
        integration_id = self.require_edition_eligible(integration_name)
        state = self.services.state(integration_id)
        if state is not ServiceLifecycleState.ACTIVE:
            raise PluginDisabledError(integration_id, state)
        return self.services.spec(integration_id)

    def dispatch_action(
        self,
        integration_name: str,
        action: str,
        effect: Callable[[], T],
        *,
        role: str | None = None,
        channel: DispatchChannel = DispatchChannel.TOOL_CALL,
        read_paths: tuple[str, ...] = (),
        write_paths: tuple[str, ...] = (),
        network_hosts: tuple[str, ...] = (),
        tool_name: str | None = None,
        requested_compute: ComputeExposure | None = None,
        estimated_spend_usd_micros: int = 0,
        grant_id: str | None = None,
        handle_id: str | None = None,
        approval_digest: str | None = None,
    ) -> AdapterReceipt:
        """Execute an integration action ONLY when edition-eligible, active, and permission-granted."""
        spec = self.require_active(integration_name)
        integration_id = spec.plugin_id
        if requested_compute is not None and requested_compute.allow_docker and self.edition is Edition.PUBLIC:
            raise EditionRefusalError(
                integration_id,
                self.edition,
                "Docker compute dispatch is refused in public edition",
            )

        request = DispatchRequest(
            dispatch_id=f"disp-{integration_id}-{uuid.uuid4().hex[:10]}",
            channel=channel,
            package_id=integration_id,
            package_revision=spec.revision,
            project_root=str(self.workspace),
            role=role or self.role,
            session_id=self.session_id,
            action=action,
            grant_id=grant_id,
            handle_id=handle_id,
            approval_digest=approval_digest,
            read_paths=read_paths,
            write_paths=write_paths,
            network_hosts=network_hosts,
            tool_name=tool_name,
            requested_compute=requested_compute,
            estimated_spend_usd_micros=estimated_spend_usd_micros,
        )
        result = self.permissions.dispatch(request, effect, raise_on_deny=False)
        if not result.receipt.allowed:
            raise PermissionRefusedError(result.receipt)

        eff_rcpt = self.services.begin_effect(integration_id, f"{integration_id}.{action}", revision=spec.revision)
        eff_rcpt = self.services.complete_effect(eff_rcpt.receipt_id, detail=result.receipt.receipt_id)
        receipt_body = {
            "integration_id": integration_id,
            "revision": spec.revision,
            "action": action,
            "decision_receipt_id": result.receipt.receipt_id,
            "effect_receipt_id": eff_rcpt.receipt_id,
            "charged_usd_micros": result.receipt.charged_usd_micros,
        }
        adapter_rcpt = AdapterReceipt(
            receipt_id=f"adpt-{uuid.uuid4().hex[:10]}",
            integration_id=integration_id,
            revision=spec.revision,
            action=action,
            decision_receipt=result.receipt,
            effect_receipt=eff_rcpt,
            value=result.value,
            receipt_sha256=_canonical_sha256(receipt_body),
        )
        self._receipts.append(adapter_rcpt)
        return adapter_rcpt

    def dispatch_legacy_command(
        self,
        command: str,
        *,
        role: str | None = None,
        handler: Callable[[LegacyCommandTarget], Any] | None = None,
    ) -> AdapterReceipt:
        """Route a legacy CLI/tool command alias onto the migrated contract runtime."""
        target = resolve_legacy_command(command)
        self.require_edition_eligible(target.integration_id)

        def _default_effect() -> dict[str, Any]:
            if handler is not None:
                return {"command": target.canonical_command, "result": handler(target)}
            instance = self.services.instance(target.integration_id)
            return {
                "command": target.canonical_command,
                "integration_id": target.integration_id,
                "action": target.action,
                "service_instance": instance if isinstance(instance, dict) else {"active": True},
            }

        return self.dispatch_action(target.integration_id, target.action, _default_effect, role=role)

    def record_checkpoint(self, checkpoint: WorkflowCheckpoint) -> None:
        self._checkpoints[checkpoint.workflow_id] = checkpoint.to_dict()

    def export_session_snapshot(self) -> SessionSnapshot:
        """Capture tamper-evident session state (plugins, configs, views, checkpoints, undo stack)."""
        enabled = [
            pid for pid in MIGRATED_INTEGRATION_IDS if self.services.state(pid) is ServiceLifecycleState.ACTIVE
        ]
        disabled = [
            pid for pid in MIGRATED_INTEGRATION_IDS if self.services.state(pid) is not ServiceLifecycleState.ACTIVE
        ]
        selections: dict[str, str | None] = {}
        cursors: dict[str, str | None] = {}
        for sess_id, view_id in self.views.panel_keys(session_id=self.session_id):
            snap = self.views.snapshot(sess_id, view_id)
            selections[view_id] = snap.selected_id
            cursors[view_id] = snap.source_cursor

        history_frozen = {
            pid: tuple(entries) for pid, entries in sorted(self._setting_history.items()) if entries
        }
        body = {
            "schema_version": SESSION_SNAPSHOT_SCHEMA,
            "edition": self.edition.value,
            "session_id": self.session_id,
            "workspace": str(self.workspace),
            "enabled_plugins": enabled,
            "disabled_plugins": disabled,
            "saved_configs": {k: _thaw_value(v) for k, v in sorted(self._saved_configs.items())},
            "view_selections": dict(sorted(selections.items())),
            "view_cursors": dict(sorted(cursors.items())),
            "workflow_checkpoints": {k: _thaw_value(v) for k, v in sorted(self._checkpoints.items())},
            "setting_history": {
                k: [item.to_dict() for item in v] for k, v in sorted(history_frozen.items())
            },
        }
        return SessionSnapshot(
            schema_version=SESSION_SNAPSHOT_SCHEMA,
            edition=self.edition,
            session_id=self.session_id,
            workspace=str(self.workspace),
            enabled_plugins=tuple(enabled),
            disabled_plugins=tuple(disabled),
            saved_configs=MappingProxyType(
                {k: _freeze_value(dict(v)) for k, v in sorted(self._saved_configs.items())}
            ),
            view_selections=MappingProxyType(selections),
            view_cursors=MappingProxyType(cursors),
            workflow_checkpoints=MappingProxyType(
                {k: _freeze_value(dict(v)) for k, v in sorted(self._checkpoints.items())}
            ),
            setting_history=MappingProxyType(history_frozen),
            snapshot_sha256=_canonical_sha256(body),
        )

    @classmethod
    def restore_session(
        cls,
        snapshot: SessionSnapshot | Mapping[str, Any],
        *,
        edition: Edition | None = None,
        evaluator: MatchedEvaluator | None = None,
        view_specs: Sequence[EvidenceViewSpec] = (),
    ) -> BundledResearchRuntime:
        """Restore a brand-new runtime from a verified SessionSnapshot after restart."""
        parsed = snapshot if isinstance(snapshot, SessionSnapshot) else SessionSnapshot.from_dict(snapshot)
        target_edition = parsed.edition if edition is None else edition
        for plugin_id in parsed.enabled_plugins:
            entry = get_inventory_entry(plugin_id)
            if not entry.is_available_in(target_edition):
                raise EditionRefusalError(plugin_id, target_edition)

        runtime = cls(
            workspace=Path(parsed.workspace),
            session_id=parsed.session_id,
            edition=target_edition,
            evaluator=evaluator,
            grant_defaults=True,
            activate=True,
        )
        for pid, cfg in parsed.saved_configs.items():
            runtime._saved_configs[pid] = _thaw_value(cfg)
        for pid, entries in parsed.setting_history.items():
            runtime._setting_history[pid] = list(entries)
        for wf_id, ckpt in parsed.workflow_checkpoints.items():
            runtime._checkpoints[wf_id] = _thaw_value(ckpt)
        for pid in parsed.disabled_plugins:
            if pid in MIGRATED_ADAPTER_SPECS and runtime.services.state(pid) is ServiceLifecycleState.ACTIVE:
                runtime.services.unload_provider(pid)
        for view_spec in view_specs:
            runtime.views.register_view(view_spec)
            saved_sel = parsed.view_selections.get(view_spec.view_id)
            if saved_sel is not None:
                runtime.views.select(runtime.session_id, view_spec.view_id, saved_sel)
        return runtime
