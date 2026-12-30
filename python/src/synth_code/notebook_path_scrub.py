"""Remove this Mac's own paths from text that leaves the notebook."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .math_builtins import BUILT_IN
from .notebook_path_end import path_end

__all__ = ["MachinePath", "PathKind", "json_passages", "machine_paths", "readings", "scrub_machine_paths", "without_machine_paths", "without_paths"]

_MARK = "[local-path]"

_MACHINE_PATHS = (
    re.compile(r"file://[^\s\"'<>)\]]+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home|private/var|private|tmp|var/folders|var|etc|Volumes)/[^\s\"'<>)\],;]+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])~/[^\s\"'<>)\],;]+"),
)

# A whole folder name may stand in brackets: `\(old)\`.
_NAME = r"(?:(?<=[\\/])\([^()\\/\"'\n]{1,64}\)(?=[\\/])|[^\s\"'<>)\],;\x00-\x1f])+"
_IN_BRACKETS = re.compile(r"\([^()\\/\"'\n]{1,64}\)")
_BRACKET_FOLDER = re.compile(_IN_BRACKETS.pattern + r"[\\/]+(?P<next>[^\s\\/()]{1,64})")
_CAPITAL_DRIVE = re.compile(r"(?<![A-Za-z0-9])[A-Z]:\Z")
_ESCAPED = re.compile(rb"(?:\\u[0-9A-Fa-f]{4})+")
_CONTROL = re.compile(r"[\x00-\x1f]")
# A drive letter at the start of a word, a colon, a separator (doubled in JSON), and the words that follow. A share is
# `\\server\share`, with every backslash doubled in JSON: other counts are a line break of LaTeX before a command.
_PLACE = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?:(?P<drive>[A-Za-z]:(?:/(?!/)|\\+))(?P<name>{_NAME})|/root/{_NAME})"
    rf"|(?<![\w\\&}}])\\\\(?:[\w.$-]{{2,}}\\|\\\\[\w.$-]{{2,}}\\\\)(?!\\)(?P<share>{_NAME})"
)
# Folders of Windows itself, and a plain name with a file ending: a path even between dollar signs.
_WINDOWS_FOLDER = re.compile(r"(?i)[A-Za-z]:(?:/|\\+)(?:users|windows|programdata|program|documents)(?![a-z{])")
_FILE_ENDING = re.compile(r"[\w. \\/-]*\w\.[a-z][a-z0-9]{1,4}")
_SEPARATORS = re.compile(r"\\+")
_WORD = re.compile(r"[A-Za-z]+")
# How papers name their own short commands: `\R`, `\RR`, `\Rn`.
_SHORT_MACRO = re.compile(r"[A-Z][A-Za-z]?")
# `.config`, `$Recycle.Bin`; a sign with less behind it is a command such as `\_`.
_MARKED_NAME = re.compile(r"[_.$#~@&%-]+[^\W_]{2}")
_MATH_ENVIRONMENT = r"\{(?:equation|align|alignat|flalign|gather|multline|eqnarray|displaymath|math)\*?\}"
_MATH_MARK = re.compile(
    rf"(?P<blank>\n[ \t\r]*\n|(?:\\n){{2}})|(?P<begin>(?<!\\)\\+begin{_MATH_ENVIRONMENT})|(?P<end>(?<!\\)\\+end{_MATH_ENVIRONMENT})"
    r"|(?<!\\)\\+(?:(?P<bracket>[()\[\]])|\$)|(?P<dollars>\$\$?)"
)
_CLOSES = {"(": ")", "[": "]"}
# What stands between two single dollar signs and is no formula: a quote, a line break, an amount of money before a word,
# or a value given to a variable of a shell.
_NO_FORMULA = re.compile(r"[^\"\n]*[\"\n]|\$\d[\d.,]*\s+\(?(?:[A-Za-z]{2}|[A-Za-z]:[/\\])|\$(?:\w+:)?\w{2,}\s*=")
_GIVEN = re.compile(r"(?:=\s*'?|')\Z")
# A map is rarely named like one of these, and a path in lower case mostly is.
_USUAL_DRIVES = frozenset("cde")
_PLAIN_NAME = re.compile(r"[\w.~@#%&-]+")


class PathKind(StrEnum):
    DRIVE = "windows_drive_path"
    SHARE = "windows_share_path"
    SYSTEM = "unix_system_path"


@dataclass(frozen=True, slots=True)
class MachinePath:
    kind: PathKind
    start: int
    end: int


def _opens_a_folder(text: str, mark: re.Match[str]) -> bool:
    """Whether MARK, a backslash before a bracket, is a separator of a path such as `C:\\(old)\\a` and opens no formula."""
    before = text[max(0, mark.start() - 3):mark.start()]
    if not before or not (before[-1] in ":)" or before[-1].isalnum()) or not (found := _BRACKET_FOLDER.match(text, mark.end() - 1)):
        return False
    return _CAPITAL_DRIVE.search(before) is not None or _names_a_file(found["next"])


def _formulas(text: str) -> Iterator[tuple[int, int]]:
    """Where the formulas of TEXT stand, in order. A blank line ends a formula that nobody closed."""
    start, awaited = 0, ""
    for mark in _MATH_MARK.finditer(text):
        kind = mark.lastgroup
        if kind is None:
            continue
        if kind == "blank":
            awaited = ""
            continue
        if kind == "bracket" and _opens_a_folder(text, mark):
            continue
        sign = mark[kind] if kind in ("bracket", "dollars") else kind
        before, after = text[mark.start() - 1:mark.start()], text[mark.end():mark.end() + 1]
        # Money and shell variables: `$5 and $6`, `$A;$B`.
        closes = sign != "$" or not (before.isspace() or after.isdigit() or after.isupper() or after == "_")
        if awaited and sign == awaited and closes and not (sign == "$" and _NO_FORMULA.match(text, start, mark.start())):
            yield start, mark.end()
            awaited = ""
        elif sign in ("$", "$$") and awaited in ("", "$"):
            start, awaited = mark.start(), "" if sign == "$" and (not after or after.isspace()) else sign
        elif not awaited and (sign == "begin" or sign in _CLOSES):
            start, awaited = mark.start(), _CLOSES.get(sign, "end")


def _names_a_file(part: str) -> bool:
    """Whether PART, which follows a backslash, is a file or folder and no command of LaTeX."""
    if word := _WORD.match(part):
        is_command = f"\\{word[0]}" in BUILT_IN or _SHORT_MACRO.fullmatch(word[0]) or part.startswith("{", word.end())
        return not is_command
    return part[0].isalnum() or _MARKED_NAME.match(part) is not None


def _is_share(found: re.Match[str], in_formula: bool) -> bool:
    name = found["share"]
    if in_formula:
        return _FILE_ENDING.fullmatch(name.rstrip(".:!?$`*\\")) is not None
    return _names_a_file(name)


def _is_plain_path(found: re.Match[str]) -> bool:
    """Whether the words between single dollars are folders and no commands: `D:\\data\\x`, or one folder that is given to a name.

    `x:\\Reals\\Actions` can be short commands of the paper, and `x:\\q\\a` too.
    """
    drive, name = found["drive"], found["name"].rstrip(".:!?$`*\\/")
    parts = [part for part in re.split(r"/" if drive[-1] == "/" else r"\\+", name) if part]
    if not parts or len(parts[0]) < 2 or not (drive[0].isupper() or drive[0] in _USUAL_DRIVES or parts[0][0].islower()):
        return False
    given = _GIVEN.search(found.string, max(0, found.start() - 4), found.start()) is not None
    return (given or len(parts) > 1) and all(_PLAIN_NAME.fullmatch(part) and _names_a_file(part) for part in parts)


def _is_path(found: re.Match[str], in_formula: bool, single: bool) -> bool:
    name = found["name"]
    parts = [part for part in _SEPARATORS.split(name) if part]
    if _WINDOWS_FOLDER.search(found[0]):
        return True
    if not parts:
        return False
    ends_as_file = _FILE_ENDING.fullmatch(name.rstrip(".:!?$`*\\")) is not None
    if in_formula:
        return (ends_as_file and _names_a_file(parts[0])) or (single and _is_plain_path(found))
    if ends_as_file or found[0][2] == "/":
        return True
    if _IN_BRACKETS.fullmatch(parts[0]):
        return any(_names_a_file(part) for part in parts[1:])
    first = _WORD.match(parts[0])
    if parts[0][0] in "{}|!:([" or (first and parts[0].startswith("{", first.end())):
        return False
    return any(_names_a_file(part) for part in parts)


def machine_paths(text: str) -> Iterator[MachinePath]:
    """Where the paths of Windows, of a server's share, and below `/root` stand. A map such as `f:\\mathbb{R}\\to X` is none.

    The one rule for every reader: who removes paths and who refuses them must agree.
    """
    formulas, formula, at = None, (0, 0), 0
    for found in _PLACE.finditer(text):
        if found.start() < at:
            continue
        if formulas is None:
            formulas = _formulas(text)
        while formula is not None and formula[1] <= found.start():
            formula = next(formulas, None)
        in_formula = formula is not None and formula[0] <= found.start()
        if found["drive"]:
            single = in_formula and text[formula[0]] == "$" != text[formula[0] + 1]
            kind, is_path = PathKind.DRIVE, _is_path(found, in_formula, single)
        elif found["share"]:
            kind, is_path = PathKind.SHARE, _is_share(found, in_formula)
        else:
            kind, is_path = PathKind.SYSTEM, True
        if is_path:
            at = path_end(text, found.start(), found.start() + len(found[0].rstrip("$\\")))
            yield MachinePath(kind, found.start(), at)


def readings(data: bytes) -> tuple[bytes, ...]:
    """DATA as it stands, and with the letters that its `\\uXXXX` escapes write. Both have the same lines."""
    def letters(run: re.Match[bytes]) -> bytes:
        words = bytes.fromhex(run[0].replace(b"\\u", b"").decode("ascii")).decode("utf-16-be", "replace")
        return _CONTROL.sub(" ", words).encode()

    written = _ESCAPED.sub(letters, data)
    return (data,) if written == data else (data, written)


def json_passages(serialized: str) -> Iterator[str]:
    """The texts of a JSON document as a reader sees them, names included. The lines of one text are read together."""
    waiting = [json.loads(serialized)]
    while waiting:
        value = waiting.pop()
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            yield from value
            waiting += value.values()
        elif isinstance(value, list):
            lines = value if all(isinstance(item, str) for item in value) else []
            if lines and all(line.endswith("\n") for line in lines[:-1]):
                yield "".join(lines)
            else:
                waiting += value


def _cut(text: str, places: list[tuple[int, int]], mark: str) -> str:
    kept, at = [], 0
    for start, end in places:
        kept += (text[at:start], mark)
        at = end
    return "".join((*kept, text[at:]))


def without_machine_paths(text: str, mark: str = _MARK) -> str:
    """TEXT without what `machine_paths` finds, read again until none is left: a removed path can end a formula."""
    while places := [(place.start, place.end) for place in machine_paths(text)]:
        text = _cut(text, places, mark)
    return text


def without_paths(text: str, pattern: re.Pattern[str], mark: str = _MARK) -> str:
    """TEXT with MARK for each path that PATTERN begins, to its end behind spaces."""
    places, at = [], 0
    for found in pattern.finditer(text):
        if found.start() >= at:
            at = path_end(text, *found.span())
            places.append((found.start(), at))
    return _cut(text, places, mark)


def scrub_machine_paths(text: str, *, project_root: Path | None = None, private_roots: tuple[Path, ...] = ()) -> str:
    """Remove host home/owner/tmp paths while keeping workspace-relative names readable."""
    if not text:
        return ""
    cleaned = text
    if project_root is not None:
        for variant in sorted({str(project_root), str(project_root.resolve())}, key=len, reverse=True):
            if variant and variant != "/":
                cleaned = cleaned.replace(variant + "/", "./").replace(variant, ".")
    roots = {v for k in ("HOME", "TMPDIR") if (v := os.environ.get(k, "").rstrip("/")) and v != "/"}
    for root in (Path.home(), *private_roots):
        roots.update(c for c in (str(root), str(root.resolve())) if c and c != "/")
    for candidate in sorted(roots, key=len, reverse=True):
        cleaned = without_paths(cleaned, re.compile(rf"{re.escape(candidate)}(?=[\w/-]){_NAME}")).replace(candidate, _MARK)
    for pattern in _MACHINE_PATHS:
        cleaned = without_paths(cleaned, pattern)
    return without_machine_paths(cleaned)
