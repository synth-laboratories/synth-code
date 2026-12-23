"""Blast-radius preview computation and mutation execution for PluginsUIController (SUB-595)."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from synth_code_plugins._sdk.backend_environment import PUBLIC_PACKS
from synth_code_plugins._sdk.backend_process import BackendRefused

from .. import plugin_registry
from ..default_pack_seals import bootstrap_again
from ..labels import refusal_words
from ..plugin_config import ConfigLayer, resolve_layered_config
from ..plugin_discovery import hash_directory_metadata, load_layer_configs
from ..plugin_envs import plugins_root
from ..plugin_packages import AWAITS_OWNER
from ..plugin_registry_types import (
    ActivationPreference,
    PackagingKind,
    PluginNotFoundError,
    PluginRecord,
    PluginRegistryError,
    ReadinessState,
    RegistryContext,
)
from ..plugin_runtime.permissions import (
    BudgetLimit,
    ComputeExposure,
    ConsentPreview,
    GrantBinding,
    NetworkPolicy,
    PermissionScope,
    RuntimeGrant,
    build_consent_preview,
)
from ..plugin_sdk.approvals import NOT_APPROVED_WORDS, approves
from ..plugin_sdk.bundle_models import (
    GrantDiff,
    InstalledPackageRecord,
    PackageError,
    TrustDecision,
)
from ..plugin_sdk.contracts import Capability, ComputeMode, WorkspaceAccess
from ..side_agents_preference import default_preference_state_dir
from . import plain_words
from ._blockers import disable_blocker, enable_blocker
from ._package_undo import preview_undo, undo_package
from ._projections import atomic_write_toml_table, canonical_digest, granted_changes, remove_toml_table
from .models import (
    PENDING_APPROVAL,
    ActiveJobImpact,
    BlastRadiusPreview,
    DependentImpact,
    PluginMutationAction,
    PluginsUiError,
    RoleImpact,
)
from .package_review import PackageReview, review_package

if TYPE_CHECKING:
    from ..companion.pack_installs import PackInstalls
    from ..companion.storage import Local
    from .controller import PluginsUIController

__all__ = (
    "build_blast_radius_preview",
    "build_permission_scope",
    "execute_plugin_mutation",
    "installs_of",
    "matching_active_grants",
)

LOCAL_INDEX_ID = "local-index"


def build_permission_scope(ctx: RegistryContext, args: Mapping[str, Any]) -> PermissionScope:
    read_roots = frozenset(str(p) for p in args.get("read_roots", (str(ctx.workspace),)))
    write_roots = frozenset(str(p) for p in args.get("write_roots", ()))
    net_enabled = bool(args.get("network_enabled", False))
    allowed_hosts = frozenset(str(h) for h in args.get("allowed_hosts", ())) if net_enabled else frozenset()
    return PermissionScope(
        read_roots=read_roots,
        write_roots=write_roots,
        network=NetworkPolicy(enabled=net_enabled, allowed_hosts=allowed_hosts),
        secret_refs=frozenset(str(s) for s in args.get("secret_refs", ())),
        tools=frozenset(str(t) for t in args.get("tools", ())),
        message_recipients=frozenset(str(r) for r in args.get("message_recipients", ())),
        compute=ComputeExposure(
            enabled=bool(args.get("compute_enabled", False)),
            max_concurrent_jobs=int(args.get("max_concurrent_jobs", 0)),
        ),
        budget=BudgetLimit(max_spend_usd_micros=int(args.get("max_spend_usd_micros", 0))),
    )


def matching_active_grants(
    ctrl: PluginsUIController,
    plugin_id: str,
    *,
    grant_id: str | None = None,
    role: str | None = None,
) -> list[RuntimeGrant]:
    enforcer = ctrl.permission_enforcer
    if enforcer is None:
        return []
    matched: list[RuntimeGrant] = []
    for gid, grant in enforcer._grants.items():
        if gid in enforcer._revoked_grants or grant.binding.package_id != plugin_id:
            continue
        if grant_id is not None and gid != grant_id:
            continue
        if role is not None and grant.binding.role != role:
            continue
        matched.append(grant)
    return matched


def _package_access(ctrl: PluginsUIController, plugin_id: str) -> tuple[str, ...]:
    """The capabilities an installed package's owner approval still grants (`workspace_read`)."""
    installed = None if ctrl.package_manager is None else ctrl.package_manager.get_installed(plugin_id)
    trust = None if installed is None else installed.trust_decision
    if installed is None or trust is None or not trust.approved:
        return ()
    return tuple(sorted(c.value for c in installed.approved_grants))


def _first_request(asks: GrantDiff) -> tuple[str, ...]:
    """What a package that has no approval here yet asks for."""
    workspace, compute = asks.workspace_access_after, asks.compute_mode_after
    return (
        *(f"+capability:{name}" for name in sorted(item.value for item in asks.added_capabilities)),
        *((f"workspace:{workspace.value}",) if workspace is not WorkspaceAccess.NONE else ()),
        *(("network:enabled",) if asks.network_after else ()),
        *((f"compute:{compute.value}",) if compute is not ComputeMode.DISABLED else ()),
    )


def _approve_shown(ctrl: PluginsUIController, plugin_id: str, shown: str | None) -> None:
    """Approve a package that lies here without this person's approval, as the preview showed it."""
    store = ctrl.package_manager
    installed = None if store is None else store.get_installed(plugin_id)
    if store is None or installed is None or approves(installed):
        return
    try:
        wanted = store.verify_installed(plugin_id).metadata
        if wanted.content_digest != shown:
            raise PluginsUiError("preview_stale", "commit", "the package changed since the preview")
        store.approve_installed(plugin_id, TrustDecision(
            approved=True, expected_digest=wanted.content_digest,
            approved_capabilities=wanted.requested_grants.capabilities, reviewer="owner",
        ))
    except PackageError as exc:
        raise PluginsUiError(exc.code.value, "commit", exc.detail) from exc
    if ctrl.permission_enforcer is not None:
        ctrl.permission_enforcer.set_active_package_revision(plugin_id, wanted.content_digest)


def _prior_grant_for(ctrl: PluginsUIController, binding: GrantBinding) -> RuntimeGrant | None:
    if ctrl.permission_enforcer is None:
        return None
    return ctrl.permission_enforcer._find_prior_grant(binding)


def _index_store(ctx: RegistryContext) -> Local:
    if ctx.local is None:
        raise PluginsUiError("local_context_required", "preview", "missing_local_store")
    return ctx.local


def _show_local_index(ctx: RegistryContext) -> dict[str, Any] | str:
    """What turning the Local Index on would read, or the code of the reason it cannot."""
    from synth_code_plugins.hillclimb.local_index import IndexRefused

    from ..companion.index_setup import IndexSetupRefused, preview

    if ctx.local is None:
        return "client_required"
    try:
        return preview(ctx.local, {})
    except (IndexSetupRefused, IndexRefused) as refused:
        return refused.code


def build_blast_radius_preview(
    ctrl: PluginsUIController,
    action: PluginMutationAction,
    plugin_id: str,
    args: dict[str, Any],
    records: tuple[PluginRecord, ...],
    ctx: RegistryContext,
) -> BlastRadiusPreview:
    by_id = {rec.id: rec for rec in records}
    record = by_id.get(plugin_id)
    affected_roles: list[RoleImpact] = []
    dep_impacts: list[DependentImpact] = []
    job_impacts: list[ActiveJobImpact] = []
    perm_changes: list[str] = []
    cfg_changes: list[str] = []
    blocked = False
    blocker_reason: str | None = None
    consent_digest: str | None = None
    current_rev = record.identity.revision if record is not None else None
    candidate_rev = current_rev
    resolved_plugin_id = plugin_id
    review: PackageReview | None = None

    if action is PluginMutationAction.INSTALL_LOCAL:
        raw_source = args.get("source")
        if not raw_source:
            raise PluginsUiError("install_source_required", "preview", "source path is required")
        source_path = Path(str(raw_source)).expanduser().resolve()
        if not source_path.exists():
            raise PluginsUiError("install_source_missing", "preview", f"path not found: {source_path}")
        if ctrl.package_manager is not None:
            try:
                inst = ctrl.package_manager.preview_install(
                    source_path, registry=ctrl.private_registry, expected_digest=args.get("expected_digest")
                )
                prior = ctrl.package_manager.get_installed(inst.plugin_id)
                review = review_package(source_path, None if prior is None else Path(prior.install_dir))
            except PackageError as exc:
                blocked, blocker_reason = True, f"{exc.code.value}: {exc.detail}"
            else:
                resolved_plugin_id = inst.plugin_id
                candidate_rev = inst.content_digest
                current_rev = inst.previous_digest
                is_upgrade = inst.previous_version is not None
                if is_upgrade:
                    impact = "widening_review" if inst.grant_diff.widens_grants else "upgrade_review"
                    affected_roles.append(
                        RoleImpact("owner", impact, f"upgrade {resolved_plugin_id} {inst.previous_version}->{inst.version}")
                    )
                    cfg_changes.append(f"version:{inst.previous_version}->{inst.version}")
                    if inst.grant_diff.widens_grants:
                        perm_changes.append("widening_review_required")
                else:
                    affected_roles.append(RoleImpact("owner", "grant_review", f"install {resolved_plugin_id}@{inst.version}"))
                for dep in inst.resolved_dependencies:
                    status = "satisfied" if dep.satisfied else "missing"
                    dep_impacts.append(DependentImpact(dep.package_id, not dep.optional, status, f"requires {dep.version_range}"))
                    if not dep.satisfied and not dep.optional:
                        blocked, blocker_reason = True, f"dependency_missing:{dep.package_id}"
                if is_upgrade:
                    perm_changes.extend(f"+capability:{cap}" for cap in sorted(c.value for c in inst.grant_diff.added_capabilities))
                    if inst.grant_diff.workspace_access_after != inst.grant_diff.workspace_access_before:
                        perm_changes.append(
                            f"workspace:{inst.grant_diff.workspace_access_before.value}->{inst.grant_diff.workspace_access_after.value}"
                        )
                    if inst.grant_diff.network_after and not inst.grant_diff.network_before:
                        perm_changes.append("network:enabled")
                    if inst.grant_diff.compute_mode_after != inst.grant_diff.compute_mode_before:
                        perm_changes.append(
                            f"compute:{inst.grant_diff.compute_mode_before.value}->{inst.grant_diff.compute_mode_after.value}"
                        )
                else:
                    perm_changes.extend(_first_request(inst.grant_diff))
        elif not (source_path / "plugin.toml").is_file():
            blocked, blocker_reason = True, "plugin_manifest_missing"
        else:
            candidate_rev = hash_directory_metadata(source_path)
            affected_roles.append(RoleImpact("owner", "install", f"install local directory {source_path.name}"))
            perm_changes.append("local_plugin:project_scope")
    else:
        if record is None:
            raise PluginNotFoundError(plugin_id)
        dependents = ctrl._transitive_dependents(records, plugin_id)
        live_jobs = ctrl._collect_active_jobs({plugin_id, *(pid for pid, _ in dependents)})

        if action is PluginMutationAction.ENABLE:
            blocker_reason = enable_blocker(ctrl, record)
            if blocker_reason is None and record.refusal_reason in AWAITS_OWNER and ctrl.package_manager is not None:
                # The exact bytes that are approved with the switch, and what they ask for.
                folder = Path(str(record.owner_metadata["install_dir"]))
                try:
                    wanted = ctrl.package_manager.preview_install(folder, expected_digest=current_rev)
                    review = review_package(folder, None)
                except PackageError as exc:
                    blocker_reason = f"{exc.code.value}: {exc.detail}"
                else:
                    candidate_rev = wanted.content_digest
                    affected_roles.append(RoleImpact("owner", "grant_review", NOT_APPROVED_WORDS))
                    perm_changes.extend(_first_request(wanted.grant_diff))
            if blocker_reason is None and record.identity.packaging is PackagingKind.LOCAL_INDEX:
                shown = _show_local_index(ctx)
                if isinstance(shown, str):
                    blocker_reason = shown
                else:
                    candidate_rev = shown["confirmation"]
                    perm_changes.append(f"reads:{shown['path']}")
            blocked = blocker_reason is not None
            if not _waits_for_environment(record):  # Else it is on already, so nothing new is allowed.
                affected_roles.extend(RoleImpact(r, "gain_access", f"enable {plugin_id}") for r in record.roles)
                dep_impacts.extend(DependentImpact(d, req, "may_resume", f"depends on {plugin_id}") for d, req in dependents)
                perm_changes.extend(f"activate:{p}" for p in record.permissions)

        elif action is PluginMutationAction.DISABLE:
            blocker_reason = disable_blocker(ctrl, record)
            blocked = blocker_reason is not None
            affected_roles.extend(RoleImpact(r, "lose_access", f"disable {plugin_id}") for r in record.roles)
            for dep_id, req in dependents:
                dep_impacts.append(
                    DependentImpact(dep_id, req, "suspend" if req else "degrade_optional", f"{'required' if req else 'optional'} dependent")
                )
            for job in live_jobs:
                job_impacts.append(ActiveJobImpact(job.job_id, job.plugin_id, job.operation, job.state, "mark_in_doubt_or_cancel", job.subject))
            perm_changes.extend(f"suspend:{p}" for p in record.permissions)

        elif action is PluginMutationAction.REMOVE:
            if not ctrl._is_removable(record):
                blocked, blocker_reason = True, "plugin_not_removable"
            affected_roles.extend(RoleImpact(r, "revoke_access", f"remove {plugin_id}") for r in record.roles)
            for dep_id, req in dependents:
                dep_impacts.append(DependentImpact(dep_id, req, "unload" if req else "detach_optional", f"dependent of removed {plugin_id}"))
            for job in live_jobs:
                job_impacts.append(ActiveJobImpact(job.job_id, job.plugin_id, job.operation, job.state, "cancel_and_unload", job.subject))
            cfg_changes.append(f"user_data:{'preserve' if bool(args.get('preserve_user_data', True)) else 'delete'}")

        elif action is PluginMutationAction.UNDO:
            undo = preview_undo(ctrl.package_manager, plugin_id)
            blocked, blocker_reason, review = undo.blocker is not None, undo.blocker, undo.review
            candidate_rev = undo.revision
            perm_changes.extend(undo.permission_changes)
            cfg_changes.extend(undo.version_change)
            affected_roles.append(RoleImpact("owner", "upgrade_review", f"undo {plugin_id}"))

        elif action is PluginMutationAction.CONFIGURE:
            layer = ConfigLayer(str(args.get("layer", ConfigLayer.PROJECT.value)))
            raw_settings = args.get("settings")
            if not isinstance(raw_settings, Mapping) or not raw_settings:
                raise PluginsUiError("invalid_config_updates", "preview", "settings must be a non-empty mapping")
            user_map, project_map, session_map, _, _ = load_layer_configs(ctx)
            u_cfg, p_cfg, s_cfg = dict(user_map.get(plugin_id, {})), dict(project_map.get(plugin_id, {})), dict(session_map.get(plugin_id, {}))
            target_map = {ConfigLayer.USER: u_cfg, ConfigLayer.PROJECT: p_cfg, ConfigLayer.SESSION: s_cfg}.get(layer)
            if target_map is None:
                blocked, blocker_reason = True, "built_in_layer_immutable"
            else:
                target_map.update(dict(raw_settings))
                immutable = frozenset({"enabled"}) if not record.can_disable else frozenset()
                policy = {"network": False} if "network" not in record.permissions else None
                candidate = resolve_layered_config(
                    plugin_id,
                    built_in=dict(record.effective_config.values),
                    user=u_cfg,
                    project=p_cfg,
                    session=s_cfg,
                    immutable_keys=immutable,
                    policy_constraints=policy,
                )
                if not candidate.valid:
                    first = (candidate.unsupported_options + candidate.errors)[0]
                    blocked, blocker_reason = True, f"{first.code.value}: {first.detail}"
                for key in sorted(raw_settings):
                    before, after = record.effective_config.values.get(key), raw_settings[key]
                    cfg_changes.append(f"{key}:{plain_words.setting_value(before)}->{plain_words.setting_value(after)}")
                affected_roles.extend(RoleImpact(r, "config_updated", f"{layer.value} settings updated") for r in record.roles)
                job_impacts.extend(
                    ActiveJobImpact(j.job_id, j.plugin_id, j.operation, j.state, "next_dispatch_uses_new_config", j.subject)
                    for j in live_jobs
                )

        elif action is PluginMutationAction.GRANT_PERMISSION:
            target_role = str(args.get("role", "owner"))
            target_action = str(args.get("action_name", "invoke"))
            binding = GrantBinding(
                package_id=plugin_id,
                package_revision=current_rev or record.identity.version,
                project_root=str(ctx.workspace),
                role=target_role,
                session_id=str(args.get("session_id", ctrl._session_id)),
                action=target_action,
            )
            scope = build_permission_scope(ctx, args)
            prior_grant = _prior_grant_for(ctrl, binding)
            consent: ConsentPreview = build_consent_preview(binding, scope, previous=prior_grant)
            consent_digest = consent.preview_digest
            if record.refusal_reason in AWAITS_OWNER:
                # A role can use nothing of a package that its owner did not approve.
                blocked, blocker_reason = True, record.refusal_reason
            affected_roles.append(RoleImpact(target_role, "grant_permission", f"{target_action} ({consent.preview_digest[:10]})"))
            prior_scope = None if prior_grant is None else prior_grant.scope
            perm_changes.extend(granted_changes(target_action, scope, prior_scope, Path(ctx.workspace)))

        elif action is PluginMutationAction.REVOKE_PERMISSION:
            matched_grants = matching_active_grants(ctrl, plugin_id, grant_id=args.get("grant_id"), role=args.get("role"))
            # 10B: the read an enabled extension was approved for at install/enable is its package's
            # capability, not a runtime grant; revoke withdraws it too.
            package_access = _package_access(ctrl, plugin_id) if args.get("grant_id") is None else ()
            if not matched_grants and not package_access:
                blocked, blocker_reason = True, "no_matching_active_grant"
            for capability in package_access:
                affected_roles.append(RoleImpact("owner", "revoke_permission", f"revoke {capability}"))
                perm_changes.append(f"-capability:{capability}")
            for grant in matched_grants:
                affected_roles.append(RoleImpact(grant.binding.role, "revoke_permission", f"revoke {grant.grant_id}"))
                perm_changes.append(f"-grant:{grant.grant_id}:{grant.binding.action}")
            dep_impacts.extend(DependentImpact(d, req, "permission_narrowed", f"provider {plugin_id} grant revoked") for d, req in dependents)
            # qsb43: a read waiting on this access is refused at confirm; the preview lists it.
            job_impacts.extend(
                ActiveJobImpact(
                    j.job_id, j.plugin_id, j.operation, j.state,
                    "refuse_pending" if j.state == PENDING_APPROVAL else "deny_subsequent_dispatch", j.subject,
                )
                for j in live_jobs
            )

    digest_input = {
        "controller_revision": ctrl._revision,
        "action": action.value,
        "plugin_id": resolved_plugin_id,
        "current_revision": current_rev,
        "candidate_revision": candidate_rev,
        "roles": [r.to_dict() for r in affected_roles],
        "dependents": [d.to_dict() for d in dep_impacts],
        "jobs": [j.to_dict() for j in job_impacts],
        "permissions": perm_changes,
        "config": cfg_changes,
        "blocked": blocked,
        "blocker_reason": blocker_reason,
        "consent_digest": consent_digest,
    }
    return BlastRadiusPreview(
        preview_id=f"prv-{uuid.uuid4().hex[:12]}",
        confirmation_digest=canonical_digest(digest_input),
        action=action,
        plugin_id=resolved_plugin_id,
        current_revision=current_rev,
        candidate_revision=candidate_rev,
        affected_roles=tuple(affected_roles),
        dependent_plugins=tuple(dep_impacts),
        active_jobs=tuple(job_impacts),
        permission_changes=tuple(perm_changes),
        config_changes=tuple(cfg_changes),
        blocked=blocked,
        blocker_reason=blocker_reason,
        requires_confirmation=not blocked,
        consent_digest=consent_digest,
        summary_label=f"{action.value} {resolved_plugin_id}",
        review=review,
    )


def _is_on(ctrl: PluginsUIController, ctx: RegistryContext, plugin_id: str) -> bool:
    _, project_map, session_map, _, _ = load_layer_configs(ctx)
    configured = session_map.get(plugin_id, {}).get("enabled", project_map.get(plugin_id, {}).get("enabled", False))
    return bool(ctrl._managed_enabled.get(plugin_id, configured))


def _keep_on(
    ctrl: PluginsUIController, ctx: RegistryContext, installed: InstalledPackageRecord, *,
    was_enabled: bool, next_enabled: bool,
) -> None:
    """After the version changed: a package that may do more than before is off until enabled again."""
    ctrl._managed_enabled[installed.plugin_id] = next_enabled
    if was_enabled and not next_enabled and ctrl._config_writer is None and Path(ctx.workspace).is_dir():
        atomic_write_toml_table(Path(ctx.workspace) / ".synth" / "plugins.toml", installed.plugin_id, {"enabled": False})
    if ctrl.permission_enforcer is not None:
        ctrl.permission_enforcer.set_active_package_revision(installed.plugin_id, installed.content_digest)


def _waits_for_environment(record: PluginRecord) -> bool:
    """On and allowed, and only the environment of its program is missing."""
    return record.enabled and record.readiness is ReadinessState.AWAITING_ENVIRONMENT and record.id in PUBLIC_PACKS


def installs_of(ctx: RegistryContext) -> PackInstalls | None:
    """The installs that run beside the requests of the app. Without them a request waits for its install."""
    return getattr(ctx.local, "pack_installs", None)


def _prepare_again(
    ctrl: PluginsUIController, ctx: RegistryContext, record: PluginRecord
) -> tuple[str, bool, str | None, dict[str, Any]]:
    """Ask for the environment once more, as the start of the runtime did. It proposes and allows nothing."""
    pid, code, installs = record.id, None, installs_of(ctx)
    at_start = record.activation_preference is ActivationPreference.DEFAULT_ON
    state = Path(ctx.state_dir if ctx.state_dir is not None else ctx.client.state)
    if installs is not None:
        from ..companion.pack_installs import INSTALLING, StartPack
        from ..plugin_commands import ApprovedPack

        wanted = StartPack(pid, state) if at_start else ApprovedPack(pid, record.identity.revision)
        installs.again(wanted, lambda: ctrl.install_ended(pid))
        code = INSTALLING
    elif at_start:
        code = (bootstrap_again(state, pid, envs_root=ctx.envs_root) or {"code": "awaiting_environment"}).get("code")
    else:
        try:
            asked = plugin_registry.enable_plugin(ctx, pid)
            if not asked.enabled:
                return asked.status, False, asked.effect_id, dict(asked.receipt)
        except BackendRefused as refusal:
            code = refusal.code
    if code is None:
        return "active", True, None, {"plugin_id": pid, "enabled": True}
    return "awaiting_environment", True, None, {"plugin_id": pid, "enabled": True, "waits_for": refusal_words(code)}


def execute_plugin_mutation(
    ctrl: PluginsUIController,
    preview: BlastRadiusPreview,
    args: dict[str, Any],
    ctx: RegistryContext,
    *,
    trust_decision: TrustDecision | None,
) -> tuple[str, bool, str | None, dict[str, Any]]:
    action = preview.action
    pid = preview.plugin_id

    if action is PluginMutationAction.ENABLE:
        if ctrl.package_manager is not None and ctrl.package_manager.get_installed(pid) is not None:
            _approve_shown(ctrl, pid, preview.candidate_revision)
            ctrl._managed_enabled[pid] = True
            if ctrl._config_writer is None and Path(ctx.workspace).is_dir():
                atomic_write_toml_table(Path(ctx.workspace) / ".synth" / "plugins.toml", pid, {"enabled": True})
            if ctrl.service_registry is not None and ctrl._service_state(pid) is not None:
                ctrl.service_registry.restore_provider(pid)
            return "active", True, None, {"plugin_id": pid, "enabled": True}
        if pid == LOCAL_INDEX_ID:
            from ..companion.index_setup import enable_shown

            return "active", True, None, enable_shown(_index_store(ctx), preview.candidate_revision)
        try:
            ctrl.access.require(pid, "activate")
        except BackendRefused as exc:
            raise PluginsUiError(exc.code, exc.stage, exc.cause) from exc
        record = plugin_registry.inspect_plugin(ctx, pid, agent_facing=False).plugin
        if _waits_for_environment(record):
            return _prepare_again(ctrl, ctx, record)
        try:
            res = plugin_registry.enable_plugin(ctx, pid)
        except PluginRegistryError as exc:
            raise PluginsUiError(exc.code, exc.stage, exc.detail or exc.cause) from exc
        if ctrl.service_registry is not None and ctrl._service_state(pid) is not None:
            ctrl.service_registry.restore_provider(pid)
        return res.status, res.enabled, res.effect_id, dict(res.receipt)

    if action is PluginMutationAction.DISABLE:
        unload_info: dict[str, Any] = {}
        if ctrl.service_registry is not None and ctrl._service_state(pid) is not None:
            unload = ctrl.service_registry.unload_provider(pid)
            unload_info = {
                "disposed_plugins": list(unload.disposed_plugins_order),
                "suspended_plugins": list(unload.suspended_plugins),
                "in_doubt_effects": list(unload.in_doubt_effects),
            }
        if ctrl.package_manager is not None and ctrl.package_manager.get_installed(pid) is not None:
            ctrl._managed_enabled[pid] = False
            if ctrl._config_writer is None and Path(ctx.workspace).is_dir():
                atomic_write_toml_table(Path(ctx.workspace) / ".synth" / "plugins.toml", pid, {"enabled": False})
            return "disabled", False, None, {"plugin_id": pid, "enabled": False, **unload_info}
        try:
            res = plugin_registry.disable_plugin(ctx, pid)
        except PluginRegistryError as exc:
            raise PluginsUiError(exc.code, exc.stage, exc.detail or exc.cause) from exc
        return res.status, res.enabled, res.effect_id, {**dict(res.receipt), **unload_info}

    if action is PluginMutationAction.CONFIGURE:
        layer = ConfigLayer(str(args.get("layer", ConfigLayer.PROJECT.value)))
        settings = dict(args["settings"])
        if ctrl._config_writer is not None:
            ctrl._config_writer(pid, layer, settings)
        elif layer is ConfigLayer.SESSION:
            ctrl._session_config_overrides.setdefault(pid, {}).update(settings)
        elif layer is ConfigLayer.PROJECT:
            atomic_write_toml_table(Path(ctx.workspace) / ".synth" / "plugins.toml", pid, settings)
        elif layer is ConfigLayer.USER:
            user_root = Path(ctx.user_state_dir) if ctx.user_state_dir is not None else default_preference_state_dir()
            atomic_write_toml_table(user_root / "plugins.toml", pid, settings)
        return "configured", bool(settings.get("enabled", True)), None, {
            "plugin_id": pid,
            "layer": layer.value,
            "settings": settings,
        }

    if action is PluginMutationAction.GRANT_PERMISSION:
        if ctrl.permission_enforcer is None:
            raise PluginsUiError("permission_enforcer_unavailable", "commit", "runtime PermissionEnforcer not configured")
        target_role = str(args.get("role", "owner"))
        target_action = str(args.get("action_name", "invoke"))
        binding = GrantBinding(
            package_id=pid,
            package_revision=preview.current_revision or "0.0.0",
            project_root=str(ctx.workspace),
            role=target_role,
            session_id=str(args.get("session_id", ctrl._session_id)),
            action=target_action,
        )
        scope = build_permission_scope(ctx, args)
        consent = build_consent_preview(binding, scope, previous=_prior_grant_for(ctrl, binding))
        grant_id = str(args.get("grant_id") or f"grt-{uuid.uuid4().hex[:12]}")
        grant = RuntimeGrant(
            grant_id=grant_id,
            binding=binding,
            scope=scope,
            consent_digest=consent.preview_digest,
            approved_by="owner",
        )
        ctrl.permission_enforcer.register_grant(grant, preview=consent, re_reviewed=True)
        return "granted", True, grant_id, {
            "grant_id": grant_id,
            "role": target_role,
            "action": target_action,
            "consent_digest": consent.preview_digest,
        }

    if action is PluginMutationAction.REVOKE_PERMISSION:
        if ctrl.permission_enforcer is None and not _package_access(ctrl, pid):
            raise PluginsUiError("permission_enforcer_unavailable", "commit", "runtime PermissionEnforcer not configured")
        matched = matching_active_grants(ctrl, pid, grant_id=args.get("grant_id"), role=args.get("role"))
        reason = str(args.get("reason", "owner_revoked"))
        revoked_ids: list[str] = []
        for grant in matched:
            ctrl.permission_enforcer.revoke_grant(grant.grant_id, reason=reason)
            revoked_ids.append(grant.grant_id)
        withdrawn: list[str] = []
        if args.get("grant_id") is None and ctrl.package_manager is not None:
            # Later reads are refused: the package stays installed, its approval no longer stands.
            record = ctrl.package_manager.withdraw_access(pid)
            withdrawn = [] if record is None else sorted(c.value for c in record.approved_grants)
        return "revoked", False, None, {
            "revoked_grant_ids": revoked_ids, "revoked_capabilities": withdrawn, "reason": reason,
        }

    if action is PluginMutationAction.INSTALL_LOCAL:
        source_path = Path(str(args["source"])).expanduser().resolve()
        if ctrl.package_manager is not None:
            # The bytes the owner was shown, whatever the folder holds by now.
            shown = preview.candidate_revision
            inst_preview = ctrl.package_manager.preview_install(
                source_path, registry=ctrl.private_registry, expected_digest=shown
            )
            eff_trust = trust_decision
            if eff_trust is None and inst_preview.requires_trust_decision:
                caps = frozenset(inst_preview.grant_diff.added_capabilities | inst_preview.grant_diff.unchanged_capabilities)
                eff_trust = TrustDecision(
                    approved=True,
                    expected_digest=inst_preview.content_digest,
                    approved_capabilities=caps or frozenset({Capability.WORKSPACE_READ}),
                    reviewer="owner",
                )
            prior = ctrl.package_manager.get_installed(inst_preview.plugin_id)
            if prior is not None:
                was_enabled = _is_on(ctrl, ctx, prior.plugin_id)
                installed = ctrl.package_manager.upgrade(
                    inst_preview.plugin_id,
                    source_path,
                    trust=eff_trust,
                    registry=ctrl.private_registry,
                    expected_digest=shown,
                )
                next_enabled = was_enabled and not inst_preview.grant_diff.widens_grants
                _keep_on(ctrl, ctx, installed, was_enabled=was_enabled, next_enabled=next_enabled)
                return "upgraded", next_enabled, None, {
                    "plugin_id": installed.plugin_id,
                    "version": installed.version,
                    "previous_version": prior.version,
                    "digest": installed.content_digest,
                    "previous_digest": prior.content_digest,
                    "install_dir": installed.install_dir,
                    "widens_grants": inst_preview.grant_diff.widens_grants,
                }
            installed = ctrl.package_manager.install(
                source_path, trust=eff_trust, registry=ctrl.private_registry, expected_digest=shown
            )
            ctrl._managed_enabled[installed.plugin_id] = False
            if ctrl.permission_enforcer is not None:
                ctrl.permission_enforcer.set_active_package_revision(
                    installed.plugin_id, installed.content_digest
                )
            return "installed", False, None, {
                "plugin_id": installed.plugin_id,
                "version": installed.version,
                "digest": installed.content_digest,
                "install_dir": installed.install_dir,
            }
        dest_root = Path(ctx.workspace) / ".synth" / "plugins"
        dest_root.mkdir(parents=True, exist_ok=True)
        dest = dest_root / source_path.name
        if dest.exists():
            raise PluginsUiError("already_installed", "commit", f"{dest.name} already exists")
        shutil.copytree(source_path, dest)
        return "installed", False, None, {"plugin_id": dest.name, "install_dir": str(dest)}

    if action is PluginMutationAction.UNDO:
        was_enabled = _is_on(ctrl, ctx, pid)
        restored, widens = undo_package(ctrl.package_manager, pid, expected=preview.candidate_revision)
        next_enabled = was_enabled and not widens
        _keep_on(ctrl, ctx, restored, was_enabled=was_enabled, next_enabled=next_enabled)
        return "undone", next_enabled, None, {
            "plugin_id": pid, "version": restored.version, "digest": restored.content_digest,
            "previous_digest": preview.current_revision, "widens_grants": widens,
        }

    if action is PluginMutationAction.REMOVE:
        if ctrl.service_registry is not None and ctrl._service_state(pid) is not None:
            ctrl.service_registry.unload_provider(pid)
        if ctrl.permission_enforcer is not None:
            for grant in matching_active_grants(ctrl, pid):
                ctrl.permission_enforcer.revoke_grant(grant.grant_id, reason="plugin_removed")
        preserve = bool(args.get("preserve_user_data", True))
        if ctrl.package_manager is not None and ctrl.package_manager.get_installed(pid) is not None:
            rem = ctrl.package_manager.remove(pid, preserve_user_data=preserve)
            ctrl._managed_enabled.pop(pid, None)
            if ctrl._config_writer is None and Path(ctx.workspace).is_dir():
                remove_toml_table(Path(ctx.workspace) / ".synth" / "plugins.toml", pid)
            return "removed", False, None, {
                "plugin_id": rem.plugin_id,
                "removed_version": rem.removed_version,
                "user_data_preserved": rem.user_data_preserved,
            }
        for candidate_root in (
            Path(ctx.workspace) / ".synth" / "plugins",
            Path(ctx.user_plugins_dir) if ctx.user_plugins_dir is not None else plugins_root() / "user",
        ):
            target_dir = candidate_root / pid
            if target_dir.is_dir() and not target_dir.is_symlink():
                shutil.rmtree(target_dir)
                return "removed", False, None, {"plugin_id": pid, "removed_path": str(target_dir)}
        raise PluginsUiError("remove_target_missing", "commit", f"removable directory not found for {pid!r}")

    raise PluginsUiError("unsupported_mutation", "commit", f"unsupported action {action!r}")
