"""The shell command that reaches a session again, complete enough to run as printed."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Protocol

from .session import state_for

DEFAULT_RUN = "main"


class Session(Protocol):
    """A run at a state folder: a connected client, or the saved state of one."""

    @property
    def state(self) -> Path: ...

    @property
    def run(self) -> str: ...


def session_command(session: Session, workspace: Path, *argv: str) -> str:
    """`synth-code ARGV…` with the options SESSION needs when they differ from the shell's defaults."""
    options: list[str] = []
    if workspace.resolve() != Path.cwd().resolve():
        options += ["--workspace", str(workspace)]
    if session.state.resolve() != state_for(workspace).resolve():
        options += ["--state", str(session.state)]
    if session.run != DEFAULT_RUN:
        options += ["--run", session.run]
    return shlex.join(["synth-code", *options, *argv])
