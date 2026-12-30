"""Portable mutable notebook projects and revision recovery (SUB-865)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from functools import lru_cache
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from .limits import LIMITS
from .notebook_lock import let_go

__all__ = [
    "Block",
    "DraftCommit",
    "NotebookChange",
    "NotebookProject",
    "Page",
    "ProjectDraft",
    "ProjectError",
    "ProjectErrorCode",
    "ProjectSnapshot",
    "new_id",
]

_SCHEMA = "synth.notebook-project.v2"
_SCHEMA_V1 = "synth.notebook-project.v1"
_SCHEMA_V0 = "synth.notebook-project.v0"
_LEGACY_SCHEMAS = (_SCHEMA_V0, _SCHEMA_V1)
_DIRECTORY = ".synth-notebook"
_MANIFEST = "project.json"
_MAX_BYTES = LIMITS.notebook_project_max_bytes
_MAX_PAGES = LIMITS.notebook_project_max_pages
_MAX_BLOCKS = LIMITS.notebook_project_max_blocks
_MAX_REFERENCES = LIMITS.notebook_project_max_references
_MAX_TEXT = LIMITS.notebook_project_max_text
_MAX_METADATA_ENTRIES = LIMITS.notebook_project_max_metadata_entries
_CHECKED_METADATA = LIMITS.notebook_project_checked_metadata
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
_DIGEST = re.compile(r"[a-f0-9]{64}")


class ProjectErrorCode(StrEnum):
    INVALID = "invalid_project"
    MISSING = "missing_project"
    CONFLICT = "stale_project_revision"
    EXISTS = "project_exists"
    UNSUPPORTED = "unsupported_project_version"
    UNSAFE_PATH = "unsafe_project_path"
    LIMIT = "project_limit_exceeded"
    STORAGE = "project_storage_error"


class ProjectError(ValueError):
    def __init__(self, code: ProjectErrorCode, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def new_id() -> str:
    return str(uuid4())


@dataclass(frozen=True, slots=True)
class Block:
    id: str
    text: str
    references: tuple[str, ...] = ()
    metadata: str = ""


@dataclass(frozen=True, slots=True)
class Page:
    id: str
    title: str
    blocks: tuple[Block, ...] = ()


@dataclass(frozen=True, slots=True)
class ProjectSnapshot:
    project_id: str
    revision: str
    title: str
    pages: tuple[Page, ...]
    schema: str


@dataclass(frozen=True, slots=True)
class ProjectDraft:
    id: str
    base_revision: str
    candidate: ProjectSnapshot


@dataclass(frozen=True, slots=True)
class DraftCommit:
    """Whether this call replaced the manifest, decided under the writer lock."""

    snapshot: ProjectSnapshot
    replaced: bool


@dataclass(frozen=True, slots=True)
class NotebookChange:
    """What became of a change whose sender got no answer. The revisions and the new line are there when it was made."""

    id: str
    made: bool
    before: str | None = None
    revision: str | None = None
    added_block_id: str | None = None


class NotebookProject:
    """A folder-local store. Reads are passive and do not create any files."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).absolute()
        self._directory = self.root / _DIRECTORY

    @property
    def notebook_root(self) -> Path:
        """Private notes and immutable evidence normally travel with the native files."""
        return self.root

    @classmethod
    def create(cls, root: Path, title: str, *, new_directory: bool = False) -> NotebookProject:
        project = cls(root)
        payload = _payload(new_id(), title, ())
        raw = _canonical_json_bytes(payload)
        _decode(raw)
        _check_root(project.root, reject_symlink_parents=new_directory)
        try:
            project.root.mkdir(mode=0o700, parents=not new_directory, exist_ok=not new_directory)
            with _open_root(project.root) as root_directory:
                os.mkdir(_DIRECTORY, mode=0o700, dir_fd=root_directory)
        except FileExistsError as exc:
            raise ProjectError(ProjectErrorCode.EXISTS, "project directory") from exc
        except OSError as exc:
            raise ProjectError(ProjectErrorCode.STORAGE, "create project directory") from exc
        with _open_metadata(project._directory) as directory:
            _write(directory, _revision_name(_decode(raw).revision), raw)
            _write(directory, _MANIFEST, raw)
        return project

    @classmethod
    def open(cls, root: Path) -> NotebookProject:
        project = cls(root)
        project.read()
        return project

    def read(self) -> ProjectSnapshot:
        with _open_metadata(self._directory) as directory:
            return _decode(_read(directory, _MANIFEST))

    def revision(self, revision: str) -> ProjectSnapshot:
        filename = _revision_name(revision)
        with _open_metadata(self._directory) as directory:
            current = _decode(_read(directory, _MANIFEST))
            if current.revision == revision:
                return current
            snapshot = _decode(_read(directory, filename))
            if snapshot.revision != revision or snapshot.project_id != current.project_id:
                raise ProjectError(ProjectErrorCode.INVALID, "revision identity changed")
            return snapshot

    def stage_draft(
        self, base_revision: str, *, title: str, pages: Sequence[Page], change_id: str | None = None
    ) -> str:
        """Retain a candidate before attempting a revision check. A CHANGE_ID names one change and is used once."""
        _revision_name(base_revision)
        with self._write_lock() as directory:
            current = _decode(_read(directory, _MANIFEST))
            if current.schema != _SCHEMA:
                raise ProjectError(ProjectErrorCode.UNSUPPORTED, "explicit migration required")
            draft_id = change_id or new_id()
            if change_id is not None and any(
                _exists(directory, name(change_id)) for name in (_draft_name, _receipt_name)
            ):
                raise ProjectError(ProjectErrorCode.CONFLICT, "change was sent before")
            raw, payload = _draft(base_revision, current.project_id, title, pages)
            _decode(_canonical_json_bytes(payload))
            _write(directory, _draft_name(draft_id), raw)
            return draft_id

    def draft_ids(self) -> tuple[str, ...]:
        with _open_metadata(self._directory) as directory:
            pending = []
            with os.scandir(directory) as entries:
                for count, entry in enumerate(entries, start=1):
                    if count > _MAX_METADATA_ENTRIES:
                        raise ProjectError(ProjectErrorCode.LIMIT, "project metadata entry count")
                    name = entry.name
                    if (
                        name.startswith("draft-")
                        and name.endswith(".json")
                        and _ID.fullmatch(name[6:-5])
                    ):
                        pending.append(name[6:-5])
            return tuple(sorted(pending))

    def read_draft(self, draft_id: str) -> ProjectDraft:
        with _open_metadata(self._directory) as directory:
            return self._read_draft(directory, draft_id)

    def commit_draft(self, draft_id: str) -> ProjectSnapshot:
        return self.commit_draft_result(draft_id).snapshot

    def commit_draft_result(self, draft_id: str) -> DraftCommit:
        with self._write_lock() as directory:
            receipt = self._receipt(directory, draft_id)
            if receipt is not None:
                self._remove_pending(directory, draft_id)
                return DraftCommit(receipt.candidate, replaced=False)
            draft = self._read_draft(directory, draft_id)
            current_raw = _read(directory, _MANIFEST)
            current = _decode(current_raw)
            if current.project_id != draft.candidate.project_id:
                raise ProjectError(ProjectErrorCode.CONFLICT, f"project changed; draft {draft_id}")
            if current.schema != _SCHEMA:
                raise ProjectError(ProjectErrorCode.UNSUPPORTED, "explicit migration required")
            if draft.candidate.schema != _SCHEMA:
                raise ProjectError(ProjectErrorCode.UNSUPPORTED, "restage legacy draft explicitly")
            if current.revision == draft.candidate.revision:
                self._finish_draft(directory, draft)
                return DraftCommit(current, replaced=False)
            if current.revision != draft.base_revision:
                raise ProjectError(ProjectErrorCode.CONFLICT, f"retained draft {draft_id}")
            raw = _canonical_json_bytes(
                _payload(current.project_id, draft.candidate.title, draft.candidate.pages)
            )
            if _decode(raw).revision != draft.candidate.revision:
                raise ProjectError(ProjectErrorCode.INVALID, "draft candidate is not canonical")
            self._replace(directory, current_raw, raw)
            self._finish_draft(directory, draft)
            return DraftCommit(draft.candidate, replaced=True)

    def save(
        self, base_revision: str, *, title: str, pages: Sequence[Page], change_id: str | None = None
    ) -> ProjectSnapshot:
        draft_id = self.stage_draft(base_revision, title=title, pages=pages, change_id=change_id)
        return self.commit_draft(draft_id)

    def change(self, change_id: str) -> NotebookChange | None:
        """Whether the save with CHANGE_ID was made. None when the files do not say it for certain."""
        with _open_metadata(self._directory) as directory:
            draft = self._receipt(directory, change_id)
            if draft is None:
                if not _exists(directory, _draft_name(change_id)):
                    return NotebookChange(change_id, made=False)
                # The writer ended before its receipt. The project itself says whether the change is in it.
                draft = self._read_draft(directory, change_id)
                current = _decode(_read(directory, _MANIFEST)).revision
                if current == draft.base_revision:
                    return NotebookChange(change_id, made=False)
                if current != draft.candidate.revision:
                    return None
            base = _decode(_read(directory, _revision_name(draft.base_revision)))
        known = {block.id for page in base.pages for block in page.blocks}
        added = (block.id for page in draft.candidate.pages for block in page.blocks if block.id not in known)
        return NotebookChange(change_id, True, draft.base_revision, draft.candidate.revision, next(added, None))

    def migrate(self, base_revision: str) -> ProjectSnapshot:
        """Migrate the legacy block format explicitly and keep the original revision."""
        with self._write_lock() as directory:
            old_raw = _read(directory, _MANIFEST)
            old = _decode(old_raw)
            if old.revision != base_revision:
                raise ProjectError(ProjectErrorCode.CONFLICT, "migration base changed")
            if old.schema not in _LEGACY_SCHEMAS:
                raise ProjectError(ProjectErrorCode.UNSUPPORTED, "migration requires v0 or v1")
            raw = _canonical_json_bytes(_payload(old.project_id, old.title, old.pages))
            result = _decode(raw)
            self._replace(directory, old_raw, raw)
            return result

    def rebuild_index(self) -> dict[str, Page | Block]:
        index: dict[str, Page | Block] = {}
        for page in self.read().pages:
            index[page.id] = page
            for block in page.blocks:
                index[block.id] = block
        return index

    def _read_draft(self, directory: int, draft_id: str) -> ProjectDraft:
        receipt = self._receipt(directory, draft_id)
        if receipt is not None:
            return receipt
        payload = _parse(_read(directory, _draft_name(draft_id)))
        payload = _fields(payload, {"base_revision", "candidate"})
        base = payload["base_revision"]
        _revision_name(base)
        candidate = _decode(_canonical_json_bytes(payload["candidate"]))
        return ProjectDraft(draft_id, base, candidate)

    def _receipt(self, directory: int, draft_id: str) -> ProjectDraft | None:
        try:
            raw = _read(directory, _receipt_name(draft_id))
        except ProjectError as exc:
            if exc.code == ProjectErrorCode.MISSING:
                return None
            raise
        payload = _fields(_parse(raw), {"base_revision", "candidate_revision"})
        base = payload["base_revision"]
        _revision_name(base)
        revision = payload["candidate_revision"]
        candidate = _decode(_read(directory, _revision_name(revision)))
        current = _decode(_read(directory, _MANIFEST))
        if candidate.revision != revision or candidate.project_id != current.project_id:
            raise ProjectError(ProjectErrorCode.INVALID, "draft receipt revision changed")
        return ProjectDraft(draft_id, base, candidate)

    def _finish_draft(self, directory: int, draft: ProjectDraft) -> None:
        # The receipt persists before removal, so a repeated commit cannot replay an edit.
        candidate = _canonical_json_bytes(
            _payload(draft.candidate.project_id, draft.candidate.title, draft.candidate.pages)
        )
        _write(directory, _revision_name(draft.candidate.revision), candidate)
        receipt = _canonical_json_bytes(
            {
                "base_revision": draft.base_revision,
                "candidate_revision": draft.candidate.revision,
            }
        )
        _write(directory, _receipt_name(draft.id), receipt)
        self._remove_pending(directory, draft.id)

    def _remove_pending(self, directory: int, draft_id: str) -> None:
        try:
            os.unlink(_draft_name(draft_id), dir_fd=directory)
        except FileNotFoundError:
            return
        os.fsync(directory)

    def _replace(self, directory: int, before: bytes, after: bytes) -> None:
        previous = _decode(before)
        candidate = _decode(after)
        _write(directory, _revision_name(previous.revision), before)
        _write(directory, _revision_name(candidate.revision), after)
        _write(directory, _MANIFEST, after, expected=before)
        if _read(directory, _MANIFEST) != after:
            raise ProjectError(ProjectErrorCode.CONFLICT, "external edit after write")

    @contextmanager
    def _write_lock(self) -> Iterator[int]:
        with _open_metadata(self._directory) as directory:
            lock = os.open(
                "write.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=directory,
            )
            try:
                metadata = os.fstat(lock)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise ProjectError(ProjectErrorCode.UNSAFE_PATH, "write.lock")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ProjectError(ProjectErrorCode.CONFLICT, "project writer busy") from exc
                yield directory
            finally:
                let_go(lock)


def _fields(payload: Any, expected: set[str]) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ProjectError(ProjectErrorCode.INVALID, f"expected fields {sorted(expected)}")
    return payload


def _string(value: Any, field: str, *, maximum: int) -> str:
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise ProjectError(ProjectErrorCode.INVALID, field)
    return value


def _id(value: Any) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise ProjectError(ProjectErrorCode.INVALID, "invalid identifier")
    return value


def _revision_name(value: Any) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ProjectError(ProjectErrorCode.INVALID, "invalid revision")
    return f"revision-{value}.json"


def _draft_name(value: str) -> str:
    return f"draft-{_id(value)}.json"


def _receipt_name(value: str) -> str:
    return f"applied-{_id(value)}.json"


def _reference(value: Any) -> str:
    path = _string(value, "reference", maximum=1024)
    parts = PurePosixPath(path).parts
    if (
        not parts
        or path.startswith("/")
        or "\\" in path
        or ":" in path
        or any(part in {".", "..", _DIRECTORY} for part in path.split("/"))
        or any(not part for part in path.split("/"))
    ):
        raise ProjectError(ProjectErrorCode.UNSAFE_PATH, "reference must be project-relative")
    return path


def _list(value: Any, maximum: int) -> list[Any]:
    if not isinstance(value, list):
        raise ProjectError(ProjectErrorCode.INVALID, "expected array")
    if len(value) > maximum:
        raise ProjectError(ProjectErrorCode.LIMIT, "array too large")
    return value


def _parse(raw: bytes) -> Any:
    if len(raw) > _MAX_BYTES:
        raise ProjectError(ProjectErrorCode.LIMIT, "metadata too large")
    try:
        return _loads_strict_json(raw.decode())
    except RecursionError as exc:
        raise ProjectError(ProjectErrorCode.LIMIT, "JSON nesting exceeds parser limit") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProjectError(ProjectErrorCode.INVALID, "project JSON") from exc


@lru_cache(maxsize=LIMITS.notebook_project_read_revisions)
def _decode(raw: bytes) -> ProjectSnapshot:
    payload = _parse(raw)
    if not isinstance(payload, dict):
        raise ProjectError(ProjectErrorCode.INVALID, "expected project object")
    schema = payload.get("schema")
    if schema not in (*_LEGACY_SCHEMAS, _SCHEMA):
        raise ProjectError(ProjectErrorCode.UNSUPPORTED, "unsupported notebook version")
    payload = _fields(payload, {"schema", "project_id", "title", "pages"})
    project_id = _id(payload["project_id"])
    seen = {project_id}
    pages: list[Page] = []
    for item in _list(payload["pages"], _MAX_PAGES):
        page = _fields(item, {"id", "title", "blocks"})
        page_id = _id(page["id"])
        _claim_id(page_id, seen)
        blocks: list[Block] = []
        for item in _list(page["blocks"], _MAX_BLOCKS):
            keys = {"id", "text"}
            if schema != _SCHEMA_V0:
                keys.add("references")
            if schema == _SCHEMA and isinstance(item, dict) and "metadata" in item:
                keys.add("metadata")
            block = _fields(item, keys)
            block_id = _id(block["id"])
            _claim_id(block_id, seen)
            references = (
                ()
                if schema == _SCHEMA_V0
                else tuple(_reference(ref) for ref in _list(block["references"], _MAX_REFERENCES))
            )
            blocks.append(
                Block(
                    block_id,
                    _string(block["text"], "text", maximum=_MAX_TEXT),
                    references,
                    _metadata(block.get("metadata", "")) if schema == _SCHEMA else "",
                )
            )
        pages.append(
            Page(page_id, _string(page["title"], "page title", maximum=1024), tuple(blocks))
        )
    return ProjectSnapshot(
        project_id,
        hashlib.sha256(raw).hexdigest(),
        _string(payload["title"], "project title", maximum=1024),
        tuple(pages),
        schema,
    )


def _metadata(value: Any) -> str:
    """An inert, optional canonical JSON object for presentation metadata."""
    text = _string(value, "block metadata", maximum=_MAX_TEXT)
    return text if not text else _canonical_metadata(text)


@lru_cache(maxsize=_CHECKED_METADATA)
def _canonical_metadata(text: str) -> str:
    """TEXT if it is canonical. One change of a page reads each line's many times over, and it seldom differs."""
    try:
        payload = _parse(text.encode())
    except UnicodeEncodeError as exc:
        raise ProjectError(ProjectErrorCode.INVALID, "block metadata encoding") from exc
    if not isinstance(payload, dict):
        raise ProjectError(ProjectErrorCode.INVALID, "block metadata must be a JSON object")
    if _canonical_json_bytes(payload).decode() != text:
        raise ProjectError(ProjectErrorCode.INVALID, "block metadata must be canonical JSON")
    return text


def _claim_id(identifier: str, seen: set[str]) -> None:
    if identifier in seen:
        raise ProjectError(ProjectErrorCode.INVALID, "duplicate identifier")
    if len(seen) >= _MAX_BLOCKS + _MAX_PAGES + 1:
        raise ProjectError(ProjectErrorCode.LIMIT, "too many identifiers")
    seen.add(identifier)


def _draft(base: str, project_id: str, title: str, pages: Sequence[Page]) -> tuple[bytes, dict[str, Any]]:
    """The draft and its candidate. Where a line or the notebook is full, the record of writers gives way to words."""
    from .notebook_authorship import fitted, make_room

    pages = [replace(page, blocks=tuple(fitted(block, _MAX_TEXT) for block in page.blocks)) for page in pages]
    payload = _payload(project_id, title, pages)
    raw = _canonical_json_bytes({"base_revision": base, "candidate": payload})
    if (over := len(raw) - _MAX_BYTES) > 0:
        room = iter(make_room([block for page in pages for block in page.blocks], over))
        payload = _payload(project_id, title, [replace(p, blocks=tuple(islice(room, len(p.blocks)))) for p in pages])
        raw = _canonical_json_bytes({"base_revision": base, "candidate": payload})
    return raw, payload


def _payload(project_id: str, title: str, pages: Sequence[Page]) -> dict[str, Any]:
    return {
        "schema": _SCHEMA,
        "project_id": project_id,
        "title": title,
        "pages": [asdict(page) for page in pages],
    }


def _exists(directory: int, filename: str) -> bool:
    try:
        os.stat(filename, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _read(directory: int, filename: str) -> bytes:
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError as exc:
        raise ProjectError(ProjectErrorCode.MISSING, filename) from exc
    except OSError as exc:
        raise ProjectError(ProjectErrorCode.STORAGE, filename) from exc
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ProjectError(ProjectErrorCode.UNSAFE_PATH, filename)
        content = stream.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ProjectError(ProjectErrorCode.LIMIT, filename)
    return content


def _write(directory: int, filename: str, raw: bytes, *, expected: bytes | None = None) -> None:
    if len(raw) > _MAX_BYTES:
        raise ProjectError(ProjectErrorCode.LIMIT, filename)
    # It keeps the ending: what is closed by its name stays closed while it is written.
    temporary = f".{new_id()}.{filename}"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    replaced = False
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # The comparison follows preparation and fsync of the replacement bytes.
        # Noncooperating processes can still race an atomic rename; use the writer lock
        # for applications that edit notebook metadata directly.
        if expected is not None and _read(directory, filename) != expected:
            raise ProjectError(ProjectErrorCode.CONFLICT, "project changed during write")
        os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        replaced = True
        os.fsync(directory)
    finally:
        if not replaced:
            os.unlink(temporary, dir_fd=directory)


def _is_system_root_symlink(path: Path) -> bool:
    """True only for root-owned top-level OS directory aliases (e.g. macOS `/tmp` -> `/private/tmp`)."""
    if path.parent != Path(path.anchor) or os.getuid() == 0:
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) and info.st_uid == 0


def _check_root(root: Path, *, reject_symlink_parents: bool = False) -> None:
    try:
        if root.is_symlink():
            raise ProjectError(ProjectErrorCode.UNSAFE_PATH, "project root contains symlink")
        if reject_symlink_parents:
            for ancestor in root.parents:
                if ancestor.is_symlink() and not _is_system_root_symlink(ancestor):
                    raise ProjectError(ProjectErrorCode.UNSAFE_PATH, "project root contains symlink")
        parent = root.parent.resolve(strict=False)
        resolved = root.resolve(strict=False)
    except ProjectError:
        raise
    except (OSError, RuntimeError) as exc:
        raise ProjectError(ProjectErrorCode.UNSAFE_PATH, "project root resolution") from exc
    expected = parent / root.name if root.name else parent
    if resolved != expected:
        raise ProjectError(ProjectErrorCode.UNSAFE_PATH, "project root contains symlink")


@contextmanager
def _open_root(root: Path) -> Iterator[int]:
    _check_root(root)
    try:
        descriptor = os.open(root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    except OSError as exc:
        raise ProjectError(ProjectErrorCode.STORAGE, "open project root") from exc
    try:
        yield descriptor
    except OSError as exc:
        raise ProjectError(ProjectErrorCode.STORAGE, "project folder operation") from exc
    finally:
        os.close(descriptor)


@contextmanager
def _open_metadata(path: Path) -> Iterator[int]:
    with _open_root(path.parent) as root_directory:
        try:
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=root_directory
            )
        except FileNotFoundError as exc:
            raise ProjectError(ProjectErrorCode.MISSING, "project metadata") from exc
        except OSError as exc:
            raise ProjectError(ProjectErrorCode.STORAGE, "open project metadata") from exc
        try:
            metadata = os.fstat(descriptor)
            if metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
                raise ProjectError(ProjectErrorCode.UNSAFE_PATH, "project metadata ownership")
            yield descriptor
        finally:
            os.close(descriptor)


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    try:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except RecursionError as exc:
        raise ProjectError(ProjectErrorCode.LIMIT, "JSON nesting exceeds parser limit") from exc
    except (TypeError, ValueError) as exc:
        raise ProjectError(ProjectErrorCode.INVALID, "invalid project payload") from exc


def _loads_strict_json(text: str) -> Any:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ProjectError(ProjectErrorCode.INVALID, "duplicate JSON field")
            result[key] = value
        return result

    def invalid_constant(value: str) -> None:
        raise ProjectError(ProjectErrorCode.INVALID, f"invalid JSON constant {value}")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid_constant)
