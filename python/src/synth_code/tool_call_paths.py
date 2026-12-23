"""The file or command each model tool call names, from the step that asked for it (`step.answered`).

The runtime's `tool.started` for a read carries `touched: []`, so the row had no file to show
(08B: four identical `Read file` rows). The call's own arguments name it: `{"path": "contract.md"}`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from math import isfinite

from .cells import sanitize_text
from .limits import LIMITS
from .redact import redact

__all__ = ["GUIDE_SUBJECT", "ToolCallPaths", "command_subject"]

# `TOKEN=…`, `env PATH=…`: an environment assignment never reaches a Run command row (qib7).
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")

_PATH_KEYS = ("path", "file", "file_path", "target_file")


class ToolCallPaths:
    def __init__(self) -> None:
        self._paths: dict[str, str] = {}
        # Every call each turn asked for, with or without a tool row (a `ui` or Glyph call has none).
        self._turn_calls: dict[str, set[str]] = {}
        # The first value recorded for each metric on each seed set: what later ones are read against.
        self._first_grades: dict[tuple[str, tuple[str, ...]], tuple[str, float]] = {}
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
            self._note_grade(payload)
            return
        if event.get("kind") != "step.answered":
            return
        calls = payload.get("function_calls") if isinstance(payload, Mapping) else None
        for call in calls if isinstance(calls, list) else ():
            if not isinstance(call, Mapping) or not isinstance(call_id := call.get("call_id"), str):
                continue
            self._count(event.get("turn"), call_id)
            if call.get("name") == "grade_record":
                path = self._grade_subject(_decoded(call.get("arguments")))
            else:
                path = _call_subject(call.get("name"), call.get("arguments"))
            if path is not None:
                self._paths[call_id] = path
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

    def _note_grade(self, fact: object) -> None:
        if not isinstance(fact, Mapping) or fact.get("kind") != "experiment.measurement.recorded":
            return
        if (grade := _grade(fact.get("payload"))) is None:
            return
        key, candidate, value = grade
        if key not in self._first_grades and len(self._first_grades) < LIMITS.tool_call_records_max:
            self._first_grades[key] = (candidate, value)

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

    def path(self, call_id: str) -> str | None:
        return self._paths.get(call_id)


# A guide read's row target is the guide's own name (`research-core`); its subject names what it is.
GUIDE_SUBJECT = "guide"
_VIEW_TOOLS = frozenset({"ui", "ui_manage"})


def _call_subject(name: object, arguments: object) -> str | None:
    """What a call names: a view call its action (`observe`), a guide read `guide`, else its file or command."""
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
    except ValueError:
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
