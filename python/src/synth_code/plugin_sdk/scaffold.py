"""Offline public plugin scaffolding, Craftax authoring fixture, and local diff/apply tools."""

from __future__ import annotations

import difflib
import errno
import hashlib
import os
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .contracts import Capability, PluginManifest, SdkErrorCode, SdkValidationError
from .craftax_template import craftax_scaffold_files
from .manifest import load_plugin_manifest, parse_plugin_manifest
from .runtime import LocalPluginHost, PluginLoadReceipt, compute_plugin_tree_digest
from .schemas import assert_no_private_sdk_imports

__all__ = (
    "LocalChangePreview",
    "LocalChangeReceipt",
    "ScaffoldResult",
    "apply_local_change",
    "preview_local_change",
    "scaffold_plugin",
)


@dataclass(frozen=True, slots=True)
class ScaffoldResult:
    plugin_id: str
    plugin_dir: Path
    files: tuple[Path, ...]
    manifest: PluginManifest
    content_digest: str


@dataclass(frozen=True, slots=True)
class LocalChangePreview:
    plugin_id: str
    before_digest: str
    after_digest: str
    unified_diffs: Mapping[str, str]
    added_capabilities: frozenset[Capability]
    removed_capabilities: frozenset[Capability]
    widens_grants: bool
    compute_exposure_before: str
    compute_exposure_after: str
    candidate_manifest: PluginManifest


@dataclass(frozen=True, slots=True)
class LocalChangeReceipt:
    plugin_id: str
    before_digest: str
    after_digest: str
    updated_files: tuple[str, ...]
    reload_receipt: PluginLoadReceipt | None = None



def _reject_symlink_chain(root: Path, rel_path: Path, *, plugin_id: str, field: str) -> Path:
    """Validate that `rel_path` stays inside `root` and no existing ancestor or target is a symlink."""
    if rel_path.is_absolute() or not rel_path.parts or any(part in ("", ".", "..") for part in rel_path.parts):
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            field,
            "updated file path must stay inside plugin directory",
        )
    if root.is_symlink():
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            field,
            "plugin directory must not be a symlink",
        )
    resolved_root = root.resolve()
    cursor = resolved_root
    for part in rel_path.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                plugin_id,
                field,
                "symlinks are not allowed inside plugin directory",
            )
    resolved_target = cursor.resolve()
    if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            field,
            "resolved path escapes plugin directory",
        )
    return cursor


def _ensure_safe_root(root: Path, *, plugin_id: str, field: str) -> Path:
    """Safely ensure `root` exists without traversing or creating across symlinks."""
    if root.is_symlink():
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            field,
            "project root must not be a symlink",
        )
    if not root.exists():
        missing_parts: list[str] = []
        cursor = root
        while not cursor.exists():
            if cursor.is_symlink():
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    plugin_id,
                    field,
                    "symlinks are not allowed in scaffold target path",
                )
            parent = cursor.parent
            if parent == cursor:
                break
            missing_parts.append(cursor.name)
            cursor = parent
        if cursor.is_symlink():
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                plugin_id,
                field,
                "symlinks are not allowed in scaffold target path",
            )
        base = cursor.resolve()
        walk = base
        for part in reversed(missing_parts):
            walk = walk / part
            if walk.is_symlink():
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    plugin_id,
                    field,
                    "symlinks are not allowed in scaffold target path",
                )
            walk.mkdir(exist_ok=True)
            if walk.is_symlink() or not walk.resolve().is_relative_to(base):
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    plugin_id,
                    field,
                    "symlinks are not allowed in scaffold target path",
                )
    return root.resolve()


@contextmanager
def _parent_fd(
    root: Path, rel: Path, *, plugin_id: str, field: str, create: bool = False,
) -> Iterator[int]:
    """Keep every lookup relative to a pinned directory, including rollback."""
    if rel.is_absolute() or not rel.parts or ".." in rel.parts:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, plugin_id, field, "path must stay inside plugin directory",
        )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        parent = os.open(root.anchor, flags)
        try:
            for index, part in enumerate((*root.parts[1:], *rel.parts[:-1]), 1):
                try:
                    child = os.open(part, flags, dir_fd=parent)
                except FileNotFoundError:
                    if not create or index < len(root.parts):
                        raise
                    os.mkdir(part, mode=0o700, dir_fd=parent)
                    child = os.open(part, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            yield parent
        finally:
            os.close(parent)
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.EMLINK):
            raise
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, plugin_id, field, "symlink or unsafe plugin path",
        ) from exc


def _ensure_safe_dir(root: Path, directory: Path, *, plugin_id: str, field: str) -> None:
    resolved = _ensure_safe_root(root, plugin_id=plugin_id, field=field)
    relative = directory.relative_to(root) / ".leaf"
    with _parent_fd(resolved, relative, plugin_id=plugin_id, field=field, create=True):
        return


def _check_leaf(fd: int, plugin_id: str, field: str) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, plugin_id, field, "expected a single-link regular plugin file",
        )


def _read_bytes_nofollow(path: Path, *, root: Path, plugin_id: str, field: str) -> bytes | None:
    rel = path.relative_to(root)
    try:
        with _parent_fd(root, rel, plugin_id=plugin_id, field=field) as parent:
            fd = os.open(rel.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as handle:
                _check_leaf(fd, plugin_id, field)
                return handle.read()
    except FileNotFoundError:
        return None


def _write_bytes_nofollow(path: Path, data: bytes, *, root: Path, plugin_id: str, field: str) -> None:
    rel = path.relative_to(root)
    with _parent_fd(root, rel, plugin_id=plugin_id, field=field, create=True) as parent:
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(rel.name, flags, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as handle:
            _check_leaf(fd, plugin_id, field)
            os.ftruncate(fd, 0)
            handle.write(data)


def scaffold_plugin(
    project_root: Path,
    plugin_id: str = "craftax",
    *,
    overwrite: bool = False,
    agent_usable: bool = False,
) -> ScaffoldResult:
    """Generate a working offline `.synth/plugins/<plugin_id>/` Craftax plugin project."""
    if not plugin_id or "/" in plugin_id or "\\" in plugin_id or plugin_id in (".", ".."):
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            plugin_id,
            "invalid plugin_id",
        )
    resolved_project = _ensure_safe_root(project_root, plugin_id=plugin_id, field=str(project_root))
    plugins_base = resolved_project / ".synth" / "plugins"
    plugin_dir = project_root / ".synth" / "plugins" / plugin_id
    for ancestor in (project_root / ".synth", project_root / ".synth" / "plugins", plugin_dir):
        if ancestor.is_symlink():
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                plugin_id,
                str(ancestor),
                "symlinks are not allowed in scaffold target path",
            )
    if not plugin_dir.resolve().is_relative_to(plugins_base.resolve()):
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            str(plugin_dir),
            "target plugin directory escapes project root",
        )
    if plugin_dir.exists() and not overwrite:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            str(plugin_dir),
            "target plugin directory already exists (pass overwrite=True to replace)",
        )
    files_map = craftax_scaffold_files(plugin_id, agent_usable=agent_usable)
    resolved_plugin_dir = plugins_base / plugin_id
    written: list[Path] = []
    for rel, content in sorted(files_map.items()):
        dest = resolved_plugin_dir / rel
        _write_bytes_nofollow(dest, content.encode("utf-8"), root=resolved_project, plugin_id=plugin_id, field=rel)
        written.append(plugin_dir / rel)
    manifest = load_plugin_manifest(plugin_dir)
    assert_no_private_sdk_imports(plugin_dir, plugin_id=manifest.id)
    digest = compute_plugin_tree_digest(plugin_dir)
    return ScaffoldResult(
        plugin_id=manifest.id,
        plugin_dir=plugin_dir,
        files=tuple(written),
        manifest=manifest,
        content_digest=digest,
    )


def preview_local_change(
    plugin_dir: Path, updated_files: Mapping[str, str]
) -> LocalChangePreview:
    """Preview unified diffs, grant changes, and compute exposure BEFORE writing or reloading."""
    if plugin_dir.is_symlink():
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_dir.name,
            str(plugin_dir),
            "plugin directory must not be a symlink",
        )
    before_manifest = load_plugin_manifest(plugin_dir)
    before_digest = compute_plugin_tree_digest(plugin_dir)

    # Validate candidate paths and synthesize candidate manifest in memory without writing.
    root = plugin_dir.resolve()
    diffs: dict[str, str] = {}
    views_toml: dict[str, str] = {}
    views_dir = root / "views"
    if views_dir.is_symlink():
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            before_manifest.id,
            "views",
            "symlinks are not allowed inside plugin directory",
        )
    if views_dir.is_dir():
        for vf in sorted(views_dir.glob("*.toml")):
            rel_view = f"views/{vf.name}"
            view_bytes = _read_bytes_nofollow(vf, root=root, plugin_id=before_manifest.id, field=rel_view)
            if view_bytes is not None:
                views_toml[rel_view] = view_bytes.decode("utf-8")

    plugin_toml_bytes = _read_bytes_nofollow(
        root / "plugin.toml", root=root, plugin_id=before_manifest.id, field="plugin.toml"
    )
    if plugin_toml_bytes is None:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            before_manifest.id,
            "plugin.toml",
            "plugin.toml is missing",
        )
    plugin_toml_text = plugin_toml_bytes.decode("utf-8")
    for rel, new_text in sorted(updated_files.items()):
        target = _reject_symlink_chain(root, Path(rel), plugin_id=before_manifest.id, field=rel)
        old_bytes = _read_bytes_nofollow(target, root=root, plugin_id=before_manifest.id, field=rel)
        old_text = old_bytes.decode("utf-8") if old_bytes is not None else ""
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )
        diffs[rel] = "".join(diff_lines)
        if rel == "plugin.toml":
            plugin_toml_text = new_text
        elif rel.startswith("views/") and rel.endswith(".toml"):
            views_toml[rel] = new_text

    candidate_manifest = parse_plugin_manifest(plugin_toml_text, views_toml=views_toml)

    # Compute projected digest without mutating the directory.
    hasher = hashlib.sha256()
    projected_contents: dict[str, bytes] = {}
    for existing in sorted(root.rglob("*")):
        if "__pycache__" in existing.parts or existing.suffix == ".pyc":
            continue
        if existing.is_symlink() or not existing.is_file():
            continue
        if not existing.resolve().is_relative_to(root):
            continue
        rel_existing = existing.relative_to(root)
        if any((root.joinpath(*rel_existing.parts[:idx])).is_symlink() for idx in range(1, len(rel_existing.parts) + 1)):
            continue
        existing_bytes = _read_bytes_nofollow(
            existing, root=root, plugin_id=before_manifest.id, field=rel_existing.as_posix()
        )
        if existing_bytes is not None:
            projected_contents[rel_existing.as_posix()] = existing_bytes
    for rel, new_text in updated_files.items():
        projected_contents[Path(rel).as_posix()] = new_text.encode("utf-8")
    for rel in sorted(projected_contents):
        file_digest = hashlib.sha256(projected_contents[rel]).hexdigest()
        hasher.update(f"{rel}:{file_digest}\n".encode())
    after_digest = hasher.hexdigest()

    added = candidate_manifest.grants.capabilities - before_manifest.grants.capabilities
    removed = before_manifest.grants.capabilities - candidate_manifest.grants.capabilities
    widens = bool(
        added
        or (candidate_manifest.grants.network and not before_manifest.grants.network)
        or (
            candidate_manifest.grants.workspace_access.value
            != before_manifest.grants.workspace_access.value
            and candidate_manifest.grants.workspace_access.value == "read_write"
        )
        or (
            (candidate_manifest.grants.max_compute_usd or 0.0)
            > (before_manifest.grants.max_compute_usd or 0.0)
        )
    )
    return LocalChangePreview(
        plugin_id=before_manifest.id,
        before_digest=before_digest,
        after_digest=after_digest,
        unified_diffs=diffs,
        added_capabilities=added,
        removed_capabilities=removed,
        widens_grants=widens,
        compute_exposure_before=f"{before_manifest.grants.compute_mode.value} (max_usd={before_manifest.grants.max_compute_usd})",
        compute_exposure_after=f"{candidate_manifest.grants.compute_mode.value} (max_usd={candidate_manifest.grants.max_compute_usd})",
        candidate_manifest=candidate_manifest,
    )


def apply_local_change(
    plugin_dir: Path,
    updated_files: Mapping[str, str],
    *,
    expected_after_digest: str,
    host: LocalPluginHost | None = None,
    approved_grants: frozenset[Capability] | None = None,
) -> LocalChangeReceipt:
    """Apply an approved local change (bound to exact preview digest) and optionally reload."""
    preview = preview_local_change(plugin_dir, updated_files)
    if preview.after_digest != expected_after_digest:
        raise SdkValidationError(
            SdkErrorCode.RELOAD_FAILED,
            preview.plugin_id,
            "digest",
            "candidate change digest does not match approved preview digest",
            expected=expected_after_digest,
            actual=preview.after_digest,
        )
    root = plugin_dir.resolve()
    prior_bytes: dict[str, bytes | None] = {}
    for rel, new_text in sorted(updated_files.items()):
        dest = _reject_symlink_chain(root, Path(rel), plugin_id=preview.plugin_id, field=rel)
        prior_bytes[rel] = _read_bytes_nofollow(dest, root=root, plugin_id=preview.plugin_id, field=rel)
        _write_bytes_nofollow(dest, new_text.encode("utf-8"), root=root, plugin_id=preview.plugin_id, field=rel)
    try:
        assert_no_private_sdk_imports(root, plugin_id=preview.plugin_id)
        reload_receipt = (
            host.reload(preview.plugin_id, approved_grants=approved_grants)
            if host is not None
            else None
        )
    except SdkValidationError:
        for rel, old_data in prior_bytes.items():
            dest = root / rel
            if dest.is_symlink():
                continue
            if old_data is None:
                with _parent_fd(root, Path(rel), plugin_id=preview.plugin_id, field=rel) as parent:
                    os.unlink(dest.name, dir_fd=parent)
            else:
                _write_bytes_nofollow(dest, old_data, root=root, plugin_id=preview.plugin_id, field=rel)
        raise
    return LocalChangeReceipt(
        plugin_id=preview.plugin_id,
        before_digest=preview.before_digest,
        after_digest=compute_plugin_tree_digest(root),
        updated_files=tuple(sorted(updated_files)),
        reload_receipt=reload_receipt,
    )
