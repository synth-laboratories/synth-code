"""The question for a project's panel script: its whole text, and the person's answer for exactly these bytes.

The terminal opens it for bytes without an answer and `/permissions` opens it again. The text is somebody else's,
so a character that could hide or move text is drawn as its number. Nothing runs from here; `panel_script_sources` keeps the answer.
"""
from __future__ import annotations

import curses
from dataclasses import dataclass
from pathlib import Path

from .cells import wrap_cells
from .context_transparency import short_digest
from .panel_script_sources import decide, project_script
from .panel_script_types import Choice, ProjectScript
from .render_types import Row
from .surface_lua import SurfaceLuaError

__all__ = ("PanelScript", "entry", "waiting")

_ANSWERS = ((Choice.OFF, "Keep off"), (Choice.ALLOWED, "Allow"))
_STATES = {Choice.WAITING: "waiting", Choice.ALLOWED: "allowed", Choice.OFF: "off"}


def _title(script: ProjectScript) -> str:
    return f"Project panel script · {_STATES[script.choice]}"


def entry(workspace: Path) -> ProjectScript | None:
    """The project's script for `/permissions`. One that cannot be read never runs, and `/blocks` says why."""
    try:
        return project_script(workspace)
    except SurfaceLuaError:
        return None


def waiting(workspace: Path) -> PanelScript | None:
    """The question the person has not answered for these bytes."""
    script = entry(workspace)
    return PanelScript(script) if script is not None and script.choice is Choice.WAITING else None


@dataclass(slots=True)
class PanelScript:
    script: ProjectScript
    answer: int = 0
    top: int = 0
    _page: int = 1

    @property
    def label(self) -> str:
        return _title(self.script)

    @property
    def outcome(self) -> str:
        return _title(self.script)

    def rows(self, width: int, height: int) -> list[Row]:
        shown = [piece for line in self.script.source.source.expandtabs(2).split("\n")
                 for piece in (wrap_cells(_plain(line), max(1, width - 4)) or [""])]
        head = [Row("brand", self.label),
                Row("muted", f"{self.script.source.name} · {short_digest(self.script.source.sha256)}")]
        answers = [Row("selection" if place == self.answer else "detail", text)
                   for place, (_, text) in enumerate(_ANSWERS)]
        position = 1
        self._page = max(1, height - len(head) - len(answers) - position)
        self.top = max(0, min(self.top, len(shown) - self._page))
        until = min(len(shown), self.top + self._page)
        return [*head, *(Row("detail", "  " + line) for line in shown[self.top:until]),
                Row("muted", f"{self.top + 1}-{until} of {len(shown)}"), *answers]

    def press(self, key: int | str) -> bool:
        """True when the person has answered."""
        match key:
            case curses.KEY_UP | curses.KEY_DOWN:
                self.top += -1 if key == curses.KEY_UP else 1
            case curses.KEY_PPAGE | curses.KEY_NPAGE:
                self.top += -self._page if key == curses.KEY_PPAGE else self._page
            case curses.KEY_LEFT | curses.KEY_RIGHT | 9:
                self.answer = 1 - self.answer
            case 10 | 13:
                self.script = decide(self.script, _ANSWERS[self.answer][0])
                return True
        self.top = max(0, self.top)
        return False


def _plain(line: str) -> str:
    return "".join(char if char.isprintable() else f"\\u{ord(char):04x}" for char in line)
