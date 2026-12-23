"""Give the terminal to a dialog that prints, such as a sign-in, and take it back after.

``view.tty_diagnostics`` sends stderr to a log for the whole session. A sign-in writes its link and
its code to stderr, so a person without a browser saw an empty screen until the code expired.
"""

from __future__ import annotations

import curses
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager

__all__ = ("lent_terminal", "printing_to_terminal")


@contextmanager
def lent_terminal() -> Iterator[None]:
    """Close the full screen, if one is open, while the dialog runs."""
    try:
        curses.def_prog_mode()
        curses.endwin()
    except curses.error:  # No full screen is open, so stderr is the caller's own.
        yield
        return
    try:
        with printing_to_terminal(sys.stdout.fileno(), sys.stderr.fileno()):
            yield
    finally:
        curses.reset_prog_mode()


@contextmanager
def printing_to_terminal(out: int, err: int) -> Iterator[None]:
    """What is written to ERR appears where OUT does, when OUT is a terminal and ERR is not."""
    if not os.isatty(out) or os.isatty(err):
        yield
        return
    sys.stderr.flush()
    log = os.dup(err)
    os.dup2(out, err)
    try:
        yield
    finally:
        sys.stderr.flush()
        os.dup2(log, err)
        os.close(log)
