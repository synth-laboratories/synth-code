"""Bounded local storage for owner settings. The runtime owns run facts."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, ConfigDict


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _invalid_number(_):
    raise ValueError("nonfinite_number")


def _unique(items):
    result = {}
    for k, v in items:
        if k in result:
            raise ValueError("duplicate_field")
        result[k] = v
    return result


def decode(data: str | bytes) -> dict:
    try:
        result = json.loads(data, parse_constant=_invalid_number, object_pairs_hook=_unique)
    except (UnicodeError, RecursionError, json.JSONDecodeError) as error:
        raise ValueError("invalid_json") from error
    if not isinstance(result, dict):
        raise ValueError("object_required")  # noqa: TRY004 - invalid wire document
    return result


def canonical(data) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def key(data) -> str:
    return digest(canonical(data))


def directory(path: Path) -> Path:
    # The first companion lock may precede daemon startup. Path.mkdir(parents=True)
    # would create the runtime state ancestor with the process defaults.
    missing = []
    for parent in path.parents:
        if parent.exists():
            break
        missing.append(parent)
    for folder in [*reversed(missing), path]:
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != os.getuid():
            raise ValueError("unsafe_settings_directory")
    return path


def read(path: Path, limit: int = 262144) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
            raise ValueError("invalid_local_file")
        data = handle.read(limit + 1)
        now = path.lstat()
        if (len(data) != st.st_size or (now.st_dev, now.st_ino, now.st_mtime_ns, now.st_ctime_ns)
                != (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)):
            raise ValueError("file_changed")
        return data


def sync(directory: Path) -> None:
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(path: Path, expected: bytes | None, value: bytes | None) -> None:
    directory(path.parent)
    if read(path) != expected:
        raise ValueError("concurrent_edit")
    if value == expected:
        return
    if value is None:
        path.unlink()
    else:
        if len(value) > 262144:
            raise ValueError("settings_limit")
        mode = path.lstat().st_mode & 0o777 if expected is not None else 0o600
        pending = None
        try:
            with NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as handle:
                pending = Path(handle.name)
                handle.write(value)
                handle.flush()
                os.fchmod(handle.fileno(), mode)
                os.fsync(handle.fileno())
            if read(path) != expected:
                raise ValueError("concurrent_edit")
            os.replace(pending, path)
            pending = None
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
    sync(path.parent)


@contextmanager
def exclusive(root: Path, name: str):
    lock = directory(root) / (name + ".lock")
    fd = os.open(lock, os.O_CLOEXEC | os.O_NOFOLLOW | os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid_local_lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


class Local:
    """One per project. An alternate state directory cannot join different projects."""

    def __init__(self, client, workspace: Path):
        self.client = client
        self.workspace = workspace.resolve(strict=True)
        self.project = digest(os.fsencode(self.workspace))
        self.root = client.state / "companion" / self.project
        self.binding_name = "pair-" + key(client.run)

    @property
    def boundary(self) -> str:
        info = self.workspace.stat()
        return key([self.project, info.st_dev, info.st_ino])

    @cached_property
    def runtime_sha256(self) -> str:
        """Pin the installed bytes once per client process, including reconnects."""
        from ..session import expected_runtime_sha256

        return expected_runtime_sha256(self.client.state)

    def get(self, name: str) -> dict:
        if not name.replace("-", "").isalnum() or self.root.is_symlink() or self.root.parent.is_symlink():
            raise ValueError("invalid_local_namespace")
        raw = read(self.root / (name + ".json"))
        if raw is None:
            return {}
        data = decode(raw)
        if data.get("schema") != 1 or data.get("project") != self.project:
            raise ValueError("incompatible_local_state")
        return data

    @contextmanager
    def edit(self, name: str):
        if not name.replace("-", "").isalnum() or self.root.parent.is_symlink():
            raise ValueError("invalid_local_namespace")
        with exclusive(self.root, name):
            path = self.root / (name + ".json")
            before = read(path)
            data = self.get(name)
            data.update(schema=1, project=self.project)
            yield data
            if data and (data.get("schema") != 1 or data.get("project") != self.project):
                raise ValueError("local_namespace_changed")
            replace(path, before, canonical(data) if data else None)
