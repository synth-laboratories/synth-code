"""Ask the terminal which background it draws on, so that colours fit it without a setting."""

from __future__ import annotations

import os
import re
import select
import sys
import time
from collections.abc import Callable, Mapping
from functools import partial

from .limits import LIMITS
from .terminal_palette import Ground
from .view import TerminalInput

# OSC 11 asks for the background. Every terminal answers the second question (DA1), including those
# that ignore the first, so its answer ends the wait.
_ASK = b"\x1b]11;?\x1b\\\x1b[c"
_BACKGROUND = re.compile(rb"\x1b\]11;rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})(?:\x07|\x1b\\)")
_ATTRIBUTES = re.compile(rb"\x1b\[\?[0-9;]*c")
_ANSWER_BYTES = LIMITS.terminal_ground_answer_bytes_max


def read_ground(answer: bytes) -> tuple[Ground, bytes]:
    """The background ANSWER names, and the bytes in it that the owner typed."""
    typed = _ATTRIBUTES.sub(b"", _BACKGROUND.sub(b"", answer, count=1), count=1)
    if (found := _BACKGROUND.search(answer)) is None:
        return Ground.UNKNOWN, typed
    red, green, blue = (int(part, 16) / (16 ** len(part) - 1) for part in found.groups())
    return (Ground.LIGHT if 0.299 * red + 0.587 * green + 0.114 * blue > 0.5 else Ground.DARK), typed


def ask_ground(keys: TerminalInput, environ: Mapping[str, str] = os.environ) -> Ground:
    """The terminal's own background; what the owner typed meanwhile stays in KEYS."""
    return begin_ground(keys, environ)()


def begin_ground(keys: TerminalInput, environ: Mapping[str, str] = os.environ) -> Callable[[], Ground]:
    """Issue one query. Let renderer imports use the terminal's response time."""
    chosen = environ.get("SYNTH_CODE_THEME", "auto").casefold() != "auto" or environ.get("NO_COLOR")
    if chosen or not (os.isatty(keys.fd) and sys.stdout.isatty()):
        return lambda: Ground.UNKNOWN
    os.write(sys.stdout.fileno(), _ASK)
    deadline = time.monotonic() + LIMITS.terminal_ground_wait_ms / 1000
    return partial(_finish_ground, keys, deadline)


def _finish_ground(keys: TerminalInput, deadline: float) -> Ground:
    answer = b""
    while _ATTRIBUTES.search(answer) is None and len(answer) < _ANSWER_BYTES:
        ready, _, _ = select.select([keys.fd], [], [], max(0.0, deadline - time.monotonic()))
        if not ready or not (chunk := os.read(keys.fd, _ANSWER_BYTES)):
            break
        answer += chunk
    ground, typed = read_ground(answer)
    keys.buf.extend(keys.utf8.decode(typed, False))
    return ground
