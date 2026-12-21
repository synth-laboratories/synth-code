"""Private offline registry and transactional PackageManager with crash recovery and rollback (SUB-604)."""

from __future__ import annotations

import hmac
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bundle import DEFAULT_HOST_DEPS, build_bundle, verify_bundle
from .bundle_models import (
    BUNDLE_LOCK_FILENAME,
    BUNDLE_SCHEMA_VERSION,
    BundleFormat,
    BundleMetadata,
    GrantDiff,
    InstalledPackageRecord,
    InstallPreview,
    LockedDependency,
    PackageCompatibility,
    PackageError,
    PackageErrorCode,
    PackageProvenance,
    RecoveryReceipt,
    RegistryEntry,
    RemovalReceipt,
    ResolvedDependency,
    RevocationRecord,
    TrustDecision,
    VerifiedBundle,
)
from .contracts import (
    PUBLIC_SDK_API_VERSION,
    Capability,
    ComputeMode,
    GrantRequestSpec,
    PluginKind,
    WorkspaceAccess,
)
from .manifest import load_plugin_manifest

__all__ = (
    "BUNDLE_LOCK_FILENAME",
    "BUNDLE_SCHEMA_VERSION",
    "BundleFormat",
    "BundleMetadata",
    "GrantDiff",
    "InstallPreview",
    "InstalledPackageRecord",
    "LockedDependency",
    "PackageCompatibility",
    "PackageError",
    "PackageErrorCode",
    "PackageManager",
    "PackageProvenance",
    "PrivateRegistry",
    "RecoveryReceipt",
    "RegistryEntry",
    "RemovalReceipt",
    "ResolvedDependency",
    "RevocationRecord",
    "TrustDecision",
    "VerifiedBundle",
    "build_bundle",
    "verify_bundle",
)

_DEFAULT_HOST_DEPS = DEFAULT_HOST_DEPS

def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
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


# The reviewer of a trust decision the owner withdrew with `/plugins revoke` (10B).
REVOKED_REVIEWER = "owner_revoked"


class PrivateRegistry:
    """Offline filesystem private registry with pinned entries and revocation list."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._index_path = self.root / "index.json"
        self._revocations_path = self.root / "revocations.json"
        if not self._index_path.exists():
            _atomic_write_json(self._index_path, {"schema": "synth-plugin-registry/v1", "entries": []})
        if not self._revocations_path.exists():
            _atomic_write_json(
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
        _atomic_write_json(self._index_path, index)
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
        _atomic_write_json(self._revocations_path, doc)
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


# ---------------------------------------------------------------------------
# Stateful Transactional PackageManager
# ---------------------------------------------------------------------------


def _compute_grant_diff(
    before: GrantRequestSpec | None,
    before_approved: frozenset[Capability],
    after: GrantRequestSpec,
) -> GrantDiff:
    ws_before = before.workspace_access if before else WorkspaceAccess.NONE
    net_before = before.network if before else False
    comp_before = before.compute_mode if before else ComputeMode.DISABLED
    added = after.capabilities - before_approved
    removed = before_approved - after.capabilities
    unchanged = after.capabilities & before_approved
    ws_order = {WorkspaceAccess.NONE: 0, WorkspaceAccess.READ_ONLY: 1, WorkspaceAccess.READ_WRITE: 2}
    comp_order = {ComputeMode.DISABLED: 0, ComputeMode.ON_REQUEST: 1, ComputeMode.AUTO_BOUNDED: 2}
    widens = bool(
        added
        or ws_order[after.workspace_access] > ws_order[ws_before]
        or (after.network and not net_before)
        or comp_order[after.compute_mode] > comp_order[comp_before]
    )
    return GrantDiff(
        added_capabilities=added,
        removed_capabilities=removed,
        unchanged_capabilities=unchanged,
        workspace_access_before=ws_before,
        workspace_access_after=after.workspace_access,
        network_before=net_before,
        network_after=after.network,
        compute_mode_before=comp_before,
        compute_mode_after=after.compute_mode,
        widens_grants=widens,
    )


class PackageManager:
    """Offline transactional plugin package manager with crash recovery, rollback, and pinning."""

    def __init__(
        self,
        store_root: Path,
        *,
        host_version: str = "0.0.6",
        host_api_version: int = PUBLIC_SDK_API_VERSION,
        available_dependencies: Mapping[str, str] | None = None,
    ) -> None:
        self.store_root = store_root.resolve()
        self.host_version = host_version
        self.host_api_version = host_api_version
        self.available_dependencies = dict(_DEFAULT_HOST_DEPS)
        if available_dependencies:
            self.available_dependencies.update(available_dependencies)
        self._state_path = self.store_root / "state.json"
        self._versions_dir = self.store_root / "versions"
        self._staging_dir = self.store_root / "staging"
        self._journal_dir = self.store_root / "journal"
        self._user_data_dir = self.store_root / "user_data"
        for d in (self._versions_dir, self._staging_dir, self._journal_dir, self._user_data_dir):
            d.mkdir(parents=True, exist_ok=True)
        if not self._state_path.exists():
            _atomic_write_json(
                self._state_path, {"schema": "synth-plugin-store/v1", "active": {}, "history": {}}
            )
        self.last_recovery_receipts = self.recover_interrupted()

    def _read_state(self) -> dict[str, Any]:
        return json.loads(self._state_path.read_text(encoding="utf-8"))

    def _write_state(self, state: Mapping[str, Any]) -> None:
        _atomic_write_json(self._state_path, state)

    def user_data_dir(self, plugin_id: str) -> Path:
        path = self._user_data_dir / plugin_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def get_installed(self, plugin_id: str) -> InstalledPackageRecord | None:
        state = self._read_state()
        raw = state["active"].get(plugin_id)
        return InstalledPackageRecord.from_dict(raw) if raw is not None else None

    def withdraw_access(self, plugin_id: str) -> InstalledPackageRecord | None:
        """Withdraw the capabilities the owner approved at install/enable; the package stays installed.

        The record keeps its version and files; its trust decision is no longer approved, so no
        tool of it is served until the owner reviews and approves it again (10B).
        """
        state = self._read_state()
        raw = state["active"].get(plugin_id)
        if raw is None:
            return None
        record = InstalledPackageRecord.from_dict(raw)
        trust = record.trust_decision
        if not record.approved_grants or trust is None or not trust.approved:
            return None
        withdrawn = replace(
            record,
            approved_grants=frozenset(),
            trust_decision=replace(trust, approved=False, approved_capabilities=frozenset(), reviewer=REVOKED_REVIEWER,
                                   decided_at=""),
        )
        state["active"][plugin_id] = withdrawn.to_dict()
        self._write_state(state)
        return record

    def list_installed(self) -> tuple[InstalledPackageRecord, ...]:
        state = self._read_state()
        return tuple(
            InstalledPackageRecord.from_dict(state["active"][k])
            for k in sorted(state["active"])
        )

    def _resolve_source(
        self,
        source: Path | tuple[str, str],
        *,
        registry: PrivateRegistry | None,
        expected_digest: str | None,
    ) -> tuple[VerifiedBundle, str]:
        rev_digests, rev_releases = (
            registry.revocation_sets() if registry is not None else (frozenset(), frozenset())
        )
        if isinstance(source, tuple):
            if registry is None:
                raise PackageError(
                    PackageErrorCode.BUNDLE_INVALID,
                    f"{source[0]}@{source[1]}",
                    "private registry is required to resolve (plugin_id, version)",
                )
            archive_path, entry = registry.resolve(source[0], source[1])
            pin = expected_digest or entry.content_digest
            verified = verify_bundle(
                archive_path,
                expected_digest=pin,
                revoked_digests=rev_digests,
                revoked_releases=rev_releases,
                host_api_version=self.host_api_version,
                host_version=self.host_version,
                available_dependencies=self.available_dependencies,
            )
            return verified, entry.provenance.source_uri
        verified = verify_bundle(
            source,
            expected_digest=expected_digest,
            revoked_digests=rev_digests,
            revoked_releases=rev_releases,
            host_api_version=self.host_api_version,
            host_version=self.host_version,
            available_dependencies=self.available_dependencies,
        )
        return verified, str(source.resolve())

    def preview_install(
        self,
        source: Path | tuple[str, str],
        *,
        registry: PrivateRegistry | None = None,
        expected_digest: str | None = None,
    ) -> InstallPreview:
        verified, source_ref = self._resolve_source(
            source, registry=registry, expected_digest=expected_digest
        )
        meta = verified.metadata
        prior = self.get_installed(meta.plugin_id)
        prior_grants: GrantRequestSpec | None = None
        if prior is not None:
            prior_lock = Path(prior.install_dir) / BUNDLE_LOCK_FILENAME
            if prior_lock.is_file():
                prior_grants = BundleMetadata.from_dict(
                    json.loads(prior_lock.read_text(encoding="utf-8"))
                ).requested_grants
        grant_diff = _compute_grant_diff(
            prior_grants,
            prior.approved_grants if prior else frozenset(),
            meta.requested_grants,
        )
        resolved_deps = tuple(
            ResolvedDependency(
                package_id=d.package_id,
                version_range=d.version_range,
                resolved_version=d.resolved_version,
                optional=d.optional,
                satisfied=d.resolved_version is not None or d.optional,
            )
            for d in meta.dependency_lock
        )
        digest_changed = prior is None or prior.content_digest != meta.content_digest
        requires_trust = bool(
            meta.executable
            or (prior is not None and (grant_diff.widens_grants or digest_changed))
        )
        return InstallPreview(
            plugin_id=meta.plugin_id,
            version=meta.version,
            previous_version=prior.version if prior else None,
            source_format=verified.source_format,
            source_ref=source_ref,
            content_digest=meta.content_digest,
            previous_digest=prior.content_digest if prior else None,
            executable=meta.executable,
            kind=meta.kind,
            resolved_dependencies=resolved_deps,
            grant_diff=grant_diff,
            requires_trust_decision=requires_trust,
        )

    @staticmethod
    def _enforce_trust(preview: InstallPreview, meta: BundleMetadata, trust: TrustDecision | None) -> frozenset[Capability]:
        if preview.requires_trust_decision:
            if trust is None or not trust.approved:
                raise PackageError(
                    PackageErrorCode.TRUST_REQUIRED,
                    meta.plugin_id,
                    "explicit approved TrustDecision bound to exact content digest is required",
                    expected=meta.content_digest,
                )
            if not hmac.compare_digest(trust.expected_digest, meta.content_digest):
                raise PackageError(
                    PackageErrorCode.TRUST_REQUIRED,
                    meta.plugin_id,
                    "TrustDecision digest does not match candidate content digest; grants never carry across unapproved changes",
                    expected=meta.content_digest,
                    actual=trust.expected_digest,
                )
            missing = meta.requested_grants.capabilities - trust.approved_capabilities
            if missing:
                raise PackageError(
                    PackageErrorCode.GRANTS_NOT_APPROVED,
                    meta.plugin_id,
                    f"TrustDecision did not approve required capabilities {sorted(c.value for c in missing)}",
                )
            return frozenset(meta.requested_grants.capabilities)
        if trust is not None and trust.approved:
            if not hmac.compare_digest(trust.expected_digest, meta.content_digest):
                raise PackageError(
                    PackageErrorCode.TRUST_REQUIRED,
                    meta.plugin_id,
                    "TrustDecision digest mismatch",
                    expected=meta.content_digest,
                    actual=trust.expected_digest,
                )
            return frozenset(meta.requested_grants.capabilities & trust.approved_capabilities)
        return frozenset(meta.requested_grants.capabilities)

    def _materialize_payload(self, dest: Path, verified: VerifiedBundle) -> None:
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in sorted(verified.payload_files.items()):
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        lock_bytes = json.dumps(verified.metadata.to_dict(), indent=2, sort_keys=True).encode("utf-8") + b"\n"
        (dest / BUNDLE_LOCK_FILENAME).write_bytes(lock_bytes)

    def install(
        self,
        source: Path | tuple[str, str],
        *,
        trust: TrustDecision | None = None,
        registry: PrivateRegistry | None = None,
        expected_digest: str | None = None,
    ) -> InstalledPackageRecord:
        verified, source_ref = self._resolve_source(
            source, registry=registry, expected_digest=expected_digest
        )
        meta = verified.metadata
        if self.get_installed(meta.plugin_id) is not None:
            raise PackageError(
                PackageErrorCode.ALREADY_INSTALLED,
                meta.plugin_id,
                "plugin is already installed; use upgrade()",
            )
        preview = self.preview_install(source, registry=registry, expected_digest=expected_digest)
        approved_grants = self._enforce_trust(preview, meta, trust)

        version_dir = self._versions_dir / meta.plugin_id / f"{meta.version}-{meta.content_digest[:12]}"
        self._materialize_payload(version_dir, verified)
        self.user_data_dir(meta.plugin_id)

        record = InstalledPackageRecord(
            plugin_id=meta.plugin_id,
            version=meta.version,
            kind=meta.kind,
            executable=meta.executable,
            content_digest=meta.content_digest,
            install_dir=str(version_dir),
            source_ref=source_ref,
            approved_grants=approved_grants,
            trust_decision=trust,
            installed_at=datetime.now(UTC).isoformat(),
            dependency_lock=meta.dependency_lock,
        )
        state = self._read_state()
        state["active"][meta.plugin_id] = record.to_dict()
        state["history"].setdefault(meta.plugin_id, [])
        self._write_state(state)
        return record

    def upgrade(
        self,
        plugin_id: str,
        source: Path | tuple[str, str],
        *,
        trust: TrustDecision | None = None,
        registry: PrivateRegistry | None = None,
        expected_digest: str | None = None,
        _fault_hook: Callable[[str], None] | None = None,
    ) -> InstalledPackageRecord:
        prior = self.get_installed(plugin_id)
        if prior is None:
            raise PackageError(
                PackageErrorCode.NOT_INSTALLED, plugin_id, "cannot upgrade an uninstalled plugin"
            )
        verified, source_ref = self._resolve_source(
            source, registry=registry, expected_digest=expected_digest
        )
        meta = verified.metadata
        if meta.plugin_id != plugin_id:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                plugin_id,
                f"upgrade bundle plugin_id {meta.plugin_id!r} does not match {plugin_id!r}",
            )
        preview = self.preview_install(source, registry=registry, expected_digest=expected_digest)
        approved_grants = self._enforce_trust(preview, meta, trust)

        tx_id = f"tx-{uuid.uuid4().hex[:12]}"
        stage_dir = self._staging_dir / tx_id
        target_dir = self._versions_dir / meta.plugin_id / f"{meta.version}-{meta.content_digest[:12]}"
        journal_path = self._journal_dir / f"{tx_id}.json"
        journal: dict[str, Any] = {
            "tx_id": tx_id,
            "plugin_id": plugin_id,
            "phase": "staging",
            "previous": prior.to_dict(),
            "candidate_version": meta.version,
            "candidate_digest": meta.content_digest,
            "stage_dir": str(stage_dir),
            "target_dir": str(target_dir),
        }
        _atomic_write_json(journal_path, journal)

        self._materialize_payload(stage_dir, verified)
        if _fault_hook is not None:
            _fault_hook("after_staging")

        journal["phase"] = "switching"
        _atomic_write_json(journal_path, journal)
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(stage_dir), str(target_dir))
        if _fault_hook is not None:
            _fault_hook("before_commit")

        record = InstalledPackageRecord(
            plugin_id=meta.plugin_id,
            version=meta.version,
            kind=meta.kind,
            executable=meta.executable,
            content_digest=meta.content_digest,
            install_dir=str(target_dir),
            source_ref=source_ref,
            approved_grants=approved_grants,
            trust_decision=trust,
            installed_at=datetime.now(UTC).isoformat(),
            dependency_lock=meta.dependency_lock,
        )
        state = self._read_state()
        history = state["history"].setdefault(plugin_id, [])
        history.append(prior.to_dict())
        state["active"][plugin_id] = record.to_dict()
        self._write_state(state)

        journal["phase"] = "committed"
        _atomic_write_json(journal_path, journal)
        journal_path.unlink(missing_ok=True)
        return record

    def recover_interrupted(self) -> tuple[RecoveryReceipt, ...]:
        """Recover any interrupted upgrades to the last verified working version."""
        receipts: list[RecoveryReceipt] = []
        for journal_path in sorted(self._journal_dir.glob("*.json")):
            tx = json.loads(journal_path.read_text(encoding="utf-8"))
            phase = str(tx.get("phase", "unknown"))
            if phase == "committed":
                journal_path.unlink(missing_ok=True)
                continue
            plugin_id = str(tx["plugin_id"])
            previous_raw = tx.get("previous")
            cleaned = False
            stage_dir = Path(tx["stage_dir"])
            if stage_dir.exists():
                shutil.rmtree(stage_dir)
                cleaned = True
            target_dir = Path(tx["target_dir"])
            if previous_raw is not None:
                prev_rec = InstalledPackageRecord.from_dict(previous_raw)
                if target_dir.exists() and str(target_dir) != prev_rec.install_dir:
                    shutil.rmtree(target_dir)
                    cleaned = True
                # Verify previous working version is still intact on disk before restoring.
                verify_bundle(
                    Path(prev_rec.install_dir),
                    expected_digest=prev_rec.content_digest,
                    host_api_version=self.host_api_version,
                    host_version=self.host_version,
                    available_dependencies=self.available_dependencies,
                )
                state = self._read_state()
                state["active"][plugin_id] = prev_rec.to_dict()
                self._write_state(state)
                receipts.append(
                    RecoveryReceipt(
                        tx_id=str(tx["tx_id"]),
                        plugin_id=plugin_id,
                        recovered_to_version=prev_rec.version,
                        recovered_to_digest=prev_rec.content_digest,
                        interrupted_phase=phase,
                        cleaned_staging=cleaned,
                    )
                )
            else:
                receipts.append(
                    RecoveryReceipt(
                        tx_id=str(tx["tx_id"]),
                        plugin_id=plugin_id,
                        recovered_to_version=None,
                        recovered_to_digest=None,
                        interrupted_phase=phase,
                        cleaned_staging=cleaned,
                    )
                )
            journal_path.unlink(missing_ok=True)
        return tuple(receipts)

    def rollback(
        self,
        plugin_id: str,
        *,
        trust: TrustDecision | None = None,
        registry: PrivateRegistry | None = None,
    ) -> InstalledPackageRecord:
        state = self._read_state()
        history: list[dict[str, Any]] = state["history"].get(plugin_id, [])
        if not history:
            raise PackageError(
                PackageErrorCode.ROLLBACK_UNAVAILABLE,
                plugin_id,
                "no previous installed version available for rollback",
            )
        prev = InstalledPackageRecord.from_dict(history[-1])
        rev_digests, rev_releases = (
            registry.revocation_sets() if registry is not None else (frozenset(), frozenset())
        )
        verify_bundle(
            Path(prev.install_dir),
            expected_digest=prev.content_digest,
            revoked_digests=rev_digests,
            revoked_releases=rev_releases,
            host_api_version=self.host_api_version,
            host_version=self.host_version,
            available_dependencies=self.available_dependencies,
        )
        effective_trust = trust or prev.trust_decision
        if prev.executable:
            if (
                effective_trust is None
                or not effective_trust.approved
                or not hmac.compare_digest(effective_trust.expected_digest, prev.content_digest)
            ):
                raise PackageError(
                    PackageErrorCode.TRUST_REQUIRED,
                    plugin_id,
                    "rollback target requires a TrustDecision bound to its content digest",
                    expected=prev.content_digest,
                )
        restored = InstalledPackageRecord(
            plugin_id=prev.plugin_id,
            version=prev.version,
            kind=prev.kind,
            executable=prev.executable,
            content_digest=prev.content_digest,
            install_dir=prev.install_dir,
            source_ref=prev.source_ref,
            approved_grants=prev.approved_grants,
            trust_decision=effective_trust,
            installed_at=datetime.now(UTC).isoformat(),
            dependency_lock=prev.dependency_lock,
        )
        state["history"][plugin_id] = history[:-1]
        state["active"][plugin_id] = restored.to_dict()
        self._write_state(state)
        return restored

    def remove(
        self, plugin_id: str, *, preserve_user_data: bool = True
    ) -> RemovalReceipt:
        state = self._read_state()
        raw = state["active"].pop(plugin_id, None)
        if raw is None:
            raise PackageError(
                PackageErrorCode.NOT_INSTALLED, plugin_id, "plugin is not installed"
            )
        rec = InstalledPackageRecord.from_dict(raw)
        state["history"].pop(plugin_id, None)
        self._write_state(state)
        pkg_versions_dir = self._versions_dir / plugin_id
        if pkg_versions_dir.exists():
            shutil.rmtree(pkg_versions_dir)
        udir = self._user_data_dir / plugin_id
        if not preserve_user_data and udir.exists():
            shutil.rmtree(udir)
        return RemovalReceipt(
            plugin_id=plugin_id,
            removed_version=rec.version,
            removed_digest=rec.content_digest,
            user_data_preserved=preserve_user_data,
            user_data_dir=udir,
        )

    def verify_installed(
        self, plugin_id: str, *, registry: PrivateRegistry | None = None
    ) -> VerifiedBundle:
        """Re-verify an installed package's digest and revocation state (e.g., on offline restart)."""
        rec = self.get_installed(plugin_id)
        if rec is None:
            raise PackageError(
                PackageErrorCode.NOT_INSTALLED, plugin_id, "plugin is not installed"
            )
        rev_digests, rev_releases = (
            registry.revocation_sets() if registry is not None else (frozenset(), frozenset())
        )
        return verify_bundle(
            Path(rec.install_dir),
            expected_digest=rec.content_digest,
            revoked_digests=rev_digests,
            revoked_releases=rev_releases,
            host_api_version=self.host_api_version,
            host_version=self.host_version,
            available_dependencies=self.available_dependencies,
        )
