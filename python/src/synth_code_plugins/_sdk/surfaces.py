"""Surface-neutral plugin callbacks and typed outcomes."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .contracts import Health, JsonObject, ToolReceipt, ViewSpec
from .sources import SourceSnapshot

__all__ = ("ContextSnapshot", "Entrypoints", "RenderRequest", "RenderedView", "display_line")

_ANSI_SEQUENCE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[@-_]"
)


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    text: str
    health: Health


@dataclass(frozen=True, slots=True)
class RenderRequest:
    view: ViewSpec
    sources: Mapping[str, SourceSnapshot]
    cursors: Mapping[str, JsonObject]


@dataclass(frozen=True, slots=True)
class RenderedView:
    lines: tuple[str, ...]
    health: tuple[tuple[str, Health], ...]


@dataclass(frozen=True, slots=True)
class Entrypoints:
    skills: Mapping[str, str] = field(default_factory=dict)
    contexts: Mapping[str, Callable[[], ContextSnapshot]] = field(default_factory=dict)
    renderers: Mapping[str, Callable[[RenderRequest], tuple[str, ...]]] = field(
        default_factory=dict
    )
    tools: Mapping[str, Callable[[str, JsonObject], ToolReceipt]] = field(default_factory=dict)


def display_line(text: str) -> str:
    """Remove controls and formatting code points at the plugin output boundary."""
    return "".join(
        character for character in _ANSI_SEQUENCE.sub("", text) if character.isprintable()
    )
