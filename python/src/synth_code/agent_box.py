"""The box that a session runs in, as every client shows it (SUB-1536).

The runtime (`src/agent_box/session.rs`) reports it in the session's state. `/box` is `box_command.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from .approval_marks import visible
from .home_paths import home_relative
from .limits import LIMITS

__all__ = ("BoxState", "count", "event_line", "offer", "shown", "size", "status_line", "stays_out")


class BoxState(StrEnum):
    """`State` in `src/agent_box/session.rs`."""

    STARTING = "starting"
    RUNNING = "running"
    FAILED = "failed"
    ENDED = "ended"

    @property
    def words(self) -> str:
        return _STATES[self]


_STATES: Final[Mapping[BoxState, str]] = {
    BoxState.STARTING: "Box starts",
    BoxState.RUNNING: "In a box",
    BoxState.FAILED: "Box not started",
    BoxState.ENDED: "Box ended",
}


def count(number: int, word: str) -> str:
    return f"{number:,} {word}" if number == 1 else f"{number:,} {word}s"


def size(length: int) -> str:
    return f"{length:,} bytes" if length < 10_000 else f"{length / 1_000_000:,.1f} MB"


def stays_out(rows: Sequence[Mapping[str, str]]) -> list[str]:
    """What of a folder does not go into a box."""
    named = LIMITS.box_named_paths_max
    lines = [f"Stays out · {row['path']} · {row['why']}" for row in rows[:named]]
    return lines + ([f"Stays out · {len(rows) - named:,} more"] if len(rows) > named else [])


def shown(owner: Mapping[str, Any]) -> dict[str, object] | None:
    """The session's box for a client's header; None for a session on the Mac."""
    found = owner.get("agent_box")
    if not isinstance(found, Mapping):
        return None
    changes = found.get("changes") or {}
    return {"state": str(found["state"]), "words": BoxState(found["state"]).words, "path": str(found["package"]),
            "changes": int(changes.get("files", 0)), "fault": visible(str(found.get("fault") or ""))}


def status_line(owner: Mapping[str, Any]) -> str | None:
    """One line for `/status`."""
    if (box := shown(owner)) is None:
        return None
    changes = count(int(str(box["changes"])), "change") + " not copied" if box["changes"] else None
    return " · ".join(filter(None, (str(box["words"]), home_relative(Path(str(box["path"]))), str(box["fault"]), changes)))


def offer(owner: Mapping[str, Any], run: str) -> str | None:
    """What a person hears who leaves a session whose box changed something."""
    box = shown(owner)
    if box is None or not box["changes"]:
        return None
    return f"{count(int(str(box['changes'])), 'change')} from the box not copied. To see and copy them: synth-code --run {run} box copy"


def event_line(kind: str, data: Mapping[str, Any]) -> str:
    """The line of the conversation for a `box.` event."""
    if kind == "box.started":
        return f"Runs in a box · copy of {home_relative(Path(data['package']))} · no network, no keys"
    if kind == "box.agent_started":
        return f"{str(data['agent']).title()} works in a box of its own · copy of {home_relative(Path(data['package']))} · asks {data['model']}"
    if kind == "box.agent_finished":
        ending = f"did not finish · {visible(data['fault'])}" if data["fault"] else "is done"
        changes = f" · {count(data['changes'], 'change')}: /box agent changes" if data["changes"] else ""
        return f"{str(data['agent']).title()} {ending}{changes}"
    return f"Copied {count(len(data['paths']), 'change')} from the box to {home_relative(Path(data['folder']))}"
