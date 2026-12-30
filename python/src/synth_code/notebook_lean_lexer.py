"""Passive Lean tokenizer that agrees with Lean on where comments and strings end.

The screen in ``notebook_lean_screen`` reads what this module leaves visible, so text that
Lean would run must never look like a comment or string here. Where Lean's longest-token
rule makes a boundary depend on imported notation, the scan records the place as ambiguous.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ("Literal", "Scan", "TheoryError", "Token", "scan")

# Lean's own identifier characters (Init/Meta/Defs.lean).
_LETTER_LIKE = (
    "\u03b1-\u03ba\u03bc-\u03c9\u0391-\u039f\u03a1\u03a2\u03a4-\u03a9\u03ca-\u03fb"
    "\u1f00-\u1ffe\u2100-\u214f\U0001d49c-\U0001d59f\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u00ff"
    "\u0100-\u017f"
)
_SUBSCRIPT = "\u2080-\u2089\u2090-\u209c\u1d62-\u1d6a\u2c7c"
_FIRST = f"A-Za-z_{_LETTER_LIKE}"
_COMPONENT = re.compile(rf"[{_FIRST}][0-9'!?{_FIRST}{_SUBSCRIPT}]*|«[^»]*»")
_IDENTIFIER_END = re.compile(rf"[0-9'!?{_FIRST}{_SUBSCRIPT}»]")
_RAW_STRING = re.compile(r'r(#*)"')
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"', re.DOTALL)
_CHARACTER = re.compile(r"'(?:[^\\]|\\(?:x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|.))'", re.DOTALL)
_COMMENT_EDGE = re.compile(r"/-|-/")
_SIMPLE_ESCAPED_NAME = re.compile(r"«[\w'!?.]+»")


class TheoryError(ValueError):
    """The selected Lean source or operation could not be verified."""


@dataclass(frozen=True, slots=True)
class Literal:
    start: int
    text: str
    raw: bool


@dataclass(frozen=True, slots=True)
class Token:
    """One identifier or word, including its dotted components."""

    start: int
    end: int
    components: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Scan:
    """``masked`` keeps every offset and line ending while comments and strings are blank."""

    masked: str
    tokens: tuple[Token, ...]
    strings: tuple[Literal, ...]
    ambiguous: tuple[int, ...]
    comments: tuple[tuple[int, int], ...]


def _blank(text: str) -> str:
    return "".join("\n" if character == "\n" else " " for character in text)


def _comment_end(text: str, start: int) -> int:
    depth = 0
    offset = start
    while edge := _COMMENT_EDGE.search(text, offset):
        depth += 1 if edge.group() == "/-" else -1
        offset = edge.end()
        if depth == 0:
            return offset
    raise TheoryError("unterminated Lean comment or string")


def _follows_token(text: str, offset: int) -> bool:
    """Whether no token that ends in a symbol could absorb the character at ``offset``."""
    if offset == 0:
        return True
    previous = text[offset - 1]
    return (
        previous.isspace()
        or previous in '()[]{}⟨⟩,;"'
        or _IDENTIFIER_END.match(previous) is not None
    )


def _starts_character(text: str, offset: int) -> bool:
    return offset == 0 or text[offset - 1].isspace() or text[offset - 1] in "([{⟨,;"


def scan(text: str) -> Scan:
    masked: list[str] = []
    tokens: list[Token] = []
    strings: list[Literal] = []
    ambiguous: list[int] = []
    comments: list[tuple[int, int]] = []
    offset = 0
    while offset < len(text):
        start = offset
        pair = text[offset : offset + 2]
        if pair in ("/-", "--"):
            if not _follows_token(text, offset) or text.startswith("/--/", offset):
                ambiguous.append(offset)
            if pair == "/-":
                offset = _comment_end(text, offset)
            else:
                newline = text.find("\n", offset)
                offset = len(text) if newline == -1 else newline
            comments.append((start, offset))
            masked.append(_blank(text[start:offset]))
        elif raw := _RAW_STRING.match(text, offset):
            closing = '"' + raw.group(1)
            finish = text.find(closing, raw.end())
            if finish == -1:
                raise TheoryError("unterminated Lean comment or string")
            strings.append(Literal(offset, text[raw.end() : finish], raw=True))
            offset = finish + len(closing)
            masked.append(_blank(text[start:offset]))
        elif text[offset] == '"':
            string = _STRING.match(text, offset)
            if string is None:
                raise TheoryError("unterminated Lean comment or string")
            strings.append(Literal(offset, string.group(1), raw=False))
            offset = string.end()
            masked.append(_blank(text[start:offset]))
        elif pair == "''":
            offset += 2
            masked.append(pair)
        elif character := _CHARACTER.match(text, offset):
            if _starts_character(text, offset):
                offset = character.end()
                masked.append(_blank(text[start:offset]))
            else:
                ambiguous.append(offset)
                offset += 1
                masked.append("'")
        elif component := _COMPONENT.match(text, offset):
            components = [component.group()]
            while text.startswith(".", component.end()) and (
                following := _COMPONENT.match(text, component.end() + 1)
            ):
                component = following
                components.append(component.group())
            offset = component.end()
            tokens.append(Token(start, offset, tuple(item.strip("«»") for item in components)))
            masked.append(
                ".".join(
                    item
                    if not item.startswith("«") or _SIMPLE_ESCAPED_NAME.fullmatch(item)
                    else "«" + re.sub(r"[^\n]", "_", item[1:-1]) + "»"
                    for item in components
                )
            )
        elif text[offset] == "«":
            raise TheoryError("unterminated Lean name")
        else:
            masked.append(text[offset])
            offset += 1
    return Scan("".join(masked), tuple(tokens), tuple(strings), tuple(ambiguous), tuple(comments))
