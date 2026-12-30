"""One transcript row per tool call for the desktop wire, in the words the terminal uses for it.

A call's row changes when the call ends: `Run cargo test · exit 101 · 2.4s`, with what it printed behind the row.
The preview is what the event holds; the runtime trims long output before it writes one.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..cells import sanitize_text
from ..command_results import CommandResults
from ..labels import UI_CODE_LABELS
from ..limits import LIMITS
from ..owner_waits import WAITING, OwnerWaits
from ..renderer_events import EventKind, ToolFinished, ToolKind, ToolOutcome, ToolStarted, render_event
from ..tool_call_paths import ToolCallPaths, command_argument_subject, command_subject
from ..tool_phrases import StepKind, StepPhrase
from ..tool_render import RUNNING, ToolView, output_lines, step_phrase, tool_rows, tool_state_word

__all__ = ("CallState", "ToolCall", "ToolRow", "ToolRows")

# The app cuts a row to its own width, so the words are not cut here.
_ROW_CELLS = 400


class CommandFinding(StrEnum):
    NO_MATCH = "No matches"
    PRIVATE = "Private notebook folder"


def _finding(program: str, code: int, error_bytes: int, error: str) -> CommandFinding | None:
    """Only direct commands with a complete, retained result can refine a nonzero exit."""
    if program in ("grep", "rg", "/usr/bin/grep", "/opt/homebrew/bin/rg", "/usr/local/bin/rg"):
        if code == 1 and error_bytes == 0 and not error:
            return CommandFinding.NO_MATCH
    elif program not in ("ls", "/bin/ls", "find", "/usr/bin/find"):
        return None
    if error and all(
        re.fullmatch(r"(?:ls|grep|rg|find): (?:\./)?\.synth-(?:notebook|evidence): "
                     r"(?:Operation not permitted|Permission denied)", line) for line in error.splitlines()
    ):
        return CommandFinding.PRIVATE
    return None


class CallState(StrEnum):
    RUNNING = "running"
    ENDED = "ended"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ToolRow:
    text: str
    state: CallState
    output: str
    # A unified diff of the file, and how many of its lines are left out at the end.
    changed: tuple[str, ...] = ()
    more_changed: int = 0
    # The folder outside the project that the call was refused for.
    folder: str = ""

    def to_wire(self) -> dict[str, object]:
        """`output` is left out when the call printed nothing, `changed` when it is not known what the call changed."""
        optional = {"output": self.output, "changed": list(self.changed), "more_changed": self.more_changed, "folder": self.folder}
        return {"text": self.text, "call": self.state.value} | {name: value for name, value in optional.items() if value}


@dataclass(slots=True)
class ToolCall:
    """One call as far as the journal has told of it."""

    start: ToolStarted
    began: datetime | None
    subject: str | None
    new_lines: int | None = None
    finish: ToolFinished | None = None
    ended: datetime | None = None
    exit_code: int | None = None
    finding: CommandFinding | None = None
    partial_output: bool = False
    finding_detail: str = ""
    duration_ms: int | None = None
    # The owner was asked first, so the time from start to end is not the call's own.
    asked: bool = False
    waiting: bool = False
    superseded: bool = False
    # The file as the call writes it, and as it was before: None where this frame does not hold it.
    content: str | None = None
    before: str | None = None
    retained_command: str | None = None

    @property
    def state(self) -> CallState:
        if self.superseded:
            return CallState.ENDED
        if self.finish is None:
            return CallState.RUNNING
        if self.finding is CommandFinding.NO_MATCH:
            return CallState.ENDED
        # A command that ran and ended with an error counts as failed too.
        failed = self.finish.outcome is ToolOutcome.FAILED or self.exit_code not in (None, 0)
        return CallState.FAILED if failed else CallState.ENDED

    @property
    def view(self) -> ToolView:
        target, subject = self.start.target, self.subject or self.retained_command
        if self.start.tool_kind is ToolKind.COMMAND and " " in target and target not in UI_CODE_LABELS:
            # An older runtime names the call by the command itself.
            target, subject = "command_run", command_subject(target)
        finish = self.finish
        if self.superseded:
            return ToolView(target=target, subject=subject, state="superseded", exit_code=None, duration_ms=None,
                            preview=(), omitted_lines=0)
        if finish is None:
            return ToolView(target=target, subject=subject, state=WAITING if self.waiting else RUNNING, exit_code=None,
                            duration_ms=None, preview=(), omitted_lines=0)
        return ToolView(target=target, subject=subject, state=finish.outcome.value, exit_code=self.exit_code,
                        duration_ms=finish.duration_ms, preview=finish.preview, omitted_lines=finish.omitted_lines)

    @property
    def phrase(self) -> StepPhrase:
        phrase = step_phrase(self.view, _ROW_CELLS)
        is_web = self.start.tool_kind is ToolKind.WEB and phrase.kind is StepKind.OTHER
        return replace(phrase, kind=StepKind.WEB) if is_web else phrase

    @property
    def result(self) -> str:
        """What the row says of its end beside the words: nothing when all went well."""
        if self.superseded:
            return tool_state_word("superseded")
        if self.finish is None:
            return ""
        if self.finding is CommandFinding.PRIVATE and self.partial_output:
            return "Partial results · private folder"
        if self.finding is not None:
            return self.finding.value
        if self.exit_code not in (None, 0):
            return f"exit {self.exit_code}"
        if self.finish.outcome is not ToolOutcome.COMPLETED:
            return tool_state_word(self.finish.outcome.value)
        return f"+{self.new_lines}" if self.new_lines else ""

    @property
    def took_ms(self) -> int | None:
        """The call's own time. The time the owner took to answer is not part of it."""
        own = self.duration_ms if self.duration_ms is not None else self.finish.duration_ms if self.finish else None
        if own is not None or self.asked or self.began is None or self.ended is None:
            return own
        return max(0, round((self.ended - self.began).total_seconds() * 1000))

    def row(self) -> ToolRow:
        view = self.view
        (_, segments), *_ = tool_rows(view, _ROW_CELLS, 0)
        text = "".join(part.text for part in segments).removeprefix("• ").strip()
        output = _output(view)
        if self.finding:
            text = f"{self.phrase.done} · {self.result} · exit {self.exit_code}"
            if output == "Workspace call completed":
                output = ""
            output = "\n".join(filter(None, (self.finding_detail, output)))[:LIMITS.desktop_tool_output_chars_max]
        return ToolRow(text, self.state, output, *_changed(self.before, self.content),
                       folder="" if self.finish is None else self.finish.folder)


def _changed(before: str | None, after: str | None) -> tuple[tuple[str, ...], int]:
    """The changed lines, whole ones only, within the size of an output."""
    if before is None or after is None:
        return (), 0
    lines = [sanitize_text(line) for line in difflib.unified_diff(
        before.splitlines(), after.splitlines(), "before", "after", n=1, lineterm="")]
    room, kept = LIMITS.desktop_tool_output_chars_max, 0
    for line in lines:
        room -= len(line)
        if room < 0:
            break
        kept += 1
    return tuple(lines[:kept]), len(lines) - kept


def _written(event: Mapping[str, object]) -> dict[str, tuple[str, str | None]]:
    """The content, and the SHA-256 of the file it replaces, for each call in EVENT that writes a file."""
    if event["kind"] != "step.answered":
        return {}
    found = {}
    for call in event["payload"].get("function_calls") or ():
        if not isinstance(call, Mapping) or call.get("name") not in ("create_file", "replace_file"):
            continue
        try:
            asked = json.loads(call["arguments"])
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(asked, dict) and isinstance(asked.get("content"), str):
            replaces = None if call["name"] == "create_file" else str(asked.get("before"))
            found[str(call.get("call_id"))] = (asked["content"], replaces)
    return found


def _output(view: ToolView) -> str:
    lines = output_lines(view)
    if trimmed := view["omitted_lines"]:
        lines = (*lines, f"{trimmed} lines trimmed")
    text = "\n".join(lines).strip("\n")
    # The end of what a command printed holds its error.
    limit = LIMITS.desktop_tool_output_chars_max
    return text if len(text) <= limit else "…" + text[-limit:]


def _instant(event: Mapping[str, object]) -> datetime | None:
    at = event.get("at")
    return datetime.fromisoformat(at.replace("Z", "+00:00")) if isinstance(at, str) else None


class ToolRows:
    """The calls of one thread frame. A call that started before the frame has no row."""

    def __init__(self) -> None:
        self._calls: dict[tuple[str | None, str], ToolCall] = {}
        self._paths = ToolCallPaths()
        self._waits = OwnerWaits()
        self._results = CommandResults()
        self._effects: dict[str, ToolCall] = {}
        self._written: dict[tuple[str | None, str], tuple[str, str | None]] = {}

    def observe(self, event: Mapping[str, object]) -> None:
        """What an event tells of a call besides its start and its end: its file or command, the wait, the exit status."""
        kind, turn, data = event["kind"], event.get("turn"), event["payload"]
        self._paths.note(event)
        self._written |= {(turn, call): file for call, file in _written(event).items()}
        self._results.observe(kind, data)
        self._waits.observe(kind, turn, data)
        if kind in (EventKind.TOOL_APPROVAL_PENDING, "tool.settled"):
            call, effect = self._calls.get((turn, data.get("call_id"))), data.get("effect_id")
            if call is not None and isinstance(effect, str):
                self._effects[effect] = call
                call.asked = call.asked or self._waits.asks((turn, data["call_id"]))

    def earlier_arguments(self, event: Mapping[str, object]) -> None:
        """Name older calls without retaining bodies of files outside the live window."""
        self._paths.note(event)

    def started(self, event: Mapping[str, object]) -> ToolRow:
        return self.record_start(event).row()

    def record_start(self, event: Mapping[str, object]) -> ToolCall:
        rendered = render_event(event)
        start = rendered.transcript
        if not isinstance(start, ToolStarted):
            raise TypeError(f"tool_event_invalid:{rendered.kind.value}")
        subject = start.subject or self._paths.path(start.tool_id, turn=rendered.turn)
        call = ToolCall(start, _instant(event), subject, self._paths.new_lines(start.tool_id))
        self._calls[rendered.turn, start.tool_id] = call
        if start.finish is not None:
            self._finish(call, start.finish, None)
        return call

    def finished(self, event: Mapping[str, object]) -> ToolRow | None:
        call = self.record_finish(event)
        return call.row() if call else None

    def record_finish(self, event: Mapping[str, object]) -> ToolCall | None:
        rendered = render_event(event)
        finish = rendered.transcript
        if not isinstance(finish, ToolFinished):
            raise TypeError(f"tool_event_invalid:{rendered.kind.value}")
        call = self._calls.get((rendered.turn, finish.tool_id))
        if call is None:
            return None
        self._finish(call, finish, _instant(event))
        return call

    @staticmethod
    def _finish(call: ToolCall, finish: ToolFinished, at: datetime | None) -> None:
        call.finish, call.ended, call.exit_code = finish, at, finish.exit_code

    def superseded(self, turn: str | None, tool_id: str, path: object) -> None:
        """A newer proposal replaced this call's proposal: nobody denied it."""
        call = self._calls[turn, tool_id]
        call.superseded = True
        if isinstance(path, str) and path:
            call.subject = path

    def _retained_commands(self, client: Any) -> None:
        """A display page can start between step.answered and tool.started.
        Match only missing commands of the owner's Core turn in one indexed query.
        """
        missing = []
        for key, call in self._calls.items():
            call.retained_command = None
            if (key[0] and not call.superseded and call.subject is None
                    and call.start.tool_kind is ToolKind.COMMAND and call.start.target == "command_run"):
                missing.append(key)
        state, run = getattr(client, "state", None), getattr(client, "run", None)
        if not missing or not state or not run or getattr(client, "viewer", None) is not None:
            return
        query = """
            WITH wanted(turn, tool) AS (
                SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]') FROM json_each(?)
            )
            SELECT c.turn, c.call_id, c.arguments FROM wanted w
            JOIN turns t ON t.run=? AND t.id=w.turn AND t.role='core'
            JOIN turn_step_calls c ON c.run=t.run AND c.turn=w.turn AND c.call_id=w.tool
            WHERE c.name='command_run' AND c.state='settled'
            GROUP BY c.turn, c.call_id
            HAVING count(*)=1 AND length(c.arguments)<=? AND json_extract(c.output,'$.status')='complete'
        """
        try:
            journal = Path(state).resolve() / "journal.sqlite"
            keys = json.dumps(missing[-LIMITS.tool_call_records_max:])
            with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.1)) as db:
                for turn, tool, args in db.execute(query, (keys, run, LIMITS.v001_history_event_bytes_max)):
                    self._calls[turn, tool].retained_command = command_argument_subject(args)
        except (sqlite3.Error, OSError):
            # A detached history export may only have tool.started.
            return

    def _findings(self, client: Any) -> None:
        """Classify the exact settled call, including on history pages without step.answered.
        Never trust a rendered command line, read notebook files or pass raw stderr to the UI.
        """
        for call in self._calls.values():
            call.finding, call.partial_output, call.finding_detail = None, False, ""
        state, run = getattr(client, "state", None), getattr(client, "run", None)
        if not state or not run or getattr(client, "viewer", None) is not None:
            return
        candidates = [(turn, tool, call) for (turn, tool), call in self._calls.items()
                      if turn and not call.superseded and call.exit_code in (1, 2) and call.finish is not None
                      and call.finish.outcome is ToolOutcome.COMPLETED and call.start.tool_kind is ToolKind.COMMAND]
        if not candidates:
            return
        query = """
            SELECT json_extract(arguments,'$.argv[0]'),json_extract(output,'$.output.result.stderr.bytes'),
                   json_extract(output,'$.output.result.stderr.text'),json_extract(output,'$.output.result.stdout.bytes'),
                   json_extract(output,'$.output.result.stdout.truncated')
            FROM turn_step_calls WHERE run=? AND turn=? AND call_id=? AND state='settled' AND name='command_run'
            AND json_type(arguments,'$.argv')='array' AND json_extract(arguments,'$.command') IS NULL
            AND json_extract(output,'$.output.result.ending')='completed'
            AND json_extract(output,'$.output.result.exit_status')=?
            AND json_extract(output,'$.output.result.stderr.truncated')=0
            AND json_extract(output,'$.output.result.stderr.bytes') BETWEEN 0 AND 4096 LIMIT 2
        """
        try:
            journal = Path(state).resolve() / "journal.sqlite"
            with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.1)) as db:
                for turn, tool, call in candidates:
                    rows = db.execute(query, (run, turn, tool, call.exit_code)).fetchall()
                    if len(rows) == 1 and isinstance(rows[0][2], str) and call.exit_code is not None:
                        program, size, error, written, truncated = rows[0]
                        call.finding = _finding(program, call.exit_code, size, error)
                        if not call.finding:
                            continue
                        # No paths or output from the raw receipt. Label only the two known folders.
                        lines = [f"{Path(program).name} · exit {call.exit_code}"]
                        if call.finding is CommandFinding.PRIVATE:
                            names = [name for name in (".synth-evidence", ".synth-notebook") if name in error]
                            lines.append("Notebook privacy · " + ", ".join(names))
                            call.partial_output = type(written) is int and written > 0
                            if call.partial_output:
                                suffix = " · preview trimmed" if truncated == 1 else ""
                                lines.append(f"Partial results · {written:,} bytes{suffix}")
                        else:
                            lines.append(call.result)
                        call.finding_detail = "\n".join(lines)
        except (sqlite3.Error, OSError):
            # Detached and older journals may carry only the exit code.
            return

    def settled(self, client: Any = None) -> Mapping[tuple[str | None, str], ToolCall]:
        """Every call after the last event: an exit status can arrive after the end of its call."""
        for effect, call in self._effects.items():
            if (code := self._results.exits.get(effect)) is not None:
                call.exit_code = code
            if (duration := self._results.durations_ms.get(effect)) is not None:
                call.duration_ms = duration
        contents = {sha256(content.encode()).hexdigest(): content for content, _ in self._written.values()}
        for (turn, tool_id), call in self._calls.items():
            call.waiting = isinstance(turn, str) and call.finish is None and self._waits.asks((turn, tool_id))
            if (file := self._written.get((turn, tool_id))) is None:
                continue
            call.content, replaces = file
            # By its digest: a command may have changed the file since the last call that wrote it.
            call.before = "" if replaces is None else contents.get(replaces)
        self._retained_commands(client)
        self._findings(client)
        return self._calls
