"""The person's own rules inside Advisor's sandbox: which model may get the project, and who is blocked.

Actor: the launcher outside. Operation: it copies four small lists into the sandbox's home, and again when
the person changes one. Resource: those copies. Authority: the person's own files outside, which nothing
inside can reach. Without the copies the person's yes to a model stays unseen and no review could start.
Only rules that reach the reviewed project are copied, so the names of other projects stay outside.
"""

from __future__ import annotations

import os
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from . import company_blocks, model_access, project_rules, route_trust_overrides
from .limits import LIMITS
from .off_limits import HOME_ENV, folded, own_folders
from .plain_file import canonical, decode, read

__all__ = ("LISTS", "copy", "environment", "folders", "kept_current")

LISTS: Final = (project_rules.LIST, company_blocks.LIST, model_access.LIST, route_trust_overrides.LIST)
_PER_PROJECT: Final = ("projects", "allowed")  # the lists whose rows each name a project
_MOVED: Final = ".synth-code-moved"
_UNREADABLE: Final = b"unreadable"  # A list that says nothing refuses every request inside, as it does outside.
_LOOK_SECONDS: Final = LIMITS.journal_poll_seconds  # As often as the terminal looks for something new.


def folders(home: Path, environ: Mapping[str, str] = os.environ) -> tuple[Path, ...]:
    """Where the copies are in the sandbox's HOME: one folder for each of the person's own."""
    return tuple(home / name for name, _ in zip((".synth-code", _MOVED), own_folders(Path.home(), environ), strict=False))


def environment(home: Path, environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    """The variable that names the second folder inside, when the person moved theirs."""
    return {HOME_ENV: str(home / _MOVED)} if len(folders(home, environ)) > 1 else {}


def _reaches(row: Mapping[str, str], workspace: Path) -> bool:
    here, there = Path(folded(workspace)), Path(folded(row["project"]))
    return here.is_relative_to(there) or there.is_relative_to(here)


def _shown(path: Path, workspace: Path) -> bytes | None:
    try:
        if (raw := read(path)) is None:
            return None
        document = decode(raw)
        for name in _PER_PROJECT:
            if name in document:
                document[name] = [row for row in document[name] if _reaches(row, workspace)]
        return canonical(document)
    except NotADirectoryError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return _UNREADABLE


def _put(folder: int, name: str, value: bytes | None) -> None:
    """Replace NAME in the open FOLDER. What runs inside may put links there, and none is followed."""
    if value is None:
        try:
            os.unlink(name, dir_fd=folder)
        except FileNotFoundError:
            return
        return
    pending = f".pending-{name}-{secrets.token_hex(8)}"
    made = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        with os.fdopen(made, "wb") as file:
            file.write(value)
        os.replace(pending, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(pending, dir_fd=folder)
        raise


def _lists(workspace: Path) -> tuple[tuple[bytes | None, ...], ...]:
    return tuple(tuple(_shown(own / name, workspace) for name in LISTS) for own in own_folders(Path.home(), os.environ))


@contextmanager
def _opened(home: Path, folder: Path) -> Iterator[int]:
    inside = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.mkdir(folder.name, 0o700, dir_fd=inside)
        except FileExistsError:
            pass
        found = os.open(folder.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=inside)
        try:
            yield found
        finally:
            os.close(found)
    finally:
        os.close(inside)


def copy(home: Path, workspace: Path) -> tuple[tuple[bytes | None, ...], ...]:
    """Put the person's rules for WORKSPACE into the sandbox's HOME, and return what was put there. Raises OSError."""
    lists = _lists(workspace)
    for folder, values in zip(folders(home), lists, strict=True):
        with _opened(home, folder) as found:
            for name, value in zip(LISTS, values, strict=True):
                _put(found, name, value)
    return lists


@contextmanager
def kept_current(home: Path, workspace: Path, stop: Callable[[], None]) -> Iterator[None]:
    """Bring each later yes, no and block of the person inside within about a second. When that fails, STOP is called:
    an old yes must not outlive the person's no."""
    over, held = threading.Event(), copy(home, workspace)

    def follow() -> None:
        nonlocal held
        while not over.wait(_LOOK_SECONDS):
            try:
                if _lists(workspace) != held:
                    held = copy(home, workspace)
            except OSError:
                stop()
                return

    follower = threading.Thread(target=follow, name="advisor-rules", daemon=True)
    follower.start()
    try:
        yield
    finally:
        over.set()
        follower.join()
