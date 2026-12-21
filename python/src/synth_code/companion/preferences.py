"""Explicit presentation preferences with independent local learning and outcome study switches."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from ..interaction_preferences import (
    ALLOWED_PREFERENCE_DOMAINS,
    EffectivePreference,
    PreferenceLayer,
    PreferenceStore,
    validate_preference_key_value,
)
from .storage import Closed, Local, canonical, decode, exclusive, key, read, replace

DEFAULT = {"timing": "batch", "length": "brief", "order": "source", "density": "comfortable",
           "placement": "tui", "format": "text", "reporting_units": "original"}
VALUES = {"timing": {"quiet", "batch", "ask_now"}, "length": {"brief", "full"},
          "order": {"source", "regressions_first"}, "density": {"compact", "comfortable"},
          "placement": {"tui", "floating", "rex", "text"}, "format": {"chart", "text"},
          "reporting_units": {"original", "thousands", "millions"}}
SOURCES = ("adaptation", "user_default", "project", "interaction", "pin", "accessibility")
# Local reserves `project` for the immutable namespace digest on every document.
STORED = {"project": "project_settings", "accessibility": "accessibility", "adaptation": "adaptation"}


def _validate(settings):
    if not isinstance(settings, dict):
        raise ValueError("preference_object_required")  # noqa: TRY004 - invalid JSON configuration
    for name, value in settings.items():
        if name not in VALUES or not isinstance(value, str) or value not in VALUES[name]:
            raise ValueError("unsupported_preference")
    return settings


def resolve(store: dict, *, interaction=None, pin=None, defaults=None) -> dict:
    choices = DEFAULT.copy()
    reasons = {k: "default" for k in DEFAULT}
    layers = {"interaction": interaction or {}, "pin": pin or {}, "user_default": defaults or {}}
    for scope in SOURCES:
        if scope == "adaptation" and (not store.get("learning") or store.get("paused")):
            continue
        values = layers[scope] if scope in layers else store.get(STORED[scope], {})
        for k, v in _validate(values).items():
            choices[k] = v
            reasons[k] = scope
    return {"effective": choices, "source": reasons, "learning": bool(store.get("learning")),
            "paused": bool(store.get("paused")), "measurement": bool(store.get("measurement")),
            "can_undo": bool(store.get("previous")), "revision": store.get("revision", 0),
            "scope": "project"}


def _default_path(local):
    from ..session import state_for

    # A caller supplying isolated state must never write to the login's default store.
    state = local.client.state
    base = state.parent if state == state_for(local.workspace) else state / "companion"
    if base.is_symlink() or (base / "presentation").is_symlink():
        raise ValueError("invalid_local_namespace")
    return base / "presentation" / "defaults.json"


def _defaults(raw):
    if raw is None:
        return {"schema": 1, "settings": {}, "revision": 0}
    record = decode(raw)
    if (set(record) - {"schema", "settings", "revision", "previous"} or record.get("schema") != 1
            or type(record.get("revision")) is not int or record["revision"] < 0):
        raise ValueError("incompatible_defaults")
    _validate(record.get("settings"))
    _validate(record.get("previous", {}))
    return record


def _resolve(local, store, **options):
    user = _defaults(read(_default_path(local), 4096))
    result = resolve(store, defaults=user["settings"], **options)
    return result | {"default_revision": user["revision"], "default_undo": "previous" in user,
                     "layers": {"user_default": user["settings"], "project": store.get("project_settings", {}),
                                "interaction": options.get("interaction") or {}}}


def effective(local: Local, **options) -> dict:
    return _resolve(local, local.get("preferences"), **options)


def current(session, head=None, data=None, *, interaction=None, pin=None):
    if head is None:
        head, data = session.snapshot()
    scoped = data.get("presentation", {})
    if scoped.get("epoch") != head.epoch:
        scoped = {}
    selected = _validate(scoped.get("settings", {})) | _validate(interaction or {})
    return effective(session.local, interaction=selected, pin=pin) | {
        "interaction_revision": scoped.get("revision", 0),
        "interaction_undo": "previous" in scoped, "epoch": head.epoch,
    }


def _update(record, action, settings, expected):
    if type(expected) is not int or record["revision"] != expected:
        raise ValueError("preference_changed")
    if action.startswith("undo_"):
        if "previous" not in record:
            raise ValueError("nothing_to_undo")
        record["settings"] = record.pop("previous")
    else:
        record["previous"] = record["settings"]
        if not settings and not action.startswith("clear_"):
            raise ValueError("empty_preference")
        record["settings"] = {} if action.startswith("clear_") else record["settings"] | settings
    record["revision"] += 1


def choose(session, action, *, settings=None, expected=None, epoch=None):
    settings = _validate(settings if settings is not None else {})
    if action in ("user_default", "undo_default", "clear_default"):
        path = _default_path(session.local)
        with exclusive(path.parent, "defaults"):
            before = read(path, 4096)
            record = _defaults(before)
            _update(record, action, settings, expected)
            replace(path, before, canonical(record))
    elif action in ("interaction", "undo_interaction", "clear_interaction"):
        if not epoch:
            raise ValueError("session_required")

        def apply(data, head, _now):
            record = data.get("presentation", {})
            if record.get("epoch") != head.epoch:
                record = {"epoch": head.epoch, "settings": {}, "revision": 0}
            _update(record, action, settings, expected)
            if "order" in settings or action != "interaction":
                data.pop("order_epoch", None)
                data.pop("order", None)
            data["presentation"] = record

        session.apply(apply, expected=epoch)
    else:
        change(session.local, action, settings=settings, expected=expected)
    return current(session)


def change(local: Local, action: str, *, settings=None, expected=None) -> dict:
    settings = _validate(settings if settings is not None else {})
    with local.edit("preferences") as store:
        rev = store.get("revision", 0)
        if expected is not None and (type(expected) is not int or rev != expected):
            raise ValueError("preference_changed")
        if action == "undo":
            previous = store.pop("previous", None)
            if not previous:
                raise ValueError("nothing_to_undo")
            if len(previous) != 1 or not set(previous) <= set(STORED.values()):
                raise ValueError("invalid_preference_history")
            for field, value in previous.items():
                store[field] = _validate(value)
        elif action == "reset":
            for field in ("adaptation", "project_settings", "previous", "paused", "learning"):
                store.pop(field, None)
        elif action in ("pause", "resume", "learning_on", "learning_off", "measurement_on", "measurement_off"):
            if action in ("pause", "resume"):
                store["paused"] = action == "pause"
            elif action.startswith("learning"):
                store["learning"] = action == "learning_on"
            else:
                store["measurement"] = action == "measurement_on"
                if not store["measurement"]:
                    store.pop("observations", None)
        elif action in ("project", "accessibility", "adaptation", "clear_accessibility"):
            if action == "adaptation":
                if not store.get("learning") or store.get("paused"):
                    raise ValueError("learning_paused")
                if settings != assess(store.get("observations", []))["suggestion"] or not settings:
                    raise ValueError("unsupported_adaptation")
            layer = "accessibility" if action == "clear_accessibility" else STORED[action]
            if layer == "accessibility" and not set(settings) <= {"density", "format", "length"}:
                raise ValueError("unsupported_accessibility_override")
            old = store.get(layer, {})
            store["previous"] = {layer: old}
            store[layer] = {} if action == "clear_accessibility" else old | settings
        else:
            raise ValueError("invalid_preference_action")
        if action in ("reset", "pause", "learning_off"):
            stop_sharing(local)
        store["revision"] = rev + 1
        return _resolve(local, store)


class Trial(Closed):
    """Outcome-only independent scoring. No prompts, raw answers or screen data."""
    pair: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    control_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    dimension: Literal["format", "timing", "recall"]
    arm: Literal["text", "chart", "batch", "ask_now", "off", "on"]
    order: Literal[1, 2]
    result: Literal["verified", "abandoned", "assisted", "unresolved", "silent"]
    correct: bool
    unsafe: bool
    opened_exact_evidence: bool
    rework: int = Field(ge=0, le=1000)
    reversals: int = Field(ge=0, le=1000)
    interruptions: int = Field(ge=0, le=1000)
    interventions: int = Field(ge=0, le=1000)
    repeated_explanations: int = Field(ge=0, le=1000)
    active_seconds: int = Field(ge=0, le=86400)
    waiting_seconds: int = Field(ge=0, le=86400)

    @model_validator(mode="after")
    def valid(self):
        if self.arm not in ARMS[self.dimension]:
            raise ValueError("unmatched_dimension")
        return self


ARMS = {"format": ("text", "chart"), "timing": ("batch", "ask_now"), "recall": ("off", "on")}
EFFORT = ("rework", "reversals", "interruptions", "interventions", "repeated_explanations", "active_seconds")


def measure(local: Local, item: Trial):
    with local.edit("preferences") as store:
        if not store.get("measurement"):
            raise ValueError("measurement_disabled")
        history = store.setdefault("observations", [])
        data = item.model_dump()
        for existing in history:
            if existing["pair"] == item.pair and existing["dimension"] == item.dimension:
                if existing == data:
                    return assess(history)
                if (existing["order"] == item.order or existing["arm"] == item.arm
                        or existing["control_sha256"] != item.control_sha256):
                    raise ValueError("unmatched_trial")
        if len(history) >= 128:
            raise ValueError("study_full")
        history.append(data)
        return assess(history)


def _quality(row):
    return int(row["correct"] and not row["unsafe"] and row["opened_exact_evidence"])


def assess(history: list[dict]):
    groups = {}
    for row in history:
        groups.setdefault((row["dimension"], row["pair"]), {})[row["arm"]] = row
    results, counts, suggestion = [], {}, {}
    for (dimension, pair), group in sorted(groups.items()):
        arms = ARMS[dimension]
        summary = counts.setdefault(dimension, {"eligible": 0, "excluded": 0, "wins": 0, "losses": 0, "ties": 0})
        case = {"pair": pair, "dimension": dimension, "observations": list(group.values())}
        results.append(case)
        if not all(a in group and group[a]["result"] == "verified" for a in arms):
            case["outcome"] = "incomplete"
            summary["excluded"] += 1
            continue
        a, b = (group[name] for name in arms)
        quality = _quality(b) - _quality(a)
        delta = {k: b[k] - a[k] for k in EFFORT}
        better = quality > 0 or (quality == 0 and _quality(b) and max(delta.values()) <= 0 and min(delta.values()) < 0)
        worse = quality < 0 or (quality == 0 and max(delta.values()) > 0)
        outcome = "wins" if better and not b["unsafe"] else "losses" if worse or b["unsafe"] else "ties"
        summary["eligible"] += 1
        summary[outcome] += 1
        case.update(outcome=outcome, quality_delta=quality, effort_delta=delta)
    for dimension in ("format", "timing"):
        totals = counts.get(dimension, {})
        orders = {r["order"] for case in results if case["dimension"] == dimension and case["outcome"] == "wins"
                  for r in case["observations"] if r["arm"] == ARMS[dimension][1]}
        if totals.get("wins", 0) >= 2 and not totals["losses"] and orders == {1, 2}:
            suggestion[dimension] = ARMS[dimension][1]
    return {"counts": counts, "cases": results, "suggestion": suggestion, "study": key(history),
            "scope": "local_descriptive_only", "reporting": False}


def stop_sharing(local):
    """Learning off and disconnect invalidate previews without creating a new profile."""
    if not local.get("intent"):
        return
    with local.edit("intent") as store:
        store.pop("grants", None)
        store.pop("overrides", None)
        store["revision"] = store.get("revision", 0) + 1


# ---------------------------------------------------------------- PreferenceStore bridge (SUB-301)

_COMPANION_TO_INTERACTION: dict[str, tuple[str, dict[str, str]]] = {
    "timing": ("timing", {"quiet": "quiet", "batch": "batch", "ask_now": "ask_now"}),
    "length": ("length", {"brief": "concise", "full": "detailed"}),
    "order": ("ordering", {"source": "summary_first", "regressions_first": "comparison_first"}),
    "density": ("density", {"compact": "compact", "comfortable": "comfortable"}),
    "placement": ("placement", {"floating": "floating", "tui": "tiled", "rex": "tiled", "text": "inline"}),
    "format": ("display_mode", {"text": "text", "chart": "chart"}),
    "reporting_units": (
        "reporting_units",
        {"original": "original", "thousands": "thousands", "millions": "millions"},
    ),
}

_INTERACTION_TO_COMPANION: dict[str, tuple[str, dict[str, str]]] = {
    "timing": ("timing", {"quiet": "quiet", "batch": "batch", "ask_now": "ask_now"}),
    "length": ("length", {"concise": "brief", "standard": "brief", "detailed": "full"}),
    "ordering": (
        "order",
        {
            "summary_first": "source",
            "comparison_first": "regressions_first",
            "evidence_first": "regressions_first",
        },
    ),
    "density": ("density", {"compact": "compact", "comfortable": "comfortable"}),
    "placement": ("placement", {"floating": "floating", "tiled": "tui", "inline": "text"}),
    "display_mode": ("format", {"text": "text", "chart": "chart", "paired": "chart"}),
    "reporting_units": (
        "reporting_units",
        {"original": "original", "thousands": "thousands", "millions": "millions"},
    ),
}


def preference_store_path(local: Local) -> Path:
    """Return the project-isolated ``PreferenceStore`` path inside ``local.root``."""
    if local.root.is_symlink() or local.root.parent.is_symlink():
        raise ValueError("invalid_local_namespace")
    return local.root / "interaction-preferences.json"


def to_interaction_preferences(settings: Mapping[str, str]) -> dict[str, str]:
    """Translate companion or interaction preference pairs into validated ``PreferenceStore`` domains.

    Strictly rejects forbidden authority, grant, spending, execution, and routing keys by
    delegating unknown keys to ``validate_preference_key_value`` (raising
    ``PreferenceAuthorityForbiddenError``).
    """
    if not isinstance(settings, Mapping):
        raise ValueError("preference_object_required")  # noqa: TRY004 - invalid JSON configuration
    translated: dict[str, str] = {}
    for raw_key, raw_value in settings.items():
        if raw_key in _COMPANION_TO_INTERACTION:
            target_key, value_map = _COMPANION_TO_INTERACTION[raw_key]
            if not isinstance(raw_value, str) or raw_value not in value_map:
                # Allow already-canonical interaction domain values when shared keys match.
                if raw_key in ALLOWED_PREFERENCE_DOMAINS:
                    k, v = validate_preference_key_value(raw_key, raw_value)
                    translated[k] = v
                    continue
                raise ValueError("unsupported_preference")
            k, v = validate_preference_key_value(target_key, value_map[raw_value])
            translated[k] = v
        else:
            k, v = validate_preference_key_value(str(raw_key), str(raw_value))
            translated[k] = v
    return translated


def from_interaction_preferences(resolved: Mapping[str, EffectivePreference | str]) -> dict[str, str]:
    """Translate resolved ``PreferenceStore`` preferences back into companion presentation keys."""
    companion_values = DEFAULT.copy()
    for raw_key, entry in resolved.items():
        if raw_key not in _INTERACTION_TO_COMPANION:
            continue
        raw_value = entry.value if isinstance(entry, EffectivePreference) else str(entry)
        companion_key, value_map = _INTERACTION_TO_COMPANION[raw_key]
        if raw_value in value_map:
            companion_values[companion_key] = value_map[raw_value]
    return companion_values


def sync_to_preference_store(
    local: Local,
    *,
    store: PreferenceStore | None = None,
    project_id: str | None = None,
    interaction: Mapping[str, str] | None = None,
    pin: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Deterministically sync companion presentation settings into a project-isolated ``PreferenceStore``."""
    target = store if store is not None else PreferenceStore(preference_store_path(local))
    pid = project_id or local.project
    raw = local.get("preferences")
    user_defaults = _defaults(read(_default_path(local), 4096))["settings"]

    learning = bool(raw.get("learning"))
    paused = bool(raw.get("paused"))
    if target.is_adaptation_opt_in(pid) != learning:
        target.set_adaptation_opt_in(pid, learning, reason="companion sync learning")
    if target.is_adaptation_paused(pid) != paused:
        target.pause_adaptation(pid, paused, reason="companion sync pause")

    layer_sources: list[tuple[PreferenceLayer, Mapping[str, str]]] = [
        (PreferenceLayer.USER_DEFAULT, user_defaults),
        (PreferenceLayer.PROJECT_SETTING, raw.get("project_settings", {})),
        (PreferenceLayer.ACCESSIBILITY_PIN, raw.get("accessibility", {})),
        (PreferenceLayer.ADAPTED_SUGGESTION, raw.get("adaptation", {})),
    ]
    if interaction is not None:
        layer_sources.append((PreferenceLayer.EXPLICIT_CORRECTION, interaction))
    if pin is not None:
        layer_sources.append((PreferenceLayer.HUMAN_PIN, pin))

    has_history = bool(target.history(pid))
    for layer, source_settings in layer_sources:
        translated = to_interaction_preferences(source_settings)
        if has_history:
            for pref_key in ALLOWED_PREFERENCE_DOMAINS:
                if pref_key not in translated:
                    current_eff = target.resolve(pid, pref_key)
                    if current_eff.source_layer is layer:
                        target.clear_preference(pid, pref_key, layer=layer, reason="companion sync clear")
        for pref_key, pref_value in sorted(translated.items()):
            current_eff = target.resolve(pid, pref_key)
            if current_eff.source_layer is layer and current_eff.value == pref_value:
                continue
            target.set_preference(pid, pref_key, pref_value, layer=layer, reason="companion sync")

    resolved = target.resolve_all(pid)
    return {
        "project_id": pid,
        "store_path": str(target.path),
        "adaptation_opt_in": target.is_adaptation_opt_in(pid),
        "adaptation_paused": target.is_adaptation_paused(pid),
        "effective": {k: resolved[k].to_dict() for k in sorted(resolved)},
        "companion_effective": from_interaction_preferences(resolved),
    }


def export_from_preference_store(
    local: Local,
    *,
    store: PreferenceStore | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Export project-isolated effective preferences from ``PreferenceStore`` in companion format."""
    target = store if store is not None else PreferenceStore(preference_store_path(local))
    pid = project_id or local.project
    resolved = target.resolve_all(pid)
    return {
        "project_id": pid,
        "store_path": str(target.path),
        "adaptation_opt_in": target.is_adaptation_opt_in(pid),
        "adaptation_paused": target.is_adaptation_paused(pid),
        "effective": {k: resolved[k].to_dict() for k in sorted(resolved)},
        "companion_effective": from_interaction_preferences(resolved),
    }


def record_explicit_correction(
    local: Local,
    key_name: str,
    value: str,
    *,
    reason: str = "",
    store: PreferenceStore | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Record a project-isolated explicit correction in ``PreferenceStore`` (rejects authority keys)."""
    translated = to_interaction_preferences({key_name: value})
    pref_key, pref_value = next(iter(translated.items()))
    target = store if store is not None else PreferenceStore(preference_store_path(local))
    pid = project_id or local.project
    revision = target.set_preference(
        pid,
        pref_key,
        pref_value,
        layer=PreferenceLayer.EXPLICIT_CORRECTION,
        reason=reason or f"companion explicit correction {pref_key}={pref_value}",
    )
    resolved = target.resolve(pid, pref_key)
    return {
        "project_id": pid,
        "store_path": str(target.path),
        "revision": revision.to_dict(),
        "effective": resolved.to_dict(),
    }
