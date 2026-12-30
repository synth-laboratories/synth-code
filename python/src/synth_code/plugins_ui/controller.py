"""Shared Plugins UI state, blast-radius previews, mutations, and live cross-client sync (SUB-595)."""

from __future__ import annotations

import hmac
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .. import plugin_registry
from ..channels import AccessBook, Channel
from ..plugin_config import ConfigLayer
from ..plugin_discovery import load_layer_configs
from ..plugin_packages import ACCESS_REVOKED, Layers, block_record, project_installed_package
from ..plugin_registry_types import (
    CapabilityDescriptor,
    CapabilityKind,
    EligibilityState,
    PackagingKind,
    PluginNotFoundError,
    PluginOrigin,
    PluginRecord,
    ReadinessState,
    RegistryContext,
)
from ..plugin_runtime.core_tools import core_access
from ..plugin_runtime.permissions import PermissionEnforcer
from ..plugin_runtime.services import ServiceLifecycleState, ServiceRegistry
from ..plugin_sdk.approvals import EARLIER_APPROVAL_WORDS
from ..plugin_sdk.bundle_models import TrustDecision
from ..plugin_sdk.packaging import PackageManager, PrivateRegistry
from ._mutations import build_blast_radius_preview, execute_plugin_mutation, installs_of
from ._package_undo import undo_version
from ._projections import (
    build_list_item,
    collect_recoverable_errors,
    compute_role_access,
    compute_tool_availability,
    held_role_errors,
)
from ._revocation import access_withdrawn, notify_withdrawn_access, prepare_withdrawal
from .models import (
    ActiveJob,
    BlastRadiusPreview,
    ClientPreservedState,
    MutationCommitResult,
    PluginDetailView,
    PluginListItem,
    PluginMutationAction,
    PluginsChangedEvent,
    PluginSourceFilter,
    PluginsSnapshot,
    PluginsUiError,
    ToolAvailability,
)
from .stored_plugins import OTHER_PROCESS, Listed, StoredPlugins, changes_between, stored_settings

if TYPE_CHECKING:
    from ..plugin_platform.roles import RoleRoster
    from ..plugin_platform.services import InstalledServices

__all__ = ("PluginsUIController",)

_REMOVABLE_PACKAGINGS = frozenset({
    PackagingKind.LOCAL_PLUGIN,
    PackagingKind.DOWNLOADED_PACK,
})


def _parse_source_filter(value: PluginSourceFilter | str) -> PluginSourceFilter:
    if isinstance(value, PluginSourceFilter):
        return value
    try:
        return PluginSourceFilter(str(value).strip().lower())
    except ValueError as exc:
        raise PluginsUiError("invalid_source_filter", "filter", f"unknown source filter: {value!r}") from exc


def _parse_mutation_action(value: PluginMutationAction | str) -> PluginMutationAction:
    if isinstance(value, PluginMutationAction):
        return value
    try:
        return PluginMutationAction(str(value).strip().lower())
    except ValueError as exc:
        raise PluginsUiError("invalid_mutation_action", "preview", f"unknown mutation action: {value!r}") from exc


class PluginsUIController:
    """Authoritative shared Plugins UI controller consumed by Mac App, TUI, and companion RPC."""

    def __init__(
        self,
        context: RegistryContext | Callable[[], RegistryContext],
        *,
        service_registry: ServiceRegistry | None = None,
        services: InstalledServices | None = None,
        roles: RoleRoster | None = None,
        permission_enforcer: PermissionEnforcer | None = None,
        package_manager: PackageManager | None = None,
        private_registry: PrivateRegistry | None = None,
        active_jobs_provider: Callable[[], Sequence[ActiveJob]] | None = None,
        config_writer: Callable[[str, ConfigLayer, Mapping[str, Any]], None] | None = None,
        session_id: str = "session-local",
        access: AccessBook | None = None,
    ) -> None:
        self.access = AccessBook(None) if access is None else access
        self._context_source = context
        self.service_registry = service_registry
        self.services = services
        self.roles = roles
        self.permission_enforcer = permission_enforcer
        self.package_manager = package_manager
        self.private_registry = private_registry
        self._active_jobs_provider = active_jobs_provider
        self._config_writer = config_writer
        self._session_id = session_id

        self._lock = threading.RLock()
        self._revision = 1
        self._subscribers: dict[str, Callable[[PluginsChangedEvent], None]] = {}
        self._clients: dict[str, ClientPreservedState] = {}
        self._pending_previews: dict[str, tuple[BlastRadiusPreview, dict[str, Any]]] = {}
        self._session_config_overrides: dict[str, dict[str, Any]] = {}
        self._managed_enabled: dict[str, bool] = {}
        self._active_jobs: dict[str, ActiveJob] = {}
        self._stored = StoredPlugins(
            self._effective_context, None if package_manager is None else package_manager.store_root)
        # What the clients were last told; None until the first list or look.
        self._told: Listed | None = None

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def _effective_context(self) -> RegistryContext:
        base = self._context_source() if callable(self._context_source) else self._context_source
        if not self._session_config_overrides:
            return base
        merged_session: dict[str, dict[str, Any]] = {
            pid: dict(tbl) for pid, tbl in (base.session_config or {}).items()
        }
        for pid, overrides in self._session_config_overrides.items():
            merged_session.setdefault(pid, {}).update(overrides)
        return replace(base, session_config=merged_session)

    # ------------------------------------------------------------------
    # Client registration, state preservation, and reconnect reconciliation
    # ------------------------------------------------------------------

    def register_client(
        self,
        client_id: str,
        *,
        callback: Callable[[PluginsChangedEvent], None] | None = None,
        initial_state: ClientPreservedState | None = None,
    ) -> ClientPreservedState:
        if not client_id or not client_id.strip():
            raise PluginsUiError("invalid_client_id", "subscribe", "client_id must be non-empty")
        with self._lock:
            if callback is not None:
                self._subscribers[client_id] = callback
            existing = self._clients.get(client_id)
            if initial_state is not None:
                state = replace(initial_state, client_id=client_id, last_revision=self._revision)
            elif existing is not None:
                state = replace(existing, last_revision=self._revision)
            else:
                state = ClientPreservedState(client_id=client_id, last_revision=self._revision)
            self._clients[client_id] = state
            return state

    def unregister_client(self, client_id: str) -> None:
        with self._lock:
            self._subscribers.pop(client_id, None)

    def update_client_state(self, client_id: str, **updates: Any) -> ClientPreservedState:
        """Persist local client UI state (drafts, focus, pinned threads, search/filter)."""
        allowed = {
            "draft_text",
            "draft_recipient",
            "focused_panel",
            "focused_plugin_id",
            "pinned_threads",
            "search_query",
            "source_filter",
            "scroll_offset",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise PluginsUiError("invalid_client_state", "state", f"unsupported fields: {sorted(unknown)}")
        if "source_filter" in updates:
            updates["source_filter"] = _parse_source_filter(updates["source_filter"])
        if "pinned_threads" in updates:
            updates["pinned_threads"] = tuple(str(t) for t in updates["pinned_threads"])
        with self._lock:
            current = self._clients.get(client_id) or ClientPreservedState(
                client_id=client_id, last_revision=self._revision
            )
            updated = replace(current, **updates)
            self._clients[client_id] = updated
            return updated

    def client_state(self, client_id: str) -> ClientPreservedState:
        with self._lock:
            return self._clients.get(client_id) or ClientPreservedState(
                client_id=client_id, last_revision=self._revision
            )

    def reconnect_client(
        self,
        client_id: str,
        *,
        last_revision: int | None = None,
        callback: Callable[[PluginsChangedEvent], None] | None = None,
    ) -> tuple[PluginsSnapshot, ClientPreservedState, bool]:
        """Reconcile a reconnecting client to current revision while preserving drafts/focus/pins."""
        with self._lock:
            if callback is not None:
                self._subscribers[client_id] = callback
            state = self._clients.get(client_id) or ClientPreservedState(client_id=client_id)
            prior_rev = state.last_revision if last_revision is None else last_revision
            snapshot = self.list_plugins(source=state.source_filter, query=state.search_query)
            visible_ids = {item.id for item in snapshot.items}
            focused_plugin = state.focused_plugin_id
            if focused_plugin is not None and focused_plugin not in visible_ids:
                all_ids = {rec.id for rec in self._all_records()[0]}
                if focused_plugin not in all_ids:
                    focused_plugin = snapshot.items[0].id if snapshot.items else None
            reconciled = replace(state, focused_plugin_id=focused_plugin, last_revision=self._revision)
            self._clients[client_id] = reconciled
            return snapshot, reconciled, prior_rev != self._revision

    def register_active_job(self, job: ActiveJob) -> None:
        with self._lock:
            self._active_jobs[job.job_id] = job

    def clear_active_job(self, job_id: str) -> None:
        with self._lock:
            self._active_jobs.pop(job_id, None)

    # ------------------------------------------------------------------
    # Unified projection: list, search, filter, inspect, tool availability
    # ------------------------------------------------------------------

    def _service_state(self, plugin_id: str) -> ServiceLifecycleState | None:
        return None if self.service_registry is None else self.service_registry.find_state(plugin_id)

    def _all_records(
        self, *, agent_facing: bool | None = None
    ) -> tuple[tuple[PluginRecord, ...], RegistryContext, str]:
        ctx = self._effective_context()
        listed = plugin_registry.list_plugins(ctx, include_unavailable=True, agent_facing=agent_facing)
        by_id: dict[str, PluginRecord] = {rec.id: rec for rec in listed.plugins}

        if self.package_manager is not None:
            user, project, session, diagnostics, files = load_layer_configs(ctx)
            layers = Layers(user, project, session, tuple(diagnostics), tuple(files))
            for installed in self.package_manager.list_installed():
                existing_rec = by_id.get(installed.plugin_id)
                if existing_rec is not None and existing_rec.identity.origin is PluginOrigin.BUILT_IN:
                    continue
                rec = project_installed_package(
                    installed,
                    layers,
                    enabled_override=self._managed_enabled.get(installed.plugin_id),
                )
                by_id[rec.id] = rec

        if self.services is not None:
            # Another client can change the store; the page shows what is true now.
            self.services.reconcile()
            for plugin_id, rec in by_id.items():
                blocked = self.services.blocked(plugin_id)
                if blocked is not None:
                    by_id[plugin_id] = block_record(rec, blocked)

        if (installs := installs_of(ctx)) is not None:
            for plugin_id, rec in by_id.items():
                if rec.readiness is ReadinessState.AWAITING_ENVIRONMENT and (code := installs.waits_for(plugin_id)):
                    by_id[plugin_id] = replace(rec, refusal_reason=code)

        return tuple(by_id[pid] for pid in sorted(by_id)), ctx, listed.edition.value

    def _is_removable(self, record: PluginRecord) -> bool:
        if record.identity.origin is PluginOrigin.BUILT_IN:
            return False
        if self.package_manager is not None and self.package_manager.get_installed(record.id) is not None:
            return True
        return record.identity.packaging in _REMOVABLE_PACKAGINGS

    def _collect_active_jobs(self, plugin_ids: set[str] | None = None) -> tuple[ActiveJob, ...]:
        jobs: dict[str, ActiveJob] = dict(self._active_jobs)
        if self._active_jobs_provider is not None:
            for job in self._active_jobs_provider():
                jobs[job.job_id] = job
        if self.service_registry is not None:
            for receipt in self.service_registry.in_flight:
                jobs.setdefault(
                    receipt.receipt_id,
                    ActiveJob(
                        job_id=receipt.receipt_id,
                        plugin_id=receipt.plugin_id,
                        operation=receipt.operation,
                        role="service",
                        state=receipt.outcome.value,
                    ),
                )
        filtered = [job for job in jobs.values() if plugin_ids is None or job.plugin_id in plugin_ids]
        return tuple(sorted(filtered, key=lambda j: (j.plugin_id, j.job_id)))

    def _matches_query(self, record: PluginRecord, item: PluginListItem, query: str) -> bool:
        needle = query.strip().lower()
        if not needle:
            return True
        haystacks: list[str] = [
            record.id,
            record.identity.version,
            record.identity.origin.value,
            record.identity.packaging.value,
            record.effective_scope.value,
            item.status_badge.value,
            *(bucket.value for bucket in item.source_buckets),
            *record.roles,
            *record.permissions,
            *(cap.id for cap in record.capabilities),
            *(cap.kind.value for cap in record.capabilities),
            *(dep.target for dep in record.dependencies),
        ]
        if record.refusal_reason:
            haystacks.append(record.refusal_reason)
        if record.last_error is not None:
            haystacks.extend([record.last_error.code, record.last_error.cause, record.last_error.detail or ""])
        return any(needle in text.lower() for text in haystacks)

    def list_plugins(
        self,
        *,
        source: PluginSourceFilter | str = PluginSourceFilter.ALL,
        query: str = "",
        experimental: bool | None = None,
        capability: CapabilityKind | None = None,
        include_unavailable: bool = True,
        agent_facing: bool | None = None,
    ) -> PluginsSnapshot:
        """Search and filter plugins across all sources (`bundled`, `local`, `user`, `project`, `community`, `mcp`)."""
        source_filter = _parse_source_filter(source)
        whole = include_unavailable and experimental is None and capability is None and agent_facing is None
        with self._lock:
            # Taken before the read: a change made during it is seen at the next look.
            stamp = self._stored.stamp() if whole and self._told is None else None
            records, ctx, edition = self._all_records(agent_facing=agent_facing)
            counts: dict[str, int] = {bucket.value: 0 for bucket in PluginSourceFilter}
            all_items: list[tuple[PluginRecord, PluginListItem]] = []

            for rec in records:
                if not include_unavailable and rec.eligibility is not EligibilityState.ELIGIBLE:
                    continue
                shown = self.access.shown(rec.id)
                if experimental is not None and experimental is not (
                    rec.identity.experimental or shown[0] is not Channel.STANDARD
                ):
                    continue
                if capability is not None and not any(c.kind is capability for c in rec.capabilities):
                    continue
                extra_errs = (
                    sum(1 for f in self.service_registry.faults if f.plugin_id == rec.id)
                    if self.service_registry is not None
                    else 0
                )
                item = build_list_item(
                    rec,
                    service_state=self._service_state(rec.id),
                    can_remove=self._is_removable(rec),
                    extra_error_count=extra_errs,
                    revoked=rec.refusal_reason == ACCESS_REVOKED,
                    shown=shown,
                )
                counts[PluginSourceFilter.ALL.value] += 1
                for bucket in item.source_buckets:
                    counts[bucket.value] += 1
                all_items.append((rec, item))

            if stamp is not None:
                self._told = Listed(stamp, {item.id: item for _, item in all_items}, stored_settings(ctx))
            filtered = [
                item
                for rec, item in all_items
                if (source_filter is PluginSourceFilter.ALL or source_filter in item.source_buckets)
                and self._matches_query(rec, item, query)
            ]
            return PluginsSnapshot(
                revision=self._revision,
                edition=edition,
                actor_role=ctx.actor_role,
                items=tuple(filtered),
                counts_by_source=MappingProxyType(counts),
                total_count=counts[PluginSourceFilter.ALL.value],
                source_filter=source_filter,
                query=query,
            )

    def _dependents_map(self, records: Sequence[PluginRecord]) -> dict[str, list[tuple[str, bool]]]:
        dependents: dict[str, dict[str, bool]] = {}
        for rec in records:
            for dep in rec.dependencies:
                req = not dep.optional
                bucket = dependents.setdefault(dep.target, {})
                bucket[rec.id] = bucket.get(rec.id, False) or req
        if self.service_registry is not None:
            for binding in self.service_registry.bindings:
                bucket = dependents.setdefault(binding.provider_id, {})
                bucket[binding.consumer_id] = bucket.get(binding.consumer_id, False) or binding.required
        return {provider: sorted(deps.items(), key=lambda pair: pair[0]) for provider, deps in dependents.items()}

    def _transitive_dependents(self, records: Sequence[PluginRecord], plugin_id: str) -> list[tuple[str, bool]]:
        dep_map = self._dependents_map(records)
        visited: dict[str, bool] = {}
        queue: list[tuple[str, bool]] = [(plugin_id, True)]
        while queue:
            current, path_req = queue.pop(0)
            for consumer_id, edge_req in dep_map.get(current, ()):
                eff_req = path_req and edge_req
                prev = visited.get(consumer_id)
                if prev is None or (eff_req and not prev):
                    visited[consumer_id] = eff_req
                    queue.append((consumer_id, eff_req))
        return sorted(visited.items(), key=lambda pair: pair[0])

    def inspect_plugin(
        self,
        plugin_id: str,
        *,
        role: str | None = None,
        agent_facing: bool | None = None,
    ) -> PluginDetailView:
        """Inspect contributions, dependencies, role access, settings/conflicts, activity, errors, and tool reasons."""
        with self._lock:
            records, ctx, _ = self._all_records(agent_facing=agent_facing)
            record = next((rec for rec in records if rec.id == plugin_id), None)
            if record is None:
                raise PluginNotFoundError(plugin_id)

            strip = ctx.is_agent_facing if agent_facing is None else agent_facing
            inspect_role = role or ctx.actor_role
            try:
                reg_detail = plugin_registry.inspect_plugin(ctx, plugin_id, agent_facing=strip)
                perms = reg_detail.permissions
                test_report = reg_detail.test_report
                attempts = reg_detail.activity.entries
                active_sources = reg_detail.activity.active_sources
            except PluginNotFoundError:
                perms = plugin_registry._build_permissions(record, agent_facing=strip)
                attempts, active_sources = (), ()
                test_report = None

            grouped: dict[str, list[CapabilityDescriptor]] = {}
            for cap in record.capabilities:
                grouped.setdefault(cap.kind.value, []).append(cap)
            dependents = tuple(dep_id for dep_id, _ in self._transitive_dependents(records, plugin_id))
            served = core_access(Path(ctx.workspace), record.id, plugin_registry._effective_edition(ctx))
            role_access = compute_role_access(record, enforcer=self.permission_enforcer, core=served)
            tool_avail = compute_tool_availability(
                record, role=inspect_role, enforcer=self.permission_enforcer, service_registry=self.service_registry, core=served
            )
            rec_errors = collect_recoverable_errors(
                record, service_registry=self.service_registry, enforcer=self.permission_enforcer
            )
            if self.roles is not None and not strip:
                self.roles.reconcile()
                rec_errors += held_role_errors(self.roles.held, plugin_id)
            receipts = (
                tuple(
                    {
                        "receipt_id": dec.receipt_id,
                        "dispatch_id": dec.dispatch_id,
                        "channel": dec.channel.value,
                        "allowed": dec.allowed,
                        "code": dec.code.value,
                        "role": dec.role,
                        "action": dec.action,
                        "detail": dec.detail,
                        "external_effect_executed": dec.external_effect_executed,
                        "charged_usd_micros": dec.charged_usd_micros,
                    }
                    for dec in self.permission_enforcer.receipts[-25:]
                    if dec.package_id == plugin_id
                )
                if self.permission_enforcer is not None
                else ()
            )
            jobs = self._collect_active_jobs({plugin_id, *dependents})
            item = build_list_item(
                record,
                service_state=self._service_state(plugin_id),
                can_remove=self._is_removable(record),
                extra_error_count=max(0, len(rec_errors) - (1 if record.last_error else 0)),
                revoked=record.refusal_reason == ACCESS_REVOKED,
                shown=self.access.shown(plugin_id),
            )
            return PluginDetailView(
                item=item,
                record=record,
                contributions=MappingProxyType({k: tuple(v) for k, v in sorted(grouped.items())}),
                provider_capabilities=record.provider_capabilities,
                dependencies=record.dependencies,
                dependents=dependents,
                role_access=role_access,
                permissions=perms,
                effective_config=record.effective_config,
                declared_activation=record.declared_activation.value,
                activation_preference=record.activation_preference,
                recent_attempts=attempts,
                decision_receipts=receipts,
                active_sources=active_sources,
                recoverable_errors=rec_errors,
                tool_availability=tool_avail,
                active_jobs=jobs,
                test_report=test_report,
                last_error=record.last_error,
                undo_version=undo_version(self.package_manager, plugin_id),
                approval_note=EARLIER_APPROVAL_WORDS if record.owner_metadata.get("earlier_approval") is True else None,
            )

    def tool_availability(self, plugin_id: str, *, role: str = "owner") -> tuple[ToolAvailability, ...]:
        return self.inspect_plugin(plugin_id, role=role).tool_availability

    # ------------------------------------------------------------------
    # Pre-commit blast-radius previews & confirmed mutations
    # ------------------------------------------------------------------

    def preview_mutation(
        self,
        action: PluginMutationAction | str,
        plugin_id: str,
        *,
        params: Mapping[str, Any] | None = None,
    ) -> BlastRadiusPreview:
        """Compute exact blast-radius preview (roles, dependents, active jobs) BEFORE committing."""
        act = _parse_mutation_action(action)
        args = dict(params or {})
        with self._lock:
            records, ctx, _ = self._all_records(agent_facing=False)
            if ctx.is_agent_facing:
                raise PluginsUiError("owner_required", "preview", "owner authority required for plugin mutations")
            preview = build_blast_radius_preview(self, act, plugin_id, args, records, ctx)
            self._pending_previews[preview.preview_id] = (preview, args)
            return preview

    def pending_previews(self) -> tuple[BlastRadiusPreview, ...]:
        """Previews not yet confirmed or declined, oldest first."""
        with self._lock:
            return tuple(preview for preview, _args in self._pending_previews.values())

    def _settle_previews_locked(self, digest: str) -> None:
        """The change behind DIGEST is made or declined: no preview of it may be confirmed again."""
        for preview_id, (preview, _args) in tuple(self._pending_previews.items()):
            if preview.confirmation_digest == digest:
                del self._pending_previews[preview_id]

    def decline_mutation(
        self,
        preview_id: str,
        *,
        reason: str = "owner_declined",
    ) -> dict[str, Any]:
        """Decline and discard a pending preview without mutating plugin state."""
        with self._lock:
            entry = self._pending_previews.get(preview_id)
            if entry is None:
                raise PluginsUiError("preview_not_found", "decline", f"unknown preview_id {preview_id!r}")
            preview, _args = entry
            self._settle_previews_locked(preview.confirmation_digest)
            return {
                "preview_id": preview.preview_id,
                "plugin_id": preview.plugin_id,
                "action": preview.action.value,
                "status": "declined",
                "reason": reason,
                "revision": self._revision,
            }

    def commit_mutation(
        self,
        preview_id: str,
        *,
        confirmation_digest: str,
        confirm: bool = True,
        source_client: str = "owner",
        trust_decision: TrustDecision | None = None,
    ) -> MutationCommitResult:
        """Commit a previously previewed mutation; fail closed if unconfirmed, blocked, or stale."""
        if not confirm:
            raise PluginsUiError("mutation_not_confirmed", "commit", "explicit confirmation is required")
        with self._lock:
            entry = self._pending_previews.get(preview_id)
            if entry is None:
                raise PluginsUiError("preview_not_found", "commit", f"unknown preview_id {preview_id!r}")
            preview, args = entry
            if not hmac.compare_digest(preview.confirmation_digest, str(confirmation_digest)):
                raise PluginsUiError("preview_digest_mismatch", "commit", "confirmation digest mismatch")
            if preview.blocked:
                raise PluginsUiError("mutation_blocked", "commit", preview.blocker_reason or "mutation is blocked")
            records, ctx, _ = self._all_records(agent_facing=False)
            fresh = build_blast_radius_preview(self, preview.action, preview.plugin_id, args, records, ctx)
            if not hmac.compare_digest(fresh.confirmation_digest, preview.confirmation_digest):
                self._settle_previews_locked(preview.confirmation_digest)
                raise PluginsUiError("preview_stale", "commit", "plugin state changed since preview; re-preview required")

            target = str(Path(ctx.workspace).resolve())
            prepared = prepare_withdrawal(ctx.client, preview.action, preview.plugin_id, args, target)
            status, enabled, effect_id, receipt = execute_plugin_mutation(
                self, preview, args, ctx, trust_decision=trust_decision
            )
            if access_withdrawn(preview.action, preview.plugin_id, status, enabled, args, self.package_manager):
                notify_withdrawn_access(
                    ctx.client, preview.plugin_id, receipt, workspace=target, prepared=prepared
                )
            if self.services is not None:
                change = self.services.reconcile()
                receipt["services_stopped"] = list(change.stopped)
                receipt["services_started"] = list(change.started)
                receipt["services_blocked"] = [entry.plugin_id for entry in change.blocked]
            if self.roles is not None:
                roster = self.roles.reconcile()
                receipt["roles_added"] = list(roster.added)
                receipt["roles_removed"] = list(roster.removed)
                receipt["roles_held"] = [f"{role.name}: {role.code.value}: {role.detail}" for role in roster.held]
            self._settle_previews_locked(preview.confirmation_digest)
            self._told = None
            event = self._tell_locked(preview.plugin_id, preview.action, self.list_plugins(), source_client)
            return MutationCommitResult(
                revision=self._revision,
                action=preview.action,
                plugin_id=preview.plugin_id,
                status=status,
                enabled=enabled,
                effect_id=effect_id,
                receipt=MappingProxyType(receipt),
                event=event,
            )

    def install_ended(self, plugin_id: str) -> None:
        """Tell the clients what became of an install that ran beside its request."""
        with self._lock:
            self._told = None
            self._tell_locked(plugin_id, PluginMutationAction.ENABLE, self.list_plugins(), OTHER_PROCESS)

    def look_again(self) -> bool:
        """Tell the clients what another process changed since they were last told. True if anything."""
        with self._lock:
            told, stamp = self._told, self._stored.stamp()
            if told is not None and stamp == told.stamp:
                return False
            if self._config_writer is None:
                # This process's own answers are on disk too, and the disk may have moved on.
                self._managed_enabled.clear()
            self._told = None
            snapshot = self.list_plugins()
            if told is None or self._told is None:
                return False
            changes = changes_between(told, self._told)
            for change in changes:
                self._tell_locked(change.plugin_id, change.action, snapshot, OTHER_PROCESS)
            return bool(changes)

    def _tell_locked(
        self, plugin_id: str, action: PluginMutationAction, snapshot: PluginsSnapshot, source_client: str
    ) -> PluginsChangedEvent:
        self._revision += 1
        event = PluginsChangedEvent(
            revision=self._revision,
            plugin_id=plugin_id,
            action=action,
            snapshot=replace(snapshot, revision=self._revision),
            timestamp_s=time.time(),
            source_client=source_client,
        )
        self._notify_subscribers_locked(event)
        return event

    def _notify_subscribers_locked(self, event: PluginsChangedEvent) -> None:
        all_ids = {item.id for item in event.snapshot.items}
        for cid, callback in list(self._subscribers.items()):
            state = self._clients.get(cid)
            if state is not None:
                focused = state.focused_plugin_id
                if focused is not None and focused not in all_ids:
                    focused = event.snapshot.items[0].id if event.snapshot.items else None
                self._clients[cid] = replace(state, focused_plugin_id=focused, last_revision=event.revision)
            callback(event)
