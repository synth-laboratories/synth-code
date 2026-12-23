"""The owner's notebook folders, and the notebook stores outside the open project that Linux closes.

Actor, operation and authority: as in ``private_notes.py``. Both systems close :func:`owner_folders`, and
``src/notebook_privacy.rs`` closes the same ones to direct reads and probes. macOS closes every store by
its name, so :func:`known_stores` is for Linux: Bubblewrap closes a path, not a name, and
nobody searches the whole disk before each command. So this module names the stores that Synth Code has a
record of, and those that lie on the way to a path the command itself names.

A store without such a record or name stays readable, and so does one whose record cannot be read:
a damaged journal of one project does not stop the commands of every other.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Final

from .limits import LIMITS
from .private_notes import STORES

__all__ = ("NotebookPlaces", "known_stores", "notebook_places", "owner_folders")

# Where `notebook_runtime` and `notebook_navigation` keep notebooks, on Linux too.
_APPLICATION: Final = ("Library", "Application Support", "Synth Code")
_PRIVATE_NOTES: Final = "Private notes"
_JOURNALS: Final = ("journal.sqlite", "*/journal.sqlite")
_CONNECTED_RUNS: Final = "mcp/state/notebook/run-*.json"
_BOUND: Final = "SELECT target FROM binding"
_SHARED: Final = "SELECT DISTINCT root FROM grants"
_BETWEEN_PATHS: Final = re.compile(r"""[\s;|&<>()'"`=,:]+""")
_HOME: Final = re.compile(r"^(~|\$HOME|\$\{HOME\})(?=/|$)")


@dataclass(frozen=True, slots=True)
class NotebookPlaces:
    """OWNERS hold a person's threads, grants and records; LIBRARIES hold notebooks."""

    owners: tuple[Path, ...] = ()
    libraries: tuple[Path, ...] = ()


def notebook_places(home: Path, environ: Mapping[str, str]) -> NotebookPlaces:
    """The usual places below HOME, and the ones that ENVIRON moves them to."""
    usual = home.joinpath(*_APPLICATION)
    owners, libraries = [usual / "Notebook", usual / "notebook-profile"], [usual / "notebooks"]
    for name, places in (("SYNTH_NOTEBOOK_STATE", owners), ("SYNTH_NOTEBOOK_LIBRARY", libraries)):
        if moved := environ.get(name):
            places.append(Path(os.path.abspath(moved)))
    return NotebookPlaces(tuple(owners), tuple(libraries))


def owner_folders(places: NotebookPlaces, states: Sequence[Path], workspace: Path, home: Path) -> tuple[Path, ...]:
    """The owner's folders, without links; one may not exist yet. STATES are Synth Code's own folders.

    A record that names a folder around the project or the home folder is no owner's folder.
    """
    recorded = _texts(run.get("owner") for run in _connected(states))
    return tuple(owner for owner in _folders(chain(places.owners, recorded))
                 if not any(path.is_relative_to(owner) for path in (workspace, home)))


def _connected(states: Iterable[Path]) -> Iterator[dict[str, object]]:
    return (run for state in states for run in _records(state, _CONNECTED_RUNS))


def known_stores(places: NotebookPlaces, states: Sequence[Path], workspace: Path, cwd: Path, home: Path,
                 program: Sequence[str]) -> tuple[Path, ...]:
    """The real folders to close on Linux, the owner's among them. PROGRAM is the command's words."""
    owners = owner_folders(places, states, workspace, home)
    folders = chain(
        workspace.parents,
        (target for state in states for name in _JOURNALS for journal in _found(state, name)
         for target in _rows(journal, _BOUND)),
        _texts(run.get("notes_root") for run in _connected(states)),
        (notes for owner in owners for notes in _notes(owner)),
        (notebook for library in places.libraries for pattern in ("*", f"{_PRIVATE_NOTES}/*")
         for notebook in _found(library, pattern)),
        _named(program, cwd, home),
    )
    stores = (folder / name for folder in _folders(folders) for name in STORES)
    return tuple(dict.fromkeys(path for path in chain(owners, stores) if _is_folder(path)))


def _is_folder(path: Path) -> bool:
    """A real folder. A store is never a link, and Bubblewrap cannot mount on one."""
    return os.path.isdir(path) and not os.path.islink(path)


def _folders(paths: Iterable[Path | str]) -> list[Path]:
    """The real absolute PATHS. One that no system call accepts opens nothing for a command either."""
    found: dict[Path, None] = {}
    for path in dict.fromkeys(map(Path, paths)):
        try:
            if path.is_absolute():
                found[path.resolve()] = None
        except (OSError, RuntimeError, ValueError):
            continue
    return list(found)


def _found(folder: Path, pattern: str) -> list[Path]:
    try:
        return sorted(folder.glob(pattern))
    except OSError:
        # Closed to this user and so to the command.
        return []


def _texts(values: Iterable[object]) -> Iterator[str]:
    return (value for value in values if isinstance(value, str))


def _rows(database: Path, query: str) -> list[str]:
    if not database.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True,
                                     timeout=LIMITS.runtimes_journal_timeout_seconds)) as connection:
            return list(_texts(value for (value,) in connection.execute(query)))
    except sqlite3.Error:
        return []


def _records(folder: Path, pattern: str) -> Iterator[dict[str, object]]:
    for path in _found(folder, pattern):
        try:
            with path.open("rb") as source:
                record = json.loads(source.read(LIMITS.notebook_run_locator_bytes_max))
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            yield record


def _notes(owner: Path) -> Iterator[str]:
    """The notebooks an owner's folder names: those of coding folders, and those shared with an agent."""
    for record in _records(owner, "notes-*.json"):
        notes = record.get("notes")
        if isinstance(notes, dict):
            yield from _texts((notes.get("path"),))
    yield from _rows(owner / "notebook-access.sqlite", _SHARED)


def _named(program: Sequence[str], cwd: Path, home: Path) -> Iterator[Path]:
    """Every folder on the way to a path in PROGRAM. Words are taken as written: a path that the command
    builds while it runs is not found.
    """
    for word in dict.fromkeys(chain.from_iterable(map(_words, program))):
        named = cwd / _HOME.sub(lambda _: str(home), word)
        for path in (Path(os.path.normpath(named)), *_folders((named,))):
            yield path
            yield from path.parents


def _words(text: str) -> list[str]:
    try:
        quoted = shlex.split(text)
    except ValueError:
        quoted = []
    return [word for word in (text, *quoted, *_BETWEEN_PATHS.split(text)) if word and "\0" not in word]
