"""Offline public plugin scaffolding, Craftax authoring fixture, and local diff/apply tools."""

from __future__ import annotations

import difflib
import hashlib
from collections.abc import Mapping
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



def scaffold_plugin(
    project_root: Path,
    plugin_id: str = "craftax",
    *,
    overwrite: bool = False,
) -> ScaffoldResult:
    """Generate a working offline `.synth/plugins/<plugin_id>/` Craftax plugin project."""
    plugin_dir = project_root / ".synth" / "plugins" / plugin_id
    if plugin_dir.exists() and not overwrite:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            str(plugin_dir),
            "target plugin directory already exists (pass overwrite=True to replace)",
        )
    files_map = craftax_scaffold_files(plugin_id)
    written: list[Path] = []
    for rel, content in sorted(files_map.items()):
        dest = plugin_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written.append(dest)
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
    before_manifest = load_plugin_manifest(plugin_dir)
    before_digest = compute_plugin_tree_digest(plugin_dir)

    # Validate candidate paths and synthesize candidate manifest in memory without writing.
    root = plugin_dir.resolve()
    diffs: dict[str, str] = {}
    views_toml: dict[str, str] = {}
    views_dir = root / "views"
    if views_dir.is_dir():
        for vf in sorted(views_dir.glob("*.toml")):
            views_toml[f"views/{vf.name}"] = vf.read_text(encoding="utf-8")

    plugin_toml_text = (root / "plugin.toml").read_text(encoding="utf-8")
    for rel, new_text in sorted(updated_files.items()):
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                before_manifest.id,
                rel,
                "updated file path must stay inside plugin directory",
            )
        target = root / rel
        old_text = target.read_text(encoding="utf-8") if target.is_file() else ""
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
    import hashlib

    hasher = hashlib.sha256()
    projected_contents: dict[str, bytes] = {}
    for existing in sorted(root.rglob("*")):
        if "__pycache__" in existing.parts or existing.suffix == ".pyc":
            continue
        if existing.is_symlink() or not existing.is_file():
            continue
        projected_contents[existing.relative_to(root).as_posix()] = existing.read_bytes()
    for rel, new_text in updated_files.items():
        projected_contents[Path(rel).as_posix()] = new_text.encode("utf-8")
    for rel in sorted(projected_contents):
        file_digest = hashlib.sha256(projected_contents[rel]).hexdigest()
        hasher.update(f"{rel}:{file_digest}\n".encode("utf-8"))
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
        dest = root / rel
        prior_bytes[rel] = dest.read_bytes() if dest.is_file() else None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(new_text, encoding="utf-8")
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
            if old_data is None:
                dest.unlink(missing_ok=True)
            else:
                dest.write_bytes(old_data)
        raise
    return LocalChangeReceipt(
        plugin_id=preview.plugin_id,
        before_digest=preview.before_digest,
        after_digest=compute_plugin_tree_digest(root),
        updated_files=tuple(sorted(updated_files)),
        reload_receipt=reload_receipt,
    )
