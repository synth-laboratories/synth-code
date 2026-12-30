"""Connect a notebook to a coding run, and undo it (SUB-1144).

The owner's store holds the authority. Around it, Connect makes three records: a locator that
tells the notebook server where that store is, the owner's trust in the server, and the server's
table in the workspace's ``synth-code.toml``. The table comes last, so the server is never offered
before it can answer. Disconnect removes exactly what Connect added.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from .. import notebook_connection as connections
from .. import notebook_run_locator as locators
from ..mcp_host import trust
from ..mcp_host.bundled import NOTEBOOK, definition, notebook_state
from ..mcp_host.registry import Home
from ..notebook_connection import (
    Connection,
    ConnectionRefused,
    EndReason,
    Project,
    RunAccess,
    RunIdentity,
    Share,
)
from ..notebook_project import NotebookProject, ProjectError, ProjectErrorCode
from ..notebook_run_locator import RunLocator
from ..notebook_workspace import source_project
from ..terminal_mcp import WorkspaceGrants
from .storage import digest, exclusive

__all__ = ("ConnectError", "ConnectRefusal", "ConnectStage", "Setup", "Workspace", "open_project")


class ConnectRefusal(StrEnum):
    SETUP_CHANGED = "notebook_setup_changed"
    RECORD_INVALID = "notebook_setup_record_invalid"
    # The access is over. What could not be read is only where the run had it from.
    ENDED_UNREAD = "notebook_ended_run_file_unread"
    # Nothing here says which notebook the run had.
    UNKNOWN_UNREAD = "notebook_unknown_run_file_unread"
    # The access is over. Whether another run still uses the server is not known, so the server stays.
    OTHER_UNREAD = "notebook_other_run_unread"


class ConnectStage(StrEnum):
    SETUP = "setup"
    RUN_FILE = "run_file"
    OTHER_NOTEBOOK = "other_notebook"
    OTHER_ACCESS = "other_access"


class ConnectError(ValueError):
    def __init__(self, code: ConnectRefusal, stage: ConnectStage, detail: str) -> None:
        self.code = code
        self.stage = stage
        self.detail = detail
        super().__init__(f"{code}: {detail}")


# The run's access is over, or was never here. Any other refusal says nothing about it.
_OVER = frozenset({
    connections.Refusal.NOT_CONNECTED, connections.Refusal.REVOKED, connections.Refusal.EXPIRED,
    connections.Refusal.REPLACED, connections.Refusal.DISCONNECTED, connections.Refusal.OTHER_FOLDER,
})
# What `source_project` answers when the notebook or its coding folder is not the one that was shared.
_MOVED = frozenset({"code_notebook_changed", "code_folder_changed", "code_folder_overlap"})


def _is_gone(error: OSError | ValueError) -> bool:
    """Whether ERROR says that the notebook, or its coding folder, is not where it was."""
    if isinstance(error, ProjectError):
        return error.code is ProjectErrorCode.MISSING or isinstance(error.__cause__, FileNotFoundError)
    return isinstance(error, FileNotFoundError) or str(error) in _MOVED


def _other_unread(locator: RunLocator, stage: ConnectStage, error: Exception) -> ConnectError:
    cause = str(error) if isinstance(error, ValueError) else f"{type(error).__name__}: {error}"
    return ConnectError(ConnectRefusal.OTHER_UNREAD, stage, f"{stage} of {locator.run} not readable ({cause})")


@dataclass(frozen=True, slots=True)
class Setup:
    """What Connect would add, exactly as the owner is shown it."""

    file: str
    adds: str
    creates_file: bool
    trusts: bool


@dataclass(frozen=True, slots=True)
class _Installed:
    """What Connect did add to one workspace, so Disconnect removes that and nothing else."""

    workspace: str
    added: str
    created_file: bool
    trusted: bool
    at: float


def open_project(owner: Path, notes_root: Path) -> Project:
    return source_project(NotebookProject.open(notes_root), owner)


class Workspace:
    """The coding workspace a run works in, and the notebook server's place in it."""

    def __init__(self, home: Home, directory: Path) -> None:
        self.home = home
        self.directory = Path(os.path.realpath(directory))
        self.grants = WorkspaceGrants(self.directory)
        self.server = definition(home, NOTEBOOK)
        self.state = notebook_state(home)

    @property
    def _record(self) -> Path:
        return self.state / f"workspace-{digest(os.fsencode(self.directory))}.json"

    def setup(self) -> Setup:
        return Setup(
            file=str(self.grants.path), adds=self.grants.addition(NOTEBOOK),
            creates_file=not self.grants.path.exists(),
            trusts=not trust.is_trusted(self.home, self.directory, self.server),
        )

    def offered_since(self) -> float | None:
        """When Connect made the server available here. None when it was available already."""
        installed = self._installed()
        return None if installed is None else installed.at

    def held(self, run: str) -> str | None:
        """The connection Disconnect would end. It may belong to another notebook than the one on screen.

        A damaged record is refused: the run has one, and it does not say which.
        """
        identity = RunIdentity(str(self.directory), run)
        try:
            return locators.find(self.state, identity).connection_id
        except ConnectionRefused as error:
            if error.code is connections.Refusal.NOT_CONNECTED:
                return None
            raise

    def connect(
        self, owner: Path, notes_root: Path, run: str, share: Share, run_access: RunAccess,
        *, files: Sequence[str], revision: str, duration_seconds: int, shown: Setup,
    ) -> Connection:
        project = open_project(owner, notes_root)
        identity = RunIdentity(str(self.directory), run)
        with self._alone():
            if self.setup() != shown:
                raise ConnectError(
                    ConnectRefusal.SETUP_CHANGED, ConnectStage.SETUP, "the workspace settings changed since they were shown")
            connection = connections.connect(
                project, owner, identity, share, run_access,
                files=files, revision=revision, duration_seconds=duration_seconds,
            )
            try:
                locators.save(self.state, RunLocator(
                    workspace=identity.workspace, run=run, owner=str(owner), notes_root=str(notes_root),
                    connection_id=connection.id,
                ))
                self._install(shown)
            except BaseException as error:
                connections.end(project, owner, connection.id, EndReason.DISCONNECTED)
                if (unread := self._leave(identity)) is not None:
                    error.add_note(str(unread))
                raise
        return connection

    def disconnect(self, run: str, owner: Path, notes_root: Path) -> None:
        """End this run's connection. The last one out restores the workspace.

        The record of the run says where its notebook is. When it is damaged, OWNER's store says what the run
        holds, so the access ends all the same, and then the refusal names what could not be read. So it does when
        another run's notebook cannot be read: that run may still use the server, which then stays.
        """
        identity = RunIdentity(str(self.directory), run)
        with self._alone():
            damage = self._end_located(identity)
            ended = damage is not None and connections.disconnect_run(owner, notes_root, identity)
            if damage is not None and damage.code is connections.Refusal.NOT_CONNECTED and not ended:
                raise damage
            unread = self._leave(identity)
        if damage is None:
            if unread is not None:
                raise ConnectError(
                    unread.code, unread.stage, f"the notebook is disconnected; the server stays: {unread.detail}"
                ) from unread
            return
        if ended:
            raise ConnectError(
                ConnectRefusal.ENDED_UNREAD, ConnectStage.RUN_FILE, f"the notebook is disconnected; {damage.detail}")
        raise ConnectError(
            ConnectRefusal.UNKNOWN_UNREAD, ConnectStage.RUN_FILE,
            f"{damage.detail}, and this owner's store has nothing open for the run; the run can no longer reach a notebook",
        )

    def _end_located(self, identity: RunIdentity) -> ConnectionRefused | None:
        """End the connection that the run's record names, or say why the record names none."""
        try:
            locator = locators.find(self.state, identity)
        except ConnectionRefused as damage:
            return damage
        owner = Path(locator.owner)
        if connections.disconnect(owner, Path(locator.notes_root), locator.connection_id) or not owner.is_dir():
            return None
        return ConnectionRefused(
            connections.Refusal.IDENTITY_INVALID, "the run locator names a connection that its store does not have"
        )

    def _leave(self, identity: RunIdentity) -> ConnectError | None:
        """Take the run out, and the server with the last one. Returned: why the server stays though no run is known to use it."""
        locators.remove(self.state, identity)
        unread: ConnectError | None = None
        for other in locators.scan(self.state):
            try:
                if self._live(other):
                    return None
            except ConnectError as error:
                unread = unread or error
        if unread is None:
            self._uninstall()
        return unread

    def _live(self, locator: RunLocator) -> bool:
        """Whether another run here can still use the server. One whose notebook is gone cannot.

        A notebook that is there and cannot be read, or an owner's store that does not answer, is refused with its
        stage and cause: it may be read again later, and its run would then miss the server.
        """
        if locator.workspace != str(self.directory):
            return False
        owner = Path(locator.owner)
        try:
            project = open_project(owner, Path(locator.notes_root))
        except (OSError, ValueError) as error:
            if _is_gone(error):
                return False
            raise _other_unread(locator, ConnectStage.OTHER_NOTEBOOK, error) from error
        if not owner.is_dir():
            return False
        try:
            connections.active(project, owner, locator.identity, locator.connection_id)
        except ConnectionRefused as error:
            if error.code in _OVER:
                return False
            raise _other_unread(locator, ConnectStage.OTHER_ACCESS, error) from error
        except (OSError, ValueError, sqlite3.Error) as error:
            raise _other_unread(locator, ConnectStage.OTHER_ACCESS, error) from error
        return True

    def _install(self, shown: Setup) -> None:
        if not shown.adds and not shown.trusts:
            return
        # A record is already here when someone took out only the table, or only the trust, by hand.
        earlier = self._installed()
        kept_table = ("", False) if earlier is None else (earlier.added, earlier.created_file)
        added, created_file = (shown.adds, shown.creates_file) if shown.adds else kept_table
        # Written first: whatever is added after this, Disconnect can remove.
        self._save(_Installed(
            workspace=str(self.directory), added=added, created_file=created_file,
            trusted=shown.trusts or (earlier is not None and earlier.trusted), at=time.time(),
        ))
        self.grants.enable(NOTEBOOK)
        trust.grant(self.home, self.directory, self.server)

    def _uninstall(self) -> None:
        installed = self._installed()
        if installed is None:
            return
        withdrawn = bool(installed.added) and self.grants.withdraw(NOTEBOOK, installed.added)
        if withdrawn and installed.created_file and not self.grants.path.read_text(encoding="utf-8"):
            self.grants.path.unlink()
        if installed.trusted:
            trust.revoke(self.home, self.directory, NOTEBOOK)
        self._record.unlink()

    def _installed(self) -> _Installed | None:
        try:
            raw = json.loads(self._record.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(raw, dict) or set(raw) != set(_Installed.__slots__) or raw["workspace"] != str(self.directory):
            raise ConnectError(
                ConnectRefusal.RECORD_INVALID, ConnectStage.SETUP, f"{self._record} is not this workspace's record")
        return _Installed(**raw)

    def _save(self, installed: _Installed) -> None:
        staged = self._record.with_suffix(".tmp")
        with open(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as out:
            json.dump(asdict(installed), out)
        os.replace(staged, self._record)

    @contextmanager
    def _alone(self) -> Iterator[None]:
        """Two windows may connect two runs of one workspace at the same time."""
        self.home.private_dir(self.state)
        with exclusive(self.state, "connect"):
            yield
