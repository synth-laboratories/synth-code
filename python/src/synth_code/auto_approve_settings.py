"""Whether a reviewer model looks at what waits for the person's yes, per project, and which model it is (SUB-1539).

Actor: the person, with `/auto-approve`. Operation: switch the reviewer on or off. Resource: the actions that agents of
one project wait with. Authority: the person alone. The list lies in Synth Code's own folder, which no command reaches.
`src/auto_approve.rs` reads the mode from the same list. A list that cannot be read means off, and the command says so.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final, TypeAlias

from .loopback_url import LocalRuntimeError, runs_at_ollama, validate_loopback_url
from .model_access import SIGNED_IN, Route
from .off_limits import folded, own_folders
from .owner_file import exclusive
from .owner_file import replace as replace_file
from .plain_file import canonical, decode, read

__all__ = ("LIST", "OFF", "LabModel", "LocalModel", "Mode", "Reviewer", "Setting", "SettingUnreadable", "keep", "next_time", "setting_of")

LIST: Final = "auto-approve.json"
_SCHEMA: Final = "synth-auto-approve/v1"


class SettingUnreadable(ValueError):
    """The list says nothing, so no reviewer is asked."""


class Mode(StrEnum):
    OFF = "off"
    # The reviewer's answer stands on the card and decides nothing.
    ADVICE = "advice"
    # A clear yes to a low-risk action lets it run, until a time.
    LOW = "low"


class LabProvider(StrEnum):
    """The providers of `notebook_model_providers` that need no key of their own."""

    CODEX = "codex"
    INKLING = "inkling"


@dataclass(frozen=True, slots=True)
class LabModel:
    """A model of a company, over the person's account."""

    provider: LabProvider
    model: str

    @property
    def label(self) -> str:
        return f"{self.provider} {self.model}"

    @property
    def route(self) -> Route:
        return Route(SIGNED_IN[self.provider], self.model)

    def row(self) -> dict[str, str]:
        return {"kind": "lab", "provider": self.provider.value, "model": self.model}


@dataclass(frozen=True, slots=True)
class LocalModel:
    """A model that a server on this Mac runs."""

    url: str
    model: str

    def __post_init__(self) -> None:
        try:
            same = validate_loopback_url(self.url).base_url == self.url
        except LocalRuntimeError as error:
            raise ValueError(error.detail) from error
        if not same:
            raise ValueError("url")
        if not self.model or not self.model.strip() or "\x00" in self.model:
            raise ValueError("model")
        if runs_at_ollama(self.model):
            raise ValueError("This model runs at ollama.com, not on this Mac")

    @property
    def label(self) -> str:
        return f"local {self.url} {self.model}"

    def row(self) -> dict[str, str]:
        return {"kind": "local", "url": self.url, "model": self.model}


Reviewer: TypeAlias = LabModel | LocalModel


@dataclass(frozen=True, slots=True)
class Setting:
    mode: Mode
    reviewer: Reviewer | None = None
    # When LOW ends and becomes ADVICE; None for the others.
    until: datetime | None = None


OFF: Final = Setting(Mode.OFF)


def next_time(clock: time, now: datetime | None = None) -> datetime:
    """The next time that it is CLOCK here: always within a day, also where the clocks change."""
    now = datetime.now().astimezone() if now is None else now
    today = datetime.combine(now.date(), clock)
    found = next(day for day in (today.astimezone(), (today + timedelta(days=1)).astimezone()) if day > now)
    return min(found, now.replace(second=0, microsecond=0) + timedelta(days=1))


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _setting(row: Mapping[str, object]) -> Setting:
    """What ROW says now. A window that is over leaves the advice."""
    mode, reviewer, until = Mode(row["mode"]), _reviewer(row["reviewer"]), row.get("until")
    if mode is Mode.OFF or (mode is Mode.LOW) != (until is not None):
        raise ValueError("mode")
    if until is None:
        return Setting(mode, reviewer)
    ends = datetime.fromisoformat(until)
    return Setting(mode, reviewer, ends) if datetime.now(UTC) < ends else Setting(Mode.ADVICE, reviewer)


def _reviewer(row: Mapping[str, str]) -> Reviewer:
    match row:
        case {"kind": "lab", "provider": str(provider), "model": str(model)} if len(row) == 3 and model:
            return LabModel(LabProvider(provider), model)
        case {"kind": "local", "url": str(url), "model": str(model)} if len(row) == 3 and model:
            return LocalModel(url, model)
    raise ValueError("reviewer")


def _rows(path: Path) -> list[dict]:
    try:
        raw = read(path)
        if raw is None:
            return []
        document = decode(raw)
        rows = document["projects"]
        if document["schema"] != _SCHEMA or set(document) != {"schema", "projects"}:
            raise ValueError("fields")
        for row in rows:
            if set(row) - {"until"} != {"project", "mode", "reviewer", "since"} or not isinstance(row["project"], str):
                raise ValueError("row")
            _setting(row)
    except NotADirectoryError:
        return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise SettingUnreadable(f"The list of reviewers cannot be read, so none is asked · {path}") from error
    return rows


def _same(row: Mapping[str, str], project: Path) -> bool:
    return folded(Path(row["project"])) == folded(project)


def setting_of(project: Path, home: Path | None = None, environ: Mapping[str, str] | None = None) -> Setting:
    """What the person set for exactly PROJECT; a folder around it or in it sets nothing. Raises SettingUnreadable."""
    real, folders = project.resolve(), own_folders(home or Path.home(), os.environ if environ is None else environ)
    found = [row for folder in folders for row in _rows(folder / LIST) if _same(row, real)]
    # The last folder is the one in use; `keep` writes only there and removes the others.
    return _setting(found[-1]) if found else OFF


def keep(project: Path, setting: Setting, home: Path | None = None, environ: Mapping[str, str] | None = None) -> None:
    """Make SETTING the only one of PROJECT: the person's own decision. It holds for actions from now on."""
    real, folders = project.resolve(), own_folders(home or Path.home(), os.environ if environ is None else environ)
    for folder in folders:
        path = folder / LIST
        add = folder == folders[-1] and setting.mode is not Mode.OFF
        if not add and read(path) is None:
            continue
        with exclusive(folder, LIST):
            before = read(path)
            rows = [row for row in _rows(path) if not _same(row, real)]
            if add:
                if setting.reviewer is None:
                    raise ValueError("reviewer")
                until = {} if setting.until is None else {"until": _stamp(setting.until)}
                rows.append({"project": str(real), "mode": setting.mode.value, "reviewer": setting.reviewer.row(),
                             "since": _stamp(datetime.now(UTC)), **until})
            replace_file(path, before, canonical({"schema": _SCHEMA, "projects": rows}))
