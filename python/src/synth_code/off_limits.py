"""Folders the person put off limits: no agent reads, searches or changes what is in one.

Actor: any agent, and every confined program one starts. Operation: list, read, search or write.
Resource: the folders in the person's own list. Authority: the person, who adds a folder at once and
takes one off here. An agent can ask to read a part for one command; that card is answered by a person
each time (``off_limits_reads`` in ``src/command_run.rs``).

The list lies in Synth Code's own folder, which no confined program opens, and is read again for each
start. A file or folder that the person labelled secret or do not train (`project_rules`) is closed in the same places,
and no card opens it: no model off this Mac may get it. So is every project whose own rule is stricter than that of the
session's project, also one inside it. ``off_limits_edit`` changes the list, and ``src/off_limits.rs`` reads the same list for the runtime's file tools. A list that cannot be
read closes everything: nothing starts and nothing is read until the person repairs it.

It does not cover programs that the person starts, tools of a connected server that runs elsewhere, or a
copy that already lies outside the folder.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Self

from .memory_paths import HOME_ENV
from .plain_file import decode, read

__all__ = ("LABELLED", "LIST", "NONE", "SCHEMA", "OffLimits", "OffLimitsUnreadable", "entries", "folded", "own_folders")

SCHEMA: Final = "synth-off-limits/v1"
LIST: Final = "off-limits.json"
LABELLED: Final = ("labelled by the person so that only a model on this Mac may read it, and none is set up here. "
                   "Work without it, or say why the task needs it. The person can change the label with /security label PATH private")


class OffLimitsUnreadable(ValueError):
    """The list says nothing, so nothing may be opened."""


@dataclass(frozen=True, slots=True)
class OffLimits:
    """The real folders on the list, in the order the person added them."""

    folders: tuple[Path, ...] = ()
    labelled: tuple[Path, ...] = ()  # closed by their own label, also when a card opens the folder around them
    projects: tuple[tuple[Path, str], ...] = ()  # stricter than the session's project, and what each is called

    @classmethod
    def of_person(cls, home: Path, environ: Mapping[str, str], project: Path | None) -> Self:
        """What HOME's person closed to a session of PROJECT. None: the person's own list, for no session. Raises
        OffLimitsUnreadable."""
        from .project_rules import RulesUnreadable, closed_files, stricter_projects

        try:
            labelled = closed_files(home, environ)
            stricter = () if project is None else stricter_projects(project, home, environ)
        except RulesUnreadable as error:
            raise OffLimitsUnreadable(str(error)) from error
        lists = (entries(folder / LIST) for folder in own_folders(home, environ))
        return cls(tuple(dict.fromkeys(Path(path) for listed in lists for path in listed)), labelled,
                   tuple((path, label.of_project) for path, label in stricter))

    @classmethod
    def here(cls, project: Path) -> Self:
        """What is closed to a session of PROJECT now."""
        return cls.of_person(Path.home(), os.environ, project)

    @property
    def without_card(self) -> tuple[Path, ...]:
        """What no card can open."""
        return (*self.labelled, *(path for path, _ in self.projects))

    @property
    def all(self) -> tuple[Path, ...]:
        return (*self.without_card, *self.folders)

    def holding(self, path: Path) -> Path | None:
        """The closed folder or labelled file that PATH is or lies in, with links followed and letter case ignored."""
        return self._around(path, self.all)

    def why(self, path: Path) -> str | None:
        """Why PATH is closed, for an agent and its person; None when it is not."""
        if self._around(path, self.labelled) is not None:
            return LABELLED
        for project, called in self.projects:
            if self._around(path, (project,)) is not None:
                return f"in a project that is stricter than this one: {project} is {called}; open a session there"
        return None if self.holding(path) is None else "in a folder the person put off limits"

    def by_label(self, path: Path) -> bool:
        """Whether a label closes PATH, its own or its project's, which no card can open."""
        return self._around(path, self.without_card) is not None

    @staticmethod
    def _around(path: Path, closed: Sequence[Path]) -> Path | None:
        if not closed:
            return None
        lines = {name: above for whole in (Path(os.path.abspath(path)), path.resolve()) for above in (whole, *whole.parents)
                 for name in (folded(above),)}
        for folder in closed:
            if folded(folder) in lines or any(_same(above, folder) for above in lines.values()):
                return folder
        return None

    def seatbelt_rules(self, params: dict[str, Path], *, writes: Iterable[Path] = (), opened: Sequence[Path] = ()) -> str:
        """Close every folder but the OPENED parts, which stay read-only. Place this last: it wins over an
        approved write to a folder around it. PARAMS gets the paths. WRITES are what the program may change:
        nothing above a closed folder in them gets another name, under which it would be open.
        """
        if not self.all:
            return ""
        params.update({f"open{i}": path for i, path in enumerate(opened)})
        but = "".join(f' (require-not (subpath (param "open{i}")))' for i in range(len(opened)))
        rules = ""
        for i, folder in enumerate(self.folders):
            params[f"closed{i}"] = folder
            place = f'(subpath (param "closed{i}"))'
            rules += (f"(deny file-read-data file-read-xattr process-exec* (require-all {place}{but}))\n"
                      f"(deny file-write* file-link {place})\n")
        changed = tuple(writes)
        for i, file in enumerate(self.without_card):
            params[f"label{i}"] = file
            place = f'(subpath (param "label{i}"))'
            rules += f"(deny file-read-data file-read-xattr process-exec* {place})\n(deny file-write* file-link {place})\n"
        above = dict.fromkeys(parent for folder in self.all for parent in folder.parents
                              if any(parent.is_relative_to(write) for write in changed))
        for i, parent in enumerate(above):
            params[f"over{i}"] = parent
            rules += f'(deny file-write-unlink (literal (param "over{i}")))\n'
        return rules

    def leaves(self, opened: Sequence[Path] = ()) -> Callable[[Path], bool]:
        """Whether a real path is still there under :meth:`bubblewrap_masks` with the same OPENED parts."""
        return lambda path: (not any(path.is_relative_to(file) for file in self.without_card)
                             and (not any(path.is_relative_to(folder) for folder in self.folders)
                                  or any(path.is_relative_to(part) for part in opened)))

    def bubblewrap_masks(self, opened: Sequence[Path] = (), *, within: Path | None = None) -> list[str]:
        """Show an empty folder in place of each one, then the OPENED parts read-only. With WITHIN, only
        the folders inside it: the program sees nothing else of the disk."""
        there = [folder for folder in self.folders if folder.is_dir() and (within is None or folder.is_relative_to(within))]
        seen = OffLimits(self.folders).leaves(opened)
        labelled = [file for file in self.without_card if file.exists() and seen(file) and (within is None or file.is_relative_to(within))]
        # `--bind`: `bubblewrap.relisted` makes a run of `--ro-bind /dev/null` anew, and would drop these.
        return [*(part for folder in there for part in ("--tmpfs", str(folder))),
                *(part for path in opened for part in ("--ro-bind", str(path), str(path))),
                *(part for file in labelled for part in (("--tmpfs", str(file)) if file.is_dir() else ("--bind", "/dev/null", str(file))))]


NONE: Final = OffLimits()


def folded(path: Path) -> str:
    return str(path).lower()


def _same(one: Path, other: Path) -> bool:
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def own_folders(home: Path, environ: Mapping[str, str]) -> tuple[Path, ...]:
    """Synth Code's own folders: the usual one, and where a variable moved it."""
    moved = environ.get(HOME_ENV, "").strip()
    usual = home / ".synth-code"
    return tuple(dict.fromkeys((usual, *((Path(moved).expanduser().absolute(),) if moved else ()))))


def entries(path: Path) -> dict[str, str]:
    """Each folder on the list at PATH, and since when."""
    try:
        raw = read(path)
        if raw is None:
            return {}
        kept = decode(raw)
        rows = kept["folders"]
        found = {row["path"]: row["since"] for row in rows}
        if set(kept) != {"schema", "folders"} or kept["schema"] != SCHEMA or any(set(row) != {"path", "since"} for row in rows):
            raise ValueError("fields")
        if any(not isinstance(name, str) or not name.startswith("/") or not isinstance(since, str) for name, since in found.items()):
            raise ValueError("paths")
    except NotADirectoryError:
        return {}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise OffLimitsUnreadable(f"The list of off-limits folders cannot be read, so agents open nothing · {path}") from error
    return found
