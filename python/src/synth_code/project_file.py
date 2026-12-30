"""One safe open for the project's own files that are read without anyone asking for them.

Actor: the client, on open or for a view. Operation: read. Resource: a file the opened folder
names. Authority: nobody approves these reads, so the file must be the project's own.

A path is resolved and checked first, then opened from the project folder one component at a time
without following a link. What is read is therefore the file that was checked, or nothing.
``src/project_file.rs`` is the same rule for the runtime; ``tests/test_project_file.py`` compares
the refusals.
"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from .credential_files import credential_file

__all__ = ("Head", "ProjectFileRefusal", "ProjectFileRefused", "open_folder", "read", "read_head", "read_text", "refusal_words")

_VERSION_CONTROL: Final = ".git"
_FOLDER: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# Without O_NONBLOCK, opening a named pipe waits for a writer.
_FILE: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class ProjectFileRefusal(StrEnum):
    """Why a project file was not read (``ProjectFileRefusal`` in Rust)."""

    CREDENTIAL = "project_file_credential"
    OUTSIDE = "project_file_outside"
    NOT_REGULAR = "project_file_not_regular"
    TOO_LARGE = "project_file_too_large"
    CHANGED = "project_file_changed"
    UNREADABLE = "project_file_unreadable"
    NOT_UTF8 = "project_file_not_utf8"
    LABELLED = "project_file_labelled"
    ORIGIN_UNREADABLE = "project_file_origin_unreadable"

    @property
    def words(self) -> str:
        return _WORDS[self]


_WORDS: Final = {
    ProjectFileRefusal.CREDENTIAL: "leads to a credentials file",
    ProjectFileRefusal.OUTSIDE: "leads out of this project",
    ProjectFileRefusal.NOT_REGULAR: "not an ordinary file",
    ProjectFileRefusal.TOO_LARGE: "too large",
    ProjectFileRefusal.CHANGED: "changed while it was read",
    ProjectFileRefusal.UNREADABLE: "cannot be read",
    ProjectFileRefusal.NOT_UTF8: "not text",
    ProjectFileRefusal.LABELLED: "its label is stricter than the project's",
    ProjectFileRefusal.ORIGIN_UNREADABLE: "counts as Local only, because the record of its project cannot be read",
}


def refusal_words(code: str) -> str:
    """The words for a recorded refusal; any other recorded state is shown as it is."""
    return _WORDS.get(code, code)  # a StrEnum key equals its value


class ProjectFileRefused(ValueError):
    def __init__(self, name: str, code: ProjectFileRefusal) -> None:
        super().__init__(f"{name} not read: {code.words}")
        self.name = name
        self.code = code


@dataclass(frozen=True, slots=True)
class Head:
    """The first bytes of a file, and the size of all of it."""

    data: bytes
    size: int

    @property
    def whole(self) -> bool:
        return len(self.data) == self.size


@dataclass(frozen=True, slots=True)
class _Located:
    """A file whose real place was checked; ``head`` reads that place or refuses."""

    name: str
    project: Path
    inside: Path

    def head(self, limit: int) -> Head | None:
        try:
            with open_folder(self.project, self.inside.parts[:-1]) as parent:
                descriptor = os.open(self.inside.name, _FILE, dir_fd=parent)
            try:
                info = os.fstat(descriptor)
                if stat.S_ISDIR(info.st_mode):
                    return None
                if not stat.S_ISREG(info.st_mode):
                    raise ProjectFileRefused(self.name, ProjectFileRefusal.NOT_REGULAR)
                with os.fdopen(os.dup(descriptor), "rb") as stream:
                    data = stream.read(limit)
            finally:
                os.close(descriptor)
        except OSError as error:
            # The checked path holds no link, so a link or a gap found while opening it is a change.
            moved = error.errno in (errno.ELOOP, errno.ENOENT, errno.ENOTDIR)
            code = ProjectFileRefusal.CHANGED if moved else ProjectFileRefusal.UNREADABLE
            raise ProjectFileRefused(self.name, code) from error
        return Head(data, max(info.st_size, len(data)))


def read_head(folder: Path, name: str | Path, *, limit: int) -> Head | None:
    """Up to ``limit`` bytes of ``name`` in ``folder``, or None when there is no such file.

    A folder of that name is no file.
    """
    located = _locate(folder, Path(name))
    return None if located is None else located.head(limit)


def read(folder: Path, name: str | Path, *, limit: int) -> bytes | None:
    """All of ``name`` in ``folder``, or None when there is no such file."""
    head = read_head(folder, name, limit=limit + 1)
    if head is None:
        return None
    if len(head.data) > limit:
        raise ProjectFileRefused(str(name), ProjectFileRefusal.TOO_LARGE)
    return head.data


def read_text(folder: Path, name: str | Path, *, limit: int) -> str | None:
    raw = read(folder, name, limit=limit)
    try:
        return None if raw is None else raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ProjectFileRefused(str(name), ProjectFileRefusal.NOT_UTF8) from error


@contextmanager
def open_folder(root: Path, parts: Sequence[str]) -> Iterator[int]:
    """A descriptor of ``root/parts``, reached without following a link below or at ``root``."""
    descriptor = os.open(root, _FOLDER)
    try:
        for part in parts:
            child = os.open(part, _FOLDER, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _locate(folder: Path, name: Path) -> _Located | None:
    named = folder / name
    try:
        real = named.resolve(strict=True)
        project = project_of(folder.resolve(strict=True))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, RuntimeError) as error:  # a loop of links is a RuntimeError before Python 3.13
        raise ProjectFileRefused(str(name), ProjectFileRefusal.UNREADABLE) from error
    if credential_file(str(named)) is not None or credential_file(str(real)) is not None:
        raise ProjectFileRefused(str(name), ProjectFileRefusal.CREDENTIAL)
    if _stricter(real, project):
        raise ProjectFileRefused(str(name), ProjectFileRefusal.LABELLED)
    if not real.is_relative_to(project):
        raise ProjectFileRefused(str(name), ProjectFileRefusal.OUTSIDE)
    inside = real.relative_to(project)
    # `.git/config` can hold a sign-in, and nothing in the folder is the project's own text.
    if any(part.lower() == _VERSION_CONTROL for part in inside.parts):
        raise ProjectFileRefused(str(name), ProjectFileRefusal.OUTSIDE)
    return _Located(str(name), project, inside) if inside.parts else None


def _stricter(real: Path, project: Path) -> bool:
    """Whether the person gave the file a stricter label than its project. Nobody asked for this read, so the file is
    left out, and the session keeps its own label."""
    from .project_rules import RulesUnreadable, rules_of

    try:
        rules = rules_of(project)
    except RulesUnreadable:
        return True
    return any(label > rules.label and real.is_relative_to(file) for rule in rules.all for file, label in rule.files)


def project_of(folder: Path) -> Path:
    """The repository that holds ``folder``, else ``folder``.

    A home folder kept in git is not the project of every folder below it.
    """
    home = Path.home().resolve()
    for parent in (folder, *folder.parents):
        if parent == home:
            break
        if os.path.lexists(parent / _VERSION_CONTROL):
            return parent
    return folder
