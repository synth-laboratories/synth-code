"""Transient keyboard focus over projected calls or delivery receipts."""

from __future__ import annotations

import curses
from collections.abc import Mapping, Sequence
from itertools import islice
from typing import TYPE_CHECKING, Any

from .activity_grouping import AUTO_GROUP_PREFIX, ToolAnchor, ToolRows
from .cells import cell_width, fit_cells
from .limits import LIMITS
from .render_types import Row
from .terminal_handoffs import HandoffWindow
from .transcript_rows import Frame
from .type_ahead import TypeAheadEntry, WithdrawOutcome
from .view import InputEventKind

if TYPE_CHECKING:
    from .terminal_receipts import Receipt

__all__ = ["Inspection"]

_CALLS = 20
_RECEIPTS = 15
_CLOSE = (InputEventKind.ESC, InputEventKind.INTERRUPT, InputEventKind.DETACH)


def _text(row: Row) -> str:
    line = row[1]
    return line if isinstance(line, str) else "".join(segment.text for segment in line)


def _hint(line: str, hint: str, width: int) -> str:
    extra = width - cell_width(line) - cell_width(hint)
    return line + " " * extra + hint if extra >= 2 else fit_cells(line, width)


def _group(anchor: ToolAnchor) -> str:
    return f"{AUTO_GROUP_PREFIX}{anchor.turn}:{anchor.tool_id}"


def _folded(frame: Frame | None, group: str, line: str, width: int) -> str:
    """Name recent calls only if they fit beside the real count and shortcut."""
    hint = "Ctrl+T"
    if frame is None or not line.endswith("›") or cell_width(line) + len(hint) + 12 > width:
        return _hint(line, hint, width)
    recent = list(islice(reversed(frame.tools.values()), LIMITS.agent_history_rows))
    anchor = next((item.anchor for item in recent if _group(item.anchor) == group), None)
    if anchor is None:
        return _hint(line, hint, width)
    titles = []
    for tool in reversed(recent):
        if (tool.anchor.run, tool.anchor.turn) != (anchor.run, anchor.turn) or not tool.settled:
            continue
        if tool.stop <= tool.start + 1:
            continue
        title = _text(frame.rows[tool.start]).strip().removeprefix("• ")
        if title and title not in titles:
            titles.append(title)
        if len(titles) == 2:
            break
    while titles:
        candidate = line + "   " + " · ".join(titles)
        if cell_width(candidate) + len(hint) + 2 <= width:
            return _hint(candidate, hint, width)
        titles.pop()
    return _hint(line, hint, width)


def _visible_anchor(
    frame: Frame, groups: Mapping[str, int], tools: Mapping[tuple[str, str], int],
) -> ToolAnchor | None:
    # The group id contains opaque ids that can themselves contain a colon.
    group = max(groups, key=groups.__getitem__, default="")
    key = max(tools, key=tools.__getitem__, default=None)
    if group and (key is None or groups[group] >= tools[key]):
        if not group.startswith(AUTO_GROUP_PREFIX):
            return None  # Explicit groups keep their own durable expand action.
        return next((a for a in reversed(frame.tools) if _group(a) == group), None)
    if key is None:
        return next(reversed(frame.tools), None) if not groups else None
    return next((a for a in reversed(frame.tools) if (a.turn, a.tool_id) == key), None)


class Inspection:
    """Session-local. No composer, client or decision operations are available here."""

    def __init__(self) -> None:
        self.mode: int | None = None
        self.selected: ToolAnchor | None = None
        self.opened: set[ToolAnchor] = set()
        self.calls: list[ToolRows] = []
        self.page = 0
        self.page_size = 1
        self.last_page = 0
        self.handoffs = HandoffWindow()
        self.receipts: list[Receipt] = []
        self._local: list[Receipt] = []
        self.receipt = 0
        self._history_key: tuple | None = None
        self._load_key: tuple | None = None
        self._edit = ""

    @property
    def active(self) -> bool:
        return self.mode is not None

    @property
    def reading_receipts(self) -> bool:
        return self.mode == _RECEIPTS

    @property
    def hint(self) -> str:
        return "Receipts · Esc back" if self.mode == _RECEIPTS else "Tools · Esc back"

    def start(
        self, key: int | str, frame: Frame | None, groups: Mapping[str, int],
        tools: Mapping[tuple[str, str], int],
    ) -> bool:
        if key == _RECEIPTS:
            self.mode, self.receipt, self._history_key = _RECEIPTS, 0, None
            self._edit = ""
            self.receipts.clear()
            return True
        if key != _CALLS or frame is None:
            return False
        anchor = _visible_anchor(frame, groups, tools)
        if anchor is None:
            return False
        self._load(frame, anchor)
        if self.selected not in self._anchors():
            self.selected = self.calls[-1].anchor
            self.opened = {self.selected}
            self.page = 0
        self.mode = _CALLS
        return True

    def _anchors(self) -> list[ToolAnchor]:
        return [call.anchor for call in self.calls]

    def _load(self, frame: Frame, anchor: ToolAnchor) -> None:
        key = frame, frame.tool_revision, frame.width, anchor.run, anchor.turn
        if key == self._load_key and self.calls:
            return
        self._load_key = key
        self.calls = sorted(
            (tool for a, tool in frame.tools.items() if a.run == anchor.run and a.turn == anchor.turn),
            key=lambda tool: tool.start,
        )

    def record_withdrawal(self, result: WithdrawOutcome) -> str:
        from .terminal_receipts import local_receipt

        if receipt := local_receipt(result):
            self._local.insert(0, receipt)
            del self._local[LIMITS.agent_history_rows:]
            self._history_key = None
        return result.status

    def edit(self) -> str:
        if self.mode != _RECEIPTS or not self._edit:
            return ""
        self.mode = None
        return self._edit

    def consume(self, kind: InputEventKind, stroke: object) -> bool:
        """Consume every stroke while focused, including after the target disappears."""
        if not self.active:
            return False
        if kind in _CLOSE:
            self.mode = None
            return True
        if kind in (InputEventKind.WHEEL_UP, InputEventKind.WHEEL_DOWN):
            stroke = curses.KEY_PPAGE if kind is InputEventKind.WHEEL_UP else curses.KEY_NPAGE
        elif kind is not InputEventKind.KEY:
            return True
        key = ord(stroke) if isinstance(stroke, str) and len(stroke) == 1 and ord(stroke) < 32 else stroke
        if key == self.mode:
            self.mode = None
            return True
        step = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                curses.KEY_PPAGE: -self.page_size, curses.KEY_NPAGE: self.page_size}.get(key, 0)
        if self.mode == _RECEIPTS:
            if step:
                self._edit = ""
            self.receipt = max(0, min(len(self.receipts) - 1, self.receipt + step))
        elif self.selected is not None:
            self._navigate(key, self.selected, step)
        return True

    def _navigate(self, key: object, selected: ToolAnchor, step: int) -> None:
        anchors = self._anchors()
        if selected not in anchors:
            return
        if key in (curses.KEY_NPAGE, curses.KEY_PPAGE):
            self.page = max(0, min(self.last_page, self.page + step))
            return
        if step:
            index = max(0, min(len(anchors) - 1, anchors.index(selected) + step))
            self.selected = anchors[index]
        elif key == "*":
            self.opened = set() if self.opened.issuperset(anchors) else set(anchors)
        elif key == curses.KEY_RIGHT:
            self.opened.add(selected)
        elif key == curses.KEY_LEFT:
            self.opened.discard(selected)
        elif key in (10, 13, curses.KEY_ENTER, " "):
            self.opened.symmetric_difference_update({selected})
        else:
            return
        self.page = 0

    def rows(
        self, body: list[Row], frame: Frame | None, groups: Mapping[str, int],
        tools: Mapping[tuple[str, str], int], *, width: int, capacity: int,
        timeline: Sequence[Mapping[str, Any]], waiting: Sequence[TypeAheadEntry], can_edit: bool,
    ) -> list[Row]:
        if self.mode == _RECEIPTS:
            return self._history(waiting, timeline, capacity, width, can_edit)
        if self.mode is None:
            for group, index in groups.items():
                if group.startswith(AUTO_GROUP_PREFIX):
                    body[index] = Row(body[index][0], _folded(frame, group, _text(body[index]), width))
            return body
        if frame is None or self.selected not in frame.tools:
            self.calls.clear()
            return [Row("muted", fit_cells("Call unavailable · Esc back", width))]
        assert self.selected is not None
        self._load(frame, self.selected)
        return self._inline(body, frame, groups, tools, width, capacity)

    def _inline(
        self, body: list[Row], frame: Frame, groups: Mapping[str, int],
        tools: Mapping[tuple[str, str], int], width: int, capacity: int,
    ) -> list[Row]:
        # Only use projected rows. Do not read raw arguments, blobs or provider data.
        positions = {tools[key] for a in self._anchors() if (key := (a.turn, a.tool_id)) in tools}
        for call in self.calls:
            first = tools.get((call.anchor.turn, call.anchor.tool_id))
            if first is None:
                continue
            # Remove only contiguous preview rows belonging to this call. A
            # plugin pin can insert unrelated rows between transcript lines.
            for distance in range(1, min(call.stop - call.start, len(body) - first)):
                if body[first + distance] is not frame.rows[call.start + distance]:
                    break
                positions.add(first + distance)
        positions.update(groups[g] for a in self._anchors() if (g := _group(a)) in groups)
        pivot = min(positions, default=len(body))
        start = 0
        block = []
        self.page_size = max(1, capacity - 2)
        focus_index = self._anchors().index(self.selected)
        for call in self.calls[max(0, focus_index - capacity):focus_index + capacity]:
            selected = call.anchor == self.selected
            opened = call.anchor in self.opened
            if selected:
                start = len(block)
            label = _text(frame.rows[call.start]).strip().removeprefix("• ")
            prefix = "⌄ " if opened else "› "
            style = "selection" if selected else frame.rows[call.start][0]
            block.append(Row(style, fit_cells(prefix + label, width)))
            if not opened:
                continue
            count = call.stop - call.start - 1
            if selected:
                self.last_page = max(0, count - self.page_size)
                self.page = min(self.page, self.last_page)
            skip = self.page if selected else 0
            if not count:
                block.append(Row("muted", fit_cells("  └ No preview", width)))
            for index in range(call.start + 1 + skip, min(call.stop, call.start + 1 + skip + capacity)):
                block.append(Row(*frame.rows[index]))
        # Replace the summary in place. Preserve both neighboring paragraphs if
        # possible, then give the focused call first claim on a short viewport.
        before = body[:pivot] if positions else []
        after = [row for i, row in enumerate(body) if i >= pivot and i not in positions]
        lines = before + block + after
        focus = len(before) + start
        top = max(0, min(len(lines) - capacity, focus - int(capacity > 3)))
        return lines[top:top + capacity]

    def _history(
        self, waiting: Sequence[TypeAheadEntry], timeline: Sequence[Mapping[str, Any]],
        capacity: int, width: int, can_edit: bool,
    ) -> list[Row]:
        if self.handoffs.loading and not self.receipts and not waiting:
            self._edit = ""
            return [Row("muted", fit_cells(self.handoffs.notice, width))]
        key = (id(timeline), len(timeline), timeline[-1]["seq"] if timeline else None,
               tuple(waiting), self.handoffs.revision)
        if key != self._history_key:
            from .terminal_receipts import receipt_history

            current = self.receipts[self.receipt].identity if self.receipts else None
            self.receipts = receipt_history(
                waiting, timeline, limit=LIMITS.agent_history_rows, local=self._local, recovered=self.handoffs.rows,
            )
            if current and current[0] == "queue":
                current = next((r.identity for r in self.receipts if r.withdrawn == current[1]), current)
            self.receipt = next((i for i, r in enumerate(self.receipts) if r.identity == current), 0)
            self._history_key = key
        if can_edit and self.receipts:
            from .terminal_receipts import withdrawn_text

            self._edit = withdrawn_text(self.receipts[self.receipt], timeline)
        else:
            self._edit = ""
        if not self.receipts:
            return [Row("muted", fit_cells(self.handoffs.notice or "No queue or receipts", width))]
        self.page_size = max(1, capacity - 2)
        top = max(0, self.receipt - self.page_size + 1)
        rows = [item.row(width, i == self.receipt)
                for i, item in enumerate(self.receipts[top:top + self.page_size], top)]
        if capacity > 1:
            detail = f"e edit · {self._edit}" if self._edit else self.receipts[self.receipt].detail
            line = fit_cells(" ".join(detail.split()), width)
            if not self._edit:
                line = line.rstrip().removesuffix(" ·")
            rows.append(Row("detail", line))
        if capacity > 2:
            label = self.handoffs.notice or f"Queue & receipts · {self.receipt + 1}/{len(self.receipts)}"
            rows.insert(0, Row("brand", _hint(label, "↑↓  Esc back", width)))
        return rows
