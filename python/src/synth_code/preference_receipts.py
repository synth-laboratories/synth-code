"""What the move from the two 0.0.6 stores kept, and why. Receipts live in the store they describe."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TypeVar

from .preference_vocabulary import (
    PreferenceKey,
    PreferenceLayer,
    PreferenceRefusal,
    PreferenceStorageError,
    validate_preference_key_value,
)

__all__ = [
    "Disagreement",
    "KeptBecause",
    "MigratedSetting",
    "MigrationReceipt",
    "SetAt",
    "SettingSource",
    "TimeAbsence",
    "decode_enum",
    "decode_fields",
    "decode_list",
    "decode_revision",
    "decode_set_at",
    "decode_text",
    "decode_time",
    "encode_set_at",
    "encode_time",
]

_Member = TypeVar("_Member", bound=StrEnum)
_Item = TypeVar("_Item")


class TimeAbsence(StrEnum):
    """0.0.6 side-angel settings carried no time."""

    NOT_RECORDED = "not_recorded"


SetAt = datetime | TimeAbsence


def _corrupt(detail: str) -> PreferenceStorageError:
    return PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, detail)


def decode_fields(raw: object, where: str, *, required: frozenset[str], optional: frozenset[str] = frozenset()) -> Mapping[str, object]:
    """An object with exactly the known fields; an unknown one is refused by name."""
    if not isinstance(raw, dict):
        raise _corrupt(f"{where} must be a JSON object")
    if unknown := sorted(set(raw) - required - optional):
        raise PreferenceStorageError(PreferenceRefusal.STORE_UNKNOWN_FIELD, f"{where} has unknown fields: {', '.join(unknown)}")
    if missing := sorted(required - set(raw)):
        raise _corrupt(f"{where} is missing: {', '.join(missing)}")
    return raw


def decode_text(raw: object, where: str) -> str:
    if not isinstance(raw, str):
        raise _corrupt(f"{where} must be a string")
    return raw


def decode_revision(raw: object, where: str) -> int:
    if type(raw) is not int or raw < 0:
        raise _corrupt(f"{where} must be a non-negative integer")
    return raw


def decode_enum(kind: type[_Member], raw: object, where: str) -> _Member:
    try:
        return kind(decode_text(raw, where))
    except ValueError as error:
        if isinstance(error, PreferenceStorageError):
            raise
        raise _corrupt(f"{where} has unknown value {raw!r}") from error


def decode_list(raw: object, where: str, item: Callable[[object, str], _Item]) -> tuple[_Item, ...]:
    if not isinstance(raw, list):
        raise _corrupt(f"{where} must be a list")
    return tuple(item(value, f"{where}[{index}]") for index, value in enumerate(raw))


def decode_time(raw: object, where: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(decode_text(raw, where))
    except ValueError as error:
        if isinstance(error, PreferenceStorageError):
            raise
        raise _corrupt(f"{where} is not a time") from error
    if parsed.tzinfo is None:
        raise _corrupt(f"{where} has no time zone")
    return parsed


def encode_time(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def decode_set_at(raw: object, where: str) -> SetAt:
    return TimeAbsence.NOT_RECORDED if raw == TimeAbsence.NOT_RECORDED.value else decode_time(raw, where)


def encode_set_at(value: SetAt) -> str:
    return value.value if isinstance(value, TimeAbsence) else encode_time(value)


class SettingSource(StrEnum):
    MEMORY_STORE = "memory_store"
    COMPANION_PROJECT = "companion_project"
    COMPANION_DEFAULTS = "companion_defaults"
    COMPANION_INTERACTION = "companion_interaction"
    # A value already in the single store when a 0.0.6 file arrived.
    CURRENT_STORE = "current_store"


class KeptBecause(StrEnum):
    NEWER = "newer"
    NARROWER_SCOPE = "narrower_scope"
    HIGHER_LAYER = "higher_layer"
    RECORDED_TIME = "recorded_time"
    # Two side-angel files, neither with a time: the one moved first stays.
    FIRST_MOVED = "first_moved"


@dataclass(frozen=True, slots=True)
class MigratedSetting:
    """One setting under its current name, beside the words the old file used."""

    source: SettingSource
    written_key: str
    written_value: str
    key: PreferenceKey
    value: StrEnum
    layer: PreferenceLayer
    set_at: SetAt

    def __post_init__(self) -> None:
        validate_preference_key_value(self.key, self.value)

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source.value,
            "written_key": self.written_key,
            "written_value": self.written_value,
            "key": self.key.value,
            "value": self.value.value,
            "layer": self.layer.value,
            "set_at": encode_set_at(self.set_at),
        }

    @classmethod
    def decode(cls, raw: object, where: str) -> MigratedSetting:
        fields = decode_fields(raw, where, required=frozenset(
            {"source", "written_key", "written_value", "key", "value", "layer", "set_at"}
        ))
        key, value = validate_preference_key_value(
            decode_text(fields["key"], f"{where}.key"), decode_text(fields["value"], f"{where}.value")
        )
        return cls(
            source=decode_enum(SettingSource, fields["source"], f"{where}.source"),
            written_key=decode_text(fields["written_key"], f"{where}.written_key"),
            written_value=decode_text(fields["written_value"], f"{where}.written_value"),
            key=key,
            value=value,
            layer=decode_enum(PreferenceLayer, fields["layer"], f"{where}.layer"),
            set_at=decode_set_at(fields["set_at"], f"{where}.set_at"),
        )


@dataclass(frozen=True, slots=True)
class Disagreement:
    """Two 0.0.6 settings for one key. Both are named; one applies."""

    project_id: str
    kept: MigratedSetting
    set_aside: MigratedSetting
    because: KeptBecause

    def __post_init__(self) -> None:
        if self.kept.key is not self.set_aside.key or self.kept.value is self.set_aside.value:
            raise ValueError("disagreement_requires_two_values_for_one_key")

    def to_dict(self) -> dict[str, object]:
        return {
            "project_id": self.project_id,
            "kept": self.kept.to_dict(),
            "set_aside": self.set_aside.to_dict(),
            "because": self.because.value,
        }

    @classmethod
    def decode(cls, raw: object, where: str) -> Disagreement:
        fields = decode_fields(raw, where, required=frozenset({"project_id", "kept", "set_aside", "because"}))
        return cls(
            project_id=decode_text(fields["project_id"], f"{where}.project_id"),
            kept=MigratedSetting.decode(fields["kept"], f"{where}.kept"),
            set_aside=MigratedSetting.decode(fields["set_aside"], f"{where}.set_aside"),
            because=decode_enum(KeptBecause, fields["because"], f"{where}.because"),
        )


@dataclass(frozen=True, slots=True)
class MigrationReceipt:
    """One 0.0.6 source, moved once. ``sha256`` stops a second import of the same bytes."""

    source: SettingSource
    path: str
    sha256: str
    migrated_at: datetime
    settings: tuple[MigratedSetting, ...]
    disagreements: tuple[Disagreement, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source.value,
            "path": self.path,
            "sha256": self.sha256,
            "migrated_at": encode_time(self.migrated_at),
            "settings": [item.to_dict() for item in self.settings],
            "disagreements": [item.to_dict() for item in self.disagreements],
        }

    @classmethod
    def decode(cls, raw: object, where: str) -> MigrationReceipt:
        fields = decode_fields(raw, where, required=frozenset(
            {"source", "path", "sha256", "migrated_at", "settings", "disagreements"}
        ))
        return cls(
            source=decode_enum(SettingSource, fields["source"], f"{where}.source"),
            path=decode_text(fields["path"], f"{where}.path"),
            sha256=decode_text(fields["sha256"], f"{where}.sha256"),
            migrated_at=decode_time(fields["migrated_at"], f"{where}.migrated_at"),
            settings=decode_list(fields["settings"], f"{where}.settings", MigratedSetting.decode),
            disagreements=decode_list(fields["disagreements"], f"{where}.disagreements", Disagreement.decode),
        )
