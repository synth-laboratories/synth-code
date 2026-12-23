"""Desktop ModelPickerPopover bridge for live catalog snapshots and mutations."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import codex_sub, model_refresh, subscriptions
from ..core_eligibility import projected_core_refusal
from ..model_capabilities import documented_capability
from ..effort_state import EffortState
from ..model_catalog import SupportState
from ..model_routes import model_route
from ..model_ui.picker import UnifiedModelPicker
from ..model_ui.picker_types import format_provider_label
from ..model_ui.rate_limits import RateLimitTracker
from ..model_ui.tui_picker import TuiModelPicker
from .storage import canonical, digest

__all__ = ("OtherProviders", "apply_picker_mutation", "build_picker_snapshot", "desktop_thread_picker_payload", "other_providers", "validate_picker_args")

_FIELDS = frozenset({"permissions", "provider", "model", "speed", "effort"})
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
    if "revision" not in args or (field in ("permissions", "provider") and keys != _STRICT_LEGACY):
        raise ValueError("invalid_arguments")
    if field in ("permissions", "provider"):
        return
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
            or any(k in args and not _nonempty(args[k]) for k in ("model_id", "provider_id"))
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

def _usage_windows(local: Any, owner: Mapping[str, Any]) -> list[dict[str, Any]]:
    for h in (local, getattr(local, "client", None)):
        tracker = getattr(h, "rate_limit_tracker", None)
        if isinstance(tracker, RateLimitTracker):
            active = next((s for s in tracker.summary().to_desktop_payload().get("connected_subscriptions", ()) if s.get("is_active_core")), None)
            if active:
                return list(active.get("windows", ()))
    raw = owner.get("usage_windows")
    return [dict(item) for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []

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
    efforts = list(details.get("efforts", ())) if "effort" in target else []
    tiers = list(details.get("service_tiers", {})) if "service_tier" in target else []
    persistent = _persistent(provider_id, model_id)
    summary = ([f"{doc.context_tokens // 1000}k ctx"] if doc and doc.context_tokens else []) + (["/".join(m.value for m in doc.upstream_inputs)] if doc and doc.upstream_inputs else [])
    return {
        "provider_id": provider_id, "provider_label": format_provider_label(provider_id), "model_id": model_id,
        "display_name": details.get("label") or (doc.display_name if doc else model_id),
        "cost_basis": details.get("cost", format_provider_label(provider_id)),
        "capabilities": {"summary": summary}, "supported_efforts": efforts, "default_effort": details.get("default") if efforts else None,
        "persistent_mode_available": persistent is SupportState.SUPPORTED,
        "persistent_mode_disabled_reason": _PERSISTENT_REASON.get(persistent),
        "supported_tiers": tiers, "default_tier": details.get("tier") or (tiers[0] if tiers else None),
        "is_default": bool(doc.route_default) if doc else is_first, "is_current": is_current,
        "selectable": details.get("selectable", True), "disabled_reason": details.get("reason"), "remedy": details.get("remedy"),
    }


_CHATGPT, _SYNTH = subscriptions.BINDINGS["codex"], subscriptions.BINDINGS["synth"]
_ANY_TARGET: Mapping[str, Any] = {"effort": None, "service_tier": None}


@dataclass(frozen=True, slots=True)
class OtherProviders:
    """What Core may move to besides its provider: the models of OPTIONS, and the accounts that wait for a sign-in."""

    options: tuple[Mapping[str, Any], ...] = ()
    sign_in: tuple[Mapping[str, Any], ...] = ()


def _model_names(models: Iterable[str]) -> list[str]:
    names = ((model, documented_capability(model)) for model in models)
    return [doc.display_name if doc else model for model, doc in names]


def _offered(client: Any, provider: str, wanted: object = None) -> Mapping[str, Mapping[str, Any]]:
    """The rows the runtime keeps for PROVIDER. It asks the provider only if they do not offer WANTED, or any model."""
    rows = model_refresh.kept_models(client, provider)
    if any(row.get("selectable") and wanted in (None, model) for model, row in rows.items()):
        return rows
    return model_refresh.selectable_models(client, provider)


def other_providers(client: Any, target: Mapping[str, Any], *, chatgpt_connected: bool, synth_connected: bool = True) -> OtherProviders:
    """The models of the providers that TARGET does not use. A provider that cannot be read takes no other one away."""
    options: list[Mapping[str, Any]] = []
    sign_in: list[Mapping[str, Any]] = []
    signed_out = ({} if synth_connected else {_SYNTH: "synth"}) | ({} if chatgpt_connected else {_CHATGPT: "chatgpt"})
    for provider, models in target.get("supported_by_provider", {}).items():
        if provider in signed_out:
            missing = provider == _CHATGPT and codex_sub.codex_binary() is None
            sign_in.append({"provider": signed_out[provider], "label": format_provider_label(provider), "models": _model_names(models),
                            "missing": codex_sub.CODEX_MISSING if missing else None})
        elif provider != target.get("provider"):
            try:
                rows = _offered(client, provider)
            except ValueError:
                continue
            options += [_option_row(provider, model, row, _ANY_TARGET, is_current=False, is_first=False)
                        for model, row in rows.items() if row["selectable"]]
    return OtherProviders(tuple(options), tuple(sign_in))


def build_picker_snapshot(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], revision: str, details: Mapping[str, Any], models: list[str], *, provider_key: str | None, chatgpt_connected: bool, role: str = "core",
                          others: OtherProviders = OtherProviders()) -> dict[str, Any]:
    """Build combined UnifiedModelPickerSnapshot + legacy flat desktop-options payload."""
    provider_id, current_model = str(target.get("provider") or ""), str(target.get("model") or "")
    local.desktop_picker_catalog = {"run": local.client.run, "provider_id": provider_id, "details": {k: dict(v) for k, v in details.items()},
                                    "models": list(models), "provider_key": provider_key, "chatgpt_connected": chatgpt_connected, "others": others}
    cur_details = details.get(current_model, {})
    efforts = list(cur_details.get("efforts", ())) if "effort" in target else []
    speeds = list(cur_details.get("service_tiers", {})) if "service_tier" in target else []
    speed = subscriptions.tier_label(target.get("service_tier"), cur_details)
    perm_mode = _PERM_MODES.get(str((owner.get("profile") or {}).get("permissions", "manual")), "approval_required")

    state = EffortState.of(target)
    effort_view = {"effort": state.in_use.value if state else None, "effort_display": state.label if state else "Standard", "pending_effort": _pending_view(state), "persistent_mode": False}
    unified = _attached_unified(local)
    if unified is not None and role in unified.roles:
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
    eff_val, speed_val = selected.get("effort"), selected.get("service_tier") or speed
    return {
        "revision": revision, "catalog_revision": revision, "catalog_origin": origin, "role": role, "role_kind": role_kind,
        "target_label": target_label, "options": options, "selected": selected, "sign_in": list(others.sign_in),
        "selected_provider_id": selected.get("provider_id") or provider_id, "selected_model_id": selected.get("model_id") or current_model,
        "selected_effort": eff_val, "selected_service_tier": speed_val, "pending_effort": selected.get("pending_effort"),
        "persistent_mode": bool(selected.get("persistent_mode", False)), "effort_display": selected["effort_display"],
        "usage_windows": _usage_windows(local, owner), "plus_role_target": plus_target, "permission_mode": perm_mode,
        "empty_state_reason": empty_reason, "current": current_model, "choices": list(models), "provider": provider_key,
        "chatgpt": chatgpt_connected, "labels": {k: v.get("label", k) for k, v in details.items()},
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


def _provider_catalog(local: Any, owner: Mapping[str, Any], provider: str, model: object) -> tuple[str, Mapping[str, Any]]:
    """Move Core to another provider that offers `model`."""
    key = next((k for k, v in subscriptions.BINDINGS.items() if provider in (k, v)), None)
    if not key:
        raise ValueError("provider_unavailable")
    if key == "codex" and subscriptions.codex().state != "Connected":
        raise ValueError("chatgpt_sign_in_required")
    details = _offered(local.client, subscriptions.BINDINGS[key], model)
    if not details.get(model, {}).get("selectable", False):
        raise ValueError("model_unavailable")
    subscriptions.assign(local.client, f"set {key} {subscriptions.core_scope(owner['profile'], key)}", owner["profile"], owner["profile_revision"])
    return subscriptions.BINDINGS[key], details


def apply_picker_mutation(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], picker: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Apply structured popover or legacy flat model/effort/pending mutations cleanly."""
    client, model, provider = local.client, target["model"], target["provider"]
    current = picker.details.get(model, {})
    if args["field"] == "effort":
        requested = args["value"] if isinstance(args.get("value"), str) else args.get("effort")
        if args.get("action") in _PENDING_ACTIONS:
            if target.get("pending_effort") is None:
                raise ValueError("no_pending_effort")
            if args["action"] == "cancel_pending":
                requested = target["effort"]
        outcome = _apply_effort(client, target, list(current.get("efforts", ())), requested)
        return {**outcome, "status": "Pending effort canceled"} if args.get("action") == "cancel_pending" else outcome

    selected, requested_provider = args.get("model_id") or args.get("value"), args.get("provider_id")
    persistent, effort, tier = args.get("persistent_mode") is True, args.get("effort"), args.get("service_tier")
    details = picker.details
    if persistent and effort is not None:
        raise ValueError("effort_unavailable")
    if persistent and (state := _persistent(requested_provider or provider, selected)) is not SupportState.SUPPORTED:
        raise ValueError("persistent_mode_unsupported" if state is SupportState.UNSUPPORTED else "persistent_mode_unverified")
    if requested_provider is not None and requested_provider != provider:
        provider, details = _provider_catalog(local, owner, requested_provider, selected)
    elif selected not in picker.models:
        raise ValueError("model_unavailable")
    chosen = details[selected]
    if not chosen.get("selectable", True):
        raise ValueError("model_unavailable")
    if effort is not None and effort not in chosen.get("efforts", ()):
        raise ValueError("effort_unavailable")
    same_target = (provider, selected) == (target["provider"], model)
    change_tier = tier is not None and tier != subscriptions.tier_label(target.get("service_tier"), chosen)
    if same_target and effort is None and not persistent and change_tier:
        return {"status": _apply_tier(client, target, chosen, tier), "pending_effort": _pending_view(EffortState.of(target)), "apply_timing": "immediate"}
    receipt = _set_model(client, target, provider, selected, effort, persistent=persistent)
    outcome = _outcome("", receipt)
    if change_tier:
        _apply_tier(client, {**target, "provider": provider, "model": selected}, chosen, tier)
    return {**outcome, "status": f"Core · {selected} · {outcome['effort_display']}", "persistent_mode": persistent}


def desktop_thread_picker_payload(local: Any, owner: Mapping[str, Any], targets: Mapping[str, Any], epoch: str) -> dict[str, Any]:
    """Project live `model_picker` snapshot for `_desktop_thread` without querying providers."""
    target = targets.get("core")
    if not isinstance(target, Mapping) or not target.get("model"):
        return {}
    revision = digest(canonical([local.client.run, epoch, owner.get("profile_revision"), target]))
    cached, provider_id = getattr(local, "desktop_picker_catalog", None), str(target.get("provider") or "")
    others = OtherProviders()
    if isinstance(cached, Mapping) and cached.get("run") == local.client.run and cached.get("provider_id") == provider_id:
        details, models, provider_key, chatgpt_ok = cached["details"], list(cached["models"]), cached.get("provider_key"), bool(cached.get("chatgpt_connected", False))
        others = cached.get("others", others)
    else:
        model_id, doc = str(target["model"]), documented_capability(str(target["model"]))
        entry: dict[str, Any] = {"label": doc.display_name if doc else model_id}
        if "effort" in target:
            entry["efforts"], entry["default"] = [target["effort"]], target["effort"]
        if "service_tier" in target:
            entry["service_tiers"], entry["tier"] = {"standard": "default"}, subscriptions.tier_label(target.get("service_tier"), {"tier": "standard"}) or "standard"
        details, models, provider_key, chatgpt_ok = {model_id: entry}, [model_id], next((k for k, v in subscriptions.BINDINGS.items() if v == provider_id), None), False
    return {"model_picker": build_picker_snapshot(local, owner, target, revision, details, models, provider_key=provider_key, chatgpt_connected=chatgpt_ok, others=others)}
