"""Whether programs connected over MCP may answer what a session's agent asks for.

Actor: a program connected to `synth-code mcp serve`. Operation: approve a card of the session's
agent. Resource: this person's files, network and programs. Authority: this person's choice for this
run, kept with their own settings and read again for each answer. Until they choose, the edition
decides (`edition.MCP_APPROVALS`).

It never covers a card that a program asked for itself: `session_mcp` refuses those first.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Self, TextIO

from .companion.storage import canonical, decode, exclusive, read
from .companion.storage import replace as replace_file
from .edition import BUILD_EDITION, MCP_APPROVALS, Edition, McpApprovals
from .memory_paths import HOME_ENV

__all__ = ("AnswerChoice", "Answers", "ChoiceRefused", "run_cli")

_SCHEMA: Final = "synth-mcp-answers/v1"
_FOLDER: Final = "mcp-answers"
_YES: Final = "yes"


class ChoiceRefused(ValueError):
    """The choice was not made by a person at a terminal."""


@dataclass(frozen=True, slots=True)
class Answers:
    setting: McpApprovals
    since: str | None = None  # when the person chose; without it the edition decides


class AnswerChoice:
    """The choice for one run of one workspace."""

    def __init__(self, folder: Path, state: Path, run: str, edition: Edition) -> None:
        self._folder = folder
        self._session = {"state": str(state.resolve()), "run": run}
        self._path = folder / f"{hashlib.sha256(canonical(self._session)).hexdigest()}.json"
        self._edition = edition
        self.run = run

    @classmethod
    def of_person(cls, state: Path, run: str, edition: Edition = BUILD_EDITION) -> Self:
        named = os.environ.get(HOME_ENV, "").strip()
        home = Path(named).expanduser() if named else Path.home() / ".synth-code"
        return cls(home / _FOLDER, state, run, edition)

    @property
    def answers(self) -> Answers:
        """What holds now. A kept choice that cannot be read raises, so nothing is approved by it."""
        raw = read(self._path)
        if raw is None:
            return Answers(MCP_APPROVALS[self._edition])
        kept = decode(raw)
        setting, since = kept.pop("setting", None), kept.pop("since", None)
        if kept != {"schema": _SCHEMA, **self._session} or setting not in set(McpApprovals) or not isinstance(since, str):
            raise ValueError("the choice about approvals over MCP cannot be read")
        return Answers(McpApprovals(setting), since)

    def turn(self, setting: McpApprovals) -> None:
        since = datetime.now(UTC).isoformat(timespec="seconds")
        kept = canonical({"schema": _SCHEMA, **self._session, "setting": setting.value, "since": since})
        with exclusive(self._folder, self._path.stem):
            replace_file(self._path, read(self._path), kept)

    @property
    def words(self) -> str:
        command = f"synth-code --run {self.run} mcp approvals"
        try:
            now = self.answers
        except (OSError, ValueError):
            return f"Approvals over MCP: off, the saved choice cannot be read · run {self.run}\nChoose again: {command} off"
        when = "by default" if now.since is None else f"since {now.since}"
        other = McpApprovals.OFF if now.setting is McpApprovals.ON else McpApprovals.ON
        return f"Approvals over MCP: {now.setting} {when} · run {self.run}\nTurn {other}: {command} {other}"


def run_cli(choice: AnswerChoice, wanted: McpApprovals | None, answers: TextIO, shown: TextIO) -> None:
    """Show the choice, or change it. Only a person at a terminal turns it on."""
    if wanted is McpApprovals.ON and choice.answers.setting is McpApprovals.OFF:
        if not (answers.isatty() and shown.isatty()):
            raise ChoiceRefused("Turn this on in a terminal")
        shown.write(
            f"Programs connected over MCP will approve what the agent of run {choice.run} asks for,\n"
            "without you. That can change files and run commands.\n"
            f"Type {_YES} to turn it on: "
        )
        shown.flush()
        if answers.readline().strip().lower() != _YES:
            shown.write("Not changed\n")
            return
        choice.turn(McpApprovals.ON)
    elif wanted is McpApprovals.OFF:
        choice.turn(McpApprovals.OFF)
    shown.write(f"{choice.words}\n")
