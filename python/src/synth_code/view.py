"""Private per-view drafts, raw-fd UTF-8/SIGWINCH input, Unicode cell fitting and event detail rendering."""

from __future__ import annotations

import codecs
import ctypes
import curses
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import select
import signal
import socket
import struct
import sys
import tempfile
import termios
import time
import warnings
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from uuid import uuid4

from .history_wire import input_text
from .image_preview import draft_image_span

__all__ = [
    "ComposerView",
    "InputDecoder",
    "InputHistory",
    "InputSignal",
    "TerminalInput",
    "WorkspaceViewBusy",
    "apply_composer_edit",
    "composer_view",
    "decode_batch",
    "detail",
    "fit_cells",
    "is_composer_text",
    "label",
    "render_char",
    "run_curses",
    "terminal_log_path",
    "tty_diagnostics",
    "sanitize_text",
    "workspace_view",
    "wrap_cells",
]

_PASTE_START = "\x1b[200~"
_PASTE_END = "\x1b[201~"
_PASTE_IDLE_SECONDS = 5.0
_COMPOSER_FORMAT_CHARS = frozenset(("\u00a0", "\u200c", "\u200d"))
_WHEEL_REPORT = re.compile(r"\x1b\[<(64|65);([1-9][0-9]*);[1-9][0-9]*M")
_MOUSE_ENABLE = b"\x1b[?1000h\x1b[?1006h"
_MOUSE_DISABLE = b"\x1b[?1000l\x1b[?1006l"
_ANSI_STRIP_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
)
_SPLIT_KEYS: dict[str, int | str] = {
    "\x1b[A": curses.KEY_UP,
    "\x1b[B": curses.KEY_DOWN,
    "\x1b[C": curses.KEY_RIGHT,
    "\x1b[D": curses.KEY_LEFT,
    "\x1b[H": curses.KEY_HOME,
    "\x1b[F": curses.KEY_END,
    "\x1b[1~": curses.KEY_HOME,
    "\x1b[3~": curses.KEY_DC,
    "\x1b[4~": curses.KEY_END,
    "\x1b[5~": curses.KEY_PPAGE,
    "\x1b[6~": curses.KEY_NPAGE,
    "\x1b[7~": curses.KEY_HOME,
    "\x1b[8~": curses.KEY_END,
    "\x1b[12~": curses.KEY_F2,
    "\x1b[13~": curses.KEY_F3,
    "\x1b[[B": curses.KEY_F2,
    "\x1b[[C": curses.KEY_F3,
    "\x1b[Z": curses.KEY_BTAB,
    "\x1bOA": curses.KEY_UP,
    "\x1bOB": curses.KEY_DOWN,
    "\x1bOC": curses.KEY_RIGHT,
    "\x1bOD": curses.KEY_LEFT,
    "\x1bOH": curses.KEY_HOME,
    "\x1bOF": curses.KEY_END,
    "\x1bOQ": curses.KEY_F2,
    "\x1bOR": curses.KEY_F3,
    "\x1b[1;3D": "word_left",
    "\x1b[1;5D": "word_left",
    "\x1b[5D": "word_left",
    "\x1b[1;3C": "word_right",
    "\x1b[1;5C": "word_right",
    "\x1b[5C": "word_right",
    "\x1b[3;3~": "kill_word_right",
    "\x1b[3;5~": "kill_word_right",
}


class InputSignal(Enum):
    EOF = auto()


class TerminalInput:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.utf8 = codecs.getincrementaldecoder("utf-8")("ignore")
        self.buf: deque[str | int | InputSignal] = deque()
        self.wake_r, self.wake_w = socket.socketpair()
        self.wake_r.setblocking(False)
        self.wake_w.setblocking(False)
        self.resized = False
        self.external_wake: tuple[int, ...] = ()
        self._prev_winch = signal.getsignal(signal.SIGWINCH)
        signal.signal(signal.SIGWINCH, self._on_winch)

    def _on_winch(self, _signum: int, _frame: object) -> None:
        self.resized = True
        self.wake()

    def wake(self) -> None:
        try:
            self.wake_w.send(b"w")
        except OSError:
            pass

    def close(self) -> None:
        signal.signal(signal.SIGWINCH, self._prev_winch)
        self.wake_r.close()
        self.wake_w.close()

    def window_size(self) -> tuple[int, int] | None:
        try:
            rows, cols, _, _ = struct.unpack(
                "HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, bytes(8))
            )
            if rows > 0 and cols > 0:
                return rows, cols
        except OSError:
            pass
        return None

    def poll(self, timeout_ms: int | None) -> bool:
        wait_s = None if timeout_ms is None else max(0.0, timeout_ms / 1000.0)
        ready, _, _ = select.select(
            [self.fd, self.wake_r, *self.external_wake], [], [],
            0.0 if self.buf else wait_s,
        )
        if self.wake_r in ready:
            try:
                while self.wake_r.recv(256):
                    pass
            except BlockingIOError:
                pass
        did_resize = self.resized
        self.resized = False
        if self.fd in ready:
            try:
                chunk = os.read(self.fd, 4096)
            except OSError as error:
                if error.errno in (errno.EAGAIN, errno.EINTR):
                    return did_resize
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            if not chunk:
                self.buf.append(InputSignal.EOF)
            else:
                self.buf.extend(self.utf8.decode(chunk, False))
        return did_resize


def is_composer_text(stroke: str) -> bool:
    return stroke.isprintable() or stroke in _COMPOSER_FORMAT_CHARS


@dataclass(slots=True)
class InputDecoder:
    in_paste: bool = False
    esc_buf: str = ""
    esc_deadline: float = 0.0
    paste_cr: bool = False
    paste_deadline: float = 0.0

    def timeout_ms(self, now: float) -> int | None:
        if self.in_paste:
            deadline = self.paste_deadline
        elif self.esc_buf:
            deadline = self.esc_deadline
        else:
            return None
        return max(1, int((deadline - now) * 1000))

    def on_timeout(self, now: float) -> str | None:
        if self.in_paste:
            if now >= self.paste_deadline:
                self._end_paste()
                return "paste_cancel"
            return None
        if self.esc_buf and now >= self.esc_deadline:
            bare_esc = self.esc_buf == "\x1b"
            self.esc_buf = ""
            if bare_esc:
                return "detach"
        return None

    def _end_paste(self) -> None:
        self.in_paste = False
        self.esc_buf = ""
        self.paste_cr = False

    def _paste_char(self, ch: str) -> list[tuple[str, str | int]]:
        if ch == "\r":
            self.paste_cr = True
            return [("paste_text", "\n")]
        if ch == "\n":
            was_cr = self.paste_cr
            self.paste_cr = False
            return [] if was_cr else [("paste_text", "\n")]
        self.paste_cr = False
        if ch == "\t":
            return [("paste_text", " ")]
        if is_composer_text(ch):
            return [("paste_text", ch)]
        return []

    def feed(
        self, stroke: str | int | InputSignal, now: float
    ) -> list[tuple[str, str | int]]:
        if stroke is InputSignal.EOF:
            return [("eof", 0)]
        if stroke == curses.KEY_RESIZE:
            return [("resize", 0)]
        if self.in_paste:
            if stroke in ("\x03", 3):
                self._end_paste()
                return [("paste_cancel", 0)]
            if not isinstance(stroke, str):
                return []
            self.paste_deadline = now + _PASTE_IDLE_SECONDS
            if self.esc_buf:
                cand = self.esc_buf + stroke
                if cand == _PASTE_END:
                    self._end_paste()
                    return [("paste_mode", 0)]
                if _PASTE_END.startswith(cand):
                    self.esc_buf = cand
                    return []
                flushed = self.esc_buf[1:]
                if stroke == "\x1b":
                    self.esc_buf = "\x1b"
                else:
                    self.esc_buf = ""
                    flushed += stroke
                events: list[tuple[str, str | int]] = []
                for ch in flushed:
                    events.extend(self._paste_char(ch))
                return events
            if stroke == "\x1b":
                self.esc_buf = "\x1b"
                self.paste_cr = False
                return []
            return self._paste_char(stroke)

        if stroke in ("\x04", 4):
            self.esc_buf = ""
            return [("detach", 4)]
        if stroke in ("\x03", 3):
            self.esc_buf = ""
            return [("interrupt", 0)]
        if self.on_timeout(now) == "detach":
            return [("detach", 0), *self.feed(stroke, now)]
        if self.esc_buf:
            if not isinstance(stroke, str):
                self.esc_buf = ""
                return self.feed(stroke, now)
            if self.esc_buf == "\x1b":
                if stroke == "[":
                    self.esc_buf = "\x1b["
                    self.esc_deadline = now + 1.0
                    return []
                if stroke == "O":
                    self.esc_buf = "\x1bO"
                    self.esc_deadline = now + 1.0
                    return []
                if stroke == "\x1b":
                    # The second Escape may start a bracketed paste or another key.
                    self.esc_deadline = now + 0.14
                    return [("detach", 0)]
                self.esc_buf = ""
                if stroke in ("b", "B"):
                    return [("edit", "word_left")]
                if stroke in ("f", "F"):
                    return [("edit", "word_right")]
                if stroke in ("d", "D"):
                    return [("edit", "kill_word_right")]
                if stroke in ("\x7f", "\x08"):
                    return [("edit", "kill_word_left")]
                return [("detach", 0), *self.feed(stroke, now)]
            if self.esc_buf.startswith("\x1b["):
                code = ord(stroke)
                if stroke == "\x1b":
                    self.esc_buf = "\x1b"
                    self.esc_deadline = now + 0.14
                    return []
                seq = self.esc_buf + stroke
                if 0x40 <= code <= 0x7E:
                    self.esc_buf = ""
                    if seq == _PASTE_START:
                        self.in_paste = True
                        self.paste_deadline = now + _PASTE_IDLE_SECONDS
                        self.paste_cr = False
                        return [("paste_mode", 1)]
                    if seq == _PASTE_END:
                        return []
                    if wheel := _WHEEL_REPORT.fullmatch(seq):
                        direction = "wheel_up" if wheel[1] == "64" else "wheel_down"
                        return [(direction, int(wheel[2]) - 1)]
                    mapped = _SPLIT_KEYS.get(seq)
                    if isinstance(mapped, str):
                        return [("edit", mapped)]
                    if isinstance(mapped, int):
                        return [("key", mapped)]
                    return []
                if (0x20 <= code <= 0x3F or seq == "\x1b[[") and len(seq) <= 32:
                    self.esc_buf = seq
                    self.esc_deadline = now + 1.0
                    return []
                self.esc_buf = ""
                return []
            if self.esc_buf == "\x1bO":
                seq = self.esc_buf + stroke
                self.esc_buf = ""
                mapped = _SPLIT_KEYS.get(seq)
                if isinstance(mapped, int):
                    return [("key", mapped)]
                return []

        if stroke == "\x1b":
            self.esc_buf = "\x1b"
            self.esc_deadline = now + 0.14
            return []
        return [("key", stroke)]


def decode_batch(
    inp: TerminalInput, decoder: InputDecoder, now_fn
) -> list[tuple[str, str | int]]:
    decoded: list[tuple[str, str | int]] = []
    for _ in range(512):
        if not inp.buf:
            if inp.poll(0):
                decoded.append(("resize", 0))
            if not inp.buf:
                break
        events = decoder.feed(inp.buf.popleft(), now_fn())
        decoded.extend(events)
        if ("paste_cancel", 0) in events:
            # Discard the remainder of this read, which may contain pasted controls.
            inp.buf.clear()
            break
        if any(
            kind in ("detach", "interrupt", "eof")
            or (kind == "key" and stroke in (10, 13, "\n", "\r"))
            for kind, stroke in events
        ):
            break
    return decoded


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _prev_word_pos(draft: str, caret: int) -> int:
    pos = max(0, min(len(draft), caret))
    while pos > 0 and draft[pos - 1].isspace():
        pos -= 1
    if pos > 0 and _is_word_char(draft[pos - 1]):
        while pos > 0 and _is_word_char(draft[pos - 1]):
            pos -= 1
    else:
        while (
            pos > 0
            and not draft[pos - 1].isspace()
            and not _is_word_char(draft[pos - 1])
        ):
            pos -= 1
    return pos


def _next_word_pos(draft: str, caret: int) -> int:
    n = len(draft)
    pos = max(0, min(n, caret))
    while pos < n and draft[pos].isspace():
        pos += 1
    if pos < n and _is_word_char(draft[pos]):
        while pos < n and _is_word_char(draft[pos]):
            pos += 1
    else:
        while pos < n and not draft[pos].isspace() and not _is_word_char(draft[pos]):
            pos += 1
    return pos


def apply_composer_edit(
    draft: str, caret: int, action: str | int
) -> tuple[str, int, bool]:
    image_keys = (curses.KEY_LEFT, curses.KEY_RIGHT, 6, 8, 127, curses.KEY_BACKSPACE, curses.KEY_DC)
    if action in image_keys and (image := draft_image_span(draft)):
        start, end = image
        if start < caret <= end and action in (curses.KEY_LEFT, 8, 127, curses.KEY_BACKSPACE):
            if action == curses.KEY_LEFT:
                return draft, start, True
            return draft[:start] + draft[end:], start, True
        if start <= caret < end:
            if action in (curses.KEY_RIGHT, 6):
                return draft, end, True
            if action == curses.KEY_DC:
                return draft[:start] + draft[end:], start, True
    if action == curses.KEY_LEFT:
        return draft, max(0, caret - 1), True
    if action in (curses.KEY_RIGHT, 6):
        return draft, min(len(draft), caret + 1), True
    if action in (curses.KEY_HOME, 1):
        return draft, 0, True
    if action in (curses.KEY_END, 5):
        return draft, len(draft), True
    if action == "word_left":
        return draft, _prev_word_pos(draft, caret), True
    if action == "word_right":
        return draft, _next_word_pos(draft, caret), True
    if action in (8, 127, curses.KEY_BACKSPACE):
        if caret > 0:
            return draft[: caret - 1] + draft[caret:], caret - 1, True
        return draft, caret, True
    if action == curses.KEY_DC:
        if caret < len(draft):
            return draft[:caret] + draft[caret + 1 :], caret, True
        return draft, caret, True
    if action == 21:
        return draft[caret:], 0, True
    if action == 11:
        return draft[:caret], caret, True
    if action in (23, "kill_word_left"):
        target = _prev_word_pos(draft, caret)
        return draft[:target] + draft[caret:], target, True
    if action == "kill_word_right":
        target = _next_word_pos(draft, caret)
        return draft[:caret] + draft[target:], caret, True
    return draft, caret, False


def terminal_log_path(state_dir: Path | None) -> Path:
    """A fresh per-run diagnostics log for one full-screen terminal session."""
    root = (state_dir if state_dir is not None else Path(tempfile.gettempdir()) / "synth-code") / "logs"
    root.mkdir(parents=True, exist_ok=True)
    return root / f"terminal-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}.log"


@contextmanager
def tty_diagnostics(log_path: Path):
    """Route every stray diagnostic to ``log_path`` while the full-screen terminal owns the TTY.

    Python logging (including ``logging.lastResort``, which asyncio's default loop exception
    handler and child-watcher warnings fall back to), ``warnings``, and fd 2 itself (so child
    helpers and C extensions inherit the log, not the TTY) all land in the log. Nothing is
    dropped: on exit everything is restored and, when the log holds anything, one line naming
    it is written to the restored stderr. Exceptions still propagate and print normally after.
    """
    err_fd = sys.stderr.fileno()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    log_stream = os.fdopen(os.dup(log_fd), "a", buffering=1, encoding="utf-8", errors="replace")
    handler = logging.StreamHandler(log_stream)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    saved_last_resort = logging.lastResort
    capturing_before = getattr(logging, "_warnings_showwarning", None) is not None
    saved_err: int | None = None
    try:
        if os.isatty(err_fd):
            sys.stderr.flush()
            saved_err = os.dup(err_fd)
            os.dup2(log_fd, err_fd)
        root.addHandler(handler)
        logging.lastResort = handler
        if not capturing_before:
            logging.captureWarnings(True)
        yield log_path
    finally:
        if not capturing_before:
            logging.captureWarnings(False)
        logging.lastResort = saved_last_resort
        root.removeHandler(handler)
        handler.close()
        log_stream.close()
        sys.stderr.flush()
        if saved_err is not None:
            os.dup2(saved_err, err_fd)
            os.close(saved_err)
        os.close(log_fd)
        if log_path.stat().st_size:
            sys.stderr.write(f"synth-code: terminal diagnostics were written to {log_path}\n")
            sys.stderr.flush()
        else:
            log_path.unlink(missing_ok=True)


def run_curses(fn, *args, mouse=False, state_dir: Path | None = None):
    with tty_diagnostics(terminal_log_path(state_dir)):
        return _run_curses(fn, *args, mouse=mouse)


def _run_curses(fn, *args, mouse=False):
    tty_fd, in_fd = sys.stdout.fileno(), sys.stdin.fileno()
    saved_out = termios.tcgetattr(tty_fd) if os.isatty(tty_fd) else None
    saved_in = termios.tcgetattr(in_fd) if os.isatty(in_fd) and in_fd != tty_fd else None
    screen = curses.initscr()
    custom_colors: list[int] = []
    try:
        curses.noecho()
        curses.cbreak()
        curses.nonl()
        vdisable = getattr(os, "_POSIX_VDISABLE", 0)
        for fd in {tty_fd, in_fd}:
            if os.isatty(fd):
                raw_cc = termios.tcgetattr(fd)
                raw_cc[0] &= ~(termios.ICRNL | termios.IXON)
                raw_cc[3] &= ~(termios.ECHO | termios.ICANON)
                raw_cc[6][termios.VINTR] = vdisable
                raw_cc[6][termios.VMIN] = 1
                raw_cc[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, raw_cc)
        screen.keypad(True)
        if not os.environ.get("NO_COLOR") and curses.has_colors():
            curses.start_color()
            if os.environ.get("TERM_PROGRAM") == "rex" and curses.COLORS >= 256 and curses.can_change_color():
                # Rex's theme can remap indexed grays. These slots are used by user turns.
                for index, gray in ((234, 141), (236, 188), (254, 954)):
                    curses.init_color(index, gray, gray, gray)
                    custom_colors.append(index)
        os.write(tty_fd, b"\x1b[?2004h")
        if mouse:
            os.write(tty_fd, _MOUSE_ENABLE)
        return fn(screen, *args)
    finally:
        if mouse:
            os.write(tty_fd, _MOUSE_DISABLE)
        screen.keypad(False)
        curses.echo()
        curses.nl()
        curses.nocbreak()
        curses.endwin()
        if custom_colors:
            slots = ";".join(map(str, custom_colors))
            os.write(tty_fd, f"\x1b]104;{slots}\x1b\\".encode("ascii"))
        if saved_in is not None:
            termios.tcsetattr(in_fd, termios.TCSANOW, saved_in)
        if saved_out is not None:
            termios.tcsetattr(tty_fd, termios.TCSANOW, saved_out)
        os.write(tty_fd, b"\x1b[?2004l")


_LIBC = ctypes.CDLL(None)
_LIBC.wcwidth.argtypes = [ctypes.c_wchar]
_LIBC.wcwidth.restype = ctypes.c_int


def sanitize_text(text: str, *, expand_tabs: bool = True) -> str:
    cleaned = _ANSI_STRIP_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return cleaned.replace("\t", "  ") if expand_tabs else cleaned


def render_char(ch: str) -> tuple[str, int]:
    if (
        not ch.isprintable()
        or (0x202A <= ord(ch) <= 0x202E)
        or (0x2066 <= ord(ch) <= 0x2069)
    ):
        return " ", 1
    width = _LIBC.wcwidth(ch)
    if width < 0:
        return " ", 1
    return ch, width


def fit_cells(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    out: list[str] = []
    used = 0
    for ch in sanitize_text(text):
        rendered, width = render_char(ch)
        if width == 0:
            if not out or used >= limit:
                continue
            out.append(rendered)
            continue
        if used + width > limit:
            break
        out.append(rendered)
        used += width
    return "".join(out)


def wrap_cells(line: str, limit: int) -> list[str]:
    cap = max(8, limit)
    cleaned = sanitize_text(line)
    if not cleaned:
        return []
    pieces: list[str] = []
    current: list[str] = []
    used = 0
    for ch in cleaned:
        rendered, width = render_char(ch)
        if width == 0:
            if current:
                current.append(rendered)
            continue
        if used + width > cap and current:
            pieces.append("".join(current))
            current = [rendered]
            used = width
        else:
            current.append(rendered)
            used += width
    if current:
        pieces.append("".join(current))
    return pieces


class InputHistory:
    """Recall recorded chat messages while keeping the current draft and caret."""

    def __init__(self):
        self.entries: list[str] = []
        self.index: int | None = None
        self.end = 0
        self.draft = "", 0

    def observe(self, event):
        kind, payload = event["kind"], event["payload"]
        if kind == "input.received":
            text = input_text(payload["parts"])
        elif kind in {"user.message", "user.steer"} and "input_id" not in payload:
            text = payload["summary"]
        else:
            return
        if text:
            self.entries.append(text)

    def prepend(self, events):
        older = InputHistory()
        for event in events:
            older.observe(event)
        if older.entries:
            self.entries[:0] = older.entries
            if self.index is not None:
                self.index += len(older.entries)
                self.end += len(older.entries)

    def reset(self):
        self.index = None
        self.draft = "", 0

    def move(self, direction, draft, caret):
        if self.index is None:
            if direction > 0 or not self.entries:
                return None
            self.draft = draft, caret
            self.end = len(self.entries)
            self.index = self.end
        index = max(0, self.index + direction)
        if index == self.index:
            return None
        if index == self.end:
            original = self.draft
            self.reset()
            return original
        self.index = index
        text = self.entries[index]
        return text, len(text)


@dataclass(frozen=True)
class ComposerView:
    lines: tuple[str, ...]
    cursor: tuple[int, int]


def composer_view(draft: str, caret: int, width: int, max_rows: int) -> ComposerView:
    """Soft-wrap the draft in terminal cells without changing the text or caret."""
    indent = 2 if width >= 3 else 0
    budget = max(1, width - indent)
    pos = max(0, min(len(draft), caret))
    rows = [""]
    used = 0
    cursor = None
    for match in re.finditer(r"\n|[^\S\n]+|\S+", draft):
        word = match.group()
        if word == "\n":
            if match.start() == pos:
                cursor = len(rows) - 1, used
            rows.append("")
            used = 0
            continue
        cells = [render_char(char) for char in word]
        span = sum(size for _, size in cells)
        if not word.isspace() and used and budget - used < span <= budget:
            rows.append("")
            used = 0
        for index, (char, size) in enumerate(cells, match.start()):
            if size > budget:
                char, size = "�", 1
            if used + size > budget:
                rows.append("")
                used = 0
            if index == pos:
                cursor = len(rows) - 1, used
            rows[-1] += char
            used += size

    row, column = cursor if cursor is not None else (len(rows) - 1, used)
    start = max(0, row - max_rows + 1)
    visible = tuple(
        ("› " if index == 0 else "  ")[:indent] + line
        for index, line in enumerate(rows[start : start + max_rows], start)
    )
    return ComposerView(visible, (row - start, column + indent))


class WorkspaceViewBusy(RuntimeError):
    """A live terminal owns the named view's saved state."""


_VIEW_FIELDS = {
    "draft": str,
    "caret": int,
    "offset": int,
    "follow": bool,
    "trace": bool,
    "event": int,
    "detail_offset": int,
    "commands": list,
    "pending_inputs": list,
    "seen_findings": dict,
    "operation": (str, type(None)),
}


def _read_saved_view(path: Path) -> dict:
    saved = json.loads(path.read_text())
    if not isinstance(saved, dict):
        raise TypeError("expected a view object")
    for name, field_type in _VIEW_FIELDS.items():
        if name in saved and not isinstance(saved[name], field_type):
            raise TypeError(f"invalid saved view field {name}")
    for command in saved.get("commands", ()):
        if (
            not isinstance(command, dict)
            or type(command.get("seq")) is not int
            or command.get("kind") != "terminal.command"
            or not isinstance(command.get("payload"), dict)
            or not isinstance(command["payload"].get("summary"), str)
        ):
            raise TypeError("invalid saved command")
    if pending := saved.get("pending_inputs"):
        from .composer_delivery import ComposerDelivery

        ComposerDelivery(pending, None)
    return saved


@contextmanager
def workspace_view(state: Path, run: str, name: str | None):
    if name is None:
        yield {}, lambda _: None
        return
    folder = state / "views"
    folder.mkdir(mode=0o700, exist_ok=True)
    basename = hashlib.sha256(json.dumps([run, name]).encode()).hexdigest()
    path = folder / (basename + ".json")
    with (folder / (basename + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            raise WorkspaceViewBusy(
                f"View {name!r} for run {run!r} is already open."
            ) from exc
        previous = {}
        if path.exists():
            try:
                previous = _read_saved_view(path)
            except (TypeError, ValueError) as error:
                backup = path.with_suffix(f".corrupt-{uuid4().hex}.json")
                path.replace(backup)
                previous = {
                    "view_warning": f"Invalid saved view moved to {backup.name} · {error}"
                }

        def save(fields):
            temp = path.with_suffix(".tmp")
            with temp.open("w") as output:
                json.dump(fields, output)
                output.flush()
                os.fsync(output.fileno())
            temp.replace(path)

        yield previous, save


def label(event):
    from .file_edit_facts import is_file_edit
    from .slash import public_role

    payload = event["payload"]
    if event["kind"] == "message.completed":
        text = payload.get("text")
        if text is None:
            text = f"Stored reply · {payload['text_ref']['bytes']} bytes"
        return f"{public_role(payload['role'])}  {text}"
    if is_file_edit(event):
        return payload["summary"] if event["kind"] == "effect.proposed" else payload["fault"]
    if event["kind"] == "effect.proposed":
        return f"{payload['effect']}  {payload['target']}  {payload['digest']}"
    if event["kind"] == "config.changed" and payload["field"] == "profile":
        config = payload["to"]["config"]
        return f"Core {config['core']} · Side {config['side']}"
    if "pair" in payload:
        pair = payload["pair"]
        a = pair["baseline"] if pair["baseline"] is not None else "not scored"
        b = pair["candidate"] if pair["candidate"] is not None else "not scored"
        return f"{pair['seed']}  {pair['metric']}  {a} → {b}  {pair['disposition']}"
    if event["kind"] == "turn.finished":
        return f"{public_role(payload['role'])}  {payload['outcome']['kind']}"
    return str(payload.get("summary", payload.get("target", payload.get("effect", ""))))


def detail(event, width):
    body = json.dumps(event["payload"], ensure_ascii=False, indent=2)
    title = f"{event['seq']}  {event['kind']}  ← {event['cause']}"
    return [title] + [
        piece
        for line in body.splitlines()
        for piece in (wrap_cells(line, max(8, width - 2)) or [""])
    ]
