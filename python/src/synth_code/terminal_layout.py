"""Geometry and semantic color for the terminal conversation."""

from __future__ import annotations

import curses
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version

from . import permission_mode
from .cells import cell_width, fit_cells, sanitize_text, wrap_cells
from .edition import Edition, SubagentsPack, side_agents_available
from .image_preview import IMAGE_LABEL, preview_draft
from .limits import LIMITS
from .mention_completion import MENU_TITLE, PathChoice
from .paste_blob import display_draft
from .render_types import DisplayRole, PanelState, Row, Span
from .turn_status import IDLE
from .view import (
    ComposerView,
    composer_view,
)


def header_version(*, development):
    try:
        release = version("synth-code")
    except PackageNotFoundError:
        return "dev" if development else ""
    return f"dev{release}" if development else release


def palette(environ: Mapping[str, str] = os.environ):
    theme = environ.get("SYNTH_CODE_THEME", "auto").casefold()
    background = environ.get("COLORFGBG", "").split(";")[-1]
    known_background = theme in {"light", "dark"} or background in {"0", "7", "8", "15"}
    if theme == "auto":
        theme = "light" if background in {"7", "15"} else "dark"
    styles = dict.fromkeys(("user", "approval", "error", "brand"), curses.A_BOLD)
    styles.update(status=curses.A_NORMAL, core=curses.A_NORMAL, agent=curses.A_NORMAL,
                  tool=curses.A_NORMAL, detail=curses.A_NORMAL, user=curses.A_NORMAL)
    styles["agent-notice"] = curses.A_NORMAL
    styles["agent-warning"] = curses.A_BOLD
    styles["code"] = curses.A_NORMAL
    styles["selection"] = curses.A_REVERSE | curses.A_BOLD
    styles["approval-header"] = curses.A_REVERSE | curses.A_BOLD
    styles["approval-card"] = curses.A_NORMAL
    styles["approval-meta"] = curses.A_NORMAL if theme == "high-contrast" else curses.A_DIM
    styles["approval-add"] = curses.A_BOLD
    styles["approval-del"] = curses.A_BOLD
    styles["approval-actions"] = curses.A_REVERSE | curses.A_BOLD
    if theme == "high-contrast":
        styles["muted"] = curses.A_NORMAL
        styles["side"] = curses.A_BOLD
        return styles
    styles["muted"] = curses.A_DIM
    if environ.get("NO_COLOR") or not curses.has_colors() or curses.COLORS < 8:
        return styles
    curses.use_default_colors()
    colors = (
        {"brand": 124, "user": 25, "side": 28, "approval": 94, "error": 124}
        if theme == "light"
        else {"brand": 209, "user": 111, "side": 151, "approval": 222, "error": 203}
    )
    if curses.COLORS < 256:
        colors = {"brand": 3, "user": 4, "side": 2, "approval": 3, "error": 1}
    colors["code"] = (24 if theme == "light" else 117) if curses.COLORS >= 256 else 6
    for pair, (key, color) in enumerate(colors.items(), 1):
        curses.init_pair(pair, color, -1)
        styles[key] = styles.get(key, 0) | curses.color_pair(pair)
    # Rex remaps indexed backgrounds on a light surface. Use its native paper
    # behind prose and leave selection and approval emphasis intact.
    rex_light = theme == "light" and environ.get("TERM_PROGRAM") == "rex"
    if rex_light:
        styles["core"] = styles["agent"] = curses.A_NORMAL
        styles["tool"] = styles["muted"]
    user_turn_pair = len(colors) + 1
    tint = -1
    # Embedded terminals can inherit COLORFGBG from an unrelated shell.
    if rex_light:
        pass
    elif environ.get("SYNTH_CODE_THEME", "").casefold() not in {"dark", "light"}:
        styles["user-turn"] = styles["user"] if known_background else curses.A_NORMAL
        if not known_background:
            styles["code"] = curses.A_NORMAL
    elif curses.COLORS >= 256 and user_turn_pair < curses.COLOR_PAIRS:
        foreground, tint = (252, 236) if theme == "dark" else (238, 254)
        curses.init_pair(user_turn_pair, foreground, tint)
        styles["user-turn"] = curses.color_pair(user_turn_pair)
    if curses.COLORS < 256 or not known_background:
        task_colors = (curses.COLOR_GREEN, curses.COLOR_BLUE, curses.COLOR_RED)
    elif theme == "light":
        task_colors = (29, 25, 124)
    else:
        task_colors = (114, 111, 203)
    for pair, (key, color) in enumerate(
        zip(("task-running", "task-done", "task-failed"), task_colors, strict=True),
        user_turn_pair + 1,
    ):
        if pair < curses.COLOR_PAIRS:
            curses.init_pair(pair, color, -1)
            styles[key] = curses.color_pair(pair)
    modal_start = user_turn_pair + len(task_colors) + 1
    if curses.COLORS >= 256:
        modal_pairs = (
            (
                ("approval-header", 255, 166, curses.A_BOLD),
                ("approval-card", 232, 230, curses.A_NORMAL),
                ("approval-meta", 240, 230, curses.A_NORMAL),
                ("approval-add", 28, 230, curses.A_NORMAL),
                ("approval-del", 160, 230, curses.A_NORMAL),
                ("approval-actions", 130, 223, curses.A_BOLD),
            )
            if theme == "light"
            else (
                ("approval-header", 16, 214, curses.A_BOLD),
                ("approval-card", 255, 235, curses.A_NORMAL),
                ("approval-meta", 246, 235, curses.A_NORMAL),
                ("approval-add", 114, 235, curses.A_NORMAL),
                ("approval-del", 203, 235, curses.A_NORMAL),
                ("approval-actions", 222, 237, curses.A_BOLD),
            )
        )
    else:
        modal_pairs = (
            ("approval-header", curses.COLOR_BLACK, curses.COLOR_YELLOW, curses.A_BOLD),
            ("approval-card", -1, -1, curses.A_NORMAL),
            ("approval-meta", -1, -1, curses.A_DIM),
            ("approval-add", curses.COLOR_GREEN, -1, curses.A_NORMAL),
            ("approval-del", curses.COLOR_RED, -1, curses.A_NORMAL),
            ("approval-actions", curses.COLOR_BLACK, curses.COLOR_YELLOW, curses.A_BOLD),
        )
    for pair, (key, fg, bg, attr) in enumerate(modal_pairs, modal_start):
        if pair < curses.COLOR_PAIRS:
            curses.init_pair(pair, fg, bg)
            styles[key] = attr | curses.color_pair(pair)
    if curses.COLORS >= 256:
        light = theme == "light" or not known_background
        for pair, (key, fg, bg) in enumerate((
            ("agent-notice", 23 if light else 159, 195 if light else 23),
            ("agent-warning", 94 if light else 223, 230 if light else 52),
        ), modal_start + len(modal_pairs)):
            if pair < curses.COLOR_PAIRS:
                curses.init_pair(pair, fg, bg)
                styles[key] |= curses.color_pair(pair)
    if curses.COLORS >= 256 and curses.COLOR_PAIRS >= 64:
        # The `/context` category palette (`context_panel`), pairs 30-33; the shared
        # styles above give its other categories their colours.
        light = theme == "light" or not known_background
        for pair, (key, color) in enumerate((
            ("context-purple", 97 if light else 141),
            ("context-pink", 132 if light else 175),
            ("context-teal", 30 if light else 73),
            ("context-grey", 243 if light else 245),
        ), 30):
            curses.init_pair(pair, color, -1)
            styles[key] = curses.color_pair(pair)
        for shade in range(24):
            curses.init_pair(40 + shade, -1, 232 + shade)
            styles[f"image-{shade}"] = curses.color_pair(40 + shade)
        if "user-turn" in styles:
            curses.init_pair(39, 24 if tint == 254 else 117, tint)
            styles["image-label"] = curses.color_pair(39)
    return styles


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
        elif any(value in {PanelState.UNKNOWN, PanelState.WAITING} for value in states):
            state = PanelState.UNKNOWN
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
        return PanelState.UNKNOWN + progress, "muted"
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
    """The footer's side-agent summary and F2 hint; empty where side agents do not exist.

    A public run with the subagents pack off is single-agent: no side agents or F2 panel, so
    its footer never names either.
    """
    return summary if side_agents_available(edition, pack) else ""


def _paint_row(put, y, x, width, row: Row | tuple) -> None:
    raw_style, line = row
    style = DisplayRole(raw_style)
    if isinstance(line, str):
        put(y, x, line, width, style)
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
                        left=frame.left, width=frame.core_width, force=False, repainted=changed)
    if cache is not None:
        cache["links"] = links
    return frame.inline_visible


def compose_frame(
    size: tuple[int, int],
    styles,
    *,
    agent_binding,
    active_core_model="",
    side_binding,
    status,
    draft,
    body,
    mode,
    hidden_badge="",
    version_label="",
    reattached=False,
    panes,
    side,
    side_offset,
    summary,
    subagents="",
    recipient="",
    tray=(),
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
    completion_index=0,
    visible_tools=None,
    mounted_inline=(),
    disclosure_row=None,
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
    disclosure_lines = 1 if disclosure_row is not None and footer_row > 1 else 0
    tray_top = footer_row - disclosure_lines - len(tray)
    prompt = max(0, tray_top - len(panes.composer.lines) - padding)
    composer_top = prompt - padding - len(panes.thumbnail)
    # Typed-ahead prompts sit directly above the composer band (`type_ahead.py`); the
    # `/context` dock sits above them, under the transcript.
    band_top = composer_top - len(type_ahead) - len(dock)
    status_row = band_top - 1 - bool(workflow)
    left = 2 if panes.core_end >= 20 else 0
    inset = max(0, left - 1)
    band_width = panes.core_end - inset - 1
    shaded = "user-turn" in styles
    room = max(0, band_top - 2)
    room = max(0, room - bool(workflow))
    menu = list(picker)
    if choices and room >= 2:
        count = min(LIMITS.completion_menu_rows_max, len(choices), room - 1)
        start = max(0, completion_index - count + 1)
        title = MENU_TITLE if isinstance(choices[0][1], PathChoice) else "Commands"
        menu.append(("brand", f"{title}  {completion_index + 1}/{len(choices)}"))
        for index in range(start, start + count):
            name, spec = choices[index]
            active = index == completion_index
            menu.append(
                (
                    "selection" if active else "",
                    f"{'›' if active else ' '} {name:<16} {spec.help}",
                )
            )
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
                _paint_row(put, row, left, panes.core_width, content)
    untrimmed = len(body)
    if menu or workflow:
        body_room = max(0, menu_top - 2)
        body = body[-body_room:] if body_room else []
    if not panes.side_only:
        put(0, left, "◆ synth code", panes.core_width, "brand")
        put(0, left + 15, version_label, panes.core_width - 15, "muted")
        mode_start = 15 + (len(version_label) + 3 if version_label else 0)
        header_mode = " · ".join(
            part for part in ("Reconnected" if reattached else "", mode, hidden_badge) if part
        )
        put(0, left + mode_start, header_mode, panes.core_width - mode_start, "muted")
        capacity = panes.capacity + (IDLE_STATUS_ROWS if status_free else 0)
        body_limit = min(capacity, max(0, status_row - 1 - (not status_free))) if disclosure_lines else capacity
        for i, content in enumerate(body[:body_limit]):
            row = 2 + i
            style, line = content
            if style == "user" and mode in {"", "Conversation"} and shaded:
                content = Row("user-turn", line)
                put(row, inset, " " * band_width, band_width, "user-turn")
            if style in {"agent-notice", "agent-warning"}:
                put(row, inset, " " * min(band_width, LIMITS.transcript_width + 2), band_width, style)
            _paint_row(put, row, left, panes.core_width, content)
    if panes.side_start is not None:
        x = panes.side_start + 2
        put(0, x, panel_title, panes.side_width, "side")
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
            put(roster_top, x, "Side agents", panes.side_width, "side")
            for i, content in enumerate(visible_roster, roster_top + 1):
                _paint_row(put, i, x, panes.side_width, content)
        for i, content in enumerate(side_page(side, side_offset, side_capacity)):
            _paint_row(put, 2 + i, x, panes.side_width, content)
        if not panes.side_only:
            for y in range(height - 1):
                put(y, panes.core_end, "│", 1, "muted")

    # The core composer keeps its position through scrolling, resizing and inspector toggles.
    spinner = footer.status.work_frame(footer.now) if footer is not None else ""
    if spinner and not menu and not recipient and status_row >= 2 and not panes.side_only:
        put(status_row, left, spinner, 1, "brand")
        put(status_row, left + 2, footer.status.label(footer.now), max(0, panes.core_width - 2), "muted")
        # Keep the original footer clock running, but display the phase only once.
        footer = replace(footer, status=IDLE)
    elif recipient and not menu:
        put(status_row, left, recipient, panes.core_width, "muted")
    elif not shaded and not menu and not workflow:
        put(status_row, 0, "─" * panes.core_end, panes.core_end, "muted")
    for row, (style, text) in enumerate(menu, menu_top):
        put(row, left, text.ljust(panes.core_width), panes.core_width, style)
    if workflow and band_top >= 2:
        draw_workflow(put, band_top - 1, left, panes.core_width, workflow)
    for row, line in enumerate(dock, band_top):
        x = left
        for segment in line:
            room = panes.core_width - (x - left)
            if room <= 0:
                break
            put(row, x, segment.text, room, segment.style, curses.A_BOLD if segment.bold else 0)
            x += cell_width(fit_cells(segment.text, room))
    for row, (style, label) in enumerate(type_ahead, band_top + len(dock)):
        put(row, left, label, panes.core_width, style)
    prompt_style = "" if draft else "muted"
    if shaded:
        prompt_style = "user-turn"
        for row in range(composer_top, tray_top):
            put(row, inset, " " * band_width, band_width, prompt_style)
    for row, pixels in enumerate(panes.thumbnail, composer_top + padding):
        for col, shade in enumerate(pixels[: panes.core_width]):
            style = f"image-{shade}"
            glyph = " " if style in styles else "█▓▒░ "[shade * 5 // 24]
            put(row, left + col, glyph, 1, style if style in styles else prompt_style)
    for row, line in enumerate(panes.composer.lines, prompt):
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
    for row, (style, label) in enumerate(tray, tray_top):
        put(row, left, label, panes.core_width, style)
    if disclosure_lines and disclosure_row is not None:
        d_style, d_text = disclosure_row
        put(footer_row - 1, left, d_text, panes.core_width, d_style)
    _compose_footer(
        put, height, width, left, panes, panel_group, status, agent_binding,
        active_core_model, summary, footer, side_binding, subagents,
    )
    row, column = panes.composer.cursor
    cursor_pos = (prompt + row, min(width - 2, left + column)) if width > 1 else None
    return PaintFrame(
        size, ops, cursor_pos, inline_visible, body[:panes.capacity] if not panes.side_only else (),
        visible_tools or {}, untrimmed - len(body), left, panes.core_width,
    )


def _compose_footer(
    put, height, width, left, panes, panel_group, status, agent_binding,
    active_core_model, summary, footer, side_binding, subagents,
):
    footer_row = height - 2
    action = (
        "close"
        if panes.side_start is not None and panel_group != "subagents"
        else "view"
    )
    if panes.side_start is not None and len(summary) + 15 > panes.side_width and " · " in summary:
        summary = summary.split(" · ", 1)[0] + " · new finding"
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
    footer_min = cell_width(fit_cells(primary_status, footer_min))
    summary_room = right_edge - left - footer_min - footer_gap
    label = (
        fit_cells(summary, summary_room).rstrip(" ·")
        if summary_room >= summary_floor
        else ""
    )
    label_cells = cell_width(label)
    shortcut = f" · F2 to {action}" if width >= 68 else " · F2"
    if width < 22 or not label or label_cells + len(shortcut) > summary_room:
        shortcut = ""
    summary_start = right_edge - label_cells - len(shortcut)
    footer_end = summary_start - footer_gap if label else width - 1
    footer_room = min(panes.core_end, footer_end) - left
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
        put(footer_row, summary_start, label, label_cells, "side")
        put(footer_row, summary_start + label_cells, shortcut, len(shortcut), "muted")

    side_detail = ""
    if width >= 22:
        right_room = width // 2 - 2
        side_detail = fit_cells(f"Side · {side_binding}", right_room) if side_binding else ""
        if subagents:
            side_detail = subagent_footer_cell(subagents, right_room)
    side_cells = cell_width(side_detail)
    detail_room = right_edge - left
    if subagents and side_cells and detail_room - side_cells - footer_gap >= LIMITS.footer_status_floor_cells:
        # The subagent count outranks model and effort: the run detail drops whole segments first.
        detail_room -= side_cells + footer_gap
    run_detail = footer.fit(detail_room) if footer is not None else ""
    put(height - 1, left, run_detail, width - left - 2, "muted")
    if side_detail:
        if not run_detail or left + cell_width(run_detail) + footer_gap <= right_edge - side_cells:
            put(
                height - 1,
                right_edge - side_cells,
                side_detail,
                right_room,
                "side" if subagents else "muted",
            )


def subagent_footer_cell(summary: str, room: int) -> str:
    """`Subagents · 1 done · F3`, or `1 done · F3` when that does not fit: a count never loses its
    state (qya23 05B at 42 columns: `Subagents · 1 · F3`)."""
    short = summary.removeprefix("Subagents · ")
    for label in (summary, short):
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
            screen.addstr(y, x, text, attr)
    if cursor is not None:
        screen.move(*cursor)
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


# The status row and the gap above it, free for transcript rows while nothing is shown there.
IDLE_STATUS_ROWS = 2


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
    """Wrap one overlay line; a divider (only rule characters) is cut to the width, never wrapped."""
    if line and set(line) <= _RULE_CHARS:
        return [line[: max(1, width)]]
    return wrap_cells(line, width) or [""]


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
        self._fed = 0
        self._commands_fed = -1
        self._conversation = None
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
        *, live_transcript=None, activity_groups=(), viewport_anchor=None, viewport_rows=None,
        active_approval: str | None = None, consolidate_tools: bool = False,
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
            or self._commands_fed != len(commands)
            or len(timeline) < self._fed
        )
        if rebuild:
            self._timeline = timeline
            self._commands_fed = len(commands)
            self._conversation = ConversationProjection(
                core_only=True, prose_width=TRANSCRIPT_WIDTH,
                stream_anchors=live_transcript.stream_anchors if live_transcript is not None else None,
            )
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
                self._trace_rows.append(Row("detail", f"{sequence:>4}  {kind}  {label(event)}"))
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
                active_approval=active_approval,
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


def account_rows(lines, width):
    return [
        Row("selection" if line.startswith("› ") else "detail", row.content)
        for line in lines
        for row in overlay_rows(line, width)
    ]


def permission_rows(profile, selected, modes):
    current = permission_mode.current(profile)
    return [Row("brand", "Workspace permissions")] + [
        Row(
            "selection" if index == selected else "detail",
            mode.label + (" (current)" if mode is current else ""),
        )
        for index, mode in enumerate(modes)
    ]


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
    if room <= 0:
        return fit_cells(left + text + right, width)
    clipped = text if cell_width(text) <= room else fit_cells(text, room - 1) + "…"
    fill = room - cell_width(clipped)
    if fill >= len(" ─"):
        return f"{left}{clipped} {'─' * (fill - 1)}{right}"
    return f"{left}{clipped}{' ' * fill}{right}"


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
    """The focused approval card as a high-contrast bordered modal above the composer."""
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
            styled.append(Row("approval-actions", content))
        else:
            content = _frame_body_row(row, inner_width) if framed else row
            styled.append(Row(_approval_body_role(row), content))
    return styled
