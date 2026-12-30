"""The lines of a SECURITY.md that are marked "This Mac only", for the notebook, which has no runtime to find them (SUB-1538).

``src/turn_context/security_md.rs`` does the same for agents. Both read ``schema/this_mac_only.json`` as their test, so
neither can part a file in another way. Agents get the lines beside each request; see ``this_mac_only``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from .limits import LIMITS
from .off_limits import own_folders
from .project_file import project_of, read_text

__all__ = ("FILE_NAME", "Split", "private_lines", "split")

FOLDER: Final = ".synth-code"
FILE_NAME: Final = "SECURITY.md"
MARK: Final = "this mac only"
_LOOSE: Final = "()[]{}:;,*_-–—·<>!`"


@dataclass(slots=True)
class Split:
    """A file's text for every route, and the lines that stay on this Mac."""

    shared: str = ""
    this_mac: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Block:
    item: int | None
    section: bool
    lines: list[str] = field(default_factory=list)


def _words(text: str) -> str:
    return " ".join("".join(char if char.isalnum() else " " for char in text).split()).lower()


def _indent(line: str) -> int:
    return sum(4 if char == "\t" else 1 for char in line[:len(line) - len(line.lstrip())])


def _heading(line: str) -> int | None:
    text = line.lstrip()
    level = len(text) - len(text.lstrip("#"))
    ends = len(text) == level or text[level].isspace()
    return level if 1 <= level <= 6 and ends and _indent(line) < 4 else None


def _item(line: str) -> str | None:
    text = line.lstrip()
    digits = len(text) - len(text.lstrip("0123456789"))
    if text[digits:digits + 1] not in ((".", ")") if digits else ("-", "*", "+")):
        return None
    rest = text[digits + 1:]
    return rest.lstrip() if not rest or rest[0].isspace() else None


def _fence(line: str) -> tuple[str, int, str] | None:
    text = line.strip()
    mark = text[:1]
    if mark not in ("`", "~") or not mark:
        return None
    length = len(text) - len(text.lstrip(mark))
    return (mark, length, text[length:]) if length >= 3 and mark not in text[length:] else None


def _lines(text: str) -> list[str]:
    lines = text.split("\n")
    if not lines[-1]:
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def split(text: str) -> Split:
    """Part TEXT by the rules that ``split`` in ``security_md.rs`` explains. In doubt more is kept, never less."""
    blocks: list[_Block] = []
    section: int | None = None
    fence: tuple[str, int] | None = None
    gap = True
    for line in _lines(text):
        if fence is not None:
            blocks[-1].lines.append(line)
            closes = _fence(line)
            if closes is not None and closes[0] == fence[0] and closes[1] >= fence[1] and not closes[2]:
                fence = None
            continue
        if not line.strip():
            gap = True
            if blocks:
                blocks[-1].lines.append(line)
            continue
        level = _heading(line)
        if level is not None:
            if section is not None and level <= section:
                section = None
            if section is None and MARK in _words(line):
                section = level
        elif section is None and _words(line) == MARK:
            section = 6
        last = blocks[-1] if blocks else None
        below = last is not None and last.item is not None and _indent(line) > last.item
        if (last is None or level is not None or not below and (gap or _item(line) is not None)
                or last.section != (section is not None) or _heading(last.lines[0]) is not None):
            blocks.append(_Block(None if _item(line) is None else _indent(line), section is not None))
        blocks[-1].lines.append(line)
        opened = _fence(line)
        fence = None if opened is None else (opened[0], opened[1])
        gap = False
    parts = Split()
    for block in blocks:
        if block.section or MARK in _words(" ".join(block.lines)):
            parts.this_mac += (text for line in block.lines for text in _kept(line))
        else:
            parts.shared += "".join(f"{line}\n" for line in block.lines)
    return parts


def _kept(line: str) -> Iterator[str]:
    """The texts of LINE that may not leave this Mac: the line, and its parts beside the mark."""
    item = _item(line)
    bare = (line if item is None else item).strip().lstrip("#").strip()
    at = bare.lower().find(MARK)
    for text in (bare, *(() if at < 0 else (bare[:at], bare[at + len(MARK):]))):
        while (cut := text.strip().strip(_LOOSE)) != text:
            text = cut
        if _words(text) not in ("", MARK):
            yield text


def private_lines(project: Path) -> tuple[str, ...]:
    """Every line that the person's or PROJECT's files keep on this Mac. Raises ProjectFileRefused."""
    own = own_folders(Path.home(), os.environ)
    real = project.resolve()
    root = project_of(real)
    places = [(folder, Path(FILE_NAME)) for folder in own]
    places += ((folder, Path(FOLDER, FILE_NAME)) for folder in (real, *real.parents)
               if folder.is_relative_to(root) and folder / FOLDER not in own)
    texts = (read_text(folder, name, limit=LIMITS.security_preferences_bytes_max) for folder, name in places if folder.is_dir())
    return tuple(dict.fromkeys(line for text in texts if text is not None for line in split(text).this_mac))
