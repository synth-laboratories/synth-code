"""The one store for interaction preferences (SUB-301).

The terminal, the command line, side-angel, the Mac app and the model context all read and write
this file. A value belongs to one scope: this interaction, this project or the default. The
narrowest scope wins, pins win over scopes, and every resolved value says which one it came from.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TypeVar, assert_never

from .limits import LIMITS
from .preference_files import exclusive_writer, read_json_object, write_json_object
from .preference_receipts import (
    MigrationReceipt,
    SetAt,
    decode_enum,
    decode_fields,
    decode_list,
    decode_revision,
    decode_set_at,
    decode_text,
    decode_time,
    encode_set_at,
    encode_time,
)
from .preference_vocabulary import (
    ALLOWED_PREFERENCE_DOMAINS,
    PRECEDENCE_ORDER,
    SYSTEM_DEFAULT_PREFERENCES,
    PreferenceAuthorityForbiddenError,
    PreferenceConflictError,
    PreferenceError,
    PreferenceKey,
    PreferenceLayer,
    PreferenceRefusal,
    PreferenceScope,
    PreferenceStorageError,
    PreferenceValidationError,
    layer_scope,
    validate_preference_key,
    validate_preference_key_value,
)

__all__ = [
    "ALLOWED_PREFERENCE_DOMAINS",
    "PRECEDENCE_ORDER",
    "PREFERENCE_STORE_SCHEMA",
    "PREFERENCE_STORE_SCHEMA_0_0_6",
    "SYSTEM_DEFAULT_PREFERENCES",
    "DefaultScope",
    "EffectivePreference",
    "InteractionId",
    "InteractionScope",
    "LearningSwitch",
    "PreferenceAuthorityForbiddenError",
    "PreferenceError",
    "PreferenceKey",
    "PreferenceLayer",
    "PreferenceRevision",
    "PreferenceScope",
    "PreferenceStorageError",
    "PreferenceStore",
    "PreferenceValidationError",
    "ProjectScope",
    "RevisionAction",
    "ScopeHistory",
    "Setting",
    "Snapshot",
    "StoreDocument",
    "preferences_path",
    "validate_preference_key",
    "validate_preference_key_value",
]

PREFERENCE_STORE_SCHEMA = "synth.interaction-preferences.v2"
PREFERENCE_STORE_SCHEMA_0_0_6 = "synth.interaction-preferences.v1"
_MAX_REASON_CHARS = LIMITS.preference_reason_chars
_Result = TypeVar("_Result")


def preferences_path() -> Path:
    """The login's store. ``SYNTH_CODE_HOME`` moves the whole home, never one client's view of it."""
    explicit = os.environ.get("SYNTH_CODE_HOME", "").strip()
    home = Path(explicit).expanduser() if explicit else Path.home() / ".synth-code"
    return home / "interaction-preferences.json"


def _text_id(raw: str, code: PreferenceRefusal, name: str) -> str:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise PreferenceValidationError(code, f"{name} must be a non-empty string")
    return raw.strip()


@dataclass(frozen=True, slots=True)
class InteractionId:
    """One side-angel session and the point in it a setting was made for."""

    session: str
    epoch: str

    def __post_init__(self) -> None:
        _text_id(self.session, PreferenceRefusal.INVALID_INTERACTION, "interaction session")
        _text_id(self.epoch, PreferenceRefusal.INVALID_INTERACTION, "interaction epoch")


@dataclass(frozen=True, slots=True)
class DefaultScope:
    pass


@dataclass(frozen=True, slots=True)
class ProjectScope:
    project_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_id", _text_id(self.project_id, PreferenceRefusal.INVALID_PROJECT_ID, "project_id"))


@dataclass(frozen=True, slots=True)
class InteractionScope:
    project_id: str
    interaction: InteractionId

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_id", _text_id(self.project_id, PreferenceRefusal.INVALID_PROJECT_ID, "project_id"))


ScopeRef = DefaultScope | ProjectScope | InteractionScope


def _scope_kind(ref: ScopeRef) -> PreferenceScope:
    match ref:
        case DefaultScope():
            return PreferenceScope.DEFAULT
        case ProjectScope():
            return PreferenceScope.PROJECT
        case InteractionScope():
            return PreferenceScope.INTERACTION
        case _:
            assert_never(ref)


class RevisionAction(StrEnum):
    SET = "set"
    CLEAR = "clear"
    SET_ADAPTATION_OPT_IN = "set_adaptation_opt_in"
    PAUSE_ADAPTATION = "pause_adaptation"
    RESUME_ADAPTATION = "resume_adaptation"
    UNDO = "undo"
    RESET_PROJECT = "reset_project"


@dataclass(frozen=True, slots=True)
class Setting:
    value: StrEnum
    revision: int
    reason: str
    set_at: SetAt

    def to_dict(self) -> dict[str, object]:
        return {
            "value": self.value.value,
            "revision": self.revision,
            "reason": self.reason,
            "set_at": encode_set_at(self.set_at),
        }

    @classmethod
    def decode(cls, key: str, raw: object, where: str) -> tuple[PreferenceKey, Setting]:
        fields = decode_fields(raw, where, required=frozenset({"value", "revision", "reason", "set_at"}))
        parsed, value = validate_preference_key_value(key, decode_text(fields["value"], f"{where}.value"))
        return parsed, cls(
            value=value,
            revision=decode_revision(fields["revision"], f"{where}.revision"),
            reason=decode_text(fields["reason"], f"{where}.reason"),
            set_at=decode_set_at(fields["set_at"], f"{where}.set_at"),
        )


@dataclass(frozen=True, slots=True)
class LearningSwitch:
    """Stored but shown nowhere: nothing in the product learns yet."""

    opted_in: bool = False
    paused: bool = False

    @property
    def active(self) -> bool:
        return self.opted_in and not self.paused


Layers = Mapping[PreferenceLayer, Mapping[PreferenceKey, Setting]]


@dataclass(frozen=True, slots=True)
class Snapshot:
    revision: int = 0
    layers: Layers = field(default_factory=dict)
    learning: LearningSwitch = field(default_factory=LearningSwitch)

    def with_layer(self, layer: PreferenceLayer, settings: Mapping[PreferenceKey, Setting]) -> Snapshot:
        layers = {name: rows for name, rows in self.layers.items() if name is not layer}
        if settings:
            layers[layer] = settings
        return replace(self, layers=layers)

    def layer(self, layer: PreferenceLayer) -> Mapping[PreferenceKey, Setting]:
        return self.layers.get(layer, {})

    def to_dict(self) -> dict[str, object]:
        return {
            "revision": self.revision,
            "adaptation_opt_in": self.learning.opted_in,
            "adaptation_paused": self.learning.paused,
            "layers": {
                layer.value: {key.value: setting.to_dict() for key, setting in rows.items()}
                for layer, rows in self.layers.items()
            },
        }


@dataclass(frozen=True, slots=True)
class PreferenceRevision:
    """One immutable history row."""

    revision: int
    project_id: str | None
    action: RevisionAction
    timestamp_utc: str
    reason: str
    key: PreferenceKey | None = None
    layer: PreferenceLayer | None = None
    value: str | None = None
    restored_from_revision: int | None = None

    def to_dict(self) -> dict[str, object]:
        optional = {
            "project_id": self.project_id,
            "key": self.key,
            "layer": self.layer,
            "value": self.value,
            "restored_from_revision": self.restored_from_revision,
        }
        return {
            "revision": self.revision,
            "action": self.action.value,
            "timestamp_utc": self.timestamp_utc,
            "reason": self.reason,
        } | {name: value for name, value in optional.items() if value is not None}

    @classmethod
    def decode(cls, raw: object, where: str) -> PreferenceRevision:
        fields = decode_fields(
            raw, where,
            required=frozenset({"revision", "action", "timestamp_utc", "reason"}),
            optional=frozenset({"project_id", "key", "layer", "value", "restored_from_revision"}),
        )
        decode_time(fields["timestamp_utc"], f"{where}.timestamp_utc")
        return cls(
            revision=decode_revision(fields["revision"], f"{where}.revision"),
            project_id=decode_text(fields["project_id"], f"{where}.project_id") if "project_id" in fields else None,
            action=decode_enum(RevisionAction, fields["action"], f"{where}.action"),
            timestamp_utc=decode_text(fields["timestamp_utc"], f"{where}.timestamp_utc"),
            reason=decode_text(fields["reason"], f"{where}.reason"),
            key=decode_enum(PreferenceKey, fields["key"], f"{where}.key") if "key" in fields else None,
            layer=decode_enum(PreferenceLayer, fields["layer"], f"{where}.layer") if "layer" in fields else None,
            value=decode_text(fields["value"], f"{where}.value") if "value" in fields else None,
            restored_from_revision=(
                decode_revision(fields["restored_from_revision"], f"{where}.restored_from_revision")
                if "restored_from_revision" in fields else None
            ),
        )


@dataclass(frozen=True, slots=True)
class ScopeHistory:
    """One scope's settings: the last snapshot applies, the earlier ones are what undo restores."""

    next_revision: int = 1
    snapshots: tuple[Snapshot, ...] = (Snapshot(),)
    revisions: tuple[PreferenceRevision, ...] = ()

    def __post_init__(self) -> None:
        if not self.snapshots:
            raise PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, "undo_stack must not be empty")
        newest = max([snap.revision for snap in self.snapshots] + [row.revision for row in self.revisions])
        if self.next_revision <= newest:
            raise PreferenceStorageError(
                PreferenceRefusal.STORE_CORRUPT, f"next_revision {self.next_revision} repeats revision {newest}"
            )

    @property
    def current(self) -> Snapshot:
        return self.snapshots[-1]

    @property
    def revision(self) -> int:
        return self.next_revision - 1

    @property
    def can_undo(self) -> bool:
        return len(self.snapshots) > 1

    def to_dict(self) -> dict[str, object]:
        return {
            "next_revision": self.next_revision,
            "undo_stack": [snap.to_dict() for snap in self.snapshots],
            "revisions": [row.to_dict() for row in self.revisions],
        }

    @classmethod
    def decode(cls, raw: object, where: str, scope: PreferenceScope) -> ScopeHistory:
        fields = decode_fields(raw, where, required=frozenset({"next_revision", "undo_stack", "revisions"}))
        return cls(
            next_revision=decode_revision(fields["next_revision"], f"{where}.next_revision"),
            snapshots=decode_list(
                fields["undo_stack"], f"{where}.undo_stack", lambda item, at: _decode_snapshot(item, at, scope)
            ),
            revisions=decode_list(fields["revisions"], f"{where}.revisions", PreferenceRevision.decode),
        )


def _decode_snapshot(raw: object, where: str, scope: PreferenceScope) -> Snapshot:
    fields = decode_fields(
        raw, where, required=frozenset({"revision", "adaptation_opt_in", "adaptation_paused", "layers"})
    )
    raw_layers = fields["layers"]
    opted_in, paused = fields["adaptation_opt_in"], fields["adaptation_paused"]
    if not isinstance(raw_layers, dict) or type(opted_in) is not bool or type(paused) is not bool:
        raise PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, f"{where} is not a preference snapshot")
    layers: dict[PreferenceLayer, dict[PreferenceKey, Setting]] = {}
    for name, rows in raw_layers.items():
        layer = decode_enum(PreferenceLayer, name, f"{where}.layers")
        if layer not in PRECEDENCE_ORDER or layer_scope(layer) is not scope or not isinstance(rows, dict):
            raise PreferenceStorageError(
                PreferenceRefusal.STORE_CORRUPT, f"{where}.layers.{name} does not belong to the {scope.value} scope"
            )
        layers[layer] = dict(Setting.decode(key, row, f"{where}.layers.{name}.{key}") for key, row in rows.items())
    return Snapshot(decode_revision(fields["revision"], f"{where}.revision"), layers, LearningSwitch(opted_in, paused))


@dataclass(frozen=True, slots=True)
class InteractionRecord:
    epoch: str
    history: ScopeHistory


@dataclass(frozen=True, slots=True)
class StoreDocument:
    default: ScopeHistory = field(default_factory=ScopeHistory)
    projects: Mapping[str, ScopeHistory] = field(default_factory=dict)
    # project id -> side-angel session -> the epoch its settings were made for
    interactions: Mapping[str, Mapping[str, InteractionRecord]] = field(default_factory=dict)
    migrations: tuple[MigrationReceipt, ...] = ()

    def history(self, ref: ScopeRef) -> ScopeHistory:
        match ref:
            case DefaultScope():
                return self.default
            case ProjectScope(project_id):
                return self.projects[project_id] if project_id in self.projects else ScopeHistory()
            case InteractionScope(project_id, interaction):
                sessions = self.interactions.get(project_id, {})
                record = sessions.get(interaction.session)
                # A setting made for an earlier point of the session has expired with it.
                return record.history if record is not None and record.epoch == interaction.epoch else ScopeHistory()
            case _:
                assert_never(ref)

    def with_history(self, ref: ScopeRef, history: ScopeHistory) -> StoreDocument:
        match ref:
            case DefaultScope():
                return replace(self, default=history)
            case ProjectScope(project_id):
                return replace(self, projects={**self.projects, project_id: history})
            case InteractionScope(project_id, interaction):
                sessions = self.interactions.get(project_id, {})
                record = InteractionRecord(interaction.epoch, history)
                return replace(self, interactions={
                    **self.interactions, project_id: {**sessions, interaction.session: record},
                })
            case _:
                assert_never(ref)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": PREFERENCE_STORE_SCHEMA,
            "default": self.default.to_dict(),
            "projects": {name: history.to_dict() for name, history in self.projects.items()},
            "interactions": {
                project: {
                    session: {"epoch": record.epoch, "history": record.history.to_dict()}
                    for session, record in sessions.items()
                }
                for project, sessions in self.interactions.items()
            },
            "migrations": [receipt.to_dict() for receipt in self.migrations],
        }


def _decode_document(raw: Mapping[str, object]) -> StoreDocument:
    schema = raw.get("schema")
    if schema == PREFERENCE_STORE_SCHEMA_0_0_6:
        raise PreferenceStorageError(PreferenceRefusal.STORE_MIGRATION_REQUIRED, "written by 0.0.6")
    if schema != PREFERENCE_STORE_SCHEMA:
        raise PreferenceStorageError(
            PreferenceRefusal.STORE_SCHEMA_MISMATCH, f"expected schema {PREFERENCE_STORE_SCHEMA!r}, got {schema!r}"
        )
    fields = decode_fields(
        raw, "store", required=frozenset({"schema", "default", "projects", "interactions", "migrations"})
    )
    projects, interactions = fields["projects"], fields["interactions"]
    if not isinstance(projects, dict) or not isinstance(interactions, dict):
        raise PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, "projects and interactions must be JSON objects")
    return StoreDocument(
        default=ScopeHistory.decode(fields["default"], "default", PreferenceScope.DEFAULT),
        projects={
            ProjectScope(name).project_id: ScopeHistory.decode(row, f"projects.{name}", PreferenceScope.PROJECT)
            for name, row in projects.items()
        },
        interactions={
            ProjectScope(name).project_id: _decode_sessions(rows, f"interactions.{name}")
            for name, rows in interactions.items()
        },
        migrations=decode_list(fields["migrations"], "migrations", MigrationReceipt.decode),
    )


def _decode_sessions(raw: object, where: str) -> dict[str, InteractionRecord]:
    if not isinstance(raw, dict):
        raise PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, f"{where} must be a JSON object")
    records = {}
    for session, row in raw.items():
        fields = decode_fields(row, f"{where}.{session}", required=frozenset({"epoch", "history"}))
        records[session] = InteractionRecord(
            decode_text(fields["epoch"], f"{where}.{session}.epoch"),
            ScopeHistory.decode(fields["history"], f"{where}.{session}.history", PreferenceScope.INTERACTION),
        )
    return records


@dataclass(frozen=True, slots=True)
class EffectivePreference:
    """The value that applies, the scope it came from and why."""

    key: PreferenceKey
    value: str
    source_layer: PreferenceLayer
    revision: int
    reason: str

    @property
    def scope(self) -> PreferenceScope:
        return layer_scope(self.source_layer)

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key.value,
            "value": self.value,
            "scope": self.scope.value,
            "source_layer": self.source_layer.value,
            "revision": self.revision,
            "reason": self.reason,
        }


def _parse_layer(layer: PreferenceLayer | str) -> PreferenceLayer:
    try:
        parsed = PreferenceLayer(layer)
    except ValueError as error:
        raise PreferenceValidationError(PreferenceRefusal.INVALID_LAYER, f"unknown preference layer {layer!r}") from error
    if parsed not in PRECEDENCE_ORDER:
        raise PreferenceValidationError(
            PreferenceRefusal.LAYER_NOT_WRITABLE, f"preference layer {parsed.value!r} is read-only"
        )
    return parsed


def _require_reason(reason: str) -> str:
    if not isinstance(reason, str) or "\x00" in reason:
        raise PreferenceValidationError(PreferenceRefusal.INVALID_REASON, "reason must be a string without NUL bytes")
    if len(reason) > _MAX_REASON_CHARS:
        raise PreferenceValidationError(PreferenceRefusal.INVALID_REASON, f"reason exceeds {_MAX_REASON_CHARS} characters")
    return reason


def _require_flag(value: bool, name: str) -> bool:
    if type(value) is not bool:
        raise PreferenceValidationError(PreferenceRefusal.INVALID_FLAG, f"{name} must be a boolean")
    return value


def _project_id(ref: ScopeRef) -> str | None:
    return None if isinstance(ref, DefaultScope) else ref.project_id


class PreferenceStore:
    """Every mutation re-reads the file under its lock, so two clients never lose each other's change."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._document = self._read()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def document(self) -> StoreDocument:
        return self._document

    def _read(self) -> StoreDocument:
        raw = read_json_object(self._path)
        if raw is None:
            return StoreDocument()
        try:
            return _decode_document(raw)
        except PreferenceStorageError as error:
            raise PreferenceStorageError(error.code, f"{self._path}: {error.detail}") from error
        except PreferenceValidationError as error:
            raise PreferenceStorageError(
                PreferenceRefusal.STORE_CORRUPT, f"{self._path}: {error.code.value}: {error.detail}"
            ) from error

    def commit(self, change: Callable[[StoreDocument], tuple[StoreDocument, _Result]]) -> _Result:
        """Apply one pure change to the file as it is now, not as this client last saw it."""
        with exclusive_writer(self._path):
            before = self._read()
            after, result = change(before)
            if after is not before:
                write_json_object(self._path, after.to_dict())
            self._document = after
        return result

    def _advance(
        self,
        ref: ScopeRef,
        reduce: Callable[[Snapshot, int, str], tuple[Snapshot, tuple[PreferenceRevision, ...]]],
        expected: int | None,
    ) -> tuple[PreferenceRevision, ...]:
        def change(document: StoreDocument) -> tuple[StoreDocument, tuple[PreferenceRevision, ...]]:
            history = document.history(ref)
            if expected is not None and history.revision != expected:
                raise PreferenceConflictError(expected=expected, found=history.revision)
            snapshot, rows = reduce(history.current, history.next_revision, encode_time(datetime.now(UTC)))
            last = rows[-1].revision
            return document.with_history(ref, ScopeHistory(
                next_revision=last + 1,
                snapshots=(*history.snapshots, replace(snapshot, revision=last)),
                revisions=(*history.revisions, *rows),
            )), rows

        return self.commit(change)

    def set_settings(
        self,
        ref: ScopeRef,
        settings: Mapping[PreferenceKey, StrEnum],
        *,
        layer: PreferenceLayer,
        reason: str = "",
        expected: int | None = None,
    ) -> tuple[PreferenceRevision, ...]:
        """Set several keys as one change: one undo restores all of them."""
        if layer_scope(_parse_layer(layer)) is not _scope_kind(ref):
            raise PreferenceValidationError(
                PreferenceRefusal.INVALID_LAYER, f"{layer.value} does not belong to the {_scope_kind(ref).value} scope"
            )
        if not settings:
            raise PreferenceValidationError(PreferenceRefusal.SETTINGS_EMPTY, "no preference to set")
        clean = _require_reason(reason)

        def reduce(current: Snapshot, first: int, now: str) -> tuple[Snapshot, tuple[PreferenceRevision, ...]]:
            rows = tuple(
                PreferenceRevision(
                    revision=first + index, project_id=_project_id(ref), action=RevisionAction.SET, timestamp_utc=now,
                    reason=clean or f"set {key.value}={value.value} in {layer.value}",
                    key=key, layer=layer, value=value.value,
                )
                for index, (key, value) in enumerate(settings.items())
            )
            at = datetime.fromisoformat(now)
            made = {row.key: Setting(settings[row.key], row.revision, row.reason, at) for row in rows if row.key is not None}
            changed = current.with_layer(layer, {**current.layer(layer), **made})
            if layer is PreferenceLayer.PROJECT_SETTING:
                # The latest explicit choice for the project applies, whichever client made it.
                corrections = changed.layer(PreferenceLayer.EXPLICIT_CORRECTION)
                changed = changed.with_layer(
                    PreferenceLayer.EXPLICIT_CORRECTION, {key: row for key, row in corrections.items() if key not in made}
                )
            return changed, rows

        return self._advance(ref, reduce, expected)

    def clear_settings(
        self, ref: ScopeRef, *, layer: PreferenceLayer, key: PreferenceKey | None = None, reason: str = "",
        expected: int | None = None,
    ) -> PreferenceRevision:
        """Remove one key, or the whole layer when ``key`` is None."""
        clean = _require_reason(reason)

        def reduce(current: Snapshot, revision: int, now: str) -> tuple[Snapshot, tuple[PreferenceRevision, ...]]:
            kept = {} if key is None else {name: row for name, row in current.layer(layer).items() if name is not key}
            what = "all settings" if key is None else key.value
            return current.with_layer(layer, kept), (PreferenceRevision(
                revision=revision, project_id=_project_id(ref), action=RevisionAction.CLEAR, timestamp_utc=now,
                reason=clean or f"clear {what} from {layer.value}", key=key, layer=layer,
            ),)

        return self._advance(ref, reduce, expected)[0]

    def undo_scope(self, ref: ScopeRef, *, reason: str = "", expected: int | None = None) -> PreferenceRevision | None:
        """Restore the previous snapshot; None when there is nothing to undo."""
        clean = _require_reason(reason)

        def change(document: StoreDocument) -> tuple[StoreDocument, PreferenceRevision | None]:
            history = document.history(ref)
            if expected is not None and history.revision != expected:
                raise PreferenceConflictError(expected=expected, found=history.revision)
            if not history.can_undo:
                return document, None
            row = PreferenceRevision(
                revision=history.next_revision, project_id=_project_id(ref), action=RevisionAction.UNDO,
                timestamp_utc=encode_time(datetime.now(UTC)), reason=clean or "undo last preference change",
                restored_from_revision=history.snapshots[-2].revision,
            )
            return document.with_history(ref, ScopeHistory(
                history.next_revision + 1, history.snapshots[:-1], (*history.revisions, row)
            )), row

        return self.commit(change)

    # One project's calls, as the command line, `/memory` and the model context make them.

    def set_preference(
        self, project_id: str, key: str, value: str, *,
        layer: PreferenceLayer | str = PreferenceLayer.PROJECT_SETTING, reason: str = "",
    ) -> PreferenceRevision:
        project = ProjectScope(project_id)
        parsed_key, parsed_value = validate_preference_key_value(key, value)
        parsed_layer = _parse_layer(layer)
        ref = DefaultScope() if layer_scope(parsed_layer) is PreferenceScope.DEFAULT else project
        return self.set_settings(ref, {parsed_key: parsed_value}, layer=parsed_layer, reason=reason)[0]

    def clear_preference(
        self, project_id: str, key: str, *, layer: PreferenceLayer | str, reason: str = ""
    ) -> PreferenceRevision:
        project, parsed_key, parsed_layer = ProjectScope(project_id), validate_preference_key(key), _parse_layer(layer)
        ref = DefaultScope() if layer_scope(parsed_layer) is PreferenceScope.DEFAULT else project
        return self.clear_settings(ref, layer=parsed_layer, key=parsed_key, reason=reason)

    def undo(self, project_id: str, *, reason: str = "") -> PreferenceRevision | None:
        return self.undo_scope(ProjectScope(project_id), reason=reason)

    def can_undo(self, project_id: str) -> bool:
        return self._document.history(ProjectScope(project_id)).can_undo

    def reset_project(
        self, project_id: str, *, reason: str = "reset project preferences", expected: int | None = None
    ) -> PreferenceRevision:
        """Clear this project's settings. Defaults and other projects keep theirs."""
        clean = _require_reason(reason)
        ref = ProjectScope(project_id)

        def reduce(_current: Snapshot, revision: int, now: str) -> tuple[Snapshot, tuple[PreferenceRevision, ...]]:
            return Snapshot(), (PreferenceRevision(
                revision=revision, project_id=ref.project_id, action=RevisionAction.RESET_PROJECT,
                timestamp_utc=now, reason=clean,
            ),)

        return self._advance(ref, reduce, expected)[0]

    def learning(self, project_id: str) -> LearningSwitch:
        return self._document.history(ProjectScope(project_id)).current.learning

    def is_adaptation_opt_in(self, project_id: str) -> bool:
        return self.learning(project_id).opted_in

    def is_adaptation_paused(self, project_id: str) -> bool:
        return self.learning(project_id).paused

    def _switch(
        self, project_id: str, action: RevisionAction, value: bool, turn: Callable[[LearningSwitch], LearningSwitch],
        reason: str, expected: int | None,
    ) -> PreferenceRevision:
        ref, clean = ProjectScope(project_id), _require_reason(reason)

        def reduce(current: Snapshot, revision: int, now: str) -> tuple[Snapshot, tuple[PreferenceRevision, ...]]:
            return replace(current, learning=turn(current.learning)), (PreferenceRevision(
                revision=revision, project_id=ref.project_id, action=action, timestamp_utc=now,
                reason=clean or action.value, value="true" if value else "false",
            ),)

        return self._advance(ref, reduce, expected)[0]

    def set_adaptation_opt_in(
        self, project_id: str, opt_in: bool, *, reason: str = "", expected: int | None = None
    ) -> PreferenceRevision:
        _require_flag(opt_in, "opt_in")
        return self._switch(
            project_id, RevisionAction.SET_ADAPTATION_OPT_IN, opt_in,
            lambda switch: replace(switch, opted_in=opt_in), reason, expected,
        )

    def pause_adaptation(
        self, project_id: str, paused: bool = True, *, reason: str = "", expected: int | None = None
    ) -> PreferenceRevision:
        _require_flag(paused, "paused")
        action = RevisionAction.PAUSE_ADAPTATION if paused else RevisionAction.RESUME_ADAPTATION
        return self._switch(
            project_id, action, paused, lambda switch: replace(switch, paused=paused), reason, expected
        )

    def resume_adaptation(self, project_id: str, *, reason: str = "") -> PreferenceRevision:
        return self.pause_adaptation(project_id, False, reason=reason)

    def list_projects(self) -> tuple[str, ...]:
        return tuple(sorted(self._document.projects))

    def history(self, project_id: str) -> tuple[PreferenceRevision, ...]:
        return self._document.history(ProjectScope(project_id)).revisions

    def resolve(
        self, project_id: str, key: str, *, interaction: InteractionId | None = None,
        overlay: Mapping[PreferenceLayer, Mapping[PreferenceKey, StrEnum]] | None = None,
    ) -> EffectivePreference:
        """``overlay`` holds one panel's own choices; they are shown with their layer and never stored."""
        name = validate_preference_key(key)
        project = self._document.history(ProjectScope(project_id))
        learning = project.current.learning
        layers: dict[PreferenceLayer, Mapping[PreferenceKey, Setting]] = {
            **project.current.layers, **self._document.default.current.layers,
        }
        if interaction is not None:
            layers |= self._document.history(InteractionScope(project_id, interaction)).current.layers
        for layer in PRECEDENCE_ORDER:
            if layer is PreferenceLayer.ADAPTED_SUGGESTION and not learning.active:
                continue
            if overlay is not None and layer in overlay and name in overlay[layer]:
                return EffectivePreference(name, overlay[layer][name].value, layer, 0, "set on this panel")
            if layer in layers and name in layers[layer]:
                row = layers[layer][name]
                return EffectivePreference(name, row.value.value, layer, row.revision, row.reason)
        built_in = SYSTEM_DEFAULT_PREFERENCES[name].value
        for change in reversed(project.revisions):
            # A default that came back through an undo or a reset says so, with that revision.
            if change.action is RevisionAction.UNDO:
                return EffectivePreference(name, built_in, PreferenceLayer.UNDO, change.revision, change.reason)
            if change.action is RevisionAction.RESET_PROJECT:
                return EffectivePreference(name, built_in, PreferenceLayer.RESET, change.revision, change.reason)
        return EffectivePreference(name, built_in, PreferenceLayer.SYSTEM_DEFAULT, 0, "system default")

    def resolve_all(
        self, project_id: str, *, interaction: InteractionId | None = None,
        overlay: Mapping[PreferenceLayer, Mapping[PreferenceKey, StrEnum]] | None = None,
    ) -> dict[str, EffectivePreference]:
        return {
            key.value: self.resolve(project_id, key, interaction=interaction, overlay=overlay) for key in PreferenceKey
        }
