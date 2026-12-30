"""The errors of one Lean check, read from its diagnostics: where each stands, what it says, and its goal."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass

from synth_code.notebook_lean_check import CheckStatus

from .limits import LIMITS
from .notebook_limited import Limited, Part, cut_text, first

__all__ = ("LeanError", "check_errors")

# Lean's own diagnostic form. The screen writes the same form with the word "refused".
_PLACED = re.compile(
    r"(?m)^(?:\./)?(?P<file>[^\n:]+\.lean):(?P<line>\d+):(?P<column>\d+): "
    r"(?P<severity>error|warning|info|refused)(?:\([\w.]+\))?: ?"
)
_ERRORS = frozenset({"error", "refused"})
# Checks that ended about the source. Another ending says nothing of the proof.
_ANSWERED = frozenset({CheckStatus.FAILED, CheckStatus.REFUSED, CheckStatus.UNCONFIRMED, CheckStatus.LIMITED})


@dataclass(frozen=True, slots=True)
class LeanError:
    """``file`` and ``line`` are None when Lean gave no place. ``goal`` is what follows the first line."""

    file: str | None
    line: int | None
    summary: str
    goal: str

    @property
    def text(self) -> str:
        place = f"{self.file}:{self.line}: " if self.file is not None else ""
        return f"{place}{self.summary}" + (f"\n{self.goal}" if self.goal else "")


def _error(file: str | None, line: int | None, said: str) -> LeanError:
    summary, _, goal = cut_text(said.strip("\n").rstrip(), LIMITS.notebook_lean_error_chars).partition("\n")
    return LeanError(file, line, summary, goal)


def check_errors(
    status: str, diagnostics: str, files: Collection[str]
) -> tuple[tuple[LeanError, ...], Limited | None]:
    """The errors in ``files``, in Lean's order, and what the limit left out."""
    if status not in tuple(_ANSWERED):
        return (), None
    places = list(_PLACED.finditer(diagnostics))
    ends = [place.start() for place in places[1:]] + [len(diagnostics)]
    found = [
        _error(place["file"], int(place["line"]), diagnostics[place.end() : end])
        for place, end in zip(places, ends, strict=False)
        if place["severity"] in _ERRORS and place["file"] in files
    ]
    if not found and diagnostics.strip():
        found = [_error(None, None, diagnostics)]
    shown, left = first(found, LIMITS.notebook_lean_errors_shown, Part.ERRORS)
    return tuple(shown), left
