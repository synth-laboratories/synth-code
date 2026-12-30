"""Which project a shared entry came from, and whether another project may read it in a turn (SUB-1520).

Actor: any agent. Operation: read an entry of the person's shared memory. Resource: the text of the project in which it was
written. Authority: the person's rules for both projects. The reader's requests follow the reader's rule, so an entry is shown
only where that rule is at least as strict as the one of its own project, and where that project lets every model of the
session have its text: the person's yes to a model holds in one project. A model that is not known is trusted least.

The record lies beside the memory, one file for each written text, named by the text's digest. A text that somebody changed
without it, or that an older version wrote, has no known project: it is held to the strictest rule that the person set for any
project. A record that is there and cannot be read says that the origin was known once, so its text counts as Local only.
A project's own entries and those checked in to it need no record. `src/memory_origin.rs` reads the same files.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Final

from .. import owner_file
from ..model_access import ModelAccessRefused, ModelAccessRequired, ModelClosed, Route, decide
from ..plain_file import canonical, decode, read
from ..project_rules import Label, ProjectRules, Rule, RulesUnreadable, rules_of
from ..route_trust import Security
from .paths import MemoryHome, Scope

if TYPE_CHECKING:
    from .store import ResolvedEntry

__all__ = ("FOLDER", "UNREADABLE", "Reader", "note", "projects_of")

FOLDER: Final = "memory-origins"
_SCHEMA: Final = "synth-memory-origin/v1"
_ANYWHERE: Final = Path("/")  # Every project lies in it, so its rules are all the rules there are.
# In place of the projects of a text whose record cannot be read. No project has this name: each is a full path.
UNREADABLE: Final = Path("?")
_UNKNOWN: Final = Route("unknown", "unknown")


def _file(home: MemoryHome, text: bytes) -> Path:
    return home.root.parent / FOLDER / f"{hashlib.sha256(text).hexdigest()}.json"


def projects_of(home: MemoryHome, text: bytes) -> frozenset[Path]:
    """The projects that TEXT, an entry's file, came from. Empty without a record, UNREADABLE for one that says nothing."""
    unreadable = frozenset({UNREADABLE})
    try:
        if (raw := read(_file(home, text))) is None:
            return frozenset()
        document = decode(raw)
        projects = document["projects"]
        if document["schema"] != _SCHEMA or set(document) != {"schema", "projects"} or not isinstance(projects, list):
            return unreadable
        found = frozenset(Path(project) for project in projects)
    except (OSError, ValueError, KeyError, TypeError):
        return unreadable
    return found if found and all(project.is_absolute() for project in found) else unreadable


def note(home: MemoryHome, before: bytes | None, after: bytes) -> None:
    """Record that AFTER, about to be written, comes from the project of HOME, and from those of the text BEFORE it.

    Without a project here, or without a known one for BEFORE, AFTER has no known one either. What cannot be read stays
    so: a change does not turn text that counts as Local only into this project's own.
    """
    earlier, there = frozenset() if before is None else projects_of(home, before), projects_of(home, after)
    if UNREADABLE in there:
        return
    if UNREADABLE in earlier:
        projects: list[str] = []  # a record that names no project says nothing, for older versions too
    elif home.repo is None or (before is not None and not earlier):
        return
    else:
        projects = sorted({str(project) for project in earlier | there} | {str(home.repo.resolve())})
    path = _file(home, after)
    with owner_file.exclusive(path.parent, "origins"):
        owner_file.replace(path, read(path), canonical({"schema": _SCHEMA, "projects": projects}))


def _covers(reader: ProjectRules, origin: ProjectRules) -> bool:
    return reader.label >= origin.label and (reader.label is Label.SECRET or reader.stopped >= origin.stopped)


class Reader:
    """The project that a turn works in, with its rule as it is now."""

    def __init__(self, home: MemoryHome) -> None:
        self._home = home
        self._rules = self._of(home.repo or _ANYWHERE)
        if home.repo is None and self._rules is not None and self._rules.others:
            # Without a project its rule is known only while the person has set none: then every project is private.
            self._rules = None

    @staticmethod
    def _of(project: Path) -> ProjectRules | None:
        if project == UNREADABLE:
            return ProjectRules(Rule(UNREADABLE, Label.SECRET))
        try:
            return rules_of(project, Path.home(), os.environ)
        except RulesUnreadable:
            return None

    def origin_unreadable(self, entry: ResolvedEntry) -> bool:
        """Whether ENTRY counts as Local only because nobody can say where it came from."""
        return entry.scope is Scope.USER and UNREADABLE in projects_of(self._home, entry.path.read_bytes())

    def may_read(self, entry: ResolvedEntry) -> bool:
        """Whether a turn here may show ENTRY. Rules that cannot be read show no shared entry."""
        if entry.scope is not Scope.USER:
            return True
        if self._rules is None:
            return False
        projects = projects_of(self._home, entry.path.read_bytes()) or {_ANYWHERE}
        here = None if self._home.repo is None else self._home.repo.resolve()
        return all((origin := self._of(project)) is not None and _covers(self._rules, origin) and self._sends(project)
                   for project in projects if project != here)

    def _sends(self, project: Path) -> bool:
        """Whether PROJECT lets each model here have its text."""
        routes = [Route(*route) for route in self._home.routes or ()] or [_UNKNOWN]
        if project == UNREADABLE:
            return all(route.trust.security is Security.THIS_MAC for route in routes)
        try:
            decide(project, routes)
        except (ModelAccessRefused, ModelAccessRequired, ModelClosed):
            return False
        return True
