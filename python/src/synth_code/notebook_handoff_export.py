"""Privacy/media screening, graph restoration, package inspection and derivative creation for Notebook handoff."""

from __future__ import annotations

import base64
import ctypes
import errno
import hashlib
import json
import os
import re
import struct
import sys
import tempfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import notebook_receipts
from .limits import LIMITS
from .limits_python import LIMITS as PY_LIMITS
from .notebook_conjecture import validate_notes
from .notebook_handoff_archive import (
    archive_bytes,
    extract_archive,
    publish_bytes,
    read_selected,
)
from .notebook_outline import _depths
from .notebook_package import ARTIFACT_BYTES_MAX, PACKAGE_BYTES_MAX, _path
from .notebook_path_scrub import machine_paths, readings
from .notebook_project import Block, NotebookProject, Page, _decode, _payload
from .notebook_view_freeze import opened_views

__all__ = (
    "_GRAPH", "_ID", "_MACHINE", "_MARKDOWN", "_PDF_METADATA", "_PROVENANCE",
    "_QUESTION_CORE", "_QUESTION_EXTRA", "_RESERVED", "_SCOPE", "_SECRET",
    "_SHA", "_TEXT_SUFFIXES", "HandoffError", "_artifact", "_derive", "_digest",
    "_inspect", "_install_directory", "_json", "_load", "_materialize", "_pages",
    "_privacy_issues", "_question_fields", "_restore_pages", "_safe_pdf",
    "_safe_png", "_scope_digest", "_token",
)

_GRAPH = "notebook/graph.json"
_MARKDOWN = "notebook/notes.md"
_PROVENANCE = "notebook/provenance.json"
_RESERVED = {"manifest.json", _GRAPH, _MARKDOWN, _PROVENANCE}
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
_SHA = re.compile(r"[0-9a-f]{64}")
_SECRET = re.compile(
    rb"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:api[_-]?key|access[_-]?token|"
    rb"password|client[_-]?secret|authorization)\s*[\"']?\s*[:=]\s*[\"']?[^\s,\"'}]{4,}|"
    rb"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{12,}|fixture-private-[A-Za-z0-9_-]+))"
)
_MACHINE = re.compile(
    rb"(?i)(?:/(?:Users|home|private|tmp|var|etc|Volumes)/|file://)"
)
_PDF_METADATA = re.compile(
    rb"/(?:Author|Creator|Producer|Title|Subject|Keywords|Metadata|Info|EmbeddedFiles|"
    rb"Filespec|JavaScript|JS|Launch|ObjStm|OpenAction)\b"
)
_TEXT_SUFFIXES = {
    ".txt", ".md", ".json", ".csv", ".tsv", ".tex", ".bib", ".lean",
    ".py", ".ipynb", ".toml", ".yaml", ".yml", ".svg", ".html", ".log",
}
_QUESTION_CORE = ("assumptions", "change_conditions")
_QUESTION_EXTRA = ("subquestions", "possible_answers", "contrary_evidence")
_SCOPE = ("scope", "quantifiers", "definitions", "obligations")


class HandoffError(ValueError):
    pass


def _json(data: Any) -> bytes:
    return json.dumps(
        data, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _token(token: Any) -> str:
    if not isinstance(token, str) or not _ID.fullmatch(token):
        raise HandoffError("invalid preview token")
    return token


def _question_fields(value: dict) -> dict:
    if not isinstance(value, dict) or value.get("status", "open") not in ("open", "closed"):
        raise HandoffError("invalid question status")
    result = {"status": value.get("status", "open"), "attachments": []}
    for name in (*_QUESTION_CORE, *_QUESTION_EXTRA):
        rows = value.get(name, [])
        if (
            not isinstance(rows, list)
            or len(rows) > 64
            or any(not isinstance(row, str) or len(row) > 4096 or "\0" in row for row in rows)
        ):
            raise HandoffError("invalid question details")
        result[name] = rows
    return result


def _scope_digest(metadata: dict) -> str:
    # Only assumptions and the mathematical domain affect correspondence.
    # A private sketch and a changed paragraph order never enter this digest.
    scope = {}
    if assumptions := metadata.get("question", {}).get("assumptions"):
        scope["assumptions"] = assumptions
    for key in ("scope", "definitions", "quantifiers"):
        if value := metadata.get("proof_notes", {}).get(key):
            scope[key] = value
    return _digest(_json(scope))


def _privacy_issues(path: str, data: bytes) -> list[dict]:
    findings = []
    lower = path.lower()
    suffix = Path(lower).suffix
    if (
        any(
            component in ("cache", "caches", "logs", "node_modules", "credentials", "secrets")
            for component in lower.split("/")
        )
        or suffix == ".log"
    ):
        findings.append("private_cache_log_or_credentials")
    texts = readings(data)
    if any(map(_SECRET.search, (*texts, path.encode()))):
        findings.append("credential_marker")
    if any(_MACHINE.search(text) or any(machine_paths(text.decode("latin-1"))) for text in texts):
        findings.append("machine_path")
    if suffix == ".pdf":
        if not _safe_pdf(data):
            findings.append("pdf_metadata_or_active_content")
    elif suffix == ".png":
        if not _safe_png(data):
            findings.append("png_metadata_or_invalid_image")
    elif suffix in _TEXT_SUFFIXES:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            findings.append("non_utf8_text")
    else:
        # Opaque formats need a safe static substitute before export. They can
        # otherwise hide arbitrary metadata, archives or attachments.
        findings.append("unreviewable_attachment")
    return [{"path": path, "code": finding} for finding in findings]


_PDF_ACTIVE = re.compile(rb"/(?:Encrypt|RichMedia|AcroForm|XFA|AA)\b")
_PDF_STREAM_RE = re.compile(rb"endstream\b|stream[ \t\f\x00]*(?:\r\n|\n|\r)")
_PDF_FLATE = re.compile(rb"\s*(?:/FlateDecode(?=[\s<>/])|\[\s*/FlateDecode\s*\])")
_PDF_NAME_ESCAPE_RE = re.compile(rb"#([0-9a-fA-F]{2})")
_PDF_EXPANDED_MAX = min(ARTIFACT_BYTES_MAX, LIMITS.notebook_pdf_max_bytes)
_FLATE_CHUNK_BYTES = PY_LIMITS.pdf_inflate_bytes


def _unescape_pdf_names(raw: bytes) -> bytes:
    return _PDF_NAME_ESCAPE_RE.sub(lambda match: bytes.fromhex(match.group(1).decode("ascii")), raw)


def _is_zlib_header(raw: bytes) -> bool:
    if len(raw) < 2:
        return False
    cmf, flg = raw[0], raw[1]
    return (cmf & 0x0F) == 0x08 and (cmf >> 4) <= 7 and ((cmf << 8) + flg) % 31 == 0


def _decompress_flate_bounded(content: bytes, limit: int) -> bytes | None:
    if limit < 0:
        return None
    decompressor = zlib.decompressobj()
    chunks: list[bytes] = []
    total = 0
    view = memoryview(content)
    try:
        for offset in range(0, len(view), _FLATE_CHUNK_BYTES):
            part: bytes | memoryview = view[offset : offset + _FLATE_CHUNK_BYTES]
            while part:
                remaining = limit - total
                step = min(remaining + 1, _FLATE_CHUNK_BYTES)
                out = decompressor.decompress(part, step)
                total += len(out)
                if total > limit:
                    return None
                if out:
                    chunks.append(out)
                if decompressor.eof:
                    return b"".join(chunks)
                part = decompressor.unconsumed_tail
        remaining = limit - total
        tail = decompressor.flush(remaining + 1)
        total += len(tail)
        if not decompressor.eof or total > limit:
            return None
        if tail:
            chunks.append(tail)
        return b"".join(chunks)
    except zlib.error:
        return None


def _strip_stream_eol(content: bytes) -> bytes:
    if content.endswith(b"\r\n"):
        return content[:-2]
    if content.endswith((b"\n", b"\r")):
        return content[:-1]
    return content


def _pdf_streams(data: bytes) -> Iterator[tuple[bytes, bool]]:
    """Pair delimiters in one pass. A decoy must never consume a later stream."""
    opening = None
    for token in _PDF_STREAM_RE.finditer(data):
        if token[0] != b"endstream":
            if opening is not None:
                raise ValueError("ambiguous PDF stream")
            opening = token
            continue
        if opening is None:
            raise ValueError("unmatched PDF stream end")
        start = opening.start()
        header_start = data.rfind(b"<<", max(0, start - 4096), start)
        header = _unescape_pdf_names(data[header_start if header_start >= 0 else max(0, start - 512):start])
        content = _strip_stream_eol(data[opening.end():token.start()])
        yield content, b"/FlateDecode" in header or _is_zlib_header(content)
        opening = None
    if opening is not None:
        raise ValueError("unterminated PDF stream")


def _safe_pdf(data: bytes) -> bool:
    # Conservative screening: reject opaque object streams, embedded files,
    # metadata and actions. A metadata-free static substitute can be selected.
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
        return False
    # PDF name escapes can encode metadata or action names.
    decoded = _unescape_pdf_names(data)
    if _PDF_METADATA.search(decoded) or _PDF_ACTIVE.search(decoded):
        return False
    if _SECRET.search(decoded) or _MACHINE.search(decoded):
        return False
    # Compressed PDF streams may contain content and metadata. Refuse unknown
    # filters rather than treat unchecked binary data as screened.
    if any(not _PDF_FLATE.match(decoded, key.end()) for key in re.finditer(rb"/Filter\b", decoded)):
        return False
    try:
        return _safe_pdf_streams(data)
    except ValueError:
        return False


def _safe_pdf_streams(data: bytes) -> bool:
    total_expanded = 0
    for content, is_flate in _pdf_streams(data):
        if len(content) > ARTIFACT_BYTES_MAX:
            return False
        if not is_flate:
            continue
        expanded = _decompress_flate_bounded(content, _PDF_EXPANDED_MAX - total_expanded)
        if expanded is None:
            return False
        total_expanded += len(expanded)
        expanded_decoded = _unescape_pdf_names(expanded)
        if (
            _PDF_METADATA.search(expanded_decoded)
            or _PDF_ACTIVE.search(expanded_decoded)
            or _SECRET.search(expanded)
            or _MACHINE.search(expanded)
            or any(machine_paths(expanded.decode("latin-1")))
        ):
            return False
    return True


def _safe_png(data: bytes) -> bool:
    # Metadata-bearing chunks (including compressed text and EXIF) must be
    # removed before selection. Pixel data itself still needs human review.
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    position = 8
    seen_header = False
    seen_data = False
    count = 0
    while position + 12 <= len(data):
        count += 1
        if count > 4096:
            return False
        length = struct.unpack_from(">I", data, position)[0]
        if length > len(data) - position - 12:
            return False
        kind = data[position + 4 : position + 8]
        end = position + 8 + length
        chunk = data[position + 4 : end]
        if zlib.crc32(chunk) != struct.unpack_from(">I", data, end)[0]:
            return False
        if kind == b"IHDR":
            if seen_header or position != 8 or length != 13:
                return False
            seen_header = True
        elif not seen_header:
            return False
        elif kind == b"IDAT":
            seen_data = True
        elif kind == b"IEND":
            return seen_data and length == 0 and end + 4 == len(data)
        elif kind not in (b"PLTE", b"tRNS"):
            return False
        position = end + 4
    return False


def _materialize(directory: Path, files: dict[str, bytes]) -> None:
    for path, contents in files.items():
        destination = directory / _path(path)
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with destination.open("xb") as stream:
            stream.write(contents)


def _artifact(manifest: dict, files: dict[str, bytes], path: str) -> dict:
    path = _path(path)
    if path not in files or not any(item["path"] == path for item in manifest["artifacts"]):
        raise HandoffError("artifact not in selected revision")
    data = files[path]
    return {
        "revision": manifest["revision"],
        "path": path,
        "sha256": _digest(data),
        "content_base64": base64.b64encode(data).decode("ascii"),
        "read_only": True,
    }


def _load(owner: Path, source: Path) -> tuple[dict, dict[str, bytes]]:
    with tempfile.TemporaryDirectory(prefix="handoff-open-", dir=owner) as temporary:
        files = extract_archive(source, Path(temporary))
    manifest = json.loads(files["manifest.json"])
    _pages(manifest, files)
    return manifest, files


def _inspect(
    owner: Path, source: Path, *, retain: bool, expected_revision: str | None = None
) -> dict:
    manifest, files = _load(owner, source)
    revision = manifest["revision"]
    if expected_revision is not None and revision != expected_revision:
        raise HandoffError("package changed since inspection")
    if retain:
        retained = owner / f"revision-{revision}.zip"
        if retained.exists():
            previous, _ = _load(owner, retained)
            if previous != manifest:
                raise HandoffError("retained revision differs")
        else:
            with tempfile.TemporaryDirectory(prefix="handoff-retain-", dir=owner) as temporary:
                archive = Path(temporary) / "revision.zip"
                archive_bytes(files, archive)
                publish_bytes(retained, read_selected(archive, PACKAGE_BYTES_MAX + 3 * 1024 * 1024))
    title, pages = _pages(manifest, files)
    return {
        "revision": revision,
        "manifest": manifest,
        "title": title,
        "pages": pages,
        "read_only": True,
        "retained": retain,
        "receipts": notebook_receipts.summaries(manifest, files),
        "views": opened_views(files),
        "files": [
            {"path": path, "sha256": _digest(data), "bytes": len(data)}
            for path, data in sorted(files.items())
        ],
    }


def _pages(manifest: dict, files: dict[str, bytes]) -> tuple[str, list]:
    if _GRAPH not in files:
        blocks = [
            {"id": claim["id"], "text": claim["statement"], "references": [], "metadata": {}}
            for claim in manifest["claims"]
        ]
        pages = [{"id": "imported-claims", "title": "Claims", "blocks": blocks}]
        _restore_pages(manifest["project_id"], "Imported research", pages)
        return "Imported research", pages
    try:
        graph = json.loads(files[_GRAPH])
        if graph.keys() != {"schema", "title", "pages", "source_project_revision"}:
            raise HandoffError("invalid graph fields")
        if graph["schema"] != "synth.notebook-handoff.v1":
            raise HandoffError("unsupported graph version")
        if not _SHA.fullmatch(graph["source_project_revision"]):
            raise HandoffError("invalid source project revision")
        _restore_pages(manifest["project_id"], graph["title"], graph["pages"])
        return graph["title"], graph["pages"]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HandoffError("invalid selected block graph") from exc


def _restore_pages(project_id: str, title: str, graph: list) -> tuple[Page, ...]:
    pages = []
    for raw in graph:
        if raw.keys() != {"id", "title", "blocks"}:
            raise HandoffError("unexpected page field")
        blocks = []
        for block in raw["blocks"]:
            if block.keys() != {"id", "text", "references", "metadata"}:
                raise HandoffError("unexpected block field")
            if not isinstance(block["metadata"], dict):
                raise HandoffError("invalid block metadata")
            metadata = dict(block["metadata"])
            if not metadata.keys() <= {"parent_id", "question", "notebook_links", "proof_notes"}:
                raise HandoffError("unexpected block metadata field")
            if (
                "question" in metadata
                and _question_fields(metadata["question"]) != metadata["question"]
            ):
                raise HandoffError("unexpected question metadata")
            if "proof_notes" in metadata:
                metadata["proof_notes"] = validate_notes(metadata["proof_notes"])
            if "notebook_links" in metadata:
                metadata["notebook_links"] = {
                    token: {"project_id": project_id, "target_id": target}
                    for token, target in metadata["notebook_links"].items()
                }
            blocks.append(
                Block(
                    block["id"], block["text"], tuple(block["references"]), _json(metadata).decode()
                )
            )
        pages.append(Page(raw["id"], raw["title"], tuple(blocks)))
    # Reuse the native project schema to reject duplicate or invalid IDs and
    # malformed references before any project mutation.
    decoded = _decode(_json(_payload(project_id, title, pages)))
    selected = {item.id for page in decoded.pages for item in (page, *page.blocks)}
    for page in decoded.pages:
        _depths(page.blocks)
        parents: set[str] = set()
        for block in page.blocks:
            metadata = json.loads(block.metadata)
            if metadata.get("parent_id") is not None and metadata["parent_id"] not in parents:
                raise HandoffError("unknown outline parent")
            parents.add(block.id)
            if any(
                binding["target_id"] not in selected
                for binding in metadata.get("notebook_links", {}).values()
            ):
                raise HandoffError("unknown link binding")
    return decoded.pages


def _install_directory(stage: Path, destination: Path) -> None:
    # Darwin's exclusive rename installs the whole directory atomically and
    # refuses an existing directory even if another process creates it first.
    if sys.platform != "darwin":
        raise HandoffError("exclusive directory install unavailable on this platform")
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    result = rename(os.fsencode(stage), os.fsencode(destination), 4)  # RENAME_EXCL
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code or errno.EIO, "exclusive directory install failed")


def _derive(owner: Path, params: dict) -> dict:
    if "source" in params:
        opened = _inspect(owner, Path(params["source"]), retain=True)
        revision = opened["revision"]
    else:
        revision = params.get("revision")
    if not isinstance(revision, str) or not _SHA.fullmatch(revision):
        raise HandoffError("invalid revision digest")
    manifest, files = _load(owner, owner / f"revision-{revision}.zip")
    title, graph = _pages(manifest, files)
    destination = Path(params["destination"])
    if not destination.is_absolute() or destination.parent.resolve() != destination.parent:
        raise HandoffError("destination must be absolute and free of symlinks")
    if destination.is_relative_to(owner) or destination.exists():
        raise HandoffError("derivative destination already exists or overlaps private state")
    # Build the derivative in a sibling owned stage. The selected directory is
    # created only after the package has been checked and its graph restored.
    with tempfile.TemporaryDirectory(
        prefix=".notebook-derive-", dir=destination.parent
    ) as temporary:
        stage = Path(temporary) / "project"
        project = NotebookProject.create(stage, params.get("title", title), new_directory=True)
        snapshot = project.read()
        pages = _restore_pages(snapshot.project_id, snapshot.title, graph)
        restored = project.save(snapshot.revision, title=snapshot.title, pages=pages)
        project.rebuild_index()
        for path, contents in files.items():
            if path in _RESERVED:
                continue
            target = stage / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(contents)
        provenance = manifest
        portable_provenance = stage / _PROVENANCE
        portable_provenance.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        portable_provenance.write_bytes(_json(provenance))
        provenance_path = owner / f"project-{restored.project_id}.json"
        publish_bytes(provenance_path, _json(provenance))
        try:
            _install_directory(stage, destination)
        except OSError as exc:
            provenance_path.unlink(missing_ok=True)
            raise HandoffError("derivative destination could not be created") from exc
    return {
        "project_path": str(destination),
        "project_id": restored.project_id,
        "project_revision": restored.revision,
        "parent_revision": revision,
        "authors": manifest["authors"],
        "original_manifest": manifest,
        "read_only": False,
    }
