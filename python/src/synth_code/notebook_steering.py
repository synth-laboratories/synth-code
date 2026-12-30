"""A message to an answer that is still running: taken by the run, put in its next request, settled at its end.

The run opens its thread for messages and closes it. The thread's ``supports_steer`` is that open state, so a page
offers a message only while something will take it.
"""

from __future__ import annotations

import json
import queue
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path

from . import notebook_threads as threads
from .limits import LIMITS
from .notebook_local_runtime import STEER_CHARS_MAX
from .notebook_project import NotebookProject

__all__ = ("JOINED", "RunningMessages", "Unsent", "running_messages", "takes_messages", "whole")

# The message is in the running answer. It has no answer of its own, so it is not a completed turn.
JOINED = "joined"


class Unsent(StrEnum):
    """Why a message did not reach the running answer. Its text stays on the turn."""

    FINISHED = "steer_target_finished"
    LIMIT = "steer_limit"
    LONG = "steer_too_long"
    STALE = "stale_selection"


def takes_messages(plan: Mapping[str, object]) -> bool:
    """Only a model whose request can be renewed in the middle of an answer. A turn with tools has no such model."""
    if plan.get("provider") == "codex":
        return bool(plan.get("expected_codex_binding")) and not plan["tool_scope"] and plan["intent"] == "answer"
    machine = plan["model"]
    return isinstance(machine, Mapping) and machine.get("supports_live_steering") is True and not plan["tool_scope"]


def _content(instruction: str, selection: Mapping[str, object] | None) -> str:
    if selection is None:
        return instruction
    return f"{instruction}\n\nQuoted {selection['kind']} material:\n{selection['excerpt']}"


class RunningMessages:
    """What one run takes from its thread. Read as a queue by the model stream."""

    def __init__(self, project: NotebookProject, owner: Path, turn_id: str) -> None:
        self._project, self._owner, self._turn_id = project, owner, turn_id
        self._taken = 0

    def get_nowait(self) -> str:
        with threads._database(self._owner, self._project) as db:
            row = db.execute(
                "SELECT id,instruction,selection,revision FROM turn WHERE active_turn_id=? AND mode='steer' "
                "AND state='queued' ORDER BY rowid LIMIT 1", (self._turn_id,),
            ).fetchone()
            if row is None:
                raise queue.Empty
            text = _content(row["instruction"], json.loads(row["selection"]) if row["selection"] else None)
            cause = self._refusal(row, text)
            if cause is None:
                db.execute("UPDATE turn SET state='claimed' WHERE id=?", (row["id"],))
            else:
                db.execute("UPDATE turn SET state='failed',error=? WHERE id=?", (str(cause), row["id"]))
        if cause is not None:
            raise queue.Empty
        self._taken += 1
        return text

    def joined(self, _event: Mapping[str, object]) -> None:
        """The model stream has ended its request and starts the next one with the oldest taken message."""
        with threads._database(self._owner, self._project) as db:
            db.execute(
                "UPDATE turn SET state=? WHERE id=(SELECT id FROM turn WHERE active_turn_id=? AND mode='steer' "
                "AND state='claimed' ORDER BY rowid LIMIT 1)", (JOINED, self._turn_id),
            )

    def _refusal(self, row: Mapping[str, object], text: str) -> Unsent | None:
        """The stream ends its answer over a message past its limits, so such a message is not handed on."""
        if self._taken == LIMITS.notebook_local_runtime_max_steers:
            return Unsent.LIMIT
        if len(text) > STEER_CHARS_MAX:
            return Unsent.LONG
        if row["selection"] is not None and row["revision"] != self._project.read().revision:
            return Unsent.STALE
        return None

    def _open(self, codex_model: str | None) -> None:
        self._set(True, codex_model)

    def _close(self) -> None:
        self._set(False)
        with threads._database(self._owner, self._project) as db:
            db.execute(
                "UPDATE turn SET state='failed',error=? WHERE active_turn_id=? AND mode='steer' "
                "AND state IN ('queued','claimed')", (str(Unsent.FINISHED), self._turn_id),
            )

    def _set(self, takes: bool, codex_model: str | None = None) -> None:
        with threads._database(self._owner, self._project) as db:
            if codex_model is not None:
                db.execute("INSERT INTO codex_steer_target VALUES (?,?)", (self._turn_id, codex_model))
            elif not takes:
                db.execute("DELETE FROM codex_steer_target WHERE turn_id=?", (self._turn_id,))
            db.execute(
                "UPDATE thread SET supports_steer=? WHERE id=(SELECT thread_id FROM turn WHERE id=?)",
                (takes, self._turn_id),
            )


def codex_route(plan: Mapping[str, object]) -> str:
    return json.dumps([plan["model_id"], plan["effort"], plan["service_tier"]])


@contextmanager
def running_messages(
    project: NotebookProject, owner: Path, plan: Mapping[str, object], turn_id: str
) -> Iterator[RunningMessages | None]:
    """The messages of one running turn, or None for a model that cannot take one."""
    if not takes_messages(plan):
        yield None
        return
    messages = RunningMessages(project, owner, turn_id)
    messages._open(codex_route(plan) if plan.get("provider") == "codex" else None)
    try:
        yield messages
    finally:
        messages._close()


def whole(turns: list[dict], turn: dict) -> dict:
    """A finished turn with everything it was asked: its own request and the messages that joined it."""
    later = [item["instruction"] for item in turns if item["active_turn_id"] == turn["id"] and item["state"] == JOINED]
    return {**turn, "instruction": "\n\n".join([turn["instruction"], *later])}
