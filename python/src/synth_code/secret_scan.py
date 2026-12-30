"""Find secrets in something that is about to leave: the shapes of `redact`, without the lines of code that only
name one (`token = request.token`).

It knows shapes. A password in a sentence, or a key in a picture or in packed bytes, passes: say so where a person
decides. It returns places and kinds, never a value.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from .redact import SecretKind, Span, spans

__all__ = ("Hit", "hits", "readable", "secrets")

_CODE: Final = frozenset("()[]{}<>$")
_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z_.:-]*[,;]?")  # an unquoted word without a digit names something
_NUMBER: Final = re.compile(r"[\d.,_]+")


@dataclass(frozen=True, slots=True)
class Hit:
    kind: SecretKind
    line: int


def _only_names_one(value: str) -> bool:
    """Whether the right side of an assignment is code and not a secret itself."""
    return value[:1] not in "\\'\"" and (
        any(sign in _CODE for sign in value) or bool(_NAME.fullmatch(value) or _NUMBER.fullmatch(value)))


def secrets(text: str, ordinary: Callable[[SecretKind, str], bool] | None = None) -> tuple[Span, ...]:
    """The places of TEXT that hold a secret, in order; none touches another. ORDINARY says which finds are none."""
    found: list[Span] = []
    for span in spans(text):
        if span.kind is SecretKind.ASSIGNMENT and _only_names_one(text[span.start:span.end]):
            continue
        if ordinary is not None and ordinary(span.kind, text[span.start:span.end]):
            continue
        if found and span.start < found[-1].end:
            last = found[-1]
            found[-1] = Span(last.kind, last.start, max(last.end, span.end))
        else:
            found.append(span)
    return tuple(found)


def readable(content: bytes) -> str | None:
    """CONTENT as text, or None when it is not text."""
    encoding = "utf-16" if content[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        text = content.decode(encoding)
    except UnicodeDecodeError:
        return None
    return None if "\0" in text else text


def hits(content: bytes) -> tuple[Hit, ...]:
    """The secrets in CONTENT with their lines. In bytes that are not text, only what stands there in plain letters."""
    text = readable(content)
    if text is None:
        text = content.decode("latin-1")
    # A page writes a quote as `&quot;`, behind which a shape hides.
    texts = dict.fromkeys((text, html.unescape(text)))
    return tuple(dict.fromkeys(Hit(span.kind, each.count("\n", 0, span.start) + 1) for each in texts for span in secrets(each)))
