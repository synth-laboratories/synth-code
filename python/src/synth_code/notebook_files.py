"""Bounded passive source inventory and compare-before-write text editing."""

from __future__ import annotations

import base64
import hashlib
import os
import stat
from collections.abc import Callable
from pathlib import Path

from . import notebook_review as review
from .limits import LIMITS
from .notebook_page_images import page_image
from .notebook_project import NotebookProject, new_id

__all__ = ("FileError", "handle", "inventory")

_OMIT = {"node_modules", "target", "__pycache__", "build", "dist", "venv", "vendor", "DerivedData"}
_GRAPHICS = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
}
_EXTENSIONS = (
    review._SUFFIXES
    | set(_GRAPHICS)
    | {
        ".eps",
        ".ndjson",
        ".jsonl",
        ".tsv",
        ".jl",
        ".sty",
        ".cls",
        ".bst",
        ".svg",
        ".ipynb",
    }
)
_MAX_FILES = LIMITS.notebook_files_max_files
_MAX_VISITS = LIMITS.notebook_files_max_visits


class FileError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def inventory(
    project: NotebookProject, *, progress: Callable[[int, int], None] | None = None
) -> tuple[list[str], bool]:
    """Report counts only. A directory entry is not necessarily an eligible file."""
    paths = []
    visits = 0
    reported = 0
    limited = False

    def report(*, final: bool = False) -> None:
        nonlocal reported
        if progress is None or visits <= reported:
            return
        # At most 43 frames at the 32,768-entry traversal limit, including the last update.
        if final or visits % 1024 == 0 or (visits & (visits - 1)) == 0:
            progress(visits, len(paths))
            reported = visits

    def visit(parts):
        nonlocal visits, limited
        if len(parts) > 12:
            limited = True
            return
        with review._directory(project.root, parts) as directory, os.scandir(directory) as scan:
            for entry in scan:
                if progress is not None:
                    report()
                if visits >= _MAX_VISITS or len(paths) >= _MAX_FILES:
                    limited = True
                    return
                visits += 1
                name = entry.name
                if name.startswith(".") or name in _OMIT or ":" in name or "\\" in name:
                    continue
                if not name.isprintable() or len(name) > 255:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    visit((*parts, name))
                elif (
                    entry.is_file(follow_symlinks=False)
                    and Path(name).suffix.lower() in _EXTENSIONS
                ):
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        paths.append("/".join((*parts, name)))

    visit(())
    report(final=True)
    return sorted(paths, key=str.casefold), limited


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _create(root: Path, path: str, text: str):
    parts = review._native_parts(root, path)
    with review._directory(root, parts[:-1]) as directory:
        name = ".source-" + new_id()
        fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(text.encode())
                target.flush()
                os.fsync(target.fileno())
            os.link(
                name, parts[-1], src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False
            )
            os.fsync(directory)
        except FileExistsError as exc:
            raise FileError("native_file_exists") from exc
        finally:
            os.unlink(name, dir_fd=directory)


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    path = params["path"]
    if action == "image":
        return page_image(project, path)
    if not isinstance(path, str) or len(path) > 1024:
        raise FileError("invalid_native_path")
    if action in {"check", "asset"}:
        from .notebook_policy import _read_input

        if (
            any(part.startswith(".") for part in path.split("/"))
            or Path(path).suffix.lower() not in _EXTENSIONS
        ):
            raise FileError("unsupported_file")
        data = _read_input(project.root, path)
        sha = hashlib.sha256(data).hexdigest()
        if action == "check":
            return {"digest": sha}
        if sha != params.get("digest"):
            raise FileError("stale_asset")
        suffix = Path(path).suffix.lower()
        summary = {"digest": sha, "size": len(data)}
        if suffix == ".eps":
            return summary
        if suffix not in _GRAPHICS:
            raise FileError("unsupported_file")
        mime, magic = _GRAPHICS[suffix]
        if not data.startswith(magic):
            raise FileError("unrecognized_figure_format")
        return {**summary, "mime": mime, "base64": base64.b64encode(data).decode("ascii")}
    if action == "compare":
        from .notebook_changes import compare

        return compare(project.root, path)
    if action == "read":
        before = review._native_read(project.root, path)
        return {"path": path, "text": before["text"], "digest": _digest(before["text"])}
    if action != "save":
        raise FileError("unknown_file_action")
    text = params["text"]
    if not isinstance(text, str) or "\0" in text or len(text.encode()) > review._MAX_TEXT_BYTES:
        raise FileError("invalid_text")
    if params["base_digest"] is None:
        _create(project.root, path, text)
    else:
        before = review._native_read(project.root, path)
        if _digest(before["text"]) != params["base_digest"]:
            raise FileError("native_file_changed")
        review._native_write(project.root, path, before, {"text": text, "mode": before["mode"]})
    return {"path": path, "digest": _digest(text)}
