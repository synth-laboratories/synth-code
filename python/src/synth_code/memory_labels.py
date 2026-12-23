"""Plain-word labels for project preferences, shared by `/memory`, `/context` and model context.

No layer code, snake_case key or revision marker reaches the screen or the model's prose
through these labels; ids and revisions stay in journal facts.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import assert_never

from .interaction_preferences import EffectivePreference
from .preference_receipts import (
    Disagreement,
    KeptBecause,
    MigratedSetting,
    SettingSource,
)
from .preference_vocabulary import PreferenceKey, PreferenceLayer, layer_scope

__all__ = [
    "MEMORY_CHANGE_KINDS",
    "PREFERENCE_LABELS",
    "SOURCE_LABELS",
    "disagreement_row",
    "memory_change_text",
    "memory_key_word",
    "preference_label",
    "source_label",
    "value_label",
]

PREFERENCE_LABELS: dict[str, str] = {
    "density": "Density",
    "display_mode": "Display mode",
    "length": "Length",
    "ordering": "Ordering",
    "placement": "Placement",
    "reporting_units": "Reporting units",
    "timing": "Timing",
}

# Each label names the scope: this interaction, the project or a default.
SOURCE_LABELS: dict[PreferenceLayer, str] = {
    PreferenceLayer.ACCESSIBILITY_PIN: "project accessibility pin",
    PreferenceLayer.HUMAN_PIN: "project pin",
    PreferenceLayer.INTERACTION: "this interaction",
    PreferenceLayer.EXPLICIT_CORRECTION: "project correction",
    PreferenceLayer.PROJECT_SETTING: "project setting",
    PreferenceLayer.USER_DEFAULT: "your default",
    PreferenceLayer.ADAPTED_SUGGESTION: "project suggestion",
    PreferenceLayer.SYSTEM_DEFAULT: "built-in default",
    PreferenceLayer.UNDO: "built-in default · undone",
    PreferenceLayer.RESET: "built-in default · reset",
}


def preference_label(key: str) -> str:
    return PREFERENCE_LABELS.get(key, key.replace("_", " ").capitalize())


def source_label(preference: EffectivePreference) -> str:
    return SOURCE_LABELS[preference.source_layer]


def value_label(value: str) -> str:
    return value.replace("_", " ")


# The journal facts a `/memory` change writes; each paints one lasting `Memory · …` row.
MEMORY_CHANGE_KINDS = frozenset({
    "memory.preference_revised",
    "memory.preference_undone",
    "memory.recall_changed",
    "memory.recall_entry_added",
})
_SHORT_KEYS = {"reporting_units": "units"}


def memory_key_word(key: PreferenceKey) -> str:
    """The word `/memory` takes for a key."""
    return _SHORT_KEYS.get(key.value, key.value)


_KEPT_BECAUSE: dict[KeptBecause, str] = {
    KeptBecause.NEWER: "newer",
    KeptBecause.NARROWER_SCOPE: "narrower scope",
    KeptBecause.HIGHER_LAYER: "pinned",
    KeptBecause.RECORDED_TIME: "has a time",
    KeptBecause.FIRST_MOVED: "moved first",
}


def _origin(setting: MigratedSetting) -> str:
    match setting.source:
        case SettingSource.COMPANION_PROJECT | SettingSource.COMPANION_DEFAULTS | SettingSource.COMPANION_INTERACTION:
            return f"app {layer_scope(setting.layer).value}"
        case SettingSource.MEMORY_STORE | SettingSource.CURRENT_STORE:
            return f"memory {layer_scope(setting.layer).value}"
        case _:
            assert_never(setting.source)


def disagreement_row(item: Disagreement) -> str:
    """`Length · concise kept from memory project (has a time) · detailed set aside from app project`."""
    return (
        f"{preference_label(item.kept.key)} · {value_label(item.kept.value.value)} kept from {_origin(item.kept)} "
        f"({_KEPT_BECAUSE[item.because]}) · {value_label(item.set_aside.value.value)} set aside from "
        f"{_origin(item.set_aside)}"
    )


def _entries(count: int) -> str:
    return f"{count} entry" if count == 1 else f"{count} entries"


def memory_change_text(kind: str, body: Mapping[str, object]) -> str | None:
    """`units: thousands · saved`, `recall off · 1 entry forgotten`, …; None for a malformed fact.

    Shared by the `/memory` reply and the journal row so both read the same; the revision stays
    in the fact and its details, never in the row.
    """
    kind = kind.removeprefix("memory.")
    key, value = body.get("key"), body.get("value")
    if kind in ("preference_revised", "preference_undone"):
        if not isinstance(key, str) or not isinstance(value, str):
            return None
        name = _SHORT_KEYS.get(key, preference_label(key).lower())
        if kind == "preference_revised":
            return f"{name}: {value_label(value)} · saved"
        action = body.get("action")
        if action not in ("undo", "reset"):
            return None
        return f"{name}: {value_label(value)} · {'undone' if action == 'undo' else 'reset'}"
    if kind == "recall_changed":
        enabled, revoked = body.get("enabled"), body.get("revoked_entries")
        if enabled is True:
            return "recall on"
        if enabled is not False or not isinstance(revoked, list):
            return None
        if not revoked:
            return "recall off"
        forgotten = body.get("forgotten_optional") is True
        return f"recall off · {_entries(len(revoked))} {'forgotten' if forgotten else 'withdrawn'}"
    if kind == "recall_entry_added":
        return "1 entry remembered" if isinstance(body.get("entry_id"), str) else None
    return None


def memory_command_echo(kind: str, body: Mapping[str, object]) -> str | None:
    """`/memory units thousands`, `/memory undo`, … : the command a journaled change records.

    Every client paints the `You ›` echo from the fact, so a client that attaches later shows the
    same echoes as the one that typed them (qjf51). `/memory remember` never carries its text.
    """
    kind = kind.removeprefix("memory.")
    if kind == "preference_revised":
        value = body.get("value")
        key = body.get("key")
        if not isinstance(key, str) or key not in PREFERENCE_LABELS or not isinstance(value, str):
            return None
        return f"/memory {_SHORT_KEYS.get(key, key)} {value}"
    if kind == "preference_undone":
        action = body.get("action")
        return f"/memory {action}" if action in ("undo", "reset") else None
    if kind == "recall_changed":
        enabled = body.get("enabled")
        if enabled is True:
            return "/memory recall on"
        if enabled is False:
            return "/memory recall off" + (" --forget" if body.get("forgotten_optional") is True else "")
        return None
    if kind == "recall_entry_added":
        return "/memory remember"
    return None
