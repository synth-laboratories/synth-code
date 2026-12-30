"""The work of a turn on the desktop wire: its steps in groups, one line for each group, and one line for what runs now.

A group is the steps between two messages. Its first row carries `work`: the line that stands for the closed group.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..renderer_events import ToolOutcome
from ..tool_phrases import StepKind
from ..turn_speed import TurnSpeeds
from .desktop_tools import CallState, CommandFinding, ToolCall

__all__ = ("WORKING", "group_steps", "live_rows", "response_wait", "show_slot_waits", "time_words", "work_words")

Item = MutableMapping[str, Any]
WORKING = "Working"
_REPEATED = frozenset({StepKind.READ, StepKind.LIST, StepKind.SEARCH})
_SHOWN_MS = 50


def time_words(milliseconds: int | None) -> str:
    """`2.4 s`, `41 s`, `1 min 4 s`; nothing for a time that nobody can feel."""
    if milliseconds is None or milliseconds < _SHOWN_MS:
        return ""
    if milliseconds < 9950:
        return f"{milliseconds / 1000:.1f} s"
    seconds = round(milliseconds / 1000)
    if seconds < 60:
        return f"{seconds} s"
    return f"{seconds // 60} min {seconds % 60} s" if seconds < 3600 else f"{seconds // 3600} h {seconds // 60 % 60} min"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def work_words(calls: Sequence[ToolCall], *, running: bool) -> str:
    """`Read 9 files, ran 2 commands`. One call says what it is itself."""
    if len(calls) == 1:
        return calls[0].phrase.running if running else calls[0].phrase.done
    phrases = [call.phrase for call in calls]
    counts = {kind: [phrase for phrase in phrases if phrase.kind is kind] for kind in StepKind}
    files = {kind: len({phrase.subject or index for index, phrase in enumerate(counts[kind])}) for kind in StepKind}
    parts = [
        (StepKind.READ, "reading" if running else "read", _plural(files[StepKind.READ], "file")),
        (StepKind.LIST, "listing" if running else "listed", "files"),
        (StepKind.SEARCH, "searching" if running else "searched", ""),
        (StepKind.EDIT, "editing" if running else "edited", _plural(files[StepKind.EDIT], "file")),
        (StepKind.COMMAND, "running" if running else "ran", _plural(len(counts[StepKind.COMMAND]), "command")),
        (StepKind.WEB, "using" if running else "used", "the web"),
        (StepKind.DELEGATE, "delegating" if running else "delegated", _plural(len(counts[StepKind.DELEGATE]), "time")),
        (StepKind.OTHER, "using" if running else "used", _plural(len(counts[StepKind.OTHER]), "tool")),
    ]
    words = ", ".join(f"{verb} {what}".rstrip() for kind, verb, what in parts if counts[kind])
    return words[:1].upper() + words[1:]


@dataclass(frozen=True, slots=True)
class _Step:
    item: Item
    # None for a line that is no call, such as the owner's answer.
    call: ToolCall | None


def group_steps(items: Sequence[Item], calls: Mapping[int, ToolCall], notes: Collection[int],
                speeds: TurnSpeeds, active: Collection[str]) -> list[Item]:
    """ITEMS with their steps in groups. CALLS holds the call of a row and NOTES the rows that may stand among steps,
    both by the sequence of the row. The live row of a turn in ACTIVE has its
    clock, so its groups have no time. The last group and the last reply of the turn have the speed of the model."""
    dropped: set[int] = set()
    last_groups: dict[object, Item] = {}
    for run in _runs(items, calls, notes):
        shown = _merged(run)
        kept = {id(step.item) for step, _ in shown}
        dropped |= {id(step.item) for step in run if id(step.item) not in kept}
        first = shown[0][0].item
        for step, times in shown:
            step.item["step"] = _step(step, times, first["seq"])
            call = step.call
            if (times == 1 and call and call.start.target == "command_run" and not call.superseded
                    and call.finish and call.finish.outcome is ToolOutcome.COMPLETED and step.item.get("recipient") == "core"):
                step.item["command_preview"] = True
        first["work"] = _work([step.call for step in run if step.call is not None]) | (
            {} if any(step.call for step in run) else {"words": first["text"]})
        last_groups[first.get("turn")] = first
    for turn, first in last_groups.items():
        if speed := speeds.of(turn):
            first["work"]["speed"] = [row.to_wire() for row in speed]
        if turn in active:
            first["work"]["time"] = ""
    _name_speeds(items, speeds, active)
    return [item for item in items if id(item) not in dropped]


def _name_speeds(items: Sequence[Item], speeds: TurnSpeeds, active: Collection[str]) -> None:
    """The last reply of each turn that ended says how fast the turn's model wrote."""
    ended: set[object] = set(active)
    for item in reversed(items):
        if item["role"] == "agent" and (turn := item.get("turn")) is not None and turn not in ended:
            ended.add(turn)
            if speed := speeds.of(turn):
                item["speed"] = [row.to_wire() for row in speed]


def _runs(items: Sequence[Item], calls: Mapping[int, ToolCall], notes: Collection[int]) -> Iterator[list[_Step]]:
    """The steps between two messages of one agent and one turn, where at least one can be opened."""
    by_recipient: dict[object, list[Item]] = {}
    for item in items:
        by_recipient.setdefault(item.get("recipient"), []).append(item)
    for rows in by_recipient.values():
        run: list[_Step] = []
        for item in (*rows, None):
            seq = item.get("seq") if item is not None else None
            joins = item is not None and item["role"] == "activity" and (seq in calls or seq in notes)
            if run and (not joins or run[0].item.get("turn") != item.get("turn")):
                if any(step.call or "call" in step.item for step in run):
                    yield run
                run = []
            if joins:
                run.append(_Step(item, calls.get(seq)))


def _merged(run: Sequence[_Step]) -> list[tuple[_Step, int]]:
    """The same read, list or search again, right after itself, is one line with a count."""
    shown: list[tuple[_Step, int]] = []
    for step in run:
        if shown and _repeats(shown[-1][0].call, step.call):
            shown[-1] = (shown[-1][0], shown[-1][1] + 1)
        else:
            shown.append((step, 1))
    return shown


def _repeats(before: ToolCall | None, call: ToolCall | None) -> bool:
    if before is None or call is None or not before.state is call.state is CallState.ENDED:
        return False
    return call.phrase.kind in _REPEATED and (before.phrase, before.result) == (call.phrase, call.result)


def _step(step: _Step, times: int, group: int) -> dict[str, Any]:
    if step.call is None:
        return {"group": group, "kind": StepKind.OTHER.value, "words": step.item["text"]}
    phrase = step.call.phrase
    words = phrase.running if step.call.state is CallState.RUNNING else phrase.done
    optional = {"result": step.call.result, "time": time_words(step.call.took_ms), "times": times if times > 1 else 0,
                "privacy_blocked": step.call.finding is CommandFinding.PRIVATE}
    return {"group": group, "kind": phrase.kind.value, "words": words} | {
        name: value for name, value in optional.items() if value}


def _work(calls: Sequence[ToolCall]) -> dict[str, Any]:
    began = [call.began for call in calls if call.began is not None]
    ended = [call.ended for call in calls if call.ended is not None]
    problems = _problems(calls)
    result: dict[str, Any] = {"words": work_words(calls, running=False),
                              "time": time_words(_span(began, ended)), "problems": problems}
    if any(call.finding is CommandFinding.PRIVATE for call in calls) and all(
        call.finding is CommandFinding.PRIVATE or call.state is not CallState.FAILED for call in calls
    ):
        result["privacy_blocked"] = True
    return result


def _problems(calls: Sequence[ToolCall]) -> str:
    """`1 failed`, `2 denied`: what a closed group still says."""
    blocked = sum(call.finding is CommandFinding.PRIVATE for call in calls)
    failed = sum(call.state is CallState.FAILED for call in calls) - blocked
    others: dict[str, int] = {}
    for call in calls:
        if call.state is CallState.ENDED and call.finish is not None and call.finish.outcome.value == "declined":
            others[call.result.lower()] = others.get(call.result.lower(), 0) + 1
    problems = [f"{failed} failed"] if failed else []
    if blocked:
        problems.append(f"{blocked} limited by notebook privacy")
    return " · ".join(problems + [f"{count} {word}" for word, count in others.items()])


def _span(began: Sequence[datetime], ended: Sequence[datetime]) -> int | None:
    return round((max(ended) - min(began)).total_seconds() * 1000) if began and ended else None


def show_slot_waits(waits: Mapping[str, str], *, live: Iterable[Item] = (), agents: Iterable[Item] = ()) -> None:
    """Keep tool, approval and stopping states ahead of a transient provider wait."""
    if not waits:
        return
    for row in live:
        if row.get("text") == WORKING and not row.get("waiting") and (label := waits.get(row.get("turn", ""))):
            row["text"] = label
    for agent in agents:
        if agent.get("group") != "side" or agent.get("status") not in ("Running", "Dispatching"):
            continue
        turn = (agent.get("lifecycle") or {}).get("turn", "")
        if label := waits.get(turn):
            agent["activity"] = label


def response_wait(speeds: TurnSpeeds, turn: str | None, live: Iterable[Item]) -> dict[str, object] | None:
    """Use the unanswered Core request only while its row would otherwise say Working."""
    if not turn or (since := speeds.requested_at(turn)) is None:
        return None
    for row in live:
        if (row.get("turn") == turn and row.get("recipient") == "core"
                and row.get("text") == WORKING and not row.get("waiting")):
            return {"turn": turn, "phase": "requested", "events": 0, "updated_at": since}
    return None


def live_rows(active: Mapping[str, str], starting: Collection[str], recipients: Collection[str],
              calls: Iterable[tuple[str | None, ToolCall]], began: Mapping[str, int], cursor: int) -> list[Item]:
    """The last row of each thread that works: the one sign that it does, from the message to the end of the turn.

    STARTING are the agents whose message has no turn yet. BEGAN is the sequence that opened each turn; a turn older
    than the frame has the sequence of the frame. A row is `waiting` while the owner is asked: nothing moves then."""
    opened: dict[object, list[ToolCall]] = {}
    for turn, call in calls:
        if call.state is CallState.RUNNING:
            opened.setdefault(turn, []).append(call)
    rows = [_live(turn, recipient, began.get(turn, cursor), opened.get(turn, ()))
            for turn, recipient in active.items() if recipient in recipients]
    idle = sorted(role for role in starting if role in recipients and role not in active.values())
    return rows + [_live(None, role, cursor, ()) for role in idle]


def _live(turn: str | None, recipient: str, seq: int, calls: Sequence[ToolCall]) -> Item:
    asked = [call for call in calls if call.waiting]
    if asked:
        text = "Waiting · " + work_words(asked, running=False)
    else:
        text = work_words(calls, running=True) if calls else WORKING
    row: Item = {"seq": seq, "turn": turn, "recipient": recipient, "role": "activity", "live": True, "text": text}
    return row | {"waiting": True} if asked else row
