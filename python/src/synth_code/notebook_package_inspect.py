"""Passive pre-import portable research package verifier and safety inspector (§14 Journey F)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import zipfile
from bisect import bisect_right
from itertools import accumulate
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_package import _path, revision_digest
from .notebook_path_scrub import machine_paths, readings
from .notebook_project import NotebookProject, _open_root

__all__ = ["MAX_BYTES", "MAX_FILES", "PackageInspectError", "inspect_package", "inspect_portable_package"]

MAX_FILES = LIMITS.notebook_package_inspect_max_files
MAX_BYTES = LIMITS.notebook_package_inspect_max_bytes
MAX_MANIFEST_BYTES = LIMITS.notebook_package_inspect_max_manifest_bytes
MAX_DEPTH = LIMITS.notebook_package_inspect_max_depth
SCHEMA_VERSION = 1

_DIGEST_RE = re.compile(r"[a-f0-9]{64}")
_TEXT_SUFFIXES = frozenset({
    ".txt", ".md", ".json", ".csv", ".tsv", ".tex", ".bib", ".lean",
    ".py", ".ipynb", ".toml", ".yaml", ".yml", ".svg", ".html", ".log",
})
_FIGURE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".svg", ".eps"})
_FORBIDDEN_MANIFEST_KEYS = frozenset({
    "execution_permissions", "auto_run", "auto_execute", "execute_on_open",
    "execute_on_import", "live_grants", "shell_escape", "run_on_open",
})
_AUTOEXEC_META_KEYS = ("auto_run", "auto_execute", "autorun", "execute_on_open", "execute_on_import")
_LEAK_RULES: tuple[tuple[str, str, re.Pattern[bytes]], ...] = (
    ("unix_users_path", "path", re.compile(rb"(?i)/users/[^\s\"'<>|]{1,120}")),
    ("unix_home_path", "path", re.compile(rb"(?i)/home/[^\s\"'<>|]{1,120}")),
    ("macos_volumes_path", "path", re.compile(rb"(?i)/volumes/[^\s\"'<>|]{1,120}")),
    ("private_var_path", "path", re.compile(rb"(?i)/private/var/[^\s\"'<>|]{1,120}")),
    ("var_folders_path", "path", re.compile(rb"(?i)/var/folders/[^\s\"'<>|]{1,120}")),
    ("file_uri", "path", re.compile(rb"(?i)file:///[^\s\"'<>|]{1,120}")),
    ("bearer_token", "secret", re.compile(rb"(?i)\bbearer[ \t]+[A-Za-z0-9._~+/=-]{8,}")),
    ("private_key", "secret", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("api_key_token", "secret", re.compile(
        rb"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16}|fixture-private-[A-Za-z0-9_-]+)"
    )),
    ("credential_assignment", "secret", re.compile(
        rb"(?i)\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|client[_-]?secret|password)"
        rb"\s*[\"']?\s*[:=]\s*[\"']?[^\s,\"'}]{6,}"
    )),
)
_TEX_AUTOEXEC_RE = re.compile(rb"(?i)(?:\\write18\b|%[ \t]*![ \t]*tex[^\n]*shell-escape)")
_PDF_ACTIVE_RE = re.compile(rb"/(?:JavaScript|JS|Launch|OpenAction)\b")


class PackageInspectError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise PackageInspectError("duplicate_json_key", key)
        out[key] = value
    return out


def _is_traversal_path(raw: str) -> bool:
    if not isinstance(raw, str) or not raw or "\0" in raw or raw.startswith(("/", "\\")) or "\\" in raw:
        return True
    parts = raw.split("/")
    return len(parts) > MAX_DEPTH or any(p in ("", ".", "..") for p in parts)


def _scan_leaks(path: str, data: bytes) -> list[dict[str, Any]]:
    if Path(path.lower()).suffix not in _TEXT_SUFFIXES and path != "manifest.json":
        return []
    findings: dict[tuple[int, str], dict[str, Any]] = {}
    for text in readings(data):
        lines = text.splitlines(keepends=True)
        line_starts = list(accumulate(map(len, lines), initial=0))
        # A formula may run over several lines, so Windows paths are read from the whole text; in latin-1 a character is a byte.
        places: dict[int, tuple[str, str, bytes]] = {}
        for place in machine_paths(text.decode("latin-1")):
            places.setdefault(bisect_right(line_starts, place.start), (place.kind.value, "path", text[place.start:place.end]))
        for lineno, line_bytes in enumerate(lines, start=1):
            found = [(rule, severity, match[0]) for rule, severity, pattern in _LEAK_RULES if (match := pattern.search(line_bytes))]
            for rule_name, severity, leaked in (*found, *([places[lineno]] if lineno in places else ())):
                excerpt = "[redacted]" if severity == "secret" else cut_text(leaked.decode("utf-8", errors="replace"), LIMITS.notebook_package_leak_chars)
                findings.setdefault((lineno, rule_name), {"path": path, "line": lineno, "rule": rule_name, "severity": severity, "excerpt": excerpt})
                if len(findings) >= 64:
                    return list(findings.values())
    return sorted(findings.values(), key=lambda finding: finding["line"])


def _scan_auto_exec(path: str, data: bytes) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    suffix = Path(path.lower()).suffix
    if suffix == ".ipynb":
        try:
            nb = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return [{"path": path, "code": "invalid_notebook_json"}]
        if isinstance(nb, dict):
            meta = nb.get("metadata") if isinstance(nb.get("metadata"), dict) else {}
            findings.extend({"path": path, "code": f"notebook_{k}"} for k in _AUTOEXEC_META_KEYS if meta.get(k))
            for idx, cell in enumerate(nb.get("cells", []) if isinstance(nb.get("cells"), list) else []):
                cmeta = cell.get("metadata") if isinstance(cell, dict) and isinstance(cell.get("metadata"), dict) else {}
                if any(cmeta.get(k) for k in (*_AUTOEXEC_META_KEYS, "init_cell")):
                    findings.append({"path": path, "code": f"cell_{idx}_auto_exec"})
    elif suffix == ".tex" and _TEX_AUTOEXEC_RE.search(data):
        findings.append({"path": path, "code": "tex_shell_escape_or_write18"})
    elif suffix == ".pdf" and _PDF_ACTIVE_RE.search(data):
        findings.append({"path": path, "code": "pdf_active_action"})
    elif suffix == ".json" and path != "manifest.json":
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            findings.extend({"path": path, "code": f"json_{k}"} for k in _AUTOEXEC_META_KEYS if parsed.get(k) is True)
    return findings


def _add_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _read_regular_fd(dir_fd: int, name: str, cap: int) -> tuple[bytes | None, str | None]:
    """Read regular non-symlink, single-link file under dir_fd up to cap bytes."""
    try:
        ffd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        with os.fdopen(ffd, "rb") as stream:
            finfo = os.fstat(stream.fileno())
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                return None, "unsafe"
            if finfo.st_size > cap:
                return None, "limit"
            data = stream.read(cap + 1)
            return (None, "limit") if len(data) > cap else (data, None)
    except OSError:
        return None, "unsafe"


def _collect_directory_fd(root_fd: int, expected_revision: str | None) -> tuple[Any, ...]:
    """Validate manifest first, then walk directory strictly with O_NOFOLLOW."""
    symlinks, unsafe, traversals, limits = [], [], [], []
    raw_manifest: bytes | None = None
    try:
        mst = os.lstat("manifest.json", dir_fd=root_fd)
    except FileNotFoundError:
        mst = None
    except OSError:
        mst = None
        unsafe.append("manifest.json")
    if mst is not None:
        if stat.S_ISLNK(mst.st_mode):
            symlinks.append("manifest.json")
        elif not stat.S_ISREG(mst.st_mode) or mst.st_nlink != 1:
            unsafe.append("manifest.json")
        else:
            raw_manifest, err = _read_regular_fd(root_fd, "manifest.json", MAX_MANIFEST_BYTES)
            if err == "limit":
                return None, True, ["manifest_too_large"], False, None, [], {}, symlinks, unsafe, [], []
            if err == "unsafe":
                unsafe.append("manifest.json")
    manifest, m_errors, digest_ok, exp_match, auto_exec = _parse_manifest(raw_manifest, expected_revision)
    if manifest is None or not digest_ok:
        return manifest, raw_manifest is not None, m_errors, digest_ok, exp_match, auto_exec, {}, symlinks, unsafe, [], []

    files: dict[str, bytes] = {"manifest.json": raw_manifest} if raw_manifest is not None else {}
    total_entries, total_bytes = 1, len(raw_manifest) if raw_manifest is not None else 0

    def visit(dir_fd: int, prefix: str, depth: int) -> None:
        nonlocal total_entries, total_bytes
        if depth > MAX_DEPTH:
            _add_unique(limits, "max_depth_exceeded")
            return
        with os.scandir(dir_fd) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                rel = prefix + entry.name
                if rel == "manifest.json":
                    continue
                total_entries += 1
                if total_entries > MAX_FILES:
                    _add_unique(limits, "max_files_exceeded")
                    return
                try:
                    st = os.lstat(entry.name, dir_fd=dir_fd)
                except OSError:
                    unsafe.append(rel)
                    continue
                if stat.S_ISLNK(st.st_mode):
                    symlinks.append(rel)
                elif stat.S_ISDIR(st.st_mode):
                    try:
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
                    except OSError:
                        unsafe.append(rel)
                        continue
                    try:
                        visit(child, rel + "/", depth + 1)
                    finally:
                        os.close(child)
                elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    unsafe.append(rel)
                else:
                    data, err = _read_regular_fd(dir_fd, entry.name, MAX_BYTES - total_bytes)
                    if err == "limit":
                        _add_unique(limits, "max_bytes_exceeded")
                    elif err == "unsafe" or data is None:
                        unsafe.append(rel)
                    else:
                        total_bytes += len(data)
                        files[rel] = data

    visit(root_fd, "", 0)
    return manifest, True, m_errors, digest_ok, exp_match, auto_exec, files, symlinks, unsafe, traversals, limits


def _collect_zip_fd(zip_fd: int, expected_revision: str | None) -> tuple[Any, ...]:
    """Inspect portable .zip in memory; refuse without extracting payloads when manifest invalid."""
    files, symlinks, unsafe, traversals, limits = {}, [], [], [], []
    zip_cap = MAX_BYTES + 2 * 1024 * 1024
    with os.fdopen(zip_fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None, False, ["missing_manifest"], False, None, [], files, symlinks, ["<root>"], traversals, limits
        if info.st_size > zip_cap or len(raw := stream.read(zip_cap + 1)) > zip_cap:
            return None, False, ["missing_manifest"], False, None, [], files, symlinks, unsafe, traversals, ["max_bytes_exceeded"]
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > MAX_FILES:
                _add_unique(limits, "max_files_exceeded")
                members = members[:MAX_FILES]
            safe_members, manifest_item, seen_lower = [], None, set()
            for item in members:
                name, mode = item.filename, item.external_attr >> 16
                if stat.S_ISLNK(mode):
                    symlinks.append(name)
                elif item.is_dir():
                    continue
                elif stat.S_IFMT(mode) not in (0, stat.S_IFREG) or (item.flag_bits & 1) or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or name.casefold() in seen_lower:
                    unsafe.append(name)
                elif _is_traversal_path(name):
                    traversals.append(name)
                else:
                    seen_lower.add(name.casefold())
                    if name == "manifest.json":
                        manifest_item = item
                    else:
                        safe_members.append(item)
            raw_manifest: bytes | None = None
            if manifest_item is not None:
                if manifest_item.file_size > MAX_MANIFEST_BYTES:
                    return None, True, ["manifest_too_large"], False, None, [], files, symlinks, unsafe, traversals, limits
                with archive.open(manifest_item) as mstream:
                    raw_manifest = mstream.read(MAX_MANIFEST_BYTES + 1)
                if len(raw_manifest) > MAX_MANIFEST_BYTES or len(raw_manifest) != manifest_item.file_size:
                    return None, True, ["manifest_too_large"], False, None, [], files, symlinks, unsafe, traversals, limits
            manifest, m_errors, digest_ok, exp_match, auto_exec = _parse_manifest(raw_manifest, expected_revision)
            if manifest is None or not digest_ok:
                return manifest, raw_manifest is not None, m_errors, digest_ok, exp_match, auto_exec, {}, symlinks, unsafe, traversals, limits
            total_bytes = len(raw_manifest) if raw_manifest is not None else 0
            if raw_manifest is not None:
                files["manifest.json"] = raw_manifest
            for item in safe_members:
                if item.file_size > MAX_BYTES or total_bytes + item.file_size > MAX_BYTES:
                    _add_unique(limits, "max_bytes_exceeded")
                    continue
                with archive.open(item) as stream:
                    content = stream.read(MAX_BYTES - total_bytes + 1)
                if len(content) > MAX_BYTES - total_bytes or len(content) != item.file_size:
                    _add_unique(limits, "max_bytes_exceeded")
                    continue
                total_bytes += len(content)
                files[item.filename] = content
            return manifest, True, m_errors, digest_ok, exp_match, auto_exec, files, symlinks, unsafe, traversals, limits
    except (zipfile.BadZipFile, RuntimeError):
        return None, False, ["missing_manifest"], False, None, [], files, symlinks, ["<invalid_zip>"], traversals, limits


def _summarize_contents(manifest: dict[str, Any] | None, files: dict[str, bytes]) -> dict[str, int]:
    questions = evidence = lean_receipts = figures = manuscripts = 0
    claims = len(manifest["claims"]) if isinstance(manifest, dict) and isinstance(manifest.get("claims"), list) else 0
    if graph_raw := files.get("notebook/graph.json"):
        try:
            graph_obj = json.loads(graph_raw.decode("utf-8"))
            for page in graph_obj.get("pages", []) if isinstance(graph_obj, dict) else []:
                for blk in page.get("blocks", []) if isinstance(page, dict) else []:
                    meta = blk.get("metadata") if isinstance(blk, dict) else None
                    if isinstance(meta, str) and meta:
                        try:
                            meta = json.loads(meta)
                        except ValueError:
                            meta = None
                    if isinstance(meta, dict) and isinstance(meta.get("question"), dict):
                        questions += 1
        except (UnicodeDecodeError, ValueError):
            pass

    for rpath in (p for p in files if p.endswith(".receipt.json")):
        evidence += 1
        try:
            rec = json.loads(files[rpath].decode("utf-8"))
            if isinstance(rec, dict) and (rec.get("historical_check") or rec.get("kind") == "formal"):
                lean_receipts += 1
        except (UnicodeDecodeError, ValueError):
            pass

    if isinstance(manifest, dict):
        if evidence == 0 and isinstance(manifest.get("claims"), list):
            ev_ids: set[str] = set()
            for claim in manifest["claims"]:
                if isinstance(claim, dict):
                    if claim.get("status") == "checker_receipt":
                        lean_receipts += 1
                    ev_ids.update(e for e in claim.get("required_evidence", []) if isinstance(e, str))
            evidence = len(ev_ids)
        for art in manifest.get("artifacts", []) if isinstance(manifest.get("artifacts"), list) else []:
            if not isinstance(art, dict) or not isinstance(art.get("path"), str):
                continue
            p = art["path"].lower()
            suf = Path(p).suffix
            if suf in _FIGURE_SUFFIXES or (suf == ".pdf" and ("figure" in p or "plot" in p or "fig" in Path(p).stem)):
                figures += 1
            elif suf in (".tex", ".pdf"):
                manuscripts += 1
    return {
        "questions_count": questions, "claims_count": claims, "evidence_count": evidence,
        "lean_receipts_count": lean_receipts, "figures_count": figures, "manuscripts_count": manuscripts,
    }


def _parse_manifest(
    raw: bytes | None, expected_revision: str | None
) -> tuple[dict[str, Any] | None, list[str], bool, bool | None, list[dict[str, str]]]:
    errors: list[str] = []
    auto_exec: list[dict[str, str]] = []
    digest_ok = False
    exp_match: bool | None = None
    if raw is None:
        return None, ["missing_manifest"], False, None, []
    if len(raw) > MAX_MANIFEST_BYTES:
        return None, ["manifest_too_large"], False, None, []
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError, PackageInspectError):
        return None, ["invalid_manifest_json"], False, None, []
    if not isinstance(parsed, dict):
        return None, ["manifest_not_object"], False, None, []
    if type(parsed.get("schema_version")) is not int or parsed.get("schema_version") != SCHEMA_VERSION:
        errors.append("unsupported_schema_version")
    for key in sorted(_FORBIDDEN_MANIFEST_KEYS & set(parsed.keys())):
        auto_exec.append({"path": "manifest.json", "code": f"manifest_{key}"})
    rev = parsed.get("revision")
    if isinstance(rev, str) and _DIGEST_RE.fullmatch(rev):
        try:
            digest_ok = revision_digest(parsed) == rev
        except ValueError:
            digest_ok = False
    if not digest_ok:
        errors.append("manifest_revision_mismatch")
    if expected_revision is not None:
        exp_match = rev == expected_revision
        if not exp_match:
            errors.append("expected_revision_mismatch")
    return parsed, errors, digest_ok, exp_match, auto_exec


def _validate_expected_revision(expected_revision: str | None) -> None:
    if expected_revision is not None and (
        not isinstance(expected_revision, str) or not _DIGEST_RE.fullmatch(expected_revision)
    ):
        raise PackageInspectError("invalid_expected_revision", "64-hex SHA-256 required")


def _build_report(source_kind: str, collected: tuple[Any, ...]) -> dict[str, Any]:
    (
        manifest, manifest_present, manifest_errors, manifest_digest_valid, expected_match,
        auto_exec_findings, files, symlinks, unsafe, traversals, limits,
    ) = collected
    verified_files, missing_files, undeclared_files = [], [], []
    corrupt_files: list[dict[str, str]] = []
    leak_findings: list[dict[str, Any]] = []
    declared_paths: set[str] = {"manifest.json"}
    if manifest is not None and manifest_digest_valid:
        if isinstance(manifest.get("artifacts"), list):
            for art in manifest["artifacts"]:
                if not isinstance(art, dict):
                    manifest_errors.append("invalid_artifact_entry")
                    continue
                apath, asha = art.get("path"), art.get("sha256")
                if not isinstance(apath, str) or _is_traversal_path(apath):
                    traversals.append(str(apath))
                    continue
                try:
                    _path(apath)
                except ValueError:
                    traversals.append(apath)
                    continue
                declared_paths.add(apath)
                if apath not in files:
                    missing_files.append(apath)
                    continue
                actual = hashlib.sha256(files[apath]).hexdigest()
                if not isinstance(asha, str) or not _DIGEST_RE.fullmatch(asha) or actual != asha:
                    corrupt_files.append({"path": apath, "expected_sha256": str(asha or ""), "actual_sha256": actual})
                else:
                    verified_files.append(apath)
        else:
            manifest_errors.append("missing_artifacts_list")
        for rel in sorted(files):
            if rel not in declared_paths:
                undeclared_files.append(rel)
            leak_findings.extend(_scan_leaks(rel, files[rel]))
            auto_exec_findings.extend(_scan_auto_exec(rel, files[rel]))

    privacy_clean, auto_exec_safe = not leak_findings, not auto_exec_findings
    has_secret = any(item["severity"] == "secret" for item in leak_findings)
    refusal_reasons = [*manifest_errors, *limits, *(
        code for cond, code in (
            (corrupt_files, "corrupt_files"), (missing_files, "missing_files"),
            (symlinks, "symlinks_present"), (traversals, "path_traversal_detected"),
            (unsafe, "unsafe_entries"), (not auto_exec_safe, "auto_exec_detected"),
            (has_secret, "secret_leak_detected"),
        ) if cond
    )]
    warning_reasons = [
        code for cond, code in (
            (undeclared_files, "undeclared_files"),
            (not privacy_clean and not has_secret, "machine_path_leak"),
        ) if cond
    ]
    verdict = "refused" if refusal_reasons else "warnings" if warning_reasons else "verified"
    m = manifest if isinstance(manifest, dict) else {}
    return {
        "mode": "read_only_pre_import", "source_kind": source_kind, "verdict": verdict,
        "refusal_reasons": refusal_reasons, "warning_reasons": warning_reasons,
        "manifest": {
            "present": bool(manifest_present), "digest_valid": manifest_digest_valid,
            "expected_revision_match": expected_match, "project_id": m.get("project_id"),
            "revision": m.get("revision"), "parent_revision": m.get("parent_revision"),
            "authors": m.get("authors", []), "rights": m.get("rights", ""),
            "omissions_count": len(m["omissions"]) if isinstance(m.get("omissions"), list) else 0,
        },
        "integrity": {
            "declared_count": len(verified_files) + len(corrupt_files) + len(missing_files),
            "verified_count": len(verified_files), "verified_files": sorted(verified_files),
            "corrupt_files": corrupt_files, "missing_files": sorted(missing_files),
            "undeclared_files": sorted(undeclared_files),
        },
        "privacy_clean": privacy_clean, "leak_findings": leak_findings,
        "symlinks": sorted(symlinks), "path_traversals": sorted(traversals),
        "unsafe_entries": sorted(unsafe), "auto_exec_safe": auto_exec_safe,
        "auto_exec_findings": auto_exec_findings, "limit_errors": limits,
        **_summarize_contents(manifest if manifest_digest_valid else None, files),
    }


def _inspect_target(
    target: str | Path,
    *,
    dir_fd: int | None,
    expected_revision: str | None,
    raise_on_root_symlink: bool,
) -> dict[str, Any]:
    try:
        st = os.lstat(target, dir_fd=dir_fd)
    except FileNotFoundError as exc:
        raise PackageInspectError("source_not_found", str(exc.errno)) from exc
    except OSError as exc:
        raise PackageInspectError("package_io", f"stat refused ({exc.errno})") from exc
    is_zip_name = str(target).lower().endswith(".zip")
    if stat.S_ISLNK(st.st_mode):
        if raise_on_root_symlink:
            raise PackageInspectError("unsafe_path", "symlinked package target refused")
        kind = "zip" if is_zip_name else "directory"
        return _build_report(kind, (None, False, ["missing_manifest"], False, None, [], {}, ["<root>"], [], [], []))
    if stat.S_ISDIR(st.st_mode):
        try:
            dfd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError as exc:
            raise PackageInspectError("package_io", f"open refused ({exc.errno})") from exc
        try:
            return _build_report("directory", _collect_directory_fd(dfd, expected_revision))
        finally:
            os.close(dfd)
    if is_zip_name and stat.S_ISREG(st.st_mode):
        try:
            zfd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError as exc:
            raise PackageInspectError("package_io", f"open refused ({exc.errno})") from exc
        return _build_report("zip", _collect_zip_fd(zfd, expected_revision))
    raise PackageInspectError("unsupported_source_type", "expected directory or .zip archive")


def inspect_package(source: str | Path, *, expected_revision: str | None = None) -> dict[str, Any]:
    """Passively inspect a portable package directory or .zip before importing."""
    if not isinstance(source, (str, Path)) or not str(source).strip() or "\0" in str(source):
        raise PackageInspectError("invalid_source", "non-empty package path required")
    _validate_expected_revision(expected_revision)
    return _inspect_target(Path(source), dir_fd=None, expected_revision=expected_revision, raise_on_root_symlink=False)


def inspect_portable_package(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Studio RPC wrapper confined strictly to project-relative packages with O_NOFOLLOW."""
    del owner
    raw = params.get("source") if "source" in params else params.get("path")
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise PackageInspectError("invalid_source", "package path required")
    rel = raw.strip()
    expected_revision = params.get("expected_revision")
    _validate_expected_revision(expected_revision)
    if rel.startswith(("/", "\\", "~")) or Path(rel).is_absolute() or _is_traversal_path(rel):
        raise PackageInspectError("unsafe_path", "project-relative package path required")
    parts = rel.split("/")
    with _open_root(project.root) as root_fd:
        cur_fd, owned_fds = root_fd, []
        try:
            for seg in parts[:-1]:
                try:
                    nxt = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                except FileNotFoundError as exc:
                    raise PackageInspectError("source_not_found", "missing parent") from exc
                except OSError as exc:
                    raise PackageInspectError("unsafe_path", "symlinked or non-directory parent refused") from exc
                owned_fds.append(nxt)
                cur_fd = nxt
            return _inspect_target(
                parts[-1], dir_fd=cur_fd, expected_revision=expected_revision, raise_on_root_symlink=True
            )
        finally:
            for fd in reversed(owned_fds):
                os.close(fd)
