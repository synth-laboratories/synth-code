"""The sessions Manager started in this project, by the goal the owner confirmed (SUB-452).

A session is listed only while the owner's confirmation for it still stands: the same project and
folder, not revoked, and the goal recorded under that confirmation. Its run id is never shown.
Opening one is the terminal's ordinary run switch, so the draft and its recipient stay behind.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from ..commands import OpenRun, Overlay, RunOpening
from ..labels import fit_name
from .storage import Local, key

__all__ = ["MANAGER_PREFIX", "ManagerSession", "command", "started"]

# What the run of every Manager session begins with, its tasks included.
MANAGER_PREFIX = "mgr-"
_TASK_PREFIX = MANAGER_PREFIX + "task-"
_GOAL_CELLS = 72


@dataclass(frozen=True, slots=True)
class ManagerSession:
    run: str
    goal: str


def started(local: Local, runs: Iterable[str]) -> tuple[ManagerSession, ...]:
    """The confirmed Manager sessions among RUNS, in the order of RUNS (newest first)."""
    found = []
    for run in runs:
        if not run.startswith(MANAGER_PREFIX) or run.startswith(_TASK_PREFIX):
            continue
        lease, brief = local.get("pair-" + key(run)), local.get("brief-" + key(run))
        goal = brief.get("goal")
        if (
            lease.get("host") == "manager" and lease.get("run") == run
            and lease.get("boundary") == local.boundary and lease.get("revoked") is False
            and brief.get("confirmation") == lease.get("confirmation")
            and isinstance(goal, str) and goal.strip()
        ):
            found.append(ManagerSession(run, " ".join(goal.split())))
    return tuple(found)


def command(rest: str, local: Local, runs: Iterable[str]) -> Overlay | OpenRun:
    """`/manager sessions` lists them; `/manager open N` opens the one with that number."""
    if local.client.viewer is not None:
        raise ValueError("Manager requires the owner terminal")
    sessions, words = started(local, runs), rest.split()
    if words == ["sessions"]:
        rows = [
            f"{number}  {fit_name(session.goal, _GOAL_CELLS)}"
            + (" · current" if session.run == local.client.run else "")
            for number, session in enumerate(sessions, 1)
        ]
        return Overlay("\n".join(["Manager sessions", *(rows or ["None"])]))
    if len(words) == 2 and words[0] == "open" and words[1].isdecimal():
        number = int(words[1])
        if not 1 <= number <= len(sessions):
            raise ValueError(f"No Manager session {number}")
        return OpenRun(RunOpening.RESUME, sessions[number - 1].run)
    raise ValueError("Usage: /manager [sessions|open N]")
