"""Passive local Jupyter (.ipynb nbformat 4.5) import and privacy-checked export."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from contextlib import closing
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import notebook_experiment_dag as dag_mod
from . import notebook_experiment_widgets as widget_mod
from . import notebook_project as nb_project
from . import notebook_review as review
from .credential_files import credential_file
from .limits import LIMITS
from .notebook_ipynb_notes import note_blocks, note_runs
from .notebook_limited import cut_lines, cut_text
from .notebook_outline import block_metadata
from .notebook_path_scrub import json_passages, machine_paths, without_machine_paths, without_paths
from .notebook_policy import _read_input
from .notebook_policy_run import DispatchJournal
from .notebook_project import Block, NotebookProject, Page, new_id
from .notebook_python_env import RecordedEnvironment
from .redact import Masked
from .secret_fields import field_secrets

__all__ = (
    "IpynbError",
    "IpynbErrorCode",
    "export_ipynb",
    "handle",
    "import_ipynb",
)

_IPYNB_MAX_BYTES = LIMITS.notebook_ipynb_ipynb_max_bytes
_MAX_CELLS = LIMITS.notebook_ipynb_max_cells
_MAX_OUTPUTS_PER_CELL = LIMITS.notebook_ipynb_max_outputs_per_cell
_MAX_OUTPUT_BYTES_PER_CELL = LIMITS.notebook_ipynb_max_output_bytes_per_cell
_MAX_BLOCK_META_BYTES = LIMITS.notebook_ipynb_max_block_meta_bytes
_SAFE_CELL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MACHINE_PREFIX = r"/(?:users|home|volumes|private/var|var/folders)/|(?<![\w.-])/(?:private/)?tmp/"
_MACHINE_PATH_RE = re.compile(rf"(?:{_MACHINE_PREFIX}|file:///)", re.IGNORECASE)
_SCRUB_PATH_RE = re.compile(rf"(?:{_MACHINE_PREFIX})[^\s'\"<>]+", re.IGNORECASE)
_LOCAL_PATH = "<local-path>"
_RETAINED_MIME_TEXT = ("text/plain", "text/markdown", "application/json")
_RETAINED_MIME_IMAGE = ("image/png", "image/jpeg")


class IpynbErrorCode(StrEnum):
    INVALID = "invalid_ipynb"
    UNSAFE_PATH = "unsafe_ipynb_path"
    LIMIT = "ipynb_limit_exceeded"
    PRIVACY = "ipynb_privacy_leak"
    CONFLICT = "ipynb_conflict"


class IpynbError(ValueError):
    """Typed refusal for passive .ipynb import or nbformat 4.5 export."""

    def __init__(self, code: IpynbErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _join_source(raw: Any) -> str:
    if isinstance(raw, str):
        text = raw
    elif isinstance(raw, list) and all(isinstance(line, str) for line in raw):
        text = "".join(raw)
    else:
        raise IpynbError(IpynbErrorCode.INVALID, "cell source must be string or list of strings")
    if "\x00" in text:
        raise IpynbError(IpynbErrorCode.INVALID, "cell source contains null byte")
    return text


def _split_source(text: str) -> list[str]:
    if not text:
        return []
    return text.splitlines(keepends=True)


def _ipynb_parts(relative: str) -> tuple[str, ...]:
    if (
        not isinstance(relative, str)
        or not 1 <= len(relative) <= LIMITS.notebook_relative_path_chars_max
        or relative.startswith("/")
        or any(ch in relative for ch in "\\:\x00")
    ):
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "expected canonical project-relative .ipynb path")
    parts = tuple(relative.split("/"))
    if (
        len(parts) > 32
        or any(not part or part.startswith(".") for part in parts)
        or Path(parts[-1]).suffix.lower() != ".ipynb"
    ):
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "expected project-relative .ipynb file")
    return parts


def _read_ipynb_bytes(source: Path | str | bytes, project_root: Path | None) -> tuple[bytes, str]:
    if isinstance(source, bytes):
        if len(source) > _IPYNB_MAX_BYTES:
            raise IpynbError(IpynbErrorCode.LIMIT, ".ipynb exceeds size limit")
        return source, "imported.ipynb"
    if not isinstance(source, (str, os.PathLike)):
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "expected .ipynb path or bytes")
    raw_path = os.fspath(source)
    if not isinstance(raw_path, str):
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "expected text path for .ipynb")
    if project_root is not None:
        if isinstance(source, os.PathLike) and Path(raw_path).is_absolute():
            try:
                rel_path = Path(raw_path).relative_to(project_root).as_posix()
            except ValueError as exc:
                raise IpynbError(IpynbErrorCode.UNSAFE_PATH, ".ipynb path outside project_root") from exc
        else:
            rel_path = Path(raw_path).as_posix() if isinstance(source, os.PathLike) else raw_path
        parts = _ipynb_parts(rel_path)
        try:
            with review._directory(project_root, parts[:-1]) as directory:
                data, _ = review._read(directory, parts[-1], maximum=_IPYNB_MAX_BYTES)
        except (review.ReviewError, OSError) as exc:
            raise IpynbError(IpynbErrorCode.UNSAFE_PATH, f"cannot read .ipynb: {exc}") from exc
        return data, parts[-1]
    path = Path(raw_path)
    if ".." in path.parts or path.suffix.lower() != ".ipynb":
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "source must have canonical .ipynb extension")
    if credential_file(raw_path) is not None:
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "a notebook never reads a credential file")
    if "\x00" in raw_path:
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "null byte in .ipynb path")
    try:
        parts = [p for p in path.parts if p not in ("", ".")]
        if path.is_absolute():
            cur_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
            walk_parts = parts[1:] if parts and parts[0] == "/" else parts
        else:
            cur_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
            walk_parts = parts
        if not walk_parts:
            os.close(cur_fd)
            raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "empty .ipynb path")
        try:
            for comp in walk_parts[:-1]:
                nxt = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                os.close(cur_fd)
                cur_fd = nxt
            fd = os.open(walk_parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur_fd)
        finally:
            os.close(cur_fd)
    except IpynbError:
        raise
    except OSError as exc:
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, f"cannot open .ipynb: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode):
            raise IpynbError(IpynbErrorCode.UNSAFE_PATH, ".ipynb source must be a regular file")
        if meta.st_size > _IPYNB_MAX_BYTES:
            raise IpynbError(IpynbErrorCode.LIMIT, ".ipynb exceeds size limit")
        data = stream.read(_IPYNB_MAX_BYTES + 1)
    if len(data) > _IPYNB_MAX_BYTES:
        raise IpynbError(IpynbErrorCode.LIMIT, ".ipynb exceeds size limit")
    return data, path.name


def _normalize_output(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        raise IpynbError(IpynbErrorCode.INVALID, "cell output must be an object")
    otype = raw.get("output_type")
    if otype == "stream":
        name = raw.get("name", "stdout")
        if name not in {"stdout", "stderr"}:
            raise IpynbError(IpynbErrorCode.INVALID, f"unknown stream name: {name}")
        return {
            "output_type": "stream",
            "name": name,
            "text": _join_source(raw.get("text", "")),
            "passive_imported": True,
        }
    if otype in {"execute_result", "display_data"}:
        raw_data = raw.get("data", {})
        if not isinstance(raw_data, Mapping):
            raise IpynbError(IpynbErrorCode.INVALID, "output data must be an object")
        retained: dict[str, Any] = {}
        for mime in _RETAINED_MIME_TEXT:
            if mime in raw_data:
                val = raw_data[mime]
                retained[mime] = val if mime == "application/json" else _join_source(val)
        for mime in _RETAINED_MIME_IMAGE:
            if mime in raw_data:
                img_b64 = _join_source(raw_data[mime])
                try:
                    base64.b64decode("".join(img_b64.split()), validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise IpynbError(IpynbErrorCode.INVALID, f"invalid base64 for {mime}") from exc
                retained[mime] = img_b64
        item: dict[str, Any] = {
            "output_type": otype,
            "data": retained,
            "passive_imported": True,
        }
        if otype == "execute_result":
            ec = raw.get("execution_count")
            if ec is not None and type(ec) is not int:
                raise IpynbError(IpynbErrorCode.INVALID, "invalid output execution_count")
            item["execution_count"] = ec
        return item
    if otype == "error":
        tb = raw.get("traceback", [])
        if not isinstance(tb, list) or not all(isinstance(line, str) for line in tb):
            raise IpynbError(IpynbErrorCode.INVALID, "invalid error traceback")
        return {
            "output_type": "error",
            "ename": cut_text(str(raw.get("ename", "Error")), LIMITS.notebook_ipynb_error_name_chars),
            "evalue": cut_text(str(raw.get("evalue", "")), LIMITS.notebook_ipynb_error_text_chars),
            "traceback": cut_lines(tb, LIMITS.notebook_ipynb_error_lines),
            "passive_imported": True,
        }
    raise IpynbError(IpynbErrorCode.INVALID, f"unsupported output_type: {otype}")


def _assert_no_nul(value: Any, context: str) -> None:
    stack: list[Any] = [value]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if "\x00" in cur:
                raise IpynbError(IpynbErrorCode.INVALID, f"{context} contains null byte")
        elif isinstance(cur, Mapping):
            for k, v in cur.items():
                if isinstance(k, str) and "\x00" in k:
                    raise IpynbError(IpynbErrorCode.INVALID, f"{context} contains null byte")
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)


def _validate_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 64:
        raise IpynbError(IpynbErrorCode.INVALID, "cell metadata tags must be a bounded list of strings")
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or len(item) > 128 or "\x00" in item:
            raise IpynbError(IpynbErrorCode.INVALID, "cell metadata tags must be bounded strings without null bytes")
        cleaned.append(item)
    return cleaned


def _make_cell_id(raw_id: Any, index: int, src_sha: str, used: set[str]) -> str:
    candidate = raw_id if isinstance(raw_id, str) and _SAFE_CELL_ID.fullmatch(raw_id) else f"cell-{index}-{src_sha[:8]}"
    while candidate in used:
        candidate = f"cell-{index}-{len(used)}-{src_sha[:6]}"
    used.add(candidate)
    return candidate


def import_ipynb(
    path_or_bytes: Path | str | bytes, *, project_root: Path | None = None
) -> dict[str, Any]:
    """Passively parse a Jupyter .ipynb (nbformat 4.x) without executing any cell."""
    raw, label = _read_ipynb_bytes(path_or_bytes, project_root)
    source_sha256 = _sha256(raw)
    if b"\x00" in raw:
        raise IpynbError(IpynbErrorCode.INVALID, ".ipynb contains null byte")
    try:
        doc = nb_project._loads_strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, nb_project.ProjectError, ValueError, RecursionError) as exc:
        raise IpynbError(IpynbErrorCode.INVALID, f"malformed .ipynb JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise IpynbError(IpynbErrorCode.INVALID, ".ipynb root must be a JSON object")
    _assert_no_nul(doc, ".ipynb")
    if doc.get("nbformat") != 4:
        raise IpynbError(IpynbErrorCode.INVALID, "only nbformat 4.x notebooks are supported")
    minor = doc.get("nbformat_minor")
    if type(minor) is not int or not 0 <= minor <= 9:
        raise IpynbError(IpynbErrorCode.INVALID, "invalid nbformat_minor version")
    raw_cells = doc.get("cells")
    if not isinstance(raw_cells, list) or len(raw_cells) > _MAX_CELLS:
        raise IpynbError(IpynbErrorCode.LIMIT, f".ipynb cell count must be 0..{_MAX_CELLS}")
    nb_meta = doc.get("metadata")
    if not isinstance(nb_meta, dict):
        raise IpynbError(IpynbErrorCode.INVALID, ".ipynb metadata must be a JSON object")

    used_ids: set[str] = set()
    cells: list[dict[str, Any]] = []
    markdown_blocks: list[dict[str, Any]] = []
    code_cells: list[dict[str, Any]] = []
    total_outputs = 0

    for idx, raw_cell in enumerate(raw_cells):
        if not isinstance(raw_cell, dict):
            raise IpynbError(IpynbErrorCode.INVALID, f"cell {idx} must be an object")
        ctype = raw_cell.get("cell_type")
        if ctype not in {"markdown", "code", "raw"}:
            raise IpynbError(IpynbErrorCode.INVALID, f"unsupported cell_type: {ctype}")
        src = _join_source(raw_cell.get("source", ""))
        src_sha = _sha256(src.encode("utf-8"))
        orig_id = raw_cell.get("id")
        cid = _make_cell_id(orig_id, idx, src_sha, used_ids)
        cmeta = raw_cell.get("metadata", {})
        if not isinstance(cmeta, dict):
            raise IpynbError(IpynbErrorCode.INVALID, f"cell {idx} metadata must be an object")
        provenance = {
            "source_format": "ipynb",
            "nbformat": f"4.{minor}",
            "notebook_sha256": source_sha256,
            "original_cell_id": orig_id if isinstance(orig_id, str) else None,
            "cell_index": idx,
            "source_sha256": src_sha,
        }
        tags = _validate_tags(cmeta.get("tags"))
        if ctype in {"markdown", "raw"}:
            block_entry = {
                "kind": ctype,
                "cell_id": cid,
                "index": idx,
                "text": src,
                "source_sha256": src_sha,
                "tags": tags,
                "provenance": provenance,
            }
            cells.append(block_entry)
            markdown_blocks.append(block_entry)
            continue

        ec = raw_cell.get("execution_count")
        if ec is not None and type(ec) is not int:
            raise IpynbError(IpynbErrorCode.INVALID, f"cell {idx} invalid execution_count")
        raw_outputs = raw_cell.get("outputs", [])
        if not isinstance(raw_outputs, list) or len(raw_outputs) > _MAX_OUTPUTS_PER_CELL:
            raise IpynbError(IpynbErrorCode.LIMIT, f"cell {idx} output count exceeds limit")
        outputs: list[dict[str, Any]] = []
        cell_out_bytes = 0
        for raw_out in raw_outputs:
            norm = _normalize_output(raw_out)
            if norm is not None:
                cell_out_bytes += len(_canonical_json(norm))
                if cell_out_bytes > _MAX_OUTPUT_BYTES_PER_CELL:
                    raise IpynbError(IpynbErrorCode.LIMIT, f"cell {idx} outputs exceed size limit")
                outputs.append(norm)
        total_outputs += len(outputs)
        try:
            sym = dag_mod.extract_cell_symbols(src)
            symbols_info: dict[str, Any] = {
                "ast_valid": True,
                "syntax_error": None,
                "defined_vars": list(sym.defined_vars),
                "referenced_vars": list(sym.referenced_vars),
                "referenced_params": list(sym.referenced_params),
                "reads_parameters_file": sym.reads_parameters_file,
            }
        except dag_mod.DagError as exc:
            symbols_info = {
                "ast_valid": False,
                "syntax_error": exc.detail,
                "defined_vars": [],
                "referenced_vars": [],
                "referenced_params": [],
                "reads_parameters_file": False,
            }
        code_entry = {
            "kind": "code",
            "cell_id": cid,
            "index": idx,
            "source": src,
            "source_sha256": src_sha,
            "approved": False,
            "execution_state": "unapproved_imported",
            "execution_count": ec,
            "tags": tags,
            "symbols": symbols_info,
            "outputs": outputs,
            "provenance": {
                **provenance,
                "output_count": len(outputs),
                "unverified_imported_output": True,
            },
        }
        cells.append(code_entry)
        code_cells.append(code_entry)

    title = Path(label).stem or "Imported notebook"
    synth_meta = nb_meta.get("synth_code") if isinstance(nb_meta.get("synth_code"), dict) else None
    return {
        "schema": "synth.ipynb-import.v1",
        "nbformat": 4,
        "nbformat_minor": minor,
        "source_name": label,
        "source_sha256": source_sha256,
        "executed": False,
        "title": title,
        "kernelspec": nb_meta.get("kernelspec") if isinstance(nb_meta.get("kernelspec"), dict) else None,
        "synth_code_metadata": synth_meta,
        "cells": cells,
        "markdown_blocks": markdown_blocks,
        "code_cells": code_cells,
        "counts": {
            "total": len(cells),
            "markdown": sum(1 for c in cells if c["kind"] == "markdown"),
            "code": len(code_cells),
            "raw": sum(1 for c in cells if c["kind"] == "raw"),
            "outputs": total_outputs,
        },
    }


def _scrub_machine_paths(text: str) -> str:
    home = os.environ.get("HOME", "").strip()
    cleaned = without_machine_paths(without_paths(text, _SCRUB_PATH_RE, _LOCAL_PATH), _LOCAL_PATH)
    if len(home) >= 4:
        cleaned = re.sub(re.escape(home), _LOCAL_PATH, cleaned, flags=re.IGNORECASE)
    return cleaned


def _scan_text_for_secrets(text: str) -> None:
    if not text:
        return
    found = Masked(text).hide_shapes("[redacted:{}]")
    if found:
        kind = next(iter(found))
        raise IpynbError(IpynbErrorCode.PRIVACY, f"exported .ipynb contains secret ({kind})")
    if (first := next(field_secrets(text), None)) is not None:
        raise IpynbError(IpynbErrorCode.PRIVACY, f"exported .ipynb contains secret assignment ({first.name})")


def _assert_no_secrets(serialized: str) -> None:
    """Scan exported cell source, outputs, tracebacks, parameters, and all JSON passages for secrets."""
    doc = json.loads(serialized)
    for text in json_passages(serialized):
        _scan_text_for_secrets(text)
    if isinstance(doc, Mapping):
        synth_meta = (doc.get("metadata") or {}).get("synth_code") if isinstance(doc.get("metadata"), Mapping) else None
        if isinstance(synth_meta, Mapping) and isinstance(synth_meta.get("parameters"), Mapping):
            _scan_text_for_secrets(json.dumps(synth_meta["parameters"], indent=2, sort_keys=True))
        for cell in doc.get("cells") or ():
            if not isinstance(cell, Mapping):
                continue
            raw_src = cell.get("source")
            if isinstance(raw_src, list) and all(isinstance(x, str) for x in raw_src):
                _scan_text_for_secrets("".join(raw_src))
            elif isinstance(raw_src, str):
                _scan_text_for_secrets(raw_src)
            for out in cell.get("outputs") or ():
                if not isinstance(out, Mapping):
                    continue
                otype = out.get("output_type")
                if otype == "stream":
                    raw_t = out.get("text")
                    if isinstance(raw_t, list) and all(isinstance(x, str) for x in raw_t):
                        _scan_text_for_secrets("".join(raw_t))
                    elif isinstance(raw_t, str):
                        _scan_text_for_secrets(raw_t)
                elif otype == "error":
                    _scan_text_for_secrets(str(out.get("ename") or ""))
                    _scan_text_for_secrets(str(out.get("evalue") or ""))
                    tb = out.get("traceback")
                    if isinstance(tb, list) and all(isinstance(x, str) for x in tb):
                        _scan_text_for_secrets("\n".join(tb))
                elif otype in {"execute_result", "display_data"} and isinstance(out.get("data"), Mapping):
                    for mime, val in out["data"].items():
                        if mime == "application/json":
                            _scan_text_for_secrets(json.dumps(val, indent=2, sort_keys=True))
                        elif isinstance(val, list) and all(isinstance(x, str) for x in val):
                            _scan_text_for_secrets("".join(val))
                        elif isinstance(val, str):
                            _scan_text_for_secrets(val)


def _assert_no_machine_paths(serialized: str) -> None:
    """Refuse a JSON document that names a place on this Mac or contains secrets. JSON writes a letter as `\\u6587`, so its texts are read decoded."""
    home = os.environ.get("HOME", "").strip().casefold()
    for text in json_passages(serialized):
        found = _MACHINE_PATH_RE.search(text)
        if found or (place := next(machine_paths(text), None)):
            what = f"machine path prefix: {found[0]}" if found else f"machine path: {place.kind}"
            raise IpynbError(IpynbErrorCode.PRIVACY, f"exported .ipynb contains {what}")
        if len(home) >= 4 and home in text.casefold():
            raise IpynbError(IpynbErrorCode.PRIVACY, "exported .ipynb contains local HOME path")
    _assert_no_secrets(serialized)


def _export_output_from_passive(out: Mapping[str, Any]) -> dict[str, Any]:
    otype = out["output_type"]
    if otype == "stream":
        return {
            "output_type": "stream",
            "name": out.get("name", "stdout"),
            "text": _split_source(_scrub_machine_paths(str(out.get("text", "")))),
        }
    if otype in {"execute_result", "display_data"}:
        allowed_mimes = set(_RETAINED_MIME_TEXT) | set(_RETAINED_MIME_IMAGE)
        data: dict[str, Any] = {}
        for mime, val in (out.get("data") or {}).items():
            if mime not in allowed_mimes:
                continue
            if mime in {"text/plain", "text/markdown"} and isinstance(val, str):
                data[mime] = _split_source(_scrub_machine_paths(val))
            else:
                data[mime] = val
        item: dict[str, Any] = {"output_type": otype, "data": data, "metadata": {}}
        if otype == "execute_result":
            item["execution_count"] = out.get("execution_count")
        return item
    return {
        "output_type": "error",
        "ename": str(out.get("ename", "Error")),
        "evalue": _scrub_machine_paths(str(out.get("evalue", ""))),
        "traceback": [_scrub_machine_paths(str(line)) for line in (out.get("traceback") or [])],
    }


def export_ipynb(
    project: NotebookProject,
    page_or_experiment: str | Mapping[str, Any] | None = None,
    *,
    owner: Path | None = None,
) -> dict[str, Any]:
    """Export notebook markdown blocks, parameters, cells, outputs, and provenance to nbformat 4.5."""
    snapshot = project.read()
    opts: dict[str, Any] = {}
    if isinstance(page_or_experiment, str):
        page_match = next(
            (p for p in snapshot.pages if p.id == page_or_experiment or p.title == page_or_experiment),
            None,
        )
        if page_match is not None:
            opts["page_id"] = page_match.id
        elif page_or_experiment.endswith(".py"):
            opts["code_paths"] = [page_or_experiment]
            opts["include_pages"] = False
        else:
            raise IpynbError(IpynbErrorCode.INVALID, f"unknown export target: {page_or_experiment}")
    elif isinstance(page_or_experiment, Mapping):
        opts = dict(page_or_experiment)
    elif page_or_experiment is not None:
        raise IpynbError(IpynbErrorCode.INVALID, "invalid export specification")

    selected_pages = list(snapshot.pages)
    if opts.get("include_pages") is False:
        selected_pages = []
    elif opts.get("page_id"):
        pid = opts["page_id"]
        selected_pages = [p for p in snapshot.pages if p.id == pid]
        if not selected_pages:
            raise IpynbError(IpynbErrorCode.INVALID, f"unknown page_id: {pid}")

    used_ids: set[str] = set()
    nb_cells: list[dict[str, Any]] = []
    dag_inputs: list[dict[str, Any]] = []
    exported_runs: list[dict[str, Any]] = []

    # 1. Optional parameters cell (tagged ["parameters"]) + widget specs
    params_path = opts.get("parameters_path")
    if params_path is None and (project.root / "parameters.json").is_file() and not (project.root / "parameters.json").is_symlink():
        params_path = "parameters.json"
    params_values: dict[str, Any] | None = None
    params_sha256: str | None = None
    widgets_payload: list[dict[str, Any]] = []
    if isinstance(params_path, str) and params_path:
        from . import notebook_experiment as exp

        p_info = exp._parameters(project, snapshot.project_id, "parameters_preview", {"parameters_path": params_path})
        params_values = p_info["parameters"]
        params_sha256 = p_info["sha256"]
        wspecs = widget_mod.load_widget_specs(project.root, params_path)
        widgets_payload = [w.to_dict() for w in widget_mod.parse_parameter_widgets(params_values, wspecs)]
        param_src = "PARAMETERS = " + json.dumps(params_values, indent=2, sort_keys=True, allow_nan=False) + "\n"
        cid = _make_cell_id("synth-parameters", 0, params_sha256, used_ids)
        nb_cells.append(
            {
                "id": cid,
                "cell_type": "code",
                "execution_count": None,
                "metadata": {
                    "tags": ["parameters"],
                    "synth_code": {
                        "kind": "parameters",
                        "parameters_path": params_path,
                        "sha256": params_sha256,
                        "widgets": widgets_payload,
                    },
                },
                "outputs": [],
                "source": _split_source(param_src),
            }
        )

    # 2. Notebook markdown blocks (and any passively imported code blocks in exact order)
    for page in selected_pages:
        if len(selected_pages) > 1 or page.title:
            hdr_sha = _sha256(page.title.encode("utf-8"))
            nb_cells.append(
                {
                    "id": _make_cell_id(f"page-{page.id[:32]}", len(nb_cells), hdr_sha, used_ids),
                    "cell_type": "markdown",
                    "metadata": {"synth_code": {"kind": "page_heading", "page_id": page.id}},
                    "source": _split_source(f"# {_scrub_machine_paths(page.title)}\n"),
                }
            )
        for run in note_runs(page.blocks):
            block = run[0]
            bmeta = block_metadata(block)
            ipynb_cell = bmeta.get("ipynb_cell")
            if isinstance(ipynb_cell, dict) and ipynb_cell.get("kind") == "code":
                src = str(ipynb_cell.get("source", block.text))
                src_sha = _sha256(src.encode("utf-8"))
                cid = _make_cell_id(ipynb_cell.get("cell_id") or block.id, len(nb_cells), src_sha, used_ids)
                outs = [_export_output_from_passive(o) for o in (ipynb_cell.get("outputs") or []) if isinstance(o, Mapping)]
                nb_cells.append(
                    {
                        "id": cid,
                        "cell_type": "code",
                        "execution_count": ipynb_cell.get("execution_count"),
                        "metadata": {
                            "tags": list(ipynb_cell.get("tags") or []),
                            "synth_code": {
                                "kind": "imported_code_cell",
                                "block_id": block.id,
                                "approved": bool(ipynb_cell.get("approved", False)),
                                "source_sha256": src_sha,
                            },
                        },
                        "outputs": outs,
                        "source": _split_source(src),
                    }
                )
                dag_inputs.append({"cell_id": cid, "source": src})
                continue
            text = _scrub_machine_paths("".join(part.text for part in run))
            bsha = _sha256(text.encode("utf-8"))
            cid = _make_cell_id(block.id, len(nb_cells), bsha, used_ids)
            nb_cells.append(
                {
                    "id": cid,
                    "cell_type": "markdown",
                    "metadata": {
                        "synth_code": {
                            "kind": "block",
                            "page_id": page.id,
                            "block_id": block.id,
                            "references": [reference for part in run for reference in part.references],
                        }
                    },
                    "source": _split_source(text),
                }
            )

    # 3. Experiment Python cells + retained journal outputs (if owner provided)
    latest_by_code: dict[str, dict[str, Any]] = {}
    language_release = sys.version_info[:2]
    if owner is not None:
        from . import notebook_experiment as exp

        environment = exp.cell_environment(project, owner)
        if environment is not None:
            language_release = environment.release
        journal = DispatchJournal(owner, project_root=project.root)
        with closing(exp._connect(owner)) as conn:
            action_ids = opts.get("action_ids")
            if isinstance(action_ids, list) and action_ids:
                query_ids = [exp._action(aid) for aid in action_ids]
            else:
                rows = conn.execute(
                    "SELECT action FROM runs WHERE project=? ORDER BY rowid DESC LIMIT 64",
                    (snapshot.project_id,),
                ).fetchall()
                query_ids = [r["action"] for r in rows]
            for aid in query_ids:
                outcome = journal.inspect(snapshot.project_id, aid)
                if outcome is None:
                    continue
                rep = exp._report(project, conn, outcome)
                cpath = rep["request"].get("code_path")
                if isinstance(cpath, str) and cpath not in latest_by_code:
                    latest_by_code[cpath] = rep

    code_paths = opts.get("code_paths")
    if code_paths is None:
        from . import notebook_files as files

        code_paths = [p for p in files.inventory(project)[0] if p.endswith(".py")]
    if not isinstance(code_paths, list):
        raise IpynbError(IpynbErrorCode.INVALID, "code_paths must be a list")

    exec_counter = 0
    for cpath in code_paths:
        if not isinstance(cpath, str):
            raise IpynbError(IpynbErrorCode.INVALID, "code_paths entries must be strings")
        src = _read_input(project.root, cpath).decode("utf-8")
        src_sha = _sha256(src.encode("utf-8"))
        cid = _make_cell_id(re.sub(r"[^A-Za-z0-9_-]+", "-", cpath)[:64], len(nb_cells), src_sha, used_ids)
        rep = latest_by_code.get(cpath)
        outputs: list[dict[str, Any]] = []
        cell_meta: dict[str, Any] = {
            "kind": "experiment_cell",
            "code_path": cpath,
            "source_sha256": src_sha,
            "approved": rep is not None,
        }
        exec_count: int | None = None
        if rep is not None:
            exec_counter += 1
            exec_count = exec_counter
            stdout_clean = _scrub_machine_paths(rep.get("stdout") or "")
            if stdout_clean:
                outputs.append({"output_type": "stream", "name": "stdout", "text": _split_source(stdout_clean)})
            run_receipt = {
                "action_id": rep["action_id"],
                "code_path": cpath,
                "status": rep["status"],
                "stale": bool(rep["stale"]),
                "execution_digest": rep["request"]["execution_digest"],
                "output_digest": rep["output_digest"],
                "inputs": [
                    {"relative_path": pin["relative_path"], "sha256": pin["sha256"]}
                    for pin in rep["request"]["inputs"]
                ],
                "elapsed_seconds": rep["elapsed_seconds"],
                "seed": rep["seed"],
                "environment": RecordedEnvironment.from_metadata(rep["request"]["environment"]).to_public(),
                "output_files": rep["output_files"],
            }
            cell_meta.update(run_receipt)
            exported_runs.append(run_receipt)
        nb_cells.append(
            {
                "id": cid,
                "cell_type": "code",
                "execution_count": exec_count,
                "metadata": {"synth_code": cell_meta},
                "outputs": outputs,
                "source": _split_source(src),
            }
        )
        dag_inputs.append({"cell_id": cid, "source": src, "code_path": cpath, "parameters_path": params_path})

    dag_summary: dict[str, Any] | None = None
    if opts.get("include_dag", True) and dag_inputs:
        try:
            dag_summary = dag_mod.build_cell_dag(dag_inputs)
        except dag_mod.DagError as exc:
            dag_summary = {"error": str(exc.code), "detail": exc.detail, "cycle": list(exc.cycle)}

    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {
                "name": "python",
                "version": "{}.{}".format(*language_release),
            },
            "synth_code": {
                "schema": "synth.ipynb-export.v1",
                "project_id": snapshot.project_id,
                "project_title": _scrub_machine_paths(snapshot.title),
                "project_revision": snapshot.revision,
                "page_ids": [p.id for p in selected_pages],
                "parameters_path": params_path,
                "parameters": params_values,
                "parameters_sha256": params_sha256,
                "widgets": widgets_payload,
                "dag": dag_summary,
                "runs": exported_runs,
            },
        },
        "cells": nb_cells,
    }
    serialized = json.dumps(notebook, indent=2, sort_keys=True, allow_nan=False) + "\n"
    _assert_no_machine_paths(serialized)
    return notebook


def _write_new_file(root: Path, parts: tuple[str, ...], data: bytes) -> None:
    try:
        with review._directory(root, parts[:-1]) as directory:
            tmp = f".ipynb-{uuid4().hex}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(tmp, parts[-1], src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError as exc:
                    raise IpynbError(IpynbErrorCode.CONFLICT, "output file already exists") from exc
            finally:
                os.unlink(tmp, dir_fd=directory)
                os.fsync(directory)
    except IpynbError:
        raise
    except (review.ReviewError, OSError) as exc:
        raise IpynbError(IpynbErrorCode.UNSAFE_PATH, f"cannot write export file: {exc}") from exc


def _build_import_blocks(parsed: dict[str, Any]) -> tuple[Block, ...]:
    blocks: list[Block] = []
    for cell in parsed["cells"]:
        if cell["kind"] in {"markdown", "raw"}:
            blocks.extend(note_blocks(cell["text"], cell["kind"], cell["provenance"]))
            continue
        compact_meta: dict[str, Any] = {
            "ipynb_cell": {
                "kind": "code", "cell_id": cell["cell_id"], "index": cell["index"],
                "approved": False, "execution_state": "unapproved_imported",
                "execution_count": cell["execution_count"], "source": cell["source"],
                "source_sha256": cell["source_sha256"], "tags": cell["tags"],
                "symbols": cell["symbols"], "outputs": cell["outputs"], "provenance": cell["provenance"],
            }
        }
        encoded = _canonical_json(compact_meta).decode("utf-8")
        if len(encoded) > _MAX_BLOCK_META_BYTES:
            # Retain output metadata/count if raw base64 payloads exceed per-block metadata limit.
            compact_meta["ipynb_cell"]["outputs"] = [
                {"output_type": o["output_type"], "passive_imported": True, "truncated": True}
                for o in cell["outputs"]
            ]
            encoded = _canonical_json(compact_meta).decode("utf-8")
            if len(encoded) > _MAX_BLOCK_META_BYTES:
                raise IpynbError(IpynbErrorCode.LIMIT, f"code cell {cell['cell_id']} exceeds block metadata limit")
        preview_line = cut_text(cell["source"].splitlines()[0], LIMITS.notebook_title_chars) if cell["source"].strip() else "(empty code cell)"
        blocks.append(Block(id=new_id(), text=f"[Unapproved cell · {cell['cell_id']}] {preview_line}", metadata=encoded))
    return tuple(blocks)


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Handle passive .ipynb import preview/apply and nbformat 4.5 export RPC actions."""
    if action in {"ipynb_import_preview", "ipynb_import_apply"}:
        snapshot = project.read()
        source_path = params.get("source_path")
        raw_content = params.get("content")
        if source_path is not None and raw_content is not None:
            raise IpynbError(IpynbErrorCode.INVALID, "specify either source_path or content")
        if source_path is not None:
            if not isinstance(source_path, str):
                raise IpynbError(IpynbErrorCode.UNSAFE_PATH, "source_path must be a string")
            parsed = import_ipynb(source_path, project_root=project.root)
        elif isinstance(raw_content, str):
            parsed = import_ipynb(raw_content.encode("utf-8"))
        else:
            raise IpynbError(IpynbErrorCode.INVALID, "source_path or content is required")
        page_title = params.get("page_title") or parsed["title"]
        if not isinstance(page_title, str) or not page_title.strip() or len(page_title) > 256:
            raise IpynbError(IpynbErrorCode.INVALID, "invalid page_title")
        basis = {
            "project_id": snapshot.project_id, "project_revision": snapshot.revision,
            "source_sha256": parsed["source_sha256"], "page_title": page_title.strip(),
            "cell_count": parsed["counts"]["total"],
        }
        approval_digest = _sha256(_canonical_json(basis))
        if action == "ipynb_import_preview":
            return {
                "approval_digest": approval_digest, "expected_project_revision": snapshot.revision,
                "page_title": page_title.strip(), "parsed": parsed,
            }
        if params.get("expected_project_revision") != snapshot.revision:
            raise IpynbError(IpynbErrorCode.CONFLICT, "project revision changed since import preview")
        if params.get("approval_digest") != approval_digest:
            raise IpynbError(IpynbErrorCode.INVALID, "review current import approval digest")
        new_page = Page(id=new_id(), title=page_title.strip(), blocks=_build_import_blocks(parsed))
        saved = project.save(snapshot.revision, title=snapshot.title, pages=(*snapshot.pages, new_page))
        return {
            "page_id": new_page.id, "page_title": new_page.title, "project_revision": saved.revision,
            "executed": False, "counts": parsed["counts"], "source_sha256": parsed["source_sha256"],
        }

    if action == "ipynb_export":
        notebook = export_ipynb(project, params, owner=owner)
        content = json.dumps(notebook, indent=2, sort_keys=True, allow_nan=False) + "\n"
        _assert_no_machine_paths(content)
        raw = content.encode("utf-8")
        output_path = params.get("output_path")
        written_path: str | None = None
        if output_path is not None and output_path != "":
            _write_new_file(project.root, _ipynb_parts(output_path), raw)
            written_path = output_path
        return {
            "nbformat": 4, "nbformat_minor": 5, "sha256": _sha256(raw),
            "cell_count": len(notebook["cells"]), "output_path": written_path,
            "notebook": notebook, "content": content,
        }

    raise IpynbError(IpynbErrorCode.INVALID, f"unknown ipynb action: {action}")
