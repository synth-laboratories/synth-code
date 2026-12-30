"""Desktop ModelPickerPopover bridge for live catalog snapshots and mutations."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import model_refresh, subscriptions
from ..account_models import move_core, offered_models, validate_choice
from ..account_summary import parse_instant
from ..agent_accounts import REFLECTION
from ..core_accounts import signed_out_providers
from ..core_eligibility import projected_core_refusal
from ..effort_state import EffortState
from ..model_capabilities import documented_capability
from ..model_catalog import SupportState
from ..model_routes import model_route
from ..model_ui.picker import UnifiedModelPicker
from ..model_ui.picker_types import format_provider_label
from ..model_ui.rate_limits import RateLimitTracker
from ..model_ui.rate_limits_schema import AccountUsageState, RateLimitsReadRequest
from ..model_ui.tui_picker import TuiModelPicker
from . import key_accounts
from .model_accounts import ModelButton, ModelMenu, menu_of
from .storage import canonical, digest

_LOG = logging.getLogger(__name__)

__all__ = ("OtherProviders", "apply_picker_mutation", "build_picker_snapshot", "desktop_thread_picker_payload", "offered_models", "option_rows", "other_providers",
           "refresh_core_models", "settings_revision", "validate_picker_args")

_FIELDS = frozenset({"permissions", "standing", "provider", "model", "speed", "effort"})
_PLAIN_FIELDS = ("permissions", "standing", "provider")
_OPTIONS_KEYS = frozenset({"epoch", "field", "role"})
_STRICT_LEGACY = frozenset({"epoch", "field", "revision", "value"})
_MODEL_KEYS = frozenset({"epoch", "field", "revision", "value", "provider_id", "model_id", "effort", "service_tier", "persistent_mode", "role"})
_SPEED_KEYS = frozenset({"epoch", "field", "revision", "value", "service_tier", "provider_id", "model_id", "role"})
_EFFORT_KEYS = frozenset({"epoch", "field", "revision", "value", "effort", "action", "provider_id", "model_id", "role"})
_CANCEL_KEYS = frozenset({"epoch", "field", "revision", "action", "role"})
_REVISE_KEYS = frozenset({"epoch", "field", "revision", "action", "value", "effort", "role"})
_PENDING_ACTIONS = frozenset({"cancel_pending", "revise_pending"})
_PERM_MODES = {"manual": "approval_required", "approval_required": "approval_required", "read_only": "read_only",
               "workspace_write": "workspace_write", "yolo": "full_access", "full_access": "full_access"}

def _nonempty(v: Any) -> bool:
    return isinstance(v, str) and bool(v)


def validate_picker_args(action: str, args: Mapping[str, Any]) -> None:
    """Strictly validate desktop-options / desktop-setting arguments; reject unknown keys."""
    field, keys = args.get("field"), set(args)
    if field not in _FIELDS or "epoch" not in args or ("role" in args and args["role"] != "core"):
        raise ValueError("invalid_arguments")
    if action != "desktop-setting":
        if not keys <= _OPTIONS_KEYS:
            raise ValueError("invalid_arguments")
        return
    if "revision" not in args or (field in _PLAIN_FIELDS and keys != _STRICT_LEGACY):
        raise ValueError("invalid_arguments")
    if field in _PLAIN_FIELDS:
        return
    if field in ("speed", "effort"):
        option = "service_tier" if field == "speed" else "effort"
        if "value" in args and option in args and args["value"] != args[option]:
            raise ValueError("invalid_arguments")
    if field == "speed":
        if not keys <= _SPEED_KEYS or ("value" not in args and "service_tier" not in args) or ("service_tier" in args and not _nonempty(args["service_tier"])):
            raise ValueError("invalid_arguments")
        return
    if field == "effort":
        sub = args.get("action")
        eff_arg = args.get("value") if "value" in args else args.get("effort")
        if not keys <= _EFFORT_KEYS or (sub is not None and sub not in _PENDING_ACTIONS):
            raise ValueError("invalid_arguments")
        if sub == "cancel_pending":
            if not keys <= _CANCEL_KEYS:
                raise ValueError("invalid_arguments")
            return
        allowed = _REVISE_KEYS if sub == "revise_pending" else _EFFORT_KEYS
        if not keys <= allowed or ("value" not in args and "effort" not in args) or (sub == "revise_pending" and not _nonempty(eff_arg)) or ("effort" in args and not _nonempty(args["effort"])):
            raise ValueError("invalid_arguments")
        return
    if (not keys <= _MODEL_KEYS or ("model_id" not in args and "value" not in args)
            or any(k in args and not _nonempty(args[k]) for k in ("model_id", "provider_id", "value"))
            or ("model_id" in args and "value" in args and args["model_id"] != args["value"])
            or any(k in args and args[k] is not None and not _nonempty(args[k]) for k in ("effort", "service_tier"))
            or ("persistent_mode" in args and type(args["persistent_mode"]) is not bool)):
        raise ValueError("invalid_arguments")


def _attached_unified(local: Any) -> UnifiedModelPicker | None:
    for h in (local, getattr(local, "client", None)):
        att = getattr(h, "model_ui_picker", None)
        if isinstance(att, (UnifiedModelPicker, TuiModelPicker)):
            return att.picker if isinstance(att, TuiModelPicker) else att
    return None

def _shows(picker: UnifiedModelPicker, role: str, provider: str, model: str) -> bool:
    """Whether PICKER has the model that the runtime uses. It is older after a move until the next refresh."""
    if role not in picker.roles:
        return False
    bound = picker.binding(role)
    return (bound.provider_id, bound.model_id) == (provider, model)


def _usage_windows(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Use only the matching Core snapshot. A bare list has no account provenance."""
    provider = target.get("provider")
    if target.get("role") != "core" or provider != owner.get("profile", {}).get("core"):
        return []
    for holder in (local, getattr(local, "client", None)):
        tracker = getattr(holder, "rate_limit_tracker", None)
        if not isinstance(tracker, RateLimitTracker):
            continue
        scope = tracker.active_core_scope
        if scope.provider != provider or (target.get("account_id") and target["account_id"] != scope.account_id):
            return []
        if scope.session and scope.session != getattr(local.client, "run", None):
            return []
        if scope.workspace and scope.workspace != str(getattr(local, "workspace", "")):
            return []
        if scope.organization and scope.organization != target.get("organization"):
            return []
        unified = _attached_unified(local)
        if unified is not None:
            if not _shows(unified, "core", provider, target["model"]):
                return []
            binding = unified.binding("core")
            if binding.status == "sign_in_required" or binding.account_id != scope.account_id:
                return []
        reading = tracker.read_rate_limits(RateLimitsReadRequest(scope, include_connected=False))
        now = parse_instant(reading.observed_at)
        if now is None or not reading.snapshots:
            return []
        snapshot = reading.snapshots[0]
        if snapshot.scope != scope or snapshot.state not in (AccountUsageState.CONNECTED, AccountUsageState.EXHAUSTED):
            return []
        summary = tracker.summary()
        if summary.core_snapshot != snapshot or summary.active_core_scope != scope:
            return []
        active = summary.to_desktop_payload()["connected_subscriptions"][0]
        return [
            window for window in active["windows"]
            if not window["reset_at"] or ((reset := parse_instant(window["reset_at"])) is not None and reset > now)
        ]
    return []


_PERSISTENT_REASON = {SupportState.UNSUPPORTED: "Not supported", SupportState.UNKNOWN: "Unverified route"}


def _persistent(provider_id: str, model_id: str) -> SupportState:
    route = model_route(provider_id, model_id)
    return SupportState.UNKNOWN if route is None else route.persistent_reasoning.state


def _pending_view(state: EffortState | None) -> dict[str, Any] | None:
    if state is None or state.pending is None:
        return None
    return {"effective_effort": state.in_use.value, "pending_effort": state.pending.effort.value, "display_state": state.label,
            "can_cancel": True, "can_revise": True, "actions": ["cancel", "revise"]}


def _option_row(provider_id: str, model_id: str, details: Mapping[str, Any], target: Mapping[str, Any], *, is_current: bool, is_first: bool) -> dict[str, Any]:
    doc = documented_capability(model_id)
    # A target without an effort may use a model that has none; the other rows still have theirs.
    efforts = list(details.get("efforts", ())) if "effort" in target or not is_current else []
    tiers = list(details.get("service_tiers", {})) if "service_tier" in target else []
    persistent = _persistent(provider_id, model_id)
    context = details.get("context_tokens") or (doc.context_tokens if doc else None)
    summary = [f"{context // 1000}k ctx"] if type(context) is int and context > 0 else []
    if doc and doc.upstream_inputs:
        summary.append("/".join(m.value for m in doc.upstream_inputs))
    return {
        "provider_id": provider_id, "provider_label": format_provider_label(provider_id), "model_id": model_id,
        "display_name": details.get("label") or (doc.display_name if doc else model_id),
        "cost_basis": details.get("cost", format_provider_label(provider_id)),
        "catalog_source": details.get("source"),
        "capabilities": {"summary": summary}, "supported_efforts": efforts, "default_effort": details.get("default") if efforts else None,
        "persistent_mode_available": persistent is SupportState.SUPPORTED,
        "persistent_mode_disabled_reason": _PERSISTENT_REASON.get(persistent),
        "supported_tiers": tiers, "default_tier": details.get("tier") or (tiers[0] if tiers else None),
        "is_default": bool(doc.route_default) if doc else is_first, "is_current": is_current,
        "selectable": details.get("selectable", True), "disabled_reason": details.get("reason"), "remedy": details.get("remedy"),
    }


_LISTS = frozenset({"supported_model_ids", "supported_by_provider", "catalog_origin", "catalog_revision"})
_ANY_TARGET: Mapping[str, Any] = {"effort": None, "service_tier": None}


@dataclass(frozen=True, slots=True)
class OtherProviders:
    """The models that Core may move to besides those of its provider."""

    options: tuple[Mapping[str, Any], ...] = ()
    complete: bool = True


def option_rows(provider: str, rows: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The models of a provider that Core does not use now."""
    return [_option_row(provider, model, row, _ANY_TARGET, is_current=False, is_first=False)
            for model, row in rows.items() if row["selectable"]]


def refresh_core_models(client: Any, profile: Mapping[str, Any]) -> None:
    """Have the runtime ask Core's provider again. An account that is signed out has nothing to be asked for."""
    if profile["core"] not in signed_out_providers():
        model_refresh.refresh(client, profile["core"])


ReadModels = Callable[[Any, str], Mapping[str, Mapping[str, Any]]]


def other_providers(client: Any, target: Mapping[str, Any], signed_out: frozenset[str], read: ReadModels) -> OtherProviders:
    """The models of the providers that TARGET does not use. A provider that cannot be read takes no other one away."""
    options: list[Mapping[str, Any]] = []
    complete = True
    for provider in target.get("supported_by_provider", {}):
        if provider in signed_out or provider == target.get("provider"):
            continue
        if provider == "on-device" and not subscriptions.on_device_on():
            continue
        if provider == "reflection-subscription" and not subscriptions.reflection_signed_in():
            continue
        try:
            options += option_rows(provider, read(client, provider))
        except ValueError:
            complete = False
    return OtherProviders(tuple(options), complete)


_NO_OTHERS = OtherProviders()


def build_picker_snapshot(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], revision: str, details: Mapping[str, Any], models: list[str], *, provider_key: str | None, signed_out: frozenset[str], role: str = "core",
                          others: OtherProviders = _NO_OTHERS,
                          draft_choice: Callable[[str], tuple[str, str] | None] | None = None) -> dict[str, Any]:
    """Build combined UnifiedModelPickerSnapshot + legacy flat desktop-options payload."""
    provider_id, current_model = str(target.get("provider") or ""), str(target.get("model") or "")
    cur_details = details.get(current_model, {})
    efforts = list(cur_details.get("efforts", ())) if "effort" in target else []
    speeds = list(cur_details.get("service_tiers", {})) if "service_tier" in target else []
    speed = subscriptions.tier_label(target.get("service_tier"), cur_details)
    perm_mode = _PERM_MODES.get(str((owner.get("profile") or {}).get("permissions", "manual")), "approval_required")

    state = EffortState.of(target)
    effort_view = {"effort": state.in_use.value if state else None, "effort_display": state.label if state else "Standard", "pending_effort": _pending_view(state), "persistent_mode": False}
    unified = _attached_unified(local)
    if unified is not None and _shows(unified, role, provider_id, current_model):
        proj = unified.projection(role).to_desktop_payload()
        selected, options, origin = {**proj["current"], **effort_view}, proj["options"], proj["catalog_origin"]
        role_kind, target_label, plus_target = proj["role_kind"], proj["target_label"], proj.get("plus_role_target", "core")
        perm_mode, empty_reason = proj.get("permission_mode", perm_mode), proj.get("empty_state_reason")
    else:
        options = [_option_row(provider_id, m, details.get(m, {}), target, is_current=(m == current_model), is_first=(i == 0)) for i, m in enumerate(models)]
        cur_opt = next((row for row in options if row["is_current"]), None)
        selected = {
            "provider_id": provider_id, "provider_label": format_provider_label(provider_id), "model_id": current_model,
            "display_name": cur_opt["display_name"] if cur_opt else cur_details.get("label", current_model),
            **effort_view, "service_tier": speed, "tier_display": speed.capitalize() if isinstance(speed, str) else "Standard",
        }
        origin, role_kind, target_label, plus_target, empty_reason = cur_details.get("source"), ("core" if role == "core" else "side_agent"), role.capitalize(), "core", (None if options else "No models available")

    if unified is not None:
        options = [
            {**row, "catalog_source": details.get(row["model_id"], {}).get("source")}
            if row["provider_id"] == provider_id else row for row in options
        ]
    refusal = projected_core_refusal(target) if role == "core" else None
    if refusal is not None:
        blocked = {"selectable": False, "disabled_reason": refusal[1]}
        options = list(options)
        for index, option in enumerate(options):
            if option["provider_id"] == provider_id and option["model_id"] == current_model:
                options[index] = {**option, **blocked}
                break
        else:
            current_option = _option_row(
                provider_id, current_model, cur_details, target, is_current=True, is_first=False,
            )
            options.insert(0, {**current_option, **blocked})
    if role == "core":
        listed = {(option["provider_id"], option["model_id"]) for option in options}
        # A model that this account cannot get is no choice. One with a remedy, such as a plan, stays.
        options = [option for option in options if option["selectable"] or option["is_current"] or option["remedy"]]
        options = [*options, *(option for option in others.options if (option["provider_id"], option["model_id"]) not in listed)]
        menu = menu_of(options, target.get("supported_by_provider", {}), provider_id, signed_out)
    else:
        menu = ModelMenu(tuple(options), (), ModelButton.MODEL)
    if (row := menu.stand_in) is not None:
        level = row["default_effort"]
        # Only a new desktop thread uses the project's saved choice. An
        # existing run switching accounts still uses the runtime default.
        if draft_choice and (choice := draft_choice(row["provider_id"])):
            model, effort = choice
            for option in menu.options:
                if (option["selectable"] and option["provider_id"] == row["provider_id"]
                        and option["model_id"] == model and effort in option["supported_efforts"]):
                    row, level = option, effort
                    break
        selected = {
            **selected, "provider_id": row["provider_id"], "provider_label": row["provider_label"],
            "model_id": row["model_id"], "display_name": row["display_name"], "service_tier": row["default_tier"],
            "tier_display": (row["default_tier"] or "standard").capitalize(), "effort": level,
            "effort_display": level.capitalize() if level else "Standard", "pending_effort": None,
        }
    eff_val = selected.get("effort")
    speed_val = selected.get("service_tier") or (speed if menu.stand_in is None else None)
    current_core = role == "core" and menu.button is ModelButton.MODEL and refusal is None
    return {
        "revision": revision, "catalog_revision": revision, "catalog_origin": origin, "role": role, "role_kind": role_kind,
        "target_label": target_label, "options": list(menu.options), "selected": selected, "sign_in": list(menu.sign_in), "button": menu.button.value,
        "selected_provider_id": selected.get("provider_id") or provider_id, "selected_model_id": selected.get("model_id") or current_model,
        "selected_effort": eff_val, "selected_service_tier": speed_val, "pending_effort": selected.get("pending_effort"),
        "persistent_mode": bool(selected.get("persistent_mode", False)), "effort_display": selected["effort_display"],
        "usage_windows": _usage_windows(local, owner, target) if current_core else [], "plus_role_target": plus_target, "permission_mode": perm_mode,
        "empty_state_reason": empty_reason, "current": current_model, "choices": list(models), "provider": provider_key,
        "core_providers": [
            {"key": key, "label": format_provider_label(name)}
            for key, name in subscriptions.ROUTE_BINDINGS.items()
            if (name not in signed_out and (name != REFLECTION.provider or subscriptions.reflection_signed_in()))
            or key == provider_key
        ],
        "on_device": key_accounts.local_state(target.get("supported_by_provider", {})),
        "key_accounts": key_accounts.rows(), "labels": {k: v.get("label", k) for k, v in details.items()},
        "efforts": efforts, "effort": eff_val or "default", "speed": speed_val, "speeds": speeds,
    }


def _apply_tier(client: Any, target: Mapping[str, Any], details: Mapping[str, Any], tier_label: str) -> str:
    tiers = details.get("service_tiers", {})
    if tier_label not in tiers:
        raise ValueError("speed_unavailable")
    if not client.send("set_service_tier", role=target["role"], provider=target["provider"], model=target["model"], tier=tiers[tier_label]):
        raise ValueError("desktop_setting_unconfirmed")
    return f"Speed · {tier_label.capitalize()}"

def _outcome(status: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
    """What the Mac app shows after a change: the runtime's receipt, never a guess."""
    state = EffortState.of(receipt)
    timing = state.pending.applies.value if state and state.pending else "immediate"
    return {"status": status, "effort": state.in_use.value if state else None, "effort_display": state.label if state else "Standard",
            "pending_effort": _pending_view(state), "apply_timing": timing}


def _set_model(client: Any, target: Mapping[str, Any], provider: str, model: str, effort: str | None, *, persistent: bool = False) -> dict[str, Any]:
    """Send one selection. The runtime decides when it applies and refuses a mode the route lacks."""
    receipt = client.send("set_model", role=target["role"], provider=provider, model=model, effort=effort,
                          **({"mode": "persistent"} if persistent else {}))
    if not receipt or receipt.get("model") != model:
        raise ValueError("desktop_setting_unconfirmed")
    return receipt


def _apply_effort(client: Any, target: Mapping[str, Any], efforts: list[str], effort: object) -> dict[str, Any]:
    if not isinstance(effort, str) or effort not in efforts:
        raise ValueError("effort_unavailable")
    outcome = _outcome("", _set_model(client, target, target["provider"], target["model"], effort))
    return {**outcome, "status": outcome["effort_display"]}


def apply_picker_mutation(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], picker: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Apply structured popover or legacy flat model/effort/pending mutations cleanly."""
    client, model, provider = local.client, target["model"], target["provider"]
    current = picker.details.get(model, {})
    if args["field"] == "effort":
        if not current.get("selectable", True):
            raise ValueError("model_unavailable")
        requested = args["value"] if isinstance(args.get("value"), str) else args.get("effort")
        if args.get("action") in _PENDING_ACTIONS:
            if target.get("pending_effort") is None:
                raise ValueError("no_pending_effort")
            if args["action"] == "cancel_pending":
                requested = target["effort"]
        outcome = _apply_effort(client, target, list(current.get("efforts", ())), requested)
        return {**outcome, "status": "Pending effort canceled"} if args.get("action") == "cancel_pending" else outcome

    from .. import slash

    selected, requested_provider = args.get("model_id") or args.get("value"), args.get("provider_id")
    persistent, effort, tier = args.get("persistent_mode") is True, args.get("effort"), args.get("service_tier")
    details = picker.details
    if persistent and effort is not None:
        raise ValueError("effort_unavailable")
    if persistent and (state := _persistent(requested_provider or provider, selected)) is not SupportState.SUPPORTED:
        raise ValueError("persistent_mode_unsupported" if state is SupportState.UNSUPPORTED else "persistent_mode_unverified")
    target_provider = requested_provider if requested_provider is not None else provider
    same_target = (target_provider, selected) == (target["provider"], model)
    compacted: str | None = None

    def compact() -> None:
        nonlocal compacted
        compacted = slash.compact_before_model_switch(client)

    if target_provider != provider:
        if target.get("role") != "core" or owner["profile"]["core"] != provider:
            raise ValueError("desktop_settings_changed")
        provider, details = move_core(
            client, owner, target_provider, selected, effort=effort, tier=tier, before_assign=compact,
        )
    else:
        if selected not in picker.models:
            raise ValueError("model_unavailable")
        validate_choice(details[selected], effort, tier)
        if not same_target and target.get("role") == "core":
            compact()
    chosen = details[selected]
    change_tier = tier is not None and (not same_target or tier != subscriptions.tier_label(target.get("service_tier"), chosen))
    if same_target and effort is None and not persistent and change_tier:
        return {"status": _apply_tier(client, target, chosen, tier), "pending_effort": _pending_view(EffortState.of(target)), "apply_timing": "immediate"}
    receipt = _set_model(client, target, provider, selected, effort, persistent=persistent)
    outcome = _outcome("", receipt)
    if change_tier:
        _apply_tier(client, {**target, "provider": provider, "model": selected}, chosen, tier)
    suffix = " · Compacted" if compacted else ""
    return {**outcome, "status": f"Core · {selected} · {outcome['effort_display']} · {format_provider_label(provider)}{suffix}", "persistent_mode": persistent, "compacted": compacted is not None}


def settings_revision(run: str, epoch: str, owner: Mapping[str, Any], target: Mapping[str, Any] | None) -> str:
    """Names the settings a menu was drawn from. A fresh list of models alone leaves an earlier choice valid."""
    chosen = None if target is None else {key: value for key, value in target.items() if key not in _LISTS}
    return digest(canonical([run, epoch, owner.get("profile_revision"), chosen]))


def desktop_thread_picker_payload(local: Any, owner: Mapping[str, Any], targets: Mapping[str, Any], epoch: str) -> dict[str, Any]:
    """The `model_picker` of a frame, from the lists the runtime keeps. No provider is asked."""
    from .kept_lists import kept_lists

    target = targets.get("core")
    if not isinstance(target, Mapping) or not target.get("model"):
        return {}
    revision, provider = settings_revision(local.client.run, epoch, owner, target), str(target["provider"])
    signed_out = signed_out_providers()
    try:
        lists = local.model_lists = kept_lists(local.client, target, signed_out, local.model_lists)
    except ValueError as error:
        # A frame without a menu leaves the one that the app shows. The thread itself does not wait for it.
        _LOG.warning("model list not read: provider=%s cause=%s", provider, error)
        return {}
    return {"model_picker": build_picker_snapshot(
        local, owner, target, revision, lists.details, list(lists.details), signed_out=signed_out,
        provider_key=next((key for key, name in subscriptions.ROUTE_BINDINGS.items() if name == provider), None),
        others=lists.others)}
