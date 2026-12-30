"""The session's shared model picker, from the runtime's snapshot and its model lists (SUB-615)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .agent_accounts import key_accounts
from .core_eligibility import projected_core_refusal
from .effort_state import EffortState
from .model_capabilities import AdapterSupport, RoleModelPermissions, TransportKind
from .model_catalog import CatalogScope, Modality, ModelListResponse, ServiceTier, SupportState
from .model_refresh import read
from .model_routes import provider_routes
from .model_ui.picker import UnifiedModelPicker
from .model_ui.picker_types import PickerRoleKind, RoleRouteConfig
from .subscriptions import tier_label

if TYPE_CHECKING:
    from .client import Client

__all__ = ["build_session_model_picker"]

_DEFAULT_PROVIDER = "inkling-2-mini"
_TRANSPORTS = {
    "inkling-2-mini": TransportKind.SHOAL_STEP_V3,
    "chatgpt-subscription": TransportKind.CHATGPT_CODEX_RESPONSES,
    **{account.provider: TransportKind.OPENAI_CHAT_COMPLETIONS for account in key_accounts()},
}
_ROLES = {"core": "Core", "side": "Side", "advisor": "Advisor", "manager": "Manager", "visualizer": "Visualizer"}


def _targets(snapshot: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """One row per role; a run without targets still shows its Core provider."""
    rows = {row["role"]: row for row in reversed(snapshot.get("model_targets") or ()) if row.get("role")}
    if rows:
        return [rows[role] for role in dict.fromkeys(row["role"] for row in snapshot["model_targets"]) if role]
    core = (snapshot.get("profile") or {}).get("core") or _DEFAULT_PROVIDER
    return [{"role": "core", "provider": core, "model": None}]


def _tiers(raw: Sequence[str] | None) -> tuple[ServiceTier, ...]:
    known = [ServiceTier(tier) for tier in raw or () if tier in ServiceTier._value2member_map_]
    return tuple(known) or (ServiceTier.STANDARD,)


def _route(row: Mapping[str, Any], provider: str) -> RoleRouteConfig:
    role = row["role"]
    transport, routes = _TRANSPORTS.get(provider, TransportKind.CUSTOM), provider_routes(provider)
    return RoleRouteConfig(
        role=role,
        role_kind=PickerRoleKind.CORE if role == "core" else PickerRoleKind.SIDE_AGENT,
        target_label=_ROLES.get(role, role),
        harness="synth-core" if role == "core" else f"synth-side-{role}",
        transport=transport,
        adapter_support=AdapterSupport(
            transport=transport,
            supported_tiers=_tiers(row.get("supported_tiers")),
            supported_modalities=(Modality.TEXT,) if routes is None else routes.inputs,
            streaming=SupportState.SUPPORTED,
            tool_calling=SupportState.SUPPORTED,
        ),
        role_permissions=RoleModelPermissions(role=role),
    )


def build_session_model_picker(client: Client, *, snapshot: Mapping[str, Any] | None = None) -> UnifiedModelPicker:
    """Each role's runtime selection over the list the runtime keeps for its provider."""
    if snapshot is None:
        snapshot = client.send("snapshot")
    targets = [(row, str(row.get("provider") or _DEFAULT_PROVIDER)) for row in _targets(snapshot)]
    picker = UnifiedModelPicker([_route(row, provider) for row, provider in targets])
    lists: dict[str, ModelListResponse] = {}
    for row, provider in targets:
        role = row["role"]
        if provider not in lists:
            lists[provider] = read(client, provider)
        listed = lists[provider]
        scope: CatalogScope = replace(listed.scope, role=role, workspace=snapshot.get("workspace"))
        picker.apply_catalog(role, replace(listed, scope=scope))
        if not row.get("model"):
            continue
        refused = projected_core_refusal(row)
        if refused is None and role == "core" and isinstance(row.get("dispatch_refusal"), str):
            refused = (row["dispatch_refusal"], "Model unavailable")
        picker.observe_target(
            role,
            model_id=row["model"],
            effort=row.get("effort"),
            service_tier=tier_label(row.get("service_tier"), {}),
            refused=None if refused is None else refused[1],
        )
        picker.observe_effort(role, EffortState.of(row))
    return picker
