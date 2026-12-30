"""Bind an owner MCP session to its run-scoped Glyph Studio sockets."""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

from .client import Client
from .visuals_registry import (
    MAX_MCP_PANELS,
    MAX_UDS_PATH_BYTES,
    RegistryError,
    RegistryErrorCode,
    VisualEntry,
    VisualKind,
    VisualsRegistry,
    VisualStatus,
    validate_panel_id,
    verify_uds_socket_security,
)

if TYPE_CHECKING:
    from .session_mcp import GlyphHostBinding

__all__ = ["GlyphPanelMounts", "studio_socket_for", "studio_socket_lease"]


def _workspace_id(client: Client, workspace: Path) -> str:
    context = f"{workspace.resolve()}\0{client.state}\0{client.run}"
    return "mcp-" + hashlib.sha256(os.fsencode(context)).hexdigest()


def _socket_directory(workspace_id: str) -> Path:
    digest = hashlib.blake2b(f"{os.getuid()}:{workspace_id}".encode(), digest_size=12).hexdigest()
    # Use a short shared rendezvous path so full panel IDs fit the macOS UDS limit.
    return Path("/tmp").resolve() / f"g{digest}"


def _verify_directory(path: Path, *, private: bool) -> None:
    directory = path.lstat()
    forbidden_mode = 0o077 if private else 0o022
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != os.getuid()
        or directory.st_mode & forbidden_mode
    ):
        raise RegistryError(RegistryErrorCode.UDS_INSECURE_MODE, path.name)


def studio_socket_for(client: Client, workspace: Path, panel_id: str) -> Path:
    path = _studio_socket_location(client, workspace, panel_id)
    directory = path.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    _verify_directory(directory, private=True)
    return path


def _studio_socket_location(client: Client, workspace: Path, panel_id: str) -> Path:
    return _socket_directory(_workspace_id(client, workspace)) / validate_panel_id(panel_id)


def existing_studio_socket(client: Client, workspace: Path, panel_id: str) -> Path:
    path = _studio_socket_location(client, workspace, panel_id)
    _verify_directory(path.parent, private=True)
    return path


@contextmanager
def studio_socket_lease(path: Path) -> Iterator[None]:
    # The Glyph control server unlinks stale sockets at startup. Hold the
    # lease for the pane lifetime so another launcher cannot unlink a live one.
    _verify_directory(path.parent, private=True)
    locks = path.parent / ".locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    _verify_directory(locks, private=True)
    lock_path = locks / hashlib.sha256(os.fsencode(path.name)).hexdigest()
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"control_sock_already_in_use:{path.name}") from error
        yield
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class GlyphPanelMounts:
    workspace_id: str
    sockets: tuple[tuple[str, Path], ...]

    @classmethod
    def from_cli(cls, client: Client, workspace: Path, declarations: Sequence[str]) -> GlyphPanelMounts:
        if client.viewer is not None:
            raise ValueError("A viewer session cannot bind local Glyph panel sockets.")
        if len(declarations) > MAX_MCP_PANELS:
            raise ValueError(f"Bind between 1 and {MAX_MCP_PANELS} Glyph panels.")
        sockets: dict[str, Path] = {}
        paths: set[Path] = set()
        for declaration in declarations:
            panel_id, separator, value = declaration.partition("=")
            if not separator or not value:
                raise ValueError("Expected --glyph-panel PANEL_ID=/absolute/socket/path.")
            validate_panel_id(panel_id)
            path = Path(value)
            if not path.is_absolute() or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
                raise ValueError("Glyph panel socket must be an absolute path without control characters.")
            if path.parent.is_symlink() and path.parent != Path("/tmp"):
                raise ValueError("Glyph panel socket parent must not be a symlink.")
            path = path.parent.resolve() / path.name
            if len(os.fsencode(path)) > MAX_UDS_PATH_BYTES:
                raise ValueError(f"Glyph panel socket path exceeds {MAX_UDS_PATH_BYTES} bytes.")
            if panel_id in sockets or path in paths:
                raise ValueError("Glyph panel IDs and sockets must be unique within an MCP session.")
            sockets[panel_id] = path
            paths.add(path)
        return cls(_workspace_id(client, workspace), tuple(sockets.items()))

    def _discover(self) -> tuple[tuple[str, Path], ...]:
        if self.sockets:
            return self.sockets
        directory = _socket_directory(self.workspace_id)
        try:
            _verify_directory(directory, private=True)
            with os.scandir(directory) as entries:
                paths = tuple(
                    Path(entry.path) for entry in islice(entries, MAX_MCP_PANELS + 2)
                    if entry.name != ".locks"
                )
        except FileNotFoundError:
            return ()
        if len(paths) > MAX_MCP_PANELS:
            raise RegistryError(RegistryErrorCode.TOO_MANY_PANELS, str(MAX_MCP_PANELS))
        return tuple((validate_panel_id(path.name), path) for path in paths)

    def binding(self) -> GlyphHostBinding | None:
        from synth_code_plugins.glyph.host_proxy import GlyphHostMCPProxy

        from .session_mcp import GlyphHostBinding

        sockets = self._discover()
        if not sockets:
            return None
        registry = VisualsRegistry()
        now = time.time_ns()
        panel_ids = frozenset(panel_id for panel_id, _ in sockets)
        for panel_id, path in sockets:
            try:
                verify_uds_socket_security(path)
                _verify_directory(path.parent, private=False)
            except RegistryError as error:
                if error.code is RegistryErrorCode.UDS_MISSING:
                    continue
                raise
            registry.register(VisualEntry(
                visual_id=panel_id, title=panel_id, kind=VisualKind.PANEL,
                status=VisualStatus.LIVE, workspace_id=self.workspace_id, run_id=self.workspace_id,
                source_id=panel_id, view_id=panel_id, revision=0, created_at_ns=now,
                last_opened_at_ns=now, socket_path=str(path),
            ), verify_socket=False)
        token, _ = registry.tokens.issue(
            client_id="session-mcp", workspace_id=self.workspace_id, allowed_panel_ids=panel_ids,
        )
        return GlyphHostBinding(
            proxy=GlyphHostMCPProxy(registry, allowed_panel_ids=panel_ids),
            auth_token=token,
            workspace_id=self.workspace_id,
        )
