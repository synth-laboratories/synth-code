"""``@`` file mentions: a workspace path completion beside the slash choices (SYN-6455).

Typing ``@`` (at the start of the draft or after whitespace) opens a menu of workspace
paths. The listing honours the project's ignore files through :mod:`.project_git`; a workspace that is not a git checkout is walked with dot
directories skipped. Either way it holds at most ``MENTION_PATHS_MAX`` paths and is read
once per session, on the first ``@``. Accepting a choice replaces ``@query`` with
``@path `` as plain draft text: no token, no attachment.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .project_git import GitRead, GitRefused, opened

__all__ = [
    "MENTION_LISTING_TIMEOUT_S",
    "MENTION_PATHS_MAX",
    "MENU_TITLE",
    "PATH_CHOICE",
    "ListingSource",
    "PathChoice",
    "PathListing",
    "WorkspacePaths",
    "accept_mention",
    "list_workspace",
    "mention_choices",
    "mention_query",
]

MENTION_PATHS_MAX = LIMITS.mention_paths_max
MENTION_LISTING_TIMEOUT_S = LIMITS.mention_listing_timeout_seconds
MENU_TITLE = "Files"
_MENTION = "@"
_LISTING_BYTES_MAX = MENTION_PATHS_MAX * 1024


@dataclass(frozen=True, slots=True)
class PathChoice:
    """Menu spec of one ``@`` path; carries ``help`` like ``CommandSpec`` so one menu paints both."""

    help: str = ""


PATH_CHOICE = PathChoice()


class ListingSource(StrEnum):
    GIT = "git"
    WALK = "walk"
    # Named absence: no workspace, or git refused; the menu stays closed.
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class PathListing:
    paths: tuple[str, ...]
    source: ListingSource
    truncated: bool = False
    detail: str = ""


def _capped(paths, cap: int) -> tuple[tuple[str, ...], bool]:
    kept: list[str] = []
    for path in paths:
        if len(kept) == cap:
            return tuple(kept), True
        kept.append(path)
    return tuple(kept), False


def _git_paths(root: Path) -> PathListing:
    try:
        with opened(root) as repository:
            reply = repository.read(
                GitRead.LIST_FILES, seconds=MENTION_LISTING_TIMEOUT_S, bytes_max=_LISTING_BYTES_MAX
            )
    except GitRefused as refused:
        return PathListing((), ListingSource.UNAVAILABLE, detail=str(refused))
    if reply.status and not reply.truncated:
        return PathListing((), ListingSource.UNAVAILABLE, detail=f"git ls-files exited {reply.status}")
    names = reply.output.decode(errors="replace").split("\0")
    # Every name ends with NUL, so what follows the last one is empty or cut short.
    paths, truncated = _capped((name for name in names[:-1] if name), MENTION_PATHS_MAX)
    return PathListing(paths, ListingSource.GIT, truncated or reply.truncated)


def _walk_paths(root: Path):
    for top, dirs, files in os.walk(root):
        dirs[:] = sorted(name for name in dirs if not name.startswith("."))
        for name in sorted(files):
            yield os.path.relpath(os.path.join(top, name), root)


def list_workspace(root: Path | None) -> PathListing:
    if root is None:
        return PathListing((), ListingSource.UNAVAILABLE, detail="no workspace")
    if (root / ".git").exists():
        return _git_paths(root)
    paths, truncated = _capped(_walk_paths(root), MENTION_PATHS_MAX)
    return PathListing(paths, ListingSource.WALK, truncated)


class WorkspacePaths:
    """The workspace listing, read lazily on the first ``@`` and kept for the session."""

    def __init__(self, root: Path | None) -> None:
        self._root = root
        self._listing: PathListing | None = None

    def listing(self) -> PathListing:
        if self._listing is None:
            self._listing = list_workspace(self._root)
        return self._listing


def mention_query(draft: str) -> str | None:
    """The text after a trailing ``@`` mention, or ``None`` when the draft does not end in one.

    The ``@`` must start the draft or follow whitespace (so ``a@b.com`` is not a mention),
    and the query holds no whitespace (a space ends the mention).
    """
    head, at, query = draft.rpartition(_MENTION)
    if not at or any(ch.isspace() for ch in query):
        return None
    if head and not head[-1].isspace():
        return None
    return query


def mention_choices(draft: str, paths: WorkspacePaths) -> list[tuple[str, PathChoice]]:
    """``(path, PathChoice)`` for every listed path containing the query (case-insensitive)."""
    query = mention_query(draft)
    if query is None:
        return []
    needle = query.casefold()
    hits = [path for path in paths.listing().paths if needle in path.casefold()]
    hits.sort(key=lambda path: (
        not os.path.basename(path).casefold().startswith(needle),
        not path.casefold().startswith(needle),
        len(path),
        path,
    ))
    return [(path, PATH_CHOICE) for path in hits]


def accept_mention(draft: str, path: str) -> str:
    """Replace the trailing ``@query`` with ``@path `` (plain text; the space ends the mention)."""
    query = mention_query(draft)
    if query is None:
        raise ValueError("Draft does not end in an @ mention")
    return f"{draft[: len(draft) - len(query)]}{path} "
