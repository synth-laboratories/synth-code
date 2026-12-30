"""The text of a TeX source without the parts that TeX leaves out. A part that cannot be read for certain stays."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping

__all__ = ("printed_sources",)

_NAME = r"\\[a-zA-Z@]+"
_TOKEN = re.compile(
    r"(?P<comment>%[^\r\n]*)"
    # Printed as it stands, or the name of a condition that is not carried out.
    r"|(?P<literal>\\(?:verb\*?|lstinline)([^a-zA-Z\s*\[{])[^\r\n]*?\3"
    r"|\\(?:url|nolinkurl|path|href)\s*\{[^{}\r\n]*\}"
    rf"|\\(?:string|noexpand|newif)\s*{_NAME}|\\let\s*{_NAME}\s*=?\s*{_NAME})"
    r"|\\begin\s*\{(?P<environment>[a-zA-Z]+\*?)\}"
    rf"|(?P<command>{_NAME})|\\[\s\S]|(?P<brace>[{{}}])"
)
_BRACE = re.compile(r"\\[\s\S]|([{}])")
_LITERAL = frozenset({"verbatim", "verbatim*", "Verbatim", "Verbatim*", "lstlisting", "minted"})
_CONDITIONS = frozenset(
    "if ifcat ifnum ifdim ifodd ifvmode ifhmode ifmmode ifinner ifvoid ifhbox ifvbox ifx ifeof iftrue iffalse ifcase"
    " ifdefined ifcsname iffontchar".split()
)
_NEW_CONDITION = re.compile(r"\\newif\s*\\(if[a-zA-Z@]+)")
# A paper may give `comment` a meaning of its own, and then its text can be printed.
_OWN_COMMENT = re.compile(
    r"\\(?:includecomment|specialcomment|processcomment|[a-zA-Z]*[eE]nvironment)\*?\s*\{comment\}"
    r"|\\(?:def|let)\s*\\comment(?![a-zA-Z@])"
)


def printed_sources(sources: Mapping[str, str], paths: Iterable[str]) -> dict[str, str]:
    """The SOURCES at PATHS with spaces in place of what is not printed. Each line stays where it was."""
    conditions = _CONDITIONS.union(*(_NEW_CONDITION.findall(tex) for tex in sources.values()))
    has_comment = not any(_OWN_COMMENT.search(tex) for tex in sources.values())
    return {path: _printed(sources[path], conditions, has_comment) for path in paths}


def _printed(tex: str, conditions: Collection[str], has_comment: bool) -> str:
    left_out: list[tuple[int, int]] = []
    unclosed = set() if has_comment else {"comment"}
    # The start of the `\iffalse` that is open, with the conditions and braces open inside it.
    start: int | None = None
    depth = braces = at = 0
    while token := _TOKEN.search(tex, at):
        at = token.end()
        command = (token["command"] or "")[1:]
        if token["comment"]:
            left_out.append(token.span())
        elif start is None:
            name = token["environment"]
            if command == "iffalse":
                start, depth, braces = token.start(), 0, 0
            elif name is not None and (name == "comment" or name in _LITERAL) and name not in unclosed:
                closing = f"\\end{{{name}}}"
                end = tex.find(closing, at)
                if end < 0:
                    unclosed.add(name)
                elif name != "comment":
                    at = end + len(closing)
                elif _is_whole(tex, at, end):
                    at = end + len(closing)
                    left_out.append((token.start(), at))
        elif token["brace"]:
            braces += 1 if token["brace"] == "{" else -1
            if braces < 0:
                start = None
        elif token["literal"]:
            if re.search(r"%|\\(?:if|fi|else)", token["literal"]):
                start = None
        elif command == "fi" and depth:
            depth -= 1
        elif command == "fi" or (command == "else" and not depth):
            left_out.append((start, at))
            start = None
        elif command in conditions or command.startswith("if@"):
            depth += 1
        elif command.startswith("if") and command != "iff":
            start = None
    return _blank(tex, left_out)


def _is_whole(tex: str, start: int, end: int) -> bool:
    """False when the text closes a brace that it does not open: its start and end are parts of definitions."""
    braces = 0
    for found in _BRACE.finditer(tex, start, end):
        braces += {"{": 1, "}": -1}.get(found[1], 0)
        if braces < 0:
            return False
    return True


def _blank(tex: str, left_out: list[tuple[int, int]]) -> str:
    parts, at = [], 0
    for start, end in sorted(left_out):
        if end > at:
            start = max(start, at)
            parts += tex[at:start], re.sub(r"\S", " ", tex[start:end])
            at = end
    return "".join((*parts, tex[at:]))
