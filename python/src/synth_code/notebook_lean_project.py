"""Owner-selected Lake project: compiled roots, module lookup and identity.

The project is data. Lake never runs, so a missing build is reported, not repaired.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_lean_toolchain import (
    LeanBuild,
    read_build,
    read_pin,
    release_of,
)

__all__ = (
    "OLEAN_PARTS",
    "CompiledIdentity",
    "LeanProject",
    "LeanProjectError",
    "LeanProjectRefusal",
    "compiled_identity",
    "find_module",
    "module_digest",
    "open_project",
    "visible_roots",
)

_MANIFEST_BYTES_MAX = LIMITS.notebook_lean_project_manifest_bytes_max
_PACKAGES_MAX = LIMITS.notebook_lean_project_packages_max
_COMPILED_FILES_MAX = LIMITS.notebook_lean_project_compiled_files_max
_BUILD = Path(".lake/build/lib/lean")
# Lake bookkeeping and editor indexes. Lean never loads these for a check.
_INERT_SUFFIXES = (".hash", ".trace", ".ilean")
OLEAN_PARTS = (".olean", ".olean.server", ".olean.private")


class LeanProjectRefusal(StrEnum):
    PATH = "lean_project_path_unsupported"
    UNSAFE = "lean_project_unsafe_permissions"
    LINKED = "lean_project_linked_path"
    MANIFEST_MISSING = "lean_project_manifest_missing"
    MANIFEST_LIMIT = "lean_project_manifest_limit"
    MANIFEST_INVALID = "lean_project_manifest_invalid"
    NOT_BUILT = "lean_project_not_built"
    LIMIT = "lean_project_file_limit"
    UNREADABLE = "lean_project_unreadable"
    SHADOWED = "lean_module_shadows_package"


class LeanProjectError(ValueError):
    def __init__(self, code: LeanProjectRefusal, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class LeanProject:
    path: Path
    pin: str
    manifest_sha256: str
    own_root: Path | None
    package_roots: tuple[Path, ...]
    # Revisions Lake recorded, not a digest of what is compiled. Path packages have none.
    revisions: Mapping[str, str]

    @property
    def roots(self) -> tuple[Path, ...]:
        return (*((self.own_root,) if self.own_root else ()), *self.package_roots)

    @property
    def release(self) -> str | None:
        return release_of(self.pin)


@dataclass(frozen=True, slots=True)
class CompiledIdentity:
    """Identity of compiled files by path, size and modification time, not by content."""

    stat_sha256: str
    files: int
    build: LeanBuild


def _check_custody(info: os.stat_result, label: str) -> None:
    if info.st_uid not in (os.getuid(), 0) or info.st_mode & stat.S_IWOTH:
        raise LeanProjectError(LeanProjectRefusal.UNSAFE, f"{label} is not private to the owner")


def _compiled_root(project: Path, package: Path) -> Path | None:
    root = package / _BUILD
    if not root.is_dir():
        return None
    if root.resolve(strict=True) != root:
        raise LeanProjectError(
            LeanProjectRefusal.LINKED, f"{root.relative_to(project)} passes through a link"
        )
    _check_custody(root.stat(), str(root.relative_to(project)))
    return root


def _revisions(manifest: bytes) -> dict[str, str]:
    try:
        data = json.loads(manifest)
    except ValueError as exc:
        raise LeanProjectError(
            LeanProjectRefusal.MANIFEST_INVALID, "lake-manifest.json is not JSON"
        ) from exc
    packages = data.get("packages", []) if isinstance(data, dict) else None
    if not isinstance(packages, list) or not all(
        isinstance(item, dict) and isinstance(item.get("name"), str) for item in packages
    ):
        raise LeanProjectError(
            LeanProjectRefusal.MANIFEST_INVALID, "lake-manifest.json has no package list"
        )
    return {item["name"]: item["rev"] for item in packages if isinstance(item.get("rev"), str)}


def open_project(path: Path) -> LeanProject:
    """Read a built Lake project. The caller has already checked that ``path`` is trusted."""
    if os.pathsep in str(path):
        raise LeanProjectError(LeanProjectRefusal.PATH, "path contains a search path separator")
    _check_custody(path.stat(), "project")
    pin = read_pin(path)
    try:
        with (path / "lake-manifest.json").open("rb") as stream:
            manifest = stream.read(_MANIFEST_BYTES_MAX + 1)
    except OSError as exc:
        raise LeanProjectError(
            LeanProjectRefusal.MANIFEST_MISSING, "lake-manifest.json unavailable"
        ) from exc
    if len(manifest) > _MANIFEST_BYTES_MAX:
        raise LeanProjectError(LeanProjectRefusal.MANIFEST_LIMIT, "lake-manifest.json too large")
    folder = path / ".lake" / "packages"
    packages = sorted(folder.iterdir()) if folder.is_dir() else []
    if len(packages) > _PACKAGES_MAX:
        raise LeanProjectError(LeanProjectRefusal.LIMIT, "too many Lake packages")
    roots = tuple(root for item in packages if (root := _compiled_root(path, item)) is not None)
    own = _compiled_root(path, path)
    if own is None and not roots:
        raise LeanProjectError(LeanProjectRefusal.NOT_BUILT, "no compiled Lean modules")
    return LeanProject(
        path, pin, hashlib.sha256(manifest).hexdigest(), own, roots, _revisions(manifest)
    )


def _library_names(root: Path) -> frozenset[str]:
    return frozenset(
        item.name.removesuffix(".olean").casefold()
        for item in root.iterdir()
        if item.is_dir() or item.name.endswith(".olean")
    )


def visible_roots(project: LeanProject, staged_modules: Iterable[str]) -> tuple[Path, ...]:
    """Compiled roots that may be combined with freshly compiled ``staged_modules``.

    Lean does not recheck imported modules. The project's own modules were compiled
    against its own copies of same-named files, so mixing them with a staged copy could
    apply a proof to a changed definition. They are left out when a name is staged here.
    Packages cannot depend on the project, but a staged name must not replace theirs.
    """
    staged = {module.partition(".")[0].casefold() for module in staged_modules}
    for root in project.package_roots:
        if shadowed := sorted(staged & _library_names(root)):
            raise LeanProjectError(
                LeanProjectRefusal.SHADOWED, f"{shadowed[0]} names a compiled package library"
            )
    if project.own_root is not None and staged & _library_names(project.own_root):
        return project.package_roots
    return project.roots


def find_module(roots: Sequence[Path], module: str) -> Path | None:
    """Follow Lean's lookup: the first root that holds the library decides."""
    library = module.partition(".")[0]
    for root in roots:
        if (root / library).is_dir() or (root / f"{library}.olean").is_file():
            compiled = root / (module.replace(".", "/") + ".olean")
            return compiled if compiled.is_file() else None
    return None


def module_digest(compiled: Path) -> str:
    """Content digest of every part of one compiled module."""
    identity = hashlib.sha256()
    for suffix in OLEAN_PARTS:
        part = compiled.with_name(compiled.name.removesuffix(".olean") + suffix)
        if part.is_file():
            with part.open("rb") as stream:
                identity.update(suffix.encode() + hashlib.file_digest(stream, "sha256").digest())
    return identity.hexdigest()


def compiled_identity(project: LeanProject) -> CompiledIdentity:
    identity = hashlib.sha256()
    count = 0
    sample: Path | None = None
    pending = [str(root) for root in reversed(project.roots)]
    base = len(str(project.path)) + 1
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError as exc:
            raise LeanProjectError(
                LeanProjectRefusal.UNREADABLE, f"cannot list {folder[base:]}"
            ) from exc
        folders = []
        for entry in entries:
            if entry.name.endswith(_INERT_SUFFIXES):
                continue
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                _check_custody(info, entry.path[base:])
                folders.append(entry.path)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise LeanProjectError(
                    LeanProjectRefusal.LINKED, f"{entry.path[base:]} is not a regular file"
                )
            _check_custody(info, entry.path[base:])
            count += 1
            if count > _COMPILED_FILES_MAX:
                raise LeanProjectError(LeanProjectRefusal.LIMIT, "too many compiled files")
            row = [entry.path[base:], info.st_size, info.st_mtime_ns]
            identity.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
            if sample is None and entry.name.endswith(".olean"):
                sample = Path(entry.path)
        pending.extend(reversed(folders))
    if sample is None:
        raise LeanProjectError(LeanProjectRefusal.NOT_BUILT, "no compiled Lean modules")
    return CompiledIdentity(identity.hexdigest(), count, read_build(sample))
