"""Geometry and semantic color for the terminal conversation."""

from __future__ import annotations

import curses
import os
import re
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING

from . import permission_mode, versioning
from .arrival import Arrival
from .cells import cell_width, fit_cells, in_screen_cells, sanitize_text
from .command_menu import Menu, menu_rows
from .edition import Edition, SubagentsPack, side_agents_available
from .image_preview import IMAGE_LABEL, preview_draft
from .labels import event_words
from .limits import LIMITS
from .math_macros import NO_MACROS
from .mention_completion import MENU_TITLE, PathChoice
from .paste_blob import display_draft
from .render_types import Attention, DisplayRole, PanelState, Row, Span
from .terminal_chrome import welcome_rows  # noqa: F401 - part of the layout API
from .terminal_palette import palette  # noqa: F401 - the terminal and the Econ panels read it through this module
from .transcript_wrap import wrap_line
from .turn_status import IDLE, NEEDS_YOU
from .view import (
    ComposerView,
    composer_view,
)

if TYPE_CHECKING:
    from .automation_view import AutomationsView
    from .inline_views import InlineViews
    from .math_macros import Scope
    from .result_cards import ResultCards


def header_version(*, development):
    release = versioning.HOST_RELEASE
    if not release:
        from importlib.metadata import PackageNotFoundError, version

        try:
            release = version("synth-code")
        except PackageNotFoundError:
            return "dev" if development else ""
    return f"dev{release}" if development else release


SPLIT_WIDTH = LIMITS.split_width


@dataclass(frozen=True)
class Panes:
    core_end: int
    side_start: int | None
    side_width: int
    capacity: int
    side_only: bool
    composer_padding: int
    composer: ComposerView
    thumbnail: tuple[tuple[int, ...], ...]

    @property
    def core_width(self):
        return max(1, self.core_end - 4)


def geometry(height, width, inspector=False, *, mounted=False, draft="", caret=0, state=None, preview_worker=None):
    wide = width >= SPLIT_WIDTH
    visible = inspector or (mounted and width >= 120)
    split = max(width * 62 // 100, width - 66) if wide and visible else width
    start = split + 1 if wide and visible else 0 if visible else None
    padding = int(height >= 14)
    capacity = max(1, height - 7 - 2 * padding)
    thumbnail = ()
    draft, caret = display_draft(draft, caret)
    if state is not None:
        draft, caret, thumbnail = preview_draft(
            draft, caret, state, min(LIMITS.composer_thumbnail_rows_max, capacity // 3), worker=preview_worker
        )
        capacity -= len(thumbnail)
    composer = composer_view(
        draft, caret, max(1, split - 4), max(1, min(LIMITS.composer_rows_max, height // 3, capacity))
    )
    return Panes(
        split,
        start,
        max(1, width - (start or 0) - 4),
        capacity - len(composer.lines) + 1,
        visible and not wide,
        padding,
        composer,
        thumbnail,
    )


_COUNT_TAIL = re.compile(r"( · \d+ of \d+| \(\d+ of \d+\))$")


def fit_status(text: str, room: int) -> str:
    """TEXT in ROOM cells, ending `…`; a trailing count (` · 1 of 3`) stays whole (qha43 cut `(1 of…`)."""
    if room <= 0:
        return ""
    if cell_width(text) <= room:
        return text
    tail = match.group(1) if (match := _COUNT_TAIL.search(text)) is not None else ""
    head_room = room - 1 - cell_width(tail)
    if not tail or head_room < 1:
        return fit_cells(text, room - 1).rstrip() + "…"
    return fit_cells(text[: -len(tail)], head_room).rstrip(" ·") + "…" + tail


def monitor_status(monitor):
    state = PanelState(monitor["state"])
    progress = ""
    agents = monitor["agents"]
    if agents:
        states = [PanelState(value) for value in agents.values()]
        stopped = states.count(PanelState.STOPPED)
        blocked = states.count(PanelState.BLOCKED)
        settled = states.count(PanelState.DONE) + stopped
        progress = f" · {settled}/{len(states)} settled"
        if blocked:
            progress += f" · {blocked} blocked"
        if stopped:
            progress += f" · {stopped} stopped"
        if blocked:
            state = PanelState.BLOCKED
        elif PanelState.UNKNOWN in states:
            state = PanelState.UNKNOWN
        elif PanelState.WAITING in states:
            state = PanelState.WAITING
        elif settled < len(states):
            state = PanelState.RUNNING
        else:
            state = PanelState.STOPPED if stopped else PanelState.DONE
    styles = {
        PanelState.RUNNING: "task-running",
        PanelState.WAITING: "muted",
        PanelState.DONE: "task-done",
        PanelState.BLOCKED: "task-failed",
        PanelState.STOPPED: "task-failed",
    }
    if state not in styles:
        return "State not known" + progress, "muted"
    return state.capitalize() + progress, styles[state]


def draw_workflow(put, row, col, width, workflow):
    status, style = monitor_status(workflow)
    label = f"Monitor · {status}"
    message = " · " + workflow["text"]
    remaining = width - len(label)
    if updated_at := workflow.get("updated_at"):
        clock = datetime.fromisoformat(updated_at).astimezone().strftime("%H:%M:%S")
        stamp = f"Updated {clock}"
        if remaining > len(stamp):
            remaining -= len(stamp) + 1
            put(row, col + width - len(stamp), stamp, len(stamp), "muted")
    fitted = fit_cells(message, remaining)
    if fitted != message and remaining > 3:
        fitted = fit_cells(message, remaining - 1).rstrip() + "…"
    put(row, col, label, width, style, curses.A_BOLD)
    if remaining > 3:
        put(row, col + len(label), fitted, remaining)


def side_footer_summary(summary: str, edition: Edition, pack: SubagentsPack = SubagentsPack.OFF) -> str:
    """The footer's side-agent summary and F2 hint; empty where there are no side agents.

    A public run with the subagents pack off is single-agent: no side agents or F2 panel, so
    its footer never names either.
    """
    return summary if side_agents_available(edition, pack) and not summary.startswith("0 ") else ""


def _paint_row(put, y, x, width, row: Row | tuple) -> None:
    raw_style, line = row
    style = DisplayRole(raw_style)
    if isinstance(line, str):
        put(y, x, line, width, style)
        if style in _CARD_BODY and line.startswith(_CARD_LEFT):
            # The outline is one colour whatever the line inside it means.
            for column in (x, x + cell_width(line) - 1):
                put(y, column, _CARD_LEFT.strip(), 1, DisplayRole.APPROVAL_ACTIONS)
        return
    end = x + width
    for segment in line:
        span = segment if isinstance(segment, Span) else Span(*segment)
        markup = span.style
        fitted = fit_cells(span.text, end - x)
        attributes = 0
        segment_style = style
        if markup:
            if markup.bold:
                attributes |= curses.A_BOLD
            if markup.italic:
                attributes |= getattr(curses, "A_ITALIC", curses.A_UNDERLINE)
            if markup.underline:
                attributes |= curses.A_UNDERLINE
            if style != "selection":
                if markup.meta.get("code"):
                    segment_style = "code"
                elif task_state := markup.meta.get("task_state"):
                    segment_style = task_state
                elif markup.dim:
                    segment_style = DisplayRole.MUTED
        put(y, x, fitted, end - x, segment_style, attributes)
        x += cell_width(fitted)
        if x >= end:
            break


@dataclass(frozen=True, slots=True)
class PaintFrame:
    size: tuple[int, int]
    ops: list[tuple[int, int, str, int]]
    cursor: tuple[int, int] | None
    inline_visible: bool
    linked_body: Sequence[Row]
    visible_tools: Mapping[tuple[str, str], int]
    skipped: int
    left: int
    core_width: int


def draw(screen, styles, *, cache=None, force=False, rex_tools=None, visible_tools=None,
         flush=None, **inputs):
    """Compose one complete frame before painting it and updating scoped tool links.

    `flush` presents the painted frame; the default is the synchronized-output bracket.
    """
    frame = compose_frame(
        screen.getmaxyx(), styles, visible_tools=visible_tools if rex_tools is not None else None, **inputs,
    )
    links = {2 + index - frame.skipped: tool for tool, index in frame.visible_tools.items()
             if 0 <= index - frame.skipped < len(frame.linked_body)}
    previous_links = cache.get("links", {}) if cache is not None else {}
    relink = {row for row in previous_links.keys() | links.keys() if previous_links.get(row) != links.get(row)}
    changed = _paint_rows(screen, frame.ops, frame.cursor, cache, force, frame.size, relink, flush=flush)
    if rex_tools is not None:
        rex_tools.paint(frame.linked_body, frame.visible_tools, skipped=frame.skipped, top=2,
                        left=frame.left, width=frame.core_width, force=False, repainted=changed, ops=frame.ops)
    if cache is not None:
        cache["links"] = links
    return frame.inline_visible


def compose_frame(
    size: tuple[int, int],
    styles,
    *,
    agent_binding,
    active_core_model="",
    status,
    draft,
    body,
    mode,
    hidden_badge="",
    version_label="",
    arrival: Arrival = Arrival.OPENED,
    panes,
    side,
    side_offset,
    summary,
    subagents="",
    subagents_attention=Attention.QUIET,
    recipient="",
    type_ahead=(),
    dock=(),
    footer=None,
    status_free=False,
    panel_title="Side agents",
    panel_group=None,
    roster=(),
    picker=(),
    workflow=None,
    choices=(),
    headings=MappingProxyType({}),
    completion_index=0,
    visible_tools=None,
    mounted_inline=(),
    disclosure_row=None,
    inspecting=False,
    panel_focused=False,
) -> PaintFrame:
    height, width = size
    ops: list[tuple[int, int, str, int]] = []

    def put(y, x, value, span, style="", attributes=0):
        if 0 <= y < height and 0 <= x < width - 1:
            row_margin = 2 if (y == height - 1 and width > 3) else 1
            max_span = max(0, min(span, width - x - row_margin))
            fitted = fit_cells(value, max_span)
            if fitted:
                ops.append((y, x, fitted, styles.get(style, 0) | attributes))

    padding = panes.composer_padding
    footer_row = height - 2
    composer_floor = 1 if height >= 3 else 0
    # Reserve header row 0 and at least one composer row before mounting a disclosure row.
    disclosure_lines = 1 if disclosure_row is not None and footer_row - composer_floor > 1 else 0
    box_end = max(composer_floor, footer_row - disclosure_lines)
    visible_composer = panes.composer.lines
    if len(visible_composer) + 2 * padding > box_end - composer_floor:
        padding = 0
        visible_composer = visible_composer[: max(0, box_end - composer_floor)]
    prompt = max(composer_floor, box_end - len(visible_composer) - padding)
    thumb_room = max(0, prompt - padding - composer_floor)
    visible_thumbnail = panes.thumbnail[:thumb_room]
    composer_top = prompt - padding - len(visible_thumbnail)
    # Typed-ahead prompts sit directly above the composer band (`type_ahead.py`); above them stand the
    # groups of what still runs (`terminal_standing.py`), and over those the `/context` dock.
    # Clamp stacked dock/type-ahead rows to rows >= 2 so tiny viewports never overwrite header row 0.
    band_room = max(0, composer_top - 2)
    visible_type_ahead = tuple(type_ahead)[-band_room:] if band_room else ()
    dock_room = max(0, band_room - len(visible_type_ahead))
    visible_dock = tuple(dock)[:dock_room]
    band_top = composer_top - len(visible_type_ahead) - len(visible_dock)
    status_row = band_top - 1 - bool(workflow)
    left = 2 if panes.core_end >= 20 else 0
    inset = max(0, left - 1)
    band_width = panes.core_end - inset - 1
    shaded = "user-turn" in styles
    room = max(0, band_top - 2)
    room = max(0, room - bool(workflow))
    menu = list(picker)
    if choices and room >= 2:
        title = MENU_TITLE if isinstance(choices[0][1], PathChoice) else "Commands"
        menu += menu_rows(Menu(tuple(choices), headings), completion_index, room - 1, panes.core_width, title)
    if len(menu) > room:
        selected = next(
            (index for index, (style, _) in enumerate(menu) if style == "selection"), 0
        )
        start = min(selected, len(menu) - room)
        menu = menu[start : start + room]
    menu_top = band_top - len(menu) - bool(workflow)
    inline_visible = False
    if mounted_inline and not (menu or panes.side_only):
        exclusive_bottom = status_row
        first_row = exclusive_bottom - len(mounted_inline)
        if first_row >= 2:
            inline_visible = True
            for row, content in enumerate(mounted_inline, first_row):
                if inspecting and content[0] == "approval-actions":
                    paused = "Esc back · keys paused"
                    if panes.core_width >= _CARD_CHROME + LIMITS.approval_hash_chars_shown:
                        paused = _frame_border_row(_CARD_BOTTOM_LEFT, paused, _CARD_BOTTOM_RIGHT, panes.core_width)
                    content = Row("approval-actions", paused)
                _paint_row(put, row, left, panes.core_width, content)
    untrimmed = len(body)
    if menu or workflow:
        # One space line between the text and the menu.
        body_room = max(0, menu_top - 2 - bool(menu))
        body = body[-body_room:] if body_room else []
    body_limit = 0
    if not panes.side_only:
        brand = "◆ synth code"
        if inspecting and panes.core_width < 18 + cell_width(version_label) + cell_width(mode):
            version_label = ""
            if panes.core_width < 15 + cell_width(mode):
                brand = "◆"
        elif cell_width(version_label) > panes.core_width - 15:
            version_label = version_label.split(" · ")[0]
        put(0, left, brand, panes.core_width, "brand")
        start = cell_width(brand) + 3
        put(0, left + start, version_label, panes.core_width - start, "muted")
        mode_start = start + (cell_width(version_label) + 3 if version_label else 0)
        attached = arrival.value if arrival is Arrival.ATTACHED else ""
        if inspecting and cell_width(f"{attached} · {mode}") > panes.core_width - mode_start:
            attached = ""
        header_mode = " · ".join(part for part in (attached, mode, hidden_badge) if part)
        put(0, left + mode_start, header_mode, panes.core_width - mode_start, "muted")
        capacity = panes.capacity + (idle_status_rows(height) if status_free else 0)
        body_limit = min(capacity, max(0, status_row - 1 - (not status_free)), max(0, band_top - 2))
        for i, content in enumerate(body[:body_limit]):
            row = 2 + i
            style, line = content
            if style in {"agent-notice", "agent-warning"}:
                put(row, inset, " " * min(band_width, LIMITS.transcript_width + 2), band_width, style)
            _paint_row(put, row, left, panes.core_width, content)
    if panes.side_start is not None:
        x = panes.side_start + 2
        put(0, x, panel_title, panes.side_width, "muted")  # The rows below it speak; it is not pressed.
        # Anchor the live roster above the footer independently of Glyph's height.
        # Leave at least one view row on short terminals.
        roster_room = max(0, footer_row - 5)
        visible_roster = roster[:roster_room]
        if len(roster) > roster_room and visible_roster:
            visible_roster = (*visible_roster[:-1], ("muted", f"+{len(roster) - roster_room + 1} more"))
        side_capacity = panes.capacity
        if visible_roster:
            roster_top = footer_row - len(visible_roster) - 1
            side_capacity = min(side_capacity, roster_top - 3)
            put(roster_top, x, "Side agents", panes.side_width, "muted")
            for i, content in enumerate(visible_roster, roster_top + 1):
                _paint_row(put, i, x, panes.side_width, content)
        # The shortest terminal has no blank line under the title: the message box would cover the only row.
        first = 1 if panes.side_only and composer_top <= 2 else 2
        side_bound = composer_top if panes.side_only else footer_row
        side_capacity = max(0, min(side_capacity, side_bound - first))
        page = side_page(side, side_offset, side_capacity)
        for i, content in enumerate(page):
            _paint_row(put, first + i, x, panes.side_width, content)
        if panel_group is not None and _is_listed(
            summary, page, from_top=panel_group == "side" and side_offset == 0,
        ):
            summary = ""  # The open list says it.
        if not panes.side_only:
            for y in range(height - 1):
                put(y, panes.core_end, "│", 1, "muted")

    # The core composer keeps its position through scrolling, resizing and inspector toggles.
    spinner = footer.status.work_frame(footer.now) if footer is not None else ""
    if spinner and not menu and not recipient and status_row >= 2 and not panes.side_only:
        put(status_row, left, spinner, 1, "brand")
        room = max(0, panes.core_width - 2)
        put(status_row, left + 2, footer.status.working_label(footer.now, room), room, "muted")
        # Keep the original footer clock running, but display the phase only once.
        footer = replace(footer, status=IDLE)
    elif recipient and not menu and status_row >= 2:
        put(status_row, left, recipient, panes.core_width, "muted")
    elif not padding and not shaded and not menu and not workflow and status_row >= 1:
        put(status_row, 0, "─" * panes.core_end, panes.core_end, "muted")
    for row, (style, text) in enumerate(menu, menu_top):
        put(row, left, text.ljust(panes.core_width), panes.core_width, style)
    if workflow and band_top >= 2:
        draw_workflow(put, band_top - 1, left, panes.core_width, workflow)
    for row, line in enumerate(visible_dock, band_top):
        x = left
        for segment in line:
            room = panes.core_width - (x - left)
            if room <= 0:
                break
            put(row, x, segment.text, room, segment.style, curses.A_BOLD if segment.bold else 0)
            x += cell_width(fit_cells(segment.text, room))
    for row, (style, label) in enumerate(visible_type_ahead, band_top + len(visible_dock)):
        put(row, left, label, panes.core_width, style)
    prompt_style = "" if draft else "muted"
    if padding:
        for row in (composer_top, box_end - 1):
            put(row, left, "─" * panes.core_width, panes.core_width, "muted")
    for row, pixels in enumerate(visible_thumbnail, composer_top + padding):
        for col, shade in enumerate(pixels[: panes.core_width]):
            style = f"image-{shade}"
            glyph = " " if style in styles else "█▓▒░ "[shade * 5 // 24]
            put(row, left + col, glyph, 1, style if style in styles else prompt_style)
    for row, line in enumerate(visible_composer, prompt):
        put(row, left, line, panes.core_width, prompt_style)
        before, label, _ = line.partition(IMAGE_LABEL)
        if label and "image-label" in styles:
            indent = cell_width(before)
            put(
                row,
                left + indent,
                label,
                panes.core_width - indent,
                "image-label",
                curses.A_BOLD,
            )
    if disclosure_lines and disclosure_row is not None:
        d_style, d_text = disclosure_row
        put(footer_row - 1, left, d_text, panes.core_width, d_style)
    _compose_footer(
        put, height, width, left, panes, panel_group, status, agent_binding,
        active_core_model, summary, footer, subagents, subagents_attention,
    )
    row, column = panes.composer.cursor
    # An open picker takes the keys: a cursor in the message box would say that the box does.
    cursor_pos = (
        (prompt + row, min(width - 2, left + column))
        if visible_composer
        and 0 <= row < len(visible_composer)
        and width > 1
        and not (picker or inspecting or panel_focused)
        else None
    )
    return PaintFrame(
        size, ops, cursor_pos, inline_visible, body[:body_limit] if not panes.side_only else (),
        visible_tools or {}, untrimmed - len(body), left, panes.core_width,
    )


def _compose_footer(
    put, height, width, left, panes, panel_group, status, agent_binding,
    active_core_model, summary, footer, subagents, subagents_attention=Attention.QUIET,
):
    footer_row = height - 2
    # The model row says who works beside Core too, unless the subagents have its end or both do not fit whole.
    beside = footer.fit(width - 2 - left) if footer is not None and footer.model else ""
    on_model_row = (
        bool(summary and beside) and not subagents
        and left + cell_width(f"{beside} · {summary} · F2") <= width - 2
    )
    summary_row = height - 1 if on_model_row else footer_row
    if panes.side_start is not None and len(summary) + 15 > panes.side_width and " · " in summary:
        # Beside an open list only the count and the state fit: "3 side agents · Sign in required".
        count, *said = summary.split(" · ")
        summary = " · ".join((count, *[part for part in said if not part.startswith("/")][-1:]))
    # `status` is a notice slot and `recipient` the live turn line; they are separate typed
    # parts. The turn's own state (e.g. "Stopping…") reaches the screen only through
    # `recipient` and the typed `Footer.status`, never through `status`
    # (`LiveTurns.request_cancel` returns no notice), so nothing here dedupes by text.
    if footer is not None and footer.model:
        # The run detail row already owns the Core model and effort.
        active_core_model = agent_binding = ""
    footer_status = status
    primary_status = footer_status or agent_binding
    if active_core_model:
        primary_status = active_core_model + (f" · {footer_status}" if footer_status else "")

    right_edge = width - 2
    footer_gap = len(" · ")
    footer_min = min(LIMITS.footer_status_min_cells, right_edge // 2)
    status_floor = LIMITS.footer_status_floor_cells
    summary_floor = LIMITS.footer_summary_min_cells
    available_gap = right_edge - left - status_floor - summary_floor
    # Keep the notice's visible prefix when ellipsizing. If both fields already fit,
    # the ellipsis can take one cell from the decorative gap.
    if (
        summary
        and available_gap >= footer_gap
        and cell_width(sanitize_text(footer_status)) > status_floor
    ):
        status_floor += 1
        footer_gap = min(footer_gap, available_gap - 1)
    summary_spare = right_edge - left - footer_gap - summary_floor
    footer_min = min(footer_min, max(summary_spare, status_floor))
    footer_min = cell_width(fit_cells(beside if on_model_row else primary_status, footer_min))
    summary_room = right_edge - left - footer_min - footer_gap
    if (need := side_need(summary)) and summary_room < cell_width(need):
        # The need is never cut: the status beside it takes what is left.
        footer_gap = 0
        summary_room = right_edge - left
    label = side_footer_cell(summary, summary_room) if summary_room >= summary_floor else ""
    label_cells = cell_width(label)
    shortcut = " · F2"
    if width < 22 or not label or label_cells + len(shortcut) > summary_room:
        shortcut = ""
    summary_start = right_edge - label_cells - len(shortcut)
    footer_end = summary_start - (footer_gap or len(" · ")) if label and not on_model_row else width - 1
    footer_room = min(panes.core_end, footer_end) - left
    if not footer_gap and footer_room < min(LIMITS.footer_status_floor_cells, cell_width(sanitize_text(primary_status))):
        footer_room = 0
    if active_core_model and footer_status:
        full_footer_cells = cell_width(sanitize_text(primary_status))
        if full_footer_cells > footer_room:
            primary_status = footer_status
    if footer_status and footer_room > 0 and cell_width(sanitize_text(primary_status)) > footer_room:
        primary_status = fit_status(sanitize_text(primary_status), footer_room)
    put(
        footer_row,
        left,
        primary_status,
        footer_room,
        "status" if status or active_core_model else "muted",
    )
    if label:
        # A bare count is background; a failure or a finding is news.
        put(summary_row, summary_start, label, label_cells, "side" if " · " in summary else "muted")
        put(summary_row, summary_start + label_cells, shortcut, len(shortcut), "muted")

    side_detail = subagent_footer_cell(subagents, width // 2 - 2) if subagents and width >= 22 else ""
    side_cells = cell_width(side_detail)
    detail_room = (summary_start - footer_gap if label and on_model_row else right_edge) - left
    if side_cells and detail_room - side_cells - footer_gap >= LIMITS.footer_status_floor_cells:
        # The subagent count outranks model and effort: the run detail drops whole segments first.
        detail_room -= side_cells + footer_gap
    run_detail = footer.fit(detail_room) if footer is not None else ""
    put(height - 1, left, run_detail, width - left - 2, "muted")
    if not (side_detail or on_model_row or panel_group or status or run_detail.startswith(NEEDS_YOU)):
        for hint in ("/ commands    Ctrl+O receipts", "Ctrl+O receipts"):
            if cell_width(run_detail) + len(hint) + 3 <= detail_room:
                put(height - 1, right_edge - len(hint), hint, len(hint), "muted")
                break
    if run_detail.startswith(NEEDS_YOU):
        put(height - 1, left, NEEDS_YOU, len(NEEDS_YOU), "needs-you")
    if side_detail and (
        not run_detail or left + cell_width(run_detail) + footer_gap <= right_edge - side_cells
    ):
        put(height - 1, right_edge - side_cells, side_detail, side_cells, subagents_attention.value)


def side_need(summary: str) -> str:
    """What the side agents need from the person: `Sign in required`, `2 blocked`. A finding is news, not a need."""
    said = [part for part in summary.split(" · ")[1:] if not part.startswith("/")]
    return "" if not said or "finding" in said[-1] else said[-1]


def side_footer_cell(summary: str, room: int) -> str:
    """The side agents' summary in ROOM cells, in whole parts.

    For a need the count goes first, then the command, then the name. For news the count is what stays.
    """
    count, *said = summary.split(" · ")
    if need := side_need(summary):
        shorter = (said, [part for part in said if not part.startswith("/")], [need], [count])
    else:
        shorter = ([count, *said[-1:]], [count])
    for parts in ([count, *said], *shorter):
        if cell_width(label := " · ".join(parts)) <= room:
            return label
    return fit_cells(count, room).rstrip()


def _is_listed(summary: str, page: Sequence[Row], *, from_top: bool) -> bool:
    """Whether the open panel already says what the footer would. A list has those who need the person at its top."""
    need = side_need(summary)
    if not need or (from_top and need[0].isdigit()):
        return True
    return any(need in _row_text(line) for _, line in page)


def subagent_footer_cell(summary: str, room: int) -> str:
    """`Subagents · 1 done · F3`, or `1 done · F3` when that does not fit: a count never loses its
    state (qya23 05B at 42 columns: `Subagents · 1 · F3`)."""
    short = summary.removeprefix("Subagents · ")
    states = short.split(" · ")
    # Many states do not fit side by side. The first ones ask for the most, so they stay and the last ones go.
    fewer = (" · ".join(states[:count]) + " …" for count in range(len(states) - 1, 0, -1))
    for label in (summary, short, *fewer):
        if cell_width(f"{label} · F3") <= room:
            return f"{label} · F3"
    return "F3"


def _paint_rows(screen, ops, cursor, cache, force, size, relink=(), *, flush=None):
    """Retain ordered spans per physical row, including overlapping side panes."""
    rows = {}
    for y, x, text, attr in ops:
        rows.setdefault(y, []).append((x, text, attr))
    full = cache is None or force or cache.get("size") != size
    if full:
        screen.erase()
        if cache is not None:
            screen.clearok(True)
        changed = rows
    else:
        previous = cache["rows"]
        changed = sorted(y for y in rows.keys() | previous.keys() if y in relink or rows.get(y) != previous.get(y))
        if not changed and cursor == cache["cursor"]:
            return ()
    for y in changed:
        if not full:
            screen.move(y, 0)
            screen.clrtoeol()
        for x, text, attr in rows.get(y, ()):
            screen.addstr(y, x, in_screen_cells(text), attr)
    if cursor is not None:
        screen.move(*cursor)
    if (cursor is None) != (cache is not None and cache.get("cursor", ()) is None):
        with suppress(curses.error):  # A terminal without a hidden cursor keeps it shown.
            curses.curs_set(cursor is not None)
    screen.noutrefresh()
    (flush or _synchronized_update)()
    if cache is not None:
        cache.update(size=size, rows=rows, cursor=cursor)
    return changed


# DEC private mode 2026: the terminal shows the frame only once it is complete,
# so a repaint (including a resize's full clear) never appears half drawn.
# Terminals without support ignore the mode.
SYNC_BEGIN = b"\x1b[?2026h"
SYNC_END = b"\x1b[?2026l"


def _synchronized_update():
    """Flush the pending curses frame inside one synchronized-output bracket."""
    output = sys.stdout.fileno()
    os.write(output, SYNC_BEGIN)
    try:
        curses.doupdate()
    finally:
        os.write(output, SYNC_END)


@dataclass(frozen=True, slots=True)
class ViewWindow:
    """Where the transcript view sits after new rows arrive (SYN-6450)."""

    offset: int
    follow: bool
    # Rows below the view's bottom edge; the "↓ N new" count while scrolled up.
    below: int
    capacity: int = 0

    def new_rows_indicator(self, seen: int | None = None) -> str:
        """`↓ N new`: rows below the view the owner has not had on screen (qva11, qva15: it counted
        rows already read before scrolling up). SEEN is the furthest row count shown at the bottom."""
        if self.follow or not self.below:
            return ""
        total = self.offset + self.capacity + self.below
        new = self.below if seen is None else max(0, min(self.below, total - seen))
        # Rows below that were read before: a plain count, matching the top edge's `↑ N lines`.
        return f"↓ {new} new" if new else f"↓ {self.below} lines"

    def seen_through(self, seen: int) -> int:
        """The furthest row (exclusive) this view has shown, for `new_rows_indicator`."""
        return max(seen, self.offset + self.capacity)


@dataclass
class SeenRows:
    """What the transcript view has shown, so `↓ N new` names only rows from journal events that
    arrived after the view last showed its bottom (qya39 09B: a re-layout that added one row while
    paging up read `↓ 1 new` with nothing journaled since)."""

    rows: int = 0
    cursor: int = -1

    def observe(self, window: ViewWindow, row_count: int, cursor: int) -> None:
        if window.below == 0:
            self.rows, self.cursor = row_count, cursor
        else:
            self.rows = window.seen_through(min(self.rows, row_count))

    def indicator(self, window: ViewWindow, cursor: int) -> str:
        if cursor <= self.cursor:
            return window.new_rows_indicator(window.offset + window.capacity + window.below)
        return window.new_rows_indicator(self.rows)


_ROOMY_HEIGHT = 30


def idle_status_rows(height: int) -> int:
    """How many rows an idle status row gives the transcript: itself, and in a short terminal the gap
    above it too, which otherwise keeps the end of a reply off the shaded composer."""
    return 1 if height >= _ROOMY_HEIGHT else 2


def status_row_free(*, shaded: bool, working: bool, recipient: bool, workflow: bool, inline: bool) -> bool:
    """qra51: an idle shaded status row left 3 blank rows above the composer while rows scrolled off the top."""
    return shaded and not (working or recipient or workflow or inline)


def follow_window(row_count: int, capacity: int, offset: int, *, follow: bool) -> ViewWindow:
    """Auto-follow only at the bottom; a scrolled-up view keeps its top row as rows append."""
    end = max(0, row_count - capacity)
    top = end if follow else min(max(0, offset), end)
    return ViewWindow(top, follow, max(0, row_count - capacity - top), capacity)


def scroll(offset, rows, capacity, step):
    return max(0, min(len(rows) - capacity, offset + step))


def move_panel(panels, rows, capacity, step):
    if panels.detail:
        panels.offset = scroll(panels.offset, rows, capacity, step)
    else:
        panels.move(step)


_RULE_CHARS = frozenset("-─━═")


def _overlay_pieces(line: str, width: int) -> list[str]:
    """Wrap one overlay line at its words; a divider (only rule characters) is cut to the width."""
    if line and set(line) <= _RULE_CHARS:
        return [line[: max(1, width)]]
    if width < 1:
        return [""]
    return wrap_line(sanitize_text(line), width) or [""]


def overlay_rows(text, width):
    return [
        Row("detail", piece)
        for line in text.splitlines()
        for piece in _overlay_pieces(line, width)
    ]


TRANSCRIPT_WIDTH = LIMITS.transcript_width
# Blocks re-wrapped per frame after a width change while the view follows the bottom.
# Newest first, so the visible tail is exact on the first frame; the rest catch up.
REWRAP_BLOCKS_PER_FRAME = LIMITS.rewrap_blocks_per_frame


class TranscriptProjector:
    """Owns the transcript projection across frames and folds only new journal events.

    The journal is append-only, so new events extend the fold. Local terminal
    commands are rare and mutable (a picker records its outcome later), so a
    change to them, or `invalidate()`, rebuilds the projection from the start.
    """

    def __init__(self, rewrap_blocks: int | None = REWRAP_BLOCKS_PER_FRAME) -> None:
        self._rewrap_blocks = rewrap_blocks
        self._timeline: list | None = None
        self._grade_history = None
        self._fed = 0
        self._commands_fed = -1
        self._conversation = None
        self._manuscript = NO_MACROS
        self._inline: InlineViews = {}
        self._results: ResultCards = {}
        self._queued: frozenset[str] = frozenset()
        self._automations: tuple[AutomationsView, int] | None = None
        self._summary = None
        self._summary_fed = 0
        self._trace_rows: list[Row] = []
        self._trace_anchors: dict[int, tuple[int, int]] = {}
        self._trace = False
        self.tool_rows: Mapping[tuple[str, str], int] = {}
        self.activity_group_rows: dict[str, int] = {}
        self._block_rows: Mapping[int, tuple[int, int]] = {}

    def viewport_anchor(self, offset: int) -> tuple[int, int] | None:
        if self._conversation is not None and not self._trace:
            return self._conversation.viewport_anchor(offset)
        if self._trace and self._trace_rows and offset >= 0:
            index = min(offset, len(self._trace_rows) - 1)
            return self._timeline[index]["seq"], 0
        return None

    def viewport_offset(self, anchor: tuple[int, int]) -> int | None:
        sequence, relative = anchor
        span = self._block_rows.get(sequence)
        if span is None:
            return None
        start, stop = span
        return min(start + relative, stop - 1)

    def invalidate(self) -> None:
        self._timeline = None

    def hold_manuscript(self, scope: Scope) -> None:
        """The macros of the project's manuscript, for every formula of the transcript."""
        self._manuscript = scope
        if self._conversation is not None:
            self._conversation.hold_manuscript(scope)

    def hold_automations(self, view: AutomationsView, through: int) -> bool:
        """The list of automations as it was read after the event THROUGH. True when a card in the talk changes."""
        self._automations = view, through
        return self._conversation is not None and self._conversation.hold_automations(view, through)

    def hold_queued(self, queued: frozenset[str]) -> bool:
        """The messages that wait above the message box. True when that changes what the talk shows."""
        changed, self._queued = queued != self._queued, queued
        if self._conversation is not None:
            self._conversation.hold_queued(queued)
        return changed

    def hold_inline(self, views: InlineViews) -> None:
        """The live views of the conversation, as the runtime last told them."""
        self._inline = views
        if self._conversation is not None:
            self._conversation.hold_inline(views)

    def hold_results(self, cards: ResultCards | None) -> None:
        """The cards of connected tools as the runtime last told them; None when only the clocks moved."""
        ticked = cards is None
        self._results = self._results if cards is None else cards
        if self._conversation is not None:
            self._conversation.hold_results(self._results, ticked=ticked)

    def running_words(self, turn: str) -> str:
        return self._conversation.running_words(turn) if self._conversation is not None else ""

    @property
    def rewrapping(self) -> bool:
        """True while a width change is still being applied to older blocks."""
        return self._conversation is not None and self._conversation.rewrapping

    @property
    def retained(self) -> bool:
        """True when the last projection rendered old rows that later frames keep."""
        return not self._trace and self._conversation is not None and self._conversation.retained

    def project(
        self, timeline, commands, panels, content_width, trace, follow=True,
        *, live_transcript=None, grade_history=None, activity_groups=(), viewport_anchor=None, viewport_rows=None,
        carded: frozenset[str] = frozenset(), consolidate_tools: bool = False,
        expanded_auto_groups: frozenset[str] = frozenset(),
    ):
        from heapq import merge

        from .activity_grouping import ActivityGroup
        from .conversation import ConversationProjection
        from .side_panel import SideSummary
        from .transcript_rows import RowPrefix
        from .view import label

        rebuild = (
            self._timeline is not timeline
            or self._grade_history is not grade_history
            or self._commands_fed != len(commands)
            or len(timeline) < self._fed
        )
        if rebuild:
            self._timeline = timeline
            self._grade_history = grade_history
            self._commands_fed = len(commands)
            self._conversation = ConversationProjection(
                core_only=True, prose_width=TRANSCRIPT_WIDTH, grade_history=grade_history,
                stream_anchors=live_transcript.stream_anchors if live_transcript is not None else None,
            )
            self._conversation.hold_manuscript(self._manuscript)
            self._conversation.hold_inline(self._inline)
            self._conversation.hold_results(self._results)
            self._conversation.hold_queued(self._queued)
            if self._automations is not None:
                self._conversation.hold_automations(*self._automations)
            for event in merge(timeline, commands, key=lambda event: event["seq"]):
                self._conversation.observe(event)
            self._fed = len(timeline)
            self._summary = SideSummary()
            self._summary_fed = 0
            self._trace_rows = []
            self._trace_anchors = {}
        else:
            for event in timeline[self._fed :]:
                self._conversation.observe(event)
            self._fed = len(timeline)
        for event in timeline[self._summary_fed :]:
            self._summary.observe(event)
        self._summary_fed = len(timeline)
        self._trace = trace
        if trace:
            start = len(self._trace_rows)
            for index, event in enumerate(timeline[start:], start):
                sequence, kind = event["seq"], event["kind"]
                self._trace_rows.append(Row("detail", f"{sequence:>4}  {event_words(kind).capitalize()}  {label(event)}"))
                self._trace_anchors[sequence] = (index, index + 1)
            projected = RowPrefix(self._trace_rows)
            self.tool_rows = {}
            self.activity_group_rows = {}
            self._block_rows = self._trace_anchors
        else:
            projected = self._conversation.rows(
                content_width, self._rewrap_blocks, live_transcript=live_transcript,
                activity_groups=tuple(ActivityGroup.decode(group) for group in activity_groups),
                rewrap_from=viewport_anchor[0] if viewport_anchor is not None and not follow else None,
                viewport_rows=viewport_rows,
                carded=carded,
                consolidate_tools=consolidate_tools,
                expanded_auto_groups=expanded_auto_groups,
            )
            self.tool_rows = self._conversation.tool_rows
            self.activity_group_rows = self._conversation.activity_group_rows
            self._block_rows = self._conversation.block_rows
        summary = self._summary.text
        # A finding this view has painted inline (`Manager → Core ›`, or Core's later reply) is read.
        if not trace:
            self._conversation.inline_reads.mark(panels)
        unread = [agent.name for key, agent in panels.agents.items() if panels.unread(key)]
        if unread:
            summary += " · " + (
                unread[0] + " · new finding"
                if len(unread) == 1
                else f"{len(unread)} with findings"
            )
        return projected, summary


def project_transcript(timeline, commands, panels, content_width, trace):
    """Project once without keeping state; the terminal uses TranscriptProjector."""
    return TranscriptProjector().project(timeline, commands, panels, content_width, trace)


def side_offset(rows, offset: int, capacity: int, *, detail: bool) -> int:
    """Where the side pane starts: a detail keeps the owner's scroll, a list shows its selected row (`›`).

    CAPACITY is what `side_page` paints, never the transcript's room: the two differ by the rows an
    idle status or an inline panel takes, and the end of a detail could not be reached.
    """
    if not detail:
        chosen = next((index for index, (_, line) in enumerate(rows) if _row_text(line).startswith("›")), 0)
        if capacity < 3:
            return chosen  # No room for a marker: the first row is the selected one.
        # `side_page` marks its first and last row; the lines under the selected one belong to it.
        offset = min(max(offset, chosen + 5 - capacity), max(0, chosen - 1))
    return max(0, min(offset, len(rows) - capacity))


def _row_text(line) -> str:
    return line if isinstance(line, str) else "".join(part[0] for part in line)


def side_page(rows, offset: int, capacity: int) -> list:
    """The side pane's rows from `offset`, with the Rune desk's scroll markers.

    Rows scrolled off the top leave `↑ N rows above`; rows below the pane leave
    `… N more rows` (qft23: `0 automations` vanished at 42 columns with no sign).
    """
    page = list(rows[offset : offset + capacity])
    if capacity < 3 or not page:
        return page
    if offset > 0:
        page[0] = ("muted", f"↑ {offset + 1} rows above")
    below = len(rows) - (offset + capacity)
    if below > 0:
        page[-1] = ("muted", f"… {below + 1} more rows")
    return page


def detail_rows(overlay, shown, overlay_command, content_width):
    from .view import detail

    visible = (
        overlay_rows(overlay, content_width)
        if overlay
        else [Row("detail", line) for line in detail(shown, content_width)]
        if shown
        else []
    )
    if (overlay or shown) and overlay_command:
        visible[:0] = [
            Row("user", row.content)
            for row in overlay_rows("You › " + overlay_command, content_width)
        ] + [Row("blank", "")]
    return visible


_LEAVE = "Esc close"


def page_rows(rows: list[Row], width: int) -> list[Row]:
    """A page that stands in place of the conversation, with the key that leaves it unless the page names it."""
    said = [words for _, content in rows if (words := _row_text(content).strip())]
    if not said or "Esc" in said[-1]:
        return rows
    return [*rows, Row("blank", ""), Row("muted", fit_cells(_LEAVE, width))]


def page_window(rows: list[Row], offset: int, capacity: int, width: int) -> list[Row]:
    """The part of a page on the screen. A page that goes on says so on its last row."""
    body, below = rows[offset : offset + capacity], len(rows) - offset - capacity
    if below > 0 and capacity >= 3:
        body[-1] = Row("muted", fit_cells(f"↓ {below + 1} more lines · {_LEAVE}", width))
    return body


def account_rows(lines, width):
    return [
        Row("selection" if line.startswith("› ") else "detail", row.content)
        for line in lines
        for row in overlay_rows(line, width)
    ]


def permission_rows(profile, selected, modes, *, auto_allow: bool = False, auto_allow_offered: bool = False):
    current = permission_mode.current(profile)
    rows = [Row("brand", "Workspace permissions")] + [
        Row(
            "selection" if index == selected else "detail",
            mode.label + (" (current)" if (not auto_allow and mode is current) else ""),
        )
        for index, mode in enumerate(modes)
    ]
    if auto_allow_offered:
        rows.append(
            Row(
                "selection" if selected == len(modes) else "detail",
                "Auto-allow · Auto-approve all requests (testing)" + (" (current)" if auto_allow else ""),
            )
        )
    return rows


_CARD_BODY = frozenset({
    DisplayRole.APPROVAL_CARD, DisplayRole.APPROVAL_META, DisplayRole.APPROVAL_ADD, DisplayRole.APPROVAL_DEL,
})
_CARD_LEFT = "│ "
_CARD_RIGHT = " │"
_CARD_TOP_LEFT = "╭─ "
_CARD_TOP_RIGHT = "╮"
_CARD_BOTTOM_LEFT = "╰─ "
_CARD_BOTTOM_RIGHT = "╯"
_CARD_CHROME = len(_CARD_LEFT) + len(_CARD_RIGHT)


def _frame_border_row(left: str, text: str, right: str, width: int) -> str:
    """Place `text` inside a single-line rounded border of exact cell width `width`."""
    room = width - cell_width(left) - cell_width(right)
    if not text:
        return f"{left.rstrip()}{'─' * (room + 1)}{right}"
    if room <= 0:
        return fit_cells(left + text + right, width)
    clipped = text if cell_width(text) <= room else fit_cells(text, room - 1) + "…"
    fill = room - cell_width(clipped)
    if fill >= len(" ─"):
        return f"{left}{clipped} {'─' * (fill - 1)}{right}"
    return f"{left}{clipped}{' ' * fill}{right}"


def _action_row(line: str, said: str, keys: str) -> Row:
    """The card's last row SAID in its frame: the keys that decide stand out, the others are quiet."""
    if not keys or not said.startswith(keys):
        return Row("approval-actions", line)
    from rich.segment import Segment
    from rich.style import Style

    before, _, after = line.partition(said)
    others = Segment(said[len(keys):], Style(meta={"task_state": "muted"}))
    return Row("approval-actions", (Segment(before), Segment(keys, Style(bold=True)), others, Segment(after)))


def _frame_body_row(text: str, inner_width: int) -> str:
    pad = max(0, inner_width - cell_width(text))
    return f"{_CARD_LEFT}{text}{' ' * pad}{_CARD_RIGHT}"


def _approval_body_role(line: str) -> str:
    if line.startswith("… "):
        return "approval-meta"
    if line.startswith("+") and not line.startswith("+++"):
        return "approval-add"
    if line.startswith("-") and not line.startswith("---"):
        return "approval-del"
    return "approval-card"


def approval_rows(queue, width: int, capacity: int, *, draft_active: bool = False) -> list[Row]:
    """The focused approval card, one box above the composer."""
    card_height = min(capacity, max(LIMITS.approval_card_rows_min, capacity * 2 // 3))
    framed = width >= _CARD_CHROME + LIMITS.approval_hash_chars_shown
    inner_width = width - _CARD_CHROME if framed else width
    rows = queue.render(inner_width, card_height, draft_active=draft_active)
    if not rows:
        return []
    last = len(rows) - 1
    styled: list[Row] = []
    for index, row in enumerate(rows):
        if index == 0:
            content = _frame_border_row(_CARD_TOP_LEFT, row, _CARD_TOP_RIGHT, width) if framed else row
            styled.append(Row("approval-header", content))
        elif index == last:
            content = _frame_border_row(_CARD_BOTTOM_LEFT, row, _CARD_BOTTOM_RIGHT, width) if framed else row
            styled.append(_action_row(content, row, queue.keys))
        else:
            content = _frame_body_row(row, inner_width) if framed else row
            role = "approval-meta" if queue.grants_row and index == last - 1 else _approval_body_role(row)
            styled.append(Row(role, content))
    return styled
