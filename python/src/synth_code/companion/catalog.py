"""Project integration descriptors backed by the unified plugin registry (SUB-589)."""
from __future__ import annotations

import secrets
from pathlib import Path
from typing import Literal

from pydantic import Field

from .. import plugin_commands, plugin_discovery, plugin_registry
from ..edition import Edition
from ..plugin_registry import (
    EligibilityState,
    PackagingKind,
    PluginNotFoundError,
    PluginRecord,
    PluginRegistryError,
    ReadinessState,
    RegistryContext,
)
from ..plugin_registry_types import LOCAL_EXPERIMENTS
from .storage import Closed, Local, digest, key


class IndexSource(Closed):
    kind: Literal["research_log", "ledger"]
    path: str = Field(min_length=1, max_length=512)
    producer: str | None = None
    roles: list[Literal["owner", "advisor", "codex", "plugin"]] = Field(min_length=1, max_length=4)


def _index_digest() -> str:
    """Hash local_index.py on disk without importing `synth_code_plugins.hillclimb`."""
    path = plugin_discovery.plugins_root() / "hillclimb" / "local_index.py"
    return digest(path.read_bytes())


def readable(workspace: Path, request: IndexSource) -> dict:
    """The file REQUEST names, after one search of it proved that the index can read it."""
    from synth_code_plugins.hillclimb import local_index

    scope = local_index.source(workspace, request.kind, request.path, request.producer)
    local_index.LocalIndex(workspace, lambda: scope | {"generation": "preview"}).search("a", limit=1)
    return scope


def preview_index(local: Local, request: IndexSource) -> dict:
    if "owner" not in request.roles or len(set(request.roles)) != len(request.roles):
        raise ValueError("invalid_index_roles")
    scope = readable(local.workspace, request)
    rights = scope | {"roles": sorted(request.roles), "digest": _index_digest(),
                      "operations": ["search", "open"], "network": False, "writes": False}
    return rights | {"confirmation": key(rights)}


def enable_index(local: Local, request: IndexSource, confirmation: str) -> dict:
    with local.edit("index") as state:
        rights = preview_index(local, request)
        if rights["confirmation"] != confirmation:
            raise ValueError("index_preview_changed")
        if not state.get("active") or state.get("confirmation") != confirmation:
            state.update(rights, generation=secrets.token_hex(16), active=True)
        return {"enabled": True, "generation": state["generation"], "roles": state["roles"]}


def index_grant(local: Local, role: str = "owner") -> dict | None:
    grant = local.get("index")
    if (grant.get("active") is not True or grant.get("digest") != _index_digest()
            or role not in grant.get("roles", ())):
        return None
    return grant


def index(local: Local, role: str = "owner"):
    from synth_code_plugins.hillclimb import local_index

    return local_index.LocalIndex(local.workspace, lambda: index_grant(local, role))


def disable_index(local: Local):
    with local.edit("index") as state:
        state.clear()
    # Remove optional cross-session derived data, never source results.
    with local.edit("history") as history:
        history.pop("reviews", None)
        history["items"] = [i for i in history.get("items", []) if i["ref"]["authority"] != "local_index"]
    return {"enabled": False}


def _status_label(record: PluginRecord) -> str:
    if record.identity.packaging is PackagingKind.REMOVABLE_REGISTRATION:
        return str(record.owner_metadata.get("companion_status", "absent"))
    if record.identity.packaging is PackagingKind.LOCAL_INDEX:
        return "active" if record.enabled else "disabled"
    if record.eligibility is EligibilityState.EDITION_UNAVAILABLE:
        return "edition_unavailable"
    if record.last_error is not None and (not record.present or record.readiness is ReadinessState.REFUSED):
        return record.last_error.code
    if record.readiness is ReadinessState.READY:
        return "active"
    if record.readiness is ReadinessState.AWAITING_APPROVAL:
        return "approval_required" if record.refusal_reason == "approval_required" else "disabled"
    if record.readiness is ReadinessState.AWAITING_ENVIRONMENT:
        return "awaiting_environment"
    if record.readiness is ReadinessState.UNAVAILABLE:
        return record.refusal_reason or "not_installed"
    return "disabled"


def _record_to_integration(record: PluginRecord, *, agent: bool = False) -> dict:
    status = _status_label(record)
    if agent:
        item = {
            "id": record.id,
            "enabled": record.enabled,
            "ready": record.ready,
            "status": status,
            "scope": record.effective_scope.value,
            "origin": record.identity.origin.value,
            "edition_scope": record.identity.edition_scope.value,
            "eligibility": record.eligibility.value,
            "readiness": record.readiness.value,
            "runtime_activity": record.runtime_activity.value,
            "refusal_reason": record.refusal_reason,
            "provider_capabilities": [prov.to_dict() for prov in record.provider_capabilities],
        }
        if record.identity.packaging is PackagingKind.LOCAL_INDEX:
            item["operations"] = list(record.owner_metadata.get("operations", ()))
        return item

    # Preserve existing labels for Codex registration and Local Index (distinct lifetimes).
    if record.identity.packaging is PackagingKind.REMOVABLE_REGISTRATION:
        return {
            "id": record.id,
            "packaging": "removable_registration",
            "version": 1,
            "origin": record.identity.origin.value,
            "edition_scope": record.identity.edition_scope.value,
            "present": record.present,
            "enabled": record.enabled,
            "ready": record.ready,
            "status": status,
            "scope": record.effective_scope.value,
            "cost": record.owner_metadata.get("cost", "bound_review"),
            "roles": list(record.roles),
            "destination": record.owner_metadata.get("destination", "stdio"),
            "permissions": list(record.permissions),
            "eligibility": record.eligibility.value,
            "readiness": record.readiness.value,
            "runtime_activity": record.runtime_activity.value,
            "capabilities": [cap.to_dict(agent_facing=False) for cap in record.capabilities],
            "provider_capabilities": [prov.to_dict() for prov in record.provider_capabilities],
            "refusal_reason": record.refusal_reason,
        }
    if record.identity.packaging is PackagingKind.LOCAL_INDEX:
        return {
            "id": record.id,
            "version": 1,
            "packaging": "bundled",
            "origin": record.identity.origin.value,
            "edition_scope": record.identity.edition_scope.value,
            "present": record.present,
            "enabled": record.enabled,
            "ready": record.ready,
            "status": status,
            "scope": record.effective_scope.value,
            "roles": list(record.roles),
            "operations": list(record.owner_metadata.get("operations", ())),
            "permissions": list(record.permissions),
            "cost": record.owner_metadata.get("cost", "offline"),
            "destination": record.owner_metadata.get("destination", "local"),
            "experimental": True,
            "eligibility": record.eligibility.value,
            "readiness": record.readiness.value,
            "runtime_activity": record.runtime_activity.value,
            "capabilities": [cap.to_dict(agent_facing=False) for cap in record.capabilities],
            "provider_capabilities": [],
            "refusal_reason": record.refusal_reason,
        }

    packaging = (
        "bundled"
        if record.identity.packaging
        in (
            PackagingKind.BUNDLED_CORE,
            PackagingKind.BUNDLED_BACKEND,
            PackagingKind.BUNDLED_INLINE,
            PackagingKind.BUNDLED_IN_PROCESS,
        )
        else record.identity.packaging.value
    )
    info = {
        "id": record.id,
        "packaging": packaging,
        "origin": record.identity.origin.value,
        "edition_scope": record.identity.edition_scope.value,
        "present": record.present,
        "enabled": record.enabled,
        "scope": record.effective_scope.value,
        "roles": list(record.roles),
        "ready": record.ready,
        "status": status,
        "experimental": record.identity.experimental,
        "destination": record.owner_metadata.get("destination", "local"),
        "cost": record.owner_metadata.get("cost", "no_inference_for_display"),
        "version": record.identity.version,
        "permissions": list(record.permissions),
        "digest": record.identity.revision,
        "activation_preference": record.activation_preference.value,
        "eligibility": record.eligibility.value,
        "readiness": record.readiness.value,
        "runtime_activity": record.runtime_activity.value,
        "capabilities": [cap.to_dict(agent_facing=False) for cap in record.capabilities],
        "dependencies": [dep.to_dict() for dep in record.dependencies],
        "provider_capabilities": [prov.to_dict() for prov in record.provider_capabilities],
        "refusal_reason": record.refusal_reason,
        "last_error": record.last_error.to_dict(agent_facing=False) if record.last_error else None,
        "effective_config": record.effective_config.to_dict(agent_facing=False),
    }
    if record.id == "hillclimb":
        info["mode"] = "gepa"
    return info


def project_pack(local: Local, name: str, *, edition: Edition | None = None) -> dict:
    """Observe receipt and installed bytes via the unified registry without importing checkout code."""
    ctx = RegistryContext(
        workspace=local.workspace,
        client=local.client,
        local=local,
        edition=edition,
    )
    try:
        record = plugin_registry.inspect_plugin(ctx, name, agent_facing=False).plugin
    except PluginNotFoundError as error:
        raise ValueError("unknown_integration") from error
    return _record_to_integration(record, agent=False)


def catalog(
    local: Local,
    experimental: bool | None = None,
    *,
    agent: bool = False,
    edition: Edition | None = None,
) -> dict:
    """Project integrations from the unified plugin registry with no hardcoded client allowlist."""
    ctx = RegistryContext(
        workspace=local.workspace,
        client=local.client,
        local=local,
        edition=edition,
        actor_role="codex" if agent else "owner",
    )
    return project_catalog(ctx, experimental, agent=agent)


def project_catalog(ctx: RegistryContext, experimental: bool | None = None, *, agent: bool = False) -> dict:
    """The one list behind `/plugins`, `/experimental` and `synth-code experimental`."""
    listed = plugin_registry.list_plugins(ctx, agent_facing=agent)
    offered = frozenset(LOCAL_EXPERIMENTS.values())
    items = [
        _record_to_integration(record, agent=agent) for record in listed.plugins
        if experimental is None or (record.id in offered) is experimental
    ]
    return {"schema": 1, "edition": listed.edition.value, "integrations": items}


def manage(local: Local, pack: str, operation: str, *, edition: Edition | None = None) -> dict:
    """Manage plugin activation through the unified registry and versioned approval path."""
    if operation not in {"enable", "disable", "undo"}:
        raise ValueError("unsupported_pack_action")
    if operation == "undo":
        return plugin_commands.run(local.client, local.workspace, plugin_action="undo", pack=pack)
    ctx = RegistryContext(
        workspace=local.workspace,
        client=local.client,
        local=local,
        edition=edition,
    )
    try:
        result = (
            plugin_registry.enable_plugin(ctx, pack)
            if operation == "enable"
            else plugin_registry.disable_plugin(ctx, pack)
        )
    except PluginNotFoundError as error:
        raise ValueError("unsupported_pack_action") from error
    except PluginRegistryError as error:
        raise ValueError(error.code) from error
    return dict(result.receipt)
