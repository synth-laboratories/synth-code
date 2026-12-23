"""Whether the terminal can start itself again. Asked before it closes anything: a program that is
gone (an upgrade moved it) used to end the client instead of reloading it."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

__all__ = ["program_argv", "reload_refusal"]


def program_argv(launcher: Sequence[str] | None) -> list[str]:
    """How this client was started."""
    return list(launcher or [str(Path(sys.argv[0]).absolute())])


def reload_refusal(program: str | None) -> str:
    """Why PROGRAM cannot start, for the status line; empty when it can. A host that starts the
    terminal itself names no program and decides on its own what a reload is."""
    if program is None or shutil.which(program) is not None:
        return ""
    name = Path(program).name
    if os.path.lexists(program):
        return f"Reload unavailable · {name} is not a program"
    return f"Reload unavailable · {name} is no longer installed"
