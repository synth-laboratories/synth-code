"""Take the secrets, and the lines that stay on this Mac, out of a model request right before it leaves (SUB-1529, SUB-1538).

Actor: any agent or the notebook. Operation: send a finished request body. Resource: the secrets in the project's text.
Authority: none is needed to remove; nobody can switch it off. Every place that makes a request body passes it through
:func:`strip` last, so nothing is added after the look.

The body is JSON, and stays the same JSON: only the text between two quotes changes, and every other byte stays, so a
service still recognises the start of a conversation. The arguments of a tool call are JSON inside a text; they are
opened, and stay JSON too. A body that cannot be looked at does not leave.

The rules know the shapes of `redact`. Of `password = "..."` they take only a value that looks random (`plain_value`),
because an agent has to read ordinary code. They miss what has no shape: a password of plain words or in a sentence, a
name, an address, a key in a picture, in packed bytes or cut in parts. Say so where a person reads about it.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, Protocol

from .checked_text import CheckedText
from .plain_value import ordinary
from .redact import SecretKind, marker
from .secret_scan import secrets
from .this_mac_only import Lines

__all__ = ("SECRETS_REMOVED", "SECRETS_UNCHECKED", "Detector", "StripFailed", "Stripped", "hold_to", "keep_here", "kept_here", "remember", "strip", "without_lines")

SECRETS_UNCHECKED: Final = "secrets_unchecked"
SECRETS_REMOVED: Final = "secrets_removed"  # the notebook's event with the count
_STRING: Final = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"')
_AFTER_NAME: Final = re.compile(r"\s*:\s*")
_QUOTE_BEFORE: Final = re.compile(r"\\?[\"']")
_QUOTE_AFTER: Final = re.compile(r"\\?[\"']$")
# These take their meaning from the name before them: `"password": "..."`.
_NAMED: Final = frozenset({SecretKind.ASSIGNMENT, SecretKind.BASIC, SecretKind.COOKIE})
_NAMES_ONE: Final = re.compile(r"(?i)api[_-]?key|secret|token|passw|authorization|cookie")
# Only a complete, padded RFC 4648 body may bypass the text scanner.
_PICTURE: Final = re.compile(r"data:image/[a-z0-9+.-]+;base64,([A-Za-z0-9+/]++={0,2})\Z")
_CHECKED_CHARS_MIN: Final = 200  # a shorter text is looked at faster than it is found again
_FOUND: Final = "[REDACTED:detector]"
_MARK: Final = re.compile(r"\[(?:REDACTED|redacted):[a-z_]+\]")  # ours, and the one of the notebook's review


class StripFailed(ValueError):
    """The body could not be looked at, so it may not leave."""

    code: Final = SECRETS_UNCHECKED


class Detector(Protocol):
    """A model on this Mac that finds more, such as names. It returns places, so it can remove and never allow.

    None is part of Synth Code and nothing is downloaded: whoever adds one passes it to :func:`strip`.
    """

    def __call__(self, text: str) -> Iterable[tuple[int, int]]:
        """The start and the end of each place in TEXT that must not leave."""


@dataclass(frozen=True, slots=True)
class Stripped:
    body: bytes
    count: int  # different secrets that were taken out; one that stands there twice counts once


_checked = CheckedText()


def remember(checked: CheckedText) -> None:
    """Use CHECKED in this process. The programs that make one request each call it with `checked_text.saved`."""
    global _checked
    _checked = checked


_here = Lines()
_leaves = True
_changing = threading.Lock()


def keep_here(lines: Iterable[str], *, leaves: bool = True) -> None:
    """Take LINES out of every body of this process from now on. LEAVES is false when its one model runs on this Mac."""
    global _here, _leaves
    with _changing:
        _leaves = leaves
        if not (new := tuple(lines)) or set(new) <= set(_here.known):
            return
        _here = Lines((*_here.known, *new))


def kept_here() -> Lines:
    return _here


_only: frozenset[str] | None = None
# These say what an item is and hold no text of a person.
_FORM: Final = frozenset({"type", "role", "status", "id", "call_id", "name", "effort"})
_TALK: Final = ("instructions", "system", "input", "messages", "tools")


def _leaves_of(value: object, name: str = "") -> Iterable[str]:
    if isinstance(value, str):
        yield from () if name in _FORM else (value,)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _leaves_of(item, key)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _leaves_of(item, name)


def hold_to(admitted: object) -> None:
    """From now on this process sends no body with a text that is not one of ADMITTED, for a session that is made from one
    package (`lab_session`). What else would be added on the way, such as a note or a picture, stops the request."""
    global _only
    with _changing:
        texts = frozenset(_leaves_of(admitted))
        _only = texts if _only is None else _only & texts


def _held(body: Mapping[str, object]) -> bool:
    return _only is None or set(_leaves_of({name: body[name] for name in _TALK if name in body})) <= {*_only, ""}


def without_lines(value: object) -> object:
    """VALUE, plain data for a program that may send it on, with none of the lines in any text."""
    if isinstance(value, str):
        return _here.out_of(value)
    if isinstance(value, Mapping):
        return {_here.out_of(key): without_lines(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [without_lines(item) for item in value]
    return value


def strip(body: bytes, detector: Detector | None = None) -> Stripped:
    """BODY without the secrets that the rules know, the places that DETECTOR adds and the lines of :func:`keep_here`.
    Raises StripFailed."""
    look = _Look(detector)
    try:
        text = body.decode()
        if not _held(json.loads(text)):
            raise ValueError("a text that the package does not hold")
        clean = look.document(text)
        _checked.save()
        if clean == text:
            return Stripped(body, 0)
        json.loads(clean)
        return Stripped(clean.encode(), len(look.removed))
    except Exception as error:  # whatever breaks here, a detector included, the body stays
        raise StripFailed(f"The check for secrets broke, so nothing was sent · {type(error).__name__}") from error


class _Look:
    def __init__(self, detector: Detector | None) -> None:
        self._detector = detector
        self._lines = _here if _leaves else Lines()
        self.removed: set[str] = set()

    def document(self, text: str) -> str:
        """TEXT, which is JSON, with each of its strings looked at."""
        parts: list[str] = []
        done, name = 0, None  # `name` is the string before a colon, for the value right after it
        for found in _STRING.finditer(text):
            token = found.group()
            value = name is not None and found.start() == name[1] and _NAMES_ONE.search(name[0]) is not None
            clean = self._seen(name[0] if value else None, token)
            parts += (text[done:found.start()], clean)
            done = found.end()
            colon = None if name is not None and found.start() == name[1] else _AFTER_NAME.match(text, done)
            name = None if colon is None else (token, colon.end())
        return "".join((*parts, text[done:]))

    def _seen(self, name: str | None, token: str) -> str:
        """TOKEN looked at, unless this same text was looked at before and held nothing."""
        if self._lines and (kept := self._lines.out_of(text := json.loads(token))) != text:
            token = json.dumps(kept)
        known = f"{name or ''}:{token}"
        keep = self._detector is None and len(token) >= _CHECKED_CHARS_MIN
        if keep and _checked.holds(known):
            return token
        clean = self._string(token) if name is None else self._value(name, token)
        if keep and clean == token:
            _checked.add(known)
        return clean

    def _value(self, name: str, token: str) -> str:
        """TOKEN, the value of NAME: whole, when the name says that it is a secret."""
        before = f"{name}: "
        value = json.loads(token)
        # The secret is the value itself, from its first letter or right after `Basic`; one further on is a part of a text.
        first = len(before) + (len('"Basic ') if value.lower().startswith("basic ") else 1)
        kind = next((span.kind for span in secrets(before + token, ordinary)
                     if span.kind in _NAMED and span.start <= first and span.end > len(before)), None)
        if kind is not None and "\n" not in value:  # A value of more lines is a text, and is looked at by itself.
            self.removed.add(value)
            return json.dumps(marker(kind))
        return self._string(token)

    def _string(self, token: str) -> str:
        text = json.loads(token)
        clean = self._text(text)
        return token if clean == text else json.dumps(clean)

    def _text(self, text: str) -> str:
        if (image := _PICTURE.fullmatch(text)) and (image.end(1) - image.start(1)) % 4 == 0:
            return text
        if text.lstrip()[:1] in ("{", "[") and _is_json(text):
            return self.document(text)
        marks = [found.span() for found in _MARK.finditer(text)]
        places = [(*_inside(text, span.start, span.end), marker(span.kind)) for span in secrets(text, ordinary)]
        if self._detector is not None:
            places += [(*self._place(text, start, end), _FOUND) for start, end in self._detector(text)]
        parts: list[str] = []
        done = 0
        for start, end, mark in sorted(places):
            start = next((after for before, after in marks if before <= start < after), start)
            if end <= max(start, done):
                continue
            self.removed.add(text[start:end])
            parts += (text[done:max(start, done)], mark if start >= done else "")
            done = end
        return "".join((*parts, text[done:]))

    @staticmethod
    def _place(text: str, start: int, end: int) -> tuple[int, int]:
        if not 0 <= start < end <= len(text):
            raise ValueError("a place outside the text")
        return start, end


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _inside(text: str, start: int, end: int) -> tuple[int, int]:
    """The place without the quotes around it, so that code and JSON in a text keep their form."""
    if (before := _QUOTE_BEFORE.match(text, start, end)) is not None and before.end() < end:
        start = before.end()
        if (after := _QUOTE_AFTER.search(text, start, end)) is not None and after.start() > start:
            end = after.start()
    return start, end
