"""Scoped read-only root file tools and local bounded PNG descriptor for bound advisors.

This module enforces strict host-approved root confinement for read-only file
inspection without ever following symlinks, widening caller bounds, mutating
approved roots, or claiming literal model vision for derived PNG descriptors.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import struct
import zlib
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .credential_files import CredentialHomes, process_homes, project_credential
from .limits import LIMITS
from .off_limits import OffLimits, OffLimitsUnreadable
from .private_notes import is_store
from .redact import redact

__all__ = [
    "DEFAULT_MAX_LIST_ENTRIES",
    "DEFAULT_MAX_READ_BYTES",
    "SUPPORTED_TOOLS",
    "InvalidImageError",
    "LocalPngDescriptor",
    "OutsideRootError",
    "ParentTraversalError",
    "PngChunkSummary",
    "PngVisualSummary",
    "ReadOnlyRoot",
    "RevisionChangedError",
    "RootAccessRevokedError",
    "ScopedDirEntry",
    "ScopedDirListing",
    "ScopedReadError",
    "ScopedReadReceipt",
    "ScopedRootReader",
    "ScopedTextMatch",
    "ScopedTextSearchResult",
    "SensitiveFileError",
    "SizeLimitExceededError",
    "SymlinkRefusedError",
    "UndeclaredToolError",
]

DEFAULT_MAX_READ_BYTES = LIMITS.paste_message_blob_bytes_max
DEFAULT_MAX_LIST_ENTRIES = LIMITS.prompt_history_entries_max
_DEFAULT_READ_CHUNK_BYTES = LIMITS.blob_read_page_bytes
_MAX_PNG_CHUNKS = LIMITS.artifact_comparison_events_max
_MAX_PNG_TEXT_ENTRIES = LIMITS.paste_message_parts_max
_MAX_PNG_TEXT_VALUE_CHARS = LIMITS.composer_failure_text_max
_MAX_PNG_DECOMPRESSED_BYTES = LIMITS.image_attachment_bytes_max
_MAX_DISTINCT_COLORS_TRACKED = LIMITS.composer_failure_text_max
_MAX_SEARCH_MATCHES = LIMITS.paste_message_parts_max
_MAX_SEARCH_FILES = DEFAULT_MAX_LIST_ENTRIES
_MAX_SEARCH_LINE_CHARS = LIMITS.composer_failure_text_max
_MAX_SEARCH_TOTAL_BYTES = LIMITS.image_attachment_bytes_max

SUPPORTED_TOOLS: frozenset[str] = frozenset(
    {"read_file", "count_bytes", "list_dir", "search_text", "describe_local_png"}
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_TYPES: dict[int, tuple[str, tuple[int, ...], int]] = {
    0: ("grayscale", (1, 2, 4, 8, 16), 1),
    2: ("rgb", (8, 16), 3),
    3: ("indexed", (1, 2, 4, 8), 1),
    4: ("grayscale_alpha", (8, 16), 2),
    6: ("rgba", (8, 16), 4),
}
_SENSITIVE_METADATA_TOKENS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
)


# ---------------------------------------------------------------- typed errors


class ScopedReadError(ValueError):
    """Base typed error for all scoped read-only root refusals."""

    code: str = "scoped_read_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        root_id: str | None = None,
        relative_path: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.root_id = root_id
        self.relative_path = relative_path
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": str(self),
        }
        if self.root_id is not None:
            payload["root_id"] = self.root_id
        if self.relative_path is not None:
            payload["relative_path"] = self.relative_path
        if self.detail is not None:
            payload["detail"] = self.detail
        return payload


class OutsideRootError(ScopedReadError):
    """Raised when a root ID is unknown or a path escapes or sits outside an approved root."""

    code: str = "outside_root"


class ParentTraversalError(ScopedReadError):
    """Raised when a relative path contains parent-directory traversal (`..`)."""

    code: str = "parent_traversal"


class SymlinkRefusedError(ScopedReadError):
    """Raised when any component along the resolved path chain is a symbolic link."""

    code: str = "symlink_refused"


class SensitiveFileError(ScopedReadError):
    """Raised for a sign-in or key file, and for anything in a notebook's own store."""

    code: str = "sensitive_file"


class RevisionChangedError(ScopedReadError):
    """Raised when a conditional read's expected SHA-256 digest does not match current bytes."""

    code: str = "revision_changed"

    def __init__(
        self,
        message: str,
        *,
        expected_sha256: str | None = None,
        actual_sha256: str | None = None,
        root_id: str | None = None,
        relative_path: str | None = None,
    ) -> None:
        super().__init__(
            message,
            root_id=root_id,
            relative_path=relative_path,
            detail=f"expected={expected_sha256},actual={actual_sha256}",
        )
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256


class SizeLimitExceededError(ScopedReadError):
    """Raised when a target file exceeds the effective byte ceiling."""

    code: str = "size_limit_exceeded"

    def __init__(
        self,
        message: str,
        *,
        limit_bytes: int | None = None,
        actual_bytes: int | None = None,
        root_id: str | None = None,
        relative_path: str | None = None,
    ) -> None:
        super().__init__(
            message,
            root_id=root_id,
            relative_path=relative_path,
            detail=f"limit_bytes={limit_bytes},actual_bytes={actual_bytes}",
        )
        self.limit_bytes = limit_bytes
        self.actual_bytes = actual_bytes


class UndeclaredToolError(ScopedReadError):
    """Raised when a caller invokes a tool outside the bound policy's allowed_tools set."""

    code: str = "undeclared_tool"


class RootAccessRevokedError(ScopedReadError):
    """Raised when scoped root access has been revoked or its binding generation is inactive."""

    code: str = "root_access_revoked"


class InvalidImageError(ScopedReadError):
    """Raised when a target file is not a valid or parseable PNG image."""

    code: str = "invalid_image"


# ---------------------------------------------------------------- data models


@dataclass(frozen=True, slots=True)
class ReadOnlyRoot:
    """One explicitly host-approved read-only filesystem root."""

    root_id: str
    root_path: Path

    def __post_init__(self) -> None:
        if not isinstance(self.root_id, str) or not self.root_id.strip():
            raise ValueError("root_id must be a non-empty string")
        if self.root_id != self.root_id.strip():
            raise ValueError("root_id must not have leading or trailing whitespace")
        if "\x00" in self.root_id or "/" in self.root_id or "\\" in self.root_id:
            raise ValueError("root_id must not contain NUL bytes or path separators")
        if isinstance(self.root_path, str):
            object.__setattr__(self, "root_path", Path(self.root_path))
        elif not isinstance(self.root_path, Path):
            raise TypeError("root_path must be a Path or str")


@dataclass(frozen=True, slots=True)
class ScopedReadReceipt:
    """Immutable audit receipt recorded for every completed scoped read operation."""

    root_id: str
    relative_path: str
    bytes_read: int
    revision: str
    content_sha256: str
    generation: int
    tool_name: str
    observed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_id": self.root_id,
            "relative_path": self.relative_path,
            "bytes_read": self.bytes_read,
            "revision": self.revision,
            "content_sha256": self.content_sha256,
            "generation": self.generation,
            "tool_name": self.tool_name,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True, slots=True)
class ScopedDirEntry:
    """One directory entry from a bounded scoped listing; symlink targets are never exposed."""

    name: str
    relative_path: str
    entry_type: str
    size_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "relative_path": self.relative_path,
            "entry_type": self.entry_type,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True, slots=True)
class ScopedDirListing:
    """Bounded, deterministically sorted directory listing with receipt."""

    root_id: str
    relative_path: str
    entries: tuple[ScopedDirEntry, ...]
    truncated: bool
    total_entries: int
    receipt: ScopedReadReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_id": self.root_id,
            "relative_path": self.relative_path,
            "entries": [entry.to_dict() for entry in self.entries],
            "truncated": self.truncated,
            "total_entries": self.total_entries,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ScopedTextMatch:
    """One bounded, redacted line match from a scoped text search."""

    relative_path: str
    line_number: int
    line_text: str
    file_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "line_number": self.line_number,
            "line_text": self.line_text,
            "file_sha256": self.file_sha256,
        }


@dataclass(frozen=True, slots=True)
class ScopedTextSearchResult:
    """Bounded, deterministically ordered scoped text search result with receipt."""

    root_id: str
    relative_path: str
    query_redacted: str
    case_sensitive: bool
    matches: tuple[ScopedTextMatch, ...]
    files_scanned: int
    truncated: bool
    receipt: ScopedReadReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_id": self.root_id,
            "relative_path": self.relative_path,
            "query_redacted": self.query_redacted,
            "case_sensitive": self.case_sensitive,
            "matches": [match.to_dict() for match in self.matches],
            "files_scanned": self.files_scanned,
            "truncated": self.truncated,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class PngChunkSummary:
    """Type and payload byte size of a single validated PNG chunk."""

    chunk_type: str
    byte_size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_type": self.chunk_type,
            "byte_size": self.byte_size,
        }


@dataclass(frozen=True, slots=True)
class PngVisualSummary:
    """Basic local pixel summary derived strictly from decoded PNG scanlines."""

    decodable: bool
    pixel_count: int
    non_empty: bool
    mean_rgb: tuple[float, float, float] | None
    mean_luminance: float | None
    brightness_bucket: str
    dominant_channel: str
    distinct_colors_sampled: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "decodable": self.decodable,
            "pixel_count": self.pixel_count,
            "non_empty": self.non_empty,
            "mean_rgb": list(self.mean_rgb) if self.mean_rgb is not None else None,
            "mean_luminance": self.mean_luminance,
            "brightness_bucket": self.brightness_bucket,
            "dominant_channel": self.dominant_channel,
            "distinct_colors_sampled": self.distinct_colors_sampled,
        }


@dataclass(frozen=True, slots=True)
class LocalPngDescriptor:
    """Bounded, locally derived PNG metadata and visual summary descriptor."""

    root_id: str
    relative_path: str
    byte_size: int
    width: int
    height: int
    bit_depth: int
    color_type: int
    color_type_name: str
    interlace_method: int
    chunks: tuple[PngChunkSummary, ...]
    text_metadata: tuple[tuple[str, str], ...]
    visual_summary: PngVisualSummary
    source_sha256: str
    descriptor_sha256: str
    derived_local_descriptor: bool = True
    literal_model_vision: bool = False
    receipt: ScopedReadReceipt | None = None

    def __post_init__(self) -> None:
        if self.derived_local_descriptor is not True:
            raise ValueError("derived_local_descriptor must always be True")
        if self.literal_model_vision is not False:
            raise ValueError("literal_model_vision must always be False")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "root_id": self.root_id,
            "relative_path": self.relative_path,
            "byte_size": self.byte_size,
            "width": self.width,
            "height": self.height,
            "bit_depth": self.bit_depth,
            "color_type": self.color_type,
            "color_type_name": self.color_type_name,
            "interlace_method": self.interlace_method,
            "chunks": [chunk.to_dict() for chunk in self.chunks],
            "text_metadata": [
                {"key": key, "value": value} for key, value in self.text_metadata
            ],
            "visual_summary": self.visual_summary.to_dict(),
            "source_sha256": self.source_sha256,
            "descriptor_sha256": self.descriptor_sha256,
            "derived_local_descriptor": self.derived_local_descriptor,
            "literal_model_vision": self.literal_model_vision,
        }
        if self.receipt is not None:
            payload["receipt"] = self.receipt.to_dict()
        return payload


@dataclass(frozen=True, slots=True)
class _RegisteredRoot:
    root_id: str
    original_path: Path
    canonical_path: Path
    st_dev: int
    st_ino: int


# ---------------------------------------------------------------- helpers


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _is_windows_drive_path(raw: str) -> bool:
    drive_prefix_len = 2
    return len(raw) >= drive_prefix_len and raw[1] == ":" and raw[0].isalpha()


def _parse_relative_components(
    relative_path: str | Path,
    *,
    root_id: str,
    allow_root_dir: bool,
) -> tuple[tuple[str, ...], str]:
    if isinstance(relative_path, Path):
        raw = str(relative_path)
    elif isinstance(relative_path, str):
        raw = relative_path
    else:
        raise OutsideRootError(
            "relative_path must be a string or Path",
            root_id=root_id,
        )

    if "\x00" in raw:
        raise OutsideRootError(
            "path must not contain NUL bytes",
            root_id=root_id,
            relative_path=raw,
        )

    if (
        raw.startswith(("/", "\\"))
        or _is_windows_drive_path(raw)
        or Path(raw).is_absolute()
    ):
        raise OutsideRootError(
            f"absolute paths are refused: {raw!r}",
            root_id=root_id,
            relative_path=raw,
        )

    normalized_slashes = raw.replace("\\", "/")
    raw_segments = normalized_slashes.split("/")
    components: list[str] = []
    for segment in raw_segments:
        if segment == "..":
            raise ParentTraversalError(
                f"parent traversal is refused: {raw!r}",
                root_id=root_id,
                relative_path=raw,
            )
        if segment in ("", "."):
            continue
        components.append(segment)

    if not components:
        if allow_root_dir:
            return ((), ".")
        raise OutsideRootError(
            f"file path must name a file within root {root_id!r}",
            root_id=root_id,
            relative_path=raw,
        )

    if not allow_root_dir and normalized_slashes.endswith("/"):
        raise ScopedReadError(
            f"file path must not end with a directory separator: {raw!r}",
            code="not_a_file",
            root_id=root_id,
            relative_path=raw,
        )

    return (tuple(components), "/".join(components))


def _check_nofollow_oserror(
    exc: OSError,
    *,
    root_id: str,
    relative_path: str,
    expect_dir: bool = False,
) -> ScopedReadError:
    if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
        return SymlinkRefusedError(
            f"symbolic links are refused: {relative_path!r}",
            root_id=root_id,
            relative_path=relative_path,
        )
    if exc.errno == errno.ENOENT:
        return ScopedReadError(
            f"path does not exist within root {root_id!r}: {relative_path!r}",
            code="not_found",
            root_id=root_id,
            relative_path=relative_path,
        )
    if exc.errno == errno.ENOTDIR:
        return ScopedReadError(
            f"path component is not a directory: {relative_path!r}",
            code="not_a_directory",
            root_id=root_id,
            relative_path=relative_path,
        )
    if exc.errno == errno.EISDIR:
        return ScopedReadError(
            f"target is a directory, not a regular file: {relative_path!r}",
            code="not_a_file",
            root_id=root_id,
            relative_path=relative_path,
        )
    if exc.errno in (errno.EACCES, errno.EPERM):
        return ScopedReadError(
            f"permission denied reading {relative_path!r}",
            code="permission_denied",
            root_id=root_id,
            relative_path=relative_path,
        )
    code = "not_a_directory" if expect_dir else "io_error"
    return ScopedReadError(
        f"unable to access {relative_path!r}: {exc.strerror or exc}",
        code=code,
        root_id=root_id,
        relative_path=relative_path,
    )


def _open_directory_chain(
    root: _RegisteredRoot,
    components: tuple[str, ...],
    *,
    relative_path: str,
) -> int:
    """Open root and walk ``components`` as directories using O_NOFOLLOW + lstat."""
    folder = root.canonical_path.joinpath(*components)
    if (why := _off_limits(root, relative_path).why(folder)) is not None:
        raise SensitiveFileError(f"{relative_path!r} is {why}; agents do not read it",
                                 root_id=root.root_id, relative_path=relative_path)
    try:
        orig_stat = os.lstat(root.original_path)
    except OSError as exc:
        raise OutsideRootError(
            f"approved root {root.root_id!r} is no longer accessible",
            root_id=root.root_id,
            relative_path=relative_path,
        ) from exc
    if stat.S_ISLNK(orig_stat.st_mode):
        raise SymlinkRefusedError(
            f"approved root {root.root_id!r} became a symbolic link",
            root_id=root.root_id,
            relative_path=relative_path,
        )

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        cur_fd = os.open(os.fspath(root.canonical_path), dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
            raise SymlinkRefusedError(
                f"approved root {root.root_id!r} is a symbolic link",
                root_id=root.root_id,
                relative_path=relative_path,
            ) from exc
        raise OutsideRootError(
            f"approved root {root.root_id!r} cannot be opened as a directory",
            root_id=root.root_id,
            relative_path=relative_path,
        ) from exc

    try:
        root_fst = os.fstat(cur_fd)
        if not stat.S_ISDIR(root_fst.st_mode):
            raise OutsideRootError(
                f"approved root {root.root_id!r} is not a directory",
                root_id=root.root_id,
                relative_path=relative_path,
            )
        if (root_fst.st_dev, root_fst.st_ino) != (root.st_dev, root.st_ino):
            raise OutsideRootError(
                f"approved root {root.root_id!r} changed identity on disk",
                root_id=root.root_id,
                relative_path=relative_path,
            )

        for part in components:
            try:
                part_stat = os.lstat(part, dir_fd=cur_fd)
            except OSError as exc:
                raise _check_nofollow_oserror(
                    exc,
                    root_id=root.root_id,
                    relative_path=relative_path,
                    expect_dir=True,
                ) from exc
            if stat.S_ISLNK(part_stat.st_mode):
                raise SymlinkRefusedError(
                    f"symbolic link component refused: {part!r}",
                    root_id=root.root_id,
                    relative_path=relative_path,
                )
            if not stat.S_ISDIR(part_stat.st_mode):
                raise ScopedReadError(
                    f"path component is not a directory: {part!r}",
                    code="not_a_directory",
                    root_id=root.root_id,
                    relative_path=relative_path,
                )
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise _check_nofollow_oserror(
                    exc,
                    root_id=root.root_id,
                    relative_path=relative_path,
                    expect_dir=True,
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
    except BaseException:
        os.close(cur_fd)
        raise

    return cur_fd


def _off_limits(root: _RegisteredRoot, relative_path: str) -> OffLimits:
    try:
        return OffLimits.here(root.canonical_path)
    except OffLimitsUnreadable as error:
        raise SensitiveFileError(str(error), root_id=root.root_id, relative_path=relative_path) from error


def _sensitive(root: _RegisteredRoot, relative_path: str, homes: CredentialHomes, closed: OffLimits) -> str | None:
    """What makes RELATIVE_PATH closed to agents, or None. The root is part of the name: it may be ``~/.ssh``."""
    if any(map(is_store, (*root.canonical_path.parts, *relative_path.split("/")))):
        return "a notebook's private store"
    if (why := closed.why(root.canonical_path / relative_path)) is not None:
        return why
    kind = project_credential(root.canonical_path, relative_path, homes)
    return None if kind is None else f"a credential file ({kind.value})"


def _open_regular_file_nofollow(
    root: _RegisteredRoot,
    components: tuple[str, ...],
    *,
    relative_path: str,
) -> tuple[int, os.stat_result]:
    if (reason := _sensitive(root, relative_path, process_homes(), _off_limits(root, relative_path))) is not None:
        raise SensitiveFileError(f"{relative_path!r} is {reason}; agents do not read it", root_id=root.root_id,
                                 relative_path=relative_path)
    parent_components = components[:-1]
    leaf = components[-1]

    parent_fd = _open_directory_chain(root, parent_components, relative_path=relative_path)
    try:
        try:
            leaf_stat = os.lstat(leaf, dir_fd=parent_fd)
        except OSError as exc:
            raise _check_nofollow_oserror(
                exc,
                root_id=root.root_id,
                relative_path=relative_path,
            ) from exc
        if stat.S_ISLNK(leaf_stat.st_mode):
            raise SymlinkRefusedError(
                f"symbolic link target refused: {relative_path!r}",
                root_id=root.root_id,
                relative_path=relative_path,
            )
        if not stat.S_ISREG(leaf_stat.st_mode):
            raise ScopedReadError(
                f"target is not a regular file: {relative_path!r}",
                code="not_a_file",
                root_id=root.root_id,
                relative_path=relative_path,
            )

        file_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            file_fd = os.open(leaf, file_flags, dir_fd=parent_fd)
        except OSError as exc:
            raise _check_nofollow_oserror(
                exc,
                root_id=root.root_id,
                relative_path=relative_path,
            ) from exc
    finally:
        os.close(parent_fd)

    try:
        fst = os.fstat(file_fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ScopedReadError(
                f"target is not a regular file: {relative_path!r}",
                code="not_a_file",
                root_id=root.root_id,
                relative_path=relative_path,
            )
        candidate = (root.canonical_path / relative_path).resolve(strict=True)
        if not candidate.is_relative_to(root.canonical_path):
            raise OutsideRootError(
                f"resolved target escapes approved root {root.root_id!r}",
                root_id=root.root_id,
                relative_path=relative_path,
            )
    except BaseException:
        os.close(file_fd)
        raise

    return file_fd, fst


def _read_bounded_bytes(
    file_fd: int,
    fst: os.stat_result,
    *,
    limit_bytes: int,
    root_id: str,
    relative_path: str,
) -> bytes:
    if fst.st_size > limit_bytes:
        raise SizeLimitExceededError(
            f"file size {fst.st_size} exceeds limit {limit_bytes} bytes",
            limit_bytes=limit_bytes,
            actual_bytes=int(fst.st_size),
            root_id=root_id,
            relative_path=relative_path,
        )

    chunks: list[bytes] = []
    total = 0
    remaining_budget = limit_bytes + 1
    while remaining_budget > 0:
        read_size = min(remaining_budget, _DEFAULT_READ_CHUNK_BYTES)
        block = os.read(file_fd, read_size)
        if not block:
            break
        chunks.append(block)
        total += len(block)
        remaining_budget -= len(block)
        if total > limit_bytes:
            raise SizeLimitExceededError(
                f"file size exceeds limit {limit_bytes} bytes",
                limit_bytes=limit_bytes,
                actual_bytes=total,
                root_id=root_id,
                relative_path=relative_path,
            )
    return b"".join(chunks)


def _stream_count_and_digest(
    file_fd: int,
    fst: os.stat_result,
    *,
    limit_bytes: int,
    root_id: str,
    relative_path: str,
) -> tuple[int, str]:
    if fst.st_size > limit_bytes:
        raise SizeLimitExceededError(
            f"file size {fst.st_size} exceeds limit {limit_bytes} bytes",
            limit_bytes=limit_bytes,
            actual_bytes=int(fst.st_size),
            root_id=root_id,
            relative_path=relative_path,
        )

    hasher = hashlib.sha256()
    total = 0
    remaining_budget = limit_bytes + 1
    while remaining_budget > 0:
        read_size = min(remaining_budget, _DEFAULT_READ_CHUNK_BYTES)
        block = os.read(file_fd, read_size)
        if not block:
            break
        total += len(block)
        remaining_budget -= len(block)
        if total > limit_bytes:
            raise SizeLimitExceededError(
                f"file size exceeds limit {limit_bytes} bytes",
                limit_bytes=limit_bytes,
                actual_bytes=total,
                root_id=root_id,
                relative_path=relative_path,
            )
        hasher.update(block)
    return total, hasher.hexdigest()


# ---------------------------------------------------------------- PNG parser


def _paeth_predictor(left: int, up: int, up_left: int) -> int:
    pred = left + up - up_left
    dist_left = abs(pred - left)
    dist_up = abs(pred - up)
    dist_up_left = abs(pred - up_left)
    if dist_left <= dist_up and dist_left <= dist_up_left:
        return left
    if dist_up <= dist_up_left:
        return up
    return up_left


def _sanitize_png_text_entry(raw_key: str, raw_value: str) -> tuple[str, str]:
    key_cap = _MAX_PNG_TEXT_VALUE_CHARS
    key = raw_key.strip()
    if len(key) > key_cap:
        key = key[:key_cap]

    lowered_key = key.lower().replace("-", "_")
    if any(token in lowered_key for token in _SENSITIVE_METADATA_TOKENS):
        return (key, "[REDACTED:sensitive_metadata_key]")

    redacted_value, _ = redact(raw_value)
    if len(redacted_value) > key_cap:
        redacted_value = redacted_value[:key_cap] + "..."
    return (key, redacted_value)


def _unfilter_scanlines(
    raw: bytes,
    *,
    width: int,
    height: int,
    bpp: int,
    root_id: str,
    relative_path: str,
) -> list[bytearray]:
    stride = width * bpp
    expected_len = height * (1 + stride)
    if len(raw) != expected_len:
        raise InvalidImageError(
            f"decoded PNG scanline length {len(raw)} does not match expected {expected_len}",
            root_id=root_id,
            relative_path=relative_path,
        )

    rows: list[bytearray] = []
    prev = bytearray(stride)
    pos = 0
    for _ in range(height):
        filter_type = raw[pos]
        pos += 1
        row_end = pos + stride
        filtered = raw[pos:row_end]
        pos = row_end

        recon = bytearray(stride)
        if filter_type == 0:
            recon[:] = filtered
        elif filter_type == 1:
            for idx in range(stride):
                left = recon[idx - bpp] if idx >= bpp else 0
                recon[idx] = (filtered[idx] + left) & 0xFF
        elif filter_type == 2:
            for idx in range(stride):
                recon[idx] = (filtered[idx] + prev[idx]) & 0xFF
        elif filter_type == 3:
            for idx in range(stride):
                left = recon[idx - bpp] if idx >= bpp else 0
                up = prev[idx]
                recon[idx] = (filtered[idx] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:
            for idx in range(stride):
                left = recon[idx - bpp] if idx >= bpp else 0
                up = prev[idx]
                up_left = prev[idx - bpp] if idx >= bpp else 0
                recon[idx] = (filtered[idx] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise InvalidImageError(
                f"unsupported PNG scanline filter type: {filter_type}",
                root_id=root_id,
                relative_path=relative_path,
            )
        rows.append(recon)
        prev = recon
    return rows


def _summarize_decoded_pixels(
    rows: list[bytearray],
    *,
    width: int,
    height: int,
    color_type: int,
    palette: bytes | None,
    root_id: str,
    relative_path: str,
) -> PngVisualSummary:
    pixel_count = width * height
    palette_entry_size = 3
    palette_entries = (
        len(palette) // palette_entry_size if palette is not None else 0
    )

    sum_r = 0
    sum_g = 0
    sum_b = 0
    visible_pixels = 0
    distinct_colors: set[tuple[int, int, int]] = set()

    for row in rows:
        if color_type == 0:
            for idx in range(width):
                val = row[idx]
                sum_r += val
                sum_g += val
                sum_b += val
                visible_pixels += 1
                if len(distinct_colors) < _MAX_DISTINCT_COLORS_TRACKED:
                    distinct_colors.add((val, val, val))
        elif color_type == 2:
            stride_step = 3
            for idx in range(0, width * stride_step, stride_step):
                r_val = row[idx]
                g_val = row[idx + 1]
                b_val = row[idx + 2]
                sum_r += r_val
                sum_g += g_val
                sum_b += b_val
                visible_pixels += 1
                if len(distinct_colors) < _MAX_DISTINCT_COLORS_TRACKED:
                    distinct_colors.add((r_val, g_val, b_val))
        elif color_type == 3:
            if palette is None or palette_entries == 0:
                raise InvalidImageError(
                    "indexed PNG is missing a valid PLTE palette chunk",
                    root_id=root_id,
                    relative_path=relative_path,
                )
            for idx in range(width):
                pal_idx = row[idx]
                if pal_idx >= palette_entries:
                    raise InvalidImageError(
                        f"indexed PNG pixel references out-of-range palette entry {pal_idx}",
                        root_id=root_id,
                        relative_path=relative_path,
                    )
                base = pal_idx * palette_entry_size
                r_val = palette[base]
                g_val = palette[base + 1]
                b_val = palette[base + 2]
                sum_r += r_val
                sum_g += g_val
                sum_b += b_val
                visible_pixels += 1
                if len(distinct_colors) < _MAX_DISTINCT_COLORS_TRACKED:
                    distinct_colors.add((r_val, g_val, b_val))
        elif color_type == 4:
            stride_step = 2
            for idx in range(0, width * stride_step, stride_step):
                val = row[idx]
                alpha = row[idx + 1]
                if alpha == 0:
                    continue
                sum_r += val
                sum_g += val
                sum_b += val
                visible_pixels += 1
                if len(distinct_colors) < _MAX_DISTINCT_COLORS_TRACKED:
                    distinct_colors.add((val, val, val))
        elif color_type == 6:
            stride_step = 4
            for idx in range(0, width * stride_step, stride_step):
                r_val = row[idx]
                g_val = row[idx + 1]
                b_val = row[idx + 2]
                alpha = row[idx + 3]
                if alpha == 0:
                    continue
                sum_r += r_val
                sum_g += g_val
                sum_b += b_val
                visible_pixels += 1
                if len(distinct_colors) < _MAX_DISTINCT_COLORS_TRACKED:
                    distinct_colors.add((r_val, g_val, b_val))

    if visible_pixels == 0:
        return PngVisualSummary(
            decodable=True,
            pixel_count=pixel_count,
            non_empty=False,
            mean_rgb=None,
            mean_luminance=None,
            brightness_bucket="transparent",
            dominant_channel="transparent",
            distinct_colors_sampled=0,
        )

    mean_r = round(sum_r / visible_pixels, 2)
    mean_g = round(sum_g / visible_pixels, 2)
    mean_b = round(sum_b / visible_pixels, 2)
    mean_luma = round(0.2126 * mean_r + 0.7152 * mean_g + 0.0722 * mean_b, 2)

    dark_ceiling = 85.0
    mid_ceiling = 170.0
    if mean_luma < dark_ceiling:
        brightness_bucket = "dark"
    elif mean_luma < mid_ceiling:
        brightness_bucket = "mid"
    else:
        brightness_bucket = "bright"

    neutral_tolerance = 8.0
    highest = max(mean_r, mean_g, mean_b)
    lowest = min(mean_r, mean_g, mean_b)
    if highest - lowest <= neutral_tolerance:
        dominant_channel = "neutral"
    elif mean_r > mean_g and mean_r > mean_b:
        dominant_channel = "red"
    elif mean_g > mean_r and mean_g > mean_b:
        dominant_channel = "green"
    elif mean_b > mean_r and mean_b > mean_g:
        dominant_channel = "blue"
    else:
        dominant_channel = "mixed"

    return PngVisualSummary(
        decodable=True,
        pixel_count=pixel_count,
        non_empty=True,
        mean_rgb=(mean_r, mean_g, mean_b),
        mean_luminance=mean_luma,
        brightness_bucket=brightness_bucket,
        dominant_channel=dominant_channel,
        distinct_colors_sampled=len(distinct_colors),
    )


def _parse_png_descriptor(
    data: bytes,
    *,
    root_id: str,
    relative_path: str,
    source_sha256: str,
    receipt: ScopedReadReceipt | None,
) -> LocalPngDescriptor:
    sig_len = len(_PNG_SIGNATURE)
    if len(data) < sig_len or not data.startswith(_PNG_SIGNATURE):
        raise InvalidImageError(
            "file does not start with a valid PNG signature",
            root_id=root_id,
            relative_path=relative_path,
        )

    offset = sig_len
    chunk_header_len = 8
    chunk_crc_len = 4
    ihdr_expected_len = 13
    chunks: list[PngChunkSummary] = []
    idat_parts: list[bytes] = []
    text_entries: list[tuple[str, str]] = []
    ihdr_data: bytes | None = None
    palette_data: bytes | None = None
    saw_iend = False

    while offset < len(data):
        if len(chunks) >= _MAX_PNG_CHUNKS:
            raise InvalidImageError(
                "PNG chunk count exceeds bounded descriptor ceiling",
                root_id=root_id,
                relative_path=relative_path,
            )
        if offset + chunk_header_len + chunk_crc_len > len(data):
            raise InvalidImageError(
                "truncated PNG chunk header",
                root_id=root_id,
                relative_path=relative_path,
            )
        (chunk_len,) = struct.unpack_from(">I", data, offset)
        type_start = offset + chunk_crc_len
        type_end = type_start + chunk_crc_len
        chunk_type_bytes = data[type_start:type_end]
        if not all(
            (65 <= byte <= 90) or (97 <= byte <= 122) for byte in chunk_type_bytes
        ):
            raise InvalidImageError(
                "invalid non-ASCII PNG chunk type",
                root_id=root_id,
                relative_path=relative_path,
            )
        chunk_type = chunk_type_bytes.decode("ascii")

        payload_start = offset + chunk_header_len
        payload_end = payload_start + chunk_len
        crc_end = payload_end + chunk_crc_len
        if crc_end > len(data):
            raise InvalidImageError(
                f"truncated PNG chunk payload in {chunk_type}",
                root_id=root_id,
                relative_path=relative_path,
            )

        chunk_payload = data[payload_start:payload_end]
        (declared_crc,) = struct.unpack_from(">I", data, payload_end)
        computed_crc = zlib.crc32(chunk_type_bytes)
        computed_crc = zlib.crc32(chunk_payload, computed_crc) & 0xFFFFFFFF
        if computed_crc != declared_crc:
            raise InvalidImageError(
                f"corrupted PNG chunk CRC in {chunk_type}",
                root_id=root_id,
                relative_path=relative_path,
            )

        if not chunks:
            if chunk_type != "IHDR" or chunk_len != ihdr_expected_len:
                raise InvalidImageError(
                    "PNG must begin with a valid 13-byte IHDR chunk",
                    root_id=root_id,
                    relative_path=relative_path,
                )
            ihdr_data = chunk_payload
        elif chunk_type == "IDAT":
            idat_parts.append(chunk_payload)
        elif chunk_type == "PLTE":
            palette_step = 3
            if chunk_len == 0 or chunk_len % palette_step != 0:
                raise InvalidImageError(
                    "invalid PNG PLTE chunk length",
                    root_id=root_id,
                    relative_path=relative_path,
                )
            palette_data = chunk_payload
        elif chunk_type == "tEXt":
            if len(text_entries) < _MAX_PNG_TEXT_ENTRIES and b"\x00" in chunk_payload:
                raw_k, raw_v = chunk_payload.split(b"\x00", 1)
                text_entries.append(
                    _sanitize_png_text_entry(
                        raw_k.decode("latin-1", errors="replace"),
                        raw_v.decode("latin-1", errors="replace"),
                    )
                )

        chunks.append(PngChunkSummary(chunk_type=chunk_type, byte_size=chunk_len))
        offset = crc_end

        if chunk_type == "IEND":
            if chunk_len != 0:
                raise InvalidImageError(
                    "PNG IEND chunk must have zero length",
                    root_id=root_id,
                    relative_path=relative_path,
                )
            saw_iend = True
            break

    if ihdr_data is None or not saw_iend:
        raise InvalidImageError(
            "PNG stream is incomplete (missing IHDR or IEND)",
            root_id=root_id,
            relative_path=relative_path,
        )
    if not idat_parts:
        raise InvalidImageError(
            "PNG stream is missing IDAT image data",
            root_id=root_id,
            relative_path=relative_path,
        )

    width, height, bit_depth, color_type, compression, filter_method, interlace = (
        struct.unpack(">IIBBBBB", ihdr_data)
    )
    if width <= 0 or height <= 0:
        raise InvalidImageError(
            "PNG dimensions must be positive",
            root_id=root_id,
            relative_path=relative_path,
        )
    if compression != 0 or filter_method != 0 or interlace not in (0, 1):
        raise InvalidImageError(
            "unsupported PNG header compression, filter, or interlace method",
            root_id=root_id,
            relative_path=relative_path,
        )
    color_spec = _PNG_COLOR_TYPES.get(color_type)
    if color_spec is None or bit_depth not in color_spec[1]:
        raise InvalidImageError(
            f"unsupported PNG color_type={color_type} bit_depth={bit_depth}",
            root_id=root_id,
            relative_path=relative_path,
        )
    color_type_name, _, channels = color_spec

    pixel_count = width * height
    eight_bit = 8
    can_decode_pixels = interlace == 0 and bit_depth == eight_bit
    expected_raw_len = height * (1 + width * channels)
    visual_summary: PngVisualSummary

    if can_decode_pixels and expected_raw_len <= _MAX_PNG_DECOMPRESSED_BYTES:
        decompressor = zlib.decompressobj()
        try:
            compressed = b"".join(idat_parts)
            limit = expected_raw_len + 1
            decompressed_chunks: list[bytes] = []
            total_decompressed = 0
            pending = compressed
            while pending:
                remaining = limit - total_decompressed
                if remaining <= 0:
                    break
                piece = decompressor.decompress(pending, remaining)
                if piece:
                    decompressed_chunks.append(piece)
                    total_decompressed += len(piece)
                if decompressor.eof:
                    break
                tail = decompressor.unconsumed_tail
                if not tail or (not piece and tail == pending):
                    break
                pending = tail
        except zlib.error as exc:
            raise InvalidImageError(
                f"corrupted PNG zlib stream: {exc}",
                root_id=root_id,
                relative_path=relative_path,
            ) from exc
        if total_decompressed > expected_raw_len or decompressor.unconsumed_tail:
            raise InvalidImageError(
                "decoded PNG pixel buffer length does not match IHDR dimensions",
                root_id=root_id,
                relative_path=relative_path,
            )
        if not decompressor.eof:
            raise InvalidImageError(
                "incomplete or truncated PNG zlib stream",
                root_id=root_id,
                relative_path=relative_path,
            )
        raw_pixels = b"".join(decompressed_chunks)
        if len(raw_pixels) != expected_raw_len:
            raise InvalidImageError(
                "decoded PNG pixel buffer length does not match IHDR dimensions",
                root_id=root_id,
                relative_path=relative_path,
            )
        rows = _unfilter_scanlines(
            raw_pixels,
            width=width,
            height=height,
            bpp=channels,
            root_id=root_id,
            relative_path=relative_path,
        )
        visual_summary = _summarize_decoded_pixels(
            rows,
            width=width,
            height=height,
            color_type=color_type,
            palette=palette_data,
            root_id=root_id,
            relative_path=relative_path,
        )
    else:
        visual_summary = PngVisualSummary(
            decodable=False,
            pixel_count=pixel_count,
            non_empty=pixel_count > 0,
            mean_rgb=None,
            mean_luminance=None,
            brightness_bucket="unavailable",
            dominant_channel="unavailable",
            distinct_colors_sampled=0,
        )

    chunks_tuple = tuple(chunks)
    text_tuple = tuple(text_entries)
    canonical_descriptor_body = {
        "root_id": root_id,
        "relative_path": relative_path,
        "byte_size": len(data),
        "width": width,
        "height": height,
        "bit_depth": bit_depth,
        "color_type": color_type,
        "color_type_name": color_type_name,
        "interlace_method": interlace,
        "chunks": [chunk.to_dict() for chunk in chunks_tuple],
        "text_metadata": [{"key": k, "value": v} for k, v in text_tuple],
        "visual_summary": visual_summary.to_dict(),
        "source_sha256": source_sha256,
        "derived_local_descriptor": True,
        "literal_model_vision": False,
    }
    descriptor_sha256 = _sha256_hex(
        json.dumps(
            canonical_descriptor_body, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )

    return LocalPngDescriptor(
        root_id=root_id,
        relative_path=relative_path,
        byte_size=len(data),
        width=width,
        height=height,
        bit_depth=bit_depth,
        color_type=color_type,
        color_type_name=color_type_name,
        interlace_method=interlace,
        chunks=chunks_tuple,
        text_metadata=text_tuple,
        visual_summary=visual_summary,
        source_sha256=source_sha256,
        descriptor_sha256=descriptor_sha256,
        derived_local_descriptor=True,
        literal_model_vision=False,
        receipt=receipt,
    )


# ---------------------------------------------------------------- reader


class ScopedRootReader:
    """Policy-bound, read-only reader over explicitly approved filesystem roots."""

    def __init__(
        self,
        *,
        approved_roots: Sequence[ReadOnlyRoot],
        allowed_tools: Collection[str] | None = None,
        binding_generation: int = 1,
        max_read_bytes: int | None = None,
        max_list_entries: int | None = None,
        active_check: Callable[[], bool] | None = None,
        generation_check: Callable[[], int] | None = None,
        receipt_log_path: Path | str | None = None,
    ) -> None:
        if binding_generation < 1:
            raise ValueError("binding_generation must be >= 1")

        resolved_max_read = (
            DEFAULT_MAX_READ_BYTES if max_read_bytes is None else int(max_read_bytes)
        )
        if resolved_max_read <= 0:
            raise ValueError("max_read_bytes must be positive")

        resolved_max_entries = (
            DEFAULT_MAX_LIST_ENTRIES
            if max_list_entries is None
            else int(max_list_entries)
        )
        if resolved_max_entries <= 0:
            raise ValueError("max_list_entries must be positive")

        self._binding_generation = int(binding_generation)
        self._max_read_bytes = resolved_max_read
        self._max_list_entries = resolved_max_entries
        self._active_check = active_check
        self._generation_check = generation_check
        self._revoked = False
        self._receipts: list[ScopedReadReceipt] = []
        self._receipt_log_path = (
            Path(receipt_log_path) if receipt_log_path is not None else None
        )

        if allowed_tools is None:
            self._allowed_tools: frozenset[str] = SUPPORTED_TOOLS
        else:
            self._allowed_tools = frozenset(allowed_tools) & SUPPORTED_TOOLS

        roots_by_id: dict[str, _RegisteredRoot] = {}
        for root in approved_roots:
            if not isinstance(root, ReadOnlyRoot):
                raise TypeError("approved_roots items must be ReadOnlyRoot instances")
            if root.root_id in roots_by_id:
                raise ValueError(f"duplicate approved root_id: {root.root_id!r}")
            roots_by_id[root.root_id] = self._register_root(root)
        self._roots = roots_by_id

    @staticmethod
    def _register_root(root: ReadOnlyRoot) -> _RegisteredRoot:
        try:
            orig_stat = os.lstat(root.root_path)
        except OSError as exc:
            raise OutsideRootError(
                f"approved root {root.root_id!r} does not exist",
                root_id=root.root_id,
            ) from exc
        if stat.S_ISLNK(orig_stat.st_mode):
            raise SymlinkRefusedError(
                f"approved root {root.root_id!r} must not be a symbolic link",
                root_id=root.root_id,
            )
        if not stat.S_ISDIR(orig_stat.st_mode):
            raise OutsideRootError(
                f"approved root {root.root_id!r} must be a directory",
                root_id=root.root_id,
            )
        canonical = root.root_path.resolve(strict=True)
        canon_stat = os.stat(canonical)
        return _RegisteredRoot(
            root_id=root.root_id,
            original_path=root.root_path,
            canonical_path=canonical,
            st_dev=canon_stat.st_dev,
            st_ino=canon_stat.st_ino,
        )

    @property
    def binding_generation(self) -> int:
        return self._binding_generation

    @property
    def max_read_bytes(self) -> int:
        return self._max_read_bytes

    @property
    def max_list_entries(self) -> int:
        return self._max_list_entries

    @property
    def approved_root_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._roots))

    @property
    def receipts(self) -> tuple[ScopedReadReceipt, ...]:
        return tuple(self._receipts)

    def revoke(self) -> None:
        """Immediately revoke all scoped root access for this reader instance."""
        self._revoked = True

    def _is_active(self) -> bool:
        if self._revoked:
            return False
        if self._active_check is not None and not self._active_check():
            return False
        return (
            self._generation_check is None
            or self._generation_check() == self._binding_generation
        )

    def offered_tools(self) -> tuple[str, ...]:
        """Return the active intersection of supported, allowed, and root-backed tools."""
        if not self._is_active() or not self._roots:
            return ()
        return tuple(sorted(self._allowed_tools & SUPPORTED_TOOLS))

    def _enforce_policy(self, tool_name: str, root_id: str) -> _RegisteredRoot:
        if not self._is_active():
            raise RootAccessRevokedError(
                "scoped root access has been revoked for this binding",
                root_id=root_id,
            )
        if tool_name not in self._allowed_tools or tool_name not in SUPPORTED_TOOLS:
            raise UndeclaredToolError(
                f"tool {tool_name!r} is not declared in allowed_tools",
                root_id=root_id,
            )
        registered = self._roots.get(root_id)
        if registered is None:
            raise OutsideRootError(
                f"root_id {root_id!r} is not an approved read-only root",
                root_id=root_id,
            )
        return registered

    def _effective_max_read_bytes(self, override: int | None) -> int:
        if override is None:
            return self._max_read_bytes
        if override <= 0:
            raise ValueError("max_bytes must be positive")
        return min(int(override), self._max_read_bytes)

    def _effective_max_list_entries(self, override: int | None) -> int:
        if override is None:
            return self._max_list_entries
        if override <= 0:
            raise ValueError("max_entries must be positive")
        return min(int(override), self._max_list_entries)

    def _record_receipt(
        self,
        *,
        root_id: str,
        relative_path: str,
        bytes_read: int,
        revision: str,
        content_sha256: str,
        tool_name: str,
    ) -> ScopedReadReceipt:
        receipt = ScopedReadReceipt(
            root_id=root_id,
            relative_path=relative_path,
            bytes_read=bytes_read,
            revision=revision,
            content_sha256=content_sha256,
            generation=self._binding_generation,
            tool_name=tool_name,
            observed_at=_utc_now_iso(),
        )
        self._receipts.append(receipt)
        if self._receipt_log_path is not None:
            self._append_receipt_jsonl(receipt)
        return receipt

    def _append_receipt_jsonl(self, receipt: ScopedReadReceipt) -> None:
        assert self._receipt_log_path is not None
        self._receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
        )
        payload = receipt.to_dict()
        redacted_path, _ = redact(str(payload["relative_path"]))
        payload["relative_path"] = redacted_path
        fd = os.open(os.fspath(self._receipt_log_path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            line = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
            os.write(fd, line)
        finally:
            os.close(fd)

    @staticmethod
    def _verify_expected_digest(
        *,
        expected_sha256: str | None,
        actual_sha256: str,
        root_id: str,
        relative_path: str,
    ) -> None:
        if expected_sha256 is None:
            return
        normalized = expected_sha256.strip().lower()
        if actual_sha256 != normalized:
            raise RevisionChangedError(
                f"file digest changed for {relative_path!r}",
                expected_sha256=normalized,
                actual_sha256=actual_sha256,
                root_id=root_id,
                relative_path=relative_path,
            )

    def execute_tool(self, tool_name: str, /, **kwargs: Any) -> Any:
        """Dispatch a named scoped read-only tool after policy intersection checks."""
        if not self._is_active():
            raise RootAccessRevokedError(
                "scoped root access has been revoked for this binding"
            )
        if tool_name not in self._allowed_tools or tool_name not in SUPPORTED_TOOLS:
            raise UndeclaredToolError(
                f"tool {tool_name!r} is not declared in allowed_tools"
            )
        if tool_name == "read_file":
            return self.read_file(**kwargs)
        if tool_name == "count_bytes":
            return self.count_bytes(**kwargs)
        if tool_name == "list_dir":
            return self.list_dir(**kwargs)
        if tool_name == "search_text":
            return self.search_text(**kwargs)
        if tool_name == "describe_local_png":
            return self.describe_local_png(**kwargs)
        raise UndeclaredToolError(f"unsupported tool {tool_name!r}")

    def read_file(
        self,
        root_id: str,
        relative_path: str | Path,
        *,
        max_bytes: int | None = None,
        expected_sha256: str | None = None,
        encoding: str | None = None,
    ) -> tuple[bytes | str, ScopedReadReceipt]:
        """Read a bounded regular file under ``root_id`` and emit an audit receipt."""
        root = self._enforce_policy("read_file", root_id)
        limit_bytes = self._effective_max_read_bytes(max_bytes)
        components, rel_posix = _parse_relative_components(
            relative_path, root_id=root_id, allow_root_dir=False
        )

        file_fd, fst = _open_regular_file_nofollow(
            root, components, relative_path=rel_posix
        )
        try:
            data = _read_bounded_bytes(
                file_fd,
                fst,
                limit_bytes=limit_bytes,
                root_id=root_id,
                relative_path=rel_posix,
            )
        finally:
            os.close(file_fd)

        digest = _sha256_hex(data)
        self._verify_expected_digest(
            expected_sha256=expected_sha256,
            actual_sha256=digest,
            root_id=root_id,
            relative_path=rel_posix,
        )

        content: bytes | str = data if encoding is None else data.decode(encoding)
        revision = f"{len(data)}:{fst.st_mtime_ns}:{digest}"
        receipt = self._record_receipt(
            root_id=root_id,
            relative_path=rel_posix,
            bytes_read=len(data),
            revision=revision,
            content_sha256=digest,
            tool_name="read_file",
        )
        return content, receipt

    def count_bytes(
        self,
        root_id: str,
        relative_path: str | Path,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[int, ScopedReadReceipt]:
        """Count bytes and verify SHA-256 of a regular file without returning its contents."""
        root = self._enforce_policy("count_bytes", root_id)
        components, rel_posix = _parse_relative_components(
            relative_path, root_id=root_id, allow_root_dir=False
        )

        file_fd, fst = _open_regular_file_nofollow(
            root, components, relative_path=rel_posix
        )
        try:
            byte_count, digest = _stream_count_and_digest(
                file_fd,
                fst,
                limit_bytes=self._max_read_bytes,
                root_id=root_id,
                relative_path=rel_posix,
            )
        finally:
            os.close(file_fd)

        self._verify_expected_digest(
            expected_sha256=expected_sha256,
            actual_sha256=digest,
            root_id=root_id,
            relative_path=rel_posix,
        )

        revision = f"{byte_count}:{fst.st_mtime_ns}:{digest}"
        receipt = self._record_receipt(
            root_id=root_id,
            relative_path=rel_posix,
            bytes_read=byte_count,
            revision=revision,
            content_sha256=digest,
            tool_name="count_bytes",
        )
        return byte_count, receipt

    def list_dir(
        self,
        root_id: str,
        relative_path: str | Path = ".",
        *,
        max_entries: int | None = None,
    ) -> ScopedDirListing:
        """Return a bounded, sorted directory listing without ever following symlinks."""
        root = self._enforce_policy("list_dir", root_id)
        entry_limit = self._effective_max_list_entries(max_entries)
        components, rel_posix = _parse_relative_components(
            relative_path, root_id=root_id, allow_root_dir=True
        )

        dir_fd = _open_directory_chain(root, components, relative_path=rel_posix)
        try:
            all_names = sorted(os.listdir(dir_fd))
            total_entries = len(all_names)
            truncated = total_entries > entry_limit
            selected_names = all_names[:entry_limit]

            entries: list[ScopedDirEntry] = []
            for name in selected_names:
                try:
                    entry_stat = os.lstat(name, dir_fd=dir_fd)
                except OSError:
                    continue
                child_rel = name if rel_posix == "." else f"{rel_posix}/{name}"
                if stat.S_ISLNK(entry_stat.st_mode):
                    entry_type = "symlink"
                    size_bytes: int | None = None
                elif stat.S_ISREG(entry_stat.st_mode):
                    entry_type = "file"
                    size_bytes = int(entry_stat.st_size)
                elif stat.S_ISDIR(entry_stat.st_mode):
                    entry_type = "dir"
                    size_bytes = None
                else:
                    entry_type = "other"
                    size_bytes = None
                entries.append(
                    ScopedDirEntry(
                        name=name,
                        relative_path=child_rel,
                        entry_type=entry_type,
                        size_bytes=size_bytes,
                    )
                )
        finally:
            os.close(dir_fd)

        entries_tuple = tuple(entries)
        canonical_payload = json.dumps(
            {
                "entries": [entry.to_dict() for entry in entries_tuple],
                "truncated": truncated,
                "total_entries": total_entries,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest = _sha256_hex(canonical_payload)
        receipt = self._record_receipt(
            root_id=root_id,
            relative_path=rel_posix,
            bytes_read=len(canonical_payload),
            revision=f"dir:{len(entries_tuple)}:{digest}",
            content_sha256=digest,
            tool_name="list_dir",
        )
        return ScopedDirListing(
            root_id=root_id,
            relative_path=rel_posix,
            entries=entries_tuple,
            truncated=truncated,
            total_entries=total_entries,
            receipt=receipt,
        )

    def search_text(
        self,
        root_id: str,
        query: str,
        relative_path: str | Path = ".",
        *,
        case_sensitive: bool = False,
        max_matches: int | None = None,
        max_files: int | None = None,
        max_bytes_per_file: int | None = None,
    ) -> ScopedTextSearchResult:
        """Search UTF-8 text files under ``root_id`` without ever following symlinks."""
        root = self._enforce_policy("search_text", root_id)
        if not isinstance(query, str) or not query:
            raise ValueError("query must be a non-empty string")
        match_limit = (
            _MAX_SEARCH_MATCHES
            if max_matches is None
            else min(int(max_matches), _MAX_SEARCH_MATCHES)
        )
        if match_limit <= 0:
            raise ValueError("max_matches must be positive")
        file_limit = (
            _MAX_SEARCH_FILES
            if max_files is None
            else min(int(max_files), _MAX_SEARCH_FILES)
        )
        if file_limit <= 0:
            raise ValueError("max_files must be positive")
        per_file_bytes = self._effective_max_read_bytes(max_bytes_per_file)

        components, rel_posix = _parse_relative_components(
            relative_path, root_id=root_id, allow_root_dir=True
        )
        homes, off_limits = process_homes(), _off_limits(root, rel_posix)
        needle = query if case_sensitive else query.lower()
        query_redacted, _ = redact(query)

        matches: list[ScopedTextMatch] = []
        files_scanned = 0
        total_bytes_scanned = 0
        truncated = False

        def _scan_file_bytes(file_rel: str, data: bytes) -> None:
            nonlocal truncated
            if b"\x00" in data:
                return
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return
            file_digest = _sha256_hex(data)
            for line_no, raw_line in enumerate(text.splitlines(), start=1):
                haystack = raw_line if case_sensitive else raw_line.lower()
                if needle in haystack:
                    if len(matches) >= match_limit:
                        truncated = True
                        return
                    redacted_line, _ = redact(raw_line)
                    if len(redacted_line) > _MAX_SEARCH_LINE_CHARS:
                        redacted_line = redacted_line[:_MAX_SEARCH_LINE_CHARS] + "..."
                    matches.append(
                        ScopedTextMatch(
                            relative_path=file_rel,
                            line_number=line_no,
                            line_text=redacted_line,
                            file_sha256=file_digest,
                        )
                    )

        def _scan_single_file(file_components: tuple[str, ...], file_rel: str) -> None:
            nonlocal files_scanned, total_bytes_scanned
            file_fd, fst = _open_regular_file_nofollow(
                root, file_components, relative_path=file_rel
            )
            try:
                data = _read_bounded_bytes(
                    file_fd,
                    fst,
                    limit_bytes=per_file_bytes,
                    root_id=root_id,
                    relative_path=file_rel,
                )
            finally:
                os.close(file_fd)
            files_scanned += 1
            total_bytes_scanned += len(data)
            _scan_file_bytes(file_rel, data)

        def _walk_dir_fd(dir_fd: int, cur_rel: str) -> None:
            nonlocal files_scanned, total_bytes_scanned, truncated
            dir_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            file_flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            for name in sorted(os.listdir(dir_fd)):
                if truncated:
                    return
                if name == ".git":
                    continue
                try:
                    entry_stat = os.lstat(name, dir_fd=dir_fd)
                except OSError:
                    continue
                if stat.S_ISLNK(entry_stat.st_mode):
                    continue
                child_rel = name if cur_rel == "." else f"{cur_rel}/{name}"
                if _sensitive(root, child_rel, homes, off_limits) is not None:
                    continue
                if stat.S_ISDIR(entry_stat.st_mode):
                    try:
                        child_fd = os.open(name, dir_flags, dir_fd=dir_fd)
                    except OSError:
                        continue
                    try:
                        _walk_dir_fd(child_fd, child_rel)
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(entry_stat.st_mode):
                    if files_scanned >= file_limit or total_bytes_scanned >= _MAX_SEARCH_TOTAL_BYTES:
                        truncated = True
                        return
                    if entry_stat.st_size > per_file_bytes:
                        continue
                    try:
                        child_file_fd = os.open(name, file_flags, dir_fd=dir_fd)
                    except OSError:
                        continue
                    try:
                        fst = os.fstat(child_file_fd)
                        if not stat.S_ISREG(fst.st_mode) or fst.st_size > per_file_bytes:
                            continue
                        remaining = _MAX_SEARCH_TOTAL_BYTES - total_bytes_scanned
                        if fst.st_size > remaining:
                            truncated = True
                            return
                        data = _read_bounded_bytes(
                            child_file_fd,
                            fst,
                            limit_bytes=min(per_file_bytes, remaining),
                            root_id=root_id,
                            relative_path=child_rel,
                        )
                    except (OSError, SizeLimitExceededError):
                        continue
                    finally:
                        os.close(child_file_fd)
                    files_scanned += 1
                    total_bytes_scanned += len(data)
                    _scan_file_bytes(child_rel, data)

        if not components:
            root_fd = _open_directory_chain(root, (), relative_path=rel_posix)
            try:
                _walk_dir_fd(root_fd, ".")
            finally:
                os.close(root_fd)
        else:
            parent_fd = _open_directory_chain(
                root, components[:-1], relative_path=rel_posix
            )
            leaf = components[-1]
            try:
                try:
                    leaf_stat = os.lstat(leaf, dir_fd=parent_fd)
                except OSError as exc:
                    raise _check_nofollow_oserror(
                        exc,
                        root_id=root.root_id,
                        relative_path=rel_posix,
                    ) from exc
                if stat.S_ISLNK(leaf_stat.st_mode):
                    raise SymlinkRefusedError(
                        f"symbolic link target refused: {rel_posix!r}",
                        root_id=root.root_id,
                        relative_path=rel_posix,
                    )
                is_dir = stat.S_ISDIR(leaf_stat.st_mode)
                is_reg = stat.S_ISREG(leaf_stat.st_mode)
            finally:
                os.close(parent_fd)

            if is_dir:
                target_dir_fd = _open_directory_chain(
                    root, components, relative_path=rel_posix
                )
                try:
                    _walk_dir_fd(target_dir_fd, rel_posix)
                finally:
                    os.close(target_dir_fd)
            elif is_reg:
                _scan_single_file(components, rel_posix)
            else:
                raise ScopedReadError(
                    f"target is neither a regular file nor a directory: {rel_posix!r}",
                    code="not_a_file",
                    root_id=root.root_id,
                    relative_path=rel_posix,
                )

        matches_tuple = tuple(matches)
        canonical_payload = json.dumps(
            {
                "files_scanned": files_scanned,
                "matches": [m.to_dict() for m in matches_tuple],
                "truncated": truncated,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest = _sha256_hex(canonical_payload)
        receipt = self._record_receipt(
            root_id=root_id,
            relative_path=rel_posix,
            bytes_read=total_bytes_scanned,
            revision=f"search:{files_scanned}:{len(matches_tuple)}:{digest}",
            content_sha256=digest,
            tool_name="search_text",
        )
        return ScopedTextSearchResult(
            root_id=root_id,
            relative_path=rel_posix,
            query_redacted=query_redacted,
            case_sensitive=case_sensitive,
            matches=matches_tuple,
            files_scanned=files_scanned,
            truncated=truncated,
            receipt=receipt,
        )

    def describe_local_png(
        self,
        root_id: str,
        relative_path: str | Path,
        *,
        expected_sha256: str | None = None,
        max_bytes: int | None = None,
    ) -> LocalPngDescriptor:
        """Inspect a local PNG file via stdlib parsing and return a bounded descriptor."""
        root = self._enforce_policy("describe_local_png", root_id)
        limit_bytes = self._effective_max_read_bytes(max_bytes)
        components, rel_posix = _parse_relative_components(
            relative_path, root_id=root_id, allow_root_dir=False
        )

        file_fd, fst = _open_regular_file_nofollow(
            root, components, relative_path=rel_posix
        )
        try:
            data = _read_bounded_bytes(
                file_fd,
                fst,
                limit_bytes=limit_bytes,
                root_id=root_id,
                relative_path=rel_posix,
            )
        finally:
            os.close(file_fd)

        source_sha256 = _sha256_hex(data)
        self._verify_expected_digest(
            expected_sha256=expected_sha256,
            actual_sha256=source_sha256,
            root_id=root_id,
            relative_path=rel_posix,
        )

        descriptor = _parse_png_descriptor(
            data,
            root_id=root_id,
            relative_path=rel_posix,
            source_sha256=source_sha256,
            receipt=None,
        )
        recorded = self._record_receipt(
            root_id=root_id,
            relative_path=rel_posix,
            bytes_read=len(data),
            revision=f"{len(data)}:{fst.st_mtime_ns}:{source_sha256}",
            content_sha256=source_sha256,
            tool_name="describe_local_png",
        )
        return LocalPngDescriptor(
            root_id=descriptor.root_id,
            relative_path=descriptor.relative_path,
            byte_size=descriptor.byte_size,
            width=descriptor.width,
            height=descriptor.height,
            bit_depth=descriptor.bit_depth,
            color_type=descriptor.color_type,
            color_type_name=descriptor.color_type_name,
            interlace_method=descriptor.interlace_method,
            chunks=descriptor.chunks,
            text_metadata=descriptor.text_metadata,
            visual_summary=descriptor.visual_summary,
            source_sha256=descriptor.source_sha256,
            descriptor_sha256=descriptor.descriptor_sha256,
            derived_local_descriptor=True,
            literal_model_vision=False,
            receipt=recorded,
        )
