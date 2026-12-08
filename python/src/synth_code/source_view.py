"""Read-only curses surface for a Rex pane granted one source and one view."""

from __future__ import annotations

import curses
import json
import os
import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import monotonic

from . import wire
from .cells import cell_width
from .limits import LIMITS
from .live_turns import submit
from .plugin_host import SurfaceHost
from .terminal_layout import _synchronized_update, palette
from .view import (
    InputDecoder,
    InputEventKind,
    TerminalInput,
    decode_batch,
    fit_cells,
    run_curses,
)
from .views import Cursor, CursorBinding, Health
from .views.model import StyledLine, line_spans

__all__ = [
    "SELECTION_MARKER",
    "RenderedSourceFrame",
    "SourceViewState",
    "apply_input",
    "apply_live",
    "header_badge",
    "load_view_state",
    "open_source_view",
    "render_frame",
    "save_view_state",
]

_EVIDENCE_VIEW_ID = "glyph-evidence"
_TRIAL_CHANNEL = "trial"
# The selected row's text marker, painted in the left padding cell so it never shifts or widens the
# row. Bold+reverse alone is invisible to text-only readers (screen readers, blind agents).
SELECTION_MARKER = "›"


@dataclass(slots=True)
class SourceViewState:
    """Selection, scroll, and inspection state persisted across updates and reattach."""

    selected_key: str | None = None
    scroll_offset: int = 0
    inspecting: str | None = None
    inspect_scroll: int = 0

    def to_record(self) -> dict[str, object]:
        return {
            "selected_key": self.selected_key,
            "scroll_offset": self.scroll_offset,
            "inspecting": self.inspecting,
            "inspect_scroll": self.inspect_scroll,
        }

    @classmethod
    def from_record(cls, raw: object) -> SourceViewState:
        if not isinstance(raw, dict):
            return cls()
        selected = raw.get("selected_key")
        inspecting = raw.get("inspecting")
        scroll = raw.get("scroll_offset")
        inspect_scroll = raw.get("inspect_scroll")
        return cls(
            selected_key=selected if isinstance(selected, str) and selected else None,
            scroll_offset=scroll if type(scroll) is int and scroll >= 0 else 0,
            inspecting=inspecting if isinstance(inspecting, str) and inspecting else None,
            inspect_scroll=inspect_scroll if type(inspect_scroll) is int and inspect_scroll >= 0 else 0,
        )

    def key_tuple(self) -> tuple[str | None, int, str | None, int]:
        return (self.selected_key, self.scroll_offset, self.inspecting, self.inspect_scroll)


@dataclass(frozen=True, slots=True)
class RenderedSourceFrame:
    """Pure rendered view state for one terminal frame."""

    header_text: str
    header_style: str
    visible_lines: tuple[StyledLine, ...]
    all_lines: tuple[StyledLine, ...]
    selectable_keys: tuple[str, ...]
    body_rows: int
    scroll_offset: int
    marked_row: int | None = None
    """Index into ``visible_lines`` of the selected row, which gets :data:`SELECTION_MARKER`."""


def _selected_visible_row(
    all_lines: tuple[StyledLine, ...], selected_key: str | None, scroll: int, body_rows: int
) -> int | None:
    """The visible index of the selected key's first row, or None when nothing on screen is selected."""
    if selected_key is None:
        return None
    first = next((index for index, line in enumerate(all_lines) if line.key == selected_key), None)
    if first is None or not scroll <= first < scroll + body_rows:
        return None
    return first - scroll


def _state_path(state_dir: Path, run: str, source: str, view_id: str) -> Path:
    digest = sha256(f"{run}:{source}:{view_id}".encode()).hexdigest()
    return state_dir / "source-views" / f"{digest}.json"


def load_view_state(
    state_dir: Path | None, run: str, source: str, view_id: str
) -> SourceViewState:
    """Restore persisted selection, scroll, and inspection state on attach/reattach."""
    if state_dir is None or not run:
        return SourceViewState()
    path = _state_path(state_dir, run, source, view_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SourceViewState()
    return SourceViewState.from_record(raw)


def save_view_state(
    state_dir: Path | None, run: str, source: str, view_id: str, view_state: SourceViewState
) -> None:
    """Atomically persist selection, scroll, and inspection state for reattach."""
    if state_dir is None or not run:
        return
    path = _state_path(state_dir, run, source, view_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(view_state.to_record(), sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def _short_inspect_id(value: str) -> str:
    raw = value.removeprefix("sha256:")
    cap = LIMITS.approval_hash_chars_shown
    if len(raw) <= cap:
        return raw
    return fit_cells(raw, cap) + "…"


def header_badge(
    view_id: str, view_state: SourceViewState, columns: int, health: Health = Health.CONNECTED
) -> tuple[str, str]:
    """Return a visibly distinct header line and style for LIVE, STALE and INSPECTING mode.

    A STALE source (its producer went silent or stopped) never reads as LIVE (lane:glyphhealth).
    """
    if view_state.inspecting is not None:
        badge = f"INSPECTING · {_short_inspect_id(view_state.inspecting)} (Esc to follow)"
        combined = f"{view_id}  ·  {badge}"
        text = combined if fit_cells(combined, columns) == combined else fit_cells(badge, columns)
        return text, "warning"
    stale = health is Health.STALE
    badge = "STALE · not updating" if stale else "LIVE · following"
    combined = f"{view_id}  ·  {badge}"
    text = combined if fit_cells(combined, columns) == combined else fit_cells(badge, columns)
    return text, "warning" if stale else "brand"


def apply_live(host: SurfaceHost, body: object, scoped):
    """Apply one live frame; an unreadable frame becomes a typed refusal row, not a crash."""
    try:
        frame = wire.obj({"frame": body}, "frame", "frame")
        kind = wire.ident(frame, "kind", "frame.kind")
        if kind == "view.changed":
            return wire.obj(frame, "view", "frame.view"), None
    except wire.WireError as error:
        return scoped, wire.WireRefusal(
            wire.FrameType.LIVE, error.fault, error.path, None, None
        )
    host.live(dict(frame))
    return scoped, None


def apply_input(
    view_state: SourceViewState,
    events: list[tuple[object, object]],
    selectable_keys: tuple[str, ...],
    body_rows: int,
    total_lines: int,
) -> bool:
    """Update selection/scroll/inspection from decoded input events; return True to quit."""
    page = max(1, body_rows)
    max_scroll = max(0, total_lines - body_rows)
    for kind, key in events:
        if kind in {InputEventKind.EOF, InputEventKind.DETACH, InputEventKind.INTERRUPT} or key in (4, "q"):
            return True
        if kind == InputEventKind.ESC or key == "\x1b":
            if view_state.inspecting is not None:
                view_state.inspecting = None
                view_state.inspect_scroll = 0
            continue
        if (
            (kind == InputEventKind.KEY and key in ("\r", "\n", curses.KEY_ENTER))
            or (kind == InputEventKind.EDIT and key == "newline")
        ):
            if view_state.inspecting is None:
                target = view_state.selected_key
                if target is None and selectable_keys:
                    target = selectable_keys[0]
                if target is not None:
                    view_state.selected_key = target
                    view_state.inspecting = target
                    view_state.inspect_scroll = 0
            continue
        if kind == InputEventKind.KEY and key == curses.KEY_UP:
            if view_state.inspecting is not None:
                view_state.inspect_scroll = max(0, view_state.inspect_scroll - 1)
            elif selectable_keys:
                if view_state.selected_key in selectable_keys:
                    idx = selectable_keys.index(view_state.selected_key)
                    view_state.selected_key = selectable_keys[max(0, idx - 1)]
                else:
                    view_state.selected_key = selectable_keys[-1]
            else:
                view_state.scroll_offset = max(0, view_state.scroll_offset - 1)
            continue
        if kind == InputEventKind.KEY and key == curses.KEY_DOWN:
            if view_state.inspecting is not None:
                view_state.inspect_scroll = min(max_scroll, view_state.inspect_scroll + 1)
            elif selectable_keys:
                if view_state.selected_key in selectable_keys:
                    idx = selectable_keys.index(view_state.selected_key)
                    view_state.selected_key = selectable_keys[min(len(selectable_keys) - 1, idx + 1)]
                else:
                    view_state.selected_key = selectable_keys[0]
            else:
                view_state.scroll_offset = min(max_scroll, view_state.scroll_offset + 1)
            continue
        if (kind == InputEventKind.KEY and key == curses.KEY_PPAGE) or kind == InputEventKind.WHEEL_UP:
            if view_state.inspecting is not None:
                view_state.inspect_scroll = max(0, view_state.inspect_scroll - page)
            else:
                view_state.scroll_offset = max(0, view_state.scroll_offset - page)
            continue
        if (kind == InputEventKind.KEY and key == curses.KEY_NPAGE) or kind == InputEventKind.WHEEL_DOWN:
            if view_state.inspecting is not None:
                view_state.inspect_scroll = min(max_scroll, view_state.inspect_scroll + page)
            else:
                view_state.scroll_offset = min(max_scroll, view_state.scroll_offset + page)
            continue
    return False


def _has_evidence_view(host: SurfaceHost, source: str) -> bool:
    entry = host.sources.get(source)
    if entry is None:
        return False
    return any(view.id == _EVIDENCE_VIEW_ID for view in entry.pack.manifest.views)


def render_frame(
    host: SurfaceHost,
    source: str,
    view_id: str,
    scoped: dict,
    height: int,
    width: int,
    view_state: SourceViewState | None = None,
) -> RenderedSourceFrame:
    """Compute header, visible scrolled lines, and selectable row keys for one frame."""
    mounts = [
        mount for mount in scoped.get("mounts", ())
        if mount.get("source_id") == source and mount.get("view_id") == view_id
    ]
    cursor = next((mount["consumes"] for mount in mounts if mount.get("consumes")), None)
    full_rows = next(
        (mount["full_rows"] for mount in mounts if mount.get("full_rows") is not None), None
    )
    binding = CursorBinding(cursor["channel"]) if cursor is not None else None
    cursor_map = dict(scoped.get("cursors", {}))
    state = SourceViewState() if view_state is None else view_state
    columns = max(0, width - 3)
    body_rows = max(0, height - 2)

    render_view_id = view_id
    effective_full_rows = full_rows
    render_rows = body_rows

    if state.inspecting is not None:
        if _has_evidence_view(host, source):
            render_view_id = _EVIDENCE_VIEW_ID
            binding = CursorBinding(_TRIAL_CHANNEL)
            cursor_map[_TRIAL_CHANNEL] = state.inspecting
        else:
            channel = binding.channel if binding is not None else _TRIAL_CHANNEL
            binding = CursorBinding(channel)
            cursor_map[channel] = state.inspecting
        render_rows = max(body_rows, LIMITS.plugin_host_pins_max)
        effective_full_rows = render_rows
    elif state.selected_key is not None:
        channel = binding.channel if binding is not None else _TRIAL_CHANNEL
        binding = CursorBinding(channel)
        cursor_map[channel] = state.selected_key
        if view_id != "glyph-job":
            render_rows = max(body_rows, LIMITS.plugin_host_pins_max)
        elif full_rows is not None:
            render_rows = max(body_rows, full_rows)
    elif view_state is not None:
        if view_id != "glyph-job":
            render_rows = max(body_rows, LIMITS.plugin_host_pins_max)
        elif full_rows is not None:
            render_rows = max(body_rows, full_rows)

    cursors = tuple(Cursor(channel, key) for channel, key in cursor_map.items())
    all_lines = tuple(
        host.single(
            render_view_id,
            source,
            columns,
            render_rows,
            consumes=binding,
            cursors=cursors,
            full_rows=effective_full_rows,
            # Width tiers are terminal widths as the user sees them; the chrome takes three.
            tier_columns=max(0, width),
        )
    )
    selectable_keys = tuple(
        dict.fromkeys(line.key for line in all_lines if line.key is not None)
    )
    raw_scroll = state.inspect_scroll if state.inspecting is not None else state.scroll_offset
    max_scroll = max(0, len(all_lines) - body_rows)
    scroll = min(raw_scroll, max_scroll)
    if state.inspecting is not None:
        state.inspect_scroll = scroll
    else:
        state.scroll_offset = scroll
    visible = all_lines[scroll : scroll + body_rows] if body_rows else ()
    entry = host.sources.get(source)
    health = entry.health if entry is not None else Health.CONNECTED
    header_text, header_style = header_badge(view_id, state, columns, health)
    return RenderedSourceFrame(
        header_text=header_text,
        header_style=header_style,
        visible_lines=visible,
        all_lines=all_lines,
        selectable_keys=selectable_keys,
        body_rows=body_rows,
        scroll_offset=scroll,
        marked_row=(
            None
            if state.inspecting is not None
            else _selected_visible_row(all_lines, state.selected_key, scroll, body_rows)
        ),
    )


def open_source_view(client, source: str, view_id: str, *, revision: int | None = None, trial: str | None = None) -> None:
    if client.viewer is None:
        raise ValueError("A scoped viewer key is required")
    if trial is not None and revision is None:
        raise ValueError("Trial evidence requires a pinned revision")
    if revision is not None:
        from .rex_evidence import show_revision

        return show_revision(client, source, view_id, revision, trial)
    state = client.send("source.snapshot", source=source, view_id=view_id)
    from .edition import BUILD_EDITION, Edition

    if BUILD_EDITION is Edition.PUBLIC:
        from synth_code_plugins._sdk.public_adapter import scoped_render_pack

        pack = scoped_render_pack(client, source, view_id, state)
        host = SurfaceHost((pack,)) if pack is not None else SurfaceHost()
    else:
        host = SurfaceHost()
    host.snapshot(state)
    run_curses(_viewer, client, host, source, view_id, state, state_dir=client.state)


def _viewer(screen, client, host, source, view_id, state):
    inp = TerminalInput(sys.stdin.fileno())
    try:
        with client.subscribe(
            after=state["cursor"],
            source=(source, view_id),
            wake=inp.wake,
        ) as subscription:
            _render(
                screen, inp, client, subscription, host, source, view_id, state["view"]
            )
    finally:
        inp.close()


def _render(screen, inp, client, subscription, host, source, view_id, scoped):
    decoder = InputDecoder()
    styles = palette()
    pending = None
    hydrate = False
    error = ""
    last = None
    linked_rows = set()
    view_state = load_view_state(client.state, client.run, source, view_id)
    last_frame = RenderedSourceFrame("", "brand", (), (), (), 0, 0)
    while True:
        for envelope in subscription.drain():
            kind = envelope["type"]
            if kind == "event":
                host.event(envelope["event"])
            elif kind == "live":
                scoped, refused = apply_live(host, envelope["frame"], scoped)
                if refused is not None:
                    error = refused.label
            elif kind == "caught_up":
                scoped = envelope.get("view", scoped)
                error = ""
                hydrate = True
            elif kind in {"disconnected", "resyncing", "refused"}:
                host.disconnected()
                error = (
                    "Source access refused"
                    if kind == "refused"
                    else "Reconnecting source"
                )
                hydrate = False
        if pending is not None and pending.done():
            try:
                host.snapshot(pending.result())
            except (OSError, ValueError, KeyError, TypeError):
                error = "Source snapshot unavailable"
            pending = None
        if hydrate and pending is None:
            pending = submit(
                client.send, "source.snapshot", source=source, view_id=view_id
            )
            pending.add_done_callback(lambda _: inp.wake())
            hydrate = False
        size = inp.window_size()
        if size is not None and size != screen.getmaxyx():
            curses.resize_term(*size)
        height, width = screen.getmaxyx()
        signature = height, width, host.generation, scoped, error, view_state.key_tuple()
        if signature != last:
            last_frame = render_frame(host, source, view_id, scoped, height, width, view_state)
            linked_rows = _paint_frame(
                screen, styles, host, source, last_frame, height, width, error, linked_rows, client.run
            )
            last = signature
        inp.poll(decoder.timeout_ms(monotonic()))
        events = (
            decode_batch(inp, decoder, monotonic)
            if inp.buf
            else [(decoder.on_timeout(monotonic()), 0)]
        )
        before = view_state.key_tuple()
        quit_requested = apply_input(
            view_state,
            events,
            last_frame.selectable_keys,
            last_frame.body_rows,
            len(last_frame.all_lines),
        )
        if view_state.key_tuple() != before:
            save_view_state(client.state, client.run, source, view_id, view_state)
        if quit_requested:
            return


def _paint_frame(screen, styles, host, source, frame, height, width, error, previous=None, run=""):
    from .rex_links import paint, trial_links

    columns = max(0, width - 3)
    screen.erase()
    if columns and height >= 2:
        screen.addstr(0, 1, frame.header_text, styles.get(frame.header_style, 0))
        for row, line in enumerate(frame.visible_lines, 1):
            col = 1
            for span in line_spans(line):
                screen.addstr(row, col, span.text, styles.get(span.style.value, 0))
                col += cell_width(span.text)
        if frame.marked_row is not None and frame.marked_row < len(frame.visible_lines):
            screen.addstr(frame.marked_row + 1, 0, SELECTION_MARKER, styles.get("selection", 0))
        if error:
            screen.addstr(
                height - 1, 1, fit_cells(error, columns), styles.get("error", 0)
            )
        elif len(frame.all_lines) > frame.body_rows and frame.body_rows > 0:
            end_row = frame.scroll_offset + len(frame.visible_lines)
            indicator = f"Rows {frame.scroll_offset + 1}-{end_row}/{len(frame.all_lines)}"
            screen.addstr(
                height - 1, 1, fit_cells(indicator, columns), styles.get("muted", 0)
            )
    screen.noutrefresh()
    _synchronized_update()
    if columns and source in host.sources and run:
        links = trial_links(run, host.sources[source], frame.visible_lines)
        paint(sys.stdout, frame.visible_lines, links, previous or set(), columns)
        return set(links)
    return set()


def _draw(
    screen,
    styles,
    host,
    source,
    view_id,
    scoped,
    height,
    width,
    error,
    previous=None,
    run="",
    view_state: SourceViewState | None = None,
):
    frame = render_frame(host, source, view_id, scoped, height, width, view_state)
    return _paint_frame(screen, styles, host, source, frame, height, width, error, previous, run)
