"""Read installed package files without following a link or trusting a size."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path, PurePosixPath

from ..project_file import open_folder

__all__ = ("PACKAGE_DEPTH_MAX", "capture_at", "capture_file", "copy_package", "read_views")

PACKAGE_DEPTH_MAX = 8
_FILE_BYTES_MAX = 256 * 1024
_PACKAGE_BYTES_MAX = 2 * 1024 * 1024
_PACKAGE_ENTRIES_MAX = 128
_FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}")


def capture_file(root: Path, relative: str) -> bytes:
    parts = PurePosixPath(relative).parts
    with open_folder(root, parts[:-1]) as fd:
        return capture_at(fd, parts[-1])[0]


def capture_at(parent: int, name: str) -> tuple[bytes, os.stat_result]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > _FILE_BYTES_MAX:
            raise ValueError("expected one bounded regular file")
        data = stream.read(_FILE_BYTES_MAX + 1)
        after = os.fstat(stream.fileno())
    if len(data) != before.st_size or (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
        after.st_mtime_ns, after.st_ctime_ns, after.st_size
    ):
        raise ValueError("file changed while capturing tool inputs")
    return data, after


def read_views(workspace: Path, package: str) -> dict[str, str]:
    try:
        with open_folder(workspace, PurePosixPath(f"{package}/views").parts) as views:
            names = sorted(name for name in os.listdir(views) if name.endswith(".toml"))
            return {f"views/{name}": capture_at(views, name)[0].decode("utf-8") for name in names}
    except FileNotFoundError:
        return {}


def copy_package(workspace: Path, relative: str, target: Path) -> None:
    """Copy one package into ``target``, read-only, within the entry, depth and byte budgets."""
    with open_folder(workspace, PurePosixPath(relative).parts) as source:
        _copy(source, target, [0, 0], 0)


def _copy(source: int, target: Path, budget: list[int], depth: int) -> None:
    if depth > PACKAGE_DEPTH_MAX:
        raise ValueError("plugin package exceeds directory depth")
    with os.scandir(source) as entries:
        for entry in entries:
            budget[0] += 1
            if budget[0] > _PACKAGE_ENTRIES_MAX or not _FILE_NAME.fullmatch(entry.name):
                raise ValueError("plugin package exceeds entry limit or contains an unsafe name")
            destination = target / entry.name
            if entry.name == "__pycache__" and entry.is_dir(follow_symlinks=False):
                continue
            if entry.is_dir(follow_symlinks=False):
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                child = os.open(entry.name, flags, dir_fd=source)
                try:
                    destination.mkdir(mode=0o700)
                    _copy(child, destination, budget, depth + 1)
                finally:
                    os.close(child)
            else:
                data, _ = capture_at(source, entry.name)
                budget[1] += len(data)
                if budget[1] > _PACKAGE_BYTES_MAX:
                    raise ValueError("plugin package exceeds byte budget")
                destination.write_bytes(data)
                destination.chmod(0o400)
