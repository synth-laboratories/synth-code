"""Owner-controlled workspace folder grants backed by a private per-workspace manifest.

Permissions live in ``<workspace>/.synth-notebook/workspace-grants.json`` (mode ``0600``,
parent ``0700``). Sandboxed commands cannot read or write ``.synth-notebook``, so an agent
can never promote a Read-only grant to Read + Write. Pre-existing ``links/<alias>`` symlinks
merge into :func:`list_grants` as ``"ro"`` unless explicitly recorded as ``"rw"``.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from . import private_notes
from .notebook_lock import let_go

__all__ = (
    "GRANTS_DIRNAME", "GRANTS_FILENAME", "GRANTS_SCHEMA", "LINKS_DIRNAME",
    "grant_folder", "list_grants", "revoke_grant", "set_grant_mode",
    "writable_grant_map", "writable_grant_roots",
)

GRANTS_DIRNAME: Final = ".synth-notebook"
GRANTS_FILENAME: Final = "workspace-grants.json"
GRANTS_LOCK_FILENAME: Final = "workspace-grants.lock"
GRANTS_SCHEMA: Final = "synth.workspace-grants.v1"
LINKS_DIRNAME: Final = "links"

_FILE_BYTES_MAX: Final = 1024 * 1024
_ALIAS_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_SLUG_STRIP_RE: Final = re.compile(r"[^A-Za-z0-9_-]+")
_VALID_MODES: Final = frozenset({"ro", "rw"})
_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _denied_roots() -> tuple[Path, ...]:
    home = Path.home()
    system = (Path("/"), Path("/System"), Path("/etc"), Path("/private/etc"), Path("/usr"), Path("/bin"), Path("/sbin"), Path("/var/db"))
    return (*system, *((home / p).resolve(strict=False) for p in (".ssh", ".gnupg", ".aws", ".kube", ".synth-code", ".config")))


def _resolve_dir(raw_path: Path | str, label: str) -> Path:
    raw = str(raw_path)
    if not raw.strip() or "\x00" in raw:
        raise ValueError(f"{label} path must be non-empty")
    resolved = Path(raw_path).expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"{label} is not a directory: {resolved}")
    return resolved


def _is_restricted_target(workspace: Path, resolved: Path) -> str | None:
    if any(private_notes.is_store(part) for part in resolved.parts):
        return f"Refusing notebook store folder: {resolved}"
    if resolved == workspace or workspace.is_relative_to(resolved):
        return f"Refusing workspace or ancestor folder: {resolved}"
    for denied in _denied_roots():
        if resolved == denied or (denied != Path("/") and resolved.is_relative_to(denied)):
            return f"Refusing restricted folder: {resolved}"
    return None


def _validate_target(workspace: Path, target_path: Path | str) -> Path:
    resolved = _resolve_dir(target_path, "Target")
    if reason := _is_restricted_target(workspace, resolved):
        raise ValueError(reason)
    return resolved


def _validate_alias(alias: str) -> str:
    candidate = alias.strip()
    if not _ALIAS_RE.fullmatch(candidate) or ".." in candidate:
        raise ValueError(f"Invalid folder alias: {candidate!r}")
    return candidate


def _slug_for(target: Path) -> str:
    slug = _SLUG_STRIP_RE.sub("-", target.name.lower()).strip("-_.")[:64]
    return slug if slug and _ALIAS_RE.fullmatch(slug) and ".." not in slug else "folder"


def _alias_conflicts(name: str, target_str: str, existing: dict[str, dict[str, str]], links_dir: Path) -> str | None:
    if (recorded := existing.get(name)) is not None and recorded["path"] != target_str:
        return f"Alias already granted to another folder: {name}"
    link_path = links_dir / name
    if link_path.is_symlink():
        try:
            if str(link_path.resolve(strict=True)) != target_str:
                return f"Alias already linked to another folder: {name}"
        except OSError:
            return None
    elif link_path.exists():
        return f"Refusing to overwrite non-symlink path: {link_path}"
    return None


def _choose_alias(target: Path, alias: str | None, existing: dict[str, dict[str, str]], links_dir: Path) -> str:
    target_str = str(target)
    if alias is not None:
        name = _validate_alias(alias)
        if conflict := _alias_conflicts(name, target_str, existing, links_dir):
            raise ValueError(conflict)
        return name
    for existing_alias, entry in sorted(existing.items()):
        if entry["path"] == target_str:
            return existing_alias
    base = _slug_for(target)
    for index in range(1, 100):
        candidate = base if index == 1 else f"{base[:58]}-{index}"
        if _alias_conflicts(candidate, target_str, existing, links_dir) is None:
            return candidate
    raise ValueError(f"Unable to allocate unique alias for folder: {target.name}")


def _ensure_private_store(workspace: Path) -> Path:
    store = workspace / GRANTS_DIRNAME
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(store)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Store directory must be a real directory: {store}")
    os.chmod(store, 0o700)
    return store


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


@contextmanager
def _store_lock(workspace: Path) -> Iterator[None]:
    store = _ensure_private_store(workspace)
    fd = os.open(store / GRANTS_LOCK_FILENAME, os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Grants lock path must be a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        let_go(fd)


def _links_dir(workspace: Path, *, create: bool) -> Path:
    links_dir = workspace / LINKS_DIRNAME
    if create:
        links_dir.mkdir(mode=0o700, exist_ok=True)
    if os.path.lexists(links_dir):
        info = os.lstat(links_dir)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Links path must be a real directory: {links_dir}")
    return links_dir


def _read_manifest_strict(workspace: Path, *, require_private: bool) -> dict[str, dict[str, str]]:
    """Read and validate ``<workspace>/.synth-notebook/workspace-grants.json``."""
    store = workspace / GRANTS_DIRNAME
    try:
        store_info = os.lstat(store)
    except FileNotFoundError:
        return {}
    if stat.S_ISLNK(store_info.st_mode) or not stat.S_ISDIR(store_info.st_mode):
        raise ValueError("Store directory must be a real directory")
    if require_private and (
        (stat.S_IMODE(store_info.st_mode) & 0o022) != 0
        or (hasattr(os, "geteuid") and store_info.st_uid != os.geteuid())
    ):
        raise ValueError("Store directory must be private and owned by current user")

    try:
        fd = os.open(store / GRANTS_FILENAME, os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError("Grants manifest must not be a symlink") from error
        raise

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _FILE_BYTES_MAX:
            raise ValueError("Grants manifest must be a bounded regular file")
        if require_private and (
            (stat.S_IMODE(info.st_mode) & 0o077) != 0
            or (hasattr(os, "geteuid") and info.st_uid != os.geteuid())
        ):
            raise ValueError("Grants manifest must have private 0600 permissions")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_FILE_BYTES_MAX + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > _FILE_BYTES_MAX:
        raise ValueError("Grants manifest exceeds byte limit")
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict) or doc.get("schema") != GRANTS_SCHEMA or not isinstance(doc.get("grants"), dict):
        raise ValueError("Grants manifest does not match schema")

    parsed: dict[str, dict[str, str]] = {}
    for alias, item in doc["grants"].items():
        if not isinstance(alias, str) or not _ALIAS_RE.fullmatch(alias) or ".." in alias:
            raise ValueError(f"Invalid grant alias in manifest: {alias!r}")
        if not isinstance(item, dict):
            raise TypeError(f"Invalid grant entry for alias: {alias}")
        path_val, mode_val, granted_at = item.get("path"), item.get("mode"), item.get("granted_at", "")
        if not isinstance(path_val, str) or not path_val or "\x00" in path_val:
            raise ValueError(f"Invalid grant path for alias: {alias}")
        if mode_val not in _VALID_MODES:
            raise ValueError(f"Invalid grant mode for alias: {alias}")
        if not isinstance(granted_at, str):
            raise TypeError(f"Invalid granted_at for alias: {alias}")
        parsed[alias] = {"path": path_val, "mode": mode_val, "granted_at": granted_at}
    return parsed


def _write_manifest(workspace: Path, grants: dict[str, dict[str, str]]) -> None:
    store = _ensure_private_store(workspace)
    target = store / GRANTS_FILENAME
    try:
        existing = os.lstat(target)
    except FileNotFoundError:
        existing = None
    if existing is not None and (stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode)):
        raise ValueError("Grants manifest must be a regular file")

    encoded = (
        json.dumps({"schema": GRANTS_SCHEMA, "grants": dict(sorted(grants.items()))}, indent=2, sort_keys=True, allow_nan=False) + "\n"
    ).encode("utf-8")
    tmp_path = store / f".{GRANTS_FILENAME}.{uuid4().hex}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        _fsync_dir(store)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _link_resolves_to(link_path: Path, expected_path: str) -> tuple[bool, Path | None]:
    if not link_path.is_symlink():
        return False, None
    try:
        resolved, expected = link_path.resolve(strict=True), Path(expected_path).resolve(strict=True)
    except OSError:
        return False, None
    return (True, resolved) if (resolved.is_dir() and resolved == expected) else (False, None)


def _grant_row(alias: str, path: str, link_path: Path, mode: str, *, exists: bool) -> dict[str, Any]:
    return {
        "alias": alias, "path": path, "link_path": str(link_path), "link": f"{LINKS_DIRNAME}/{alias}",
        "mode": mode, "writable": mode == "rw", "exists": exists,
    }


def writable_grant_map(workspace: Path | str) -> dict[str, Path]:
    """Return ``alias -> resolved_root`` for verified ``"rw"`` grants (fail-closed)."""
    try:
        ws = _resolve_dir(workspace, "Workspace")
        grants = _read_manifest_strict(ws, require_private=True)
        links_dir = _links_dir(ws, create=False)
    except (OSError, ValueError, TypeError):
        return {}
    if not links_dir.is_dir():
        return {}
    verified: dict[str, Path] = {}
    for alias, entry in sorted(grants.items()):
        if entry["mode"] == "rw":
            ok, resolved = _link_resolves_to(links_dir / alias, entry["path"])
            if ok and resolved is not None and _is_restricted_target(ws, resolved) is None:
                verified[alias] = resolved
    return verified


def writable_grant_roots(workspace: Path | str) -> list[Path]:
    """Return unique resolved real paths of explicitly ``"rw"``-granted directories (fail-closed)."""
    return list(dict.fromkeys(writable_grant_map(workspace).values()))


def list_grants(workspace: Path | str) -> dict[str, Any]:
    """Return workspace identity and all grants, merging pre-existing ``links/<alias>`` symlinks."""
    ws = _resolve_dir(workspace, "Workspace")
    try:
        manifest = _read_manifest_strict(ws, require_private=True)
    except (OSError, ValueError, TypeError):
        manifest = {}

    links_dir = ws / LINKS_DIRNAME
    has_links = os.path.lexists(links_dir) and not os.path.islink(links_dir) and os.path.isdir(links_dir)
    entries: dict[str, dict[str, Any]] = {}
    for alias, record in sorted(manifest.items()):
        link_path = links_dir / alias
        matches, resolved = _link_resolves_to(link_path, record["path"]) if has_links else (False, None)
        if matches and resolved is not None and _is_restricted_target(ws, resolved) is None:
            entries[alias] = _grant_row(alias, str(resolved), link_path, record["mode"], exists=True)
        else:
            entries[alias] = _grant_row(alias, record["path"], link_path, "ro", exists=False)

    if has_links:
        for link_path in sorted(links_dir.iterdir(), key=lambda p: p.name):
            alias = link_path.name
            if alias in entries or not link_path.is_symlink() or not _ALIAS_RE.fullmatch(alias) or ".." in alias:
                continue
            try:
                resolved = link_path.resolve(strict=True)
                entries[alias] = _grant_row(alias, str(resolved), link_path, "ro", exists=resolved.is_dir())
            except OSError:
                entries[alias] = _grant_row(alias, os.readlink(link_path), link_path, "ro", exists=False)

    return {"workspace": str(ws), "workspace_name": ws.name or str(ws), "grants": [entries[k] for k in sorted(entries)]}


def grant_folder(workspace: Path | str, target_path: str | Path, *, alias: str | None = None, writable: bool = False) -> dict[str, Any]:
    """Validate ``target_path``, create ``links/<alias>``, and record ``"ro"``/``"rw"`` in manifest."""
    ws = _resolve_dir(workspace, "Workspace")
    resolved_target = _validate_target(ws, target_path)
    mode, target_str = ("rw" if writable else "ro"), str(resolved_target)

    with _store_lock(ws):
        grants = _read_manifest_strict(ws, require_private=False)
        links_dir = _links_dir(ws, create=True)
        name = _choose_alias(resolved_target, alias, grants, links_dir)
        link_path, created_link = links_dir / name, False
        if link_path.is_symlink():
            if not _link_resolves_to(link_path, target_str)[0]:
                link_path.unlink()
                link_path.symlink_to(resolved_target, target_is_directory=True)
                created_link = True
        elif link_path.exists():
            raise ValueError(f"Refusing to overwrite non-symlink path: {link_path}")
        else:
            link_path.symlink_to(resolved_target, target_is_directory=True)
            created_link = True
        granted_at = _now_iso()
        grants[name] = {"path": target_str, "mode": mode, "granted_at": granted_at}
        try:
            _write_manifest(ws, grants)
        except BaseException:
            if created_link and link_path.is_symlink():
                link_path.unlink(missing_ok=True)
            raise

    row = _grant_row(name, target_str, link_path, mode, exists=True)
    return {**row, "target": target_str, "granted_at": granted_at, "status": f"Granted {name} ({'Read + Write' if writable else 'Read-only'}) → {row['link']}"}


def set_grant_mode(workspace: Path | str, alias: str, *, writable: bool) -> dict[str, Any]:
    """Flip an existing grant (manifest entry or pre-existing ``links/<alias>``) between ``"ro"`` and ``"rw"``."""
    ws, name, mode = _resolve_dir(workspace, "Workspace"), _validate_alias(alias), ("rw" if writable else "ro")
    with _store_lock(ws):
        grants = _read_manifest_strict(ws, require_private=False)
        link_path, existing = _links_dir(ws, create=False) / name, grants.get(name)
        if existing is not None:
            ok, resolved = _link_resolves_to(link_path, existing["path"])
            if not ok or resolved is None:
                raise ValueError(f"Grant link is missing or does not match manifest: {name}")
            granted_at = existing.get("granted_at") or _now_iso()
        elif link_path.is_symlink():
            try:
                resolved = link_path.resolve(strict=True)
            except OSError as error:
                raise ValueError(f"Grant link target is unavailable: {name}") from error
            if not resolved.is_dir():
                raise ValueError(f"Grant link target is not a directory: {name}")
            granted_at = _now_iso()
        else:
            raise ValueError(f"Grant not found: {name}")
        if reason := _is_restricted_target(ws, resolved):
            raise ValueError(reason)
        target_str = str(resolved)
        grants[name] = {"path": target_str, "mode": mode, "granted_at": granted_at}
        _write_manifest(ws, grants)

    row = _grant_row(name, target_str, link_path, mode, exists=True)
    return {**row, "target": target_str, "granted_at": granted_at, "status": f"Updated {name} → {'Read + Write' if writable else 'Read-only'}"}


def revoke_grant(workspace: Path | str, alias: str) -> dict[str, Any]:
    """Remove ``links/<alias>`` symlink and its manifest entry (supports matching by alias or path)."""
    ws, needle = _resolve_dir(workspace, "Workspace"), alias.strip()
    if not needle or "\x00" in needle:
        raise ValueError("Grant alias must be non-empty")
    try:
        resolved_needle: str | None = str(Path(needle).expanduser().resolve(strict=False))
    except OSError:
        resolved_needle = None

    with _store_lock(ws):
        grants = _read_manifest_strict(ws, require_private=False)
        links_dir = _links_dir(ws, create=False)
        matched_alias = needle if needle in grants else next(
            (k for k, r in sorted(grants.items()) if r["path"] in (needle, resolved_needle)), None
        )
        matched_path = grants[matched_alias]["path"] if matched_alias is not None else None
        if matched_alias is None and _ALIAS_RE.fullmatch(needle) and ".." not in needle and (links_dir / needle).is_symlink():
            matched_alias = needle
            try:
                matched_path = str((links_dir / needle).resolve(strict=True))
            except OSError:
                matched_path = os.readlink(links_dir / needle)
        if matched_alias is None:
            return {"alias": None, "path": None, "link_path": None, "link": None, "removed": False, "status": f"No grant matching {needle}"}

        link_path = links_dir / matched_alias
        if link_path.parent != links_dir:
            raise ValueError(f"Grant link escapes workspace links directory: {link_path}")
        if link_path.is_symlink():
            link_path.unlink()
        elif link_path.exists():
            raise ValueError(f"Refusing to remove non-symlink path: {link_path}")
        if matched_alias in grants:
            del grants[matched_alias]
            _write_manifest(ws, grants)

    rel_link = f"{LINKS_DIRNAME}/{matched_alias}"
    return {"alias": matched_alias, "path": matched_path, "link_path": str(link_path), "link": rel_link, "removed": True, "status": f"Revoked {matched_alias} → {rel_link}"}
