"""Portable content-addressed `.synth-env` research environment archive export and verification (SUB-602)."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import tarfile
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from synth_code.plugin_sdk.bundle import DEFAULT_HOST_DEPS
from synth_code.plugin_sdk.contracts import (
    PUBLIC_SDK_API_VERSION,
    SdkErrorCode,
    SdkValidationError,
    parse_semver,
    version_satisfies,
)
from synth_code.plugin_sdk.manifest import load_plugin_manifest
from synth_code.plugin_sdk.schemas import assert_no_private_sdk_imports

from .bundle_models import (
    ENV_ARCHIVE_SUFFIX,
    ENV_BUNDLE_SCHEMA,
    ENV_LOCK_FILENAME,
    ENV_LOCK_SCHEMA,
    ENV_MANIFEST_FILENAME,
    EnvDefaultsSpec,
    EnvErrorCode,
    EnvEvaluatorSpec,
    EnvLockfile,
    EnvManifest,
    EnvPluginRef,
    EnvRoleSpec,
    EnvSkillSpec,
    EnvViewSpec,
    EnvWorkflowSpec,
    ExecutionMode,
    PublicDatasetRef,
    ResearchEnvError,
    ResearchEnvSpec,
    VerifiedEnvBundle,
    canonical_json_bytes,
    validate_relpath,
)
from .scrub import (
    SCRUB_POLICY_VERSION,
    ScrubError,
    ScrubPolicy,
    scrub_workspace_inputs,
    verify_export_clean,
)

__all__ = (
    "ENV_ARCHIVE_SUFFIX",
    "ENV_BUNDLE_SCHEMA",
    "ENV_LOCK_FILENAME",
    "ENV_LOCK_SCHEMA",
    "ENV_MANIFEST_FILENAME",
    "EnvDefaultsSpec",
    "EnvErrorCode",
    "EnvEvaluatorSpec",
    "EnvLockfile",
    "EnvManifest",
    "EnvPluginRef",
    "EnvRoleSpec",
    "EnvSkillSpec",
    "EnvViewSpec",
    "EnvWorkflowSpec",
    "ExecutionMode",
    "PublicDatasetRef",
    "ResearchEnvError",
    "ResearchEnvSpec",
    "VerifiedEnvBundle",
    "canonical_json_bytes",
    "compute_env_digests",
    "export_environment_bundle",
    "verify_environment_bundle",
)

_MAX_ENV_FILES: Final[int] = 1024
_MAX_ENV_BYTES: Final[int] = 64 * 1024 * 1024


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_env_digests(
    manifest_bytes: bytes, payload_files: Mapping[str, bytes]
) -> tuple[str, dict[str, str], str]:
    """Compute deterministic manifest SHA-256, per-file SHA-256 map, and aggregate bundle digest."""
    manifest_digest = _sha256_bytes(manifest_bytes)
    per_file: dict[str, str] = {}
    agg = hashlib.sha256()
    agg.update(f"{ENV_MANIFEST_FILENAME}:{manifest_digest}\n".encode("utf-8"))
    for rel in sorted(payload_files):
        if rel in (ENV_MANIFEST_FILENAME, ENV_LOCK_FILENAME):
            continue
        digest = _sha256_bytes(payload_files[rel])
        per_file[rel] = digest
        agg.update(f"{rel}:{digest}\n".encode("utf-8"))
    return manifest_digest, per_file, agg.hexdigest()


def _compute_plugin_tree_digest_from_bytes(files: Mapping[str, bytes]) -> str:
    agg = hashlib.sha256()
    for rel in sorted(files):
        agg.update(f"{rel}:{_sha256_bytes(files[rel])}\n".encode("utf-8"))
    return agg.hexdigest()


def _verify_bundled_plugins(
    manifest: EnvManifest,
    payload_files: Mapping[str, bytes],
    *,
    host_api_version: int,
    host_version: str,
    deps_map: Mapping[str, str],
) -> None:
    """Statically validate every bundled plugin manifest, digest, AST safety, and dependencies."""
    for plugin_ref in manifest.plugins:
        prefix = f"{plugin_ref.root_relpath}/"
        plugin_files = {
            rel[len(prefix) :]: content
            for rel, content in payload_files.items()
            if rel.startswith(prefix)
        }
        if not plugin_files:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                plugin_ref.plugin_id,
                f"bundled plugin directory {plugin_ref.root_relpath!r} is missing from archive",
            )
        actual_digest = _compute_plugin_tree_digest_from_bytes(plugin_files)
        if not hmac.compare_digest(actual_digest, plugin_ref.content_digest):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                plugin_ref.plugin_id,
                "bundled plugin content digest does not match env manifest",
                expected=plugin_ref.content_digest,
                actual=actual_digest,
            )
        with tempfile.TemporaryDirectory(prefix="synth_env_verify_plugin_") as tmp:
            stage = Path(tmp)
            for rel, content in sorted(plugin_files.items()):
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            try:
                pm = load_plugin_manifest(stage, enforce_current_api=False)
                assert_no_private_sdk_imports(stage, plugin_id=pm.id)
            except SdkValidationError as exc:
                code = (
                    EnvErrorCode.CAPABILITY_UNKNOWN
                    if exc.code is SdkErrorCode.CAPABILITY_UNKNOWN
                    else EnvErrorCode.BUNDLE_INVALID
                )
                raise ResearchEnvError(code, plugin_ref.plugin_id, str(exc)) from exc
            if pm.id != plugin_ref.plugin_id or pm.version != plugin_ref.version:
                raise ResearchEnvError(
                    EnvErrorCode.BUNDLE_INVALID,
                    plugin_ref.plugin_id,
                    "bundled plugin.toml identity does not match env manifest",
                )
            if pm.sdk_api != host_api_version:
                raise ResearchEnvError(
                    EnvErrorCode.HOST_INCOMPATIBLE,
                    pm.id,
                    f"plugin requires sdk_api={pm.sdk_api}, host provides {host_api_version}",
                    expected=str(host_api_version),
                    actual=str(pm.sdk_api),
                )
            if parse_semver(host_version) < parse_semver(pm.min_host_version):
                raise ResearchEnvError(
                    EnvErrorCode.HOST_INCOMPATIBLE,
                    pm.id,
                    f"plugin requires host >= {pm.min_host_version}, host is {host_version}",
                    expected=pm.min_host_version,
                    actual=host_version,
                )
            for dep in pm.dependencies:
                avail = deps_map.get(dep.package_id)
                if avail is None:
                    if not dep.optional:
                        raise ResearchEnvError(
                            EnvErrorCode.DEPENDENCY_UNSUPPORTED,
                            pm.id,
                            f"missing required plugin dependency {dep.package_id!r} ({dep.version_range})",
                        )
                elif not version_satisfies(avail, dep.version_range):
                    raise ResearchEnvError(
                        EnvErrorCode.DEPENDENCY_UNSUPPORTED,
                        pm.id,
                        f"plugin dependency {dep.package_id!r} version {avail} fails {dep.version_range}",
                        expected=dep.version_range,
                        actual=avail,
                    )


def _check_host_and_dependencies(
    manifest: EnvManifest,
    *,
    host_api_version: int,
    host_version: str,
    available_dependencies: Mapping[str, str] | None,
) -> dict[str, str]:
    if manifest.sdk_api != host_api_version:
        raise ResearchEnvError(
            EnvErrorCode.HOST_INCOMPATIBLE,
            manifest.env_id,
            f"environment requires sdk_api={manifest.sdk_api}, host provides {host_api_version}",
            expected=str(host_api_version),
            actual=str(manifest.sdk_api),
        )
    if parse_semver(host_version) < parse_semver(manifest.min_host_version):
        raise ResearchEnvError(
            EnvErrorCode.HOST_INCOMPATIBLE,
            manifest.env_id,
            f"environment requires host >= {manifest.min_host_version}, current host is {host_version}",
            expected=manifest.min_host_version,
            actual=host_version,
        )
    deps_map = dict(DEFAULT_HOST_DEPS)
    if available_dependencies is not None:
        deps_map = dict(available_dependencies)
    for dep in manifest.dependencies:
        avail = deps_map.get(dep.package_id)
        if avail is None:
            if not dep.optional:
                raise ResearchEnvError(
                    EnvErrorCode.DEPENDENCY_UNSUPPORTED,
                    manifest.env_id,
                    f"missing required dependency {dep.package_id!r} ({dep.version_range})",
                )
        elif not version_satisfies(avail, dep.version_range):
            raise ResearchEnvError(
                EnvErrorCode.DEPENDENCY_UNSUPPORTED,
                manifest.env_id,
                f"dependency {dep.package_id!r} version {avail} does not satisfy {dep.version_range}",
                expected=dep.version_range,
                actual=avail,
            )
    return deps_map


def export_environment_bundle(
    spec: ResearchEnvSpec,
    output_path: Path,
    *,
    host_api_version: int = PUBLIC_SDK_API_VERSION,
    host_version: str = "0.0.6",
    available_dependencies: Mapping[str, str] | None = None,
    scrub_policy: ScrubPolicy | None = None,
    workspace_extras: Mapping[str, bytes] | None = None,
    workspace_metadata: Mapping[str, Any] | None = None,
) -> VerifiedEnvBundle:
    """Scrub, verify, lock, and atomically write a content-addressed `.synth-env` bundle."""
    manifest = spec.manifest
    deps_map = _check_host_and_dependencies(
        manifest,
        host_api_version=host_api_version,
        host_version=host_version,
        available_dependencies=available_dependencies,
    )

    payload: dict[str, bytes] = {}
    for raw_rel, content in sorted(spec.payload_files.items()):
        rel = validate_relpath(raw_rel, manifest.env_id)
        if rel in (ENV_MANIFEST_FILENAME, ENV_LOCK_FILENAME):
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                manifest.env_id,
                f"payload_files cannot overwrite reserved file {rel!r}",
            )
        payload[rel] = bytes(content)

    allowed_evidence = frozenset(d.relpath for d in manifest.datasets)
    dataset_digests: dict[str, str] = {}
    for ds in manifest.datasets:
        if ds.relpath not in payload:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                ds.dataset_id,
                f"declared dataset {ds.relpath!r} missing from payload_files",
            )
        actual_ds = _sha256_bytes(payload[ds.relpath])
        if not hmac.compare_digest(actual_ds, ds.sha256):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                ds.dataset_id,
                "dataset bytes do not match declared SHA-256",
                expected=ds.sha256,
                actual=actual_ds,
            )
        dataset_digests[ds.dataset_id] = actual_ds

    for sk in manifest.skills:
        if sk.relpath not in payload:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID, sk.id, f"skill file {sk.relpath!r} missing"
            )
        actual_sk = _sha256_bytes(payload[sk.relpath])
        if not hmac.compare_digest(actual_sk, sk.sha256):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                sk.id,
                "skill bytes do not match declared SHA-256",
                expected=sk.sha256,
                actual=actual_sk,
            )

    for vw in manifest.views:
        if vw.relpath not in payload:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID, vw.view_id, f"view file {vw.relpath!r} missing"
            )

    _verify_bundled_plugins(
        manifest,
        payload,
        host_api_version=host_api_version,
        host_version=host_version,
        deps_map=deps_map,
    )

    stripped_entries: list[str] = []
    if workspace_extras or workspace_metadata:
        surviving_extras, _cleaned_meta, stripped = scrub_workspace_inputs(
            workspace_extras or {},
            metadata=workspace_metadata,
            allowed_evidence_paths=allowed_evidence,
            policy=scrub_policy,
        )
        stripped_entries.extend(stripped)
        for extra_rel in sorted(surviving_extras):
            if extra_rel not in payload:
                stripped_entries.append(f"file:{extra_rel}(unrelated_evidence)")

    manifest_doc = manifest.to_dict()
    manifest_bytes = canonical_json_bytes(manifest_doc)
    manifest_digest, file_digests, bundle_digest = compute_env_digests(manifest_bytes, payload)

    lockfile = EnvLockfile(
        schema=ENV_LOCK_SCHEMA,
        env_id=manifest.env_id,
        version=manifest.version,
        bundle_digest=bundle_digest,
        manifest_digest=manifest_digest,
        file_digests=file_digests,
        dataset_digests=dataset_digests,
        dependency_lock=manifest.dependencies,
        scrub_policy_version=(scrub_policy.policy_version if scrub_policy else SCRUB_POLICY_VERSION),
        created_at=datetime.now(UTC).isoformat(),
    )
    lock_bytes = canonical_json_bytes(lockfile.to_dict())

    audit_files = {
        **payload,
        ENV_MANIFEST_FILENAME: manifest_bytes,
        ENV_LOCK_FILENAME: lock_bytes,
    }
    try:
        scrub_report = verify_export_clean(
            audit_files,
            manifest_doc=manifest_doc,
            allowed_evidence_paths=allowed_evidence,
            stripped_entries=tuple(sorted(stripped_entries)),
            policy=scrub_policy,
        )
    except ScrubError as exc:
        raise ResearchEnvError(EnvErrorCode.SCRUB_FAILED, manifest.env_id, str(exc)) from exc

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=output_path.parent, prefix=".tmp_env_")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tarfile.open(tmp_path, mode="w:gz") as tf:
            for rel, content in sorted(audit_files.items()):
                info = tarfile.TarInfo(name=rel)
                info.size = len(content)
                info.mtime = 0
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(content))
        os.replace(tmp_path, output_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return VerifiedEnvBundle(
        manifest=manifest,
        lockfile=lockfile,
        archive_path=output_path.resolve(),
        payload_files=MappingProxyType(payload),
        scrub_report=scrub_report,
    )


def _read_env_archive(archive_path: Path) -> dict[str, bytes]:
    if not archive_path.is_file():
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID, str(archive_path), "environment bundle file does not exist"
        )
    files: dict[str, bytes] = {}
    total_bytes = 0
    try:
        with tarfile.open(archive_path, mode="r:*") as tf:
            members = tf.getmembers()
            if len(members) > _MAX_ENV_FILES:
                raise ResearchEnvError(
                    EnvErrorCode.BUNDLE_INVALID,
                    str(archive_path),
                    f"archive exceeds {_MAX_ENV_FILES} entries",
                )
            for member in members:
                if member.isdir():
                    if member.name not in (".", "./"):
                        validate_relpath(member.name.rstrip("/"), str(archive_path))
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise ResearchEnvError(
                        EnvErrorCode.UNSAFE_PATH,
                        str(archive_path),
                        f"entry {member.name!r} is a symlink, hardlink, or non-regular file",
                    )
                rel = validate_relpath(member.name, str(archive_path))
                if rel in files:
                    raise ResearchEnvError(
                        EnvErrorCode.BUNDLE_INVALID,
                        str(archive_path),
                        f"duplicate archive entry {rel!r}",
                    )
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ResearchEnvError(
                        EnvErrorCode.BUNDLE_INVALID,
                        str(archive_path),
                        f"unable to extract archive entry {rel!r}",
                    )
                data = extracted.read(_MAX_ENV_BYTES + 1)
                total_bytes += len(data)
                if total_bytes > _MAX_ENV_BYTES:
                    raise ResearchEnvError(
                        EnvErrorCode.BUNDLE_INVALID,
                        str(archive_path),
                        "environment archive exceeds byte budget",
                    )
                files[rel] = data
    except (tarfile.TarError, OSError) as exc:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID, str(archive_path), f"invalid environment archive: {exc}"
        ) from exc
    return files


def verify_environment_bundle(
    archive_path: Path,
    *,
    expected_bundle_digest: str | None = None,
    host_api_version: int = PUBLIC_SDK_API_VERSION,
    host_version: str = "0.0.6",
    available_dependencies: Mapping[str, str] | None = None,
    scrub_policy: ScrubPolicy | None = None,
) -> VerifiedEnvBundle:
    """Verify archive safety, SHA-256 lockfile, plugins, host compatibility, deps, and zero leaks."""
    all_files = _read_env_archive(archive_path)
    if ENV_MANIFEST_FILENAME not in all_files or ENV_LOCK_FILENAME not in all_files:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID,
            str(archive_path),
            f"archive must contain both {ENV_MANIFEST_FILENAME!r} and {ENV_LOCK_FILENAME!r}",
        )

    manifest_bytes = all_files[ENV_MANIFEST_FILENAME]
    lock_bytes = all_files[ENV_LOCK_FILENAME]
    try:
        manifest_doc = json.loads(manifest_bytes.decode("utf-8"))
        lock_doc = json.loads(lock_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID, str(archive_path), f"invalid JSON metadata: {exc}"
        ) from exc

    manifest = EnvManifest.from_dict(manifest_doc)
    lockfile = EnvLockfile.from_dict(lock_doc)
    if lockfile.env_id != manifest.env_id or lockfile.version != manifest.version:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID,
            manifest.env_id,
            "env.lock.json identity does not match env.manifest.json",
        )

    payload = {
        k: v for k, v in all_files.items() if k not in (ENV_MANIFEST_FILENAME, ENV_LOCK_FILENAME)
    }
    actual_manifest_digest, actual_file_digests, actual_bundle_digest = compute_env_digests(
        manifest_bytes, payload
    )

    if not hmac.compare_digest(actual_manifest_digest, lockfile.manifest_digest):
        raise ResearchEnvError(
            EnvErrorCode.DIGEST_MISMATCH,
            manifest.env_id,
            "env.manifest.json SHA-256 differs from env.lock.json",
            expected=lockfile.manifest_digest,
            actual=actual_manifest_digest,
        )

    if set(actual_file_digests) != set(lockfile.file_digests):
        raise ResearchEnvError(
            EnvErrorCode.DIGEST_MISMATCH,
            manifest.env_id,
            "bundle file inventory differs from env.lock.json",
            expected=lockfile.bundle_digest,
            actual=actual_bundle_digest,
        )

    for rel, expected_file_digest in lockfile.file_digests.items():
        if not hmac.compare_digest(actual_file_digests[rel], expected_file_digest):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                manifest.env_id,
                f"tampered file {rel!r} fails SHA-256 verification",
                expected=expected_file_digest,
                actual=actual_file_digests[rel],
            )

    if not hmac.compare_digest(actual_bundle_digest, lockfile.bundle_digest):
        raise ResearchEnvError(
            EnvErrorCode.DIGEST_MISMATCH,
            manifest.env_id,
            "aggregate bundle digest differs from env.lock.json",
            expected=lockfile.bundle_digest,
            actual=actual_bundle_digest,
        )

    if expected_bundle_digest is not None and not hmac.compare_digest(
        actual_bundle_digest, expected_bundle_digest
    ):
        raise ResearchEnvError(
            EnvErrorCode.DIGEST_MISMATCH,
            manifest.env_id,
            "bundle digest does not match expected pin",
            expected=expected_bundle_digest,
            actual=actual_bundle_digest,
        )

    for ds in manifest.datasets:
        if ds.relpath not in payload:
            raise ResearchEnvError(
                EnvErrorCode.TAMPERED_INPUT,
                ds.dataset_id,
                f"missing dataset payload {ds.relpath!r}",
            )
        actual_ds = _sha256_bytes(payload[ds.relpath])
        locked_ds = lockfile.dataset_digests.get(ds.dataset_id)
        if not hmac.compare_digest(actual_ds, ds.sha256) or (
            locked_ds is not None and not hmac.compare_digest(actual_ds, locked_ds)
        ):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                ds.dataset_id,
                "dataset digest verification failed",
                expected=ds.sha256,
                actual=actual_ds,
            )

    deps_map = _check_host_and_dependencies(
        manifest,
        host_api_version=host_api_version,
        host_version=host_version,
        available_dependencies=available_dependencies,
    )
    _verify_bundled_plugins(
        manifest,
        payload,
        host_api_version=host_api_version,
        host_version=host_version,
        deps_map=deps_map,
    )

    allowed_evidence = frozenset(d.relpath for d in manifest.datasets)
    try:
        scrub_report = verify_export_clean(
            all_files,
            manifest_doc=manifest_doc,
            allowed_evidence_paths=allowed_evidence,
            policy=scrub_policy,
        )
    except ScrubError as exc:
        raise ResearchEnvError(EnvErrorCode.SCRUB_FAILED, manifest.env_id, str(exc)) from exc

    return VerifiedEnvBundle(
        manifest=manifest,
        lockfile=lockfile,
        archive_path=archive_path.resolve(),
        payload_files=MappingProxyType(payload),
        scrub_report=scrub_report,
    )
