"""What a tool call does, in plain words with its object: `Read main.tex`, `List files`, `Run python3 analysis.py`.

The terminal's rows and the Mac app's steps take their words from here. A shell command that only reads, lists or
searches says so. Every other command, and one with a pipe, a redirect or a second command, shows its own first words.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from types import MappingProxyType

__all__ = ["FILE_TOOLS", "StepKind", "StepPhrase", "command_phrase", "file_phrase", "tool_kind"]


class StepKind(StrEnum):
    READ = "read"
    LIST = "list"
    SEARCH = "search"
    EDIT = "edit"
    COMMAND = "command"
    WEB = "web"
    DELEGATE = "delegate"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class StepPhrase:
    kind: StepKind
    running: str
    done: str
    # The file, folder, pattern or command by itself.
    subject: str = ""


_FILE_VERBS: Mapping[str, tuple[StepKind, str, str]] = MappingProxyType({
    "read_file": (StepKind.READ, "Reading", "Read"),
    "create_file": (StepKind.EDIT, "Creating", "Create"),
    "write_file": (StepKind.EDIT, "Writing", "Write"),
    "replace_file": (StepKind.EDIT, "Editing", "Edit"),
    "edit_file": (StepKind.EDIT, "Editing", "Edit"),
})
FILE_TOOLS = frozenset(_FILE_VERBS)

_SHELL = re.compile(r"(?:/\S*/)?(?:ba|da|z)?sh\s+-l?c\s+")
_ENTER_FOLDER = re.compile(r"cd\s+\S+\s*&&\s*")
# `2>/dev/null` and `2>&1` change nothing about what a command does.
_QUIET = re.compile(r"\s+2>\s*(?:/dev/null|&1)(?=\s|$)")
_WEB_PROGRAMS = frozenset({"curl", "wget"})
_WEB_TOOLS = frozenset({"web_search", "web_fetch", "web_open"})
_DELEGATE_TOOLS = frozenset({"delegate_subagents", "synth_agents/delegate_subagents"})
_OPERATORS = frozenset("|&;<>()`")
_CUT = "…"

# Options that take the next word, so that word is no file and no pattern.
_READ_VALUES = frozenset({"-n", "-c"})
_SEARCH_VALUES = frozenset({"-A", "-B", "-C", "-m", "-g", "-t", "-T", "--include", "--exclude", "--exclude-dir",
                            "--glob", "--type", "--max-count", "--context"})
_READERS = frozenset({"cat", "head", "tail", "nl"})
_SEARCHERS = frozenset({"grep", "egrep", "fgrep", "rg"})
# A search that starts a program, and a pattern that is not the first word.
_SEARCH_OTHER = ("--pre", "-e", "--regexp", "-f", "--file", "--files")
_FIND_ACTS = frozenset({"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf", "-fls", "-fprint0"})
_SED_PRINT = re.compile(r"\d+(?:,(?:\d+|\$))?p")


def file_phrase(tool: str, path: str | None) -> StepPhrase:
    """The words of a call to one of FILE_TOOLS. Without a path the object is `file`."""
    kind, running, done = _FILE_VERBS[tool]
    name = path or "file"
    return StepPhrase(kind, f"{running} {name}", f"{done} {name}", path or "")


def tool_kind(tool: str) -> StepKind:
    """The kind of a call that is neither a file nor a command."""
    if tool in _DELEGATE_TOOLS:
        return StepKind.DELEGATE
    return StepKind.WEB if tool in _WEB_TOOLS else StepKind.OTHER


def command_phrase(command: str | None) -> StepPhrase:
    if not command:
        return StepPhrase(StepKind.COMMAND, "Running command", "Run command")
    shown = _unwrapped(command)
    words = _words(shown)
    kind = StepKind.WEB if words and PurePosixPath(words[0]).name in _WEB_PROGRAMS else StepKind.COMMAND
    return (_known(words) if words else None) or StepPhrase(
        kind, f"Running {shown}", f"Run {shown}", shown)


def _unwrapped(command: str) -> str:
    """The command inside `sh -c '…'`, without the folder it first enters."""
    inner = command.strip()
    if match := _SHELL.match(inner):
        inner = inner[match.end():].strip()
        if len(inner) > 1 and inner[0] == inner[-1] and inner[0] in "'\"":
            inner = inner[1:-1]
    return _QUIET.sub("", _ENTER_FOLDER.sub("", inner, count=1)).strip() or command


def _words(command: str) -> list[str] | None:
    """The words of one simple command, or None when there is more to it or its end was cut."""
    if command.endswith(_CUT) or "`" in command or "$(" in command:
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return None
    return None if any(word and set(word) <= _OPERATORS for word in words) else words


def _known(words: Sequence[str]) -> StepPhrase | None:
    program, rest = PurePosixPath(words[0]).name, words[1:]
    if program == "git" and rest[:1] == ["grep"]:
        program, rest = "grep", rest[1:]
    if program == "ls":
        return _listed(_operands(rest, frozenset()))
    if program in _READERS:
        return _read(_operands(rest, _READ_VALUES if program in ("head", "tail") else frozenset()))
    if program == "sed" and len(rest) > 2 and rest[0] == "-n" and _SED_PRINT.fullmatch(rest[1]):
        return _read(rest[2:]) if not any(word.startswith("-") for word in rest[2:]) else None
    if program == "find" and not _FIND_ACTS.intersection(rest):
        return _found(rest)
    if program in _SEARCHERS and not any(word.split("=")[0] in _SEARCH_OTHER for word in rest):
        pattern = next(iter(_operands(rest, _SEARCH_VALUES)), None)
        return pattern and StepPhrase(StepKind.SEARCH, f"Searching for {pattern}", f"Search for {pattern}", pattern)
    return None


def _operands(words: Sequence[str], valued: frozenset[str]) -> list[str]:
    found, skip = [], False
    for word in words:
        if skip:
            skip = False
        elif word in valued:
            skip = True
        elif not word.startswith("-") or word == "-":
            found.append(word)
    return found


def _read(files: Sequence[str]) -> StepPhrase | None:
    if not files or "-" in files:
        return None
    names = ", ".join(files)
    return StepPhrase(StepKind.READ, f"Reading {names}", f"Read {names}", names)


def _listed(folders: Sequence[str]) -> StepPhrase:
    where = ", ".join(folder for folder in folders if folder not in (".", "./"))
    place = f" in {where}" if where else ""
    return StepPhrase(StepKind.LIST, f"Listing files{place}", f"List files{place}", where)


def _found(words: Sequence[str]) -> StepPhrase:
    for option in ("-name", "-iname", "-path"):
        if option in words[:-1]:
            name = words[words.index(option) + 1]
            return StepPhrase(StepKind.SEARCH, f"Finding {name}", f"Find {name}", name)
    start = next((index for index, word in enumerate(words) if word.startswith("-")), len(words))
    return _listed(words[:start])
