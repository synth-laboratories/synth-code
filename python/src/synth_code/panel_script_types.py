"""What a session's panel scripts are, for those who gather them and those who run them.

The notebook's cells run scripts too, and its app ships with the standard library alone. So nothing here, and
nothing `block_lua` imports, may need the plugin store.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from .surface_lua import LuaScriptSource, SurfaceLuaError

SCRIPT: Final = "panels.lua"


class ScriptOrigin(StrEnum):
    USER = "user"
    PROJECT = "project"
    PACK = "pack"


class Choice(StrEnum):
    """The person's answer for exactly these bytes. `waiting` is no answer yet, also after a change."""

    WAITING = "waiting"
    ALLOWED = "allowed"
    OFF = "off"


@dataclass(frozen=True, slots=True)
class ProjectScript:
    workspace: Path
    source: LuaScriptSource
    choice: Choice


@dataclass(frozen=True, slots=True)
class RefusedScript:
    """A script that is there and cannot be read safely. The others still run."""

    name: str
    origin: ScriptOrigin
    error: SurfaceLuaError


@dataclass(frozen=True, slots=True)
class ScriptSources:
    scripts: tuple[LuaScriptSource, ...] = ()
    refused: tuple[RefusedScript, ...] = ()
    project: ProjectScript | None = None

    @property
    def found(self) -> bool:
        return bool(self.scripts or self.refused)
