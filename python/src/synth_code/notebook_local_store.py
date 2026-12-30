"""This Mac sensitive local store: explicit manifest, Local Fast FTS5 index, and Local Deep verifier.

Zero network calls. Points at ordinary project files (zero log duplication), enforces fail-closed
exclusions (secrets, credentials, .git, binaries, symlinks, traversal, size caps), supports instant
removal from the private 0700 SQLite index, and verifies Local Deep citations byte-for-byte.
"""

from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .credential_files import project_credential
from .limits import LIMITS
from .limits_python import LIMITS as PY_LIMITS
from .notebook_local_runtime import LocalRuntimeError, validate_loopback_url
from .notebook_lock import let_go
from .notebook_project import NotebookProject, ProjectError, _read, _write

__all__ = (
    "INDEX_FILE", "MANIFEST_FILE", "MAX_ENTRIES", "MAX_INDEX_FILE_BYTES", "MAX_QUOTE_BYTES",
    "MAX_SEARCH_LIMIT", "SCHEMA_VERSION", "SOURCE_KINDS", "LocalStoreError", "fast_search",
    "hard_exclusion_reason", "include_entry", "indexed_paths", "load_manifest", "rebuild_index",
    "remove_entry", "store_status", "verify_local_deep_answer",
)

MANIFEST_FILE, INDEX_FILE, SCHEMA_VERSION = "local-store.json", "local-store-index.sqlite", "synth.local-store.v1"
MAX_INDEX_FILE_BYTES = MAX_MANIFEST_BYTES = LIMITS.notebook_local_store_file_bytes_max
MAX_ENTRIES, MAX_SEARCH_LIMIT, MAX_QUOTE_BYTES = 2048, 100, 8192
MAX_META_LINES, MAX_LINE_CHARS, MAX_WALK_VISITS = 8, 240, 20000
SOURCE_KINDS = ("notebook", "chautauqua", "forge", "paper", "ledger", "other")

_OMIT_DIRS = frozenset({".git", "node_modules", "target", "__pycache__", ".venv", "venv", "build", "dist", "DerivedData"})
_KEY_EXTS = frozenset({".pem", ".key", ".p12", ".pfx", ".ppk", ".jks", ".keystore"})
_SECRET_NAMES = frozenset({".env", ".envrc", ".netrc", "_netrc", ".git-credentials", ".pgpass", ".pypirc", ".npmrc", ".dockercfg", ".modal.toml", ".vault-token"})
_SSH_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".pdf", ".zip", ".tar", ".gz",
    ".bz2", ".xz", ".7z", ".zst", ".wasm", ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a", ".pyc",
    ".pyo", ".class", ".jar", ".sqlite", ".sqlite3", ".db", ".parquet", ".feather", ".npy", ".npz",
    ".pt", ".pth", ".ckpt", ".safetensors", ".gguf", ".mp3", ".mp4", ".mov", ".wav", ".avi",
    ".woff", ".woff2", ".ttf", ".otf", ".dmg", ".pkg",
})
_CONDITION_RE = re.compile(
    r"\b(?:assumption|assumptions|hypothesis|hypotheses|condition|conditions|provided|requires|"
    r"regime|scope|caveat|assuming|given that|under)\b", re.IGNORECASE,
)
_ADVERSE_RE = re.compile(
    r"\b(?:adverse|counterexample|counter-example|fail|failed|failure|failures|loss|losses|regress|"
    r"regression|negative|refuted|falsified|disproved|breaks|broken|worse|degrad\w*|warning|sorry|"
    r"contradiction|rejected|limitation|limitations|violation|abstain\w*)\b", re.IGNORECASE,
)
_TOKEN_RE, _GLOB_CHARS = re.compile(r"[A-Za-z0-9_]+"), frozenset({"*", "?", "["})


class LocalStoreError(ValueError):
    """Fail-closed typed error for the This Mac sensitive local store."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _iso(ts: float | None = None) -> str:
    return (datetime.now(UTC) if ts is None else datetime.fromtimestamp(ts, tz=UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_roots(project: NotebookProject, owner: Path) -> tuple[Path, Path]:
    root = project.root
    if not root.is_absolute() or not owner.is_absolute() or root.resolve() != root or owner.resolve() != owner:
        raise LocalStoreError("unsafe_path", "absolute canonical paths required")
    if owner.is_relative_to(root) or root.is_relative_to(owner):
        raise LocalStoreError("owner_project_overlap", "owner directory overlaps project")
    try:
        info, root_info = owner.lstat(), root.lstat()
    except OSError as exc:
        raise LocalStoreError("unsafe_owner", "root or owner unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
        raise LocalStoreError("unsafe_owner", "owner directory must be private 0700")
    if not stat.S_ISDIR(root_info.st_mode):
        raise LocalStoreError("unsafe_path", "project root must be directory")
    return root, owner


def _check_path(raw: str, *, allow_glob: bool) -> str:
    if not isinstance(raw, str):
        raise LocalStoreError("invalid_path", "path must be string")
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 1024 or cleaned.startswith(("/", "~")) or any(c in cleaned for c in ("\\", "\x00", "\r", "\n")):
        raise LocalStoreError("path_traversal_refused", f"invalid relative path {raw!r}")
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise LocalStoreError("path_traversal_refused", f"traversal segment in {raw!r}")
    if not allow_glob and any(ch in cleaned for ch in _GLOB_CHARS):
        raise LocalStoreError("invalid_path", f"glob not permitted for literal path {raw!r}")
    return "/".join(parts)


def _is_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in _GLOB_CHARS)


def hard_exclusion_reason(root: Path, rel_path: str) -> str | None:
    """Return non-empty exclusion code if ``rel_path`` is strictly forbidden, else None."""
    lower_parts = [part.lower() for part in rel_path.split("/")]
    for seg in lower_parts:
        if seg == ".git":
            return "git_excluded"
        if seg in _SECRET_NAMES or seg.startswith(".env.") or seg.startswith(_SSH_PREFIXES) or any(w in seg for w in ("secret", "token", "credential")):
            return "secret_file_excluded"
    suffix = PurePosixPath(lower_parts[-1]).suffix
    if suffix in _KEY_EXTS or (not _is_glob(rel_path) and project_credential(root, rel_path) is not None):
        return "secret_file_excluded"
    return "binary_file_excluded" if suffix in _BINARY_EXTS else None


def _lstat_no_symlink(name: str, dir_fd: int, label: str) -> os.stat_result:
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError as exc:
        raise LocalStoreError("file_not_found", label) from exc
    except OSError as exc:
        raise LocalStoreError("file_unavailable", label) from exc
    if stat.S_ISLNK(st.st_mode):
        raise LocalStoreError("symlink_refused", f"symlink {label!r} refused")
    return st


def _open_no_follow_dir(root: Path, parts: Sequence[str]) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(root, flags)
    except OSError as exc:
        raise LocalStoreError("unsafe_path", "cannot open project root") from exc
    try:
        for part in parts:
            _lstat_no_symlink(part, fd, part)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise LocalStoreError("file_unavailable", part) from exc
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_allowed_file(root: Path, rel_path: str) -> tuple[bytes, str, float]:
    canonical = _check_path(rel_path, allow_glob=False)
    if reason := hard_exclusion_reason(root, canonical):
        raise LocalStoreError(reason, canonical)
    parts = canonical.split("/")
    dir_fd = _open_no_follow_dir(root, parts[:-1])
    try:
        _lstat_no_symlink(parts[-1], dir_fd, canonical)
        try:
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError as exc:
            raise LocalStoreError("file_unavailable", canonical) from exc
        with os.fdopen(file_fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise LocalStoreError("unsafe_file", canonical)
            if st.st_size > MAX_INDEX_FILE_BYTES or len(raw := stream.read(MAX_INDEX_FILE_BYTES + 1)) > MAX_INDEX_FILE_BYTES:
                raise LocalStoreError("file_too_large", canonical)
    finally:
        os.close(dir_fd)
    if b"\x00" in raw:
        raise LocalStoreError("binary_file_excluded", f"null bytes in {canonical!r}")
    try:
        return raw, raw.decode("utf-8"), float(st.st_mtime)
    except UnicodeDecodeError as exc:
        raise LocalStoreError("binary_file_excluded", f"non-UTF-8 bytes in {canonical!r}") from exc


def _classify_source_kind(rel_path: str) -> str:
    lower, suffix = rel_path.lower(), PurePosixPath(rel_path.lower()).suffix
    if suffix == ".lean" or "chautauqua" in lower:
        return "chautauqua"
    if suffix in {".tex", ".bib"} or "paper" in lower or "manuscript" in lower:
        return "paper"
    if suffix == ".ipynb" or any(t in lower for t in ("forge", "hillclimb", "rhodes", "experiment")):
        return "forge"
    if "ledger" in lower or suffix in {".jsonl", ".ndjson", ".csv", ".tsv", ".log"}:
        return "ledger"
    return "notebook" if (suffix in {".md", ".markdown", ".txt", ".rst"} or "notebook" in lower) else "other"


def _bounded_matches(lines: Sequence[str], pattern: re.Pattern[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        trimmed = line[:MAX_LINE_CHARS]
        if pattern.search(line) and trimmed not in out:
            out.append(trimmed)
            if len(out) >= MAX_META_LINES:
                break
    return out


def _extract_metadata(rel_path: str, text: str) -> tuple[str, str, list[str], list[str]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    claim = next((c[:MAX_LINE_CHARS] for ln in lines if (c := ln.lstrip("#>-* \t").strip()) and not set(c) <= {"-", "=", "_", "*"}), "")
    return _classify_source_kind(rel_path), claim, _bounded_matches(lines, _CONDITION_RE), _bounded_matches(lines, _ADVERSE_RE)


def _validate_manifest_shape(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA_VERSION or not isinstance(payload.get("projects"), dict):
        raise LocalStoreError("corrupt_manifest", "invalid manifest schema")
    for proj_id, entry in payload["projects"].items():
        if not isinstance(proj_id, str) or not isinstance(entry, dict) or any(
            not isinstance(entry.get(k), list) or not all(isinstance(x, str) for x in entry[k]) for k in ("include", "exclude")
        ):
            raise LocalStoreError("corrupt_manifest", "invalid project manifest entry")
    return payload


def _read_owner_json(dir_fd: int) -> dict[str, Any]:
    try:
        raw = _read(dir_fd, MANIFEST_FILE)
    except ProjectError as exc:
        if exc.code.value == "missing_project":
            return {"schema": SCHEMA_VERSION, "projects": {}}
        raise LocalStoreError("storage_error", MANIFEST_FILE) from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise LocalStoreError("manifest_too_large", MANIFEST_FILE)
    try:
        return _validate_manifest_shape(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalStoreError("corrupt_manifest", MANIFEST_FILE) from exc


def _write_manifest_verified(dir_fd: int, payload: dict[str, Any]) -> None:
    _validate_manifest_shape(payload)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise LocalStoreError("manifest_too_large", MANIFEST_FILE)
    try:
        _write(dir_fd, MANIFEST_FILE, encoded)
        persisted = _read(dir_fd, MANIFEST_FILE)
    except ProjectError as exc:
        raise LocalStoreError("storage_error", MANIFEST_FILE) from exc
    if hashlib.sha256(persisted).hexdigest() != hashlib.sha256(encoded).hexdigest():
        raise LocalStoreError("storage_error", "manifest readback digest mismatch")
    _validate_manifest_shape(json.loads(persisted.decode("utf-8")))


@contextmanager
def _owner_lock(owner: Path, *, exclusive: bool) -> Iterator[int]:
    fd = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fd
    finally:
        let_go(fd)


def _project_manifest(store: dict[str, Any], project_id: str) -> dict[str, Any]:
    e = store["projects"].get(project_id)
    return {"include": [], "exclude": [], "updated_at": None} if e is None else {"include": list(e["include"]), "exclude": list(e["exclude"]), "updated_at": e.get("updated_at")}


def load_manifest(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Read the explicit collection manifest for ``project`` from private 0700 storage."""
    _validate_roots(project, owner)
    pid = project.read().project_id
    with _owner_lock(owner, exclusive=False) as dir_fd:
        return _project_manifest(_read_owner_json(dir_fd), pid)


def _match_pattern(rel_path: str, pattern: str) -> bool:
    if pattern == rel_path or fnmatch.fnmatchcase(rel_path, pattern):
        return True
    if "**" in pattern:
        return PurePosixPath(rel_path).match(pattern) or ("**/" in pattern and _match_pattern(rel_path, pattern.replace("**/", "", 1)))
    return False


def _walk_project_files(root: Path) -> list[str]:
    found, visits = [], 0

    def visit(parts: tuple[str, ...]) -> None:
        nonlocal visits
        if len(parts) > 12 or visits >= MAX_WALK_VISITS or len(found) >= MAX_ENTRIES * 2:
            return
        dir_fd = _open_no_follow_dir(root, parts)
        try:
            with os.scandir(dir_fd) as entries:
                for entry in entries:
                    visits += 1
                    name = entry.name
                    if visits > MAX_WALK_VISITS:
                        return
                    if name in _OMIT_DIRS or "\\" in name or "\x00" in name or entry.is_symlink():
                        continue
                    rel = "/".join((*parts, name))
                    if entry.is_dir(follow_symlinks=False) and not name.startswith("."):
                        visit((*parts, name))
                    elif entry.is_file(follow_symlinks=False) and hard_exclusion_reason(root, rel) is None:
                        found.append(rel)
        finally:
            os.close(dir_fd)

    visit(())
    return sorted(found)


def _resolve_manifest_paths(root: Path, include: Sequence[str], exclude: Sequence[str]) -> list[str]:
    all_files = _walk_project_files(root) if any(_is_glob(item) for item in include) else []
    selected, seen = [], set()
    for item in include:
        for path in ([p for p in all_files if _match_pattern(p, item)] if _is_glob(item) else [item]):
            if path in seen or any(_match_pattern(path, ex) for ex in exclude) or hard_exclusion_reason(root, path) is not None:
                continue
            seen.add(path)
            selected.append(path)
            if len(selected) >= MAX_ENTRIES:
                return selected
    return selected


_VACUUM_FREELIST_THRESHOLD = PY_LIMITS.local_store_vacuum_pages


def _check_index_path(db_path: Path) -> None:
    if db_path.is_symlink():
        raise LocalStoreError("unsafe_owner", "index sqlite must not be symlink")


@contextmanager
def _read_index_db(owner: Path) -> Iterator[tuple[sqlite3.Connection, bool]]:
    db_path = owner / INDEX_FILE
    _check_index_path(db_path)
    uri = f"{db_path.absolute().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=LIMITS.notebook_database_wait_seconds)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            fts5 = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents_fts'"
            ).fetchone() is not None
            yield conn, fts5
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        corrupt = code in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT)
        raise LocalStoreError("corrupt_index" if corrupt else "storage_error", INDEX_FILE) from exc


def _open_index_db(owner: Path) -> tuple[sqlite3.Connection, bool]:
    db_path = owner / INDEX_FILE
    _check_index_path(db_path)
    conn = sqlite3.connect(str(db_path), timeout=LIMITS.notebook_database_wait_seconds)
    os.chmod(db_path, 0o600)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA secure_delete = ON")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS documents (project_id TEXT NOT NULL, path TEXT NOT NULL, source_kind TEXT NOT NULL, "
        "file_sha256 TEXT NOT NULL, revision_mtime REAL NOT NULL, date_iso TEXT NOT NULL, claim_excerpt TEXT NOT NULL, "
        "conditions_json TEXT NOT NULL, adverse_json TEXT NOT NULL, body TEXT NOT NULL, byte_len INTEGER NOT NULL, PRIMARY KEY (project_id, path))"
    )
    fts5 = True
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(project_id UNINDEXED, path, "
            "source_kind UNINDEXED, claim_excerpt, conditions, adverse_results, body, tokenize='unicode61')"
        )
    except sqlite3.OperationalError as exc:
        if "no such module" in str(exc).lower():
            fts5 = False
        else:
            conn.close()
            raise
    conn.commit()
    return conn, fts5


def _upsert_document(conn: sqlite3.Connection, fts5: bool, project_id: str, rel_path: str, raw: bytes, text: str, mtime: float) -> dict[str, Any]:
    file_sha256, date_iso = hashlib.sha256(raw).hexdigest(), _iso(mtime)
    source_kind, claim, conditions, adverse = _extract_metadata(rel_path, text)
    conn.execute(
        "INSERT INTO documents (project_id, path, source_kind, file_sha256, revision_mtime, date_iso, "
        "claim_excerpt, conditions_json, adverse_json, body, byte_len) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(project_id, path) DO UPDATE SET source_kind=excluded.source_kind, file_sha256=excluded.file_sha256, "
        "revision_mtime=excluded.revision_mtime, date_iso=excluded.date_iso, claim_excerpt=excluded.claim_excerpt, "
        "conditions_json=excluded.conditions_json, adverse_json=excluded.adverse_json, body=excluded.body, byte_len=excluded.byte_len",
        (project_id, rel_path, source_kind, file_sha256, mtime, date_iso, claim, json.dumps(conditions), json.dumps(adverse), text, len(raw)),
    )
    if fts5:
        conn.execute("DELETE FROM documents_fts WHERE project_id = ? AND path = ?", (project_id, rel_path))
        conn.execute(
            "INSERT INTO documents_fts (project_id, path, source_kind, claim_excerpt, conditions, adverse_results, body) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (project_id, rel_path, source_kind, claim, "\n".join(conditions), "\n".join(adverse), text),
        )
    return {
        "path": rel_path, "source_kind": source_kind, "file_sha256": file_sha256, "revision_mtime": mtime,
        "date": date_iso, "claim_excerpt": claim, "conditions": conditions, "adverse_results": adverse, "byte_len": len(raw),
    }


def _delete_documents(conn: sqlite3.Connection, fts5: bool, project_id: str, paths: Sequence[str]) -> int:
    removed = 0
    for path in paths:
        removed += conn.execute("DELETE FROM documents WHERE project_id = ? AND path = ?", (project_id, path)).rowcount
        if fts5:
            conn.execute("DELETE FROM documents_fts WHERE project_id = ? AND path = ?", (project_id, path))
    return removed


def _erase_deleted(conn: sqlite3.Connection, fts5: bool, *, compact: bool = False) -> None:
    """Take the words of deleted rows out of the file too. Avoid full-DB VACUUM on single-file edits (W27D-07)."""
    if fts5:
        conn.execute("INSERT INTO documents_fts(documents_fts) VALUES ('optimize')")
    conn.commit()
    if compact:
        conn.execute("VACUUM")
    else:
        freelist = conn.execute("PRAGMA freelist_count").fetchone()
        if freelist and int(freelist[0]) >= _VACUUM_FREELIST_THRESHOLD:
            conn.execute("VACUUM")


def _rebuild_locked(root: Path, owner: Path, project_id: str, manifest: dict[str, Any]) -> dict[str, Any]:
    paths = _resolve_manifest_paths(root, manifest["include"], manifest["exclude"])
    indexed, skipped = [], []
    conn, fts5 = _open_index_db(owner)
    with closing(conn):
        conn.execute("DELETE FROM documents WHERE project_id = ?", (project_id,))
        if fts5:
            conn.execute("DELETE FROM documents_fts WHERE project_id = ?", (project_id,))
        for path in paths:
            try:
                raw, text, mtime = _read_allowed_file(root, path)
            except LocalStoreError as exc:
                skipped.append({"path": path, "reason": exc.code})
                continue
            indexed.append(_upsert_document(conn, fts5, project_id, path, raw, text, mtime))
        _erase_deleted(conn, fts5, compact=True)
    return {"indexed_count": len(indexed), "indexed_files": indexed, "skipped": skipped, "fts5_enabled": fts5, "network": False}


def include_entry(
    project: NotebookProject, owner: Path, path_or_glob: str, *, exclude: Sequence[str] | None = None
) -> dict[str, Any]:
    """Explicitly add a project file or glob to the This Mac manifest and index it immediately."""
    root, owner = _validate_roots(project, owner)
    pid, pattern = project.read().project_id, _check_path(path_or_glob, allow_glob=True)
    if reason := hard_exclusion_reason(root, pattern):
        raise LocalStoreError(reason, pattern)
    excludes = [_check_path(item, allow_glob=True) for item in (exclude or ())]
    literal_data = None if _is_glob(pattern) else _read_allowed_file(root, pattern)
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_owner_json(dir_fd)
        entry = _project_manifest(store, pid)
        if pattern not in entry["include"]:
            if len(entry["include"]) >= MAX_ENTRIES:
                raise LocalStoreError("manifest_limit_exceeded", "too many manifest entries")
            entry["include"].append(pattern)
        if not _is_glob(pattern) and pattern in entry["exclude"]:
            entry["exclude"] = [item for item in entry["exclude"] if item != pattern]
        entry["exclude"].extend(ex for ex in excludes if ex not in entry["exclude"])
        entry["updated_at"] = _iso()
        store["projects"][pid] = entry
        _write_manifest_verified(dir_fd, store)
        if literal_data is not None and not any(_match_pattern(pattern, ex) for ex in entry["exclude"]):
            conn, fts5 = _open_index_db(owner)
            with closing(conn):
                doc = _upsert_document(conn, fts5, pid, pattern, *literal_data)
                # The words of an earlier version leave the file with its row.
                _erase_deleted(conn, fts5)
            return {"added": pattern, "manifest": entry, "indexed": [doc], "fts5_enabled": fts5, "network": False}
        return {"added": pattern, "manifest": entry, **_rebuild_locked(root, owner, pid, entry)}


def remove_entry(project: NotebookProject, owner: Path, path_or_glob: str) -> dict[str, Any]:
    """Remove a path or glob from the manifest and immediately purge its rows from the index."""
    root, owner = _validate_roots(project, owner)
    pid, target = project.read().project_id, _check_path(path_or_glob, allow_glob=True)
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_owner_json(dir_fd)
        entry = _project_manifest(store, pid)
        was_literal = target in entry["include"]
        entry["include"] = [item for item in entry["include"] if item != target]
        if not was_literal and target not in entry["exclude"]:
            entry["exclude"].append(target)
        entry["updated_at"] = _iso()
        store["projects"][pid] = entry
        _write_manifest_verified(dir_fd, store)
        conn, fts5 = _open_index_db(owner)
        with closing(conn):
            current = [str(r["path"]) for r in conn.execute("SELECT path FROM documents WHERE project_id = ?", (pid,)).fetchall()]
            allowed = set(_resolve_manifest_paths(root, entry["include"], entry["exclude"]))
            to_delete = [p for p in current if p == target or _match_pattern(p, target) or p not in allowed]
            purged = _delete_documents(conn, fts5, pid, to_delete)
            _erase_deleted(conn, fts5, compact=True)
    return {"removed": target, "purged_count": purged, "purged_paths": to_delete, "manifest": entry, "network": False}


def rebuild_index(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Deterministically rebuild the Local Fast SQLite index from scratch from local-store.json."""
    root, owner = _validate_roots(project, owner)
    pid = project.read().project_id
    with _owner_lock(owner, exclusive=True) as dir_fd:
        entry = _project_manifest(_read_owner_json(dir_fd), pid)
        return {"manifest": entry, **_rebuild_locked(root, owner, pid, entry)}


def indexed_paths(project: NotebookProject, owner: Path) -> set[str]:
    """Return the exact set of currently indexed project-relative paths."""
    _validate_roots(project, owner)
    pid = project.read().project_id
    with _owner_lock(owner, exclusive=False):
        if not (owner / INDEX_FILE).is_file():
            return set()
        with _read_index_db(owner) as (conn, _):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'").fetchone() is None:
                return set()
            return {str(r["path"]) for r in conn.execute("SELECT path FROM documents WHERE project_id = ?", (pid,)).fetchall()}


def store_status(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Return manifest and index metadata with zero network I/O."""
    _validate_roots(project, owner)
    pid = project.read().project_id
    with _owner_lock(owner, exclusive=False) as dir_fd:
        entry, files, fts5 = _project_manifest(_read_owner_json(dir_fd), pid), [], True
        if (owner / INDEX_FILE).is_file():
            with _read_index_db(owner) as (conn, fts5):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'").fetchone() is not None:
                    rows = conn.execute(
                        "SELECT path, source_kind, file_sha256, revision_mtime, date_iso, claim_excerpt, "
                        "conditions_json, adverse_json, byte_len FROM documents WHERE project_id = ? ORDER BY path", (pid,),
                    ).fetchall()
                    files = [{
                        "path": r["path"], "source_kind": r["source_kind"], "file_sha256": r["file_sha256"],
                        "revision": str(r["file_sha256"])[:12], "revision_mtime": r["revision_mtime"],
                        "date": r["date_iso"], "claim_excerpt": r["claim_excerpt"], "byte_len": r["byte_len"],
                        "conditions": json.loads(r["conditions_json"]), "adverse_results": json.loads(r["adverse_json"]),
                    } for r in rows]
    return {
        "schema": SCHEMA_VERSION, "manifest": entry, "indexed_count": len(files),
        "indexed_files": files, "fts5_enabled": fts5, "network": False, "loopback_only": True,
    }


def _find_quote_bytes(raw: bytes, text: str, tokens: Sequence[str]) -> tuple[int, int, str]:
    if not raw:
        return 0, 0, ""
    lines, lower_tokens = text.splitlines(keepends=True), [tok.lower() for tok in tokens if tok]
    best = max(range(len(lines)), key=lambda i: sum(tok in lines[i].lower() for tok in lower_tokens))
    b0 = len("".join(lines[:best]).encode("utf-8"))
    snippet = "".join(lines[best : min(len(lines), best + 2)]).rstrip("\r\n")
    sbytes = snippet.encode("utf-8")
    if len(sbytes) > MAX_QUOTE_BYTES:
        snippet = sbytes[:MAX_QUOTE_BYTES].decode("utf-8", errors="ignore")
        sbytes = snippet.encode("utf-8")
    assert raw[b0 : b0 + len(sbytes)] == sbytes
    return b0, b0 + len(sbytes), snippet


def _query_candidates(
    conn: sqlite3.Connection, fts5: bool, project_id: str, tokens: Sequence[str], limit: int
) -> list[tuple[sqlite3.Row, float]]:
    if fts5 and tokens:
        quoted = [f'"{tok}"' for tok in tokens]
        for joiner in (" AND ", " OR "):
            try:
                rows = conn.execute(
                    "SELECT d.*, bm25(documents_fts) AS rank FROM documents_fts f "
                    "JOIN documents d ON d.project_id = f.project_id AND d.path = f.path "
                    "WHERE f.project_id = ? AND documents_fts MATCH ? ORDER BY rank ASC, d.path ASC LIMIT ?",
                    (project_id, joiner.join(quoted), limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            if rows:
                return [(r, round(-float(r["rank"]), 6)) for r in rows]
    rows = conn.execute("SELECT * FROM documents WHERE project_id = ? ORDER BY path ASC", (project_id,)).fetchall()
    ltoks = [t.lower() for t in tokens]
    scored = [(r, float(h)) for r in rows if (h := sum(f"{r['path']}\n{r['claim_excerpt']}\n{r['body']}".lower().count(t) for t in ltoks)) > 0]
    scored.sort(key=lambda item: (-item[1], str(item[0]["path"])))
    return scored[:limit]


def fast_search(project: NotebookProject, owner: Path, query: str, limit: int = 20) -> dict[str, Any]:
    """Local Fast FTS5 search with byte-verified live quotes and adverse-result surfacing."""
    root, owner = _validate_roots(project, owner)
    if not isinstance(query, str) or len(query) > 1024 or "\x00" in query:
        raise LocalStoreError("invalid_query", "query must be bounded string")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SEARCH_LIMIT:
        raise LocalStoreError("invalid_limit", f"limit must be 1..{MAX_SEARCH_LIMIT}")
    pid, tokens = project.read().project_id, _TOKEN_RE.findall(query)[:LIMITS.notebook_local_store_query_words_max]
    if not tokens:
        return {"query": query, "hits": [], "count": 0, "network": False}
    with _owner_lock(owner, exclusive=False):
        if not (owner / INDEX_FILE).is_file():
            return {"query": query, "hits": [], "count": 0, "network": False}
        with _read_index_db(owner) as (conn, fts5):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'").fetchone() is None:
                return {"query": query, "hits": [], "count": 0, "network": False}
            candidates = _query_candidates(conn, fts5, pid, tokens, limit)
    hits: list[dict[str, Any]] = []
    for row, score in candidates:
        path = str(row["path"])
        try:
            raw, text, mtime = _read_allowed_file(root, path)
        except LocalStoreError:
            continue
        live_sha, (b0, b1, quote) = hashlib.sha256(raw).hexdigest(), _find_quote_bytes(raw, text, tokens)
        qbytes = quote.encode("utf-8")
        if raw[b0:b1] != qbytes:
            continue
        kind, claim, conditions, adverse = _extract_metadata(path, text)
        hits.append({
            "path": path, "source_kind": kind, "byte_start": b0, "byte_end": b1, "quote": quote,
            "quote_sha256": hashlib.sha256(qbytes).hexdigest(), "file_sha256": live_sha,
            "stale": live_sha != str(row["file_sha256"]), "date": _iso(mtime), "revision": live_sha[:12],
            "revision_mtime": mtime, "claim_excerpt": claim, "conditions": conditions, "adverse_results": adverse, "score": score,
        })
    return {"query": query, "hits": hits, "count": len(hits), "network": False}


def _verify_one_citation(root: Path, allowed: set[str], idx: int, raw_cite: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not isinstance(raw_cite, Mapping):
        return None, {"index": idx, "reason": "invalid_citation"}
    path, b0, b1 = raw_cite.get("path"), raw_cite.get("byte_start"), raw_cite.get("byte_end")
    quoted = raw_cite.get("quoted_text", raw_cite.get("quote"))
    if (
        not isinstance(path, str) or isinstance(b0, bool) or isinstance(b1, bool)
        or not isinstance(b0, int) or not isinstance(b1, int) or not isinstance(quoted, str)
        or not quoted or b0 < 0 or b1 <= b0 or (b1 - b0) > MAX_QUOTE_BYTES
    ):
        return None, {"index": idx, "path": path if isinstance(path, str) else "", "reason": "invalid_citation_bounds"}
    try:
        canonical = _check_path(path, allow_glob=False)
        if canonical not in allowed:
            return None, {"index": idx, "path": canonical, "reason": "outside_collection"}
        raw, text, mtime = _read_allowed_file(root, canonical)
    except LocalStoreError as exc:
        return None, {"index": idx, "path": path, "reason": exc.code}
    if b1 > len(raw):
        return None, {"index": idx, "path": canonical, "reason": "byte_range_exceeded"}
    actual = raw[b0:b1]
    if actual != quoted.encode("utf-8"):
        return None, {"index": idx, "path": canonical, "reason": "byte_mismatch"}
    source_kind, _claim, conditions, adverse = _extract_metadata(canonical, text)
    file_sha = hashlib.sha256(raw).hexdigest()
    return {
        "path": canonical, "source_kind": source_kind, "byte_start": b0, "byte_end": b1,
        "quoted_text": quoted, "quote_sha256": hashlib.sha256(actual).hexdigest(),
        "file_sha256": file_sha, "date": _iso(mtime), "revision": file_sha[:12],
        "conditions": conditions, "adverse_results": adverse,
    }, None


def verify_local_deep_answer(
    project: NotebookProject, owner: Path, *, answer: str = "",
    citations: Sequence[Mapping[str, Any]] = (), abstained: bool = False, endpoint_url: str | None = None,
) -> dict[str, Any]:
    """Verify candidate Local Deep quotes byte-for-byte against the live indexed collection."""
    root, owner = _validate_roots(project, owner)
    if endpoint_url:
        try:
            validate_loopback_url(endpoint_url)
        except LocalRuntimeError as exc:
            raise LocalStoreError("non_loopback_refused", str(exc)) from exc
    if not isinstance(answer, str) or "\x00" in answer or not isinstance(abstained, bool):
        raise LocalStoreError("invalid_request", "invalid answer or abstained flag")
    allowed = indexed_paths(project, owner)
    results = [_verify_one_citation(root, allowed, i, c) for i, c in enumerate(citations)]
    verified = [ok for ok, _ in results if ok is not None]
    rejected = [err for _, err in results if err is not None]
    if abstained or not verified:
        reason = "explicit_abstention" if abstained else ("all_citations_rejected" if rejected else "no_supporting_citations")
        return {
            "verified": False, "all_citations_verified": False, "abstained": True, "reason": reason,
            "answer": "", "verified_citations": [], "rejected_citations": rejected, "hosted_fallback": False, "network": False,
        }
    return {
        "verified": not rejected, "all_citations_verified": not rejected, "abstained": False,
        "reason": "verified" if not rejected else "partial_citations_rejected", "answer": answer.strip(),
        "verified_citations": verified, "rejected_citations": rejected, "hosted_fallback": False, "network": False,
    }
