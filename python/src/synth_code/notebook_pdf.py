"""Optional, separately approved static copy of a locally built manuscript."""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata as importlib_metadata
import io
import os
import stat
import sys
import sysconfig
from pathlib import Path, PurePosixPath

from .limits import LIMITS
from .notebook_handoff import _privacy_issues
from .notebook_paper import PaperError
from .pdf_wheel import PDF_WHEEL, PdfWheelRefusal, PdfWheelRefused

__all__ = ("static_copy", "verify_installed_pypdf", "wheel")

_REQUIRED_VERSION = PDF_WHEEL.version
_MAX_BYTES = LIMITS.notebook_pdf_max_bytes
_MAX_PAGES = LIMITS.notebook_pdf_max_pages


def _bundled_wheel_path() -> Path:
    return Path(__file__).resolve().parents[2] / "vendor" / PDF_WHEEL.filename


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


def _resolve_pypdf_source() -> Path:
    if "SYNTH_NOTEBOOK_PDF_WHEEL" in os.environ:
        return wheel()
    if os.path.lexists(_bundled_wheel_path()):
        return wheel()
    installed = verify_installed_pypdf()
    if installed is None:
        raise PaperError("static PDF tool unavailable")
    return installed


def _evict_mismatched_pypdf(expected_prefix: Path) -> None:
    existing = sys.modules.get("pypdf")
    if existing is None:
        return
    origin = getattr(existing, "__file__", None)
    if not isinstance(origin, str) or not Path(origin).is_relative_to(expected_prefix):
        for key in [name for name in sys.modules if name == "pypdf" or name.startswith("pypdf.")]:
            sys.modules.pop(key, None)


def static_copy(content: bytes) -> bytes:
    """Import only page content, retaining selectable text and vector figures.

    A new file is mandatory. The unmodified PDF and its SyncTeX map stay
    associated with the original build. This path never opens imported PDFs.
    """
    if len(content) > _MAX_BYTES:
        raise PaperError("PDF exceeds static copy limit")
    source_path = _resolve_pypdf_source().resolve()
    source = str(source_path)
    _evict_mismatched_pypdf(source_path)
    sys.path.insert(0, source)
    try:
        import pypdf
        from pypdf import PdfReader, PdfWriter
        from pypdf.errors import PyPdfError

        origin = getattr(pypdf, "__file__", None)
        if (
            getattr(pypdf, "__version__", None) != _REQUIRED_VERSION
            or not isinstance(origin, str)
            or not Path(origin).is_relative_to(source_path)
        ):
            raise PaperError("static PDF tool verification failed")
        try:
            reader = PdfReader(io.BytesIO(content), strict=True)
            if reader.is_encrypted or not 0 < len(reader.pages) <= _MAX_PAGES:
                raise PaperError("unsupported static PDF")
            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(
                    page,
                    excluded_keys=(
                        "/Annots",
                        "/AA",
                        "/Metadata",
                        "/PieceInfo",
                        "/PresSteps",
                        "/Trans",
                        "/AF",
                        "/Dur",
                        "/Thumb",
                    ),
                )
            writer.metadata = None
            stream = io.BytesIO()
            writer.write(stream)
            result = stream.getvalue()
            if len(result) > _MAX_BYTES or _privacy_issues("selected.pdf", result):
                raise PaperError("static PDF needs further privacy review")
            check = PdfReader(io.BytesIO(result), strict=True)
            if check.metadata or len(reader.pages) != len(check.pages):
                raise PaperError("static PDF verification failed")
            return result
        except PyPdfError as exc:
            raise PaperError("static PDF could not be prepared") from exc
    finally:
        if sys.path and sys.path[0] == source:
            sys.path.pop(0)
        elif source in sys.path:
            sys.path.remove(source)
