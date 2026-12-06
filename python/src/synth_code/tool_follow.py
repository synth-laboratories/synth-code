"""Tool selection and follow projections over the retained journal."""

from __future__ import annotations

import curses
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum

from .view import sanitize_text

__all__ = ["ToolAction", "ToolFollow", "ToolKey", "ToolRecords"]

ToolKey = tuple[str, str]
_SELECTOR = 14  # Ctrl+N
_EXPAND = (10, 13, 20)  # Enter and Ctrl+T
_OUTPUT_LINES = 24
_OUTPUT_CHARS = 4096
_DETAIL_CHARS = 2048


class ToolAction(Enum):
    DETAILS = "Tool"
    FOLLOW = "Follow tool"
    FLOAT = "Float tool"


@dataclass(slots=True)
class ToolFollow:
    selected: ToolKey | None = None
    action: ToolAction | None = None

    def close(self) -> bool:
        active = self.selected is not None
        self.selected = self.action = None
        return active

    def select(self, key: int | str, visible: Mapping[ToolKey, int]) -> bool:
        if not visible:
            return False
        ordered = tuple(sorted(visible, key=visible.__getitem__))
        selected = self.selected in visible
        if key == _SELECTOR:
            self.selected = None if selected else ordered[0]
            return True
        if key == 20 and not selected:
            self.selected = ordered[-1]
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
        elif key == "f":
            self.action = ToolAction.FOLLOW
        elif key == "F":
            self.action = ToolAction.FLOAT
        else:
            if isinstance(key, str):
                self.close()
            return False
        return True


@dataclass(slots=True)
class _ToolRecord:
    target: str = "?"
    arguments: object = None
    receipt: Mapping | None = None
    start_sequence: int | None = None
    receipt_sequence: int | None = None
    approval: str = "?"

    def text(self, tool_id: str, stream, *, details: bool) -> str:
        receipt = self.receipt
        text = [f"{self.target} · {receipt['outcome'] if receipt else 'running'}"]
        if details:
            text.append("Arguments · " + _display(self.arguments))
            text.append("Approval · " + self.approval)
            text.append(
                (
                    f"Receipt · #{self.receipt_sequence} · {tool_id}"
                    if self.receipt_sequence
                    else f"Receipt · {tool_id}"
                )
                if receipt
                else "Receipt · ?"
            )
            cost = receipt.get("cost_usd") if receipt else None
            text.append("Cost · " + ("?" if cost is None else f"${cost}"))
        if stream is not None:
            output = _output_tail(stream.parts)
        elif receipt:
            output = "\n".join(receipt.get("preview", ()))
        else:
            output = ""
        text.extend(("Output", output or "?"))
        return "\n".join(text)


class ToolRecords:
    """Load only the selected scope, including reconstructed history receipts."""

    def __init__(self, timeline, keys: Sequence[ToolKey]) -> None:
        self.keys = tuple(dict.fromkeys(keys))
        self.records = {key: _ToolRecord() for key in self.keys}
        effects: dict[tuple[str, str], _ToolRecord] = {}
        for event in timeline:
            turn, payload = event.get("turn"), event["payload"]
            kind = event["kind"]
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
                    record.approval = kind.removeprefix("effect.").removeprefix(
                        "approval."
                    )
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
            self.records[key].text(key[1], streams.get(key), details=details)
            for key in self.keys
        )


def _display(value: object) -> str:
    if value is None:
        return "?"
    text = json.dumps(value, ensure_ascii=False)
    if len(text) > _DETAIL_CHARS:
        text = text[:_DETAIL_CHARS] + "…"
    return sanitize_text(text)


def _output_tail(parts: Sequence[str]) -> str:
    retained: list[str] = []
    remaining = _OUTPUT_CHARS
    for part in reversed(parts):
        retained.append(part[-remaining:])
        remaining -= len(retained[-1])
        if remaining <= 0:
            break
    return "\n".join("".join(reversed(retained)).splitlines()[-_OUTPUT_LINES:])
