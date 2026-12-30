"""`/auto-approve report`: what ran without the person in the last window, why, and what waits (SUB-1539).

The runtime works it out from the journal, for every session of the project (``src/auto_approve/report.rs``).
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from .agent_box import count
from .agent_labels import AGENT_NAMES
from .approval_marks import visible
from .auto_approve_advice import WAITS_BECAUSE, Decision, Hold, Result
from .command_card import shown_command
from .effect_words import ACTION_WORDS, effect_action
from .standing_approvals import Holder, read_asker
from .wire import WireError, WireFault, boolean, choice, integer, obj, opt_obj, text

__all__ = ("Entry", "Report", "Review", "read_report", "report", "words")

_NOT_DONE: Mapping[str, str] = {"refused": "Failed", "in_doubt": "Not confirmed"}


def _local(stamp: str, at: str) -> datetime:
    try:
        return datetime.fromisoformat(stamp).astimezone()
    except ValueError as error:
        raise WireError(WireFault.OUT_OF_RANGE, at) from error


def _what(row: Mapping[str, object], at: str) -> str:
    """`Create notes.md`, `Run make test`."""
    command = opt_obj(row, "command", at)
    if command is not None:
        argv = command.get("argv")
        shell = command.get("command")
        if isinstance(argv, list) and all(isinstance(part, str) for part in argv):
            return f"Run {shown_command(shlex.join(argv))}"
        if isinstance(shell, str):
            return f"Run $ {shown_command(shell)}"
        raise WireError(WireFault.WRONG_TYPE, f"{at}.command")
    path = text(row, "path", f"{at}.path")
    action = effect_action(text(row, "action", f"{at}.action"), path)
    if action is None:
        return visible(path)
    words = ACTION_WORDS[action]
    return words.request if words.thing else f"{words.verb} {visible(path)}"


@dataclass(frozen=True, slots=True)
class Entry:
    effect: str
    at: datetime
    by: str
    what: str
    phase: str

    @property
    def line(self) -> str:
        return f"{self.at:%H:%M} · {self.by} · {self.what}"


@dataclass(frozen=True, slots=True)
class Review:
    entry: Entry
    decision: Decision
    # Why it waits, or the reviewer's reason for a yes.
    why: str
    stops: bool


@dataclass(frozen=True, slots=True)
class Report:
    since: datetime | None
    until: datetime | None
    open: bool
    reviewed: tuple[Review, ...]
    standing: tuple[Entry, ...]
    waiting: tuple[Entry, ...]
    # How many of the person's approvals decide later actions now.
    approvals: int


def _entry(row: Mapping[str, object], at: str) -> Entry:
    asker = read_asker({"asker": obj(row, "asked_by", f"{at}.asked_by")}, f"{at}.asked_by")
    by = AGENT_NAMES.get(asker.agent, asker.agent) if isinstance(asker, Holder) else "Unknown agent"
    return Entry(text(row, "effect", f"{at}.effect"), _local(text(row, "at", f"{at}.at"), f"{at}.at"), visible(by), _what(row, at),
                 text(row, "phase", f"{at}.phase"))


def _review(row: Mapping[str, object], at: str) -> Review:
    decided = obj(row, "decided", f"{at}.decided")
    decision = Decision(choice(decided, "decision", f"{at}.decided", Decision))
    failed = choice(row, "result", f"{at}.result", Result) == Result.FAILED
    why = visible(text(row, "cause" if failed else "rationale", at))
    if decision is Decision.WAITS:
        why = f"{WAITS_BECAUSE[Hold(choice(decided, 'why', f'{at}.decided', Hold))]} · {why}"
    return Review(_entry(row, at), decision, why, boolean(row, "stops", f"{at}.stops"))


def _rows(reply: Mapping[str, object], name: str) -> list[tuple[Mapping[str, object], str]]:
    rows = reply.get(name)
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        raise WireError(WireFault.WRONG_TYPE, name)
    return [(row, f"{name}.{index}") for index, row in enumerate(rows)]


def read_report(reply: Mapping[str, object]) -> Report:
    """Decode the runtime's answer. Raises WireError."""
    window = opt_obj(reply, "window", "window")
    since, until = (None, None) if window is None else (
        _local(text(window, name, f"window.{name}"), f"window.{name}") for name in ("since", "until"))
    return Report(since, until, boolean(reply, "open", "open"),
                  tuple(_review(row, at) for row, at in _rows(reply, "reviewed")),
                  tuple(_entry(row, at) for row, at in _rows(reply, "standing")),
                  tuple(_entry(row, at) for row, at in _rows(reply, "waiting")),
                  integer(reply, "approvals", "approvals", low=0))


def _part(title: str, lines: list[str]) -> list[str]:
    return ["", f"{title} · {len(lines)}", *(f"  {line}" for line in lines)] if lines else []


def words(found: Report) -> str:
    if found.since is None:
        head = "Auto-approve report · Nothing ran without you"
    else:
        head = f"Auto-approve report · {found.since:%a %d %b %H:%M} to {found.until:%a %d %b %H:%M}{' · on now' if found.open else ''}"
    ran = [review for review in found.reviewed if review.decision is Decision.RUNS]
    reasons = {review.entry.effect: review.why for review in found.reviewed if review.decision is Decision.WAITS}
    # Cut off between the yes and the start: only the person starts it.
    stuck = [entry for entry in found.waiting if entry.phase == "approved"]
    waits = [entry for entry in found.waiting if entry.phase != "approved"]
    ran = [review for review in ran if review.entry.phase != "approved"]
    lines = [head, f"{count(len(ran), 'action')} ran on the reviewer's yes · {len(waits)} wait for you"]
    lines += _part("Ran", [" · ".join(filter(None, (review.entry.line, _NOT_DONE.get(review.entry.phase), review.why))) for review in ran])
    lines += _part("Ran on approvals you gave", [entry.line for entry in found.standing])
    lines += _part("Approved, not run", [entry.line for entry in stuck])
    lines += _part("Waits for you", [" · ".join(filter(None, (entry.line, reasons.get(entry.effect)))) for entry in waits])
    lines += _part("The reviewer stopped for a turn", [f"{review.entry.at:%H:%M} · {review.entry.by} · {review.why}" for review in found.reviewed if review.stops])
    return "\n".join(lines)


def report(send: Callable[..., Mapping[str, object]]) -> Report:
    return read_report(send("auto_approve.report"))
