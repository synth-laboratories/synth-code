"""Optional, separately approved static copy of a locally built manuscript."""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata as importlib_metadata
import os
import stat
import subprocess
import sys
import sysconfig
from pathlib import Path, PurePosixPath

from .limits import LIMITS
from .notebook_handoff import _privacy_issues
from .notebook_handoff_export import _decompress_flate_bounded, _pdf_streams
from .notebook_paper import PaperError
from .pdf_wheel import PDF_WHEEL, PdfWheelRefusal, PdfWheelRefused

__all__ = ("static_copy", "verify_installed_pypdf", "wheel")

_REQUIRED_VERSION = PDF_WHEEL.version
_MAX_BYTES = LIMITS.notebook_pdf_max_bytes
_MAX_PAGES = LIMITS.notebook_pdf_max_pages


def _bundled_wheel_path() -> Path:
    package = Path(__file__).resolve().parent
    installed = package / "desktop_src" / "NotebookVendor" / PDF_WHEEL.filename
    if installed.exists() or installed.is_symlink():
        return installed
    return package.parents[1] / "vendor" / PDF_WHEEL.filename


def wheel() -> Path:
    raw = os.environ.get("SYNTH_NOTEBOOK_PDF_WHEEL")
    if raw == "":
        raise PaperError("static PDF tool unavailable")
    path = Path(raw) if raw is not None else _bundled_wheel_path()
    if not path.is_absolute():
        raise PaperError("static PDF tool unavailable")
    try:
        return PDF_WHEEL.require(path)
    except PdfWheelRefused as refused:
        changed = refused.code is PdfWheelRefusal.CHANGED
        raise PaperError(f"static PDF tool {'changed' if changed else 'unavailable'}") from refused


def _safe_site_paths() -> list[str]:
    candidates: list[str] = [entry for entry in sys.path if isinstance(entry, str) and entry]
    purelib = sysconfig.get_path("purelib")
    if purelib:
        candidates.append(purelib)
    result: list[str] = []
    seen: set[Path] = set()
    for entry in candidates:
        if not entry.startswith("/") or "\x00" in entry:
            continue
        directory = Path(entry)
        if not directory.is_dir():
            continue
        try:
            resolved = directory.resolve(strict=True)
            info = resolved.stat()
        except OSError:
            continue
        if (info.st_mode & 0o002) or resolved in seen:
            continue
        seen.add(resolved)
        result.append(str(resolved))
    return result


def verify_installed_pypdf(*, search_paths: list[str] | None = None) -> Path | None:
    """Verify an installed ``pypdf`` distribution matches 7.4.2 and PEP 376 RECORD hashes."""
    paths = _safe_site_paths() if search_paths is None else search_paths
    dist = None
    for candidate in importlib_metadata.distributions(path=paths):
        name = (candidate.metadata.get("Name") or "").strip().lower().replace("_", "-")
        if name == "pypdf":
            dist = candidate
            break
    if dist is None:
        return None
    if dist.version != _REQUIRED_VERSION:
        raise PaperError("static PDF tool version mismatch")
    record_text = dist.read_text("RECORD")
    if not record_text:
        raise PaperError("static PDF tool unverified")
    dist_root = Path(dist.locate_file("")).resolve(strict=True)
    recorded_py: set[str] = set()
    for row in csv.reader(record_text.splitlines()):
        if len(row) < 3:
            continue
        rel_path, hash_spec, size_str = row[0], row[1], row[2]
        is_pkg_py = rel_path.startswith("pypdf/") and rel_path.endswith(".py")
        is_meta = rel_path.endswith(".dist-info/METADATA")
        if not (is_pkg_py or is_meta):
            continue
        posix = PurePosixPath(rel_path)
        if (
            rel_path.startswith("/")
            or "\\" in rel_path
            or "\x00" in rel_path
            or ".." in posix.parts
            or not hash_spec.startswith("sha256=")
            or not size_str.isdigit()
        ):
            raise PaperError("static PDF tool unverified")
        target = Path(dist.locate_file(rel_path))
        if not os.path.lexists(target) or target.is_symlink():
            raise PaperError("static PDF tool changed")
        resolved_target = target.resolve(strict=True)
        info = resolved_target.stat()
        if (
            not resolved_target.is_relative_to(dist_root)
            or not stat.S_ISREG(info.st_mode)
            or (info.st_mode & 0o002)
        ):
            raise PaperError("static PDF tool changed")
        data = resolved_target.read_bytes()
        expected_digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        if len(data) != int(size_str) or expected_digest != hash_spec[7:]:
            raise PaperError("static PDF tool changed")
        if is_pkg_py:
            recorded_py.add(rel_path)
    if "pypdf/__init__.py" not in recorded_py:
        raise PaperError("static PDF tool unverified")
    pkg_dir = dist_root / "pypdf"
    if not pkg_dir.is_dir() or pkg_dir.is_symlink():
        raise PaperError("static PDF tool changed")
    for walk_root, dirs, files in os.walk(pkg_dir, followlinks=False):
        walk_path = Path(walk_root)
        for name in dirs:
            if (walk_path / name).is_symlink():
                raise PaperError("static PDF tool changed")
        for name in files:
            entry = walk_path / name
            if entry.is_symlink():
                raise PaperError("static PDF tool changed")
            if name.endswith(".py"):
                rel = entry.relative_to(dist_root).as_posix()
                if rel not in recorded_py:
                    raise PaperError("static PDF tool changed")
    return dist_root


def _verify_bounded_pdf_streams(content: bytes, limit: int) -> None:
    """Reject FlateDecode zip-bombs before starting the isolated parser."""
    total_expanded = 0
    for stream, is_flate in _pdf_streams(content):
        if not is_flate:
            continue
        expanded = _decompress_flate_bounded(stream, limit - total_expanded)
        if expanded is None:
            raise ValueError("Flate expansion limit")
        total_expanded += len(expanded)


def static_copy(content: bytes) -> bytes:
    """Process only with the pinned wheel in an isolated interpreter.

    The local RECORD diagnostic cannot establish a library's provenance.
    Keep the original build and its SyncTeX map separate from this copy.
    """
    if len(content) > _MAX_BYTES:
        raise PaperError("PDF exceeds static copy limit")
    try:
        _verify_bounded_pdf_streams(content, _MAX_BYTES)
    except ValueError as exc:
        raise PaperError("PDF exceeds static copy limit or has ambiguous stream boundaries") from exc
    try:
        worker = Path(__file__).with_name("notebook_pdf_worker.py").resolve(strict=True)
        source = wheel().resolve(strict=True)
    except OSError as exc:
        raise PaperError("static PDF worker unavailable") from exc
    command = [
        sys.executable, "-I", "-S", "-B", str(worker), str(source), PDF_WHEEL.sha256,
        _REQUIRED_VERSION, str(_MAX_BYTES), str(_MAX_PAGES),
    ]
    try:
        result = subprocess.run(
            command, input=content, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={}, cwd=worker.parent, check=False,
            timeout=LIMITS.notebook_pdf_static_copy_timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PaperError("static PDF worker unavailable or timed out") from exc
    if result.returncode or not result.stdout.startswith(b"%PDF-"):
        raise PaperError("static PDF could not be prepared within resource limits")
    if len(result.stdout) > _MAX_BYTES or _privacy_issues("selected.pdf", result.stdout):
        raise PaperError("static PDF needs further privacy review")
    return result.stdout
