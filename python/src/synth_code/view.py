"""Private per-view drafts, raw-fd UTF-8/SIGWINCH input, Unicode cell fitting and event detail rendering."""

from __future__ import annotations

import codecs
import curses
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import select
import selectors
import signal
import socket
import struct
import sys
import tempfile
import termios
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from functools import partial
from pathlib import Path
from uuid import uuid4

from .block_keys import SCRIPT_STROKES
from .cells import fit_cells, graphemes, render_char, sanitize_text, wrap_cells
from .fault_words import failed_line
from .history_wire import input_text, shown_input, written_parts
from .image_preview import draft_image_span
from .labels import code_label
from .limits import LIMITS
from .notify import notify_mode
from .paste_blob import (
    BlobPart,
    PasteCapture,
    PasteRefusal,
    paste_tokens,
    plan_paste,
    readable_draft,
)
from .session import USER_MESSAGE_BYTES_MAX
from .tty_modes import EnabledModes, TtyMode, signal_restore

__all__ = [
    "COMPOSER_BYTES_MAX",
    "TERM_COLS_MAX",
    "TERM_ROWS_MAX",
    "ComposerRefusal",
    "ComposerRefusalCode",
    "ComposerStage",
    "ComposerView",
    "InputDecoder",
    "InputEventKind",
    "InputHistory",
    "InputSignal",
    "TerminalInput",
    "TerminalRequiredError",
    "WorkspaceViewBusy",
    "apply_composer_edit",
    "clamp_window_size",
    "cluster_bounds",
    "composer_insert",
    "composer_paste",
    "composer_view",
    "decode_batch",
    "detail",
    "fit_cells",
    "is_composer_text",
    "label",
    "render_char",
    "run_curses",
    "sanitize_text",
    "terminal_log_path",
    "tty_diagnostics",
    "workspace_view",
    "wrap_cells",
]

_PASTE_START = "\x1b[200~"
_PASTE_END = "\x1b[201~"
_PASTE_IDLE_SECONDS = LIMITS.paste_idle_seconds
TERM_ROWS_MAX = LIMITS.terminal_window_rows_max
TERM_COLS_MAX = LIMITS.terminal_window_columns_max
_SELECT_FD_LIMIT = getattr(select, "FD_SETSIZE", 1024)


def clamp_window_size(rows: int, cols: int) -> tuple[int, int] | None:
    """Bound TIOCGWINSZ dimensions so oversized PTY reports cannot crash or OOM curses."""
    if rows <= 0 or cols <= 0:
        return None
    return min(rows, TERM_ROWS_MAX), min(cols, TERM_COLS_MAX)
_COMPOSER_FORMAT_CHARS = frozenset(("\u00a0", "\u200c", "\u200d"))
_LEFT_PRESS = re.compile(r"\x1b\[<0;([1-9][0-9]*);([1-9][0-9]*)M")
_WHEEL_REPORT = re.compile(r"\x1b\[<(64|65);([1-9][0-9]*);[1-9][0-9]*M")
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
    "\x1b[17~": curses.KEY_F6,
    "\x1b[18~": curses.KEY_F7,
    "\x1b[13~": curses.KEY_F3,
    "\x1b[14~": curses.KEY_F4,
    "\x1b[[B": curses.KEY_F2,
    "\x1b[[C": curses.KEY_F3,
    "\x1b[[D": curses.KEY_F4,
    "\x1b[Z": curses.KEY_BTAB,
    "\x1b[1;2A": curses.KEY_SR,
    "\x1b[1;2B": curses.KEY_SF,
    "\x1b[1;2C": curses.KEY_SRIGHT,
    "\x1b[1;2D": curses.KEY_SLEFT,
    "\x1bOA": curses.KEY_UP,
    "\x1bOB": curses.KEY_DOWN,
    "\x1bOC": curses.KEY_RIGHT,
    "\x1bOD": curses.KEY_LEFT,
    "\x1bOH": curses.KEY_HOME,
    "\x1bOF": curses.KEY_END,
    "\x1bOP": curses.KEY_F1,
    "\x1bOQ": curses.KEY_F2,
    "\x1bOR": curses.KEY_F3,
    "\x1bOS": curses.KEY_F4,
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


class InputEventKind(StrEnum):
    """Closed set of decoded input events; the decoder emits ``(kind, stroke)`` pairs."""

    KEY = "key"  # stroke: a character or curses key code
    EDIT = "edit"  # stroke: a named composer action, including ``newline``
    ESC = "esc"  # a bare Escape press; never a detach
    DETACH = "detach"  # Ctrl+D only
    INTERRUPT = "interrupt"  # Ctrl+C
    CHORD = "chord"  # stroke: the character pressed with Alt, only while `script_keys` is on
    PASTE_MODE = "paste_mode"  # stroke 1 starts a bracketed paste, 0 ends it
    PASTE_TEXT = "paste_text"  # stroke: one pasted character
    PASTE_CANCEL = "paste_cancel"  # an unterminated paste went idle
    WHEEL_UP = "wheel_up"  # stroke: 0-based column
    WHEEL_DOWN = "wheel_down"
    LEFT_PRESS = "left_press"  # stroke: zero-based (column, row)
    RESIZE = "resize"
    EOF = "eof"


InputEvent = tuple[InputEventKind, str | int | tuple[int, int]]


class TerminalInput:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.utf8 = codecs.getincrementaldecoder("utf-8")("ignore")
        self.buf: deque[str | int | InputSignal] = deque()
        self.wake_r, self.wake_w = socket.socketpair()
        self.wake_r.setblocking(False)
        self.wake_w.setblocking(False)
        self.resized = False
        self.resumed = False
        self.external_wake: tuple[int, ...] = ()
        self._prev_winch = signal.getsignal(signal.SIGWINCH)
        signal.signal(signal.SIGWINCH, self._on_winch)
        self._prev_cont = None
        if hasattr(signal, "SIGCONT"):
            self._prev_cont = signal.getsignal(signal.SIGCONT)
            signal.signal(signal.SIGCONT, self._on_cont)

    def _on_winch(self, _signum: int, _frame: object) -> None:
        self.resized = True
        self.wake()

    def _on_cont(self, _signum: int, _frame: object) -> None:
        self.resumed = True
        self.resized = True
        self.wake()
        if callable(self._prev_cont):
            self._prev_cont(_signum, _frame)

    def wake(self) -> None:
        try:
            self.wake_w.send(b"w")
        except OSError:
            pass

    def close(self) -> None:
        signal.signal(signal.SIGWINCH, self._prev_winch)
        if hasattr(signal, "SIGCONT"):
            signal.signal(
                signal.SIGCONT,
                signal.SIG_DFL if self._prev_cont is None else self._prev_cont,
            )
        self.wake_r.close()
        self.wake_w.close()

    def window_size(self) -> tuple[int, int] | None:
        try:
            rows, cols, _, _ = struct.unpack(
                "HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, bytes(8))
            )
            return clamp_window_size(rows, cols)
        except OSError:
            pass
        return None

    def poll(self, timeout_ms: int | None) -> bool:
        wait_s = None if timeout_ms is None else max(0.0, timeout_ms / 1000.0)
        timeout = 0.0 if self.buf else wait_s
        watched = [self.fd, self.wake_r, *self.external_wake]
        high_fd = False
        for item in watched:
            try:
                num = item if isinstance(item, int) else item.fileno()
            except (AttributeError, OSError, ValueError):
                continue
            if num >= _SELECT_FD_LIMIT:
                high_fd = True
                break
        if high_fd:
            with selectors.DefaultSelector() as selector:
                for item in watched:
                    selector.register(item, selectors.EVENT_READ)
                ready = [key.fileobj for key, _ in selector.select(timeout)]
        else:
            ready, _, _ = select.select(watched, [], [], timeout)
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
    """Raw terminal characters to ``InputEvent`` pairs (see ``InputEventKind``)."""

    in_paste: bool = False
    # After an idle-cancelled paste, the rest of that paste is swallowed until paste-end
    # arrives or input goes idle again, so it can never turn into keys.
    draining: bool = False
    esc_buf: str = ""
    esc_deadline: float = 0.0
    paste_cr: bool = False
    paste_deadline: float = 0.0
    script_keys: bool = False  # a focused block receives Alt chords; elsewhere Alt+H is Escape, then H

    def timeout_ms(self, now: float) -> int | None:
        if self.in_paste or self.draining:
            deadline = self.paste_deadline
        elif self.esc_buf:
            deadline = self.esc_deadline
        else:
            return None
        return max(1, int((deadline - now) * 1000))

    def on_timeout(self, now: float) -> InputEventKind | None:
        if self.in_paste:
            if now >= self.paste_deadline:
                self._end_paste()
                self.draining = True
                self.paste_deadline = now + _PASTE_IDLE_SECONDS
                return InputEventKind.PASTE_CANCEL
            return None
        if self.draining:
            if now >= self.paste_deadline:
                self.draining = False
                self.esc_buf = ""
            return None
        if self.esc_buf and now >= self.esc_deadline:
            bare_esc = self.esc_buf == "\x1b"
            self.esc_buf = ""
            if bare_esc:
                return InputEventKind.ESC
        return None

    def _end_paste(self) -> None:
        self.in_paste = False
        self.esc_buf = ""
        self.paste_cr = False

    def _paste_char(self, ch: str) -> list[InputEvent]:
        if ch == "\r":
            self.paste_cr = True
            return [(InputEventKind.PASTE_TEXT, "\n")]
        if ch == "\n":
            was_cr = self.paste_cr
            self.paste_cr = False
            return [] if was_cr else [(InputEventKind.PASTE_TEXT, "\n")]
        self.paste_cr = False
        if ch == "\t":
            return [(InputEventKind.PASTE_TEXT, " ")]
        if is_composer_text(ch):
            return [(InputEventKind.PASTE_TEXT, ch)]
        return []

    def _scan_paste_end(self, stroke: str) -> tuple[bool, str]:
        """Track a possible ``ESC[201~`` across strokes; return (ended, flushed payload)."""
        if self.esc_buf:
            cand = self.esc_buf + stroke
            if cand == _PASTE_END:
                self.esc_buf = ""
                return True, ""
            if _PASTE_END.startswith(cand):
                self.esc_buf = cand
                return False, ""
            flushed = self.esc_buf[1:]
            if stroke == "\x1b":
                self.esc_buf = "\x1b"
            else:
                self.esc_buf = ""
                flushed += stroke
            return False, flushed
        if stroke == "\x1b":
            self.esc_buf = "\x1b"
            return False, ""
        return False, stroke

    def feed(
        self, stroke: str | int | InputSignal, now: float
    ) -> list[InputEvent]:
        if stroke is InputSignal.EOF:
            return [(InputEventKind.EOF, 0)]
        if stroke == curses.KEY_RESIZE:
            return [(InputEventKind.RESIZE, 0)]
        if self.draining:
            if not isinstance(stroke, str):
                return []
            self.paste_deadline = now + _PASTE_IDLE_SECONDS
            ended, _ = self._scan_paste_end(stroke)
            if ended:
                self.draining = False
            return []
        if self.in_paste:
            # Every byte is payload until ESC[201~; 0x03 and other controls never end it.
            if not isinstance(stroke, str):
                return []
            self.paste_deadline = now + _PASTE_IDLE_SECONDS
            if stroke == "\x1b" and not self.esc_buf:
                self.paste_cr = False
            ended, flushed = self._scan_paste_end(stroke)
            if ended:
                self._end_paste()
                return [(InputEventKind.PASTE_MODE, 0)]
            events: list[InputEvent] = []
            for ch in flushed:
                events.extend(self._paste_char(ch))
            return events

        if stroke in ("\x04", 4):
            self.esc_buf = ""
            return [(InputEventKind.DETACH, 4)]
        if stroke in ("\x03", 3):
            self.esc_buf = ""
            return [(InputEventKind.INTERRUPT, 0)]
        # Only a poll with no ready bytes can establish input idleness.
        # A redraw may delay processing the rest of an already queued escape sequence.
        if self.esc_buf:
            if not isinstance(stroke, str):
                bare_esc = self.esc_buf == "\x1b"
                self.esc_buf = ""
                return [(InputEventKind.ESC, 0)] * bare_esc + self.feed(stroke, now)
            if self.esc_buf == "\x1b":
                return self._after_esc(stroke, now)
            if self.esc_buf.startswith(("\x1b[", "\x1b]")):
                return self._csi(stroke, now)
            if self.esc_buf == "\x1bO":
                seq = self.esc_buf + stroke
                self.esc_buf = ""
                mapped = _SPLIT_KEYS.get(seq)
                if isinstance(mapped, int):
                    return [(InputEventKind.KEY, mapped)]
                return []

        if stroke == "\x1b":
            self.esc_buf = "\x1b"
            self.esc_deadline = now + 0.14
            return []
        if stroke == "\n":
            # Ctrl+J. Enter arrives as CR in raw mode, so LF is the portable newline key.
            return [(InputEventKind.EDIT, "newline")]
        return [(InputEventKind.KEY, stroke)]

    def _after_esc(self, stroke: str, now: float) -> list[InputEvent]:
        """The stroke after a lone ESC: a sequence introducer, an Alt chord, or a new key."""
        if stroke in ("[", "O", "]"):
            self.esc_buf = "\x1b" + stroke
            self.esc_deadline = now + 1.0
            return []
        if stroke == "\x1b":
            # The first Escape is its own key; the second may start a sequence.
            self.esc_deadline = now + 0.14
            return [(InputEventKind.ESC, 0)]
        self.esc_buf = ""
        if stroke in _ALT_CHORDS:
            return [(InputEventKind.EDIT, _ALT_CHORDS[stroke])]
        if self.script_keys and stroke in SCRIPT_STROKES:
            return [(InputEventKind.CHORD, stroke)]
        return [(InputEventKind.ESC, 0), *self.feed(stroke, now)]

    def _csi(self, stroke: str, now: float) -> list[InputEvent]:
        code = ord(stroke)
        if self.esc_buf.startswith("\x1b]"):  # a late answer from the terminal, never keys
            self.esc_buf = "" if stroke in "\x07\\" or len(self.esc_buf) > 64 else self.esc_buf + stroke
            return []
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
                return [(InputEventKind.PASTE_MODE, 1)]
            if seq == _PASTE_END:
                return []
            if press := _LEFT_PRESS.fullmatch(seq):
                return [(InputEventKind.LEFT_PRESS, (int(press[1]) - 1, int(press[2]) - 1))]
            if wheel := _WHEEL_REPORT.fullmatch(seq):
                direction = InputEventKind.WHEEL_UP if wheel[1] == "64" else InputEventKind.WHEEL_DOWN
                return [(direction, int(wheel[2]) - 1)]
            if (modified := _modified_key(seq)) is not None:
                return [modified]
            if (mapped := _SPLIT_KEYS.get(seq)) is None:
                return []
            return [(InputEventKind.EDIT if isinstance(mapped, str) else InputEventKind.KEY, mapped)]
        if (0x20 <= code <= 0x3F or seq == "\x1b[[") and len(seq) <= 32:
            self.esc_buf = seq
            self.esc_deadline = now + 1.0
            return []
        self.esc_buf = ""
        return []


_ALT_CHORDS: dict[str, str] = {
    **dict.fromkeys("bB", "word_left"),
    **dict.fromkeys("fF", "word_right"),
    **dict.fromkeys("dD", "kill_word_right"),
    **dict.fromkeys("\x7f\x08", "kill_word_left"),
    **dict.fromkeys("\r\n", "newline"),
}
# CSI-u (``CSI code;mod u``) and xterm modifyOtherKeys (``CSI 27;mod;code ~``).
_CSI_U = re.compile(r"\x1b\[([0-9]+)(?:;([0-9]+))?u")
_MODIFY_OTHER_KEYS = re.compile(r"\x1b\[27;([0-9]+);([0-9]+)~")
_ALT_BIT = 2
_CTRL_BIT = 4


def _modified_key(seq: str) -> InputEvent | None:
    """CSI-u and modifyOtherKeys reports for Enter, Ctrl+J, and Backspace."""
    if match := _CSI_U.fullmatch(seq):
        code, mod = int(match[1]), int(match[2] or 1)
    elif match := _MODIFY_OTHER_KEYS.fullmatch(seq):
        mod, code = int(match[1]), int(match[2])
    else:
        return None
    if code == 13:
        return (InputEventKind.KEY, 13) if mod <= 1 else (InputEventKind.EDIT, "newline")
    if code in (106, 74) and mod > 1 and (mod - 1) & _CTRL_BIT:
        return (InputEventKind.EDIT, "newline")
    if code in (127, 8):
        if mod > 1 and (mod - 1) & _ALT_BIT:
            return (InputEventKind.EDIT, "kill_word_left")
        return (InputEventKind.KEY, 127)
    return None


def decode_batch(
    inp: TerminalInput, decoder: InputDecoder, now_fn
) -> list[InputEvent]:
    decoded: list[InputEvent] = []
    for _ in range(512):
        if not inp.buf:
            if inp.poll(0):
                decoded.append((InputEventKind.RESIZE, 0))
            if not inp.buf:
                break
        events = decoder.feed(inp.buf.popleft(), now_fn())
        decoded.extend(events)
        if any(
            kind in (InputEventKind.DETACH, InputEventKind.INTERRUPT, InputEventKind.EOF)
            or (kind is InputEventKind.KEY and stroke in (10, 13, "\n", "\r"))
            for kind, stroke in events
        ):
            break
    return decoded


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _extends_cluster(ch: str) -> bool:
    return (
        unicodedata.category(ch) in ("Mn", "Me", "Mc")
        or ch in ("‍", "︎", "️")
        or 0x1F3FB <= ord(ch) <= 0x1F3FF
    )


def _regional(ch: str) -> bool:
    return 0x1F1E6 <= ord(ch) <= 0x1F1FF


def cluster_bounds(text: str) -> list[int]:
    """Caret stops between grapheme clusters: combining marks, ZWJ sequences, variation
    selectors, skin tones and regional-indicator pairs never split."""
    bounds, i, n = [0], 0, len(text)
    while i < n:
        j = i + 1
        if _regional(text[i]) and j < n and _regional(text[j]):
            j += 1
        while j < n and _extends_cluster(text[j]):
            j += 2 if text[j] == "‍" and j + 1 < n and not _extends_cluster(text[j + 1]) else 1
        j = min(j, n)
        bounds.append(j)
        i = j
    return bounds


def _cluster_before(text: str, caret: int) -> int:
    return max((b for b in cluster_bounds(text) if b < caret), default=0)


def _cluster_after(text: str, caret: int) -> int:
    return min((b for b in cluster_bounds(text) if b > caret), default=len(text))


def _snap(text: str, pos: int, *, left: bool) -> int:
    """Move ``pos`` out of any grapheme cluster or image span, in the motion's direction."""
    for start, end in atomic_spans(text):
        if start < pos < end:
            return start if left else end
    bounds = cluster_bounds(text)
    if pos in bounds:
        return pos
    return max(b for b in bounds if b < pos) if left else min(b for b in bounds if b > pos)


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
    for start, end in atomic_spans(draft):
        if start < pos < end:
            return start
    return _snap(draft, pos, left=True)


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
    for start, end in atomic_spans(draft):
        if start < pos < end:
            return end
    return _snap(draft, pos, left=False)


COMPOSER_BYTES_MAX = USER_MESSAGE_BYTES_MAX


class ComposerRefusalCode(StrEnum):
    """Why the composer refused an insert. Closed: add a member before refusing anew."""

    BYTE_LIMIT = "composer_byte_limit"


class ComposerStage(StrEnum):
    """Where in the composer the refusal happened."""

    INSERT = "composer_insert"


@dataclass(frozen=True, slots=True)
class ComposerRefusal:
    """Typed refusal: the insert would push the draft past the send limit, so nothing was inserted."""

    draft_bytes: int
    insert_bytes: int
    code: ComposerRefusalCode = ComposerRefusalCode.BYTE_LIMIT
    stage: ComposerStage = ComposerStage.INSERT
    limit: int = COMPOSER_BYTES_MAX

    @property
    def message(self) -> str:
        return (
            f"Draft is {self.draft_bytes}/{self.limit} bytes; "
            f"{self.insert_bytes} more would exceed the limit"
        )


def composer_insert(
    draft: str, caret: int, text: str
) -> tuple[str, int, ComposerRefusal | None]:
    """Insert ``text`` at ``caret`` within the UTF-8 send limit, or refuse with nothing inserted."""
    draft_bytes, insert_bytes = len(draft.encode()), len(text.encode())
    if draft_bytes + insert_bytes > COMPOSER_BYTES_MAX:
        return draft, caret, ComposerRefusal(draft_bytes, insert_bytes)
    return draft[:caret] + text + draft[caret:], caret + len(text), None


def atomic_spans(draft: str) -> list[tuple[int, int]]:
    """Spans the caret and deletes treat as one character: the image path and paste tokens."""
    spans = [(token.start, token.end) for token in paste_tokens(draft)]
    if image := draft_image_span(draft):
        spans.append(image)
    return spans


def composer_paste(
    draft: str, caret: int, capture: PasteCapture, upload: Callable[[str], BlobPart | PasteRefusal]
) -> tuple[str, int, ComposerRefusal | PasteRefusal | None]:
    """Insert one finished bracketed paste: as text, as a ``[Pasted N lines]`` token, or refuse."""
    fits = len(draft.encode()) + capture.size <= COMPOSER_BYTES_MAX
    planned = plan_paste(
        draft, capture.text, capture.size, overflow=capture.overflow, fits_inline=fits, upload=upload
    )
    if isinstance(planned, PasteRefusal):
        return draft, caret, planned
    return composer_insert(draft, caret, planned.text)


def composer_line_move(draft: str, caret: int, direction: int) -> tuple[int, bool]:
    """Move the caret one draft line up (``-1``) or down (``1``), keeping its column.

    Returns ``(caret, moved)``; on the first line going up or the last going down nothing
    moves, and Up/Down fall through to input history.
    """
    start = draft.rfind("\n", 0, caret) + 1
    column = caret - start
    if direction < 0:
        if start == 0:
            return caret, False
        target_start = draft.rfind("\n", 0, start - 1) + 1
        target_end = start - 1
    else:
        end = draft.find("\n", caret)
        if end < 0:
            return caret, False
        target_start = end + 1
        newline = draft.find("\n", target_start)
        target_end = len(draft) if newline < 0 else newline
    return _snap(draft, min(target_start + column, target_end), left=True), True


def apply_composer_edit(
    draft: str, caret: int, action: str | int
) -> tuple[str, int, bool]:
    if action == "newline":
        inserted, moved, _ = composer_insert(draft, caret, "\n")
        return inserted, moved, True
    span_keys = (curses.KEY_LEFT, curses.KEY_RIGHT, 6, 8, 127, curses.KEY_BACKSPACE, curses.KEY_DC)
    for start, end in atomic_spans(draft) if action in span_keys else ():
        if start < caret <= end and action == curses.KEY_LEFT:
            return draft, start, True
        if caret == end and action in (8, 127, curses.KEY_BACKSPACE):
            return draft[:start] + draft[end:], start, True
        if start <= caret < end:
            if action in (curses.KEY_RIGHT, 6):
                return draft, end, True
            if caret == start and action == curses.KEY_DC:
                return draft[:start] + draft[end:], start, True
    if action == curses.KEY_LEFT:
        return draft, _cluster_before(draft, caret), True
    if action in (curses.KEY_RIGHT, 6):
        return draft, _cluster_after(draft, caret), True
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
            target = _cluster_before(draft, caret)
            return draft[:target] + draft[caret:], target, True
        return draft, caret, True
    if action == curses.KEY_DC:
        if caret < len(draft):
            return draft[:caret] + draft[_cluster_after(draft, caret) :], caret, True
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
        try:
            size = log_path.stat().st_size
        except FileNotFoundError:
            # The session directory can disappear during hangup. Keep the original exit.
            size = 0
        if size:
            sys.stderr.write(f"synth-code: terminal diagnostics were written to {log_path}\n")
            sys.stderr.flush()
        else:
            log_path.unlink(missing_ok=True)


class TerminalRequiredError(RuntimeError):
    """Typed refusal when an interactive curses surface is invoked without a TTY (SYN-6369)."""

    code = "tty_required"
    service = "synth-code-tui"
    stage = "run_curses"
    hint = (
        "Open the UI in an interactive terminal. For an existing run, use "
        "`synth-code describe` for status or `synth-code approvals --json` for pending approvals."
    )

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code,
            "service": self.service,
            "stage": self.stage,
            "detail": str(self),
            "hint": self.hint,
        }


def run_curses(fn, *args, mouse=False, state_dir: Path | None = None):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise TerminalRequiredError("Interactive terminal UI requires a TTY on stdin and stdout")
    with tty_diagnostics(terminal_log_path(state_dir)):
        return _run_curses(fn, *args, mouse=mouse)


def restore_curses(steps: tuple[Callable[[], object], ...]) -> None:
    """Run every curses restore step in order (SYN-6456).

    When the terminal is already gone, a step raises `curses.error`: there is nothing left
    to restore for that step, so it is skipped and the next one still runs. Without this,
    `nocbreak()` failing would skip `endwin()`, the termios restore and the tty modes.
    Any other exception is a defect and propagates.
    """
    for step in steps:
        try:
            step()
        except curses.error:
            continue


def _stop_cleanly(screen: curses.window, tty_fd: int) -> signal.Handlers | Callable | int | None:
    """Give the shell a plain terminal on Ctrl+Z, and take the screen again on `fg`. Returns the former handler."""
    from .external_editor import curses_suspended

    def stop(signum: int, _frame: object) -> None:
        with curses_suspended(screen, partial(os.write, tty_fd)):
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            signal.signal(signum, stop)

    former = signal.signal(signal.SIGTSTP, stop)
    return signal.SIG_DFL if former is None else former


def _run_curses(fn, *args, mouse=False, environ: Mapping[str, str] = os.environ):
    tty_fd, in_fd = sys.stdout.fileno(), sys.stdin.fileno()
    saved_out = termios.tcgetattr(tty_fd) if os.isatty(tty_fd) else None
    saved_in = termios.tcgetattr(in_fd) if os.isatty(in_fd) and in_fd != tty_fd else None
    screen = curses.initscr()
    custom_colors: list[int] = []
    modes = EnabledModes(tty_fd)

    def leave() -> None:
        """Leave the full screen and give the line settings back. A signal runs this too."""
        try:
            restore_curses((
                lambda: screen.keypad(False), curses.echo, curses.nl, curses.nocbreak, curses.endwin,
            ))
        except (OSError, termios.error):
            pass
        if saved_in is not None:
            try:
                termios.tcsetattr(in_fd, termios.TCSANOW, saved_in)
            except (OSError, termios.error):
                pass
        if saved_out is not None:
            try:
                termios.tcsetattr(tty_fd, termios.TCSANOW, saved_out)
            except (OSError, termios.error):
                pass

    modes.teardown.append(leave)
    try:
        curses.noecho()
        curses.cbreak()
        curses.nonl()
        for fd in {tty_fd, in_fd}:
            if os.isatty(fd):
                # Use the tty's disable value. NUL can occur in a paste.
                vdisable = os.fpathconf(fd, "PC_VDISABLE")
                raw_cc = termios.tcgetattr(fd)
                raw_cc[0] &= ~(termios.ICRNL | termios.IXON)
                raw_cc[3] &= ~(termios.ECHO | termios.ICANON)
                # On Darwin Ctrl+O otherwise discards the next screen updates.
                for control in (termios.VINTR, getattr(termios, "VDISCARD", termios.VINTR)):
                    raw_cc[6][control] = vdisable
                raw_cc[6][termios.VMIN], raw_cc[6][termios.VTIME] = 1, 0
                termios.tcsetattr(fd, termios.TCSANOW, raw_cc)
        curses.def_prog_mode()
        screen.keypad(True)
        if not environ.get("NO_COLOR") and curses.has_colors():
            curses.start_color()
            if environ.get("TERM_PROGRAM") == "rex" and curses.COLORS >= 256 and curses.can_change_color():
                # Rex's theme can remap indexed grays. These slots are used by user turns.
                for index, gray in ((234, 141), (236, 188), (254, 954)):
                    curses.init_color(index, gray, gray, gray)
                    custom_colors.append(index)
        if custom_colors:
            modes.enable(TtyMode.PALETTE, palette_slots=tuple(custom_colors))
        modes.enable(TtyMode.BRACKETED_PASTE)
        if mouse:
            modes.enable(TtyMode.MOUSE)
            modes.teardown.append(partial(signal.signal, signal.SIGTSTP, _stop_cleanly(screen, tty_fd)))
        with signal_restore(modes):
            return fn(screen, *args)
    finally:
        modes.restore()


class InputHistory:
    """Recall recorded chat messages while keeping the current draft and caret."""

    def __init__(self):
        self.entries: list[str] = []
        # Per entry, the sent parts when it carried a blob (``recalled_parts``), else ``None``.
        self.parts: list[tuple[dict, ...] | None] = []
        self.index: int | None = None
        self.end = 0
        self.draft = "", 0
        self.operation: str | None = None
        self.preview: str | None = None

    def observe(self, event):
        kind, payload = event["kind"], event["payload"]
        parts = None
        if kind == "input.received":
            # Plain prompt recall has no recipient. A steer still belongs to its
            # original turn, even after that turn finishes or the view restarts.
            if payload.get("delivery") == "turn_only":
                return
            written = written_parts(payload)
            text = input_text(written)
            if any(part["type"] == "blob" for part in written):
                parts = tuple(written)
        elif kind in {"user.message", "user.steer"} and "input_id" not in payload:
            text = payload["summary"]
        else:
            return
        if text:
            self.entries.append(text)
            self.parts.append(parts)

    def prepend(self, events):
        older = InputHistory()
        for event in events:
            older.observe(event)
        if older.entries:
            self.entries[:0] = older.entries
            self.parts[:0] = older.parts
            if self.index is not None:
                self.index += len(older.entries)
                self.end += len(older.entries)

    def recalled_parts(self) -> tuple[dict, ...] | None:
        """The sent parts of the entry ``move`` just recalled, when it carried a paste blob."""
        return None if self.index is None else self.parts[self.index]

    def for_resume(self, draft: str, caret: int, operation: str) -> tuple[str, int, str]:
        """Keep the unsent edit while browsing. An edited recall becomes its own draft."""
        if self.draft[0] and self.preview == draft and self.operation is not None:
            return *self.draft, self.operation
        return draft, caret, operation

    def reset(self):
        self.index = None
        self.draft = "", 0
        self.operation = None
        self.preview = None

    def move(self, direction, draft, caret, *, operation: str | None = None):
        if self.index is None:
            if direction > 0 or not self.entries:
                return None
            self.draft = draft, caret
            self.operation = operation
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
        self.preview = self.entries[index]
        return self.preview, len(self.preview)


@dataclass(frozen=True)
class ComposerView:
    lines: tuple[str, ...]
    cursor: tuple[int, int]


def composer_view(draft: str, caret: int, width: int, max_rows: int) -> ComposerView:
    """Soft-wrap the draft in terminal cells without changing the text or caret."""
    # Keep two cells for a wide glyph whenever the pane can display one.
    indent = max(0, min(2, width - 2))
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
        clusters = list(graphemes(word))
        span = sum(size for _, size in clusters)
        if not word.isspace() and used and budget - used < span <= budget:
            rows.append("")
            used = 0
        index = match.start()
        for cluster, size in clusters:
            if size > budget:
                cluster, size = "�", 1
            if used + size > budget:
                rows.append("")
                used = 0
                if word.isspace():
                    # The space a wrap falls on hangs at the row's end, never opening the next row
                    # one column in (qvb19, qve35, qve51: ` reading for the handoff?`).
                    if index <= pos < index + len(cluster):
                        cursor = len(rows) - 1, 0
                    index += len(cluster)
                    continue
            # A caret inside a cluster sits on it: the cluster is one glyph.
            if index <= pos < index + len(cluster):
                cursor = len(rows) - 1, used
            index += len(cluster)
            rows[-1] += cluster
            used += size

    row, column = cursor if cursor is not None else (len(rows) - 1, used)
    start = max(0, row - max_rows + 1)
    visible = tuple(
        ("› " if index == 0 else "  ")[:indent] + line
        for index, line in enumerate(rows[start : start + max_rows])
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
    "agent_ui": str,
    "notify": str,
    "operation": (str, type(None)),
    "draft_steering": (dict, type(None)),
    "manager_composer": (dict, type(None)),
}


def _read_saved_view(path: Path) -> dict:
    saved = json.loads(path.read_text())
    if not isinstance(saved, dict):
        raise TypeError("expected a view object")
    for name, field_type in _VIEW_FIELDS.items():
        if name in saved and not isinstance(saved[name], field_type):
            raise TypeError(f"invalid saved view field {name}")
    if saved.get("agent_ui", "on") not in {"on", "ask", "off"}:
        raise ValueError("Invalid agent UI policy")
    if "notify" in saved:
        notify_mode(saved["notify"])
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


def _view_basename(run: str, name: str) -> str:
    return hashlib.sha256(json.dumps([run, name]).encode()).hexdigest()


def saved_view_exists(state: Path, run: str, name: str) -> bool:
    """Whether RUN was ever opened in the view NAME."""
    lock = state / "views" / (_view_basename(run, name) + ".lock")
    return lock.is_file() and not lock.is_symlink()


def desktop_panels_enabled(state: Path, run: str) -> bool:
    # Ask needs a live terminal to handle the prompt. Never self-confirm on the Mac pipe.
    path = state / "views" / (_view_basename(run, "main") + ".json")
    try:
        return not path.is_symlink() and _read_saved_view(path).get("agent_ui", "on") == "on"
    except FileNotFoundError:
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False


def discard_view(_fields):
    """The explicit ephemeral view has no durable composer state."""


@contextmanager
def workspace_view(state: Path, run: str, name: str | None):
    if name is None:
        yield {}, discard_view
        return
    folder = state / "views"
    folder.mkdir(mode=0o700, exist_ok=True)
    basename = _view_basename(run, name)
    path = folder / (basename + ".json")
    with (folder / (basename + ".lock")).open("a") as lock:
        deadline = time.monotonic() + 0.2
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise WorkspaceViewBusy(
                        f"View {name!r} for run {run!r} is already open."
                    ) from exc
                time.sleep(0.01)
        previous = {}
        if path.exists():
            try:
                previous = _read_saved_view(path)
            except (TypeError, ValueError) as error:
                backup = path.with_suffix(f".corrupt-{uuid4().hex}.json")
                path.replace(backup)
                previous = {
                    "view_warning": failed_line(f"Saved view not readable · kept as {backup.name}", error)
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
    from .context_checkpoint import CHECKPOINT_LABEL
    from .file_edit_facts import is_file_edit
    from .renderer_events import EventKind
    from .side_quiet import ACTED_OUTCOME, SIDE_OUTCOME_KIND, is_quiet_side_message
    from .slash import public_role

    payload = event["payload"]
    if event["kind"] == SIDE_OUTCOME_KIND and payload.get("outcome") == ACTED_OUTCOME:
        recap = payload.get("recap") or {}
        text = recap.get("text") or f"Stored recap · {recap.get('text_ref', {}).get('bytes', 0)} bytes"
        return f"{public_role(payload['role'])}  acted · {text}"
    if event["kind"] == SIDE_OUTCOME_KIND or (
        event["kind"] == "message.completed" and is_quiet_side_message(payload)
    ):
        return f"{public_role(payload['role'])}  quiet check"
    if event["kind"] in (EventKind.RESEARCH_COMPARISON, EventKind.RESEARCH_COMPARISON_REJECTED):
        from .research_comparison import item as comparison_item

        if experiment := comparison_item(event):
            return " · ".join(filter(None, (experiment.get("label"), experiment["text"])))
        return "Experiment unavailable"
    if event["kind"] in (EventKind.GOAL_CHANGED, EventKind.PLAN_UPDATED):
        from .run_plan import summary

        return summary(payload)
    if event["kind"] == EventKind.CHECKPOINT_WRITTEN:
        return f"{public_role(payload['role'])}  {CHECKPOINT_LABEL}"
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
    if event["kind"] == "node.opened" and payload.get("class") == "subagent":
        title = f"Subagent {payload.get('display_name') or payload['node']}"
        return f"{title} · {goal}" if (goal := payload.get("goal")) else title
    if event["kind"] == "source.fact" and payload.get("source") == "native-workspace-scores":
        metrics = {row["name"]: row["value"] for row in payload["payload"].get("metrics", ())}
        if "Saved policy reward" in metrics:
            reward = metrics["Saved policy reward"]
            if reward is None:
                return "Saved policy · Unmeasured"
            delta = metrics.get("Saved policy delta")
            return f"Saved policy · Mean reward {reward:g}" + (f" · Delta {delta:+g}" if delta is not None else "")
        if (reward := metrics.get("Mean reward")) is not None:
            return f"Workspace evaluation · Mean reward {reward:g}" + (
                f" · Delta {delta:+g}" if (delta := metrics.get("Delta vs incumbent")) is not None else ""
            )
    if "pair" in payload:
        pair = payload["pair"]
        a = pair["baseline"] if pair["baseline"] is not None else "not scored"
        b = pair["candidate"] if pair["candidate"] is not None else "not scored"
        return f"{pair['seed']}  {pair['metric']}  {a} → {b}  {pair['disposition']}"
    if event["kind"] == "turn.finished":
        return f"{public_role(payload['role'])}  {code_label(payload['outcome']['kind'])}"
    return str(payload.get("summary", payload.get("target", payload.get("effect", ""))))


# Prompt-bearing kinds and the payload field holding the text `/event N` shows as prose,
# so a collapsed prompt or paste expands as its lines, not as an escaped JSON string.
_PROMPT_FIELDS = {
    "input.received": "parts",
    "user.message": "summary",
    "user.steer": "summary",
    "terminal.command": "summary",
    "step.checkpoint_written": "text",
}


def _prompt_text(event) -> tuple[str, str] | None:
    """The prompt text of a prompt-bearing event and the payload field it came from."""
    field = _PROMPT_FIELDS.get(event["kind"])
    if field is None:
        return None
    payload = event["payload"]
    if field == "parts":
        change = event.get("history_change") or {}
        block = {**payload, **(change.get("upsert") or {})}
        return (shown_input(block), field) if isinstance(block.get("parts"), list) else None
    text = payload.get(field)
    return (text, field) if isinstance(text, str) else None


def detail(event, width):
    title = f"{event['seq']}  {event['kind']}  ← {event['cause']}"
    payload = event["payload"]
    lines = [title]
    if (prompt := _prompt_text(event)) is not None:
        text, field = prompt
        lines += [*readable_draft(text).splitlines(), ""]
        payload = {key: value for key, value in payload.items() if key != field}
    lines += json.dumps(payload, ensure_ascii=False, indent=2).splitlines()
    # Every row fits the pane, however narrow: no floor wider than the width itself.
    return [
        piece
        for line in lines
        for piece in (wrap_cells(line, width) or [""])
    ]
