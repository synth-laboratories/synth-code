"""What `synth-code --resume NAME` opens: a recorded thread, or a saved view of the chosen run; never something else."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .session_client.attachment import LocalRunDiscovery
from .view import saved_view_exists

__all__ = ["DEFAULT_RUN", "ResumeCause", "ResumeRefused", "SavedView", "Thread", "resume_target"]

DEFAULT_RUN = "main"


class ResumeCause(StrEnum):
    """Why nothing opens."""

    NOTHING_RECORDED = "workspace_has_no_threads"
    NOT_RECORDED = "thread_not_recorded_here"


class ResumeRefused(Exception):
    """NAME is neither a thread of this workspace nor a saved view of the chosen run."""

    code = "resume_thread_unknown"
    stage = "resume_lookup"

    def __init__(self, name: str, cause: ResumeCause) -> None:
        self.name, self.cause = name, cause
        self.detail = f"No thread {name!r} in this workspace."
        super().__init__(self.detail)


@dataclass(frozen=True, slots=True)
class Thread:
    """A recorded run, opened in its own main view."""

    run: str


@dataclass(frozen=True, slots=True)
class SavedView:
    """A view somebody saved of the run that is already chosen."""

    run: str
    view: str


def resume_target(state: Path, run: str, name: str) -> Thread | SavedView:
    """What NAME means in STATE when RUN is chosen.

    A run chosen with `--run` keeps its own views first, as in a reload. Otherwise a thread comes before a view.
    """
    recorded = LocalRunDiscovery.saved_run_ids(state)
    viewed = saved_view_exists(state, run, name)
    if viewed and (run != DEFAULT_RUN or name not in recorded):
        return SavedView(run, name)
    if name in recorded:
        return Thread(name)
    raise ResumeRefused(name, ResumeCause.NOT_RECORDED if recorded else ResumeCause.NOTHING_RECORDED)
