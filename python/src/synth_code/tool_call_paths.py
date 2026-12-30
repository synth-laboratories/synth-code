"""The file or command each model tool call names, from the step that asked for it (`step.answered`).

The runtime's `tool.started` for a read carries `touched: []`, so the row had no file to show
(08B: four identical `Read file` rows). The call's own arguments name it: `{"path": "contract.md"}`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING

from .cells import sanitize_text
from .limits import LIMITS
from .redact import redact

if TYPE_CHECKING:
    from .client import Client

__all__ = ["GUIDE_SUBJECT", "GradeHistory", "ToolCallPaths", "command_subject", "grade_history"]

# `TOKEN=…`, `env PATH=…`: an environment assignment never reaches a Run command row (qib7).
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")

_PATH_KEYS = ("path", "file", "file_path", "target_file")

_GradeKey = tuple[str, tuple[str, ...]]
_PAGE_BUDGET = (LIMITS.diagnostic_events_max + LIMITS.client_event_page_rows - 1) // LIMITS.client_event_page_rows


@dataclass(frozen=True, slots=True)
class GradeHistory:
    """First measurements through the attach cursor. A gap leaves unseen baselines unknown."""

    first: Mapping[_GradeKey, tuple[str, float]]
    complete: bool


def grade_history(client: Client, sources: object, through: int) -> GradeHistory | None:
    """Read a bounded prefix on the subscription thread. Keep only the first score for each key."""
    if client.viewer is not None:
        return None
    if not isinstance(sources, (list, tuple)):
        return GradeHistory({}, False)
    source = next((s for s in sources if isinstance(s, Mapping) and s.get("source") == "native-experiment"), None)
    if source is None:
        return None
    after = source.get("registered_seq")
    first: dict[_GradeKey, tuple[str, float]] = {}
    if type(after) is not int or not 0 < after <= through:
        return GradeHistory(first, False)
    limit = min(through, after + LIMITS.diagnostic_events_max)
    try:
        for _ in range(_PAGE_BUDGET):
            if after == limit:
                break
            page = client.page(after)
            if not page:
                break
            for event in page:
                if event["run"] != client.run or event["seq"] != after + 1:
                    return GradeHistory(first, False)
                after = event["seq"]
                if event["kind"] == "source.fact":
                    _remember(first, event["payload"])
                if after == limit:
                    break
    except (OSError, ValueError):
        # Optional comparison history must never prevent the terminal from attaching.
        return GradeHistory(first, False)
    return GradeHistory(first, after == through)


def _remember(first: dict[_GradeKey, tuple[str, float]], fact: object) -> None:
    if not isinstance(fact, Mapping) or fact.get("kind") != "experiment.measurement.recorded":
        return
    if fact.get("source") != "native-experiment":
        return
    if (grade := _grade(fact.get("payload"))) is None:
        return
    key, candidate, value = grade
    if len(first) < LIMITS.tool_call_records_max:
        first.setdefault(key, (candidate, value))


class ToolCallPaths:
    def __init__(self, grades: GradeHistory | None = None) -> None:
        self._paths: dict[str, tuple[object, str]] = {}
        self._new_lines: dict[str, int] = {}
        # Every call each turn asked for, with or without a tool row (a `ui` or Glyph call has none).
        self._turn_calls: dict[str, set[str]] = {}
        # The first value recorded for each metric on each seed set: what later ones are read against.
        self._first_grades = dict(grades.first) if grades else {}
        self._can_add_grades = grades is None or grades.complete
        self.revision = 0

    @property
    def turn_calls(self) -> dict[str, int]:
        """`turn -> number of tool calls it made`: the count a turn's tool summary shows."""
        return {turn: len(calls) for turn, calls in self._turn_calls.items()}

    def note(self, event: Mapping) -> None:
        """Remember `call_id -> path` for every function call a `step.answered` reports.

        A client that attaches later replays `tool.started` but never `step.answered`: each start
        counts its call too, so both clients show one count (q6149c7 02B read 1 of 6 on reopen).
        """
        payload = event.get("payload")
        if event.get("kind") == "tool.started":
            if isinstance(payload, Mapping):
                self._count(event.get("turn"), payload.get("tool_id"))
            return
        if event.get("kind") == "source.fact":
            if self._can_add_grades:
                _remember(self._first_grades, payload)
            return
        if event.get("kind") != "step.answered":
            return
        calls = payload.get("function_calls") if isinstance(payload, Mapping) else None
        for call in calls if isinstance(calls, list) else ():
            if not isinstance(call, Mapping) or not isinstance(call_id := call.get("call_id"), str):
                continue
            self._count(event.get("turn"), call_id)
            if call.get("name") == "create_file" and isinstance(
                    content := (_decoded(call.get("arguments")) or {}).get("content"), str):
                self._new_lines[call_id] = len(content.splitlines())
                if len(self._new_lines) > LIMITS.tool_call_records_max:
                    self._new_lines.pop(next(iter(self._new_lines)))
            if call.get("name") == "grade_record":
                path = self._grade_subject(_decoded(call.get("arguments")))
            else:
                path = _call_subject(call.get("name"), call.get("arguments"))
            if path is not None:
                self._paths[call_id] = event.get("turn"), path
                if len(self._paths) > LIMITS.tool_call_records_max:
                    self._paths.pop(next(iter(self._paths)))

    def _count(self, turn: object, call_id: object) -> None:
        if not isinstance(turn, str) or not isinstance(call_id, str):
            return
        calls = self._turn_calls.setdefault(turn, set())
        if len(self._turn_calls) > LIMITS.tool_call_records_max:
            self._turn_calls.pop(next(iter(self._turn_calls)))
        if call_id not in calls:
            calls.add(call_id)
            self.revision += 1

    def _grade_subject(self, arguments: Mapping | None) -> str | None:
        """`mean_reward 5.5 · +2 from baseline · double-even`: a narrow row keeps the value."""
        if (grade := _grade(arguments)) is None:
            return None
        key, candidate, value = grade
        parts = [f"{key[0]} {value:.4g}"]
        first = self._first_grades.get(key)
        if first is not None and first[0] != candidate:
            parts.append(f"{value - first[1]:+.4g} from {first[0]}")
        return " · ".join((*parts, candidate))

    def path(self, call_id: str, *, turn: str | None = None) -> str | None:
        entry = self._paths.get(call_id)
        if entry is None or (turn is not None and entry[0] != turn):
            return None
        return entry[1]

    def new_lines(self, call_id: str) -> int | None:
        """The lines of a file that the call creates. A call that replaces a file does not hold the old one."""
        return self._new_lines.get(call_id)


# A guide read's row target is the guide's own name (`research-core`); its subject names what it is.
GUIDE_SUBJECT = "guide"
_VIEW_TOOLS = frozenset({"ui", "ui_manage"})


def _call_subject(name: object, arguments: object) -> str | None:
    """What a call names: a view call its action (`observe`), a guide read `guide`, else its file or command."""
    if name == "command_run":
        return command_argument_subject(arguments)
    if name == "read_guide":
        return GUIDE_SUBJECT
    if name in _VIEW_TOOLS:
        return _view_action(arguments)
    if name == "temper_automation":
        # `validate preview`: which automation step the call asked for (qya39 09B).
        action = (_decoded(arguments) or {}).get("action")
        return action.replace("_", " ") if isinstance(action, str) and action.isidentifier() else None
    return _argument_subject(arguments)


def _grade(record: object) -> tuple[tuple[str, tuple[str, ...]], str, float] | None:
    """The metric and seed set, the candidate and its value; None when any of them is missing."""
    if not isinstance(record, Mapping):
        return None
    metric, candidate, value, seeds = (record.get(key) for key in ("metric", "candidate", "value", "seeds"))
    if not isinstance(metric, str) or not isinstance(candidate, str) or not isinstance(seeds, list):
        return None
    if type(value) not in (int, float) or not isfinite(value):
        return None
    shown_metric, shown_candidate = command_subject(metric), command_subject(candidate)
    if shown_metric is None or shown_candidate is None:
        return None
    return (shown_metric, tuple(map(str, seeds))), shown_candidate, float(value)


def _view_action(arguments: object) -> str | None:
    """`observe` from `{"request": {"action": "observe"}}` (`ui`) or `{"action": "observe"}` (`ui_manage`)."""
    decoded = _decoded(arguments)
    if decoded is None:
        return None
    request = decoded.get("request", decoded)
    action = request.get("action") if isinstance(request, Mapping) else None
    return action if isinstance(action, str) and action.isidentifier() else None


def _decoded(arguments: object) -> Mapping | None:
    if not isinstance(arguments, str):
        return None
    try:
        decoded = json.loads(arguments)
    except (ValueError, RecursionError):
        return None
    return decoded if isinstance(decoded, Mapping) else None


def _argument_subject(arguments: object) -> str | None:
    """The file a call names, else the command it runs (`ls -la`), else None."""
    decoded = _decoded(arguments)
    if decoded is None:
        return None
    for key in _PATH_KEYS:
        if isinstance(value := decoded.get(key), str) and value.strip():
            return value.strip()
    return command_argument_subject(decoded)


def command_argument_subject(arguments: object) -> str | None:
    """The same short, redacted command for a live event and for a retained call."""
    decoded = arguments if isinstance(arguments, Mapping) else _decoded(arguments)
    if decoded is None:
        return None
    argv, command = decoded.get("argv"), decoded.get("command")
    if isinstance(argv, list) and argv and all(isinstance(word, str) for word in argv):
        return command_subject(" ".join(argv))
    if isinstance(command, str) and command.strip():
        return command_subject(command)
    return None


def command_subject(command: str) -> str | None:
    """`ls -la` for a Run command row: no `NAME=value` word, secrets redacted (`redact.redact`, the
    command previews' rule), cut at a word boundary to `tool_command_subject_chars_max`."""
    words = [word for word in redact(sanitize_text(command))[0].split() if not _ASSIGNMENT.match(word)]
    cap = LIMITS.tool_command_subject_chars_max
    shown: list[str] = []
    for word in words:
        if len(" ".join((*shown, word))) > cap:
            return (" ".join(shown) + " …") if shown else word[: cap - 1] + "…"
        shown.append(word)
    return " ".join(shown) or None
