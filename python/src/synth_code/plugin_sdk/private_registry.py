"""An offline folder of published packages, with pinned digests and a list of revoked releases."""

from __future__ import annotations

import json
import os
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
        ext = ".tar.gz" if bundle_format is BundleFormat.TAR_GZ else ".zip"
        rel = f"packages/{manifest.id}/{manifest.version}{ext}"
        archive_path = self.root / rel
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
        rec = RevocationRecord(
            plugin_id=plugin_id,
            version=version,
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
        index = json.loads(self._index_path.read_text(encoding="utf-8"))
        for raw in index.get("entries", []):
            if raw["plugin_id"] == plugin_id and raw["version"] == version:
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
                return self.root / entry.archive_relpath, entry
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID,
            f"{plugin_id}@{version}",
            "release not found in private registry",
        )
