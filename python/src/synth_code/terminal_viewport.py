"""Maintain transcript and side-panel row projections across terminal frames."""

from __future__ import annotations

import gc
from collections.abc import Sequence
from dataclasses import dataclass

from .activity_grouping import ActivityGroup
from .plugin_host import PinPositions
from .render_types import DisplayRole, Row
from .terminal_layout import TranscriptProjector, detail_rows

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


class TerminalViewport:
    def __init__(self, journal, commands, surfaces) -> None:
        self.journal = journal
        self.commands = commands
        self.surfaces = surfaces
        self.transcript = TranscriptProjector()
        self.projected: Sequence = []
        self.group_rows: dict[str, int] = {}
        self.side_rows: list = []
        self._pin_positions = PinPositions()
        self._transcript_key = None
        self._side_key = None

    @property
    def rewrapping(self) -> bool:
        return self.transcript.rewrapping

    def invalidate(self) -> None:
        self.transcript.invalidate()
        self._transcript_key = None

    def update(
        self, panes, capacity, offset, *, follow, trace, side_models,
        active_approval: str | None = None,
    ) -> int:
        journal, host = self.journal, self.surfaces.host
        panels = journal.panels
        expanded_auto = frozenset(self.surfaces.auto_group_expanded)
        transcript_key = (
            journal.cursor,
            journal.live_revision,
            host.generation,
            self.surfaces.agent_ui.revision,
            len(self.commands),
            tuple(panels.seen.items()),
            panes.core_width,
            trace,
            follow,
            # Scrolling toward stand-in rows brings them into render reach.
            None if follow else offset,
            capacity,
            active_approval,
            expanded_auto,
        )
        if transcript_key != self._transcript_key or self.rewrapping:
            offset = self._project(
                panes.core_width, offset, follow=follow, trace=trace, capacity=capacity,
                active_approval=active_approval, expanded_auto_groups=expanded_auto,
            )
            self._transcript_key = transcript_key
        side_key = (
            journal.cursor,
            journal.live_revision,
            journal.history_before,
            panels.group,
            panels.selected,
            panels.detail,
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
        details = detail_rows(overlay, shown, overlay_command, width)
        detail_offset = min(max(0, detail_offset), max(0, len(details) - capacity))
        if inspecting:
            body = details[detail_offset : detail_offset + capacity]
        else:
            body = self.projected[offset : offset + capacity]
            above = 0
            if not panel_open and capacity >= 3 and body and offset > 0:
                conversation = self.transcript._conversation
                answer = conversation.latest_answer_row() if conversation and not self.transcript._trace else None
                start = self._pin_positions.visible_row(answer) if answer is not None else None
                above = answer_rows_above(self.projected, offset, answer_start=start)
            if above:
                # qva11, qva15: the answer's start is above the pane; the top edge says so.
                body[0] = Row("muted", f"↑ {above} lines")
        groups = self.highlight_groups(body, offset) if not (inspecting or panel_open) else {}
        tools = self.select_visible_tools(body, offset, permitted=tool_selection_permitted)
        return VisibleTranscript(body, groups, tools, details, detail_offset)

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
            if style not in {"tool", "error"}:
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
        groups = tuple(ActivityGroup.decode(group) for group in self.surfaces.host.activity_groups)
        return conversation.follow_group(key, groups)

    def _project(
        self, width: int, offset: int, *, follow: bool, trace: bool, capacity: int,
        active_approval: str | None = None,
        expanded_auto_groups: frozenset[str] = frozenset(),
    ) -> int:
        journal, host = self.journal, self.surfaces.host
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
            activity_groups=self.surfaces.activity_groups,
            viewport_anchor=anchor,
            viewport_rows=capacity,
            active_approval=active_approval,
            consolidate_tools=True,
            expanded_auto_groups=expanded_auto_groups,
        )
        if self.transcript.retained:
            retain_rows()
        self.projected, self.group_rows, self._pin_positions = host.pin_rows(
            rows,
            self.transcript.tool_rows,
            width,
            self.transcript.activity_group_rows,
            live_turns=journal.live.active,
        )
        if anchor is not None and (restored := self.transcript.viewport_offset(anchor)) is not None:
            return self._pin_positions.visible_row(restored, pill)
        return offset


def answer_rows_above(rows, offset: int, *, answer_start: int | None = None) -> int:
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
    answer = next((index for index in range(start, len(rows)) if rows[index][0] == "core"), None)
    if answer is None or answer >= offset or offset <= prompt:
        return 0
    return offset - prompt + 1
