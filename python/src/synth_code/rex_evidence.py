"""Read one immutable source fact through a source/view grant."""

import curses
import json

from .view import fit_cells, run_curses


def revision_lines(client, source, view_id, revision, trial=None):
    if client.viewer is None or type(revision) is not int or not 0 < revision < 2**63:
        raise ValueError("A scoped viewer and positive source revision are required")
    page = client.send(
        "source.events", source=source, view_id=view_id, after=revision - 1, limit=1
    )
    rows = page["events"]
    if not rows or rows[0]["seq"] != revision or rows[0]["kind"] != "source.fact":
        raise ValueError("Unknown source fact revision")
    fact = rows[0]["payload"]
    if fact.get("source") != source:
        raise ValueError("Evidence source differs from viewer grant")
    payload = fact["payload"]
    heading = f"{source} · revision {revision}"
    if trial is not None:
        heading = f"{trial} · {heading}"
        if isinstance(payload.get("trials"), list):
            matches = [
                row
                for row in payload["trials"]
                if isinstance(row, dict) and row.get("id") == trial
            ]
            if len(matches) != 1:
                raise ValueError("Expected one matching trial in the pinned revision")
            payload = {"trial_id": trial, "trials": matches}
        elif payload.get("trial_id") != trial:
            raise ValueError("Pinned revision belongs to another trial")
    return (
        heading,
        *json.dumps(payload, indent=2, ensure_ascii=True).splitlines(),
    )


def show_revision(client, source, view_id, revision, trial=None):
    lines = revision_lines(client, source, view_id, revision, trial)
    import webbrowser

    from .rex_canvas import open_canvas

    canvas = None

    def show_canvas(*, tunnel=False):
        nonlocal canvas
        if canvas is None:
            canvas = open_canvas(client, source, view_id, revision, trial)
        if tunnel:
            return canvas[1].rsplit("/", 1)[1], canvas[0].server_port
        webbrowser.open(canvas[1])

    try:
        run_curses(_card, lines, show_canvas, state_dir=client.state)
    finally:
        if canvas:
            canvas[0].shutdown()
            canvas[0].server_close()


def _card(screen, lines, show_canvas):
    first = 0
    offer = None
    while True:
        height, width = screen.getmaxyx()
        capacity = max(1, height - (4 if offer else 1))
        first = min(first, max(0, len(lines) - capacity))
        screen.erase()
        for row, line in enumerate(lines[first : first + capacity]):
            if width > 1:
                screen.addstr(row, 0, fit_cells(line, width - 1))
        if height >= 2 and width > 12:
            screen.addnstr(height - 1, 0, "c  Canvas   t  Tunnel", width - 1)
        if offer and height >= 5 and width >= 32:
            token, port = offer
            screen.addstr(height - 4, 0, "Canvas A " + token[:22])
            screen.addstr(height - 3, 0, "Canvas B " + token[22:])
            screen.addstr(height - 2, 0, f"Canvas port {port}")
        screen.refresh()
        key = screen.getch()
        if key == ord("t"):
            offer = show_canvas(tunnel=True)
        if key == ord("c"):
            show_canvas()
        if key in (3, 4, 27, ord("q")):
            return
        if key in (curses.KEY_DOWN, curses.KEY_NPAGE):
            first += capacity if key == curses.KEY_NPAGE else 1
        elif key in (curses.KEY_UP, curses.KEY_PPAGE):
            first = max(0, first - (capacity if key == curses.KEY_PPAGE else 1))
