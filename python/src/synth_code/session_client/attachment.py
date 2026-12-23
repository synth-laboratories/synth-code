"""Shared session attachment, passive discovery, and independent navigation (SUB-618)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar
from uuid import uuid4

from .errors import SessionAttachError, SessionNotFoundError, StaleAttachmentError
from .targets import (
    AttachmentScope,
    BudgetBasis,
    CompanionHostInfo,
    ProviderReadiness,
    ResolvedTarget,
    TargetAction,
    TargetKind,
    TargetReadiness,
    TargetRequest,
    TargetResolutionContext,
    normalize_role_name,
    resolve_target,
)

__all__ = [
    "AttachmentChannel",
    "AttachmentHandle",
    "AttachmentScope",
    "BudgetBasis",
    "CallbackResult",
    "CompanionHostInfo",
    "DiscoveredRun",
    "LocalRunDiscovery",
    "ProviderReadiness",
    "ResolvedTarget",
    "RunDiscoveryBackend",
    "RunIdentity",
    "RunProbeResult",
    "SessionAttachmentManager",
    "SessionBackend",
    "TargetAction",
    "TargetKind",
    "TargetReadiness",
    "TargetRequest",
    "TargetResolutionContext",
    "attach",
    "detach",
    "list_runs",
    "normalize_role_name",
    "resolve_target",
    "resume_existing",
]

T = TypeVar("T")


def _sha256_hex(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_non_empty_id(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError(f"{field_name} must be a non-empty string without NUL bytes")
    return value


@dataclass(frozen=True, slots=True)
class RunIdentity:
    """Immutable run destination binding workspace, state location, run ID, and opaque handle."""

    workspace: Path
    state_dir: Path
    run_id: str
    opaque_handle: str

    def __post_init__(self) -> None:
        if not isinstance(self.workspace, Path):
            raise TypeError("RunIdentity.workspace must be a Path")
        if not isinstance(self.state_dir, Path):
            raise TypeError("RunIdentity.state_dir must be a Path")
        _validate_non_empty_id(self.run_id, "RunIdentity.run_id")
        _validate_non_empty_id(self.opaque_handle, "RunIdentity.opaque_handle")

    @classmethod
    def from_parts(
        cls,
        workspace: Path | str,
        state_dir: Path | str,
        run_id: str,
        *,
        opaque_handle: str | None = None,
    ) -> RunIdentity:
        ws_path = Path(workspace)
        st_path = Path(state_dir)
        handle = opaque_handle or _sha256_hex([str(ws_path), str(st_path), run_id])[:32]
        return cls(workspace=ws_path, state_dir=st_path, run_id=run_id, opaque_handle=handle)

    def to_dict(self) -> dict[str, str]:
        return {
            "workspace": str(self.workspace),
            "state_dir": str(self.state_dir),
            "run_id": self.run_id,
            "opaque_handle": self.opaque_handle,
        }


@dataclass(frozen=True, slots=True)
class AttachmentHandle:
    """Local attachment identity & generation; independent of the durable journal cursor."""

    attachment_id: str
    generation: int
    run_id: str
    companion_epoch: str | None
    scope: AttachmentScope

    def __post_init__(self) -> None:
        _validate_non_empty_id(self.attachment_id, "AttachmentHandle.attachment_id")
        if type(self.generation) is not int or self.generation < 1:
            raise ValueError("AttachmentHandle.generation must be a positive integer")
        _validate_non_empty_id(self.run_id, "AttachmentHandle.run_id")
        if self.companion_epoch is not None:
            _validate_non_empty_id(self.companion_epoch, "AttachmentHandle.companion_epoch")
        if not isinstance(self.scope, AttachmentScope):
            raise TypeError("AttachmentHandle.scope must be an AttachmentScope")

    def matches(self, attachment_id: str, generation: int) -> bool:
        return self.attachment_id == attachment_id and self.generation == generation

    def to_dict(self) -> dict[str, object]:
        return {
            "attachment_id": self.attachment_id,
            "generation": self.generation,
            "run_id": self.run_id,
            "companion_epoch": self.companion_epoch,
            "scope": self.scope.value,
        }


@dataclass(frozen=True, slots=True)
class DiscoveredRun:
    """Passive discovery entry for a live or saved run."""

    identity: RunIdentity
    live: bool
    saved: bool
    title: str | None = None
    busy: tuple[str, ...] = ()
    clients: int | None = None
    workspace_exists: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.identity, RunIdentity):
            raise TypeError("DiscoveredRun.identity must be a RunIdentity")
        if type(self.live) is not bool or type(self.saved) is not bool:
            raise TypeError("DiscoveredRun.live and saved must be booleans")
        if type(self.workspace_exists) is not bool:
            raise TypeError("DiscoveredRun.workspace_exists must be a boolean")
        if self.clients is not None and (type(self.clients) is not int or self.clients < 0):
            raise ValueError("DiscoveredRun.clients must be a non-negative integer or None")


@dataclass(frozen=True, slots=True)
class RunProbeResult:
    """Result of probing whether a run exists and whether its runtime is currently live."""

    identity: RunIdentity
    exists: bool
    live: bool
    saved: bool
    companion_epoch: str | None = None


@dataclass(frozen=True, slots=True)
class CallbackResult(Generic[T]):
    """Typed disposition for an attachment-fenced callback invocation."""

    accepted: bool
    value: T | None = None
    reason: str | None = None


class AttachmentChannel(Protocol):
    """Active local subscription channel owned by one attachment."""

    @property
    def closed(self) -> bool: ...

    def close(self) -> None: ...


class RunDiscoveryBackend(Protocol):
    """Read-only run discovery source. Implementations must never create runs or send turns."""

    def list_runs(self) -> Sequence[DiscoveredRun]: ...


class SessionBackend(Protocol):
    """Runtime transport boundary for attach, resume_existing, and detach."""

    def probe_run(self, identity: RunIdentity) -> RunProbeResult: ...

    def open_attachment(
        self,
        identity: RunIdentity,
        *,
        scope: AttachmentScope,
        handle: AttachmentHandle,
    ) -> AttachmentChannel: ...

    def reopen_saved_run(self, identity: RunIdentity) -> RunProbeResult: ...

    def close_attachment(self, channel: AttachmentChannel) -> None: ...


class LocalRunDiscovery:
    """Passive read-only discovery over local Synth Code state directories.

    Inspects existing ``journal.sqlite`` files in read-only mode (``?mode=ro``) and
    optionally reads already-running runtime metadata. Never creates a run, opens the
    pill, spawns a daemon, or sends a turn.
    """

    def __init__(
        self,
        state_home: Path,
        *,
        probe_runtime: Callable[[Path], Any] | None = None,
    ) -> None:
        self._state_home = Path(state_home)
        self._probe_runtime = probe_runtime

    def list_runs(self) -> tuple[DiscoveredRun, ...]:
        if not self._state_home.is_dir():
            return ()
        discovered: list[DiscoveredRun] = []
        for state_dir in sorted(p for p in self._state_home.iterdir() if p.is_dir()):
            runtime_info = self._probe_passive(state_dir)
            journal = state_dir / "journal.sqlite"
            if not journal.is_file() or journal.is_symlink():
                continue
            for run_id, saved_workspace, title in self._read_saved_runs(journal):
                workspace = (
                    Path(runtime_info.workspace)
                    if runtime_info is not None and getattr(runtime_info, "workspace", None) is not None
                    else (Path(saved_workspace) if saved_workspace else state_dir)
                )
                identity = RunIdentity.from_parts(workspace, state_dir, run_id)
                live = runtime_info is not None
                busy = tuple(getattr(runtime_info, "busy", ())) if runtime_info is not None else ()
                clients = getattr(runtime_info, "clients", None) if runtime_info is not None else None
                discovered.append(
                    DiscoveredRun(
                        identity=identity,
                        live=live,
                        saved=True,
                        title=title,
                        busy=busy,
                        clients=clients,
                        workspace_exists=workspace.exists(),
                    )
                )
        return tuple(discovered)

    @classmethod
    def saved_run_ids(cls, state_dir: Path) -> tuple[str, ...]:
        """The runs recorded in one state folder; empty when nothing was ever run there."""
        journal = state_dir / "journal.sqlite"
        if not journal.is_file() or journal.is_symlink():
            return ()
        return tuple(run_id for run_id, _, _ in cls._read_saved_runs(journal))

    def _probe_passive(self, state_dir: Path) -> Any:
        if self._probe_runtime is None:
            return None
        try:
            return self._probe_runtime(state_dir)
        except OSError:
            return None

    @staticmethod
    def _read_saved_runs(journal: Path) -> list[tuple[str, str | None, str | None]]:
        uri = journal.resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
                tables = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "runs" not in tables:
                    return []
                columns = {row[1] for row in db.execute("PRAGMA table_info(runs)").fetchall()}
                if "run" not in columns:
                    return []
                ws_col = "workspace" if "workspace" in columns else None
                title_col = "title" if "title" in columns else None
                selected = ["run"]
                if ws_col is not None:
                    selected.append(ws_col)
                if title_col is not None:
                    selected.append(title_col)
                query = f"SELECT {', '.join(selected)} FROM runs ORDER BY run"
                results: list[tuple[str, str | None, str | None]] = []
                for row in db.execute(query).fetchall():
                    run_id = row[0]
                    if not isinstance(run_id, str) or not run_id:
                        continue
                    idx = 1
                    ws_val = row[idx] if ws_col is not None else None
                    if ws_col is not None:
                        idx += 1
                    title_val = row[idx] if title_col is not None else None
                    results.append(
                        (
                            run_id,
                            ws_val if isinstance(ws_val, str) and ws_val else None,
                            title_val if isinstance(title_val, str) and title_val else None,
                        )
                    )
                return results
        except sqlite3.Error as error:
            raise SessionAttachError(
                "journal_unreadable",
                f"Failed to inspect saved runs in {journal}: {error}",
                ids={"journal": str(journal)},
            ) from error


class SessionAttachmentManager:
    """Owns attachment lifecycle, generation fencing, and passive run navigation.

    Switching or detaching closes only the local subscription channel and never
    sends a stop or cancel command to the runtime.
    """

    def __init__(
        self,
        backend: SessionBackend,
        *,
        discovery: RunDiscoveryBackend | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._backend = backend
        self._discovery = discovery
        self._id_factory = id_factory or (lambda: f"att-{uuid4().hex[:16]}")
        self._generation = 0
        self._current: AttachmentHandle | None = None
        self._current_identity: RunIdentity | None = None
        self._channel: AttachmentChannel | None = None
        self._dropped_stale_callbacks = 0
        self._detached_ids: set[str] = set()

    @property
    def current(self) -> AttachmentHandle | None:
        return self._current

    @property
    def current_identity(self) -> RunIdentity | None:
        return self._current_identity

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def dropped_stale_callbacks(self) -> int:
        return self._dropped_stale_callbacks

    def list_runs(self) -> tuple[DiscoveredRun, ...]:
        """Passively enumerate live and saved runs without creating runs or opening the pill."""
        if self._discovery is None:
            raise SessionAttachError(
                "discovery_unavailable",
                "No passive run discovery backend configured for this attachment manager",
            )
        return tuple(self._discovery.list_runs())

    def attach(
        self,
        identity: RunIdentity,
        *,
        scope: AttachmentScope = AttachmentScope.OWNER,
        companion_epoch: str | None = None,
    ) -> AttachmentHandle:
        """Attach to an already-live run. Missing runs fail; never auto-creates a run."""
        probe = self._backend.probe_run(identity)
        if not probe.exists:
            raise SessionNotFoundError(
                f"Run {identity.run_id!r} was not found in {identity.state_dir}",
                ids=identity.to_dict(),
            )
        if not probe.live:
            raise SessionAttachError(
                "run_not_running",
                f"Run {identity.run_id!r} is saved but idle; use resume_existing() to reopen it explicitly",
                ids=identity.to_dict(),
            )
        effective_epoch = companion_epoch if companion_epoch is not None else probe.companion_epoch
        return self._bind(identity, scope=scope, companion_epoch=effective_epoch)

    def resume_existing(
        self,
        identity: RunIdentity,
        *,
        companion_epoch: str | None = None,
    ) -> AttachmentHandle:
        """Explicitly reopen a saved idle owner run and attach without creating a new run."""
        probe = self._backend.probe_run(identity)
        if not probe.exists:
            raise SessionNotFoundError(
                f"Saved run {identity.run_id!r} was not found in {identity.state_dir}",
                ids=identity.to_dict(),
            )
        if not probe.live:
            if not probe.saved:
                raise SessionAttachError(
                    "saved_run_unavailable",
                    f"Run {identity.run_id!r} has no verifiable saved journal to reopen",
                    ids=identity.to_dict(),
                )
            reopened = self._backend.reopen_saved_run(identity)
            if not reopened.exists or not reopened.live:
                raise SessionAttachError(
                    "resume_unconfirmed",
                    f"Reopening saved run {identity.run_id!r} did not yield a live runtime",
                    retryable=True,
                    ids=identity.to_dict(),
                )
            probe = reopened
        effective_epoch = companion_epoch if companion_epoch is not None else probe.companion_epoch
        return self._bind(identity, scope=AttachmentScope.OWNER, companion_epoch=effective_epoch)

    def detach(self, handle: AttachmentHandle | None = None) -> bool:
        """Detach the active subscription only. Never stops or cancels the underlying run."""
        if self._current is None:
            return False
        if handle is not None and not self._current.matches(handle.attachment_id, handle.generation):
            return False
        old_handle = self._current
        old_channel = self._channel
        self._current = None
        self._current_identity = None
        self._channel = None
        self._detached_ids.add(old_handle.attachment_id)
        if old_channel is not None:
            self._backend.close_attachment(old_channel)
        return True

    def is_current(self, attachment_id: str, generation: int) -> bool:
        return self._current is not None and self._current.matches(attachment_id, generation)

    def require_current(self, handle: AttachmentHandle) -> AttachmentHandle:
        """Verify that ``handle`` is still the live attachment; raise StaleAttachmentError otherwise."""
        if not isinstance(handle, AttachmentHandle):
            raise TypeError("handle must be an AttachmentHandle")
        if self._current is None or not self._current.matches(handle.attachment_id, handle.generation):
            raise StaleAttachmentError(
                f"Attachment {handle.attachment_id!r} (gen={handle.generation}) is no longer active",
                ids={
                    "attachment_id": handle.attachment_id,
                    "generation": handle.generation,
                    "active_attachment_id": self._current.attachment_id if self._current else None,
                    "active_generation": self._current.generation if self._current else None,
                },
            )
        return self._current

    def accept_callback(
        self,
        attachment_id: str,
        generation: int,
        callback: Callable[[AttachmentHandle], T],
    ) -> CallbackResult[T]:
        """Invoke ``callback`` only if ``(attachment_id, generation)`` matches the current handle.

        Late callbacks from detached or superseded generations are dropped cleanly.
        """
        if not self.is_current(attachment_id, generation):
            self._dropped_stale_callbacks += 1
            return CallbackResult(accepted=False, value=None, reason="stale_attachment")
        assert self._current is not None
        return CallbackResult(accepted=True, value=callback(self._current), reason=None)

    def _bind(
        self,
        identity: RunIdentity,
        *,
        scope: AttachmentScope,
        companion_epoch: str | None,
    ) -> AttachmentHandle:
        if self._current is not None:
            self.detach(self._current)
        next_generation = self._generation + 1
        handle = AttachmentHandle(
            attachment_id=self._id_factory(),
            generation=next_generation,
            run_id=identity.run_id,
            companion_epoch=companion_epoch,
            scope=scope,
        )
        channel = self._backend.open_attachment(identity, scope=scope, handle=handle)
        self._generation = next_generation
        self._current = handle
        self._current_identity = identity
        self._channel = channel
        return handle


def list_runs(discovery: RunDiscoveryBackend) -> tuple[DiscoveredRun, ...]:
    """Passively list live and saved runs via ``discovery``."""
    return tuple(discovery.list_runs())


def attach(
    manager: SessionAttachmentManager,
    identity: RunIdentity,
    *,
    scope: AttachmentScope = AttachmentScope.OWNER,
    companion_epoch: str | None = None,
) -> AttachmentHandle:
    """Attach ``manager`` to an existing live run."""
    return manager.attach(identity, scope=scope, companion_epoch=companion_epoch)


def resume_existing(
    manager: SessionAttachmentManager,
    identity: RunIdentity,
    *,
    companion_epoch: str | None = None,
) -> AttachmentHandle:
    """Explicitly reopen a saved idle owner run via ``manager``."""
    return manager.resume_existing(identity, companion_epoch=companion_epoch)


def detach(manager: SessionAttachmentManager, handle: AttachmentHandle | None = None) -> bool:
    """Detach ``handle`` from ``manager`` without stopping the run."""
    return manager.detach(handle)
