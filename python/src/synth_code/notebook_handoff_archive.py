from __future__ import annotations

"""Bounded ZIP transport for offline notebook revisions."""

import contextlib
import os
import stat
import tempfile
import zipfile
from pathlib import Path

from .notebook_package import (
    ARTIFACT_BYTES_MAX,
    ENTRIES_MAX,
    MANIFEST_BYTES_MAX,
    PACKAGE_BYTES_MAX,
    PackageValidationError,
    _path,
    validate_package,
)

__all__ = ["ArchiveError", "archive_bytes", "extract_archive", "publish_bytes", "read_selected"]


class ArchiveError(ValueError):
    pass


def read_selected(path: Path, maximum: int) -> bytes:
    if not path.is_absolute() or path.resolve() != path:
        raise ArchiveError("selected path must be absolute and free of symlinks")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            information = os.fstat(stream.fileno())
            if not stat.S_ISREG(information.st_mode) or information.st_nlink != 1:
                raise ArchiveError("selected path must be an ordinary file")
            if information.st_size > maximum:
                raise ArchiveError("selected file exceeds size limit")
            data = stream.read(maximum + 1)
            if len(data) > maximum:
                raise ArchiveError("selected file exceeds size limit")
            return data
    except OSError as exc:
        raise ArchiveError("unable to read selected file") from exc


def archive_bytes(files: dict[str, bytes], destination: Path) -> None:
    """Create deterministic transport for an already validated directory."""
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_STORED) as archive:
        for path, data in sorted(files.items()):
            info = zipfile.ZipInfo(_path(path), date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, data)


def extract_archive(source: Path, destination: Path) -> dict[str, bytes]:
    """Extract to a fresh private staging directory, then validate the complete inventory."""
    import io

    data = read_selected(source, PACKAGE_BYTES_MAX + MANIFEST_BYTES_MAX + 2 * 1024 * 1024)
    result: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if len(archive.infolist()) > ENTRIES_MAX:
                raise ArchiveError("archive entry count exceeds limit")
            observed_bytes = 0
            paths: set[str] = set()
            for item in archive.infolist():
                name = _path(item.filename)
                mode = item.external_attr >> 16
                if item.is_dir() or (stat.S_IFMT(mode) not in (0, stat.S_IFREG)):
                    raise ArchiveError("archive contains non-regular entry")
                if item.flag_bits & 1 or item.compress_type not in (
                    zipfile.ZIP_STORED,
                    zipfile.ZIP_DEFLATED,
                ):
                    raise ArchiveError("unsupported archive entry encoding")
                folded = name.casefold()
                if folded in paths:
                    raise ArchiveError("duplicate archive entry")
                paths.add(folded)
                limit = MANIFEST_BYTES_MAX if name == "manifest.json" else ARTIFACT_BYTES_MAX
                if item.file_size > limit:
                    raise ArchiveError("archive entry exceeds limit")
                observed_bytes += item.file_size
                if observed_bytes > PACKAGE_BYTES_MAX + MANIFEST_BYTES_MAX:
                    raise ArchiveError("archive expanded size exceeds limit")
                with archive.open(item) as stream:
                    content = stream.read(limit + 1)
                if len(content) != item.file_size or len(content) > limit:
                    raise ArchiveError("archive entry size changed")
                result[name] = content
        for name, content in result.items():
            target = destination / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(content)
        validate_package(destination)
    except (zipfile.BadZipFile, RuntimeError, OSError, PackageValidationError) as exc:
        raise ArchiveError("archive validation failed") from exc
    return result


def publish_bytes(destination: Path, data: bytes) -> None:
    """Install reviewed bytes atomically without replacing an existing destination."""
    if not destination.is_absolute() or destination.parent.resolve() != destination.parent:
        raise ArchiveError("destination parent must be absolute and free of symlinks")
    if not destination.parent.is_dir():
        raise ArchiveError("selected destination parent is unavailable")
    temporary: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix=".notebook-handoff-", dir=destination.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, destination, follow_symlinks=False)
    except OSError as exc:
        raise ArchiveError("destination already exists or cannot be written") from exc
    finally:
        if temporary is not None:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
