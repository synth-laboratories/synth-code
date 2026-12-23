"""side-angel's and the Mac app's requests on the one preference store.

Nothing is kept here. Panels draw with their own closed words; `panel_style` is the only place
that turns a preference into them.
"""
from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import assert_never

from ..interaction_preferences import (
    DefaultScope,
    EffectivePreference,
    InteractionId,
    InteractionScope,
    LearningSwitch,
    PreferenceStore,
    ProjectScope,
    ScopeRef,
)
from ..memory_labels import source_label
from ..preference_migration import import_interaction, open_preferences
from ..preference_vocabulary import (
    Density,
    DisplayMode,
    Length,
    Ordering,
    Placement,
    PreferenceKey,
    PreferenceLayer,
    PreferenceRefusal,
    PreferenceValidationError,
    ReportingUnits,
    Timing,
    decode_settings,
)
from ..session import project_id_for
from . import study
from .storage import Local

Settings = Mapping[PreferenceKey, StrEnum]
# Reading aids an accessibility pin may hold above every other choice.
ACCESSIBILITY_KEYS = frozenset({PreferenceKey.DENSITY, PreferenceKey.DISPLAY_MODE, PreferenceKey.LENGTH})


class PreferenceAction(StrEnum):
    """Every change a client may request."""

    USER_DEFAULT = "user_default"
    UNDO_DEFAULT = "undo_default"
    CLEAR_DEFAULT = "clear_default"
    INTERACTION = "interaction"
    UNDO_INTERACTION = "undo_interaction"
    CLEAR_INTERACTION = "clear_interaction"
    PROJECT = "project"
    ACCESSIBILITY = "accessibility"
    CLEAR_ACCESSIBILITY = "clear_accessibility"
    UNDO = "undo"
    RESET = "reset"
    MEASUREMENT_ON = "measurement_on"
    MEASUREMENT_OFF = "measurement_off"


class LearningAction(StrEnum):
    """No client offers these: nothing in the product learns yet."""

    LEARNING_ON = "learning_on"
    LEARNING_OFF = "learning_off"
    PAUSE = "pause"
    RESUME = "resume"


# ---------------------------------------------------------------- panel words

_PANEL_WORDS: Mapping[PreferenceKey, tuple[str, Mapping[StrEnum, str]]] = {
    PreferenceKey.TIMING: ("timing", {value: value.value for value in Timing}),
    PreferenceKey.LENGTH: (
        "length", {Length.CONCISE: "brief", Length.STANDARD: "brief", Length.DETAILED: "full"},
    ),
    PreferenceKey.ORDERING: ("order", {
        Ordering.SUMMARY_FIRST: "source",
        Ordering.COMPARISON_FIRST: "regressions_first",
        Ordering.EVIDENCE_FIRST: "regressions_first",
    }),
    PreferenceKey.DENSITY: ("density", {value: value.value for value in Density}),
    PreferenceKey.PLACEMENT: ("placement", {
        Placement.TILED: "tui", Placement.FLOATING: "floating", Placement.REX: "rex", Placement.INLINE: "text",
    }),
    PreferenceKey.DISPLAY_MODE: ("format", {
        DisplayMode.TEXT: "text", DisplayMode.CHART: "chart", DisplayMode.PAIRED: "chart",
    }),
    PreferenceKey.REPORTING_UNITS: ("reporting_units", {value: value.value for value in ReportingUnits}),
}


def panel_style(effective: Mapping[str, str]) -> dict[str, str]:
    """The seven words a panel draws with."""
    return {word: values[value] for word, values, value in (
        (*_PANEL_WORDS[key], chosen) for key, chosen in decode_settings(effective).items()
    )}


def from_panel_style(style: Mapping[str, str]) -> Settings:
    """A pinned panel's words as settings; the first value that draws the same way stands for them."""
    chosen: dict[PreferenceKey, StrEnum] = {}
    for key, (word, values) in _PANEL_WORDS.items():
        if word not in style:
            continue
        match = [value for value, drawn in values.items() if drawn == style[word]]
        if not match:
            raise PreferenceValidationError(PreferenceRefusal.INVALID_VALUE, f"unknown panel {word} {style[word]!r}")
        chosen[key] = match[0]
    if unknown := set(style) - {word for word, _ in _PANEL_WORDS.values()}:
        raise PreferenceValidationError(PreferenceRefusal.UNKNOWN_KEY, f"unknown panel words {sorted(unknown)}")
    return chosen


# ---------------------------------------------------------------- reads


def open_for(local: Local) -> PreferenceStore:
    return open_preferences(local.workspace, state=local.client.state)


def _values(store: PreferenceStore, ref: ScopeRef, *layers: PreferenceLayer) -> dict[str, str]:
    current = store.document.history(ref).current
    return {key.value: row.value.value for layer in layers for key, row in current.layer(layer).items()}


def _report(
    local: Local, store: PreferenceStore, *, interaction: InteractionId | None, chosen: Settings, pin: Settings
) -> dict[str, object]:
    project_id = project_id_for(local.workspace)
    resolved: dict[str, EffectivePreference] = store.resolve_all(project_id, interaction=interaction, overlay={
        PreferenceLayer.INTERACTION: chosen, PreferenceLayer.HUMAN_PIN: pin,
    })
    project = store.document.history(ProjectScope(project_id))
    default = store.document.default
    scoped = {} if interaction is None else _values(
        store, InteractionScope(project_id, interaction), PreferenceLayer.INTERACTION
    )
    return {
        "effective": {key: row.value for key, row in resolved.items()},
        "scope": {key: row.scope.value for key, row in resolved.items()},
        "source": {key: row.source_layer.value for key, row in resolved.items()},
        "origin": {key: source_label(row) for key, row in resolved.items()},
        "why": {key: row.reason for key, row in resolved.items()},
        "measurement": study.enabled(local),
        "revision": project.revision, "can_undo": project.can_undo,
        "default_revision": default.revision, "default_undo": default.can_undo,
        "layers": {
            "user_default": _values(store, DefaultScope(), PreferenceLayer.USER_DEFAULT),
            "project": _values(
                store, ProjectScope(project_id), PreferenceLayer.PROJECT_SETTING, PreferenceLayer.EXPLICIT_CORRECTION
            ),
            "interaction": scoped | {key.value: value.value for key, value in chosen.items()},
        },
    }


def effective(local: Local, *, interaction: object = None, pin: object = None) -> dict[str, object]:
    """This project's settings outside any session."""
    return _report(
        local, open_for(local), interaction=None,
        chosen=decode_settings({} if interaction is None else interaction),
        pin=decode_settings({} if pin is None else pin),
    )


def current(session, head=None, data=None, *, interaction=None, pin=None, order=None) -> dict[str, object]:
    """This session's settings. ``pin`` and ``order`` are one panel's own words."""
    if head is None:
        head, _ = session.snapshot()
    at = InteractionId(head.scope, head.epoch)
    store = open_for(session.local)
    chosen = {
        **decode_settings({} if interaction is None else interaction),
        **from_panel_style({} if order is None else {"order": order}),
    }
    history = store.document.history(InteractionScope(project_id_for(session.local.workspace), at))
    return _report(
        session.local, store, interaction=at, chosen=chosen, pin=from_panel_style({} if pin is None else pin)
    ) | {"interaction_revision": history.revision, "interaction_undo": history.can_undo, "epoch": head.epoch}


def learning(local: Local) -> LearningSwitch:
    return open_for(local).learning(project_id_for(local.workspace))


# ---------------------------------------------------------------- changes


def adopt_session_settings(session) -> None:
    """Move a 0.0.6 session's own settings into the store, once."""
    head, data = session.snapshot()
    if "presentation" not in data:
        return
    scoped = data["presentation"]
    if isinstance(scoped, dict) and scoped.get("epoch") == head.epoch:
        import_interaction(open_for(session.local), project_id_for(session.local.workspace), head.scope, scoped)

    def forget(state, _head, _now):
        state.pop("presentation", None)

    session.apply(forget)


def _expected(expected: object) -> int:
    if type(expected) is not int:
        raise PreferenceValidationError(PreferenceRefusal.CHANGED, "the revision this change was made on is required")
    return expected


def _action(raw: str) -> PreferenceAction:
    try:
        return PreferenceAction(raw)
    except ValueError as error:
        raise ValueError("invalid_preference_action") from error


def _undone(row: object) -> None:
    if row is None:
        raise ValueError("nothing_to_undo")


def choose(session, action, *, settings=None, expected=None, epoch=None) -> dict[str, object]:
    """One owner request from side-angel or the Mac app."""
    requested = _action(action)
    match requested:
        case PreferenceAction.INTERACTION | PreferenceAction.UNDO_INTERACTION | PreferenceAction.CLEAR_INTERACTION:
            _choose_interaction(session, requested, decode_settings(settings or {}), expected, epoch)
        case _:
            change(session.local, requested, settings=settings, expected=expected)
    return current(session)


def _choose_interaction(session, action: PreferenceAction, chosen: Settings, expected: object, epoch: str | None) -> None:
    if not epoch:
        raise ValueError("session_required")
    revision = _expected(expected)

    def release_panel_order(data, head, _now):
        # A panel's own order would hide the choice the owner is making now.
        if PreferenceKey.ORDERING in chosen or action is not PreferenceAction.INTERACTION:
            data.pop("order_epoch", None)
            data.pop("order", None)
        return head.scope

    scope = session.apply(release_panel_order, expected=epoch)
    ref = InteractionScope(project_id_for(session.local.workspace), InteractionId(scope, epoch))
    store = open_for(session.local)
    if action is PreferenceAction.INTERACTION:
        store.set_settings(ref, chosen, layer=PreferenceLayer.INTERACTION, expected=revision)
    elif action is PreferenceAction.CLEAR_INTERACTION:
        store.clear_settings(ref, layer=PreferenceLayer.INTERACTION, expected=revision)
    else:
        _undone(store.undo_scope(ref, expected=revision))


def change(local: Local, action: str, *, settings=None, expected=None) -> dict[str, object]:
    """A change that needs no session."""
    requested = _action(action)
    if requested is PreferenceAction.MEASUREMENT_OFF:
        # Before the preference store opens: a damaged one must not keep measurement on.
        study.turn_off(local)
        return effective(local)
    chosen = decode_settings(settings or {})
    if expected is not None:
        _expected(expected)
    store = open_for(local)
    project_id = project_id_for(local.workspace)
    project = ProjectScope(project_id)
    match requested:
        case PreferenceAction.USER_DEFAULT:
            store.set_settings(
                DefaultScope(), chosen, layer=PreferenceLayer.USER_DEFAULT, expected=_expected(expected)
            )
        case PreferenceAction.UNDO_DEFAULT:
            _undone(store.undo_scope(DefaultScope(), expected=_expected(expected)))
        case PreferenceAction.CLEAR_DEFAULT:
            store.clear_settings(DefaultScope(), layer=PreferenceLayer.USER_DEFAULT, expected=_expected(expected))
        case PreferenceAction.PROJECT:
            store.set_settings(project, chosen, layer=PreferenceLayer.PROJECT_SETTING, expected=expected)
        case PreferenceAction.ACCESSIBILITY:
            if not set(chosen) <= ACCESSIBILITY_KEYS:
                raise ValueError("unsupported_accessibility_override")
            store.set_settings(project, chosen, layer=PreferenceLayer.ACCESSIBILITY_PIN, expected=expected)
        case PreferenceAction.CLEAR_ACCESSIBILITY:
            store.clear_settings(project, layer=PreferenceLayer.ACCESSIBILITY_PIN, expected=expected)
        case PreferenceAction.UNDO:
            _undone(store.undo_scope(project, expected=expected))
        case PreferenceAction.RESET:
            store.reset_project(project_id, expected=expected)
            stop_sharing(local)
        case PreferenceAction.MEASUREMENT_ON:
            study.turn_on(local)
        case (
            PreferenceAction.INTERACTION | PreferenceAction.UNDO_INTERACTION | PreferenceAction.CLEAR_INTERACTION
        ):
            raise ValueError("session_required")
        case _:
            assert_never(requested)
    return effective(local)


def switch_learning(local: Local, action: LearningAction | str) -> LearningSwitch:
    requested = LearningAction(action)
    store = open_for(local)
    project_id = project_id_for(local.workspace)
    match requested:
        case LearningAction.LEARNING_ON | LearningAction.LEARNING_OFF:
            store.set_adaptation_opt_in(project_id, requested is LearningAction.LEARNING_ON)
        case LearningAction.PAUSE | LearningAction.RESUME:
            store.pause_adaptation(project_id, requested is LearningAction.PAUSE)
        case _:
            assert_never(requested)
    if requested in (LearningAction.LEARNING_OFF, LearningAction.PAUSE):
        stop_sharing(local)
    return store.learning(project_id)


def stop_sharing(local):
    """Learning off and disconnect invalidate previews without creating a new profile."""
    if not local.get("intent"):
        return
    with local.edit("intent") as store:
        store.pop("grants", None)
        store.pop("overrides", None)
        store["revision"] = store.get("revision", 0) + 1
