"""Local owner journal for package invalidation. No credentials, package names or effect bodies."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from .limits_python import LIMITS as PY_LIMITS

__all__ = ["Pending", "begin", "capture", "locked", "pending", "scope"]

_FOLDER = "plugin-revocations"
_MAX_BYTES = PY_LIMITS.plugin_revocation_bytes
_UNVERIFIED = "0" * 64
_HEX = re.compile("[0-9a-f]{64}")


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _location(client, package: str) -> tuple[Path, str]:
    state = client.state
    run = client.run
    if not isinstance(state, Path) or not isinstance(run, str) or not run or client.viewer is not None:
        raise ValueError("owner_session_required")
    if not isinstance(package, str) or not package or len(package) > 256:
        raise ValueError("invalid_package")
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("unsafe_owner_state")
    return state / _FOLDER, _digest("revocation.v1", run, package)


def scope(client, package: str, workspace: str) -> str:
    """Compare local identity and selected Core payer. This never grants payment authority."""
    from .manager_drafts import account_scope

    directory, key = _location(client, package)
    state = directory.parent
    info = state.lstat()
    picker = getattr(client, "model_ui_picker", None)
    payer = None
    if picker is not None:
        binding = getattr(picker, "picker", picker).binding("core")
        payer = [binding.provider_id, binding.account_id]
        if not all(isinstance(part, str) and part.strip() for part in payer):
            raise ValueError("payer_unavailable")
    return _digest(
        key, str(state.resolve()), info.st_dev, info.st_ino, info.st_uid, workspace, account_scope(client.run), payer
    )


@dataclass(frozen=True, slots=True)
class Pending:
    key: str
    owner: str
    operation: str
    committed: bool


@dataclass(frozen=True, slots=True)
class _Journal:
    directory: int
    key: str

    def read(self) -> Pending | None:
        try:
            fd = os.open(self.key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > _MAX_BYTES
            ):
                raise ValueError("unsafe_revocation")
            raw = stream.read(_MAX_BYTES + 1)
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"key", "owner", "operation", "committed"}:
            raise ValueError("invalid_revocation")
        entry = Pending(**data)
        if (
            entry.key != self.key
            or type(entry.committed) is not bool
            or not isinstance(entry.owner, str)
            or not _HEX.fullmatch(entry.owner)
            or not isinstance(entry.operation, str)
            or not re.fullmatch("[0-9a-f]{32}", entry.operation)
        ):
            raise ValueError("invalid_revocation")
        return entry

    def write(self, entry: Pending) -> None:
        data = json.dumps(asdict(entry), sort_keys=True).encode()
        name = ".new-" + uuid4().hex
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(fd)
            os.replace(name, self.key, src_dir_fd=self.directory, dst_dir_fd=self.directory)
            os.fsync(self.directory)
        finally:
            try:
                os.unlink(name, dir_fd=self.directory)
            except FileNotFoundError:
                pass

    def commit(self, entry: Pending) -> Pending:
        if self.read() != entry:
            raise ValueError("withdrawal_changed")
        committed = replace(entry, committed=True)
        self.write(committed)
        return committed

    def renew_attempt(self, entry: Pending) -> Pending:
        """Consume this review even if the peer disconnects before sending a response."""
        claimed = replace(entry, operation=uuid4().hex)
        self.write(claimed)
        return claimed

    @contextmanager
    def hold(self, *, create: bool = False):
        """Index the physical journal in owner state, independent of its workspace path."""
        raw_state_home = (os.environ.get("XDG_STATE_HOME") or "").strip()
        base = Path(raw_state_home) if raw_state_home else Path.home() / ".local/state"
        home = base.expanduser() / "synth-code"
        path = home / ".revocation-holds"
        if create:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("unsafe_revocation_inventory")
            journal = os.fstat(self.directory)
            key = _digest("hold.v1", journal.st_dev, journal.st_ino, self.key)
            if create:
                # Only an empty directory is needed. Never copy an identity, path or instruction.
                try:
                    os.mkdir(key, 0o700, dir_fd=directory)
                except FileExistsError:
                    marker = os.stat(key, dir_fd=directory, follow_symlinks=False)
                    if not stat.S_ISDIR(marker.st_mode) or marker.st_uid != os.getuid() or marker.st_mode & 0o077:
                        raise ValueError("unsafe_revocation_hold")
                os.fsync(directory)
                parent = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            yield directory, key
        finally:
            os.close(directory)

    def acknowledge(self, entry: Pending) -> None:
        if not entry.committed or self.read() != entry:
            raise ValueError("withdrawal_changed")
        with self.hold() as hold:
            os.unlink(self.key, dir_fd=self.directory)
            os.fsync(self.directory)
            if hold is not None:
                directory, key = hold
                try:
                    os.rmdir(key, dir_fd=directory)
                except FileNotFoundError:
                    return  # A journal from before the owner inventory.
                os.fsync(directory)


@contextmanager
def locked(client, package: str, *, create: bool = False):
    directory, key = _location(client, package)
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe_revocation_directory")
        # Hold one package at a time. A disconnected runtime must not stall another revoke.
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            lock = os.open(key + ".lock", flags | (os.O_CREAT if create else 0), 0o600, dir_fd=fd)
        except FileNotFoundError:
            os.stat(key, dir_fd=fd, follow_symlinks=False)
            raise ValueError("missing_revocation_lock") from None
        try:
            metadata = os.fstat(lock)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or metadata.st_nlink != 1
                or metadata.st_mode & 0o077
            ):
                raise ValueError("unsafe_revocation_lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield _Journal(fd, key)
        finally:
            os.close(lock)
    finally:
        os.close(fd)


def pending(client, package: str) -> Pending | None:
    try:
        with locked(client, package) as store:
            entry = store.read()
            if entry is None:
                with store.hold() as hold:
                    if hold is not None:
                        directory, key = hold
                        os.stat(key, dir_fd=directory, follow_symlinks=False)
                        # A crash before publication or after local deletion is never an acknowledgment.
                        raise ValueError("incomplete_revocation")
            return entry
    except FileNotFoundError:
        return None


def capture(client, package: str, workspace: str) -> str:
    try:
        return scope(client, package, workspace)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        # A missing binding must leave a hold, never a replayable instruction.
        return _UNVERIFIED


def begin(client, package: str, owner: str) -> Pending:
    with locked(client, package, create=True) as store:
        old = store.read()
        if old is not None and old.owner != _UNVERIFIED and old.owner != owner:
            raise ValueError("withdrawal_owner_changed")
        entry = Pending(store.key, owner, uuid4().hex, False)
        try:
            with store.hold(create=True):
                pass
        except (OSError, ValueError):
            # Inventory damage must not lose the local denial or enable delivery.
            if old is None:
                store.write(entry)
            raise
        if old is not None and old.committed and old.owner == owner:
            return old
        store.write(entry)
        return entry
