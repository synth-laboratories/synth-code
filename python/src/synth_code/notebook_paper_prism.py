"""Local Prism workflow: safe Overleaf/Prism ZIP import, pure-Python SyncTeX, and last-good-PDF state."""

from __future__ import annotations

import base64
import binascii
import contextlib
import gzip
import io
import math
import os
import posixpath
import re
import stat
import time
import unicodedata
import zipfile
import zlib
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

from . import notebook_paper as _paper
from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_paper import PaperError
from .notebook_paper_log import read_transcript, source_names
from .notebook_paper_trace import trace_evidence
from .notebook_project import NotebookProject, ProjectError, _open_root, _write

__all__ = [
    "PRISM_SCHEMA", "PRISM_STATE_FILE", "CompilerError", "CompilerSeverity", "SyncTeXDocument", "SyncTeXNode",
    "import_prism_zip", "parse_compiler_errors", "parse_synctex", "prism_status", "record_build_outcome",
    "synctex_forward", "synctex_inverse",
]

PRISM_SCHEMA, PRISM_STATE_FILE = "synth.paper-prism.v1", "paper-prism.json"
_MAX_ZIP_FILES, _MAX_ZIP_UNCOMPRESSED = LIMITS.notebook_paper_max_files, LIMITS.notebook_paper_max_total
_MAX_ZIP_ARCHIVE, _MAX_SYNCTEX_BYTES = LIMITS.notebook_paper_build_file_limit, LIMITS.notebook_paper_log_max_map
_MAX_ZIP_SINGLE_TEXT, _MAX_ZIP_SINGLE_ASSET = LIMITS.notebook_paper_max_source, 16 * 1024 * 1024
_MAX_COMPILER_ERRORS, _MAX_ERROR_MESSAGE = LIMITS.notebook_paper_log_max_diagnostics, LIMITS.notebook_paper_log_max_message
_MAX_RADIUS, _DEFAULT_RADIUS = LIMITS.notebook_paper_trace_max_radius, LIMITS.notebook_paper_trace_default_radius
_SP_PER_BP = 65536.0 * 72.27 / 72.0  # 65781.76 sp per PDF point (bp)

_TEXT_EXTS = frozenset({".tex", ".bib", ".bst", ".cls", ".sty", ".bbx", ".cbx", ".cfg", ".def", ".fd", ".csv", ".tsv", ".txt", ".md"})
_ALLOW_EXTS = _TEXT_EXTS | frozenset({".png", ".jpg", ".jpeg", ".pdf", ".eps", ".svg"})
_DANGEROUS_EXTS = frozenset({
    ".sh", ".bash", ".zsh", ".csh", ".ksh", ".py", ".pyc", ".pyo", ".pl", ".pm", ".rb", ".js", ".mjs", ".cjs", ".ts",
    ".exe", ".dll", ".so", ".dylib", ".bat", ".cmd", ".ps1", ".vbs", ".com", ".msi", ".dmg", ".pkg", ".app", ".jar",
    ".class", ".php", ".lua", ".scpt", ".applescript", ".workflow", ".command",
})
_DANGEROUS_NAMES = frozenset({".latexmkrc", "latexmkrc", "makefile", "gnumakefile", ".env", ".bashrc", ".zshrc", ".profile"})
# A coding agent obeys these in a project, so they never arrive in somebody else's archive.
INSTRUCTION_FILES = frozenset({"agents.md", "claude.md", "gemini.md", "agents.override.md", "claude.local.md"})
_SKIP_BUILD_EXTS = frozenset({
    ".aux", ".log", ".out", ".toc", ".lof", ".lot", ".fls", ".fdb_latexmk", ".bbl", ".blg", ".nav", ".snm", ".vrb",
    ".idx", ".ilg", ".ind", ".synctex",
})
_SKIP_META_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})

_SYNCTEX_RECORD = re.compile(
    r"^([\[(vhxkg$])(\d+),(\d+)(?:,(\d+))?:(-?\d+|=),(-?\d+|=)(?::(-?\d+|=)(?:,(-?\d+|=),(-?\d+|=))?)?"
)
_BANG_ERROR, _LINE_MARKER = re.compile(r"^!\s*(.+)$"), re.compile(r"^l\.(\d{1,8})\s*(.*)$")
_WARN_LINE = re.compile(
    r"^(?:LaTeX|Package\s+[A-Za-z0-9_.-]+|Class\s+[A-Za-z0-9_.-]+)\s+Warning:\s*(.+?)\s+on input line\s+(\d{1,8})\b"
)


class CompilerSeverity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True, slots=True)
class CompilerError:
    file: str
    line: int
    message: str
    severity: CompilerSeverity = CompilerSeverity.ERROR

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "message": self.message, "severity": str(self.severity)}


@dataclass(frozen=True, slots=True)
class SyncTeXNode:
    kind: str
    tag: int
    file: str
    page: int
    line: int
    column: int
    x: float
    y: float
    width: float
    height: float
    depth: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "file": self.file, "page": self.page, "line": self.line, "column": self.column,
            "x": self.x, "y": self.y, "width": self.width, "height": round(self.height + self.depth, 2),
        }


@dataclass(frozen=True, slots=True)
class SyncTeXDocument:
    version: int
    unit: int
    magnification: int
    x_offset: int
    y_offset: int
    inputs: dict[int, str]
    nodes: tuple[SyncTeXNode, ...]


def _utc_now() -> tuple[str, int]:
    now_ns = time.time_ns()
    return datetime.fromtimestamp(now_ns / 1e9, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), now_ns


def _is_regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _read_prism_state(project: NotebookProject, state: Path) -> dict[str, Any]:
    project_id, path = project.read().project_id, state / PRISM_STATE_FILE
    if not state.is_dir() or not path.is_file():
        return {
            "schema": PRISM_SCHEMA, "project_id": project_id, "last_import": None,
            "last_good_pdf": None, "last_build": None, "pdf_stale": False, "stale_reason": None,
        }
    if path.is_symlink():
        raise PaperError("unsafe prism state file")
    try:
        record = _paper._read_json(path)
    except (OSError, ValueError) as exc:
        raise PaperError("prism state unreadable") from exc
    if not isinstance(record, dict) or record.get("schema") != PRISM_SCHEMA or record.get("project_id") != project_id:
        raise PaperError("invalid or foreign prism state record")
    return record


def _write_prism_state(state: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    path, expected = state / PRISM_STATE_FILE, _paper.canonical(payload)
    _paper._private_json(path, payload)
    # Readback validation guarantees durable owner-state persistence.
    try:
        verified = _paper._read_json(path)
    except (OSError, ValueError) as exc:
        raise PaperError("prism state readback failed") from exc
    if _paper.canonical(verified) != expected:
        raise PaperError("prism state readback mismatch")
    return verified


def _read_regular_bounded(path: Path, limit: int, label: str) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise PaperError(f"{label} unavailable: {path.name}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise PaperError(f"{label} invalid or exceeds size limit")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise PaperError(f"{label} exceeds size limit")
    return data


def _validate_target_dir(raw: Any) -> str:
    if raw is None:
        return "paper"
    if not isinstance(raw, str) or len(raw) > 256 or any(c in raw for c in ("\\", ":", "\0")):
        raise PaperError("unsafe import target directory")
    trimmed = raw.strip("/")
    parts = trimmed.split("/") if trimmed else []
    if len(parts) > 8 or any(not p or p in {".", ".."} or p.startswith((".", "-")) for p in parts):
        raise PaperError("unsafe import target directory")
    return "/".join(parts)


def _load_zip_bytes(params: Mapping[str, Any]) -> tuple[bytes, str]:
    zip_path, zip_b64 = params.get("zip_path"), params.get("zip_base64")
    if bool(zip_path) == bool(zip_b64):
        raise PaperError("provide exactly one of zip_path or zip_base64")
    if zip_path is not None:
        if not isinstance(zip_path, str) or not zip_path.strip() or "\0" in zip_path:
            raise PaperError("invalid zip_path")
        return _read_regular_bounded(Path(zip_path), _MAX_ZIP_ARCHIVE, "zip archive"), Path(zip_path).name
    if not isinstance(zip_b64, str) or not zip_b64.strip() or len(zip_b64) > (_MAX_ZIP_ARCHIVE * 4) // 3 + 16:
        raise PaperError("invalid or oversized zip_base64")
    try:
        raw = base64.b64decode(zip_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PaperError("invalid base64 zip payload") from exc
    if len(raw) > _MAX_ZIP_ARCHIVE:
        raise PaperError("zip archive exceeds size limit")
    return raw, PurePosixPath(str(params.get("filename") or "prism-import.zip")).name or "prism-import.zip"


def _validate_zip_entry_name(raw_name: str) -> tuple[str | None, str | None]:
    if not raw_name or any(c in raw_name for c in ("\0", "\\", ":")):
        raise PaperError(f"zip unsafe path refused: {raw_name!r}")
    if raw_name.startswith("/"):
        raise PaperError(f"zip absolute path refused: {raw_name!r}")
    trimmed = raw_name.rstrip("/")
    if not trimmed:
        return None, "empty_entry"
    parts = trimmed.split("/")
    if ".." in parts:
        raise PaperError(f"zip path traversal refused: {raw_name!r}")
    if len(parts) > 24 or any(not p or p == "." for p in parts):
        raise PaperError(f"zip unsafe path refused: {raw_name!r}")
    if parts[0] == "__MACOSX" or parts[-1].casefold() in _SKIP_META_NAMES:
        return None, "archive_metadata"
    if parts[-1].casefold() in _DANGEROUS_NAMES:
        raise PaperError(f"dangerous build hook refused: {raw_name!r}")
    if any(part.startswith((".", "-")) for part in parts):
        raise PaperError(f"zip hidden or flag path refused: {raw_name!r}")
    if parts[-1].casefold() in INSTRUCTION_FILES:
        return None, "agent_instructions"
    return "/".join(parts), None


def _detect_root_tex(extracted: Mapping[str, bytes], target_dir: str) -> tuple[str | None, list[str]]:
    candidates, tex_paths = [], []
    for path, raw in sorted(extracted.items()):
        if path.lower().endswith(".tex"):
            tex_paths.append(path)
            with contextlib.suppress(PaperError):
                if "\\documentclass" in _paper._static_source(_paper.decode(raw)):
                    candidates.append(path)
    preferred = f"{target_dir}/main.tex" if target_dir else "main.tex"
    if preferred in candidates:
        return preferred, sorted(candidates)
    if candidates:
        return min(candidates, key=lambda p: (PurePosixPath(p).name.casefold() != "main.tex", p.count("/"), p)), sorted(candidates)
    return (preferred if preferred in tex_paths else (tex_paths[0] if len(tex_paths) == 1 else None)), []


def _refuse_blocked_place(root: Path, dest: str, planned: Iterable[str]) -> None:
    """Find what is in the way before the first file is written: a link, a file as a folder, or a folder as a file."""
    inside = unicodedata.normalize("NFC", dest).casefold() + "/"
    if any(unicodedata.normalize("NFC", other).casefold().startswith(inside) for other in planned):
        raise PaperError(f"both a file and a folder: {dest}")
    last = root / dest
    if last.is_symlink() or (last.exists() and not last.is_file()):
        raise PaperError(f"not a file of this project: {dest}")
    folder = root
    for part in dest.split("/")[:-1]:
        folder = folder / part
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise PaperError(f"not a folder of this project: {folder.relative_to(root)}")


def _extract_file_nofollow(root_fd: int, rel_path: str, data: bytes, *, overwrite: bool) -> None:
    parts, current = rel_path.split("/"), os.dup(root_fd)
    try:
        for segment in parts[:-1]:
            with contextlib.suppress(FileExistsError):
                os.mkdir(segment, mode=0o700, dir_fd=current)
            child = os.open(segment, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
        if not overwrite:
            try:
                os.lstat(parts[-1], dir_fd=current)
                raise PaperError(f"target file already exists: {rel_path}")
            except FileNotFoundError:
                pass
        _write(current, parts[-1], data)
    except OSError as exc:
        raise PaperError(f"failed to extract {rel_path}") from exc
    finally:
        os.close(current)


def _write_all_or_nothing(root: Path, planned: Mapping[str, bytes], *, overwrite: bool) -> None:
    """Write every file, or put back what was there and leave no new file or folder."""
    before = {dest: _read_regular_bounded(root / dest, LIMITS.notebook_project_max_bytes, "file to replace")
              for dest in planned if (root / dest).exists()}
    new_folders = {root / parent for dest in planned for parent in PurePosixPath(dest).parents if not (root / parent).exists()}
    written: list[str] = []
    try:
        with _open_root(root) as root_fd:
            for dest, data in planned.items():
                _extract_file_nofollow(root_fd, dest, data, overwrite=overwrite)
                written.append(dest)
    except (PaperError, ProjectError, OSError):
        with _open_root(root) as root_fd:
            for dest in written:
                if dest in before:
                    _extract_file_nofollow(root_fd, dest, before[dest], overwrite=True)
                else:
                    (root / dest).unlink(missing_ok=True)
        for folder in sorted(new_folders, key=lambda path: len(path.parts), reverse=True):
            with contextlib.suppress(OSError):
                folder.rmdir()
        raise


def import_prism_zip(project: NotebookProject, state: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and extract an Overleaf/Prism ZIP archive into a safe project directory."""
    target_dir = _validate_target_dir(params.get("target_dir"))
    overwrite, strip_top_dir = params.get("overwrite", False), params.get("strip_top_dir", True)
    max_files, max_bytes = params.get("max_files", _MAX_ZIP_FILES), params.get("max_bytes", _MAX_ZIP_UNCOMPRESSED)
    if type(overwrite) is not bool or type(strip_top_dir) is not bool:
        raise PaperError("invalid boolean import option")
    if (
        type(max_files) is not int or not 1 <= max_files <= _MAX_ZIP_FILES
        or type(max_bytes) is not int or not 1 <= max_bytes <= _MAX_ZIP_UNCOMPRESSED
    ):
        raise PaperError("invalid zip import limits")

    raw_zip, source_name = _load_zip_bytes(params)
    zip_sha256, staged, skipped, seen_ids, total_bytes = _paper.digest(raw_zip), [], [], set(), 0
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(raw_zip), "r")
    except zipfile.BadZipFile as exc:
        raise PaperError("invalid zip archive") from exc

    with zf_ctx as zf:
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise PaperError(f"zip symlink refused: {info.filename}")
            if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise PaperError(f"zip special file refused: {info.filename}")
            normalized, skip_reason = _validate_zip_entry_name(info.filename)
            if skip_reason is not None or normalized is None:
                skipped.append({"path": info.filename, "reason": skip_reason or "skipped"})
                continue
            if info.is_dir() or info.filename.endswith("/"):
                continue
            suffix = PurePosixPath(normalized).suffix.lower()
            if suffix in _DANGEROUS_EXTS or (not suffix and ((info.external_attr >> 16) & 0o111)):
                raise PaperError(f"dangerous executable entry refused: {info.filename}")
            if normalized.lower().endswith(".synctex.gz") or suffix in _SKIP_BUILD_EXTS:
                skipped.append({"path": info.filename, "reason": "build_artifact"})
                continue
            if suffix not in _ALLOW_EXTS:
                skipped.append({"path": info.filename, "reason": "non_allowlisted_extension"})
                continue
            if len(staged) >= max_files:
                raise PaperError("zip file count limit exceeded")
            per_file = _MAX_ZIP_SINGLE_TEXT if suffix in _TEXT_EXTS else _MAX_ZIP_SINGLE_ASSET
            if info.file_size > per_file or total_bytes + info.file_size > max_bytes:
                raise PaperError("zip uncompressed size limit exceeded")
            limit, buf = min(per_file, max_bytes - total_bytes), bytearray()
            try:
                with zf.open(info, "r") as stream:
                    while chunk := stream.read(65536):
                        buf.extend(chunk)
                        if len(buf) > limit:
                            raise PaperError(f"zip uncompressed limit exceeded: {info.filename}")
            except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError) as exc:
                # RuntimeError: encrypted, or a compression that Python does not have.
                raise PaperError(f"zip entry unreadable: {info.filename}: {exc}") from exc
            total_bytes += len(buf)
            ident = unicodedata.normalize("NFC", normalized).casefold()
            if ident in seen_ids:
                raise PaperError(f"colliding zip entry path: {normalized}")
            seen_ids.add(ident)
            staged.append((normalized, bytes(buf)))

    if not staged:
        raise PaperError("zip archive contains no allowlisted paper files")
    if strip_top_dir:
        splits = [path.split("/") for path, _ in staged]
        if all(len(p) >= 2 for p in splits) and len({p[0] for p in splits}) == 1:
            staged = [("/".join(p[1:]), data) for p, (_, data) in zip(splits, staged, strict=True)]

    planned, planned_ids = {}, set()
    for rel, data in staged:
        dest = f"{target_dir}/{rel}" if target_dir else rel
        ident = unicodedata.normalize("NFC", dest).casefold()
        if dest.count("/") >= 32 or ident in planned_ids:
            raise PaperError(f"unsafe or colliding destination path: {dest}")
        if not overwrite and (project.root / dest).exists():
            raise PaperError(f"target file already exists: {dest}")
        planned_ids.add(ident)
        planned[dest] = data

    for dest in planned:
        _refuse_blocked_place(project.root, dest, planned)
    _write_all_or_nothing(project.root, planned, overwrite=overwrite)

    root_tex, detected_roots = _detect_root_tex(planned, target_dir)
    imported_at, imported_at_ns = _utc_now()
    imported_files = [{"path": p, "sha256": _paper.digest(raw), "bytes": len(raw)} for p, raw in sorted(planned.items())]
    receipt = {
        "zip_sha256": zip_sha256, "source_name": source_name, "target_dir": target_dir, "imported_at": imported_at,
        "imported_at_ns": imported_at_ns, "root_tex": root_tex, "detected_roots": detected_roots,
        "imported_files": imported_files, "skipped_entries": skipped,
    }
    record = _read_prism_state(project, state)
    record["last_import"] = receipt
    _write_prism_state(state, record)
    return {
        "status": "imported", **receipt, "imported_count": len(imported_files),
        "skipped_count": len(skipped), "receipt_path": str(state / PRISM_STATE_FILE),
    }


def _decompress_synctex(sync_path: Path) -> str:
    raw = _read_regular_bounded(sync_path, _MAX_SYNCTEX_BYTES, "SyncTeX file")
    if raw.startswith(b"\x1f\x8b") or sync_path.name.lower().endswith(".gz"):
        out = bytearray()
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as stream:
                while chunk := stream.read(65536):
                    out.extend(chunk)
                    if len(out) > _MAX_SYNCTEX_BYTES:
                        raise PaperError("SyncTeX decompressed size limit exceeded")
        except (OSError, EOFError, zlib.error) as exc:
            raise PaperError("invalid gzipped SyncTeX file") from exc
        raw = bytes(out)
    return raw.decode("utf-8", errors="replace")


def _normalize_synctex_input(raw_name: str, sync_dir: Path, stage_root: Path | None, project_root: Path | None) -> str:
    cleaned = re.sub(r"^(?:\./)+", "", raw_name.strip().replace("\\", "/"))
    cand = Path(cleaned)
    for base in (stage_root, project_root):
        if base is not None:
            resolved_base = base.resolve()
            resolved = Path(os.path.normpath(str(cand if cand.is_absolute() else sync_dir / cand)))
            if resolved.is_relative_to(resolved_base):
                return unicodedata.normalize("NFC", resolved.relative_to(resolved_base).as_posix())
    return unicodedata.normalize("NFC", posixpath.normpath(cleaned).removeprefix("./"))


def parse_synctex(sync_path: Path, *, stage_root: Path | None = None, project_root: Path | None = None) -> SyncTeXDocument:
    """Parse a standard .synctex or .synctex.gz file directly in pure Python."""
    try:
        return _parse_synctex(sync_path, stage_root=stage_root, project_root=project_root)
    except (ValueError, OverflowError) as exc:
        raise PaperError(f"SyncTeX unreadable: {sync_path.name}: {exc}") from exc


def _parse_synctex(sync_path: Path, *, stage_root: Path | None, project_root: Path | None) -> SyncTeXDocument:
    text, sync_dir = _decompress_synctex(sync_path), sync_path.parent.resolve()
    hdr = {"SyncTeX Version": 1, "Unit": 1, "Magnification": 1000, "X Offset": 0, "Y Offset": 0}
    inputs, nodes, in_content, page, last_h, last_v = {}, [], False, 0, 0, 0
    scale = (hdr["Unit"] * hdr["Magnification"]) / (1000.0 * _SP_PER_BP)

    def _coord(tok: str | None, prev: int) -> int:
        return 0 if tok is None else (prev if tok == "=" else int(tok))

    for raw_line in text.splitlines():
        if not raw_line:
            continue
        if raw_line.startswith("Input:"):
            parts = raw_line.split(":", 2)
            if len(parts) == 3 and parts[1].isdigit():
                inputs[int(parts[1])] = _normalize_synctex_input(parts[2], sync_dir, stage_root, project_root)
            continue
        if not in_content:
            if raw_line == "Content:":
                in_content = True
                scale = (max(1, hdr["Unit"]) * max(1, hdr["Magnification"])) / (1000.0 * _SP_PER_BP)
            elif ":" in raw_line:
                key, val = raw_line.split(":", 1)
                if key in hdr and val.strip().lstrip("-").isdigit():
                    hdr[key] = int(val.strip())
            continue
        if raw_line == "Postamble:":
            break
        first = raw_line[0]
        if first == "{" and raw_line[1:].isdigit():
            page = int(raw_line[1:])
        elif first == "}":
            page = 0
        elif page > 0 and first not in ("!", "]", ")") and (m := _SYNCTEX_RECORD.match(raw_line)):
            kind, tag_s, line_s, col_s, h_s, v_s, w_s, ht_s, d_s = m.groups()
            if (mapped := inputs.get(int(tag_s))) is None:
                continue
            last_h, last_v = _coord(h_s, last_h), _coord(v_s, last_v)
            nodes.append(SyncTeXNode(
                kind, int(tag_s), mapped, page, int(line_s), int(col_s) if col_s else 0,
                round((last_h + hdr["X Offset"]) * scale, 2), round((last_v + hdr["Y Offset"]) * scale, 2),
                round(max(0, _coord(w_s, 0)) * scale, 2), round(max(0, _coord(ht_s, 0)) * scale, 2),
                round(max(0, _coord(d_s, 0)) * scale, 2),
            ))
    return SyncTeXDocument(
        hdr["SyncTeX Version"], hdr["Unit"], hdr["Magnification"], hdr["X Offset"], hdr["Y Offset"], inputs, tuple(nodes)
    )


def _find_synctex_artifact(pdf_path: Path) -> Path | None:
    return next((c for s in (".synctex.gz", ".synctex") if _is_regular(c := pdf_path.with_suffix(s))), None)


def _inputs_changed(project: NotebookProject, recorded_inputs: Any) -> bool:
    if not isinstance(recorded_inputs, dict):
        return False
    try:
        return {path: _paper.digest(raw) for path, raw in sorted(_paper.scan(project).items())} != recorded_inputs
    except (PaperError, OSError, ValueError):
        return True


def _resolve_synctex_context(
    project: NotebookProject, state: Path, params: Mapping[str, Any]
) -> tuple[Path, Path | None, str | None, bool]:
    if params.get("build_id"):
        build_id = _paper.require_id(str(params["build_id"]))
        receipt_path = state / ("build-" + build_id) / "receipt.json"
        if not receipt_path.is_file():
            raise PaperError("unknown build ID")
        receipt = _paper._read_json(receipt_path)
        pdf_raw = receipt.get("pdf")
        if not isinstance(pdf_raw, str) or not pdf_raw or (sync := _find_synctex_artifact(Path(pdf_raw))) is None:
            raise PaperError("SyncTeX file unavailable for build")
        stage = state / ("build-" + build_id) / "stage"
        return sync, stage if stage.is_dir() else None, build_id, _inputs_changed(project, receipt.get("inputs"))
    if params.get("synctex_path"):
        raw_sync = params["synctex_path"]
        if not isinstance(raw_sync, str) or "\0" in raw_sync:
            raise PaperError("invalid synctex_path")
        cand = Path(raw_sync)
        cand = (cand if cand.is_absolute() else project.root / cand).resolve()
        allowed = [project.root.resolve(), *([state.resolve()] if state.exists() else [])]
        if not any(cand.is_relative_to(base) for base in allowed) or not _is_regular(cand):
            raise PaperError("SyncTeX file unavailable or escapes project")
        return cand, None, None, False
    info = prism_status(project, state)
    last_good = info.get("last_good_pdf")
    if isinstance(last_good, dict) and isinstance(last_good.get("synctex_path"), str) and _is_regular(Path(last_good["synctex_path"])):
        bid = last_good.get("build_id") if isinstance(last_good.get("build_id"), str) else None
        stage = (state / ("build-" + bid) / "stage") if bid else None
        return Path(last_good["synctex_path"]), stage if stage and stage.is_dir() else None, bid, bool(info.get("pdf_stale"))
    raise PaperError("no SyncTeX map available")


def synctex_forward(project: NotebookProject, state: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Map a TeX (file, line) to PDF coordinates (page, x, y, width, height) in pure Python."""
    raw_file, raw_line = (params.get("file") if "file" in params else params.get("path")), params.get("line")
    if not isinstance(raw_file, str) or type(raw_line) is not int or raw_line < 1:
        raise PaperError("invalid source file or line for synctex_forward")
    target_file = unicodedata.normalize("NFC", _paper.relative(raw_file))
    sync_path, stage_root, build_id, pdf_stale = _resolve_synctex_context(project, state, params)
    doc = parse_synctex(sync_path, stage_root=stage_root, project_root=project.root)
    file_nodes = [n for n in doc.nodes if unicodedata.normalize("NFC", n.file) == target_file]
    if not file_nodes:
        raise PaperError("source not used in this PDF")
    exact_nodes = [n for n in file_nodes if n.line == raw_line]
    if exact_nodes:
        chosen = sorted(exact_nodes, key=lambda n: (n.kind == "[", n.page, n.y, n.x))
        best, matched_line = chosen[0], raw_line
    else:
        best = min(file_nodes, key=lambda n: (abs(n.line - raw_line), n.line < raw_line, n.kind == "[", n.page, n.y))
        matched_line = best.line
        chosen = sorted((n for n in file_nodes if n.line == matched_line), key=lambda n: (n.kind == "[", n.page, n.y))
    top = best.to_dict()
    return {
        "direction": "forward", "file": target_file, "line": raw_line, "matched_line": matched_line,
        "exact": matched_line == raw_line, "build_id": build_id, "pdf_stale": pdf_stale,
        "synctex_file": str(sync_path), "page": top["page"], "x": top["x"], "y": top["y"],
        "width": top["width"], "height": top["height"], "matches": [node.to_dict() for node in chosen[:LIMITS.notebook_paper_forward_matches_max]],
    }


def _box_distance_sq(node: SyncTeXNode, x: float, y: float) -> tuple[bool, float, float]:
    left, right = node.x, node.x + max(node.width, 1.0)
    top, bottom = node.y - max(node.height, 8.0), node.y + max(node.depth, 2.0)
    inside = (left - 1.0 <= x <= right + 1.0) and (top - 1.0 <= y <= bottom + 1.0)
    dx = 0.0 if left <= x <= right else min(abs(x - left), abs(x - right))
    dy = 0.0 if top <= y <= bottom else min(abs(y - top), abs(y - bottom))
    return inside, dx * dx + dy * dy, max(1.0, (right - left) * (bottom - top))


def _trace_links_for_location(
    project: NotebookProject, owner: Path, file_path: str, line: int, radius: int
) -> tuple[list[dict[str, Any]], str]:
    try:
        safe_path = _paper.relative(file_path)
    except PaperError:
        return [], "outside_project"
    if not safe_path.lower().endswith(".tex"):
        return [], "non_tex_source"
    if not (project.root / safe_path).is_file():
        return [], "source_missing"
    try:
        traced = trace_evidence(project, owner, {"tex_path": safe_path, "line": line, "radius": radius})
    except PaperError as exc:
        return [], f"trace_unavailable:{exc}"
    return [
        {
            "kind": item["kind"],
            "target_panel": "theory" if item["kind"] == "lean" else (
                "evidence" if item["kind"] == "evidence" or (item.get("jump_target") or {}).get("revision") else "paper"
            ),
            "line": item["line"], "match": item["match"], "status": item["status"],
            "label": item["label"], "detail": item["detail"], "jump_target": item.get("jump_target") or {},
        }
        for item in traced.get("traces", [])
    ], "ok"


def synctex_inverse(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Map PDF (page, x, y) to TeX (file, line) and linked Chautauqua Lite / Forge evidence."""
    raw_page, raw_x, raw_y, radius = params.get("page"), params.get("x"), params.get("y"), params.get("radius", _DEFAULT_RADIUS)
    if type(raw_page) is not int or raw_page < 1 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (raw_x, raw_y)):
        raise PaperError("invalid page or PDF coordinates for synctex_inverse")
    x, y = float(raw_x), float(raw_y)
    if not (math.isfinite(x) and math.isfinite(y)) or type(radius) is not int or not 0 <= radius <= _MAX_RADIUS:
        raise PaperError("invalid coordinates or trace radius")

    state = _paper.owner_state(project, owner, create=False)
    sync_path, stage_root, build_id, pdf_stale = _resolve_synctex_context(project, state, params)
    page_nodes = [n for n in parse_synctex(sync_path, stage_root=stage_root, project_root=project.root).nodes if n.page == raw_page]
    if not page_nodes:
        raise PaperError("place_not_in_source")
    scored = sorted(
        (((not inside, n.kind == "[", d2, area, n.line), n) for n in page_nodes for inside, d2, area in (_box_distance_sq(n, x, y),)),
        key=lambda pair: pair[0],
    )
    best = scored[0][1]
    file = source_names(_paper.scan(project)).get(best.file, best.file)
    links, trace_status = _trace_links_for_location(project, owner, file, best.line, radius)
    return {
        "direction": "inverse", "page": raw_page, "x": x, "y": y, "file": file, "line": best.line,
        "column": best.column, "build_id": build_id, "pdf_stale": pdf_stale, "synctex_file": str(sync_path),
        "evidence_trace_status": trace_status, "evidence_links": links,
        "chautauqua_links": [item for item in links if item["kind"] == "lean"],
        "forge_links": [item for item in links if item["kind"] in {"evidence", "figure"}],
        "matches": [node.to_dict() for _, node in scored[:LIMITS.notebook_paper_inverse_matches_max]],
    }


def parse_compiler_errors(log_text: str, inputs: Collection[str], root: str = "main.tex") -> list[dict[str, Any]]:
    """Parse structured clickable compiler errors and warnings from a LaTeX log."""
    if not log_text:
        return []
    errors = [CompilerError(f.path, f.line, f.message, CompilerSeverity.ERROR) for f in read_transcript(log_text, inputs, root).findings]
    seen = {(e.file, e.line, e.message, e.severity) for e in errors}
    fallback = source_names(inputs).get(unicodedata.normalize("NFC", root), root)
    pending_bang: str | None = None
    for raw_line in log_text.splitlines():
        if len(errors) >= _MAX_COMPILER_ERRORS:
            break
        if bang := _BANG_ERROR.match(raw_line):
            pending_bang = cut_text(bang.group(1).strip(), _MAX_ERROR_MESSAGE)
        elif pending_bang is not None and (marker := _LINE_MARKER.match(raw_line)):
            entry = CompilerError(fallback, int(marker.group(1)), pending_bang, CompilerSeverity.ERROR)
            key = (entry.file, entry.line, entry.message, entry.severity)
            if key not in seen and not any(e.file == entry.file and e.line == entry.line for e in errors):
                seen.add(key)
                errors.append(entry)
            pending_bang = None
        elif warn := _WARN_LINE.match(raw_line):
            entry = CompilerError(fallback, int(warn.group(2)), cut_text(warn.group(1).strip(), _MAX_ERROR_MESSAGE), CompilerSeverity.WARNING)
            key = (entry.file, entry.line, entry.message, entry.severity)
            if key not in seen:
                seen.add(key)
                errors.append(entry)
    return [item.to_dict() for item in errors[:_MAX_COMPILER_ERRORS]]


def _collect_build_errors(receipt: Mapping[str, Any], inputs: Mapping[str, Any], root: str, log_text: str | None) -> list[dict[str, Any]]:
    combined, seen = [], set()
    raw_log = log_text
    if raw_log is None and isinstance(receipt.get("log"), str) and _is_regular(Path(receipt["log"])):
        raw_log = _read_regular_bounded(Path(receipt["log"]), LIMITS.notebook_paper_build_limit, "build log").decode("utf-8", errors="replace")
    sources = [
        {
            "file": str(loc.get("file") or loc.get("path") or root), "line": int(loc.get("line") or 1),
            "message": cut_text(str(loc.get("message") or "LaTeX error"), _MAX_ERROR_MESSAGE),
            "severity": str(loc.get("severity") or CompilerSeverity.ERROR),
        }
        for loc in receipt.get("locations", [])
        if isinstance(loc, dict)
    ] + parse_compiler_errors(raw_log or "", inputs.keys() or [root], root)
    for item in sources:
        key = (item["file"], int(item["line"]), item["message"], item["severity"])
        if key not in seen and len(combined) < _MAX_COMPILER_ERRORS:
            seen.add(key)
            combined.append(item)
    return combined


def record_build_outcome(
    project: NotebookProject, state: Path, receipt: Mapping[str, Any], *, log_text: str | None = None
) -> dict[str, Any]:
    """Persist build outcome in paper-prism.json while keeping last-known-good PDF intact on failure."""
    try:
        record = _read_prism_state(project, state)
    except PaperError:
        # The build is done and its receipt is written. A damaged side record starts again.
        (state / PRISM_STATE_FILE).unlink()
        record = _read_prism_state(project, state)
    recorded_at, recorded_at_ns = _utc_now()
    build_state, build_id = str(receipt.get("state") or "failed"), str(receipt.get("id") or "")
    root, engine = str(receipt.get("root") or "main.tex"), str(receipt.get("engine") or "pdflatex")
    inputs = receipt.get("inputs") if isinstance(receipt.get("inputs"), dict) else {}

    if build_state == "succeeded":
        pdf_raw = receipt.get("pdf")
        if not isinstance(pdf_raw, str) or not pdf_raw:
            raise PaperError("succeeded build missing PDF path")
        pdf_path = Path(pdf_raw)
        pdf_sha = str(receipt.get("pdf_sha256") or _paper.digest(_read_regular_bounded(pdf_path, _MAX_ZIP_ARCHIVE, "PDF")))
        sync_path = _find_synctex_artifact(pdf_path)
        sync_sha = receipt.get("synctex_sha256")
        if sync_path is not None and not isinstance(sync_sha, str):
            sync_sha = _paper.digest(_read_regular_bounded(sync_path, _MAX_SYNCTEX_BYTES, "SyncTeX"))
        record["last_good_pdf"] = {
            "build_id": build_id, "root": root, "engine": engine, "pdf_path": str(pdf_path), "pdf_sha256": pdf_sha,
            "synctex_path": str(sync_path) if sync_path else None, "synctex_sha256": sync_sha if sync_path else None,
            "synctex_available": sync_path is not None, "built_at": recorded_at, "built_at_ns": recorded_at_ns, "inputs": dict(inputs),
        }
        record["pdf_stale"], record["stale_reason"], errors, stale_reason = False, None, [], None
    else:
        errors = _collect_build_errors(receipt, inputs, root, log_text)
        diagnostics = [str(d) for d in receipt.get("diagnostics", []) if d]
        detail = errors[0]["message"] if errors else (diagnostics[0] if diagnostics else build_state)
        stale_reason = cut_text(f"build_{build_state}: {detail}" if build_state in {"failed", "cancelled"} else detail, _MAX_ERROR_MESSAGE)
        has_good = isinstance(record.get("last_good_pdf"), dict)
        record["pdf_stale"], record["stale_reason"] = has_good, (stale_reason if has_good else None)

    record["last_build"] = {
        "build_id": build_id, "root": root, "engine": engine, "state": build_state,
        "recorded_at": recorded_at, "recorded_at_ns": recorded_at_ns, "stale_reason": stale_reason, "errors": errors,
    }
    return _write_prism_state(state, record)


def prism_status(project: NotebookProject, state: Path, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return current Local Prism status (passive read; does not create state files)."""
    _ = params
    record = _read_prism_state(project, state)
    last_good, last_build = record.get("last_good_pdf"), record.get("last_build")
    pdf_available = synctex_available = source_changed = False
    if isinstance(last_good, dict):
        pdf_raw, pdf_sha = last_good.get("pdf_path"), last_good.get("pdf_sha256")
        if isinstance(pdf_raw, str) and _is_regular(Path(pdf_raw)):
            with contextlib.suppress(PaperError):
                pdf_available = _paper.digest(_read_regular_bounded(Path(pdf_raw), _MAX_ZIP_ARCHIVE, "PDF")) == pdf_sha
        synctex_available = isinstance(last_good.get("synctex_path"), str) and _is_regular(Path(last_good["synctex_path"]))
        source_changed = _inputs_changed(project, last_good.get("inputs"))

    pdf_stale = bool(record.get("pdf_stale")) or (isinstance(last_good, dict) and source_changed)
    stale_reason = record.get("stale_reason") or ("source_changed" if pdf_stale and source_changed else None)
    compiler_errors = list(last_build.get("errors", [])) if isinstance(last_build, dict) and last_build.get("state") != "succeeded" else []
    return {
        "schema": PRISM_SCHEMA, "project_id": record["project_id"], "has_pdf": isinstance(last_good, dict),
        "pdf_available": pdf_available, "pdf_stale": pdf_stale, "stale_reason": stale_reason,
        "synctex_available": synctex_available, "last_good_pdf": last_good, "last_build": last_build,
        "compiler_errors": compiler_errors, "last_import": record.get("last_import"),
    }
