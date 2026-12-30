"""Verify selected Synth Code release assets before or after publication.

The public edition is proven by ``BUILD_EDITION = Edition.PUBLIC`` in
``synth_code/edition.py`` and by the native manifest ``scripts/package.py`` writes and
``synth_code.native`` verifies at startup.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from enum import StrEnum
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

try:
    import backend_wheels
    import elf_floor
except ModuleNotFoundError:
    from scripts import backend_wheels, elf_floor

__all__ = [
    "PublishRefusal",
    "PublishRefused",
    "bounded_file",
    "require",
    "requires_qualification",
    "verify",
    "verify_checked_out",
    "verify_registry_payload",
    "write_github_output",
]

PROJECT = "synth-code"
REPOSITORY = "synth-laboratories/synth-code"
STABLE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
NIGHTLY = re.compile(STABLE.pattern + r"\.dev[1-9][0-9]{0,3}")

NATIVE = "synth_code/native/synth-code-runtime"
NATIVE_MANIFEST = "synth_code/native/manifest.json"
NATIVE_PREFIX = "synth_code/native/"
# The installer refuses a wheel that does not list its dependencies with their checksums.
DEPENDENCY_LOCK = "synth_code/requirements.lock"
# Wheel platform tag -> the native platform `package.py` binds into native/manifest.json.
# A release ships exactly this set, all built from one export of one source commit. One Linux wheel
# ships under two tags; installer.EARLIER_LINUX_TAG says why and until when.
RELEASE_PLATFORMS = {
    "macosx_15_0_arm64": "macosx_15_0_arm64",
    "manylinux_2_34_x86_64": "manylinux_2_34_x86_64",
    "manylinux_2_39_x86_64": "manylinux_2_34_x86_64",
}
# The macOS wheel alone carries the Lua host of the app's notebook and the record of its bytes.
# `scripts/package.py` compiles it there; the export holds its source, `crates/lua-host`.
APP_PLATFORM = "macosx_15_0_arm64"
APP_LUA_HOST = "synth_code/desktop_src/synth-lua"
APP_LUA_RECORD = "synth_code/desktop_src/synth-lua.json"
# The public repository's project file (the export layout; `scripts/package.py` derives the
# same path from EXPORT_PROJECT_ROOT, and tests pin the two equal). Kept here, not imported:
# the source stage must not depend on `package.py` (which imports synth_code) being importable.
EXPORT_PYPROJECT = "python/pyproject.toml"
# The export's importable package root: `package.py` imports `synth_code` from here.
EXPORT_PACKAGE_ROOT = "python/src"
EDITION_MODULE = "synth_code/edition.py"
PUBLIC_EDITION_LINE = b"\nBUILD_EDITION = Edition.PUBLIC\n"
BETA_EDITION_LINE = b"\nBUILD_EDITION = Edition.BETA\n"
# Qualification fault hooks the beta runtime honours; a public runtime must not carry them
# (they exist only for crash-recovery qualification).
QUALIFICATION_HOOKS = (
    b"SYNTH_CODE_EXIT_AFTER_WRITE",
    b"SYNTH_CODE_EXIT_BEFORE_STREAM_PROJECTION",
)
# v0.0.6 ships ~800 wheel members (Python modules, bundled packs, desktop Swift sources, runtime, companions).
MAX_MEMBERS = 2048
# A platform wheel includes its runtime and the three lock-verified companion wheels (~63 MiB uncompressed on Linux).
MAX_BYTES = 128 * 1024 * 1024
# Multi-wheel manifest. The string `synth-code.publish-manifest.v2` already named the
# single-wheel shape (one `wheel` object); that shape and anything older is refused with
# `publish_manifest_schema_unsupported`, never read: no v0.0.1 asset was published with it.
SCHEMA = "synth-code.publish-manifest.v3"
RETIRED_SCHEMAS = ("synth-code.publish-manifest.v1", "synth-code.publish-manifest.v2")
MANIFEST_FIELDS = {
    "schema",
    "project",
    "version",
    "repository",
    "public_commit",
    "public_tree",
    "wheels",
}
WHEEL_FIELDS = {
    "filename",
    "platform",
    "native_platform",
    "sha256",
    "native_sha256",
    "source_commit",
}


class PublishRefusal(StrEnum):
    REQUEST_INVALID = "publish_request_invalid"
    ASSET_UNREADABLE = "publish_asset_unreadable"
    MANIFEST_DIGEST_MISMATCH = "publish_manifest_digest_mismatch"
    MANIFEST_SCHEMA_UNSUPPORTED = "publish_manifest_schema_unsupported"
    MANIFEST_INVALID = "publish_manifest_invalid"
    PLATFORM_SET_MISMATCH = "publish_platform_set_mismatch"
    MIXED_SOURCE_COMMITS = "publish_mixed_source_commits"
    WHEEL_SET_MISMATCH = "publish_wheel_set_mismatch"
    WHEEL_DIGEST_MISMATCH = "publish_wheel_digest_mismatch"
    WHEEL_UNSAFE = "publish_wheel_unsafe"
    NOT_PUBLIC_EDITION = "publish_not_public_edition"
    RUNTIME_DIGEST_MISMATCH = "publish_runtime_digest_mismatch"
    RUNTIME_HAS_QUALIFICATION_HOOKS = "publish_runtime_has_qualification_hooks"
    NATIVE_MANIFEST_UNBOUND = "publish_native_manifest_unbound"
    RUNTIME_NOT_EXECUTABLE = "publish_runtime_not_executable"
    WHEEL_IDENTITY_MISMATCH = "publish_wheel_identity_mismatch"
    WHEEL_TAG_MISMATCH = "publish_wheel_tag_mismatch"
    SECOND_NAME_DIFFERS = "publish_second_name_differs"
    LINUX_FLOOR_MISMATCH = "publish_linux_floor_mismatch"
    DEPENDENCY_LOCK_INCOMPLETE = "publish_dependency_lock_incomplete"
    WHEELS_PYTHON_DIFFER = "publish_wheels_python_differ"
    APP_LUA_HOST_UNBOUND = "publish_app_lua_host_unbound"
    EXPORT_HELPER_UNAVAILABLE = "publish_export_helper_unavailable"
    WHEEL_NOT_FROM_EXPORT = "publish_wheel_not_from_export"
    REGISTRY_MISMATCH = "publish_registry_mismatch"
    SOURCE_NOT_CHECKED_OUT = "publish_source_not_checked_out"
    SOURCE_PROJECT_MISSING = "publish_source_project_missing"
    GITHUB_OUTPUT_INVALID = "publish_github_output_invalid"


class PublishRefused(ValueError):
    """Typed refusal from release verification: code, stage and cause."""

    def __init__(self, code: PublishRefusal, stage: str, cause: str):
        self.code, self.stage, self.cause = code, stage, cause
        super().__init__(f"{code}: stage={stage}: {cause}")


def refuse_unless(condition, code: PublishRefusal, stage: str, cause: str) -> None:
    if not condition:
        raise PublishRefused(code, stage, cause)


class Channel(StrEnum):
    STABLE = "stable"
    NIGHTLY = "nightly"


def release_version(version: str, channel: Channel) -> str:
    pattern = NIGHTLY if channel is Channel.NIGHTLY else STABLE
    refuse_unless(
        pattern.fullmatch(version), PublishRefusal.REQUEST_INVALID, "request", f"invalid {channel} version: {version}",
    )
    return version


def wheel_filename(platform: str, version: str) -> str:
    return f"synth_code-{version}-py3-none-{platform}.whl"


def require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


def bounded_file(path: Path, limit: int) -> bytes:
    refuse_unless(
        path.is_file() and not path.is_symlink(),
        PublishRefusal.ASSET_UNREADABLE,
        "assets",
        f"expected a regular release file: {path.name}",
    )
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    refuse_unless(
        len(data) <= limit, PublishRefusal.ASSET_UNREADABLE, "assets", f"exceeds {limit} bytes: {path.name}"
    )
    return data


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def request(
    tag: str | None,
    manifest_sha256: str,
    *,
    version: str | None = None,
    channel: Channel = Channel.STABLE,
) -> str:
    """Validate the dispatch inputs and return their selected version."""
    if version is None:
        if channel is Channel.NIGHTLY:
            raise PublishRefused(PublishRefusal.REQUEST_INVALID, "request", "nightly requires --version")
        prefix = f"{PROJECT}-v"
        if tag is None or not tag.startswith(prefix):
            raise PublishRefused(PublishRefusal.REQUEST_INVALID, "request", f"expected stable tag {prefix}X.Y.Z")
        version = tag.removeprefix(prefix)
    release_version(version, channel)
    expected_tag = None if channel is Channel.NIGHTLY else f"{PROJECT}-v{version}"
    refuse_unless(
        tag == expected_tag, PublishRefusal.REQUEST_INVALID, "request",
        f"expected {channel} tag {expected_tag}, got {tag}",
    )
    refuse_unless(
        re.fullmatch(r"[0-9a-f]{64}", manifest_sha256),
        PublishRefusal.REQUEST_INVALID,
        "request",
        "manifest sha256 is not 64 lowercase hex digits",
    )
    return version


def verify_source(
    repo: Path, tag: str | None, commit: str, tree: str, *,
    version: str, channel: Channel = Channel.STABLE,
) -> None:
    def git(*arguments: str) -> bytes:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", repo, *arguments], timeout=15
        ).strip()

    if channel is Channel.NIGHTLY:
        require(
            git("rev-parse", "HEAD", "refs/remotes/origin/nightly").decode().splitlines() == [commit, commit],
            "Nightly must match the checkout and origin/nightly",
        )
    else:
        require(
            git("rev-parse", f"refs/tags/{tag}^{{commit}}").decode() == commit,
            "Tag does not select the qualified public commit",
        )
    require(
        git("rev-parse", f"{commit}^{{tree}}").decode() == tree,
        "Tagged source tree differs from the qualified export",
    )
    if channel is Channel.STABLE:
        subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "merge-base", "--is-ancestor",
             commit, "refs/remotes/origin/main"],
            check=True,
            timeout=15,
        )
    pyproject = EXPORT_PYPROJECT
    shown = subprocess.run(
        ["git", "--no-replace-objects", "-C", repo, "show", f"{commit}:{pyproject}"],
        capture_output=True,
        check=False,
        timeout=15,
    )
    refuse_unless(
        shown.returncode == 0,
        PublishRefusal.SOURCE_PROJECT_MISSING,
        "source",
        f"{commit} has no {pyproject} (public export layout): {shown.stderr.decode(errors='replace').strip()}",
    )
    project = tomllib.loads(shown.stdout.decode())["project"]
    require(
        (project["name"], project["version"]) == (PROJECT, version),
        "Tagged source package identity mismatch",
    )


@dataclass(frozen=True)
class WheelEntry:
    filename: str
    platform: str
    native_platform: str
    sha256: str
    native_sha256: str
    source_commit: str


# SUB-1616. The approved manifest commits to private reports without publishing their contents.
REQUIRED_CHECKS = {
    "hosted_security": {"core", "web", "image", "dependencies", "access", "migration_rollback"},
    "oss_security": {"export", "dependencies", "mac_wheel", "linux_wheel", "installer", "approvals"},
    "installed_tui": {"clean", "screen", "provider", "journal", "approval"},
    "installed_mac": {"recovery", "offline_notebook", "shared_session", "session_isolation"},
}
MAX_AGE_SECONDS = 24 * 60 * 60


def candidate_digest(manifest: dict) -> str:
    identity = {key: manifest[key] for key in MANIFEST_FIELDS}
    return sha(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode())


def draft_assets(release: dict, *, release_id: str, commit: str, version: str) -> dict[str, int]:
    """Select only the public PyPI payload from a draft on this exact commit."""
    require(re.fullmatch(r"[1-9][0-9]{0,18}", release_id), "Invalid release ID")
    require(type(release.get("id")) is int and str(release["id"]) == release_id
            and release.get("draft") is True and release.get("prerelease") is False
            and release.get("tag_name") == f"{PROJECT}-v{version}"
            and release.get("target_commitish") == commit
            and re.fullmatch(r"[0-9a-f]{40}", commit), "Wrong release draft or source")
    expected = {wheel_filename(platform, version): MAX_BYTES for platform in RELEASE_PLATFORMS}
    expected["publish-manifest.json"] = 16_384
    rows = release.get("assets")
    require(isinstance(rows, list) and len(rows) == len(expected), "Unexpected draft asset count")
    selected = {}
    for row in rows:
        require(isinstance(row, dict), "Invalid draft asset")
        name, asset_id, size = row.get("name"), row.get("id"), row.get("size")
        require(isinstance(name, str) and name in expected and name not in selected
                and type(asset_id) is int and asset_id > 0 and asset_id not in selected.values()
                and type(size) is int and 0 < size <= expected[name]
                and row.get("state") == "uploaded", "Invalid or duplicate draft asset")
        selected[name] = asset_id
    return selected


def requires_qualification(version: str) -> bool:
    """The stable evidence requirement started at 0.0.8 and carries forward."""
    if NIGHTLY.fullmatch(version):
        return False
    release_version(version, Channel.STABLE)
    return tuple(map(int, version.split("."))) >= (0, 0, 8)


def verify_qualification(manifest: dict, *, now: int) -> None:
    """Require four current receipts for these exact artifacts before stable promotion."""
    receipts = manifest.get("qualification")
    require(isinstance(receipts, dict) and set(receipts) == REQUIRED_CHECKS.keys(),
            "Stable promotion requires hosted and OSS security, installed TUI and Mac evidence")
    candidate = candidate_digest(manifest)
    reports = set()
    for lane, row in receipts.items():
        require(isinstance(row, dict) and set(row) == {
            "candidate_sha256", "report_sha256", "completed_at", "passed", "failed", "skipped", "checks"
        }, f"{lane}: invalid receipt fields")
        require(row["candidate_sha256"] == candidate, f"{lane}: candidate changed")
        stamp = row["completed_at"]
        require(type(stamp) is int and 0 <= now - stamp <= MAX_AGE_SECONDS,
                f"{lane}: stale or future evidence")
        require(all(type(row[k]) is int for k in ("passed", "failed", "skipped"))
                and row["passed"] >= len(REQUIRED_CHECKS[lane]) and row["failed"] == row["skipped"] == 0,
                f"{lane}: failed, empty or incomplete")
        require(row["checks"] == sorted(REQUIRED_CHECKS[lane]), f"{lane}: required coverage changed")
        digest = row["report_sha256"]
        require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                and digest != "0" * 64 and digest not in reports, f"{lane}: invalid or reused report")
        reports.add(digest)


def parse_manifest(raw: bytes, *, version: str) -> tuple[dict, tuple[WheelEntry, ...]]:
    manifest = json.loads(raw)
    schema = manifest.get("schema") if isinstance(manifest, dict) else None
    refuse_unless(
        schema == SCHEMA,
        PublishRefusal.MANIFEST_SCHEMA_UNSUPPORTED,
        "manifest",
        f"schema {schema!r}" + (" is retired (single-wheel)" if schema in RETIRED_SCHEMAS else "") + f"; expected {SCHEMA}",
    )
    refuse_unless(
        set(manifest) == MANIFEST_FIELDS | ({"qualification"} if requires_qualification(version) else set()),
        PublishRefusal.MANIFEST_INVALID,
        "manifest",
        f"fields {sorted(manifest)}",
    )
    refuse_unless(
        (manifest["project"], manifest["version"], manifest["repository"]) == (PROJECT, version, REPOSITORY),
        PublishRefusal.MANIFEST_INVALID,
        "manifest",
        "publication identity mismatch",
    )
    for key in ("public_commit", "public_tree"):
        refuse_unless(
            isinstance(manifest[key], str) and re.fullmatch(r"[0-9a-f]{40}", manifest[key]),
            PublishRefusal.MANIFEST_INVALID,
            "manifest",
            f"invalid {key}",
        )
    listed = manifest["wheels"]
    refuse_unless(
        isinstance(listed, list) and listed and all(isinstance(w, dict) and set(w) == WHEEL_FIELDS for w in listed),
        PublishRefusal.MANIFEST_INVALID,
        "manifest",
        f"each wheel needs exactly {sorted(WHEEL_FIELDS)}",
    )
    wheels = tuple(WheelEntry(**w) for w in listed)
    platforms = [w.platform for w in wheels]
    refuse_unless(
        sorted(platforms) == sorted(RELEASE_PLATFORMS),
        PublishRefusal.PLATFORM_SET_MISMATCH,
        "manifest",
        f"listed {sorted(platforms)}; a release ships exactly {sorted(RELEASE_PLATFORMS)}",
    )
    for w in wheels:
        refuse_unless(
            w.filename == wheel_filename(w.platform, version) and w.native_platform == RELEASE_PLATFORMS[w.platform],
            PublishRefusal.MANIFEST_INVALID,
            "manifest",
            f"{w.platform}: filename {w.filename!r} / native platform {w.native_platform!r}",
        )
        for field in ("sha256", "native_sha256"):
            refuse_unless(
                re.fullmatch(r"[0-9a-f]{64}", getattr(w, field)),
                PublishRefusal.MANIFEST_INVALID,
                "manifest",
                f"{w.platform}: invalid {field}",
            )
        refuse_unless(
            re.fullmatch(r"[0-9a-f]{7,40}", w.source_commit),
            PublishRefusal.MANIFEST_INVALID,
            "manifest",
            f"{w.platform}: invalid source_commit",
        )
    commits = {w.platform: w.source_commit for w in wheels}
    refuse_unless(
        len(set(commits.values())) == 1,
        PublishRefusal.MIXED_SOURCE_COMMITS,
        "manifest",
        f"release wheels must share one source commit: {commits}",
    )
    if requires_qualification(version):
        verify_qualification(manifest, now=int(time.time()))
    return manifest, wheels


def export_matcher(export_tree: Path):
    """`scripts/package.py`'s export-match check, or a typed refusal when it is not importable.

    `package.py` imports `synth_code`; the export tree carries it under EXPORT_PACKAGE_ROOT, so the
    check never depends on the caller's PYTHONPATH.
    """
    import sys

    root = str((export_tree / EXPORT_PACKAGE_ROOT).resolve())
    if root not in sys.path:
        sys.path.insert(0, root)
    previous_bytecode_setting = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        from package import PackageRefused, require_wheel_matches_export
    except ImportError as error:
        raise PublishRefused(
            PublishRefusal.EXPORT_HELPER_UNAVAILABLE, "export_match", f"scripts/package.py: {error}"
        ) from error
    finally:
        sys.dont_write_bytecode = previous_bytecode_setting
    return PackageRefused, require_wheel_matches_export


def python_files(entries: dict[str, tuple[bytes, int]], platform: str, *, version: str) -> dict[str, bytes]:
    """Package files every platform wheel must share: no dist-info, no native runtime."""
    files = {
        name: data
        for name, (data, _) in entries.items()
        if not name.split("/", 1)[0].endswith(".dist-info") and not name.startswith(NATIVE_PREFIX)
    }
    try:
        backend_wheels.verify(files, platform, f"synth_code-{version}")
    except backend_wheels.BackendWheelRefused as error:
        raise PublishRefused(PublishRefusal.WHEEL_NOT_FROM_EXPORT, f"backend_wheels:{platform}", str(error)) from error
    return files


def without_app_lua_host(files: dict[str, bytes], platform: str) -> dict[str, bytes]:
    """The files that every platform shares. The macOS wheel's Lua host must match the record beside it."""
    if platform != APP_PLATFORM:
        return files
    host, record = files.get(APP_LUA_HOST), files.get(APP_LUA_RECORD)
    bound = host is not None and record is not None
    if bound:
        try:
            bound = json.loads(record)["sha256"] == sha(host)
        except (ValueError, KeyError, TypeError):
            bound = False
    refuse_unless(
        bound, PublishRefusal.APP_LUA_HOST_UNBOUND, f"wheel:{platform}", f"{APP_LUA_RECORD} does not name {APP_LUA_HOST}",
    )
    return {name: data for name, data in files.items() if name not in (APP_LUA_HOST, APP_LUA_RECORD)}


def verify_wheel(assets: Path, entry: WheelEntry, *, version: str) -> dict[str, tuple[bytes, int]]:
    stage = f"wheel:{entry.platform}"
    wheel = assets / entry.filename
    refuse_unless(
        sha(bounded_file(wheel, MAX_BYTES)) == entry.sha256,
        PublishRefusal.WHEEL_DIGEST_MISMATCH,
        stage,
        entry.filename,
    )
    metadata_path = f"synth_code-{version}.dist-info"
    with zipfile.ZipFile(wheel) as archive:
        infos = archive.infolist()
        refuse_unless(
            0 < len(infos) <= MAX_MEMBERS and len({info.filename for info in infos}) == len(infos),
            PublishRefusal.WHEEL_UNSAFE,
            stage,
            "unexpected or duplicate member names",
        )
        refuse_unless(
            sum(info.file_size for info in infos) <= MAX_BYTES,
            PublishRefusal.WHEEL_UNSAFE,
            stage,
            "uncompressed size exceeds its limit",
        )
        for info in infos:
            path = PurePosixPath(info.filename)
            refuse_unless(
                not path.is_absolute()
                and ".." not in path.parts
                and "\\" not in info.filename
                and stat.S_ISREG(info.external_attr >> 16),
                PublishRefusal.WHEEL_UNSAFE,
                stage,
                f"unsafe member {info.filename}",
            )
        entries = {info.filename: (archive.read(info), info.external_attr >> 16) for info in infos}
    def member(name: str) -> bytes:
        refuse_unless(name in entries, PublishRefusal.WHEEL_UNSAFE, stage, f"missing member {name}")
        return entries[name][0]

    edition = member(EDITION_MODULE)
    refuse_unless(
        edition.count(PUBLIC_EDITION_LINE) == 1 and BETA_EDITION_LINE not in edition,
        PublishRefusal.NOT_PUBLIC_EDITION,
        stage,
        f"{EDITION_MODULE} must set BUILD_EDITION = Edition.PUBLIC exactly once",
    )
    runtime = member(NATIVE)
    refuse_unless(
        sha(runtime) == entry.native_sha256,
        PublishRefusal.RUNTIME_DIGEST_MISMATCH,
        stage,
        f"shipped {sha(runtime)} != manifest {entry.native_sha256}",
    )
    hooks = [hook.decode() for hook in QUALIFICATION_HOOKS if hook in runtime]
    refuse_unless(not hooks, PublishRefusal.RUNTIME_HAS_QUALIFICATION_HOOKS, stage, ",".join(hooks))
    expected_native = {"version": version, "sha256": entry.native_sha256, "platform": entry.native_platform}
    refuse_unless(
        json.loads(member(NATIVE_MANIFEST)) == expected_native,
        PublishRefusal.NATIVE_MANIFEST_UNBOUND,
        stage,
        f"{NATIVE_MANIFEST} != {expected_native}",
    )
    refuse_unless(
        entries[NATIVE][1] & 0o111 == 0o111,
        PublishRefusal.RUNTIME_NOT_EXECUTABLE,
        stage,
        f"mode {oct(entries[NATIVE][1])}",
    )
    metadata = BytesParser().parsebytes(member(f"{metadata_path}/METADATA"))
    refuse_unless(
        (metadata["Name"], metadata["Version"]) == (PROJECT, version),
        PublishRefusal.WHEEL_IDENTITY_MISMATCH,
        stage,
        f"{metadata['Name']} {metadata['Version']}",
    )
    locked = set(re.findall(r"^([a-z0-9-]+)==[^\s;]+(?: ;.*)? \\$", member(DEPENDENCY_LOCK).decode(), re.MULTILINE))
    needed = {
        re.split(r"[^A-Za-z0-9._-]", item, maxsplit=1)[0].lower().replace("_", "-").replace(".", "-")
        for item in metadata.get_all("Requires-Dist", []) if "extra ==" not in item
    }
    refuse_unless(
        needed <= locked, PublishRefusal.DEPENDENCY_LOCK_INCOMPLETE, stage,
        f"{DEPENDENCY_LOCK} lacks {', '.join(sorted(needed - locked))}",
    )
    fields = BytesParser().parsebytes(member(f"{metadata_path}/WHEEL"))
    refuse_unless(
        fields.get_all("Tag") == [f"py3-none-{entry.platform}"] and fields["Root-Is-Purelib"] == "false",
        PublishRefusal.WHEEL_TAG_MISMATCH,
        stage,
        f"Tag={fields.get_all('Tag')} Root-Is-Purelib={fields['Root-Is-Purelib']}",
    )
    if entry.platform != APP_PLATFORM:
        verify_linux_floor({name: data for name, (data, _) in entries.items()}, entry.platform, entry.native_platform)
    return entries


def verify_linux_floor(files: dict[str, bytes], platform: str, native_platform: str) -> None:
    """The native platform is the glibc that the programs, companions included, ask for; no name promises more."""
    stage = f"wheel:{platform}"
    try:
        floor, named = elf_floor.floor(files), elf_floor.tag_version(platform)
    except elf_floor.ElfRefused as error:
        raise PublishRefused(PublishRefusal.LINUX_FLOOR_MISMATCH, stage, str(error)) from error
    refuse_unless(
        floor.tag == native_platform and floor.version <= named, PublishRefusal.LINUX_FLOOR_MISMATCH, stage, str(floor),
    )


def verify_second_names(wheels: dict[str, dict[str, tuple[bytes, int]]], version: str) -> None:
    """Wheels of one native platform are one package: only the tag in WHEEL, and so RECORD, may differ."""
    dist = f"synth_code-{version}.dist-info"
    for platform, native in RELEASE_PLATFORMS.items():
        one, other = wheels[platform], wheels[native]
        differ = sorted(name for name in one.keys() | other.keys() if one.get(name) != other.get(name))
        refuse_unless(
            platform == native or set(differ) <= {f"{dist}/WHEEL", f"{dist}/RECORD"},
            PublishRefusal.SECOND_NAME_DIFFERS, "cross_wheel", f"{platform} vs {native}: {differ[:12]}",
        )


def verify(
    assets: Path,
    tag: str | None,
    manifest_sha256: str,
    *,
    repo: Path | None = None,
    export_tree: Path | None = None,
    version: str | None = None,
    channel: Channel = Channel.STABLE,
) -> dict:
    version = request(tag, manifest_sha256, version=version, channel=channel)
    raw = bounded_file(assets / "publish-manifest.json", 16_384)
    refuse_unless(
        sha(raw) == manifest_sha256,
        PublishRefusal.MANIFEST_DIGEST_MISMATCH,
        "manifest",
        f"{sha(raw)} != selected {manifest_sha256}",
    )
    manifest = verify_assets(assets, raw, export_tree=export_tree, version=version)
    if repo is not None:
        verify_source(repo, tag, manifest["public_commit"], manifest["public_tree"], version=version, channel=channel)
    return manifest


def verify_assets(
    assets: Path, raw: bytes, *, export_tree: Path | None = None, version: str,
) -> dict:
    """Verify manifest contents and wheel bytes before recording the manifest."""
    manifest, wheels = parse_manifest(raw, version=version)
    present = sorted(path.name for path in assets.glob("*.whl"))
    refuse_unless(
        present == sorted(w.filename for w in wheels),
        PublishRefusal.WHEEL_SET_MISMATCH,
        "assets",
        f"present {present}",
    )
    members = {w.platform: verify_wheel(assets, w, version=version) for w in wheels}
    verify_second_names(members, version)
    contents = {
        platform: without_app_lua_host(python_files(entries, platform, version=version), platform)
        for platform, entries in members.items()
    }
    source_contents = {
        platform: {name: data for name, data in files.items() if not backend_wheels.is_companion(name)}
        for platform, files in contents.items()
    }
    (first, reference), *rest = source_contents.items()
    for platform, files in rest:
        differ = sorted(n for n in set(files) | set(reference) if files.get(n) != reference.get(n))
        refuse_unless(
            not differ,
            PublishRefusal.WHEELS_PYTHON_DIFFER,
            "cross_wheel",
            f"{platform} vs {first}: {differ[:12]}{' ...' if len(differ) > 12 else ''} ({len(differ)} files)",
        )
    if export_tree is not None:
        package_refused, require_wheel_matches_export = export_matcher(export_tree)
        for platform, files in contents.items():
            try:
                require_wheel_matches_export(
                    {n: (d, 0o644) for n, d in files.items()}, export_tree,
                    platform=platform, distribution=f"synth_code-{version}",
                )
            except package_refused as error:
                raise PublishRefused(
                    PublishRefusal.WHEEL_NOT_FROM_EXPORT, f"export_match:{platform}", str(error)
                ) from error
    return manifest


def verify_checked_out(repo: Path, manifest: dict) -> str:
    """`--check-git`: the manifest and every wheel name the commit checked out in `repo`."""
    try:
        head = subprocess.check_output(
            ["git", "--no-replace-objects", "-C", repo, "rev-parse", "HEAD"], timeout=15
        ).decode().strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise PublishRefused(
            PublishRefusal.SOURCE_NOT_CHECKED_OUT, "check_git", f"git rev-parse HEAD in {repo}: {error}"
        ) from error
    refuse_unless(
        manifest["public_commit"] == head,
        PublishRefusal.SOURCE_NOT_CHECKED_OUT,
        "check_git",
        f"manifest public_commit {manifest['public_commit']} != checked-out HEAD {head}",
    )
    stray = sorted(w["filename"] for w in manifest["wheels"] if w["source_commit"] != head)
    refuse_unless(
        not stray,
        PublishRefusal.SOURCE_NOT_CHECKED_OUT,
        "check_git",
        f"wheels not built from checked-out HEAD {head}: {stray}",
    )
    return head


def write_github_output(path: Path, manifest: dict, manifest_sha256: str) -> None:
    """`--github-output`: append the step outputs publish.yml reads (`wheels` is space-separated)."""
    lines = {
        "manifest_sha256": manifest_sha256,
        "public_commit": manifest["public_commit"],
        "wheels": " ".join(sorted(w["filename"] for w in manifest["wheels"])),
    }
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.writelines(f"{key}={value}\n" for key, value in lines.items())
    except OSError as error:
        raise PublishRefused(
            PublishRefusal.GITHUB_OUTPUT_INVALID, "github_output", f"{path}: {error}"
        ) from error


def verify_registry_payload(payload: dict, manifest: dict) -> dict[str, str]:
    """Registry files must be exactly the manifest's wheels; returns filename -> download URL."""
    stage = "registry"
    info = payload["info"]
    version = manifest["version"]
    refuse_unless(
        (info["name"], info["version"]) == (PROJECT, version),
        PublishRefusal.REGISTRY_MISMATCH,
        stage,
        "package identity",
    )
    expected = {w["filename"]: w["sha256"] for w in manifest["wheels"]}
    files = {entry["filename"]: entry for entry in payload["urls"]}
    refuse_unless(
        len(files) == len(payload["urls"]) and set(files) == set(expected),
        PublishRefusal.REGISTRY_MISMATCH,
        stage,
        f"registry files {sorted(files)} != {sorted(expected)}",
    )
    urls = {}
    for filename, entry in files.items():
        address = urlsplit(entry["url"])
        refuse_unless(
            entry["packagetype"] == "bdist_wheel"
            and entry["yanked"] is False
            and entry["digests"]["sha256"] == expected[filename]
            and address.scheme == "https"
            and address.netloc == "files.pythonhosted.org"
            and address.path.endswith("/" + filename),
            PublishRefusal.REGISTRY_MISMATCH,
            stage,
            f"{filename}: type={entry['packagetype']} yanked={entry['yanked']} url={entry['url']}",
        )
        urls[filename] = entry["url"]
    return urls


def verify_registry(manifest: dict) -> None:
    endpoint = f"https://pypi.org/pypi/{PROJECT}/{manifest['version']}/json"
    # PyPI's per-version JSON can 404 for several minutes after an upload that the
    # project JSON and simple index already list (seen at 0.0.2): wait up to 10 minutes.
    for attempt in range(40):
        try:
            with urllib.request.urlopen(endpoint, timeout=15) as response:
                payload = response.read(1024 * 1024 + 1)
            break
        except urllib.error.HTTPError as error:
            if error.code != 404 or attempt == 39:
                raise
            time.sleep(15)
    refuse_unless(len(payload) <= 1024 * 1024, PublishRefusal.REGISTRY_MISMATCH, "registry", "metadata too large")
    expected = {w["filename"]: w["sha256"] for w in manifest["wheels"]}
    for filename, url in verify_registry_payload(json.loads(payload), manifest).items():
        with urllib.request.urlopen(url, timeout=30) as response:
            refuse_unless(response.geturl() == url, PublishRefusal.REGISTRY_MISMATCH, "registry", f"redirect for {filename}")
            wheel = response.read(MAX_BYTES + 1)
        refuse_unless(
            len(wheel) <= MAX_BYTES and sha(wheel) == expected[filename],
            PublishRefusal.REGISTRY_MISMATCH,
            "registry",
            f"downloaded {filename} differs from the selected release",
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--tag")
    parser.add_argument("--version", help="Required for nightly. Stable defaults to the version in --tag.")
    parser.add_argument("--channel", type=Channel, choices=list(Channel), default=Channel.STABLE)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--export-tree", type=Path, help="exported public tree; wheels must match it")
    parser.add_argument("--request-only", action="store_true")
    parser.add_argument("--registry", action="store_true")
    parser.add_argument(
        "--check-git", action="store_true", help="every wheel's source commit is the checked-out HEAD of --repo"
    )
    parser.add_argument("--github-output", type=Path, help="append step outputs (wheels, manifest_sha256)")
    args = parser.parse_args(argv)
    request(args.tag, args.manifest_sha256, version=args.version, channel=args.channel)
    if args.request_only:
        return
    if args.assets is None or args.repo is None:
        parser.error("--assets and --repo are required for release verification")
    manifest = verify(
        args.assets, args.tag, args.manifest_sha256, repo=args.repo, export_tree=args.export_tree,
        version=args.version, channel=args.channel
    )
    if args.check_git:
        verify_checked_out(args.repo, manifest)
    if args.registry:
        verify_registry(manifest)
    if args.github_output is not None:
        write_github_output(args.github_output, manifest, args.manifest_sha256)
    print(json.dumps(manifest, sort_keys=True))


if __name__ == "__main__":
    main()
