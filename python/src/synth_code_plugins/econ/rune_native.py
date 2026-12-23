"""Render the Rune tutor in a Synth Code terminal session."""

from __future__ import annotations

import curses
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor

from synth_code.terminal_layout import palette
from synth_code.view import (
    InputDecoder,
    InputEventKind,
    TerminalInput,
    apply_composer_edit,
    composer_line_move,
    composer_view,
    decode_batch,
    fit_cells,
    run_curses,
)

from .rune_coach import STAGES
from .rune_session import Session, lessons
from .workspace import ENTER, clean

__all__ = ["open_tutor"]

_LEARNER_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


class TutorView:
    def __init__(self, root, participant, selected, pool):
        self.root = root
        self.participant = participant
        self.catalog = tuple(lessons().values())
        self.lesson = None
        self.selected = 0
        self.pool = pool
        self.job = None
        self.error = ""
        self.scroll = 0
        self.pending_edit = None
        self.draft = ""
        self.caret = 0
        self.page = "lesson"
        self.draft_index = None
        if selected is not None:
            for lesson in self.catalog:
                if lesson.id == selected:
                    self.open(lesson)
                    break
            else:
                raise ValueError("Unknown Rune lesson ID")

    def open(self, lesson):
        self.lesson = lesson
        self.session = Session(self.root, lesson, self.participant)
        self.state = self.session.read()
        self.scroll = 0
        self.error = ""
        self.page = "lesson"
        self.draft_index = None

    def request(self, action, text="", flag=None):
        if self.job is None:
            self.error = ""
            self.scroll = 0
            self.job = self.pool.submit(
                self.session.turn, self.state["version"], action, text, flag
            )

    def poll(self):
        if self.job is None or not self.job.done():
            return
        job, self.job = self.job, None
        try:
            self.state = job.result()
        except _LEARNER_ERRORS as error:
            self.error = str(error)
            self.state = self.session.read()
        self.page = "lesson"
        self.draft_index = None

    def edit(self, action, prompt, flag=None):
        self.pending_edit = (action, prompt, flag)
        self.draft = ""
        self.caret = 0
        self.error = ""

    def input(self, key):
        if key in ENTER and self.draft.strip():
            action, _, flag = self.pending_edit
            self.request(action, self.draft, flag)
            self.pending_edit = None
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            direction = -1 if key == curses.KEY_UP else 1
            self.caret, _ = composer_line_move(self.draft, self.caret, direction)
        elif isinstance(key, str) and len(key) == 1 and (key.isprintable() or key == "\n"):
            if len(self.draft) < 4000:
                self.draft = self.draft[: self.caret] + key + self.draft[self.caret :]
                self.caret += 1
        else:
            if isinstance(key, str) and len(key) == 1:
                key = ord(key)
            self.draft, self.caret, _ = apply_composer_edit(self.draft, self.caret, key)

    def key(self, key):
        if self.pending_edit:
            self.input(key)
            return False
        if key in ("q", "Q"):
            return self.job is None
        if not self.lesson:
            if key in ENTER:
                self.open(self.catalog[self.selected])
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                direction = -1 if key == curses.KEY_UP else 1
                self.selected = (self.selected + direction) % len(self.catalog)
            return False
        if key in (curses.KEY_NPAGE, curses.KEY_PPAGE):
            self.scroll = max(0, self.scroll + (8 if key == curses.KEY_NPAGE else -8))
            return False
        if self.job:
            return False
        pending = self.state["pending"]
        if pending:
            if key in ENTER:
                self.edit("Answer", "Closed-book answer")
            elif key in ("p", "P"):
                self.state = self.session.return_to_paper(self.state["version"])
                self.scroll = 0
            return False
        if not self.state["messages"] and key in ENTER:
            self.request("Opening")
            return False
        if key in (*ENTER, "d") and self.state["messages"]:
            self.edit("Discuss", "Discuss")
        elif key in ("t", "b", "c") and self.state["messages"]:
            self.request("Command", {"t": "Test me", "b": "Teach-back", "c": "Counterfactual"}[key])
        elif key == "r" and self.state["messages"]:
            self.edit("Revise", "Revise draft")
        elif key == "f" and self.state["messages"]:
            flag = next(
                (
                    i
                    for i, turn in reversed(list(enumerate(self.state["messages"], 1)))
                    if turn["role"] == "tutor"
                ),
                None,
            )
            if flag is not None:
                self.edit("Feedback", f"Flag tutor turn {flag}", flag)
        elif key in ("h", "p"):
            target = "transcript" if key == "h" else "lesson"
            self.page, self.scroll = target, 0
        elif key in ("[", "]") and self.state["revisions"]:
            latest = len(self.state["revisions"])
            index = latest if self.draft_index is None else self.draft_index
            self.draft_index = (index + (1 if key == "]" else -1)) % (latest + 1)
        elif key == "l":
            self.lesson = None
        elif key == "n":
            if self.page == "new":
                self.state = self.session.start_over(self.state["version"])
                self.page = "lesson"
                self.scroll = 0
            else:
                self.page = "new"
        return False

    def skills(self):
        current = self.state["messages"][self.state.get("skill_start", 0) :]
        skills = next((entry["skills"] for entry in reversed(current) if "skills" in entry), [])
        if not skills:
            return [f"○ {name}" for name in STAGES]
        return [
            f"{'›' if item['focus'] else ' '} {item['name']:<20} "
            f"{'■' * item['level']}{'·' * (5 - item['level'])}   {item['level']}/5"
            for item in skills
        ]

    def conversation(self):
        history = self.state["messages"]
        if self.state["pending"]:
            return self.state["pending"] + "\n\n" + history[-1]["text"]
        if self.page == "new":
            return "Start a new session?\n\nN Archive and restart   P Return"
        if self.page == "transcript":
            return "\n\n".join(
                f"{i} · {entry['role'].title()}\n{entry['text']}"
                + (
                    f"\n{entry['assessment']['verdict'].title()} · {entry['assessment']['reason']}"
                    if "assessment" in entry
                    else ""
                )
                for i, entry in reversed(list(enumerate(history, 1)))
            )
        if not history:
            return "Rune tutor\n\nEnter · Discuss"
        reply = history[-1]
        lines = [reply["text"]]
        recent = history[-2] if len(history) > 1 else {}
        assessment = recent.get("assessment")
        if assessment is not None:
            lines = [
                f"{assessment['verdict'].title()} · {assessment['reason']}",
                assessment["quote"],
                "",
                *lines,
            ]
        if "challenge" in reply and self.state["mastery"] == "counterfactual":
            lines.append("Counterfactual available")
        if reply.get("edit_error"):
            lines += ["", "Draft unchanged · " + reply["edit_error"]]
        if "revision" in reply:
            lines += [
                "",
                f"Draft {reply['revision']} · {self.state['revisions'][-1]['description']}",
            ]
        return "\n".join(lines)


def _wrap(text, width):
    return [
        line
        for row in clean(text).split("\n")
        for line in textwrap.wrap(row, width=max(1, width), replace_whitespace=False) or [""]
    ]


def _render(screen, styles, view):
    height, width = screen.getmaxyx()
    screen.erase()
    if height < 10 or width < 30:
        screen.refresh()
        return

    def write(y, x, text, style="detail", limit=None):
        cells = width - x - 1 if limit is None else min(limit, width - x - 1)
        if 0 <= y < height and cells > 0:
            screen.addstr(
                y, x, fit_cells(clean(text).replace("\n", " "), cells), styles.get(style, 0)
            )

    write(0, 2, "Synth Code   /   Rune tutor", "brand")
    if view.lesson is None:
        write(2, 2, "Jane Street puzzles", "user")
        for i, lesson in enumerate(view.catalog):
            write(
                4 + i * 2,
                2,
                f" {lesson.title}   ·   {lesson.date} ",
                "selection" if i == view.selected else "detail",
            )
        write(height - 1, 2, "↑↓ Select   Enter Open   Q Close", "muted")
        screen.refresh()
        return
    pending = view.state["pending"]
    write(
        1,
        2,
        f"{view.lesson.title}   ·   {'Closed book' if pending else view.state['mastery'].title()}   ·   Private",
        "user",
    )
    right, top = 2, 3
    bottom = height - 3
    if not pending:
        if width >= 84:
            column = min(51, width // 3 + 4)
            right = column + 3
            left_rows = bottom - 3
            for y in range(3, bottom):
                write(y, column, "│", "muted")
        else:
            column = width - 1
            left_rows = max(2, min(10, (bottom - 4) // 2))
            top = 4 + left_rows
        draft = view.session.document(view.state, view.draft_index)
        draft_name = f"Draft {view.draft_index if view.draft_index is not None else len(view.state['revisions'])}"
        left = _wrap(
            f"{draft_name}\n\n{draft}\n\n{view.lesson.source}\n\nRune skill map\n"
            + "\n".join(view.skills()),
            column - 4,
        )
        for i, line in enumerate(left[:left_rows], 3):
            write(i, 2, line, "user" if line == "Rune skill map" else "detail", column - 3)
    lines = _wrap(view.conversation(), width - right - 2)
    available = max(1, bottom - top)
    start = min(view.scroll, max(0, len(lines) - available))
    for i, line in enumerate(lines[start : start + available], top):
        write(i, right, line)
    if view.pending_edit:
        edit = composer_view(view.draft, view.caret, width - 5, min(8, height // 3))
        row = height - len(edit.lines) - 1
        for y in range(row, height):
            screen.move(y, 0)
            screen.clrtoeol()
        write(row, 2, view.pending_edit[1] + "   ·   Enter Send   Esc Cancel", "brand")
        for i, line in enumerate(edit.lines, row + 1):
            write(i, 2, line, "user")
        screen.move(row + 1 + edit.cursor[0], min(width - 2, 2 + edit.cursor[1]))
        curses.curs_set(1)
    else:
        curses.curs_set(0)
        if view.job:
            write(height - 2, 2, "Rune · Thinking", "brand")
        elif view.error:
            write(height - 2, 2, view.error, "error")
        if pending:
            write(height - 1, 2, "Enter Answer   P Return to puzzle   PgUp/PgDn   Q Close", "muted")
        else:
            write(
                height - 2 if not view.job and not view.error else height - 3,
                2,
                "R Revise   [ ] Drafts   F Flag   H Transcript   P Puzzle   N New",
                "muted",
            )
            write(
                height - 1,
                2,
                "Enter Discuss   T Test   B Teach-back   C Counterfactual   PgUp/PgDn   L Lessons   Q Close",
                "muted",
            )
    screen.refresh()


def _run(screen, root, participant, selected):
    decoder = InputDecoder()
    terminal = TerminalInput(sys.stdin.fileno())
    styles = palette()
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="rune-turn") as pool:
            view = TutorView(root, participant, selected, pool)
            while True:
                view.poll()
                size = terminal.window_size()
                if size and size != screen.getmaxyx():
                    curses.resize_term(*size)
                _render(screen, styles, view)
                terminal.poll(min(180, decoder.timeout_ms(time.monotonic()) or 180))
                events = (
                    decode_batch(terminal, decoder, time.monotonic)
                    if terminal.buf
                    else [(decoder.on_timeout(time.monotonic()), 0)]
                )
                for kind, key in events:
                    if kind in {
                        InputEventKind.INTERRUPT,
                        InputEventKind.EOF,
                        InputEventKind.DETACH,
                    }:
                        return
                    if kind == InputEventKind.ESC:
                        view.pending_edit = None
                    if (
                        kind in (InputEventKind.PASTE_TEXT, InputEventKind.EDIT)
                        and view.pending_edit
                    ):
                        view.input("\n" if key == "newline" else key)
                    if kind == InputEventKind.KEY:
                        try:
                            if view.key(key):
                                return
                        except _LEARNER_ERRORS as error:
                            view.error = str(error)
    finally:
        terminal.close()


def open_tutor(state_dir, participant, selected=None):
    return run_curses(_run, state_dir / "rune-tutor", participant, selected, state_dir=state_dir)
