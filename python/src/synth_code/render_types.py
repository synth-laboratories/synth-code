"""Immutable row values shared by transcript composition and terminal painting."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from rich.style import Style

__all__ = ["Attention", "DisplayRole", "NodePhase", "PanelState", "Row", "Span"]


class Span(NamedTuple):
    text: str
    style: Style | None = None
    control: None = None


class Attention(StrEnum):
    """What a count asks of the person, by the style that says it: a decision, a look, or nothing."""

    NEEDS_YOU = "approval-actions"
    ACTIVE = "side"
    QUIET = "muted"


class DisplayRole(StrEnum):
    DEFAULT = ""
    AGENT = "agent"
    AGENT_NOTICE = "agent-notice"
    AGENT_WARNING = "agent-warning"
    APPROVAL = "approval"
    APPROVAL_ACTIONS = "approval-actions"
    APPROVAL_ADD = "approval-add"
    APPROVAL_CARD = "approval-card"
    APPROVAL_DEL = "approval-del"
    APPROVAL_HEADER = "approval-header"
    APPROVAL_META = "approval-meta"
    BLANK = "blank"
    BRAND = "brand"
    CODE = "code"
    CORE = "core"
    DETAIL = "detail"
    ERROR = "error"
    MUTED = "muted"
    NORMAL = "normal"
    SELECTION = "selection"
    SIDE = "side"
    STATUS = "status"
    TASK_DONE = "task-done"
    TASK_FAILED = "task-failed"
    TASK_RUNNING = "task-running"
    TOOL = "tool"
    USER = "user"
    USER_TURN = "user-turn"
    UNKNOWN = "?"

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


class Row(NamedTuple):
    style: DisplayRole | str
    content: str | tuple[Span, ...]


class PanelState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    DONE = "done"
    BLOCKED = "blocked"
    STOPPED = "stopped"
    UNKNOWN = "?"

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


class NodePhase(StrEnum):
    OPEN = "open"
    PENDING_INIT = "pending_init"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    ERRORED = "errored"
    SHUTDOWN = "shutdown"
    UNKNOWN = "?"

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN

    @property
    def label(self) -> str:
        return self.value.replace("_", " ").capitalize()

    @property
    def monitor(self) -> PanelState:
        return {
            self.PENDING_INIT: PanelState.QUEUED,
            self.RUNNING: PanelState.RUNNING,
            self.INTERRUPTED: PanelState.STOPPED,
            self.COMPLETED: PanelState.DONE,
            self.ERRORED: PanelState.BLOCKED,
            self.SHUTDOWN: PanelState.STOPPED,
        }.get(self, PanelState.UNKNOWN)
