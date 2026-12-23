"""What a notebook tool is, and what the host that offers it supplies."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .notebook_grant_binding import NotebookGrantBinding
from .notebook_project import NotebookProject
from .notebook_workspace import CodeFolder
from .notebook_writeup import ReviewRequest
from .notebook_writeup_review import Review

__all__ = ("DraftReviewer", "NotebookTool", "ToolHost", "ToolSource")


# Asks the Advisor of the host's own run, and always answers within its time limit.
DraftReviewer = Callable[[ReviewRequest, Path], Review]


@dataclass(frozen=True, slots=True)
class NotebookTool:
    """One scoped tool bound to a grant. Every host offers this same definition."""

    name: str
    call: Callable[..., dict[str, Any]]
    read_only: bool


@dataclass(frozen=True, slots=True)
class ToolHost:
    """What a tool source may use: one grant, its project, and the host's own revocation check."""

    binding: NotebookGrantBinding
    project: NotebookProject | CodeFolder | None
    require_active: Callable[[], Any] | None
    workspace: Path | None = None
    reviewer: DraftReviewer | None = None

    def check(self) -> None:
        if self.require_active is not None:
            self.require_active()

    def open(self) -> NotebookProject | CodeFolder:
        return self.project if self.project is not None else NotebookProject.open(self.binding.project_root)

    def run(self, operation: Callable[[NotebookProject | CodeFolder], dict[str, Any]]) -> dict[str, Any]:
        """Run one operation. A host revoked meanwhile gets no result."""
        self.check()
        result = operation(self.open())
        self.check()
        return result


ToolSource = Callable[[ToolHost, frozenset[str]], tuple[NotebookTool, ...]]
