"""Maintain transcript and side-panel row projections across terminal frames."""

from __future__ import annotations

import gc
from collections.abc import Sequence
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from .activity_grouping import ActivityGroup
from .cells import fit_cells
from .render_types import DisplayRole, Row
from .terminal_inspection import Inspection
from .terminal_layout import TranscriptProjector, detail_rows, page_rows, page_window

if TYPE_CHECKING:
    from .automation_view import AutomationsView
    from .conversation import LatestAnswer
    from .inline_views import InlineViews
    from .math_macros import Scope
    from .result_cards import ResultCards

__all__ = ["TerminalViewport", "retain_rows"]


def retain_rows() -> None:
    """Exempt the rows a cold paint or catch-up frame just kept from full GC passes.

    Rendered rows are tuples of rich `Segment`s, which stay GC-tracked (they hold
    `Style`s), so a long history grows the tracked heap by ~100k objects as it catches
    up, and each full (gen2) collection then stalls a frame for 100+ ms on C2. The rows
    are immutable and acyclic, so refcounting still frees them; freezing only stops
    cycle passes from rescanning them. Young cyclic garbage is collected first so the
    freeze pins none of it. `gc.freeze()` splices generation lists: O(1).

    `gc.freeze()` is process-wide, so only the full-screen terminal's frame loop calls
    this (after a projection reports `retained`); library callers of `rows()` never do.
    """
    gc.collect(1)
    gc.freeze()


@dataclass(slots=True)
class VisibleTranscript:
    rows: list[Row]
    groups: dict[str, int]
    tools: dict[tuple[str, str], int]
    details: list[Row]
    detail_offset: int


class _EmptyPinPositions:
    """Identity pin mapping used before any tool pins or SurfaceHost exist."""

    __slots__ = ()
    inserted: tuple[tuple[int, int], ...] = ()

    def base_row(self, visible_row: int) -> tuple[int, int]:
        return visible_row, 0

    def visible_row(self, base_row: int, pill: int = 0) -> int:
        return base_row


_EMPTY_PIN_POSITIONS = _EmptyPinPositions()


class TerminalViewport:
    def __init__(self, journal, commands, surfaces) -> None:
        self.journal = journal
        self.commands = commands
        self.surfaces = surfaces
        self.transcript = TranscriptProjector()
        self.inspection = Inspection()
        self.projected: Sequence = []
        self.group_rows: dict[str, int] = {}
        self.side_rows: list = []
        self._pin_positions = _EMPTY_PIN_POSITIONS
        self._transcript_key = None
        self._side_key = None
        self.side_clock: int | None = None

    @property
    def rewrapping(self) -> bool:
        return self.transcript.rewrapping

    def running_words(self, turn: str | None) -> str:
        """What the open call of TURN does, in the words of its row."""
        return self.transcript.running_words(turn) if turn is not None else ""

    def invalidate(self) -> None:
        self.transcript.invalidate()
        self._transcript_key = None

    def hold_manuscript(self, scope: Scope) -> None:
        self.transcript.hold_manuscript(scope)
        self._transcript_key = None

    def hold_automations(self, view: AutomationsView, through: int) -> None:
        if self.transcript.hold_automations(view, through):
            self._transcript_key = None

    def hold_inline(self, views: InlineViews) -> None:
        self.transcript.hold_inline(views)
        self._transcript_key = None

    def hold_results(self, cards: ResultCards | None) -> None:
        self.transcript.hold_results(cards)
        self._transcript_key = None

    def hold_queued(self, queued: frozenset[str]) -> None:
        if self.transcript.hold_queued(queued):
            self._transcript_key = None

    def update(
        self, panes, capacity, offset, *, follow, trace, side_models,
        carded: frozenset[str] = frozenset(),
    ) -> int:
        journal = self.journal
        panels = journal.panels
        expanded_auto = frozenset(self.surfaces.auto_group_expanded)
        transcript_key = (
            journal.cursor,
            journal.live_revision,
            self.surfaces.host_generation,
            self.surfaces.agent_ui_revision,
            len(self.commands),
            tuple(panels.seen.items()),
            panes.core_width,
            trace,
            follow,
            # Scrolling toward stand-in rows brings them into render reach.
            None if follow else offset,
            capacity,
            carded,
            expanded_auto,
        )
        if transcript_key != self._transcript_key or self.rewrapping:
            offset = self._project(
                panes.core_width, offset, follow=follow, trace=trace, capacity=capacity,
                carded=carded, expanded_auto_groups=expanded_auto,
            )
            self._transcript_key = transcript_key
        # Elapsed time moves each second and "4 min ago" each minute, both without a new event.
        self.side_clock = int(monotonic()) // (1 if panels.running() else 60) if panels.group else None
        side_key = (
            self.side_clock,
            journal.cursor,
            journal.live_revision,
            journal.history_before,
            panels.group,
            panels.selected,
            panels.detail,
            panels.asking_turn,
            tuple(side_models.items()),
            panes.side_width,
            capacity,
        )
        if panels.group and side_key != self._side_key:
            self.side_rows = panels.rows(journal.timeline, panes.side_width, capacity, side_models=side_models)
        self._side_key = side_key
        return offset

    def visible_transcript(
        self, *, overlay, shown, overlay_command, detail_offset, offset,
        capacity, width, panel_open, tool_selection_permitted,
    ) -> VisibleTranscript:
        inspecting = bool(overlay or shown)
        details = page_rows(detail_rows(overlay, shown, overlay_command, width), width)
        detail_offset = min(max(0, detail_offset), max(0, len(details) - capacity))
        if inspecting:
            body = page_window(details, detail_offset, capacity, width)
        else:
            body = self.projected[offset : offset + capacity]
            if not panel_open and capacity >= 3 and body and offset > 0:
                body[0] = self._top_edge(offset, width) or body[0]
        groups = self.highlight_groups(body, offset) if not (inspecting or panel_open) else {}
        tools = self.select_visible_tools(body, offset, permitted=tool_selection_permitted)
        return VisibleTranscript(body, groups, tools, details, detail_offset)

    def start_inspection(self, key, body, offset, groups) -> bool:
        conversation = self.transcript._conversation
        frame = conversation._frame if conversation is not None else None
        return self.inspection.start(key, frame, groups, self.highlight_tools(body, offset, mark=False))

    def inspect(self, body, groups, offset, capacity, width, waiting, *, can_edit: bool) -> list[Row]:
        conversation = self.transcript._conversation
        frame = conversation._frame if conversation is not None else None
        tools = self.highlight_tools(body, offset, mark=False) if self.inspection.active else {}
        return self.inspection.rows(
            body, frame, groups, tools, width=width, capacity=capacity,
            timeline=self.journal.timeline, waiting=waiting, can_edit=can_edit,
        )

    def _top_edge(self, offset: int, width: int) -> Row | None:
        """The mark on the pane's top row while an answer is cut there, else None."""
        conversation = self.transcript._conversation
        if conversation is None or self.transcript._trace:
            return None
        if (answer := conversation.latest_answer()) is not None:
            start = self._pin_positions.visible_row(answer.row)
            if (edge := answer_edge(self.projected, offset, answer, start, width)) is not None:
                return edge
        return cut_answer_edge(self.projected, offset, width)

    def visible_row(self, base: int) -> int:
        return self._pin_positions.visible_row(base)

    def highlight_groups(self, body: list, offset: int) -> dict[str, int]:
        visible = {
            group: row - offset
            for group, row in self.group_rows.items()
            if offset <= row < offset + len(body)
        }
        selection = visible.get(self.surfaces.group_focus)
        if selection is not None:
            body[selection] = Row(DisplayRole.SELECTION, body[selection][1])
        return visible

    def select_visible_tools(self, body, offset, *, permitted):
        tools = self.highlight_tools(body, offset, mark=False) if permitted else {}
        self.surfaces.select_rex_tool(tools, permitted=permitted)
        return self.highlight_tools(body, offset) if permitted else {}

    def highlight_tools(self, body: list, offset: int, *, mark: bool = True) -> dict:
        conversation = self.transcript._conversation
        if conversation is None or self.transcript._trace:
            return {}
        visible = {}
        for index, (style, _) in enumerate(body):
            if style not in {"tool", "error", "muted"}:  # A panel's row is muted.
                continue
            row, pill = self._pin_positions.base_row(offset + index)
            if not pill and (key := conversation.tool_at(row)) is not None:
                visible[key] = index
        selection = visible.get(self.surfaces.tool_follow.selected)
        if mark and selection is not None:
            body[selection] = Row(DisplayRole.SELECTION, body[selection][1])
        return visible

    def follow_group(self, key):
        conversation = self.transcript._conversation
        if conversation is None:
            return (key,)
        groups = tuple(ActivityGroup.decode(group) for group in self.surfaces.host_activity_groups)
        return conversation.follow_group(key, groups)

    def _project(
        self, width: int, offset: int, *, follow: bool, trace: bool, capacity: int,
        carded: frozenset[str] = frozenset(),
        expanded_auto_groups: frozenset[str] = frozenset(),
    ) -> int:
        journal = self.journal
        base_row, pill = self._pin_positions.base_row(offset)
        anchor = self.transcript.viewport_anchor(base_row) if not follow else None
        rows, _ = self.transcript.project(
            journal.timeline,
            self.commands,
            journal.panels,
            width,
            trace,
            follow,
            live_transcript=journal.live.transcript,
            grade_history=getattr(journal, "grade_history", None),
            activity_groups=self.surfaces.activity_groups,
            viewport_anchor=anchor,
            viewport_rows=capacity,
            carded=carded,
            consolidate_tools=True,
            expanded_auto_groups=expanded_auto_groups,
        )
        if self.transcript.retained:
            retain_rows()
        self.projected, self.group_rows, self._pin_positions = self.surfaces.pin_rows(
            rows,
            self.transcript.tool_rows,
            width,
            self.transcript.activity_group_rows,
            live_turns=journal.live.active,
            empty_pins=_EMPTY_PIN_POSITIONS,
        )
        if anchor is not None and (restored := self.transcript.viewport_offset(anchor)) is not None:
            return self._pin_positions.visible_row(restored, pill)
        return offset


_ANSWER_STYLES = frozenset({"core", "side"})


def answer_edge(rows, offset: int, answer: LatestAnswer, start: int, width: int) -> Row | None:
    """The pane's top row while the latest answer starts above it, else None (qva11, qva15).

    A side agent's name scrolled away with the answer's first row, so the edge names it (q6149c15 03D).
    """
    above = answer_rows_above(rows, offset, answer_start=start, style=answer.style)
    if not above:
        return None
    speaker = f" · {answer.speaker}" if answer.style == "side" else ""
    return Row("muted", fit_cells(f"↑ {above} lines{speaker}", width))


def cut_answer_edge(rows, offset: int, width: int) -> Row | None:
    """The same mark for an earlier answer, and for one still being written: neither is the latest answer.

    An answer's rows stand together, so the pane cuts one when its top row and the row above are both an answer's.
    """
    if rows[offset][0] not in _ANSWER_STYLES or rows[offset - 1][0] != rows[offset][0]:
        return None
    above = answer_rows_above(rows[: offset + 1], offset, style=rows[offset][0])
    return Row("muted", fit_cells(f"↑ {above} lines", width)) if above else None


def answer_rows_above(rows, offset: int, *, answer_start: int | None = None, style: str = "core") -> int:
    """The latest turn's rows hidden at the pane's top, or 0.

    One rule (qya15, qya23, qya31, qya35): the marker shows only while the first row of the latest
    answer is above the pane; N counts that turn's rows from the owner's prompt row through the row
    the marker covers (prompt, summary, tool, workflow and answer rows). No marker when the answer's
    first row is on screen, or when the pane sits above the turn's start.
    """
    prompt_end = next((index for index in range(len(rows) - 1, -1, -1) if rows[index][0] == "user"), None)
    if prompt_end is None:
        return 0
    prompt = prompt_end
    while prompt > 0 and rows[prompt - 1][0] == "user":
        prompt -= 1
    start = max(prompt_end + 1, answer_start or 0)
    answer = next((index for index in range(start, len(rows)) if rows[index][0] == style), None)
    if answer is None or answer >= offset or offset <= prompt:
        return 0
    return offset - prompt + 1
