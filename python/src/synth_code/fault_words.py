"""Why something did not happen, in words for one line on a screen.

A failure is typed for programs: a refusal code, a wire fault, an operating system error. No
line shows that type. `why` says it in words, and `failed_line` puts it behind the action.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from typing import Final

from .client import Rejected
from .labels import known_refusal, plain_sentence
from .runtime_refusal import RuntimeUnreachable
from .transport import CommandCapacity
from .wire import WireError

__all__ = ["CONNECTION_LOST", "NOT_READABLE", "failed_line", "link_notice", "notice", "why"]

CONNECTION_LOST: Final = "connection to Synth Code lost"
NO_ANSWER: Final = "no answer in time"
NOT_READABLE: Final = "answer not readable"
_BUSY: Final = "too many requests at once"
NOT_DONE: Final = "Not done"

# In order: a narrower error stands before the one it derives from.
_SYSTEM_WORDS: Final[tuple[tuple[type[BaseException], str], ...]] = (
    (subprocess.TimeoutExpired, NO_ANSWER),
    (TimeoutError, NO_ANSWER),
    (subprocess.CalledProcessError, "the program failed"),
    (CommandCapacity, _BUSY),
    (RuntimeUnreachable, CONNECTION_LOST),
    (ConnectionError, CONNECTION_LOST),
    (FileNotFoundError, "file not found"),
    (FileExistsError, "file already exists"),
    (PermissionError, "file access denied"),
    (IsADirectoryError, "that is a folder"),
    (NotADirectoryError, "that is not a folder"),
    (sqlite3.Error, "history not readable"),
    (json.JSONDecodeError, NOT_READABLE),
    (UnicodeError, NOT_READABLE),
    (WireError, NOT_READABLE),
    (KeyError, NOT_READABLE),
    (TypeError, NOT_READABLE),
)


def _refusal_code(error: Rejected) -> str | None:
    for detail in (error.refusal, error.fault):
        if isinstance(detail, dict) and isinstance(code := detail.get("code"), str):
            return code
    return None


def why(error: BaseException | str) -> str:
    """The reason in words, or "" when only a code is known: the caller's action then stands alone."""
    if isinstance(error, Rejected) and (code := _refusal_code(error)) is not None and (words := known_refusal(code)):
        return words
    if isinstance(error, BaseException) and not isinstance(error, Rejected):
        for kind, words in _SYSTEM_WORDS:
            if isinstance(error, kind):
                return words
        if isinstance(error, OSError) and error.strerror:
            return error.strerror[:1].lower() + error.strerror[1:]
    said = str(error).strip()
    return known_refusal(said.partition(":")[0]) or plain_sentence(said)


def link_notice(error: BaseException | str) -> str:
    """What a dropped journal link adds to the footer's `Reconnecting…`: nothing, when only the link is down."""
    return "" if isinstance(error, OSError) else notice(error)


def failed_line(action: str, error: BaseException | str) -> str:
    """`Not stopped · session has ended`: ACTION and why."""
    return " · ".join(filter(None, (action, why(error))))


def notice(error: BaseException | str) -> str:
    """The reason as a line of its own."""
    words = why(error)
    if not words:
        return NOT_DONE
    # A model or file name keeps its own first letter.
    return words[0].upper() + words[1:] if words.split(maxsplit=1)[0].isalpha() else words


def crash_line(error: BaseException) -> str:
    """A command that broke: why, and the file when the system names one."""
    where = f": {error.filename}" if isinstance(error, OSError) and error.filename else ""
    return failed_line(NOT_DONE, error) + where
