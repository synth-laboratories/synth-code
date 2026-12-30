"""Owner-side links from ordinary coding folders to private notes and threads."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .notebook_handoff_archive import publish_bytes, read_selected
from .notebook_lock import let_go
from .notebook_project import NotebookProject

__all__ = ("CodeFolder", "attach", "linked_notes", "relink", "source_project")


@dataclass(frozen=True)
class CodeFolder:
    """Use the selected folder for native files, the private project for prose."""

    root: Path
    notes: NotebookProject

    @property
    def notebook_root(self) -> Path:
        """Opening an existing folder keeps notebook records in the owner's library."""
        return self.notes.root

    def read(self):
        return self.notes.read()

    def save(self, *args, **kwargs):
        return self.notes.save(*args, **kwargs)

    def revision(self, revision):
        return self.notes.revision(revision)

    def rebuild_index(self):
        return self.notes.rebuild_index()


def _directory(path, *, private=False):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("unsafe_code_folder")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("missing_directory")
    if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("unsafe_owner")
    return info


def _binding(path):
    info = _directory(path)
    return {"path": str(path), "device": info.st_dev, "inode": info.st_ino}


def _key(path):
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def _separate(left, right):
    if left.is_relative_to(right) or right.is_relative_to(left):
        raise ValueError("code_folder_overlap")


@contextmanager
def _lock(owner):
    fd = os.open(
        owner / "code-folders.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("unsafe_owner")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        let_go(fd)


def _record(path):
    data = json.loads(read_selected(path, 32768))
    if not isinstance(data, dict) or set(data) != {"source", "notes", "id"}:
        raise ValueError("invalid_code_binding")
    return data


def _check(project, record):
    if record["id"] != project.read().project_id or record["notes"] != _binding(project.root):
        raise ValueError("code_notebook_changed")
    source = Path(record["source"]["path"])
    if record["source"] != _binding(source):
        raise ValueError("code_folder_changed")
    _separate(project.root, source)
    return source


def linked_notes(path: Path, owner: Path):
    """Resolve an existing binding. Neither CLI lookup nor search creates one."""
    _directory(owner, private=True)
    _separate(path, owner)
    index = owner / ("folder-" + _key(path) + ".json")
    if not index.exists():
        return None
    data = _record(index)
    project = NotebookProject.open(Path(data["notes"]["path"]))
    if _check(project, data) != path or _record(owner / ("notes-" + data["id"] + ".json")) != data:
        raise ValueError("invalid_code_binding")
    return project


def attach(source: Path, owner: Path, library: Path) -> NotebookProject:
    """Only the explicit Open Folder action may establish this binding."""
    _directory(owner, private=True)
    _directory(library, private=True)
    _separate(source, owner)
    _separate(source, library)
    _separate(owner, library)
    original = _binding(source)
    if os.path.lexists(source / ".synth-notebook"):
        raise ValueError("notebook_already_present")
    with _lock(owner):
        if existing := linked_notes(source, owner):
            return existing
        storage = library / "Private notes"
        storage.mkdir(mode=0o700, exist_ok=True)
        _directory(storage, private=True)
        notes = storage / _key(source)
        if notes.exists():
            project = NotebookProject.open(notes)
            data = _record(owner / ("notes-" + project.read().project_id + ".json"))
            if _check(project, data) != source:
                raise ValueError("invalid_code_binding")
        else:
            project = NotebookProject.create(notes, source.name, new_directory=True)
            data = {"source": original, "notes": _binding(notes), "id": project.read().project_id}
            publish_bytes(owner / ("notes-" + data["id"] + ".json"), json.dumps(data).encode())
        publish_bytes(owner / ("folder-" + _key(source) + ".json"), json.dumps(data).encode())
        return project


def relink(notes: NotebookProject, owner: Path, library: Path, *, former: Path, selected: Path) -> None:
    """Recover the same moved directory. Never attach a copy or grant a new root."""
    _directory(owner, private=True)
    _directory(library, private=True)
    _separate(owner, library)
    _separate(selected, owner)
    _separate(selected, library)
    if notes.root.parent != library / "Private notes" or not former.is_absolute():
        raise ValueError("invalid_code_binding")
    project_id = notes.read().project_id
    link = owner / ("notes-" + project_id + ".json")
    prior = owner / ("folder-" + _key(former) + ".json")
    index = owner / ("folder-" + _key(selected) + ".json")
    with _lock(owner):
        actual = _binding(selected)
        expected = {"id": project_id, "notes": _binding(notes.root), "source": {**actual, "path": str(former)}}
        if os.path.lexists(former) or os.path.lexists(selected / ".synth-notebook"):
            raise ValueError("code_folder_changed")
        if _record(prior) != expected:
            raise ValueError("code_folder_changed")
        updated = {**expected, "source": actual}
        current = _record(link)
        if current not in (expected, updated):
            raise ValueError("invalid_code_binding")
        data = json.dumps(updated).encode()
        # Publish the lookup first. Before the pointer commits, linked_notes
        # refuses it. A retry can finish this exact interrupted transaction.
        if os.path.lexists(index):
            if _record(index) != updated:
                raise ValueError("invalid_code_binding")
        else:
            publish_bytes(index, data)
        if current == expected:
            _replace_binding(link, data, notes, selected, former, expected, updated)
        if _check(notes, _record(link)) != selected or _record(index) != updated:
            raise ValueError("invalid_code_binding")


def _replace_binding(link, data, notes, selected, former, expected, updated):
    fd, name = tempfile.mkstemp(prefix=".relink-", dir=link.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if (
            _record(link) != expected
            or os.path.lexists(former)
            or os.path.lexists(selected / ".synth-notebook")
            or _check(notes, updated) != selected
        ):
            raise ValueError("code_folder_changed")
        os.replace(name, link)
        directory = os.open(link.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def source_project(notes: NotebookProject, owner: Path):
    """Project-supplied paths or copied IDs cannot confer access to a code folder."""
    link = owner / ("notes-" + notes.read().project_id + ".json")
    if not link.exists():
        return notes
    data = _record(link)
    source = _check(notes, data)
    _separate(source, owner)
    return CodeFolder(source, notes)
