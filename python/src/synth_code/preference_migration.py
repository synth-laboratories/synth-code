"""Move the two 0.0.6 preference stores into the one store, once, with a receipt.

0.0.6 kept `/memory` preferences in ``interaction-preferences.json`` and side-angel's in each
project's ``preferences.json`` plus a shared ``defaults.json``. A source that reads cleanly is
imported, recorded in the store and set aside under a ``.0.0.6-<sha>`` name; nothing reads it
again. Measurement records move to ``study.json`` and are not in the file set aside, so the
owner's one request can still erase them. A damaged source is refused by name and left as it was.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from .interaction_preferences import (
    PREFERENCE_STORE_SCHEMA_0_0_6,
    DefaultScope,
    InteractionId,
    InteractionScope,
    LearningSwitch,
    PreferenceRevision,
    PreferenceStore,
    ProjectScope,
    RevisionAction,
    ScopeHistory,
    ScopeRef,
    Setting,
    Snapshot,
    StoreDocument,
    preferences_path,
)
from .preference_files import (
    exclusive_writer,
    parse_json_object,
    read_bytes,
    write_json_object,
)
from .preference_receipts import (
    Disagreement,
    KeptBecause,
    MigratedSetting,
    MigrationReceipt,
    SetAt,
    SettingSource,
    TimeAbsence,
    decode_enum,
    decode_fields,
    decode_list,
    decode_revision,
    decode_text,
    decode_time,
)
from .preference_vocabulary import (
    PRECEDENCE_ORDER,
    Density,
    DisplayMode,
    Length,
    Ordering,
    Placement,
    PreferenceKey,
    PreferenceLayer,
    PreferenceRefusal,
    PreferenceScope,
    PreferenceStorageError,
    PreferenceValidationError,
    ReportingUnits,
    Timing,
    layer_scope,
    validate_preference_key_value,
)

__all__ = ["import_interaction", "open_preferences", "open_store", "standing_disagreements"]

_REASON = "moved from 0.0.6"
_STUDY_RECORDS = ("observations", "decision_outcomes", "decision_outcomes_dropped")
_WORDS: Mapping[str, tuple[PreferenceKey, Mapping[str, StrEnum]]] = {
    "timing": (PreferenceKey.TIMING, {"quiet": Timing.QUIET, "batch": Timing.BATCH, "ask_now": Timing.ASK_NOW}),
    "length": (PreferenceKey.LENGTH, {"brief": Length.CONCISE, "full": Length.DETAILED}),
    "order": (
        PreferenceKey.ORDERING,
        {"source": Ordering.SUMMARY_FIRST, "regressions_first": Ordering.COMPARISON_FIRST},
    ),
    "density": (PreferenceKey.DENSITY, {"compact": Density.COMPACT, "comfortable": Density.COMFORTABLE}),
    "placement": (
        PreferenceKey.PLACEMENT,
        {"tui": Placement.TILED, "floating": Placement.FLOATING, "rex": Placement.REX, "text": Placement.INLINE},
    ),
    "format": (PreferenceKey.DISPLAY_MODE, {"text": DisplayMode.TEXT, "chart": DisplayMode.CHART}),
    "reporting_units": (
        PreferenceKey.REPORTING_UNITS,
        {
            "original": ReportingUnits.ORIGINAL,
            "thousands": ReportingUnits.THOUSANDS,
            "millions": ReportingUnits.MILLIONS,
        },
    ),
}


def _damaged(path: Path, error: PreferenceStorageError | PreferenceValidationError) -> PreferenceStorageError:
    detail = error.detail if error.detail.startswith(str(path)) else f"{path}: {error.detail}"
    code = error.code if isinstance(error, PreferenceStorageError) else PreferenceRefusal.STORE_CORRUPT
    return PreferenceStorageError(code, detail)


def _corrupt(detail: str) -> PreferenceStorageError:
    return PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, detail)


def _companion_settings(
    raw: object, where: str, source: SettingSource, layer: PreferenceLayer
) -> tuple[MigratedSetting, ...]:
    if not isinstance(raw, dict):
        raise _corrupt(f"{where} must be a JSON object")
    moved = []
    for name, value in raw.items():
        if name not in _WORDS or not isinstance(value, str) or value not in _WORDS[name][1]:
            raise _corrupt(f"{where}.{name} has unknown value {value!r}")
        key, values = _WORDS[name]
        moved.append(MigratedSetting(source, name, value, key, values[value], layer, TimeAbsence.NOT_RECORDED))
    return tuple(moved)


# ---------------------------------------------------------------- merge


def _applied(document: StoreDocument, project_id: str, key: PreferenceKey) -> MigratedSetting | None:
    """The stored setting that applies to ``key``; None when only the built-in default does."""
    layers = {**document.history(ProjectScope(project_id)).current.layers, **document.default.current.layers}
    for layer in PRECEDENCE_ORDER:
        if layer is not PreferenceLayer.ADAPTED_SUGGESTION and layer in layers and key in layers[layer]:
            row = layers[layer][key]
            return MigratedSetting(
                SettingSource.CURRENT_STORE, key.value, row.value.value, key, row.value, layer, row.set_at
            )
    return None


def _cell_choice(stored: SetAt, arriving: SetAt) -> tuple[bool, KeptBecause]:
    """Whether the arriving value replaces the stored one in the same place, and why."""
    if isinstance(stored, datetime) and isinstance(arriving, datetime):
        return arriving > stored, KeptBecause.NEWER
    if isinstance(arriving, datetime):
        return True, KeptBecause.RECORDED_TIME
    if isinstance(stored, datetime):
        return False, KeptBecause.RECORDED_TIME
    return False, KeptBecause.FIRST_MOVED


def _put(history: ScopeHistory, item: MigratedSetting) -> ScopeHistory:
    """Write into every snapshot, so undo steps back through the user's changes, never the move."""
    row = Setting(item.value, 0, f"{_REASON} {item.source.value}", item.set_at)
    return replace(history, snapshots=tuple(
        snap.with_layer(item.layer, {**snap.layer(item.layer), item.key: row}) for snap in history.snapshots
    ))


def _merge(
    document: StoreDocument, project_id: str, arriving: Sequence[MigratedSetting]
) -> tuple[StoreDocument, tuple[Disagreement, ...]]:
    disagreements = []
    for item in arriving:
        ref: ScopeRef = (
            DefaultScope() if layer_scope(item.layer) is PreferenceScope.DEFAULT else ProjectScope(project_id)
        )
        before = _applied(document, project_id, item.key)
        history = document.history(ref)
        rows = history.current.layer(item.layer)
        stored = rows.get(item.key)
        if stored is not None and stored.value is not item.value:
            replaces, because = _cell_choice(stored.set_at, item.set_at)
            other = MigratedSetting(
                SettingSource.CURRENT_STORE, item.key.value, stored.value.value, item.key, stored.value,
                item.layer, stored.set_at,
            )
            kept, lost = (item, other) if replaces else (other, item)
            disagreements.append(Disagreement(project_id, kept, lost, because))
            if replaces:
                document = document.with_history(ref, _put(history, item))
            continue
        if stored is None:
            document = document.with_history(ref, _put(history, item))
        if before is None or before.value is item.value:
            continue
        # Both stay stored in their own scope; the narrower one applies.
        after = _applied(document, project_id, item.key)
        arrived_wins = after is not None and after.layer is item.layer
        kept, lost = (item, before) if arrived_wins else (before, item)
        because = (
            KeptBecause.HIGHER_LAYER
            if layer_scope(kept.layer) is layer_scope(lost.layer) else KeptBecause.NARROWER_SCOPE
        )
        disagreements.append(Disagreement(project_id, kept, lost, because))
    return document, tuple(disagreements)


# ---------------------------------------------------------------- the 0.0.6 `/memory` store


@dataclass(frozen=True, slots=True)
class _MemoryProject:
    project_id: str
    history: ScopeHistory
    settings: tuple[MigratedSetting, ...]
    defaults: tuple[MigratedSetting, ...]


def _memory_snapshot(
    raw: object, where: str, times: Mapping[int, datetime]
) -> tuple[Snapshot, tuple[MigratedSetting, ...], tuple[MigratedSetting, ...]]:
    fields = decode_fields(
        raw, where, required=frozenset({"revision", "adaptation_opt_in", "adaptation_paused", "layers"})
    )
    opted_in, paused, raw_layers = fields["adaptation_opt_in"], fields["adaptation_paused"], fields["layers"]
    if type(opted_in) is not bool or type(paused) is not bool or not isinstance(raw_layers, dict):
        raise _corrupt(f"{where} is not a preference snapshot")
    layers: dict[PreferenceLayer, dict[PreferenceKey, Setting]] = {}
    settings: list[MigratedSetting] = []
    defaults: list[MigratedSetting] = []
    for name, rows in raw_layers.items():
        layer = decode_enum(PreferenceLayer, name, f"{where}.layers")
        if layer not in PRECEDENCE_ORDER or layer is PreferenceLayer.INTERACTION or not isinstance(rows, dict):
            raise _corrupt(f"{where}.layers.{name} is not a 0.0.6 layer")
        for written, row in rows.items():
            at = f"{where}.layers.{name}.{written}"
            cell = decode_fields(row, at, required=frozenset({"value", "revision", "reason"}))
            key, value = validate_preference_key_value(written, decode_text(cell["value"], f"{at}.value"))
            revision = decode_revision(cell["revision"], f"{at}.revision")
            set_at: SetAt = times.get(revision, TimeAbsence.NOT_RECORDED)
            moved = MigratedSetting(SettingSource.MEMORY_STORE, written, value.value, key, value, layer, set_at)
            if layer is PreferenceLayer.USER_DEFAULT:
                defaults.append(moved)
                continue
            settings.append(moved)
            layers.setdefault(layer, {})[key] = Setting(
                value, revision, decode_text(cell["reason"], f"{at}.reason"), set_at
            )
    snapshot = Snapshot(
        decode_revision(fields["revision"], f"{where}.revision"), layers, LearningSwitch(opted_in, paused)
    )
    return snapshot, tuple(settings), tuple(defaults)


def _memory_project(project_id: str, raw: object) -> _MemoryProject:
    where = f"projects.{project_id}"
    fields = decode_fields(raw, where, required=frozenset({"next_revision", "undo_stack", "revisions"}))
    revisions = decode_list(fields["revisions"], f"{where}.revisions", PreferenceRevision.decode)
    times = {row.revision: decode_time(row.timestamp_utc, f"{where}.revisions") for row in revisions}
    decoded = decode_list(
        fields["undo_stack"], f"{where}.undo_stack", lambda item, at: _memory_snapshot(item, at, times)
    )
    if not decoded:
        raise _corrupt(f"{where}.undo_stack must not be empty")
    snapshots: list[Snapshot] = []
    for snapshot, _, _ in decoded:
        # A step that only changed a default has nothing left to undo in this project.
        if snapshots and replace(snapshots[-1], revision=snapshot.revision) == snapshot:
            snapshots[-1] = snapshot
        else:
            snapshots.append(snapshot)
    history = ScopeHistory(
        decode_revision(fields["next_revision"], f"{where}.next_revision"), tuple(snapshots), revisions
    )
    return _MemoryProject(ProjectScope(project_id).project_id, history, decoded[-1][1], decoded[-1][2])


def _memory_document(raw: Mapping[str, object], path: Path, sha256: str) -> StoreDocument:
    fields = decode_fields(raw, "store", required=frozenset({"schema", "projects"}))
    rows = fields["projects"]
    if not isinstance(rows, dict):
        raise _corrupt("projects must be a JSON object")
    projects = [_memory_project(name, row) for name, row in rows.items()]
    # 0.0.6 kept one "default" per project. A default now applies to every project: the newest stays.
    chosen: dict[PreferenceKey, MigratedSetting] = {}
    for moved in (moved for item in projects for moved in item.defaults):
        if moved.key not in chosen or _cell_choice(chosen[moved.key].set_at, moved.set_at)[0]:
            chosen[moved.key] = moved
    default = ScopeHistory()
    for moved in chosen.values():
        default = _put(default, moved)
    disagreements = tuple(
        Disagreement(item.project_id, chosen[moved.key], moved, _cell_choice(moved.set_at, chosen[moved.key].set_at)[1])
        for item in projects for moved in item.defaults if moved.value is not chosen[moved.key].value
    )
    receipt = MigrationReceipt(
        SettingSource.MEMORY_STORE, str(path), sha256, datetime.now(UTC),
        tuple(moved for item in projects for moved in (*item.settings, *item.defaults)), disagreements,
    )
    return StoreDocument(
        default=default, projects={item.project_id: item.history for item in projects}, migrations=(receipt,)
    )


def _set_aside(path: Path, sha256: str) -> Path:
    return path.with_name(f"{path.stem}.0.0.6-{sha256[:8]}{path.suffix}")


def _move_memory_store(path: Path) -> None:
    with exclusive_writer(path):
        raw = read_bytes(path)
        fields = {} if raw is None else parse_json_object(raw, path)
        if raw is None or fields.get("schema") != PREFERENCE_STORE_SCHEMA_0_0_6:
            return  # Another client moved it while this one waited for the lock.
        sha256 = hashlib.sha256(raw).hexdigest()
        try:
            document = _memory_document(fields, path, sha256)
        except (PreferenceStorageError, PreferenceValidationError) as error:
            raise _damaged(path, error) from error
        write_json_object(_set_aside(path, sha256), fields)
        write_json_object(path, document.to_dict())


def open_store(path: Path) -> PreferenceStore:
    """The store at ``path``, moved from 0.0.6 first when a 0.0.6 client wrote it."""
    try:
        return PreferenceStore(path)
    except PreferenceStorageError as error:
        if error.code is not PreferenceRefusal.STORE_MIGRATION_REQUIRED:
            raise
    _move_memory_store(path)
    return PreferenceStore(path)


# ---------------------------------------------------------------- the 0.0.6 side-angel files


@dataclass(frozen=True, slots=True)
class _CompanionFile:
    path: Path
    source: SettingSource


@dataclass(frozen=True, slots=True)
class _CompanionContent:
    settings: tuple[MigratedSetting, ...]
    learning: LearningSwitch
    # The measurement switch and, when it was on, what was measured.
    study: Mapping[str, object]


def _flag(fields: Mapping[str, object], name: str) -> bool:
    if name not in fields:
        return False
    value = fields[name]
    if type(value) is not bool:
        raise _corrupt(f"{name} must be a boolean")
    return value


def _project_content(fields: Mapping[str, object], digest: str) -> _CompanionContent:
    decode_fields(fields, "settings", required=frozenset({"schema", "project"}), optional=frozenset({
        "revision", "project_settings", "accessibility", "adaptation", "learning", "paused", "measurement",
        "previous", *_STUDY_RECORDS,
    }))
    if fields["schema"] != 1 or fields["project"] != digest:
        raise _corrupt("belongs to another project or version")
    study: dict[str, object] = {}
    if "measurement" in fields:
        study["measurement"] = _flag(fields, "measurement")
        if study["measurement"]:
            study.update({name: fields[name] for name in _STUDY_RECORDS if name in fields})
    layers = {
        "project_settings": PreferenceLayer.PROJECT_SETTING,
        "accessibility": PreferenceLayer.ACCESSIBILITY_PIN,
        "adaptation": PreferenceLayer.ADAPTED_SUGGESTION,
    }
    return _CompanionContent(
        tuple(
            moved for name, layer in layers.items() if name in fields
            for moved in _companion_settings(fields[name], name, SettingSource.COMPANION_PROJECT, layer)
        ),
        LearningSwitch(_flag(fields, "learning"), _flag(fields, "paused")),
        study,
    )


def _defaults_content(fields: Mapping[str, object]) -> _CompanionContent:
    decode_fields(
        fields, "defaults", required=frozenset({"schema", "settings", "revision"}), optional=frozenset({"previous"})
    )
    if fields["schema"] != 1:
        raise _corrupt("written by another version")
    return _CompanionContent(
        _companion_settings(
            fields["settings"], "settings", SettingSource.COMPANION_DEFAULTS, PreferenceLayer.USER_DEFAULT
        ),
        LearningSwitch(), {},
    )


def _companion_files(workspace: Path, state: Path | None) -> tuple[_CompanionFile, ...]:
    from .session import state_for

    normal = state_for(workspace)
    digest = hashlib.sha256(os.fsencode(workspace.resolve())).hexdigest()
    files = [
        _CompanionFile(normal / "companion" / digest / "preferences.json", SettingSource.COMPANION_PROJECT),
        _CompanionFile(normal.parent / "presentation" / "defaults.json", SettingSource.COMPANION_DEFAULTS),
    ]
    if state is not None and state != normal:
        files += [
            _CompanionFile(state / "companion" / digest / "preferences.json", SettingSource.COMPANION_PROJECT),
            _CompanionFile(
                state / "companion" / "presentation" / "defaults.json", SettingSource.COMPANION_DEFAULTS
            ),
        ]
    return tuple(files)


def _with_learning(document: StoreDocument, project_id: str, switch: LearningSwitch) -> StoreDocument:
    history = document.history(ProjectScope(project_id))
    if switch == LearningSwitch() or history.current.learning != LearningSwitch():
        return document
    return document.with_history(ProjectScope(project_id), replace(
        history, snapshots=tuple(replace(snap, learning=switch) for snap in history.snapshots)
    ))


def _move_study(path: Path, content: Mapping[str, object]) -> None:
    """Start the study file with CONTENT. A choice already made there stands, whatever it holds."""
    with exclusive_writer(path, lock_name="study.lock"):  # The lock `companion.storage.Local` takes.
        if not os.path.lexists(path):
            write_json_object(path, content)


def _retire(path: Path, sha256: str, fields: Mapping[str, object]) -> None:
    kept = {name: value for name, value in fields.items() if name not in _STUDY_RECORDS}
    if len(kept) == len(fields):
        os.replace(path, _set_aside(path, sha256))
        return
    write_json_object(_set_aside(path, sha256), kept)
    path.unlink()


def _move_companion_file(store: PreferenceStore, project_id: str, digest: str, item: _CompanionFile) -> None:
    raw = read_bytes(item.path)
    if raw is None:
        return
    sha256 = hashlib.sha256(raw).hexdigest()
    fields = parse_json_object(raw, item.path)
    try:
        content = (
            _defaults_content(fields) if item.source is SettingSource.COMPANION_DEFAULTS
            else _project_content(fields, digest)
        )
    except (PreferenceStorageError, PreferenceValidationError) as error:
        raise _damaged(item.path, error) from error
    if content.study:
        _move_study(item.path.with_name("study.json"), {"schema": 1, "project": digest, **content.study})

    def change(document: StoreDocument) -> tuple[StoreDocument, None]:
        if any(row.path == str(item.path) and row.sha256 == sha256 for row in document.migrations):
            return document, None  # Imported before; only the rename was interrupted.
        merged, disagreements = _merge(document, project_id, content.settings)
        merged = _with_learning(merged, project_id, content.learning)
        receipt = MigrationReceipt(
            item.source, str(item.path), sha256, datetime.now(UTC), content.settings, disagreements
        )
        return replace(merged, migrations=(*merged.migrations, receipt)), None

    store.commit(change)
    if read_bytes(item.path) == raw:
        _retire(item.path, sha256, fields)


def open_preferences(workspace: Path, *, state: Path | None = None) -> PreferenceStore:
    """The login's store, after this project's 0.0.6 side-angel files have moved into it."""
    from .session import project_id_for

    store = open_store(preferences_path())
    if workspace.is_dir():
        digest = hashlib.sha256(os.fsencode(workspace.resolve())).hexdigest()
        for item in _companion_files(workspace, state):
            _move_companion_file(store, project_id_for(workspace), digest, item)
    return store


def import_interaction(store: PreferenceStore, project_id: str, session: str, raw: object) -> None:
    """A 0.0.6 session's own settings, for the point of the session they were made at."""
    fields = decode_fields(
        raw, "presentation", required=frozenset({"epoch", "settings", "revision"}), optional=frozenset({"previous"})
    )
    settings = _companion_settings(
        fields["settings"], "presentation.settings", SettingSource.COMPANION_INTERACTION, PreferenceLayer.INTERACTION
    )
    ref = InteractionScope(project_id, InteractionId(session, decode_text(fields["epoch"], "presentation.epoch")))

    def change(document: StoreDocument) -> tuple[StoreDocument, None]:
        history = document.history(ref)
        for item in settings:
            if item.key not in history.current.layer(item.layer):
                history = _put(history, item)
        receipt = MigrationReceipt(
            SettingSource.COMPANION_INTERACTION, f"session:{session}",
            hashlib.sha256(repr(sorted(fields.items())).encode()).hexdigest(), datetime.now(UTC), settings, (),
        )
        return replace(document.with_history(ref, history), migrations=(*document.migrations, receipt)), None

    store.commit(change)


def standing_disagreements(store: PreferenceStore, project_id: str) -> tuple[Disagreement, ...]:
    """What the move set aside for this project, until the owner next sets that key."""
    history = store.document.history(ProjectScope(project_id))
    changed_at = {
        row.key: decode_time(row.timestamp_utc, "revisions")
        for row in (*history.revisions, *store.document.default.revisions)
        if row.key is not None and row.action in (RevisionAction.SET, RevisionAction.CLEAR)
    }
    return tuple(
        item for receipt in store.document.migrations for item in receipt.disagreements
        if item.project_id == project_id
        and not (item.kept.key in changed_at and changed_at[item.kept.key] > receipt.migrated_at)
    )
