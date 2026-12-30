"""The one folder outside the project that the person lets a run write in.

The runtime (``src/extra_folder.rs``) decides which folder can be given and keeps it. Here are the
person's two steps in every client, what the clients show, and the launcher's own check of the folder.
No agent tool reaches :func:`add`.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

__all__ = ("ExtraFolder", "FolderFault", "add", "command", "current", "fault_words", "granted_line", "remove",
           "removed_line", "shown")


class FolderFault(StrEnum):
    """Why a folder is not given or cannot be used: ``FolderFault::check`` in ``src/extra_folder.rs``."""

    NOT_ABSOLUTE = "folder_absolute"
    NAME = "folder_name_plain"
    MISSING = "folder_exists"
    NOT_A_FOLDER = "folder_is_directory"
    HOLDS_HOME = "folder_below_home"
    SYSTEM = "folder_outside_system"
    HIDDEN = "folder_not_hidden"
    SYNTH_CODE = "folder_outside_synth_code"
    CREDENTIALS = "folder_without_credentials"
    OFF_LIMITS = "folder_not_off_limits"
    PROJECT = "folder_outside_project"
    NETWORK = "folder_on_this_computer"
    CHANGED = "folder_unchanged"
    ALREADY_ONE = "folder_none_yet"
    NONE_GIVEN = "folder_given"


_WORDS: Mapping[FolderFault, str] = {
    FolderFault.NOT_ABSOLUTE: "Not a full path",
    FolderFault.NAME: "The folder's name has unusual characters",
    FolderFault.MISSING: "Folder not found",
    FolderFault.NOT_A_FOLDER: "Not a folder",
    FolderFault.HOLDS_HOME: "This holds your whole home folder",
    FolderFault.SYSTEM: "A folder of the system",
    FolderFault.HIDDEN: "A hidden folder",
    FolderFault.SYNTH_CODE: "Synth Code keeps its own files there",
    FolderFault.CREDENTIALS: "It holds sign-ins or keys",
    FolderFault.OFF_LIMITS: "You put it off limits",
    FolderFault.PROJECT: "It is in this project or holds it",
    FolderFault.NETWORK: "Not on a disk of this computer",
    FolderFault.CHANGED: "Another folder is at this place now",
    FolderFault.ALREADY_ONE: "This session has a folder already",
    FolderFault.NONE_GIVEN: "No folder added",
}


def fault_words(check: object) -> str:
    """What the person reads for CHECK. A runtime can be newer than its client."""
    try:
        return _WORDS[FolderFault(str(check))]
    except ValueError:
        return "Folder not available"


@dataclass(frozen=True, slots=True)
class ExtraFolder:
    """The folder as the runtime recorded it: its real path, device and inode."""

    path: Path
    device: int
    inode: int

    def unchanged(self) -> bool:
        """Whether the same folder, and no link, is at the path."""
        try:
            facts = os.lstat(self.path)
            return stat.S_ISDIR(facts.st_mode) and self._is(facts) and self.path.resolve(strict=True) == self.path
        except OSError:
            return False

    def is_open_at(self, descriptor: int) -> bool:
        return self._is(os.fstat(descriptor))

    def _is(self, facts: os.stat_result) -> bool:
        return (facts.st_dev, facts.st_ino) == (self.device, self.inode)

    def below(self, path: str) -> str | None:
        """The part of a card's PATH in this folder; empty for the folder itself."""
        named = Path(path)
        if not named.is_relative_to(self.path) or ".." in named.parts:
            return None
        rest = named.relative_to(self.path)
        return "/".join(rest.parts)


def current(client: Any) -> ExtraFolder | None:
    """The run's folder, if the runtime says now that it can be used."""
    found = client.send("extra_folder")
    if not isinstance(found, Mapping) or found.get("fault") is not None:
        return None
    return ExtraFolder(Path(found["path"]), found["device"], found["inode"])


def shown(owner: Mapping[str, Any]) -> dict[str, str] | None:
    """The folder for a client's header, from ``owner_view``; None when the run has none."""
    found = owner.get("extra_folder")
    if not isinstance(found, Mapping):
        return None
    path = Path(found["path"])
    fault = found.get("fault")
    return {"name": path.name, "path": str(path), "fault": "" if fault is None else fault_words(fault)}


def add(client: Any, path: str) -> str:
    """The person gives the run the folder PATH."""
    from .client import Rejected

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can add a folder")
    named = os.path.expanduser(path.strip())
    try:
        found = client.send("folder_add", path=named)
    except Rejected as error:
        refusal = error.refusal if isinstance(error.refusal, Mapping) else {}
        if refusal.get("code") != "extra_folder_refused":
            raise
        raise ValueError(f"Folder not added · {fault_words(refusal.get('failed_check'))}") from error
    return f"Folder added · {found['path']}"


def remove(client: Any) -> str:
    """The person takes the folder back. Commands that may still write there are stopped."""
    from synth_code_plugins._sdk.backend_process import BackendRefused

    from .client import Rejected
    from .command_launch import cancel_job

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can remove a folder")
    try:
        reply = client.send("folder_remove")
    except Rejected as error:
        refusal = error.refusal if isinstance(error.refusal, Mapping) else {}
        if refusal.get("code") != "extra_folder_refused":
            raise
        return fault_words(refusal.get("failed_check"))
    stopped = running = 0
    for operation in reply["commands"]:
        try:
            stopped += cancel_job(client.state, operation) is True
        except (BackendRefused, OSError):
            running += 1
    parts = [f"Folder removed · {reply['path']}"]
    if stopped:
        parts.append(f"{_commands(stopped)} there stopped")
    if running:
        parts.append(f"{_commands(running)} may still write there")
    return " · ".join(parts)


def _commands(count: int) -> str:
    return "1 command" if count == 1 else f"{count} commands"


def command(client: Any, rest: str) -> str:
    """``/folder``, ``/folder add PATH`` and ``/folder remove``."""
    verb, _, path = rest.strip().partition(" ")
    if verb == "add" and path.strip():
        return add(client, _unquoted(path.strip()))
    if verb == "remove" and not path.strip():
        return remove(client)
    if verb:
        raise ValueError("Usage: /folder [add PATH|remove]")
    found = shown(client.send("owner_view"))
    if found is None:
        return "No folder added"
    return " · ".join(filter(None, ("Extra folder", found["path"], found["fault"])))


def _unquoted(path: str) -> str:
    """A path dropped on a terminal arrives in quotes."""
    return path[1:-1] if len(path) > 1 and path[0] == path[-1] and path[0] in "'\"" else path


def granted_line(data: Mapping[str, Any]) -> str:
    return f"Can write in {data['path']}"


def removed_line(data: Mapping[str, Any]) -> str:
    return f"{data['path']} · {'removed' if data['reason'] == 'owner' else 'session ended'}"
