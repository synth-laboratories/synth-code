"""Refused calls that are no failure: a conflict that the agent put right itself, and a call there was no need for.

The agent read an old revision or took a used name, was told so, and called again. The work is done: the first call
is part of it (`Retried Arrange views`) and its refusal stays in the call's details. A refusal nobody put right, and
one of any other kind, stays a failure.

A call that had nothing to act on (`Not needed Answer message`) changed nothing and left nothing undone.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Final

from .labels import refusal_code
from .transcript_frames import ToolOutcome

__all__ = ["NAME_CONFLICTS", "NOT_NEEDED", "RETRIED", "REVISION_CONFLICTS", "ToolRetries", "not_needed"]

RETRIED: Final = "retried"
NOT_NEEDED: Final = "not_needed"
# Core filed a disposition where no recommendation is open, for example for an answer that the person asked for.
_NOTHING_TO_DO: Final = frozenset({"handoff_not_open"})
# What the call was based on had changed: the same call, on the same subject, on the new revision.
REVISION_CONFLICTS: Final = frozenset({
    "ui_revision_conflict", "view_revision_conflict", "target_revision_conflict", "document_revision_conflict",
    "campaign_revision_conflict", "profile_revision_conflict", "stale_profile_revision",
    "edit_source_revision_conflict",
})
# The name was taken: the same call under another name, so its subject differs.
NAME_CONFLICTS: Final = frozenset({
    "node_identity_conflict", "identity_conflict", "operation_identity_conflict", "activity_group_conflict",
    "automation_id_in_use",
    # A forward of something that was never delivered: the agent then sends its own words, to the same agent or another.
    "message_not_delivered",
})


def not_needed(preview: Iterable[object]) -> bool:
    """Whether the refusal in PREVIEW says that there was nothing for the call to do."""
    return any(refusal_code(line) in _NOTHING_TO_DO for line in preview)


class ToolRetries:
    def __init__(self) -> None:
        # (turn, tool) -> the refused calls still open: their id, subject and whether a name was taken.
        self._open: dict[tuple[str, str], list[tuple[str, object, bool]]] = {}

    def finished(self, turn: str, call: str, tool: Mapping[str, object]) -> tuple[str, ...]:
        """Take in the end of CALL; the refused calls of TURN it puts right."""
        code = next(filter(None, map(refusal_code, tool["preview"])), None)
        key = turn, str(tool["target"])
        if code in REVISION_CONFLICTS or code in NAME_CONFLICTS:
            self._open.setdefault(key, []).append((call, tool.get("subject"), code in NAME_CONFLICTS))
            return ()
        if code is not None or tool["state"] != ToolOutcome.COMPLETED or tool["exit_code"] not in (None, 0):
            return ()
        still_open, right = [], []
        for refused in self._open.pop(key, ()):
            (right if refused[2] or refused[1] == tool.get("subject") else still_open).append(refused)
        if still_open:
            self._open[key] = still_open
        return tuple(refused[0] for refused in right)
