"""Maintain transcript and side-panel row projections across terminal frames."""

from __future__ import annotations

import gc
from collections.abc import Sequence

from .plugin_host import PinPositions
from .terminal_layout import TranscriptProjector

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


class TerminalViewport:
    def __init__(self, journal, commands, surfaces) -> None:
        self.journal = journal
        self.commands = commands
        self.surfaces = surfaces
        self.transcript = TranscriptProjector()
        self.projected: Sequence = []
        self.group_rows: dict[str, int] = {}
        self.side_rows: list = []
        self.summary = ""
        self._pin_positions = PinPositions()
        self._transcript_key = None
        self._side_key = None

    @property
    def rewrapping(self) -> bool:
        return self.transcript.rewrapping

    def invalidate(self) -> None:
        self.transcript.invalidate()
        self._transcript_key = None

    def update(self, panes, capacity, offset, *, follow, trace, side_binding) -> int:
        journal, host = self.journal, self.surfaces.host
        panels = journal.panels
        transcript_key = (
            journal.cursor,
            journal.live_revision,
            host.generation,
            len(self.commands),
            tuple(panels.seen.items()),
            panes.core_width,
            trace,
            follow,
            # Scrolling toward stand-in rows brings them into render reach.
            None if follow else offset,
            capacity,
        )
        if transcript_key != self._transcript_key or self.rewrapping:
            offset = self._project(panes.core_width, offset, follow=follow, trace=trace, capacity=capacity)
            self._transcript_key = transcript_key
        side_key = (
            journal.cursor,
            journal.live_revision,
            journal.history_before,
            panels.group,
            panels.selected,
            panels.detail,
            side_binding,
            panes.side_width,
            capacity,
        )
        if panels.group and side_key != self._side_key:
            self.side_rows = panels.rows(journal.timeline, panes.side_width, capacity, side_binding)
        self._side_key = side_key
        return offset

    def highlight_groups(self, body: list, offset: int) -> dict[str, int]:
        visible = {
            group: row - offset
            for group, row in self.group_rows.items()
            if offset <= row < offset + len(body)
        }
        selection = visible.get(self.surfaces.group_focus)
        if selection is not None:
            body[selection] = ("selection", body[selection][1])
        return visible

    def _project(self, width: int, offset: int, *, follow: bool, trace: bool, capacity: int) -> int:
        journal, host = self.journal, self.surfaces.host
        base_row, pill = self._pin_positions.base_row(offset)
        anchor = self.transcript.viewport_anchor(base_row) if not follow else None
        rows, self.summary = self.transcript.project(
            journal.timeline,
            self.commands,
            journal.panels,
            width,
            trace,
            follow,
            live_transcript=journal.live.transcript,
            activity_groups=host.activity_groups,
            viewport_anchor=anchor,
            viewport_rows=capacity,
        )
        if self.transcript.retained:
            retain_rows()
        self.projected, self.group_rows, self._pin_positions = host.pin_rows(
            rows,
            self.transcript.tool_rows,
            width,
            self.transcript.activity_group_rows,
        )
        if anchor is not None and (restored := self.transcript.viewport_offset(anchor)) is not None:
            return self._pin_positions.visible_row(restored, pill)
        return offset
