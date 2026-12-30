"""Versioned bundle creation and fail-closed verification for dirs, tar/zip archives, and data-only packs."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import shutil
import stat
import tarfile
import tempfile
import tomllib
import unicodedata
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Final

from ..versioning import HOST_RELEASE
from .bundle_models import (
    BUNDLE_LOCK_FILENAME,
    BUNDLE_SCHEMA_VERSION,
    BundleFormat,
    BundleMetadata,
    LockedDependency,
    PackageCompatibility,
    PackageError,
    PackageErrorCode,
    PackageProvenance,
    VerifiedBundle,
)
from .contracts import (
    PUBLIC_SDK_API_VERSION,
    Capability,
    ClientSurface,
    ComputeMode,
    GrantRequestSpec,
    PlatformTarget,
    PluginKind,
    SdkErrorCode,
    SdkValidationError,
    WorkspaceAccess,
    parse_semver,
    version_satisfies,
)
from .manifest import load_plugin_manifest
from .schemas import assert_no_private_sdk_imports

__all__ = (
    "DEFAULT_HOST_DEPS",
    "build_bundle",
    "verify_bundle",
)

_MAX_ARCHIVE_FILES = 512
_MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
_STREAM_CHUNK_BYTES = 64 * 1024
DEFAULT_HOST_DEPS: dict[str, str] = {
    "jobs": HOST_RELEASE,
    "glyph": HOST_RELEASE,
    "evaluation": HOST_RELEASE,
    "core": HOST_RELEASE,
}
_LOCK_REPEATS: Final = ("plugin_id", "version", "kind", "executable", "compatibility", "requested_grants")
_DEFAULT_HOST_DEPS = DEFAULT_HOST_DEPS


def _validate_safe_relpath(raw: str, subject: str) -> str:
    if not raw or "\x00" in raw or "\\" in raw:
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH, subject, f"unsafe path {raw!r}"
        )
    normalized = raw.removeprefix("./")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH, subject, f"absolute path {raw!r} is forbidden"
        )
    parts = Path(normalized).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PackageError(
            PackageErrorCode.UNSAFE_PATH, subject, f"path traversal {raw!r} is forbidden"
        )
    return "/".join(parts)


def _compute_file_digests(files: Mapping[str, bytes]) -> tuple[dict[str, str], str]:
    per_file: dict[str, str] = {}
    agg = hashlib.sha256()
    for rel in sorted(files):
        if rel == BUNDLE_LOCK_FILENAME:
            continue
        digest = hashlib.sha256(files[rel]).hexdigest()
        per_file[rel] = digest
        agg.update(f"{rel}:{digest}\n".encode())
    return per_file, agg.hexdigest()


def _fs_collision_key(rel: str) -> str:
    """Canonical case-insensitive, Unicode-normalized key matching APFS path equivalence."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", rel).casefold())


def _assert_no_path_collisions(files: Mapping[str, bytes], subject: str) -> None:
    """Reject APFS case-insensitive/NFC-NFD collisions and file-vs-directory conflicts."""
    seen_files: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    for rel in files:
        key = _fs_collision_key(rel)
        if key in seen_files:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                subject,
                f"colliding bundle paths {seen_files[key]!r} and {rel!r}",
            )
        seen_files[key] = rel
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            prefix = "/".join(parts[:depth])
            dir_key = _fs_collision_key(prefix)
            prior_dir = seen_dirs.get(dir_key)
            if prior_dir is not None and prior_dir != prefix:
                raise PackageError(
                    PackageErrorCode.BUNDLE_INVALID,
                    subject,
                    f"colliding directory casing {prior_dir!r} and {prefix!r}",
                )
            seen_dirs[dir_key] = prefix
    for file_key, rel in seen_files.items():
        if file_key in seen_dirs:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                subject,
                f"path {rel!r} conflicts with directory {seen_dirs[file_key]!r}",
            )


def _read_bounded_stream(stream: BinaryIO, remaining: int, subject: str) -> bytes:
    """Read at most `remaining` bytes from an archive/file stream without unbounded buffering."""
    chunks: list[bytes] = []
    entry_bytes = 0
    while True:
        chunk = stream.read(min(_STREAM_CHUNK_BYTES, remaining - entry_bytes + 1))
        if not chunk:
            break
        entry_bytes += len(chunk)
        if entry_bytes > remaining:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                subject,
                "archive exceeds byte budget",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _read_directory_files(directory: Path) -> dict[str, bytes]:
    root = directory.resolve()
    files: dict[str, bytes] = {}
    seen_keys: dict[str, str] = {}
    total_bytes = 0
    for item in sorted(directory.rglob("*")):
        rel_obj = item.relative_to(directory)
        if "__pycache__" in rel_obj.parts or item.suffix == ".pyc":
            continue
        if item.is_symlink():
            raise PackageError(
                PackageErrorCode.UNSAFE_PATH,
                str(directory),
                f"symlink {rel_obj.as_posix()!r} is forbidden in plugin packages",
            )
        if item.is_dir():
            continue
        if not item.is_file():
            raise PackageError(
                PackageErrorCode.UNSAFE_PATH,
                str(directory),
                f"special file {rel_obj.as_posix()!r} is forbidden",
            )
        if not item.resolve().is_relative_to(root):
            raise PackageError(
                PackageErrorCode.UNSAFE_PATH,
                str(directory),
                f"path {rel_obj.as_posix()!r} escapes bundle root",
            )
        rel = _validate_safe_relpath(rel_obj.as_posix(), str(directory))
        key = _fs_collision_key(rel)
        if key in seen_keys:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                str(directory),
                f"colliding bundle paths {seen_keys[key]!r} and {rel!r}",
            )
        if len(files) >= _MAX_ARCHIVE_FILES:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                str(directory),
                "bundle exceeds file count or byte budget",
            )
        remaining = _MAX_ARCHIVE_BYTES - total_bytes
        if item.stat().st_size > remaining:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID,
                str(directory),
                "bundle exceeds file count or byte budget",
            )
        with item.open("rb") as stream:
            data = _read_bounded_stream(stream, remaining, str(directory))
        total_bytes += len(data)
        files[rel] = data
        seen_keys[key] = rel
    _assert_no_path_collisions(files, str(directory))
    return files


def _read_tar_files(archive: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    seen_keys: dict[str, str] = {}
    total_bytes = 0
    member_count = 0
    try:
        with tarfile.open(archive, mode="r:*") as tf:
            while (member := tf.next()) is not None:
                member_count += 1
                if member_count > _MAX_ARCHIVE_FILES:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        f"archive exceeds {_MAX_ARCHIVE_FILES} entries",
                    )
                if member.isdir():
                    if member.name not in (".", "./"):
                        _validate_safe_relpath(member.name.rstrip("/"), str(archive))
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise PackageError(
                        PackageErrorCode.UNSAFE_PATH,
                        str(archive),
                        f"tar entry {member.name!r} is a symlink, hardlink, or non-regular file",
                    )
                rel = _validate_safe_relpath(member.name, str(archive))
                if rel in files:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        f"duplicate tar entry {rel!r}",
                    )
                key = _fs_collision_key(rel)
                if key in seen_keys:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        f"colliding tar entries {seen_keys[key]!r} and {rel!r}",
                    )
                remaining = _MAX_ARCHIVE_BYTES - total_bytes
                if member.size > remaining:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        "archive exceeds byte budget",
                    )
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        f"unable to extract tar entry {rel!r}",
                    )
                data = _read_bounded_stream(extracted, remaining, str(archive))
                total_bytes += len(data)
                files[rel] = data
                seen_keys[key] = rel
    except (tarfile.TarError, OSError) as exc:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID, str(archive), f"invalid tar archive: {exc}"
        ) from exc
    _assert_no_path_collisions(files, str(archive))
    return files


def _read_zip_files(archive: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    seen_keys: dict[str, str] = {}
    total_bytes = 0
    try:
        with zipfile.ZipFile(archive, mode="r") as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_ARCHIVE_FILES:
                raise PackageError(
                    PackageErrorCode.BUNDLE_INVALID,
                    str(archive),
                    f"archive exceeds {_MAX_ARCHIVE_FILES} entries",
                )
            for info in infos:
                if info.is_dir():
                    if info.filename not in (".", "./"):
                        _validate_safe_relpath(info.filename.rstrip("/"), str(archive))
                    continue
                unix_mode = info.external_attr >> 16
                unix_type = stat.S_IFMT(unix_mode)
                if stat.S_ISLNK(unix_mode) or unix_type not in (0, stat.S_IFREG):
                    raise PackageError(
                        PackageErrorCode.UNSAFE_PATH,
                        str(archive),
                        f"zip entry {info.filename!r} is a symlink or non-regular file",
                    )
                rel = _validate_safe_relpath(info.filename, str(archive))
                if rel in files:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        f"duplicate zip entry {rel!r}",
                    )
                key = _fs_collision_key(rel)
                if key in seen_keys:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        f"colliding zip entries {seen_keys[key]!r} and {rel!r}",
                    )
                remaining = _MAX_ARCHIVE_BYTES - total_bytes
                if info.file_size > remaining:
                    raise PackageError(
                        PackageErrorCode.BUNDLE_INVALID,
                        str(archive),
                        "archive exceeds byte budget",
                    )
                with zf.open(info, "r") as stream:
                    data = _read_bounded_stream(stream, remaining, str(archive))
                total_bytes += len(data)
                files[rel] = data
                seen_keys[key] = rel
    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID, str(archive), f"invalid zip archive: {exc}"
        ) from exc
    _assert_no_path_collisions(files, str(archive))
    return files


def _agreed(lock: BundleMetadata | None, read: BundleMetadata) -> BundleMetadata:
    """The lock file, when it says what READ, the package's own files, says.

    A person approves what these fields show, and the package runs by its own files. The lock may
    add who published the package and which versions it was built with; both are only a claim.
    """
    if lock is None:
        return read
    differs = [name for name in _LOCK_REPEATS if getattr(lock, name) != getattr(read, name)]
    if differs:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID,
            read.plugin_id,
            f"{BUNDLE_LOCK_FILENAME} differs from the package's own files in {', '.join(differs)}",
        )
    return lock


_APPLE_DOUBLE = b"\x00\x05\x16\x07"


def _packed_files(files: dict[str, bytes]) -> dict[str, bytes]:
    """An archive of a plugin's folder holds the same package as an archive of what is in the folder.

    The Mac's `tar` and Finder put a `._name` file of attributes beside each file: no part of the package.
    """
    files = {name: data for name, data in files.items()
             if not (name.rpartition("/")[2].startswith("._") and data.startswith(_APPLE_DOUBLE))}
    if "plugin.toml" in files:
        return files
    tops = {name.partition("/")[0] for name in files}
    if len(tops) != 1 or f"{(top := tops.pop())}/plugin.toml" not in files:
        return files
    return {name.removeprefix(f"{top}/"): data for name, data in files.items()}


def _verify_data_only_pack_json(path: Path) -> VerifiedBundle:
    """Support existing `synth-code.downloaded-pack-source.v1` data-only packs without code exec."""
    if path.stat().st_size > _MAX_ARCHIVE_BYTES:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID, str(path), "data-only pack exceeds byte budget"
        )
    with path.open("rb") as stream:
        raw = _read_bounded_stream(stream, _MAX_ARCHIVE_BYTES, str(path))
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID, str(path), f"invalid data-only pack JSON: {exc}"
        ) from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema", "manifest", "guide"}
        or payload["schema"] != "synth-code.downloaded-pack-source.v1"
        or not isinstance(payload["manifest"], str)
        or not isinstance(payload["guide"], str)
    ):
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID, str(path), "unexpected data-only pack envelope"
        )
    try:
        legacy_toml = tomllib.loads(payload["manifest"])
    except tomllib.TOMLDecodeError as exc:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID, str(path), f"invalid legacy pack manifest: {exc}"
        ) from exc
    plugin_id = str(legacy_toml.get("id", ""))
    version = str(legacy_toml.get("version", ""))
    parse_semver(version, plugin_id=plugin_id)
    perms = set(legacy_toml.get("permissions", []))
    if perms - {"ui_slots"}:
        raise PackageError(
            PackageErrorCode.CAPABILITY_UNKNOWN,
            plugin_id,
            f"data-only pack requests disallowed permissions {sorted(perms - {'ui_slots'})}",
        )
    entrypoints = legacy_toml.get("entrypoints", {})
    if isinstance(entrypoints, dict) and entrypoints.get("tool") is not None:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID,
            plugin_id,
            "data-only pack cannot declare executable tool entrypoints",
        )
    files = {"pack.json": raw}
    file_digests, content_digest = _compute_file_digests(files)
    meta = BundleMetadata(
        schema=BUNDLE_SCHEMA_VERSION,
        plugin_id=plugin_id,
        version=version,
        kind=PluginKind.DATA_ONLY,
        executable=False,
        content_digest=content_digest,
        file_digests=file_digests,
        dependency_lock=(),
        provenance=PackageProvenance(
            source_type="data_only_pack",
            source_uri=str(path),
            publisher="synth-pack",
            built_at=datetime.now(UTC).isoformat(),
        ),
        compatibility=PackageCompatibility(
            sdk_api=int(legacy_toml.get("synth_api", PUBLIC_SDK_API_VERSION)),
            min_host_version="0.0.6",
            surfaces=(ClientSurface.HEADLESS, ClientSurface.TUI, ClientSurface.DESKTOP),
            platforms=(PlatformTarget.ANY,),
        ),
        requested_grants=GrantRequestSpec(
            capabilities=frozenset({Capability.UI_SLOTS}) if "ui_slots" in perms else frozenset(),
            workspace_access=WorkspaceAccess.NONE,
            network=False,
            compute_mode=ComputeMode.DISABLED,
        ),
    )
    return VerifiedBundle(
        metadata=meta,
        manifest=None,
        source_format=BundleFormat.DATA_ONLY_PACK,
        source_path=path,
        payload_files=files,
    )


def build_bundle(
    plugin_dir: Path,
    output_path: Path,
    *,
    bundle_format: BundleFormat = BundleFormat.TAR_GZ,
    provenance: PackageProvenance | None = None,
    available_dependencies: Mapping[str, str] | None = None,
) -> BundleMetadata:
    """Package a validated public plugin directory with SHA-256 lock, provenance, and compat metadata."""
    try:
        manifest = load_plugin_manifest(plugin_dir)
        assert_no_private_sdk_imports(plugin_dir, plugin_id=manifest.id)
    except SdkValidationError as exc:
        code = (
            PackageErrorCode.PRIVATE_SDK_FORBIDDEN
            if exc.code is SdkErrorCode.PRIVATE_SDK_FORBIDDEN
            else (
                PackageErrorCode.CAPABILITY_UNKNOWN
                if exc.code is SdkErrorCode.CAPABILITY_UNKNOWN
                else PackageErrorCode.BUNDLE_INVALID
            )
        )
        raise PackageError(code, plugin_dir.name, str(exc)) from exc

    files = _read_directory_files(plugin_dir)
    files.pop(BUNDLE_LOCK_FILENAME, None)
    file_digests, content_digest = _compute_file_digests(files)
    deps_map = dict(_DEFAULT_HOST_DEPS)
    if available_dependencies:
        deps_map.update(available_dependencies)

    locked_deps: list[LockedDependency] = []
    for dep in manifest.dependencies:
        resolved = deps_map.get(dep.package_id)
        if resolved is None and not dep.optional:
            raise PackageError(
                PackageErrorCode.DEPENDENCY_INCOMPATIBLE,
                manifest.id,
                f"required dependency {dep.package_id!r} ({dep.version_range}) is unavailable",
            )
        if resolved is not None and not version_satisfies(resolved, dep.version_range):
            raise PackageError(
                PackageErrorCode.DEPENDENCY_INCOMPATIBLE,
                manifest.id,
                f"dependency {dep.package_id!r} version {resolved} does not satisfy {dep.version_range}",
                expected=dep.version_range,
                actual=resolved,
            )
        locked_deps.append(
            LockedDependency(
                package_id=dep.package_id,
                version_range=dep.version_range,
                resolved_version=resolved,
                optional=dep.optional,
            )
        )

    prov = provenance or PackageProvenance(
        source_type="local_directory",
        source_uri=str(plugin_dir.resolve()),
        publisher=manifest.author,
        built_at=datetime.now(UTC).isoformat(),
    )
    meta = BundleMetadata(
        schema=BUNDLE_SCHEMA_VERSION,
        plugin_id=manifest.id,
        version=manifest.version,
        kind=manifest.kind,
        executable=manifest.executable,
        content_digest=content_digest,
        file_digests=file_digests,
        dependency_lock=tuple(locked_deps),
        provenance=prov,
        compatibility=PackageCompatibility(
            sdk_api=manifest.sdk_api,
            min_host_version=manifest.min_host_version,
            surfaces=manifest.surfaces,
            platforms=manifest.platforms,
        ),
        requested_grants=manifest.grants,
    )
    lock_bytes = json.dumps(meta.to_dict(), indent=2, sort_keys=True).encode("utf-8") + b"\n"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if bundle_format is BundleFormat.DIRECTORY:
        if output_path.exists():
            shutil.rmtree(output_path)
        for rel, content in sorted(files.items()):
            dest = output_path / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        (output_path / BUNDLE_LOCK_FILENAME).write_bytes(lock_bytes)
    elif bundle_format is BundleFormat.TAR_GZ:
        with tarfile.open(output_path, mode="w:gz") as tf:
            for rel, content in sorted([*files.items(), (BUNDLE_LOCK_FILENAME, lock_bytes)]):
                info = tarfile.TarInfo(name=rel)
                info.size = len(content)
                info.mtime = 0
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(content))
    elif bundle_format is BundleFormat.ZIP:
        with zipfile.ZipFile(output_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, content in sorted([*files.items(), (BUNDLE_LOCK_FILENAME, lock_bytes)]):
                zi = zipfile.ZipInfo(filename=rel, date_time=(2026, 1, 1, 0, 0, 0))
                zi.external_attr = 0o644 << 16
                zf.writestr(zi, content)
    else:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID,
            str(output_path),
            f"unsupported output bundle format {bundle_format.value}",
        )
    return meta


def verify_bundle(
    source: Path,
    *,
    expected_digest: str | None = None,
    revoked_digests: frozenset[str] = frozenset(),
    revoked_releases: frozenset[tuple[str, str]] = frozenset(),
    host_api_version: int = PUBLIC_SDK_API_VERSION,
    host_version: str = HOST_RELEASE,
    available_dependencies: Mapping[str, str] | None = None,
) -> VerifiedBundle:
    """Verify bundle path safety, SHA-256 digest, revocations, capabilities, and deps BEFORE execution."""
    if not source.exists():
        raise PackageError(PackageErrorCode.BUNDLE_INVALID, str(source), "bundle path does not exist")

    if source.is_file() and source.suffix == ".json":
        verified_pack = _verify_data_only_pack_json(source)
        if expected_digest and not hmac.compare_digest(
            verified_pack.metadata.content_digest, expected_digest
        ):
            raise PackageError(
                PackageErrorCode.DIGEST_MISMATCH,
                verified_pack.metadata.plugin_id,
                "data-only pack digest differs from pinned SHA-256",
                expected=expected_digest,
                actual=verified_pack.metadata.content_digest,
            )
        if (
            verified_pack.metadata.content_digest in revoked_digests
            or (verified_pack.metadata.plugin_id, verified_pack.metadata.version) in revoked_releases
        ):
            raise PackageError(
                PackageErrorCode.RELEASE_REVOKED,
                verified_pack.metadata.plugin_id,
                "release has been revoked",
            )
        return verified_pack

    if source.is_dir():
        fmt = BundleFormat.DIRECTORY
        files = _read_directory_files(source)
    elif source.suffix == ".zip":
        fmt = BundleFormat.ZIP
        files = _packed_files(_read_zip_files(source))
    elif source.name.endswith((".tar.gz", ".tgz", ".tar")):
        fmt = BundleFormat.TAR_GZ
        files = _packed_files(_read_tar_files(source))
    else:
        raise PackageError(
            PackageErrorCode.BUNDLE_INVALID,
            str(source),
            f"unrecognized bundle format for {source.name!r}",
        )

    lock_meta: BundleMetadata | None = None
    if BUNDLE_LOCK_FILENAME in files:
        try:
            lock_doc = json.loads(files[BUNDLE_LOCK_FILENAME].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PackageError(
                PackageErrorCode.BUNDLE_INVALID, str(source), f"invalid {BUNDLE_LOCK_FILENAME}: {exc}"
            ) from exc
        lock_meta = BundleMetadata.from_dict(lock_doc)

    payload_files = {k: v for k, v in files.items() if k != BUNDLE_LOCK_FILENAME}
    _assert_no_path_collisions(payload_files, str(source))
    file_digests, actual_digest = _compute_file_digests(payload_files)

    if lock_meta is not None:
        if set(file_digests) != set(lock_meta.file_digests):
            raise PackageError(
                PackageErrorCode.DIGEST_MISMATCH,
                lock_meta.plugin_id,
                "bundle file inventory differs from bundle.lock.json",
                expected=lock_meta.content_digest,
                actual=actual_digest,
            )
        for rel, expected_file_digest in lock_meta.file_digests.items():
            if not hmac.compare_digest(file_digests[rel], expected_file_digest):
                raise PackageError(
                    PackageErrorCode.DIGEST_MISMATCH,
                    lock_meta.plugin_id,
                    f"tampered file {rel!r} fails SHA-256 verification",
                    expected=expected_file_digest,
                    actual=file_digests[rel],
                )
        if not hmac.compare_digest(actual_digest, lock_meta.content_digest):
            raise PackageError(
                PackageErrorCode.DIGEST_MISMATCH,
                lock_meta.plugin_id,
                "aggregate bundle digest differs from bundle.lock.json",
                expected=lock_meta.content_digest,
                actual=actual_digest,
            )

    if expected_digest is not None and not hmac.compare_digest(actual_digest, expected_digest):
        raise PackageError(
            PackageErrorCode.DIGEST_MISMATCH,
            str(source),
            "bundle content digest differs from expected pin",
            expected=expected_digest,
            actual=actual_digest,
        )

    # Stage into a temporary directory purely for static manifest + AST verification (zero exec).
    with tempfile.TemporaryDirectory(prefix="synth_verify_") as tmp:
        stage = Path(tmp)
        for rel, content in sorted(payload_files.items()):
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        if set(payload_files) == {"pack.json"}:
            verified_pack = _verify_data_only_pack_json(stage / "pack.json")
            if (
                verified_pack.metadata.content_digest in revoked_digests
                or (verified_pack.metadata.plugin_id, verified_pack.metadata.version)
                in revoked_releases
            ):
                raise PackageError(
                    PackageErrorCode.RELEASE_REVOKED,
                    verified_pack.metadata.plugin_id,
                    "release has been revoked",
                )
            return VerifiedBundle(
                metadata=_agreed(lock_meta, verified_pack.metadata),
                manifest=None,
                source_format=BundleFormat.DATA_ONLY_PACK,
                source_path=source,
                payload_files=payload_files,
            )
        try:
            manifest = load_plugin_manifest(stage, enforce_current_api=False)
            assert_no_private_sdk_imports(stage, plugin_id=manifest.id)
        except SdkValidationError as exc:
            if exc.code is SdkErrorCode.CAPABILITY_UNKNOWN:
                raise PackageError(PackageErrorCode.CAPABILITY_UNKNOWN, exc.plugin_id, str(exc)) from exc
            if exc.code is SdkErrorCode.PRIVATE_SDK_FORBIDDEN:
                raise PackageError(
                    PackageErrorCode.PRIVATE_SDK_FORBIDDEN, exc.plugin_id, str(exc)
                ) from exc
            raise PackageError(PackageErrorCode.BUNDLE_INVALID, exc.plugin_id, str(exc)) from exc

    if actual_digest in revoked_digests or (manifest.id, manifest.version) in revoked_releases:
        raise PackageError(
            PackageErrorCode.RELEASE_REVOKED,
            manifest.id,
            f"release {manifest.id}@{manifest.version} ({actual_digest[:12]}) is revoked",
        )

    if manifest.sdk_api != host_api_version:
        raise PackageError(
            PackageErrorCode.HOST_INCOMPATIBLE,
            manifest.id,
            f"plugin requires sdk_api={manifest.sdk_api}, host provides {host_api_version}",
            expected=str(host_api_version),
            actual=str(manifest.sdk_api),
        )
    if parse_semver(host_version) < parse_semver(manifest.min_host_version):
        raise PackageError(
            PackageErrorCode.HOST_INCOMPATIBLE,
            manifest.id,
            f"plugin requires host >= {manifest.min_host_version}, current host is {host_version}",
            expected=manifest.min_host_version,
            actual=host_version,
        )

    deps_map = dict(_DEFAULT_HOST_DEPS)
    if available_dependencies:
        deps_map.update(available_dependencies)
    locked_deps: list[LockedDependency] = []
    for dep in manifest.dependencies:
        avail = deps_map.get(dep.package_id)
        if avail is None:
            if not dep.optional:
                raise PackageError(
                    PackageErrorCode.DEPENDENCY_INCOMPATIBLE,
                    manifest.id,
                    f"missing required dependency {dep.package_id!r} ({dep.version_range})",
                )
        elif not version_satisfies(avail, dep.version_range):
            raise PackageError(
                PackageErrorCode.DEPENDENCY_INCOMPATIBLE,
                manifest.id,
                f"dependency {dep.package_id!r} version {avail} fails constraint {dep.version_range}",
                expected=dep.version_range,
                actual=avail,
            )
        locked_deps.append(
            LockedDependency(dep.package_id, dep.version_range, avail, dep.optional)
        )

    manifest_meta = BundleMetadata(
        schema=BUNDLE_SCHEMA_VERSION,
        plugin_id=manifest.id,
        version=manifest.version,
        kind=manifest.kind,
        executable=manifest.executable,
        content_digest=actual_digest,
        file_digests=file_digests,
        dependency_lock=tuple(locked_deps),
        provenance=PackageProvenance(
            source_type=fmt.value,
            source_uri=str(source.resolve()),
            publisher=manifest.author,
            built_at=datetime.now(UTC).isoformat(),
        ),
        compatibility=PackageCompatibility(
            sdk_api=manifest.sdk_api,
            min_host_version=manifest.min_host_version,
            surfaces=manifest.surfaces,
            platforms=manifest.platforms,
        ),
        requested_grants=manifest.grants,
    )
    return VerifiedBundle(
        metadata=_agreed(lock_meta, manifest_meta),
        manifest=manifest,
        source_format=fmt,
        source_path=source,
        payload_files=payload_files,
    )

