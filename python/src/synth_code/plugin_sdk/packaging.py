"""Private offline registry and transactional PackageManager with crash recovery and rollback (SUB-604)."""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import shutil
import stat
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from .. import project_file
from ..companion.storage import decode
from ..versioning import HOST_RELEASE
from .approvals import ApprovalBook, StoreApprovals, approves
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
    WorkspaceAccess,
)
from .manifest import load_plugin_manifest
from .private_registry import PrivateRegistry, atomic_write_json
from .store_layout import STATE_FILE, StoreLayout
from .store_recovery import JOURNALS_MAX, Interrupted, UpdatePhase, read_interrupted

# The runtime reads the same file and stops at the same size (`package_files._FILE_BYTES_MAX`).
STATE_BYTES_MAX: Final = 256 * 1024

__all__ = (
    "BUNDLE_LOCK_FILENAME",
    "BUNDLE_SCHEMA_VERSION",
    "STATE_FILE",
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

# The reviewer of a trust decision the owner withdrew with `/plugins revoke` (10B).
REVOKED_REVIEWER = "owner_revoked"
# Of a package that asks for nothing: adding it to the project was the whole decision.
_ADDED_REVIEWER: Final = "owner_added"
_STATE_SCHEMA: Final = "synth-plugin-store/v1"
_LOCK_FILENAME: Final = ".store.lock"


def _fsync_dir(directory: Path) -> None:
    """Flush directory metadata so atomic renames and unlinks survive power loss."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Stateful Transactional PackageManager
# ---------------------------------------------------------------------------


def _listed(record: InstalledPackageRecord) -> dict[str, object]:
    """RECORD as the project's store keeps it: what is installed, without anybody's approval."""
    return replace(record, approved_grants=frozenset(), trust_decision=None).to_dict()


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
    """Offline transactional plugin package manager with crash recovery, rollback, and pinning.

    The store lies in the project and is read as somebody else's text: `StoreLayout` builds every
    path, and `ApprovalBook` alone says what this person approved.
    """

    def __init__(
        self,
        store_root: Path,
        *,
        host_version: str = HOST_RELEASE,
        host_api_version: int = PUBLIC_SDK_API_VERSION,
        available_dependencies: Mapping[str, str] | None = None,
        approvals: ApprovalBook | None = None,
    ) -> None:
        self.layout = StoreLayout(store_root)
        self.store_root = self.layout.root
        self.approvals = ApprovalBook.of_person() if approvals is None else approvals
        self.host_version = host_version
        self.host_api_version = host_api_version
        self._host_dependencies = {**_DEFAULT_HOST_DEPS, **(available_dependencies or {})}
        self._thread_lock = threading.RLock()
        self._lock_depth = 0
        self.last_recovery_receipts, self._refused_notes = self.recover_interrupted()

    @contextmanager
    def _store_lock(self) -> Iterator[None]:
        """Serialize store mutations and crash recovery under an exclusive flock on .store.lock."""
        self.layout.require_own()
        with self._thread_lock:
            if self._lock_depth > 0:
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                return
            self.store_root.mkdir(parents=True, exist_ok=True)
            lock_path = self.layout.confined(self.store_root / _LOCK_FILENAME)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(lock_path, flags, 0o600)
            except OSError as error:
                raise PackageError(
                    PackageErrorCode.UNSAFE_PATH,
                    _LOCK_FILENAME,
                    f"cannot open plugin store lock: {type(error).__name__}",
                ) from error
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise PackageError(
                        PackageErrorCode.UNSAFE_PATH,
                        _LOCK_FILENAME,
                        "plugin store lock must be a regular file",
                    )
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                os.close(fd)

    @property
    def available_dependencies(self) -> dict[str, str]:
        """Installed plugins can be depended on too; one can never stand in for a host package."""
        installed = {record.plugin_id: record.version for record in self.list_installed()}
        return {**installed, **self._host_dependencies}

    def _read_state(self) -> dict[str, Any]:
        """The store exists from its first install; until then nothing is on disk."""
        self.layout.require_own()
        raw = project_file.read(self.store_root, STATE_FILE, limit=STATE_BYTES_MAX)
        if raw is None:
            return {"schema": _STATE_SCHEMA, "active": {}, "history": {}}
        try:
            state = decode(raw)
        except ValueError as error:
            raise PackageError(PackageErrorCode.STORE_INVALID, STATE_FILE, f"cannot be read: {error}") from error
        tables = (state.get("active"), state.setdefault("history", {}))
        if state.get("schema") != _STATE_SCHEMA or not all(isinstance(table, dict) for table in tables):
            raise PackageError(PackageErrorCode.STORE_INVALID, STATE_FILE, "was not written by this program")
        return state

    def _write_state(self, state: Mapping[str, Any]) -> None:
        target = self.layout.confined(self.layout.state)
        atomic_write_json(target, state)
        _fsync_dir(target.parent)

    def _write_journal(self, journal_path: Path, journal: Mapping[str, Any]) -> None:
        atomic_write_json(journal_path, journal)
        _fsync_dir(journal_path.parent)

    def _approvals(self) -> StoreApprovals:
        return self.approvals.of(self.store_root, self.approvals.raw(self.store_root))

    def user_data_dir(self, plugin_id: str) -> Path:
        path = self.layout.confined(self.layout.user_data(plugin_id))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def get_installed(self, plugin_id: str) -> InstalledPackageRecord | None:
        raw = self._read_state()["active"].get(plugin_id)
        return None if raw is None else self._approvals().applied(self.layout.record(plugin_id, raw))

    def previous_installed(self, plugin_id: str) -> InstalledPackageRecord | None:
        """The version ``rollback`` would restore, or None when no earlier one is kept."""
        history = self._read_state()["history"].get(plugin_id, [])
        return self._approvals().applied(self.layout.record(plugin_id, history[-1])) if history else None

    def approve_installed(self, plugin_id: str, trust: TrustDecision) -> InstalledPackageRecord:
        """Approve the package that lies here, whoever put it there. Its bytes are checked first."""
        with self._store_lock():
            meta = self.verify_installed(plugin_id).metadata
            record = self.get_installed(plugin_id)
            assert record is not None  # verify_installed refused otherwise
            approved = replace(record, approved_grants=self._require_trust(meta, trust), trust_decision=trust)
            self.approvals.approve(self.store_root, approved, trust)
            return approved

    def withdraw_access(self, plugin_id: str) -> InstalledPackageRecord | None:
        """Withdraw the capabilities the owner approved at install/enable; the package stays installed.

        The record keeps its version and files; its trust decision is no longer approved, so no
        tool of it is served until the owner reviews and approves it again (10B).
        """
        with self._store_lock():
            record = self.get_installed(plugin_id)
            if record is None:
                return None
            trust = record.trust_decision
            if trust is None or not trust.approved:
                return None
            withdrawn = replace(
                trust, approved=False, approved_capabilities=frozenset(), reviewer=REVOKED_REVIEWER, decided_at=""
            )
            self.approvals.withdraw(self.store_root, record, withdrawn)
            return record

    def _installed(self) -> tuple[tuple[InstalledPackageRecord, ...], tuple[PackageError, ...]]:
        active = self._read_state()["active"]
        approvals = self._approvals()
        records, refusals = [], []
        for name in sorted(active):
            try:
                records.append(approvals.applied(self.layout.record(name, active[name])))
            except PackageError as error:
                refusals.append(error)
        return tuple(records), tuple(refusals)

    def list_installed(self) -> tuple[InstalledPackageRecord, ...]:
        """Each package that may be used. A store that cannot be read at all is refused."""
        return self._installed()[0]

    @property
    def refusals(self) -> tuple[PackageError, ...]:
        """What lies in the store and is not used, each with its name and the reason."""
        try:
            records = self._installed()[1]
        except PackageError as error:
            records = (error,)
        except project_file.ProjectFileRefused as error:
            records = (PackageError(PackageErrorCode.STORE_INVALID, STATE_FILE, str(error)),)
        return (*records, *self._refused_notes)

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
        if prior is not None and approves(prior):
            prior_grants = load_plugin_manifest(self.layout.confined(Path(prior.install_dir))).grants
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
    def _require_trust(meta: BundleMetadata, trust: TrustDecision | None) -> frozenset[Capability]:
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

    @classmethod
    def _enforce_trust(
        cls, preview: InstallPreview, meta: BundleMetadata, trust: TrustDecision | None
    ) -> frozenset[Capability]:
        if preview.requires_trust_decision:
            return cls._require_trust(meta, trust)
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
        self.layout.remove(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in sorted(verified.payload_files.items()):
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        lock_bytes = json.dumps(verified.metadata.to_dict(), indent=2, sort_keys=True).encode("utf-8") + b"\n"
        (dest / BUNDLE_LOCK_FILENAME).write_bytes(lock_bytes)

    @staticmethod
    def _decision(meta: BundleMetadata, grants: frozenset[Capability], trust: TrustDecision | None) -> TrustDecision:
        if trust is not None:
            return trust
        return TrustDecision(True, meta.content_digest, grants, _ADDED_REVIEWER)

    def _keep(self, record: InstalledPackageRecord) -> dict[str, object]:
        """File the approval with the person, and return what the project's store may say."""
        if record.trust_decision is not None:
            self.approvals.approve(self.store_root, record, record.trust_decision)
        return _listed(record)

    def install(
        self,
        source: Path | tuple[str, str],
        *,
        trust: TrustDecision | None = None,
        registry: PrivateRegistry | None = None,
        expected_digest: str | None = None,
    ) -> InstalledPackageRecord:
        with self._store_lock():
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

            version_dir = self.layout.version(meta.plugin_id, meta.version, meta.content_digest)
            self._materialize_payload(version_dir, verified)
            _fsync_dir(version_dir.parent)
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
                trust_decision=self._decision(meta, approved_grants, trust),
                installed_at=datetime.now(UTC).isoformat(),
                dependency_lock=meta.dependency_lock,
            )
            state = self._read_state()
            state["active"][meta.plugin_id] = self._keep(record)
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
        with self._store_lock():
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
            stage_dir = self.layout.stage(tx_id)
            target_dir = self.layout.version(meta.plugin_id, meta.version, meta.content_digest)
            same_install_dir = str(target_dir) == prior.install_dir
            journal_path = self.layout.confined(self.layout.journal(tx_id))
            journal: dict[str, Any] = {
                "tx_id": tx_id,
                "plugin_id": plugin_id,
                "phase": UpdatePhase.STAGING.value,
                "previous": _listed(prior),
                "candidate_version": meta.version,
                "candidate_digest": meta.content_digest,
                "stage_dir": str(stage_dir),
                "target_dir": str(target_dir),
            }
            self._write_journal(journal_path, journal)

            self._materialize_payload(stage_dir, verified)
            if _fault_hook is not None:
                _fault_hook("after_staging")

            journal["phase"] = UpdatePhase.SWITCHING.value
            self._write_journal(journal_path, journal)
            if same_install_dir:
                # Never destroy the live prior install_dir on an identical-digest upgrade.
                # Verify existing files match; only swap if the on-disk copy was missing/damaged.
                prior_intact = False
                if target_dir.is_dir():
                    try:
                        verify_bundle(
                            self.layout.confined(target_dir),
                            expected_digest=meta.content_digest,
                            host_api_version=self.host_api_version,
                            host_version=self.host_version,
                            available_dependencies=self.available_dependencies,
                        )
                        prior_intact = True
                    except PackageError:
                        prior_intact = False
                if prior_intact:
                    self.layout.remove(stage_dir)
                else:
                    self.layout.remove(target_dir)
                    target_dir.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(stage_dir), str(target_dir))
                    _fsync_dir(target_dir.parent)
            else:
                self.layout.remove(target_dir)
                target_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(stage_dir), str(target_dir))
                _fsync_dir(target_dir.parent)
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
                trust_decision=self._decision(meta, approved_grants, trust),
                installed_at=datetime.now(UTC).isoformat(),
                dependency_lock=meta.dependency_lock,
            )
            state = self._read_state()
            history = state["history"].setdefault(plugin_id, [])
            if not same_install_dir:
                history.append(_listed(prior))
            state["active"][plugin_id] = self._keep(record)
            self._write_state(state)

            journal["phase"] = UpdatePhase.COMMITTED.value
            self._write_journal(journal_path, journal)
            journal_path.unlink(missing_ok=True)
            _fsync_dir(journal_path.parent)
            return record

    def recover_interrupted(self) -> tuple[tuple[RecoveryReceipt, ...], tuple[PackageError, ...]]:
        """Take back each interrupted upgrade. A note that cannot be followed changes nothing."""
        try:
            self.layout.confined(self.layout.journals)
        except PackageError as error:
            return (), (error,)
        if not self.layout.journals.exists():
            return (), ()
        with self._store_lock():
            receipts: list[RecoveryReceipt] = []
            refusals: list[PackageError] = []
            try:
                self.layout.confined(self.layout.journals)
            except PackageError as error:
                return (), (error,)
            for journal in sorted(self.layout.journals.glob("*.json"))[:JOURNALS_MAX]:
                try:
                    note = read_interrupted(self.layout, journal, limit=STATE_BYTES_MAX)
                    if note.phase is not UpdatePhase.COMMITTED:
                        receipts.append(self._take_back(note))
                except (ValueError, OSError) as error:
                    refusals.append(error if isinstance(error, PackageError) else PackageError(
                        PackageErrorCode.RECOVERY_FAILED, journal.name, type(error).__name__
                    ))
                    continue
                journal.unlink(missing_ok=True)
                _fsync_dir(journal.parent)
            return tuple(receipts), tuple(refusals)

    def _take_back(self, note: Interrupted) -> RecoveryReceipt:
        previous = note.previous
        if previous is not None:
            # The previous version must be intact before anything is removed or restored.
            verify_bundle(
                self.layout.confined(Path(previous.install_dir)),
                expected_digest=previous.content_digest,
                host_api_version=self.host_api_version,
                host_version=self.host_version,
                available_dependencies=self.available_dependencies,
            )
        cleaned = self.layout.remove(note.stage)
        if previous is not None:
            if str(note.target) != previous.install_dir:
                cleaned = self.layout.remove(note.target) or cleaned
            state = self._read_state()
            state["active"][note.plugin_id] = _listed(previous)
            self._write_state(state)
        return RecoveryReceipt(
            tx_id=note.tx_id,
            plugin_id=note.plugin_id,
            recovered_to_version=None if previous is None else previous.version,
            recovered_to_digest=None if previous is None else previous.content_digest,
            interrupted_phase=note.phase.value,
            cleaned_staging=cleaned,
        )

    def rollback(
        self,
        plugin_id: str,
        *,
        trust: TrustDecision | None = None,
        registry: PrivateRegistry | None = None,
        expected_digest: str | None = None,
    ) -> InstalledPackageRecord:
        with self._store_lock():
            state = self._read_state()
            history: list[dict[str, Any]] = state["history"].get(plugin_id, [])
            if not history:
                raise PackageError(
                    PackageErrorCode.ROLLBACK_UNAVAILABLE,
                    plugin_id,
                    "no previous installed version available for rollback",
                )
            prev = self._approvals().applied(self.layout.record(plugin_id, history[-1]))
            if expected_digest is not None and not hmac.compare_digest(expected_digest, prev.content_digest):
                raise PackageError(
                    PackageErrorCode.DIGEST_MISMATCH,
                    plugin_id,
                    "rollback target digest changed since preview",
                    expected=expected_digest,
                    actual=prev.content_digest,
                )
            rev_digests, rev_releases = (
                registry.revocation_sets() if registry is not None else (frozenset(), frozenset())
            )
            meta = verify_bundle(
                self.layout.confined(Path(prev.install_dir)),
                expected_digest=prev.content_digest,
                revoked_digests=rev_digests,
                revoked_releases=rev_releases,
                host_api_version=self.host_api_version,
                host_version=self.host_version,
                available_dependencies=self.available_dependencies,
            ).metadata
            effective_trust = trust or prev.trust_decision
            approved_grants = self._require_trust(meta, effective_trust)
            restored = InstalledPackageRecord(
                plugin_id=prev.plugin_id,
                version=prev.version,
                kind=prev.kind,
                executable=prev.executable,
                content_digest=prev.content_digest,
                install_dir=prev.install_dir,
                source_ref=prev.source_ref,
                approved_grants=approved_grants,
                trust_decision=effective_trust,
                installed_at=datetime.now(UTC).isoformat(),
                dependency_lock=prev.dependency_lock,
            )
            state["history"][plugin_id] = history[:-1]
            state["active"][plugin_id] = self._keep(restored)
            self._write_state(state)
            return restored

    def remove(
        self, plugin_id: str, *, preserve_user_data: bool = True
    ) -> RemovalReceipt:
        with self._store_lock():
            state = self._read_state()
            raw = state["active"].pop(plugin_id, None)
            if raw is None:
                raise PackageError(
                    PackageErrorCode.NOT_INSTALLED, plugin_id, "plugin is not installed"
                )
            rec = self.layout.record(plugin_id, raw)
            versions = self.layout.confined(self.layout.versions(plugin_id))
            udir = self.layout.confined(self.layout.user_data(plugin_id))
            state["history"].pop(plugin_id, None)
            self._write_state(state)
            self.approvals.forget(self.store_root, plugin_id)
            self.layout.remove(versions)
            if not preserve_user_data:
                self.layout.remove(udir)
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
            self.layout.confined(Path(rec.install_dir)),
            expected_digest=rec.content_digest,
            revoked_digests=rev_digests,
            revoked_releases=rev_releases,
            host_api_version=self.host_api_version,
            host_version=self.host_version,
            available_dependencies=self.available_dependencies,
        )
