"""Read-only curses surface for a Rex pane granted one source and one view."""

from __future__ import annotations

import curses
import sys
from time import monotonic

from .cells import cell_width
from .live_turns import submit
from .plugin_host import SurfaceHost
from .terminal_layout import _synchronized_update, palette
from .view import InputDecoder, TerminalInput, decode_batch, fit_cells, run_curses
from .views import Cursor, CursorBinding
from .views.model import line_spans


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
    while True:
        for envelope in subscription.drain():
            kind = envelope["type"]
            if kind == "event":
                host.event(envelope["event"])
            elif kind == "live":
                body = envelope["frame"]
                if body["kind"] == "view.changed":
                    scoped = body["view"]
                else:
                    host.live(body)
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
        signature = height, width, host.generation, scoped, error
        if signature != last:
            linked_rows = _draw(screen, styles, host, source, view_id, scoped, height, width, error, linked_rows, client.run)
            last = signature
        inp.poll(decoder.timeout_ms(monotonic()))
        events = (
            decode_batch(inp, decoder, monotonic)
            if inp.buf
            else [(decoder.on_timeout(monotonic()), 0)]
        )
        if any(
            kind in {"eof", "detach", "interrupt"} or key in (4, "q")
            for kind, key in events
        ):
            return


def _draw(screen, styles, host, source, view_id, scoped, height, width, error, previous=None, run=""):
    from .rex_links import paint, trial_links

    mounts = [
        mount for mount in scoped.get("mounts", ())
        if mount.get("source_id") == source and mount.get("view_id") == view_id
    ]
    cursor = next((mount["consumes"] for mount in mounts if mount.get("consumes")), None)
    full_rows = next(
        (mount["full_rows"] for mount in mounts if mount.get("full_rows") is not None), None
    )
    binding = CursorBinding(cursor["channel"]) if cursor is not None else None
    cursors = tuple(
        Cursor(channel, key) for channel, key in scoped.get("cursors", {}).items()
    )
    columns = max(0, width - 3)
    lines = host.single(
        view_id,
        source,
        columns,
        max(0, height - 2),
        consumes=binding,
        cursors=cursors,
        full_rows=full_rows,
    )
    screen.erase()
    if columns and height >= 2:
        screen.addstr(0, 1, fit_cells(view_id, columns), styles.get("brand", 0))
        for row, line in enumerate(lines, 1):
            col = 1
            for span in line_spans(line):
                screen.addstr(row, col, span.text, styles.get(span.style.value, 0))
                col += cell_width(span.text)
        if error:
            screen.addstr(
                height - 1, 1, fit_cells(error, columns), styles.get("error", 0)
            )
    screen.noutrefresh()
    _synchronized_update()
    if columns and source in host.sources and run:
        links = trial_links(run, host.sources[source], lines)
        paint(sys.stdout, lines, links, previous or set(), columns)
        return set(links)
    return set()
