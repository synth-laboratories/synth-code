"""Which text a block's call may carry: one line whose every character a person can see."""
from __future__ import annotations

import unicodedata
from typing import Final

__all__ = ["plain_line"]

_JOINER: Final = "\u200d"
# What may stand between an emoji and its joiner: the picture form and the five skin tones.
_STYLES: Final = frozenset("\ufe0f\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff")
# Joined as "head shaking", but arrows by category.
_ARROWS: Final = frozenset("\u2194\u2195")


def _pictured(char: str) -> bool:
    return unicodedata.category(char) == "So" or char in _ARROWS


def plain_line(text: str) -> bool:
    """`str.isprintable`, except that a joiner may stand between two emoji: together they are one visible picture.

    A joiner anywhere else, a character that turns the direction of the text, and every other hidden one are refused:
    the person would read other words than the ones that go into the message.
    """
    for at, char in enumerate(text):
        if char != _JOINER:
            if not char.isprintable():
                return False
            continue
        before = text[:at].rstrip("".join(_STYLES))[-1:]
        after = text[at + 1:at + 2]
        if not (before and after and _pictured(before) and _pictured(after)):
            return False
    return True
