"""Native private project picker. Public references are local and credential-free."""

from __future__ import annotations

import curses
import sys
import time
from uuid import uuid4

from synth_code.terminal_layout import palette
from synth_code.view import (
    InputDecoder,
    InputEventKind,
    TerminalInput,
    decode_batch,
    fit_cells,
    run_curses,
)

from .backend.synth_econ_backend import PUBLIC_EXAMPLES
from .backend.synth_econ_project import Project
from .workspace import ENTER, PROBLEMS, clean, intake


def select(state, actor):
    root = state / "econ-projects"
    root.mkdir(mode=0o700, exist_ok=True)
    projects = []
    for folder in root.iterdir():
        if folder.is_symlink() or not folder.is_dir():
            continue
        try:
            project = Project(folder)
            item = project.read()
            projects.append((project.statefile.stat().st_mtime_ns, project, item["question"]))
        except PROBLEMS:
            continue
    projects.sort(key=lambda item: item[0], reverse=True)
    return run_curses(_picker, root, actor, projects, state_dir=state)


def _picker(screen, root, actor, projects):
    inp = TerminalInput(sys.stdin.fileno())
    decoder = InputDecoder()
    styles = palette()
    selected = 0
    draft = None
    try:
        while True:
            size = inp.window_size()
            if size and size != screen.getmaxyx():
                curses.resize_term(*size)
            h, w = screen.getmaxyx()
            screen.erase()

            def line(y, text, style="detail", h=h, w=w):
                if 0 <= y < h and w > 6:
                    screen.addstr(
                        y, 2, fit_cells(clean(text).replace("\n", " "), w - 4), styles.get(style, 0)
                    )

            line(1, "Synth Code   /   Synth Econ", "brand")
            line(3, "Public results", "user")
            for i, entry in enumerate(PUBLIC_EXAMPLES):
                line(4 + i * 2, entry["title"])
                line(5 + i * 2, entry["url"], "muted")
            line(9, "Private projects", "user")
            options = ["New question"] + [q for _, _, q in projects]
            start = max(0, selected - max(1, h - 15))
            for i in range(start, min(len(options), start + max(1, h - 14))):
                line(
                    10 + i - start,
                    "  " + options[i] + "  ",
                    "selection" if i == selected else "detail",
                )
            if draft is None:
                line(h - 2, "↑↓ Select    ↵ Open    N New    Q Close", "muted")
            else:
                line(h - 3, "Question    ↵ Create    Esc Cancel", "brand")
                line(h - 2, "› " + draft[-max(1, w - 8) :] + "▏")
            screen.refresh()
            inp.poll(decoder.timeout_ms(time.monotonic()) or 200)
            events = (
                decode_batch(inp, decoder, time.monotonic)
                if inp.buf
                else [(decoder.on_timeout(time.monotonic()), 0)]
            )
            for kind, key in events:
                if kind in (InputEventKind.INTERRUPT, InputEventKind.DETACH, InputEventKind.EOF):
                    return None
                if kind == InputEventKind.ESC:
                    draft = None
                if kind not in (InputEventKind.KEY, InputEventKind.PASTE_TEXT):
                    continue
                if draft is not None:
                    if key in ENTER and draft.strip():
                        return intake(root / ("econ-" + uuid4().hex[:12]), actor, draft.strip())
                    if key in ("\x7f", "\b", 8, 127, curses.KEY_BACKSPACE):
                        draft = draft[:-1]
                    elif isinstance(key, str) and key.isprintable() and len(draft) < 512:
                        draft += key
                elif kind == InputEventKind.KEY:
                    if key in ENTER and selected:
                        return projects[selected - 1][1]
                    if key in (*ENTER, "n", "N"):
                        draft = ""
                    if key in (curses.KEY_UP, curses.KEY_DOWN):
                        selected = (selected + (1 if key == curses.KEY_DOWN else -1)) % len(options)
                    if key in ("q", "Q"):
                        return None
    finally:
        inp.close()
