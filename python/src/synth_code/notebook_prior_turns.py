"""The earlier turns of a thread that a new turn may quote.

An answer that was given a restricted Index citation can repeat it. So it is quoted only while the account
that is signed in may read that citation. This decides what a model is sent. The stored thread is not changed.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from functools import cached_property
from pathlib import Path
from typing import Any

from . import notebook_steering as steering
from . import notebook_threads as threads
from .limits import LIMITS
from .notebook_index_custody import PinReader
from .notebook_index_pins import PinView, Withheld, view_pins
from .notebook_limited import Limited, Part, last
from .notebook_project import NotebookProject
from .notebook_selection import lookup_grant
from .notebook_workspace import CodeFolder

__all__ = ("prior_turns", "quote_refusal")

Turn = dict[str, Any]

_GONE = "the citation is no longer in this notebook"


def prior_turns(
    project: NotebookProject | CodeFolder, owner: Path, frame: Mapping[str, Any], account: PinReader
) -> tuple[list[Turn], Limited | None]:
    """The last completed turns, and what the limit left out. A withheld answer is replaced by the reason, ``why``."""
    turns = frame["turns"]
    completed = [turn for turn in turns if turn["state"] == "completed"]
    kept, left = last(completed, LIMITS.notebook_previous_turns, Part.EARLIER_TURNS)
    previous = [steering.whole(turns, turn) for turn in kept]
    if len(previous) < LIMITS.notebook_previous_turns and (before := _forked_from(project, owner, frame)):
        previous.insert(0, steering.whole(before["turns"], before["turns"][-1]))
    why = _Answers(project, owner, account).withheld(frame)
    # A lookup keeps its own narrower authority, so no later turn quotes it.
    return [_quoted(turn, why.get(turn["id"])) for turn in previous if not lookup_grant(turn.get("selection"))], left


def quote_refusal(
    project: NotebookProject | CodeFolder, owner: Path, selection: Mapping[str, Any] | None, account: PinReader
) -> str | None:
    """Why the answer that this selection quotes may not be sent now, or None."""
    if selection is None or selection["kind"] != "thread":
        return None
    return _Answers(project, owner, account).quoted(selection)


def _forked_from(
    project: NotebookProject | CodeFolder, owner: Path, frame: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The parent thread up to the completed turn this thread was forked from, or None for a fork from a note."""
    forked = frame["thread"].get("parent_turn_id")
    if not forked:
        return None
    return _up_to(project, owner, frame["thread"]["parent_id"], forked)


def _up_to(project: NotebookProject | CodeFolder, owner: Path, thread_id: str, turn_id: str) -> dict[str, Any]:
    """A thread without what was said in it after this turn."""
    frame = threads.handle(project, owner, "get", {"thread_id": thread_id})
    end = [turn["id"] for turn in frame["turns"]].index(turn_id)
    return {**frame, "turns": frame["turns"][: end + 1]}


def _quoted(turn: Turn, why: str | None) -> Turn:
    return {**turn, "why": why} | ({} if why is None else {"answer": f"Answer not included: {why}."})


class _Answers:
    """Which answers had a withheld citation, themselves or through an answer they were given, and why.

    A quote can name any thread, so the answer it quotes is judged in its own thread. It is always older than
    the turn that quotes it, so this ends.
    """

    def __init__(self, project: NotebookProject | CodeFolder, owner: Path, account: PinReader) -> None:
        self._project, self._owner, self._account = project, owner, account
        self._quoted: dict[str, str | None] = {}

    @cached_property
    def _views(self) -> dict[str, PinView]:
        """Asked for only when an answer had a citation: it can start the account check."""
        return {view.pin_id: view for view in view_pins(self._project, self._account)}

    def withheld(self, frame: Mapping[str, Any]) -> dict[str, str]:
        """The withheld answers of this thread and of the threads it was forked from."""
        lineage = [frame["turns"]]
        while before := _forked_from(self._project, self._owner, frame):
            lineage.insert(0, before["turns"])
            frame = before
        given = [turn for turns in lineage for turn in turns]
        here, why = {turn["id"] for turn in given}, dict[str, str]()
        for turn in given:
            if (reason := next(self._reasons(turn, here, why), None)) is not None:
                why[turn["id"]] = reason
        return why

    def quoted(self, selection: Mapping[str, Any]) -> str | None:
        """Why the answer that this selection quotes is withheld, or None."""
        turn_id = selection["filters"]["turn_id"]
        if turn_id not in self._quoted:
            frame = _up_to(self._project, self._owner, selection["target_id"], turn_id)
            self._quoted[turn_id] = self.withheld(frame).get(turn_id)
        return self._quoted[turn_id]

    def _reasons(self, turn: Turn, here: Collection[str], earlier: Mapping[str, str]) -> Iterator[str]:
        for pin_id in _provenance(turn, "index_citation"):
            view = self._views.get(pin_id)
            if view is None:
                yield _GONE
            elif view.why is not None and not view.readable and (view.restricted or view.withheld is Withheld.REVOKED):
                yield view.why
        yield from (earlier[turn_id] for turn_id in _provenance(turn, "prior_turns") if turn_id in earlier)
        if (selection := turn.get("selection")) and selection["kind"] == "thread":
            known = selection["filters"]["turn_id"] in here
            if why := earlier.get(selection["filters"]["turn_id"]) if known else self.quoted(selection):
                yield why
        # A turn without a context list says only that it had recent answers, not which.
        if turn["preferences"].get("include_history") and "context_selection" not in turn["preferences"]:
            yield from earlier.values()


def _provenance(turn: Turn, kind: str) -> Sequence[str]:
    """The targets of this kind that the turn's receipt lists."""
    return [
        item["target_id"] for receipt in turn["citations"] or () if isinstance(receipt, dict)
        for item in receipt.get("context_provenance") or () if item["kind"] == kind
    ]
