"""Desktop ModelPickerPopover bridge for live catalog snapshots and mutations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import subscriptions
from ..core_eligibility import projected_core_refusal
from ..model_capabilities import documented_capability
from ..model_catalog import SupportState
from ..model_runtime.reasoning_policy import (EffortChangeDisposition, ReasoningBinding, ReasoningEffortController,
    RouteReasoningCapabilities, UpdateSupport, format_effort_label, parse_effort)
from ..model_runtime.reasoning_state import VERIFIED_PERSISTENT_MODELS, PersistentReasoningRoute, PersistentReasoningUnsupportedError
from ..model_ui.picker import UnifiedModelPicker
from ..model_ui.picker_types import PendingEffortView, format_provider_label
from ..model_ui.rate_limits import RateLimitTracker
from ..model_ui.tui_picker import TuiModelPicker
from .storage import canonical, digest

__all__ = ("apply_picker_mutation", "build_picker_snapshot", "desktop_thread_picker_payload", "validate_picker_args")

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
_SUPPORT_MAP = {
    True: UpdateSupport.VERIFIED_CACHE_SAFE, SupportState.SUPPORTED: UpdateSupport.VERIFIED_CACHE_SAFE,
    "supported": UpdateSupport.VERIFIED_CACHE_SAFE, "verified_cache_safe": UpdateSupport.VERIFIED_CACHE_SAFE,
    False: UpdateSupport.UNSUPPORTED, SupportState.UNSUPPORTED: UpdateSupport.UNSUPPORTED,
    "unsupported": UpdateSupport.UNSUPPORTED, SupportState.UNKNOWN: UpdateSupport.UNKNOWN, "unknown": UpdateSupport.UNKNOWN,
}
_STORE_NS = "picker-reasoning"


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

def _has_history(owner: Mapping[str, Any], target: Mapping[str, Any]) -> bool:
    return bool(target["has_history"]) if isinstance(target.get("has_history"), bool) else (type(owner.get("cursor")) is int and owner["cursor"] > 0)

def _persistent_verified(target: Mapping[str, Any], details: Mapping[str, Any], model_id: str) -> bool:
    if model_id not in VERIFIED_PERSISTENT_MODELS:
        return False
    for src in (details, target):
        if isinstance(src.get("persistent_mode_available"), bool):
            return bool(src["persistent_mode_available"])
    doc = documented_capability(model_id)
    return bool(doc is not None and doc.affordances.persistent_reasoning is SupportState.SUPPORTED)


def _session_state(local: Any, role: str, update: Mapping[str, Any] | None = None) -> dict[str, Any]:
    key, mem = f"{local.client.run}:{role}", getattr(local, "picker_session_state", None)
    if update is not None:
        if not isinstance(mem, dict):
            mem = {}
            local.picker_session_state = mem
        mem[key] = dict(update)
        if callable(getattr(local, "edit", None)):
            try:
                with local.edit(_STORE_NS) as data:
                    data["sessions"] = {**(data.get("sessions") or {}), key: dict(update)}
            except (OSError, ValueError):
                pass
        return dict(update)
    if isinstance(mem, dict) and key in mem:
        return dict(mem[key])
    if callable(getattr(local, "get", None)):
        try:
            stored = local.get(_STORE_NS)
            entry = (stored.get("sessions") or {}).get(key) if isinstance(stored, Mapping) else None
            if isinstance(entry, Mapping):
                return dict(entry)
        except (OSError, ValueError):
            pass
    return {}


def _effort_caps(owner: Mapping[str, Any], target: Mapping[str, Any], details: Mapping[str, Any], role: str, model_id: str, persistent: bool) -> RouteReasoningCapabilities | None:
    try:
        supported = [parse_effort(str(x)) for x in (details.get("efforts", ()) if "effort" in target else ())]
    except ValueError:
        return None
    if not supported:
        return None
    raw_default = details.get("default") or target.get("effort")
    try:
        parsed = parse_effort(raw_default) if isinstance(raw_default, str) else supported[0]
        default_effort = parsed if parsed in supported else supported[0]
    except ValueError:
        default_effort = supported[0]
    doc = documented_capability(model_id)
    raws = (details.get("cache_preserving_effort_change"), target.get("cache_preserving_effort_change"), doc.affordances.cache_preserving_effort_change if doc else None)
    support = next((r if isinstance(r, UpdateSupport) else _SUPPORT_MAP[r] for r in raws if isinstance(r, UpdateSupport) or r in _SUPPORT_MAP), UpdateSupport.UNKNOWN)
    acct = str(target.get("account_id") or (owner.get("profile") or {}).get("account_id") or target.get("provider") or "owner")
    binding = ReasoningBinding(account_id=acct, role=role, model_id=model_id, mode="persistent" if persistent else "standard", transport="responses")
    return RouteReasoningCapabilities(binding=binding, supported_efforts=frozenset(supported), default_effort=default_effort, update_support=support, single_agent_responses=True)


def _resolve_controller(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], details: Mapping[str, Any], role: str = "core") -> tuple[ReasoningEffortController | None, bool]:
    model_id, provider_id, saved = str(target.get("model") or ""), str(target.get("provider") or ""), _session_state(local, role)
    persistent = bool(saved.get("persistent_mode") and saved.get("model_id") == model_id and saved.get("provider_id") == provider_id)
    caps = _effort_caps(owner, target, details, role, model_id, persistent)
    if caps is None:
        return None, persistent
    history, snap = _has_history(owner, target), saved.get("controller_snapshot")
    if isinstance(snap, Mapping) and saved.get("model_id") == model_id and saved.get("provider_id") == provider_id:
        ctrl = ReasoningEffortController.restore(snap, caps)
        if ctrl.pending_intent is None and isinstance(target.get("effort"), str):
            try:
                parsed = parse_effort(target["effort"])
                if parsed in caps.supported_efforts and parsed != ctrl.effective_effort:
                    return ReasoningEffortController(caps, initial_effort=parsed, has_history=history), persistent
            except ValueError:
                pass
        return (ReasoningEffortController.restore(dict(ctrl.snapshot(), has_history=True), caps) if history and not ctrl.has_history else ctrl), persistent
    return ReasoningEffortController(caps, initial_effort=target.get("effort") or details.get("default"), has_history=history), persistent


def _pending_view(ctrl: ReasoningEffortController | None) -> dict[str, Any] | None:
    return PendingEffortView(ctrl.effective_effort, ctrl.pending_intent.target_effort, ctrl.display_state()).to_payload() if ctrl and ctrl.pending_intent else None

def _effort_label(effort: str | None) -> str:
    if not effort:
        return "Standard"
    try:
        return format_effort_label(parse_effort(effort))
    except ValueError:
        return effort.capitalize()

def _option_row(provider_id: str, model_id: str, details: Mapping[str, Any], target: Mapping[str, Any], *, is_current: bool, is_first: bool) -> dict[str, Any]:
    doc = documented_capability(model_id)
    efforts = list(details.get("efforts", ())) if "effort" in target else []
    tiers = list(details.get("service_tiers", {})) if "service_tier" in target else []
    persistent_ok = _persistent_verified(target, details, model_id)
    summary = ([f"{doc.context_tokens // 1000}k ctx"] if doc and doc.context_tokens else []) + (["/".join(m.value for m in doc.upstream_inputs)] if doc and doc.upstream_inputs else [])
    return {
        "provider_id": provider_id, "provider_label": format_provider_label(provider_id), "model_id": model_id,
        "display_name": details.get("label") or (doc.display_name if doc else model_id),
        "cost_basis": "ChatGPT Subscription" if provider_id == "chatgpt-subscription" else format_provider_label(provider_id),
        "capabilities": {"summary": summary}, "supported_efforts": efforts, "default_effort": details.get("default") if efforts else None,
        "persistent_mode_available": persistent_ok,
        "persistent_mode_disabled_reason": "Unverified route" if (model_id in VERIFIED_PERSISTENT_MODELS and not persistent_ok) else None,
        "supported_tiers": tiers, "default_tier": details.get("tier") or (tiers[0] if tiers else None),
        "is_default": bool(doc.route_default) if doc else is_first, "is_current": is_current, "selectable": True, "disabled_reason": None,
    }


def build_picker_snapshot(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], revision: str, details: Mapping[str, Any], models: list[str], *, provider_key: str | None, chatgpt_connected: bool, role: str = "core") -> dict[str, Any]:
    """Build combined UnifiedModelPickerSnapshot + legacy flat desktop-options payload."""
    provider_id, current_model = str(target.get("provider") or ""), str(target.get("model") or "")
    local.desktop_picker_catalog = {"run": local.client.run, "provider_id": provider_id, "details": {k: dict(v) for k, v in details.items()},
                                    "models": list(models), "provider_key": provider_key, "chatgpt_connected": chatgpt_connected}
    cur_details = details.get(current_model, {})
    efforts = list(cur_details.get("efforts", ())) if "effort" in target else []
    speeds = list(cur_details.get("service_tiers", {})) if "service_tier" in target else []
    speed = subscriptions.tier_label(target.get("service_tier"), cur_details)
    perm_mode = _PERM_MODES.get(str((owner.get("profile") or {}).get("permissions", "manual")), "approval_required")

    unified = _attached_unified(local)
    if unified is not None and role in unified.roles:
        proj = unified.projection(role).to_desktop_payload()
        selected, options, origin = proj["current"], proj["options"], proj.get("catalog_origin") or "live"
        role_kind, target_label, plus_target = proj["role_kind"], proj["target_label"], proj.get("plus_role_target", "core")
        perm_mode, empty_reason = proj.get("permission_mode", perm_mode), proj.get("empty_state_reason")
    else:
        ctrl, persistent = _resolve_controller(local, owner, target, cur_details, role)
        eff_val = None if persistent else (ctrl.effective_effort.value if ctrl is not None else (target.get("effort") or cur_details.get("default")))
        eff_disp = "Persistent" if persistent else (ctrl.display_state() if ctrl is not None else _effort_label(eff_val))
        options = [_option_row(provider_id, m, details.get(m, {}), target, is_current=(m == current_model), is_first=(i == 0)) for i, m in enumerate(models)]
        cur_opt = next((row for row in options if row["is_current"]), None)
        selected = {
            "provider_id": provider_id, "provider_label": format_provider_label(provider_id), "model_id": current_model,
            "display_name": cur_opt["display_name"] if cur_opt else cur_details.get("label", current_model),
            "effort": eff_val, "effort_display": eff_disp, "pending_effort": _pending_view(ctrl),
            "persistent_mode": persistent, "service_tier": speed, "tier_display": speed.capitalize() if isinstance(speed, str) else "Standard",
        }
        origin, role_kind, target_label, plus_target, empty_reason = "live", ("core" if role == "core" else "side_agent"), role.capitalize(), "core", (None if options else "No models available")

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
    eff_val, speed_val = selected.get("effort"), selected.get("service_tier") or speed
    return {
        "revision": revision, "catalog_revision": revision, "catalog_origin": origin, "role": role, "role_kind": role_kind,
        "target_label": target_label, "options": options, "selected": selected,
        "selected_provider_id": selected.get("provider_id") or provider_id, "selected_model_id": selected.get("model_id") or current_model,
        "selected_effort": eff_val, "selected_service_tier": speed_val, "pending_effort": selected.get("pending_effort"),
        "persistent_mode": bool(selected.get("persistent_mode", False)), "effort_display": selected.get("effort_display") or _effort_label(eff_val),
        "usage_windows": _usage_windows(local, owner), "plus_role_target": plus_target, "permission_mode": perm_mode,
        "empty_state_reason": empty_reason, "current": current_model, "choices": list(models), "provider": provider_key,
        "chatgpt": chatgpt_connected, "labels": {k: v.get("label", k) for k, v in details.items()},
        "efforts": efforts, "effort": eff_val or cur_details.get("default") or "default", "speed": speed_val, "speeds": speeds,
    }


def _apply_tier(client: Any, target: Mapping[str, Any], details: Mapping[str, Any], tier_label: str) -> str:
    tiers = details.get("service_tiers", {})
    if tier_label not in tiers:
        raise ValueError("speed_unavailable")
    if not client.send("set_service_tier", role=target["role"], provider=target["provider"], model=target["model"], tier=tiers[tier_label]):
        raise ValueError("desktop_setting_unconfirmed")
    return f"Speed · {tier_label.capitalize()}"

def _outcome(status: str, effort: str | None, display: str, pending: dict[str, Any] | None, timing: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "effort": effort, "effort_display": display, "pending_effort": pending, "apply_timing": timing, **extra}

def _apply_effort(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], picker: Any, details: Mapping[str, Any], requested: str, role: str = "core") -> dict[str, Any]:
    ctrl, _ = _resolve_controller(local, owner, target, details, role)
    timing = "immediate"
    if ctrl is not None:
        dec = ctrl.request_effort_change(requested)
        _session_state(local, role, {"controller_snapshot": ctrl.snapshot(), "persistent_mode": False, "provider_id": target["provider"], "model_id": target["model"]})
        if dec.disposition is EffortChangeDisposition.DEFERRED_UNTIL_COMPACTION:
            return _outcome(dec.display_state, dec.effective_effort.value, dec.display_state, _pending_view(ctrl), "after_compaction")
        if dec.disposition is EffortChangeDisposition.CLEARED_PENDING:
            return _outcome("Pending effort canceled", dec.effective_effort.value, dec.display_state, None, "immediate")
        if dec.disposition is EffortChangeDisposition.STAGED_CONFIGURATION_UPDATE:
            timing = "next_turn"
    picker.requested, picker.requested_effort = target["model"], requested
    receipt = picker.select()
    if not receipt:
        raise ValueError("desktop_setting_unconfirmed")
    return _outcome(receipt["outcome"], requested, _effort_label(requested), None, timing)


def apply_picker_mutation(local: Any, owner: Mapping[str, Any], target: Mapping[str, Any], picker: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Apply structured popover or legacy flat model/effort/pending mutations cleanly."""
    field, role, model = args["field"], args.get("role", "core"), target["model"]
    details, efforts = picker.details.get(model, {}), (list(picker.details.get(model, {}).get("efforts", ())) if "effort" in target else [])
    unified = _attached_unified(local)
    if field == "effort" and args.get("action") in _PENDING_ACTIONS:
        sub = args["action"]
        if unified is not None and role in unified.roles:
            b = unified.cancel_pending_effort(role) if sub == "cancel_pending" else unified.revise_pending_effort(role, args.get("value") if isinstance(args.get("value"), str) else args["effort"])
            pending = b.pending_effort.to_payload() if b.pending_effort else None
            return _outcome("Pending effort canceled" if sub == "cancel_pending" else b.effort_display, b.effort.value if b.effort else None, b.effort_display, pending, "after_compaction" if pending else "immediate")
        ctrl, _ = _resolve_controller(local, owner, target, details, role)
        if ctrl is None or ctrl.pending_intent is None:
            raise ValueError("no_pending_effort")
        t_eff = ctrl.effective_effort if sub == "cancel_pending" else (args.get("value") if isinstance(args.get("value"), str) else args["effort"])
        if sub == "revise_pending" and t_eff not in efforts:
            raise ValueError("effort_unavailable")
        dec = ctrl.request_effort_change(t_eff)
        _session_state(local, role, {"controller_snapshot": ctrl.snapshot(), "persistent_mode": False, "provider_id": target["provider"], "model_id": model})
        pending = _pending_view(ctrl)
        return _outcome("Pending effort canceled" if sub == "cancel_pending" else dec.display_state, dec.effective_effort.value, dec.display_state, pending, "after_compaction" if pending else "immediate")
    if field == "effort":
        requested = args.get("value") if isinstance(args.get("value"), str) else args.get("effort")
        if not isinstance(requested, str) or requested not in efforts:
            raise ValueError("effort_unavailable")
        if unified is not None and role in unified.roles:
            rec = unified.select(role, provider_id=target["provider"], model_id=model, effort=requested)
            pending = unified.binding(role).pending_effort
            return _outcome(rec.effort_display, rec.effort.value if rec.effort else None, rec.effort_display, pending.to_payload() if pending else None, rec.apply_timing.value)
        return _apply_effort(local, owner, target, picker, details, requested, role)

    selected, req_provider, active_provider = args.get("model_id") or args.get("value"), args.get("provider_id"), target["provider"]
    cat_details, cat_models = picker.details, picker.models
    if req_provider is not None and req_provider != active_provider:
        key = next((k for k, v in subscriptions.BINDINGS.items() if req_provider in (k, v)), None)
        if not key:
            raise ValueError("provider_unavailable")
        if key == "codex" and subscriptions.codex().state != "Connected":
            raise ValueError("chatgpt_sign_in_required")
        active_provider = subscriptions.BINDINGS[key]
        cat_details = subscriptions.selectable_models(active_provider, local.workspace)
        cat_models = list(cat_details)
        if not isinstance(selected, str) or selected not in cat_models:
            raise ValueError("model_unavailable")
        subscriptions.assign(local.client, f"set {key} core", owner["profile"], owner["profile_revision"])
    elif not isinstance(selected, str) or selected not in cat_models:
        raise ValueError("model_unavailable")
    sel_details = cat_details.get(selected, {})
    sel_efforts = list(sel_details.get("efforts", ())) if "effort" in target else []
    persistent, req_effort, req_tier = bool(args.get("persistent_mode", False)), args.get("effort"), args.get("service_tier")
    if persistent:
        try:
            PersistentReasoningRoute(model_id=selected, transport="responses", persistent_reasoning_verified=_persistent_verified(target, sel_details, selected)).validate()
        except PersistentReasoningUnsupportedError as exc:
            raise ValueError("persistent_mode_unavailable") from exc
        if req_effort is not None:
            raise ValueError("effort_unavailable")
    elif req_effort is not None and sel_efforts and req_effort not in sel_efforts:
        raise ValueError("effort_unavailable")
    same_model, cur_speed = (selected == model and active_provider == target["provider"]), subscriptions.tier_label(target.get("service_tier"), sel_details)
    if same_model and not persistent:
        if req_effort is not None and sel_efforts:
            res = _apply_effort(local, owner, target, picker, sel_details, req_effort, role)
            if req_tier and req_tier != cur_speed:
                _apply_tier(local.client, target, sel_details, req_tier)
            return res
        if req_tier and req_tier != cur_speed:
            return {"status": _apply_tier(local.client, target, sel_details, req_tier), "pending_effort": None, "apply_timing": "immediate"}
    eff = None if persistent else (req_effort or (sel_details.get("default") if sel_efforts else None))
    caps = _effort_caps(owner, target, sel_details, role, selected, persistent)
    new_state: dict[str, Any] = {"persistent_mode": persistent, "provider_id": active_provider, "model_id": selected}
    if caps is not None and not persistent:
        new_state["controller_snapshot"] = ReasoningEffortController(caps, initial_effort=eff, has_history=_has_history(owner, target)).snapshot()
    _session_state(local, role, new_state)
    if persistent or active_provider != target["provider"]:
        if not local.client.send("set_model", role=target["role"], provider=active_provider, model=selected, effort=eff):
            raise ValueError("desktop_setting_unconfirmed")
        status = f"Core · {selected} · {'Persistent' if persistent else _effort_label(eff)}"
    else:
        picker.requested, picker.requested_effort = selected, eff
        receipt = picker.select()
        if not receipt:
            raise ValueError("desktop_setting_unconfirmed")
        status = receipt["outcome"]
    if req_tier and req_tier != cur_speed:
        _apply_tier(local.client, dict(target, provider=active_provider, model=selected), sel_details, req_tier)
    return _outcome(status, eff, "Persistent" if persistent else _effort_label(eff), None, "immediate", persistent_mode=persistent)


def desktop_thread_picker_payload(local: Any, owner: Mapping[str, Any], targets: Mapping[str, Any], epoch: str) -> dict[str, Any]:
    """Project live `model_picker` snapshot for `_desktop_thread` without querying providers."""
    target = targets.get("core")
    if not isinstance(target, Mapping) or not target.get("model"):
        return {}
    revision = digest(canonical([local.client.run, epoch, owner.get("profile_revision"), target]))
    cached, provider_id = getattr(local, "desktop_picker_catalog", None), str(target.get("provider") or "")
    if isinstance(cached, Mapping) and cached.get("run") == local.client.run and cached.get("provider_id") == provider_id:
        details, models, provider_key, chatgpt_ok = cached["details"], list(cached["models"]), cached.get("provider_key"), bool(cached.get("chatgpt_connected", False))
    else:
        model_id, doc = str(target["model"]), documented_capability(str(target["model"]))
        entry: dict[str, Any] = {"label": doc.display_name if doc else model_id}
        if "effort" in target:
            effs = [e.value for e in doc.harness_picker_efforts] if doc and doc.harness_picker_efforts else ([target["effort"]] if target.get("effort") else [])
            if effs:
                entry["efforts"], entry["default"] = effs, target.get("effort") or effs[0]
        if "service_tier" in target:
            entry["service_tiers"], entry["tier"] = {"standard": "default"}, subscriptions.tier_label(target.get("service_tier"), {"tier": "standard"}) or "standard"
        details, models, provider_key, chatgpt_ok = {model_id: entry}, [model_id], next((k for k, v in subscriptions.BINDINGS.items() if v == provider_id), None), False
    return {"model_picker": build_picker_snapshot(local, owner, target, revision, details, models, provider_key=provider_key, chatgpt_connected=chatgpt_ok)}
