"""Tool selection and follow projections over the retained journal."""

from __future__ import annotations

import curses
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum

from .approvals import CANCELLED_VERDICT, LATER_VERDICT, REPLACED_TITLE
from .effect_words import approver_words
from .labels import code_words, known_refusal, plain_refusal, refusal_code
from .limits import LIMITS
from .owner_waits import RUNNING, OwnerWaits
from .panel_rows import PanelKey
from .renderer_events import EventKind
from .tool_render import tool_name, tool_state_word, trimmed_preview
from .turn_status import NEEDS_YOU
from .view import sanitize_text

__all__ = ["RowKey", "ToolAction", "ToolFollow", "ToolKey", "ToolRecords"]

ToolKey = tuple[str, str]
# What a person can select in the talk: a tool call, or a panel's row.
RowKey = ToolKey | PanelKey
_SELECTOR = 14  # Ctrl+N
_EXPAND = (10, 13, 20)  # Enter and Ctrl+T
# Follow keeps the live tail on screen; Details (Enter) shows every line in the scrolling overlay.
# A call the owner answered so never runs: its row waits until the call ends.
_NEVER_RUNS = frozenset({EventKind.EFFECT_DENIED, EventKind.EFFECT_DEFERRED})
_FOLLOW_LINES = LIMITS.tool_follow_output_lines


class ToolAction(Enum):
    DETAILS = "Details"
    FOLLOW = "Follow tool"
    FLOAT = "Float tool"


@dataclass(slots=True)
class ToolFollow:
    selected: RowKey | None = None
    action: ToolAction | None = None

    def close(self) -> bool:
        active = self.selected is not None
        self.selected = self.action = None
        return active

    def opened_panel(self) -> str | None:
        """The panel whose row the person just opened. The selection ends, because the panel has the keys."""
        if self.action is None or not isinstance(self.selected, PanelKey):
            return None
        panel = self.selected.panel
        self.close()
        return panel

    def select(self, key: int | str, visible: Mapping[RowKey, int]) -> bool:
        if not visible:
            return False
        ordered = tuple(sorted(visible, key=visible.__getitem__))
        selected = self.selected in visible
        if key == _SELECTOR:
            self.selected = None if selected else ordered[0]
            return True
        if key == 20 and not selected:
            # Ctrl+T shows more of a call. With only a panel in sight it belongs to the turn's summary.
            calls = [row for row in ordered if not isinstance(row, PanelKey)]
            if not calls:
                return False
            self.selected = calls[-1]
            selected = True
        if not selected:
            return False
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            index = ordered.index(self.selected)
            step = 1 if key == curses.KEY_DOWN else -1
            self.selected = ordered[(index + step) % len(ordered)]
            return True
        if key in _EXPAND:
            self.action = ToolAction.DETAILS
        elif isinstance(self.selected, PanelKey):
            # Nothing of a panel can be followed or floated: the letter is text.
            if isinstance(key, str):
                self.close()
            return False
        elif key == "f":
            self.action = ToolAction.FOLLOW
        elif key == "F":
            self.action = ToolAction.FLOAT
        else:
            if isinstance(key, str):
                self.close()
            return False
        return True


def _approval(kind: EventKind, payload: Mapping[str, object]) -> str | None:
    """Who decided on the call and how, or None for an event that decides nothing."""
    match kind:
        case EventKind.EFFECT_PROPOSED | EventKind.APPROVAL_REQUESTED:
            return NEEDS_YOU
        case EventKind.EFFECT_APPROVED:
            return approver_words(payload.get("actor")) or "Approved"
        case EventKind.EFFECT_DENIED:
            return CANCELLED_VERDICT if payload.get("cancelled_by") else "Denied"
        case EventKind.EFFECT_DEFERRED:
            return LATER_VERDICT
        case EventKind.EFFECT_SUPERSEDED:
            return REPLACED_TITLE
        case EventKind.APPROVAL_RESOLVED:
            return "Answered"
        case EventKind.APPROVAL_CLOSED:
            return "Closed"
        case _:
            return None


@dataclass(slots=True)
class _ToolRecord:
    target: str | None = None
    arguments: Sequence[object] | None = None
    receipt: Mapping | None = None
    start_sequence: int | None = None
    receipt_sequence: int | None = None
    approval: str | None = None
    state: str = RUNNING

    def text(self, stream, *, details: bool) -> str:
        """The page of one call. What the journal does not say has no row; the call's id is in its event."""
        receipt = self.receipt
        state = tool_state_word(receipt["outcome"] if receipt else self.state)
        text = [" · ".join(filter(None, (self.target and tool_name(self.target), state)))]
        if details:
            cost = receipt.get("cost_usd") if receipt else None
            event = self.receipt_sequence or self.start_sequence
            text += [f"{label} · {value}" for label, value in (
                ("Arguments", _display(self.arguments) if self.arguments else None),
                ("Approval", self.approval),
                ("Cost", None if cost is None else f"${cost}"),
                ("Event", f"#{event}" if event else None),
            ) if value is not None]
        if stream is not None:
            lines = "".join(stream.parts).splitlines()
        elif receipt:
            shown = trimmed_preview(receipt["outcome"], receipt.get("preview", ()), 0)
            lines = [_refusal(line) for line in shown]
        else:
            lines = []
        if not lines:
            text.append("No output" if receipt else "No output yet")
            return "\n".join(text)
        text.append("Output")
        if not details and len(lines) > _FOLLOW_LINES:
            earlier = len(lines) - _FOLLOW_LINES
            text.append(f"· {earlier} earlier lines · Enter shows all")
            lines = lines[earlier:]
        text.append("\n".join(lines))
        return "\n".join(text)


class ToolRecords:
    """Load only the selected scope, including reconstructed history receipts."""

    def __init__(self, timeline, keys: Sequence[ToolKey]) -> None:
        self.keys = tuple(dict.fromkeys(keys))
        self.records = {key: _ToolRecord() for key in self.keys}
        effects: dict[tuple[str, str], _ToolRecord] = {}
        waits = OwnerWaits()
        for event in timeline:
            turn, payload = event.get("turn"), event["payload"]
            kind = event["kind"]
            if (call := waits.observe(kind, turn, payload)) in self.records and kind not in _NEVER_RUNS:
                self.records[call].state = waits.state(call, RUNNING)
            if kind.startswith(("effect.", "approval.")):
                identity = payload.get("effect", payload.get("request"))
                if identity is None:
                    continue
                record = effects.get((turn, identity))
                tool = payload.get("source_tool_id", payload.get("tool_id"))
                if tool is None and kind == "approval.requested":
                    params = payload.get("params")
                    if isinstance(params, Mapping):
                        tool = params.get("itemId")
                if (
                    record is None
                    and (record := self.records.get((turn, tool))) is not None
                ):
                    effects[turn, identity] = record
                if record is not None:
                    record.approval = _approval(kind, payload) or record.approval
                continue
            if kind not in {"tool.started", "tool.finished"}:
                continue
            record = self.records.get((turn, payload.get("tool_id")))
            if record is None:
                continue
            block = (event.get("history_change") or {}).get("upsert")
            start = block if block and "target" in block else payload
            if kind == "tool.started":
                record.start_sequence = event["seq"]
            if kind == "tool.started" or start is block:
                record.target = start["target"]
                record.arguments = start.get("arguments", start.get("actions"))
            if kind == "tool.finished":
                record.receipt = payload
                record.receipt_sequence = event["seq"]
            elif block and (finish := block.get("finish")):
                record.receipt = finish
                record.receipt_sequence = block.get("end_seq")

    def text(self, streams: Mapping, *, details: bool) -> str:
        return "\n\n".join(
            self.records[key].text(streams.get(key), details=details)
            for key in self.keys
        )


def _refusal(line: str) -> str:
    """A refused call says why in words. Its event keeps the code."""
    code = refusal_code(line)
    return line if code is None else plain_refusal(line) if known_refusal(code) else "Refused · reason not known here"


def _display(calls: Sequence[object]) -> str:
    """The arguments of a call as `path: three.md`. The overlay scrolls, so they are shown whole."""
    shown = []
    for call in calls:
        fields = call.items() if isinstance(call, Mapping) else (("", call),)
        for name, value in fields:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            shown.append(f"{code_words(name)}: {text}" if name else text)
    return sanitize_text(" · ".join(shown))
