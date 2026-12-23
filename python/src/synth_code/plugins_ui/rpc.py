"""Companion RPC adapter bridging `PluginsUIController`, marketplace, authoring, and `push.v1`."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from contextlib import nullcontext
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar

from synth_code_plugins._sdk.backend_process import BackendRefused

from ..credential_files import one_look_at_homes
from ..marketplace import (
    CatalogFilter,
    ListingArtifactKind,
    MarketplaceClient,
    MarketplaceError,
    PackageSourceKind,
    SubmissionStatus,
)
from ..plugin_authoring import (
    AuthoringError,
    ClientOrigin,
    ConversationalPluginLifecycle,
    generate_plugin_proposal,
)
from ..plugin_registry_types import CapabilityKind, PluginNotFoundError, RegistryContext
from ..plugin_runtime.permissions import PermissionEnforcer
from ..plugin_sdk.bundle_models import PackageError, TrustDecision
from ..plugin_sdk.contracts import Capability, ClientSurface, SdkValidationError
from .controller import PluginsUIController
from .models import PluginMutationAction, PluginSourceFilter, PluginsUiError
from .refusals import blocker_text

__all__ = (
    "PLUGINS_RPC_ACTIONS",
    "READING_ACTIONS",
    "author_lifecycle_for_local",
    "controller_for_local",
    "dispatch_plugins_rpc",
    "marketplace_client_for_local",
    "resolve_plugins_store_root",
)

PLUGINS_RPC_ACTIONS: frozenset[str] = frozenset({
    "plugins-list",
    "plugins-inspect",
    "plugins-preview",
    "plugins-commit",
    "plugins-permissions",
    "plugins-activity",
    "plugins-marketplace",
    "plugins-author",
    "plugins-request-access",
})

_E = TypeVar("_E", bound=StrEnum)


def resolve_plugins_store_root(local: Any) -> Path | None:
    """Resolve and attach the persistent `PackageManager` store root for `local`."""
    explicit = getattr(local, "plugins_store_root", None)
    if isinstance(explicit, (str, Path)):
        return Path(explicit)
    workspace = getattr(local, "workspace", None)
    if isinstance(workspace, (str, Path)):
        resolved = Path(workspace) / ".synth" / "plugins"
    else:
        client_state = getattr(getattr(local, "client", None), "state", None)
        resolved = Path(client_state) / "plugins" if isinstance(client_state, (str, Path)) else None
    if resolved is not None:
        try:
            local.plugins_store_root = resolved
        except (AttributeError, TypeError):
            pass
    return resolved


def _workspace_root_for_local(local: Any) -> Path:
    workspace = getattr(local, "workspace", None)
    if isinstance(workspace, (str, Path)):
        return Path(workspace)
    raise ValueError("workspace_required")


def controller_for_local(local: Any) -> PluginsUIController:
    """The page state of `local`'s one plugin platform, opened on first use."""
    from ..channels import AccessBook
    from ..channels_core import reader_for
    from ..plugin_platform.platform import PluginPlatform

    existing = getattr(local, "plugins_ui_controller", None)
    if isinstance(existing, PluginsUIController):
        return existing

    def _context() -> RegistryContext:
        return RegistryContext(
            workspace=Path(local.workspace),
            client=getattr(local, "client", None),
            local=local,
        )

    store_root = resolve_plugins_store_root(local)
    if store_root is None:
        raise PluginsUiError("plugin_store_unavailable", "open", "no workspace or runtime state folder")
    enforcer = getattr(local, "permission_enforcer", None)
    if enforcer is None:
        enforcer = PermissionEnforcer()
        local.permission_enforcer = enforcer
    platform = PluginPlatform(
        Path(local.workspace), _context, store_root=store_root, permissions=enforcer,
        access=AccessBook(reader_for(getattr(local, "client", None))),
    )
    local.plugins_ui_controller = platform.controller
    return platform.controller


def marketplace_client_for_local(local: Any) -> MarketplaceClient:
    """Return or initialize the local `MarketplaceClient` bound to `local`."""
    existing = getattr(local, "marketplace_client", None)
    if isinstance(existing, MarketplaceClient):
        return existing
    project_root = _workspace_root_for_local(local)
    store_root = resolve_plugins_store_root(local)
    if store_root is None:
        raise PluginsUiError("plugin_store_unavailable", "open", "no workspace or runtime state folder")
    user_root = getattr(local, "user_plugins_root", None)
    client = MarketplaceClient(
        project_root,
        catalog=getattr(local, "marketplace_catalog", None),
        store_root=store_root,
        enabled=bool(getattr(local, "marketplace_enabled", True)),
        offline=bool(getattr(local, "marketplace_offline", False)),
        auto_discover_bundled=True,
        user_plugins_root=Path(user_root) if isinstance(user_root, (str, Path)) else None,
    )
    try:
        local.marketplace_client = client
    except (AttributeError, TypeError):
        pass
    return client


def author_lifecycle_for_local(local: Any) -> ConversationalPluginLifecycle:
    """Return or initialize the shared `ConversationalPluginLifecycle` bound to `local`."""
    existing = getattr(local, "plugin_author_lifecycle", None)
    if isinstance(existing, ConversationalPluginLifecycle):
        return existing
    project_root = _workspace_root_for_local(local)
    staging_root = getattr(local, "plugin_author_staging_root", None)
    lifecycle = ConversationalPluginLifecycle(
        project_root,
        enforcer=getattr(local, "permission_enforcer", None),
        staging_root=Path(staging_root) if isinstance(staging_root, (str, Path)) else None,
    )
    try:
        local.plugin_author_lifecycle = lifecycle
    except (AttributeError, TypeError):
        pass
    return lifecycle


def _opt_enum(raw: Any, enum_cls: type[_E]) -> _E | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("invalid_arguments")  # noqa: TRY004 - the RPC maps a ValueError's code to its refusal
    try:
        return enum_cls(raw)
    except ValueError as exc:
        raise ValueError("invalid_arguments") from exc


def _opt_bool(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if type(raw) is not bool:
        raise ValueError("invalid_arguments")
    return raw


def _opt_int(raw: Any) -> int | None:
    if raw is None:
        return None
    if type(raw) is not int:
        raise ValueError("invalid_arguments")
    return raw


def _opt_float(raw: Any) -> float | None:
    if raw is None:
        return None
    if type(raw) is bool or not isinstance(raw, (int, float)):
        raise ValueError("invalid_arguments")
    return float(raw)


def _opt_str(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("invalid_arguments")  # noqa: TRY004 - the RPC maps a ValueError's code to its refusal
    cleaned = raw.strip()
    return cleaned or None


def _dispatch_marketplace_rpc(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    operation = arguments.get("operation", "browse")
    if not isinstance(operation, str) or operation not in {"browse", "search", "inspect", "install"}:
        raise ValueError("invalid_marketplace_operation")
    mkt = marketplace_client_for_local(local)

    source_kind = _opt_enum(arguments.get("source_kind"), PackageSourceKind)
    artifact_kind = _opt_enum(arguments.get("artifact_kind"), ListingArtifactKind)
    surface = _opt_enum(arguments.get("surface"), ClientSurface)
    capability = _opt_enum(arguments.get("capability"), Capability)
    status = _opt_enum(arguments.get("status"), SubmissionStatus)
    publisher_id = _opt_str(arguments.get("publisher_id"))
    compatible_only = _opt_bool(arguments.get("compatible_only"), False)

    if operation in {"browse", "search"}:
        raw_query = arguments.get("query")
        if raw_query is not None and not isinstance(raw_query, str):
            raise ValueError("invalid_arguments")
        query = raw_query or ""
        include_unapproved = _opt_bool(arguments.get("include_unapproved"), False)
        if operation == "search":
            result = mkt.search(
                query,
                source_kind=source_kind,
                artifact_kind=artifact_kind,
                surface=surface,
                capability=capability,
                status=status,
                publisher_id=publisher_id,
                compatible_only=compatible_only,
                include_unapproved=include_unapproved,
            )
        else:
            result = mkt.browse(
                CatalogFilter(
                    query=query or None,
                    source_kind=source_kind,
                    artifact_kind=artifact_kind,
                    surface=surface,
                    capability=capability,
                    status=status,
                    publisher_id=publisher_id,
                    compatible_only=compatible_only,
                    include_unapproved=include_unapproved,
                )
            )
        payload: dict[str, Any] = {
            "operation": operation,
            "state": result.state.value,
            "public_launch_held": result.public_launch_held,
            "catalog_revision": result.catalog_revision,
            "from_cache": result.from_cache,
            "status_label": result.status_label,
            "source_counts": dict(result.source_counts),
            "listings": [item.to_ui_card() for item in result.listings],
        }
        if operation == "search":
            payload["query"] = query
        return payload

    package_id = _opt_str(arguments.get("package_id"))
    if not package_id:
        raise ValueError("package_id_required")
    version = _opt_str(arguments.get("version"))

    if operation == "inspect":
        include_unapproved = _opt_bool(arguments.get("include_unapproved"), True)
        listing = mkt.inspect(
            package_id,
            version,
            source_kind=source_kind,
            include_unapproved=include_unapproved,
        )
        return {
            "operation": "inspect",
            "listing": listing.to_dict(),
            "card": listing.to_ui_card(),
        }

    # operation == "install"
    confirm = _opt_bool(arguments.get("confirm"), False)
    allow_deprecated = _opt_bool(arguments.get("allow_deprecated"), False)
    read_only_local_only = _opt_bool(arguments.get("read_only_local_only"), False)
    resolved_version = version or mkt.inspect(package_id, include_unapproved=False).version
    preview = mkt.preview_install(
        package_id,
        resolved_version,
        allow_deprecated=allow_deprecated,
    )
    if not confirm:
        grant_diff = preview.install_preview.grant_diff
        perm_changes = [
            f"+capability:{cap.value}"
            for cap in sorted(grant_diff.added_capabilities, key=lambda c: c.value)
        ]
        if grant_diff.workspace_access_after.value != "none":
            perm_changes.append(f"workspace:{grant_diff.workspace_access_after.value}")
        if grant_diff.network_after:
            perm_changes.append("network:enabled")
        if grant_diff.compute_mode_after.value != "disabled":
            perm_changes.append(f"compute:{grant_diff.compute_mode_after.value}")
        dep_impacts = [
            {
                "plugin_id": dep.package_id,
                "required": not dep.optional,
                "impact": "satisfied" if dep.satisfied else "missing",
                "detail": f"requires {dep.version_range}",
            }
            for dep in preview.install_preview.resolved_dependencies
        ]
        missing_dep = next(
            (dep.package_id for dep in preview.install_preview.resolved_dependencies if not dep.satisfied and not dep.optional),
            None,
        )
        blocked = (not preview.compatibility_valid) or (missing_dep is not None)
        blocker_reason: str | None = None
        if not preview.compatibility_valid:
            blocker_reason = "; ".join(preview.compatibility_reasons) or "compatibility_failed"
        elif missing_dep is not None:
            blocker_reason = blocker_text(f"dependency_missing:{missing_dep}", preview.listing.package_id)
        return {
            "operation": "install",
            "status": "preview",
            "preview_id": f"mkt-{preview.listing.package_id}-{preview.listing.version}",
            "confirmation_digest": preview.install_preview.content_digest,
            "action": "marketplace_install",
            "plugin_id": preview.listing.package_id,
            "version": preview.listing.version,
            "content_digest": preview.install_preview.content_digest,
            "affected_roles": [
                {
                    "role": "owner",
                    "impact": "grant_review",
                    "detail": f"install {preview.listing.package_id}@{preview.listing.version}",
                }
            ],
            "dependent_plugins": dep_impacts,
            "active_jobs": [],
            "permission_changes": perm_changes,
            "config_changes": [],
            "blocked": blocked,
            "blocker_reason": blocker_reason,
            "compatibility_valid": preview.compatibility_valid,
            "compatibility_reasons": list(preview.compatibility_reasons),
            "read_only_local_compatible": preview.read_only_local_compatible,
            "warnings": list(preview.warnings),
            "listing": preview.listing.to_ui_card(),
        }

    expected_digest = _opt_str(arguments.get("expected_digest")) or _opt_str(
        arguments.get("confirmation_digest")
    )
    if not expected_digest:
        raise ValueError("approval_digest_required")
    if not hmac.compare_digest(expected_digest, preview.install_preview.content_digest):
        raise ValueError("approval_digest_mismatch")
    reviewer = _opt_str(arguments.get("reviewer")) or "owner"
    if read_only_local_only:
        trust = mkt.create_read_only_trust_decision(preview, reviewer=reviewer)
    else:
        trust = TrustDecision(
            approved=True,
            expected_digest=preview.install_preview.content_digest,
            approved_capabilities=frozenset(preview.listing.requested_permissions.capabilities),
            reviewer=reviewer,
        )
    record = mkt.install(
        package_id,
        resolved_version,
        trust=trust,
        read_only_local_only=read_only_local_only,
        allow_deprecated=allow_deprecated,
    )
    return {
        "operation": "install",
        "status": "installed",
        "package_id": record.plugin_id,
        "version": record.version,
        "content_digest": record.content_digest,
        "install_dir": record.install_dir,
        "approved_grants": sorted(c.value for c in record.approved_grants),
    }


def _dispatch_author_rpc(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    operation = arguments.get("operation", "preview")
    if not isinstance(operation, str) or operation not in {"preview", "propose"}:
        raise ValueError("invalid_author_operation")
    prompt = _opt_str(arguments.get("prompt"))
    if not prompt:
        raise ValueError("prompt_required")

    plugin_id = _opt_str(arguments.get("plugin_id"))
    max_seeds = _opt_int(arguments.get("max_seeds"))
    max_steps = _opt_int(arguments.get("max_steps"))
    confidence_level = _opt_float(arguments.get("confidence_level"))
    min_survival_gain = _opt_float(arguments.get("min_survival_gain"))

    if operation == "preview":
        project_root = _workspace_root_for_local(local)
        staging_root = getattr(local, "plugin_author_staging_root", None)
        packet = generate_plugin_proposal(
            project_root,
            prompt,
            staging_root=Path(staging_root) if isinstance(staging_root, (str, Path)) else None,
            plugin_id=plugin_id,
            max_seeds=max_seeds,
            max_steps=max_steps,
            confidence_level=confidence_level,
            min_survival_gain=min_survival_gain,
        )
        return {
            "operation": "preview",
            "status": "preview",
            "proposal_id": packet.proposal_id,
            "plugin_id": packet.plugin_id,
            "revision_digest": packet.revision_digest,
            "review_packet": packet.to_dict(),
        }

    client_origin = _opt_enum(arguments.get("client"), ClientOrigin) or ClientOrigin.DESKTOP
    lifecycle = author_lifecycle_for_local(local)
    record = lifecycle.propose(
        prompt,
        client=client_origin,
        plugin_id=plugin_id,
        max_seeds=max_seeds,
        max_steps=max_steps,
        confidence_level=confidence_level,
        min_survival_gain=min_survival_gain,
    )
    return {
        "operation": "propose",
        "status": record.status.value,
        "proposal_id": record.proposal_id,
        "plugin_id": record.plugin_id,
        "revision_digest": record.review_packet.revision_digest,
        "created_by_client": record.created_by_client.value,
        "edit_count": record.edit_count,
        "review_packet": record.review_packet.to_dict(),
    }


# They read many files and change nothing, so one look at where credentials really are holds for the whole answer.
READING_ACTIONS = frozenset({"plugins-list", "plugins-inspect", "plugins-permissions", "plugins-activity"})


def dispatch_plugins_rpc(local: Any, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and execute one companion Plugins UI RPC action."""
    with one_look_at_homes() if action in READING_ACTIONS else nullcontext():
        return _dispatch(local, action, arguments)


def _dispatch(local: Any, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    if action not in PLUGINS_RPC_ACTIONS:
        raise ValueError("unknown_plugins_rpc_action")
    if not isinstance(arguments, Mapping):
        raise ValueError("invalid_arguments")  # noqa: TRY004 - the RPC maps a ValueError's code to its refusal

    try:
        if action == "plugins-marketplace":
            return _dispatch_marketplace_rpc(local, arguments)

        if action == "plugins-author":
            return _dispatch_author_rpc(local, arguments)

        controller = controller_for_local(local)

        if action == "plugins-list":
            source = arguments.get("source", PluginSourceFilter.ALL.value)
            query = str(arguments.get("query", ""))
            experimental = arguments.get("experimental")
            if experimental is not None and type(experimental) is not bool:
                raise ValueError("invalid_arguments")
            check_access = arguments.get("access", False)
            if type(check_access) is not bool:
                raise ValueError("invalid_arguments")
            if check_access:
                controller.access.refresh()
            raw_cap = arguments.get("capability")
            cap = CapabilityKind(str(raw_cap)) if raw_cap is not None else None
            snap = controller.list_plugins(
                source=source,
                query=query,
                experimental=experimental,
                capability=cap,
            )
            return snap.to_dict()

        if action == "plugins-inspect":
            plugin_id = arguments.get("plugin_id")
            if not isinstance(plugin_id, str) or not plugin_id:
                raise ValueError("plugin_id_required")
            role = arguments.get("role")
            if role is not None and (not isinstance(role, str) or not role):
                raise ValueError("invalid_role")
            return controller.inspect_plugin(plugin_id, role=role).to_dict()

        if action == "plugins-request-access":
            plugin_id = arguments.get("plugin_id")
            if not isinstance(plugin_id, str) or not plugin_id or set(arguments) != {"plugin_id"}:
                raise ValueError("invalid_arguments")
            controller.access.request(plugin_id)
            return controller.inspect_plugin(plugin_id).to_dict()

        if action == "plugins-permissions":
            plugin_id = arguments.get("plugin_id")
            if not isinstance(plugin_id, str) or not plugin_id:
                raise ValueError("plugin_id_required")
            detail = controller.inspect_plugin(plugin_id)
            return {
                "plugin_id": plugin_id,
                "permissions": detail.permissions.to_dict(),
                "role_access": [r.to_dict() for r in detail.role_access],
                "tool_availability": [t.to_dict() for t in detail.tool_availability],
            }

        if action == "plugins-activity":
            plugin_id = arguments.get("plugin_id")
            if not isinstance(plugin_id, str) or not plugin_id:
                raise ValueError("plugin_id_required")
            detail = controller.inspect_plugin(plugin_id)
            return {
                "plugin_id": plugin_id,
                "runtime_activity": detail.item.runtime_activity.value,
                "active_sources": list(detail.active_sources),
                "recent_attempts": [e.to_dict() for e in detail.recent_attempts],
                "decision_receipts": list(detail.decision_receipts),
                "recoverable_errors": [e.to_dict() for e in detail.recoverable_errors],
                "active_jobs": [j.to_dict() for j in detail.active_jobs],
            }

        if action == "plugins-preview":
            mut_action = arguments.get("action")
            plugin_id = arguments.get("plugin_id")
            if not isinstance(mut_action, str) or not isinstance(plugin_id, str) or not plugin_id:
                raise ValueError("invalid_preview_arguments")
            params = arguments.get("params", {})
            if not isinstance(params, Mapping):
                raise ValueError("invalid_preview_arguments")
            preview = controller.preview_mutation(
                PluginMutationAction(mut_action),
                plugin_id,
                params=params,
            )
            # The app draws the reason as it comes: the code stays beside its words.
            shown = preview.to_dict() | {"blocker_code": preview.blocker_reason}
            if preview.blocked:
                shown["blocker_reason"] = blocker_text(preview.blocker_reason, preview.plugin_id)
            return shown

        if action == "plugins-commit":
            preview_id = arguments.get("preview_id")
            digest = arguments.get("confirmation_digest")
            confirm = arguments.get("confirm", False)
            decline = arguments.get("decline", False)
            source_client = str(arguments.get("source_client", "desktop"))
            if (
                not isinstance(preview_id, str)
                or not preview_id
                or type(confirm) is not bool
                or type(decline) is not bool
            ):
                raise ValueError("invalid_commit_arguments")
            if decline:
                if confirm:
                    raise ValueError("invalid_commit_arguments")
                return controller.decline_mutation(
                    preview_id,
                    reason=str(arguments.get("reason", "owner_declined")),
                )
            if not isinstance(digest, str) or not digest:
                raise ValueError("invalid_commit_arguments")
            result = controller.commit_mutation(
                preview_id,
                confirmation_digest=digest,
                confirm=confirm,
                source_client=source_client,
            )
            return result.to_dict()
    except (PluginsUiError, PluginNotFoundError, BackendRefused) as exc:
        raise ValueError(exc.code) from exc
    except (MarketplaceError, AuthoringError, PackageError, SdkValidationError) as exc:
        raise ValueError(exc.code.value) from exc

    raise ValueError("unknown_plugins_rpc_action")
