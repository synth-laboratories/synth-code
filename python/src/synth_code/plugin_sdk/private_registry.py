"""An offline folder of published packages, with pinned digests and a list of revoked releases."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bundle import build_bundle
from .bundle_models import (
    BundleFormat,
    PackageCompatibility,
    PackageError,
    PackageErrorCode,
    PackageProvenance,
    RegistryEntry,
    RevocationRecord,
)
from .contracts import PluginKind
from .manifest import load_plugin_manifest

__all__ = ("PrivateRegistry", "atomic_write_json")

_PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}\Z")


def _validate_plugin_id(plugin_id: object) -> str:
    if (
        not isinstance(plugin_id, str)
        or not plugin_id
        or "\x00" in plugin_id
        or "/" in plugin_id
        or "\\" in plugin_id
        or ".." in plugin_id
        or not _PLUGIN_ID_RE.fullmatch(plugin_id)
    ):
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH,
            str(plugin_id),
            "invalid plugin_id (path separators and traversal segments are forbidden)",
        )
    return plugin_id


def _validate_version(version: object, *, subject: str) -> str:
    if (
        not isinstance(version, str)
        or not version
        or "\x00" in version
        or "/" in version
        or "\\" in version
        or ".." in version
        or not _VERSION_RE.fullmatch(version)
    ):
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH,
            subject,
            "invalid version (path separators and traversal segments are forbidden)",
        )
    return version


def _resolve_safe_archive_path(root: Path, relpath: object, *, subject: str) -> Path:
    if (
        not isinstance(relpath, str)
        or not relpath
        or "\x00" in relpath
        or "\\" in relpath
    ):
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH,
            subject,
            "invalid archive_relpath in private registry",
        )
    rel_path = Path(relpath)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH,
            subject,
            "archive_relpath escapes private registry root",
        )
    canonical_root = root.resolve()
    current = canonical_root
    for part in rel_path.parts:
        current = current / part
        if current.is_symlink():
            raise PackageError(
                PackageErrorCode.UNSAFE_PATH,
                subject,
                "symlink escape in private registry archive path is forbidden",
            )
    resolved = (canonical_root / rel_path).resolve(strict=False)
    if not resolved.is_relative_to(canonical_root):
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH,
            subject,
            "resolved archive path escapes private registry root",
        )
    return resolved


def atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


class PrivateRegistry:
    """Offline filesystem private registry with pinned entries and revocation list."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._index_path = self.root / "index.json"
        self._revocations_path = self.root / "revocations.json"
        if not self._index_path.exists():
            atomic_write_json(self._index_path, {"schema": "synth-plugin-registry/v1", "entries": []})
        if not self._revocations_path.exists():
            atomic_write_json(
                self._revocations_path, {"schema": "synth-plugin-revocations/v1", "revocations": []}
            )

    def publish(
        self,
        plugin_dir: Path,
        *,
        publisher: str = "private-registry",
        bundle_format: BundleFormat = BundleFormat.TAR_GZ,
        available_dependencies: Mapping[str, str] | None = None,
    ) -> RegistryEntry:
        manifest = load_plugin_manifest(plugin_dir)
        plugin_id = _validate_plugin_id(manifest.id)
        version = _validate_version(manifest.version, subject=f"{plugin_id}@{manifest.version}")
        ext = ".tar.gz" if bundle_format is BundleFormat.TAR_GZ else ".zip"
        rel = f"packages/{plugin_id}/{version}{ext}"
        archive_path = _resolve_safe_archive_path(self.root, rel, subject=f"{plugin_id}@{version}")
        prov = PackageProvenance(
            source_type="private_registry",
            source_uri=f"registry://{self.root.name}/{rel}",
            publisher=publisher,
            built_at=datetime.now(UTC).isoformat(),
        )
        meta = build_bundle(
            plugin_dir,
            archive_path,
            bundle_format=bundle_format,
            provenance=prov,
            available_dependencies=available_dependencies,
        )
        index = json.loads(self._index_path.read_text(encoding="utf-8"))
        entries = [
            e
            for e in index["entries"]
            if not (e["plugin_id"] == meta.plugin_id and e["version"] == meta.version)
        ]
        entries.append(
            {
                "plugin_id": meta.plugin_id,
                "version": meta.version,
                "content_digest": meta.content_digest,
                "archive_relpath": rel,
                "kind": meta.kind.value,
                "executable": meta.executable,
                "provenance": meta.provenance.to_dict(),
                "compatibility": meta.compatibility.to_dict(),
            }
        )
        index["entries"] = sorted(entries, key=lambda e: (e["plugin_id"], e["version"]))
        atomic_write_json(self._index_path, index)
        return RegistryEntry(
            plugin_id=meta.plugin_id,
            version=meta.version,
            content_digest=meta.content_digest,
            archive_relpath=rel,
            kind=meta.kind,
            executable=meta.executable,
            provenance=meta.provenance,
            compatibility=meta.compatibility,
        )

    def revoke(
        self,
        plugin_id: str,
        *,
        version: str | None = None,
        content_digest: str | None = None,
        reason: str,
    ) -> RevocationRecord:
        clean_id = _validate_plugin_id(plugin_id)
        clean_version = (
            _validate_version(version, subject=f"{clean_id}@{version}")
            if version is not None
            else None
        )
        rec = RevocationRecord(
            plugin_id=clean_id,
            version=clean_version,
            content_digest=content_digest,
            reason=reason,
            revoked_at=datetime.now(UTC).isoformat(),
        )
        doc = json.loads(self._revocations_path.read_text(encoding="utf-8"))
        doc["revocations"].append(
            {
                "plugin_id": rec.plugin_id,
                "version": rec.version,
                "content_digest": rec.content_digest,
                "reason": rec.reason,
                "revoked_at": rec.revoked_at,
            }
        )
        atomic_write_json(self._revocations_path, doc)
        return rec

    def revocation_sets(self) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
        doc = json.loads(self._revocations_path.read_text(encoding="utf-8"))
        digests: set[str] = set()
        releases: set[tuple[str, str]] = set()
        for item in doc.get("revocations", []):
            if item.get("content_digest"):
                digests.add(str(item["content_digest"]))
            if item.get("plugin_id") and item.get("version"):
                releases.add((str(item["plugin_id"]), str(item["version"])))
        return frozenset(digests), frozenset(releases)

    def resolve(self, plugin_id: str, version: str) -> tuple[Path, RegistryEntry]:
        clean_id = _validate_plugin_id(plugin_id)
        clean_version = _validate_version(version, subject=f"{clean_id}@{version}")
        index = json.loads(self._index_path.read_text(encoding="utf-8"))
        for raw in index.get("entries", []):
            if raw["plugin_id"] == clean_id and raw["version"] == clean_version:
                entry = RegistryEntry(
                    plugin_id=raw["plugin_id"],
                    version=raw["version"],
                    content_digest=raw["content_digest"],
                    archive_relpath=raw["archive_relpath"],
                    kind=PluginKind(raw["kind"]),
                    executable=bool(raw["executable"]),
                    provenance=PackageProvenance.from_dict(raw["provenance"]),
                    compatibility=PackageCompatibility.from_dict(raw["compatibility"]),
                )
                resolved_path = _resolve_safe_archive_path(
                    self.root,
                    entry.archive_relpath,
                    subject=f"{clean_id}@{clean_version}",
                )
                return resolved_path, entry
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID,
            f"{clean_id}@{clean_version}",
            "release not found in private registry",
        )
