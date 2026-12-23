"""Bundle one verified native runtime into a platform wheel (beta or public edition).

A public wheel must be built from the public tree (``uv build --wheel <tree>/python``);
``--edition public --export-tree <tree>`` refuses any wheel whose package files differ from
that tree.
"""

import argparse
import base64
import csv
import hashlib
import io
import json
import re
import struct
import subprocess
import sys
import zipfile
from enum import StrEnum
from pathlib import Path

from synth_code import versioning
from synth_code.edition import Edition
from synth_code.lua_host import APP_HOST, IDENTITY, LuaHost, LuaHostRefused, record_path
from synth_code.lua_host import run as run_lua

if __package__:
    from . import backend_wheels
    from .build_lua_host import build as build_lua_host
else:
    import backend_wheels
    from build_lua_host import build as build_lua_host

PLATFORM_TAG = "macosx_15_0_arm64"
# Unmeasured: the glibc floor is the plan's ubuntu-24.04 target, not an ABI report
# (a native ABI check is planned).
LINUX_PLATFORM_TAG = "manylinux_2_39_x86_64"
# `file -b` description fragment -> wheel platform tag.
PLATFORMS = {
    "Mach-O 64-bit executable arm64": PLATFORM_TAG,
    "ELF 64-bit LSB pie executable, x86-64": LINUX_PLATFORM_TAG,
}
EDITION_MODULE = "synth_code/edition.py"
EDITION_LINES = {
    Edition.BETA: b"\nBUILD_EDITION = Edition.BETA\n",
    Edition.PUBLIC: b"\nBUILD_EDITION = Edition.PUBLIC\n",
}
# Qualification fault hooks; a public runtime must not carry them (verify_publish.py).
QUALIFICATION_HOOKS = (
    b"SYNTH_CODE_EXIT_AFTER_WRITE",
    b"SYNTH_CODE_EXIT_BEFORE_STREAM_PROJECTION",
)
# Build-host home directories; a public runtime must be built path-clean
# (`.cargo/config.toml` remaps, or RUSTFLAGS --remap-path-prefix in CI).
# Built from parts so the export scrub (which flags literal user-home paths) stays clean.
HOME_PATH_PREFIXES = tuple(b"/" + root + b"/" for root in (b"Users", b"home"))
MACHO_MAGIC_64 = 0xFEEDFACF
LC_VERSION_MIN_MACOSX = 0x24
LC_BUILD_VERSION = 0x32
MACOSX_TAG = re.compile(r"^macosx_(\d+)_(\d+)_")
TEMPER_PROVENANCE_FILES = ("ORIGIN", "SOURCE.json")
# The runtime carries the Lua host, compiled from this pinned source.
LUA_LICENSE_FILES = ("LICENSE", "SOURCE.json")


class WheelMetadataInvalid(ValueError):
    """The pure wheel's METADATA does not name exactly one version."""


class PackageRefusal(StrEnum):
    EDITION_LINE_COUNT = "package_edition_line_count"
    PUBLIC_RUNTIME_HAS_QUALIFICATION_HOOKS = "package_public_runtime_has_qualification_hooks"
    UNSUPPORTED_NATIVE_RUNTIME = "package_unsupported_native_runtime"
    PUBLIC_RUNTIME_HAS_HOME_PATHS = "package_public_runtime_has_home_paths"
    RUNTIME_MINOS_BELOW_TAG = "package_runtime_minos_below_tag"
    RUNTIME_MACHO_INVALID = "package_runtime_macho_invalid"
    PUBLIC_WHEEL_NOT_FROM_EXPORT = "package_public_wheel_not_from_export"
    PUBLIC_EXPORT_TREE_MISSING = "package_public_export_tree_missing"
    BACKEND_WHEEL_REFUSED = "package_backend_wheel_refused"
    TEMPER_PROVENANCE_MISSING = "package_temper_provenance_missing"
    PUBLIC_VERSION_UNSTAMPED = "package_public_version_unstamped"
    LUA_HOST_NEEDS_A_MAC = "package_lua_host_needs_a_mac"
    RUNTIME_LUA_DIFFERS = "package_runtime_lua_differs"


class PackageRefused(ValueError):
    """Typed refusal from wheel assembly: code, stage and cause."""

    def __init__(self, code: PackageRefusal, stage: str, cause: str):
        self.code, self.stage, self.cause = code, stage, cause
        super().__init__(f"{code}: stage={stage}: {cause}")


def platform_tag(description: str) -> str:
    """The wheel tag for a runtime, from its ``file -b`` description."""
    tags = [tag for fragment, tag in PLATFORMS.items() if fragment in description]
    if len(tags) != 1:
        raise PackageRefused(PackageRefusal.UNSUPPORTED_NATIVE_RUNTIME, "platform_tag", description.strip())
    return tags[0]


def edition_module(source: bytes, edition: Edition) -> bytes:
    """Return ``source`` built as ``edition``; exactly one BETA line must be present."""
    beta, public = EDITION_LINES[Edition.BETA], EDITION_LINES[Edition.PUBLIC]
    if source.count(beta) != 1 or public in source:
        raise PackageRefused(
            PackageRefusal.EDITION_LINE_COUNT,
            "edition_rewrite",
            f"beta_lines={source.count(beta)} public_lines={source.count(public)}",
        )
    return source.replace(beta, EDITION_LINES[edition])


def macho_minos(runtime: bytes) -> tuple[int, int]:
    """(major, minor) of a 64-bit little-endian Mach-O's minimum macOS version.

    Reads ``LC_BUILD_VERSION`` (or legacy ``LC_VERSION_MIN_MACOSX``) from the load
    commands, so packaging needs no ``otool``.
    """
    if len(runtime) < 32 or struct.unpack_from("<I", runtime)[0] != MACHO_MAGIC_64:
        raise PackageRefused(PackageRefusal.RUNTIME_MACHO_INVALID, "minos_check", "not a 64-bit Mach-O")
    ncmds, sizeofcmds = struct.unpack_from("<II", runtime, 16)
    offset, end = 32, min(32 + sizeofcmds, len(runtime))
    for _ in range(ncmds):
        if offset + 8 > end:
            break
        cmd, cmdsize = struct.unpack_from("<II", runtime, offset)
        if cmdsize < 8:
            break
        field = {LC_BUILD_VERSION: 12, LC_VERSION_MIN_MACOSX: 8}.get(cmd)
        if field is not None and offset + field + 4 <= end:
            version = struct.unpack_from("<I", runtime, offset + field)[0]
            return version >> 16, (version >> 8) & 0xFF
        offset += cmdsize
    raise PackageRefused(
        PackageRefusal.RUNTIME_MACHO_INVALID, "minos_check", f"no macOS version load command in {ncmds} commands"
    )


def require_minos_matches_tag(runtime: bytes, platform: str) -> None:
    """Refuse a Mach-O whose minimum macOS is below the wheel tag's (non-macOS tags pass)."""
    match = MACOSX_TAG.match(platform)
    if match is None:
        return
    tagged = (int(match[1]), int(match[2]))
    minos = macho_minos(runtime)
    if minos < tagged:
        raise PackageRefused(
            PackageRefusal.RUNTIME_MINOS_BELOW_TAG,
            "minos_check",
            f"minos={minos[0]}.{minos[1]} tag={platform}",
        )


def require_public_runtime(runtime: bytes, platform: str) -> None:
    hooks = [hook.decode() for hook in QUALIFICATION_HOOKS if hook in runtime]
    if hooks:
        raise PackageRefused(
            PackageRefusal.PUBLIC_RUNTIME_HAS_QUALIFICATION_HOOKS, "runtime_check", ",".join(hooks)
        )
    counts = {prefix.decode(): runtime.count(prefix) for prefix in HOME_PATH_PREFIXES}
    if any(counts.values()):
        first = min(runtime.find(prefix) for prefix in HOME_PATH_PREFIXES if prefix in runtime)
        sample = runtime[first : first + 64].split(b"\0", 1)[0].decode(errors="replace")
        raise PackageRefused(
            PackageRefusal.PUBLIC_RUNTIME_HAS_HOME_PATHS,
            "runtime_check",
            " ".join(f"{prefix}={count}" for prefix, count in counts.items()) + f" first={sample!r}",
        )
    require_minos_matches_tag(runtime, platform)


def wheel_version(wheel_metadata: bytes) -> str:
    """The one version a wheel's METADATA names."""
    versions = [
        line.split(":", 1)[1].strip()
        for line in wheel_metadata.decode().splitlines()
        if line.startswith("Version:")
    ]
    if len(versions) != 1:
        raise WheelMetadataInvalid(f"wheel_metadata_version_count: {len(versions)}")
    return versions[0]


def require_public_version(wheel_metadata: bytes) -> versioning.BuildKind:
    """A public wheel ships a release, a nightly or a stamped local build, never the bare X.Y.Z.dev0."""
    version = wheel_version(wheel_metadata)
    try:
        return versioning.stamped_kind(version)
    except versioning.VersionRefused as refused:
        raise PackageRefused(PackageRefusal.PUBLIC_VERSION_UNSTAMPED, "version_check", refused.cause) from None


def native_manifest(wheel_metadata: bytes, runtime: bytes, platform: str = PLATFORM_TAG) -> bytes:
    """Bind the runtime bytes to the wheel version that `synth_code.native` verifies."""
    manifest = {
        "version": wheel_version(wheel_metadata),
        "sha256": hashlib.sha256(runtime).hexdigest(),
        "platform": platform,
    }
    return (json.dumps(manifest, sort_keys=True) + "\n").encode()


# Public wheel = exported tree. The pure wheel is built from the export's Python project
# (`python/` in the exported layout); bundle() checks every wheel file under these packages
# against that tree, byte for byte, so a beta-tree wheel (or a stray beta-only module) is
# refused by name. Native files are added after the check.
EXPORT_PROJECT_ROOT = "python"
EXPORT_PYTHON_ROOT = f"{EXPORT_PROJECT_ROOT}/src"
# The exported (public) project file: package name and version live here, not at the root.
EXPORT_PYPROJECT = f"{EXPORT_PROJECT_ROOT}/pyproject.toml"
EXPORT_PACKAGES = ("synth_code", "synth_code_plugins")
# Exported files outside the wheel's package data; nothing else may be missing.
EXPORT_ONLY_FILES = frozenset({"synth_code_plugins/_sdk/README.md"})


def export_package_files(export_tree: Path) -> dict[str, bytes]:
    """Every file of the exported Python packages, keyed by its wheel path."""
    root = export_tree / EXPORT_PYTHON_ROOT
    if not all((root / package).is_dir() for package in EXPORT_PACKAGES):
        raise PackageRefused(
            PackageRefusal.PUBLIC_EXPORT_TREE_MISSING, "export_tree", f"no {EXPORT_PACKAGES} under {root}"
        )
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for package in EXPORT_PACKAGES
        for path in sorted((root / package).rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def require_wheel_matches_export(
    entries: dict[str, tuple[bytes, int]], export_tree: Path, *, platform: str | None = None, distribution: str = "",
) -> None:
    """Refuse a public pure wheel whose package files are not exactly the export's."""
    exported = export_package_files(export_tree)
    wheel = {name: data for name, (data, _) in entries.items() if not name.split("/", 1)[0].endswith(".dist-info")}
    if platform is not None:
        try:
            companions = backend_wheels.verify(wheel, platform, distribution)
        except backend_wheels.BackendWheelRefused as error:
            raise PackageRefused(PackageRefusal.BACKEND_WHEEL_REFUSED, "backend_wheels", str(error)) from error
        for member in companions:
            del wheel[member]
    extra = sorted(set(wheel) - set(exported))
    missing = sorted(set(exported) - set(wheel) - EXPORT_ONLY_FILES)
    changed = sorted(name for name in set(wheel) & set(exported) if wheel[name] != exported[name])
    if extra or missing or changed:
        raise PackageRefused(
            PackageRefusal.PUBLIC_WHEEL_NOT_FROM_EXPORT,
            "export_contents",
            f"extra={extra} missing={missing} changed={changed}",
        )


def temper_provenance(temper: Path) -> str:
    """Name the vendored Temper provenance file (SOURCE.json in beta and public; ORIGIN only in old trees)."""
    for filename in TEMPER_PROVENANCE_FILES:
        if (temper / filename).is_file():
            return filename
    raise PackageRefused(
        PackageRefusal.TEMPER_PROVENANCE_MISSING,
        "temper_licenses",
        f"none of {', '.join(TEMPER_PROVENANCE_FILES)} under {temper}",
    )


def stage_companions(entries, platform, wheelhouse, distribution):
    """Return only locked wheel payloads for the runtime's platform."""
    try:
        selected = backend_wheels.expected(
            {name: data for name, (data, _) in entries.items()}, platform, distribution,
        )
        if selected and wheelhouse is None:
            raise backend_wheels.BackendWheelRefused("Supply --backend-wheelhouse for the frozen local wheels")
        verified = {}
        for member, item in selected.items():
            path = wheelhouse / item.filename
            with path.open("rb") as stream:
                data = stream.read(backend_wheels.MAX_COMPANION_BYTES + 1)
            if len(data) > backend_wheels.MAX_COMPANION_BYTES:
                raise backend_wheels.BackendWheelRefused(f"Oversized backend wheel {item.filename}")
            item.verify(data)
            verified[member] = (data, 0o100644 << 16)
        return verified
    except (OSError, backend_wheels.BackendWheelRefused) as error:
        raise PackageRefused(PackageRefusal.BACKEND_WHEEL_REFUSED, "backend_wheels", str(error)) from error


def stage_bundled_shared(entries, platform, distribution):
    """Expose beta's verified shared pack wheels at the installed prefix."""
    try:
        selected = backend_wheels.expected(
            {name: data for name, (data, _) in entries.items()}, platform, distribution,
        )
        staged = {}
        for member, item in selected.items():
            if len(item.packs) < 2:
                continue
            for pack in sorted(item.packs):
                source = f"synth_code_plugins/{pack}/backend/wheelhouse/{item.filename}"
                if source in entries:
                    data, _ = entries[source]
                    item.verify(data)
                    staged[member] = (data, 0o100644 << 16)
            if member not in staged:
                raise backend_wheels.BackendWheelRefused(f"Missing bundled shared wheel {item.filename}")
        return staged
    except backend_wheels.BackendWheelRefused as error:
        raise PackageRefused(PackageRefusal.BACKEND_WHEEL_REFUSED, "backend_wheels", str(error)) from error


def app_lua_host(daemon: Path) -> dict[str, tuple[bytes, int]]:
    """The Lua host for the app's notebook and its record, once the runtime's own Lua answers as it does."""
    if sys.platform != "darwin":
        raise PackageRefused(PackageRefusal.LUA_HOST_NEEDS_A_MAC, "lua_host", "build the macOS wheel on a Mac")
    host = build_lua_host()
    own, runtime = LuaHost((str(host),)), LuaHost((str(Path(daemon).resolve()), "lua-host"))
    try:
        same = run_lua(runtime, IDENTITY, b"", seconds=20) == run_lua(own, IDENTITY, b"", seconds=20)
    except LuaHostRefused as error:
        raise PackageRefused(PackageRefusal.RUNTIME_LUA_DIFFERS, "lua_host", f"{error.code}: {error}") from error
    if not same:
        raise PackageRefused(PackageRefusal.RUNTIME_LUA_DIFFERS, "lua_host", "the runtime carries another Lua")
    return {
        f"synth_code/desktop_src/{APP_HOST.name}": (host.read_bytes(), 0o100755 << 16),
        f"synth_code/desktop_src/{record_path(APP_HOST).name}": (record_path(host).read_bytes(), 0o100644 << 16),
    }


def bundle(
    pure, daemon, output, edition: Edition = Edition.BETA, export_tree: Path | None = None,
    *, backend_wheelhouse: Path | None = None,
):
    tag = platform_tag(subprocess.check_output(["file", "-b", daemon], text=True))
    destination = output / (pure.name.replace("py3-none-any", "py3-none-" + tag))
    if destination.name == pure.name:
        raise ValueError("Unexpected wheel tag")
    with zipfile.ZipFile(pure) as source:
        entries = {
            item.filename: (source.read(item), item.external_attr)
            for item in source.infolist()
        }
    metadata = next(
        name.rsplit("/", 1)[0] for name in entries if name.endswith(".dist-info/WHEEL")
    )
    del entries[metadata + "/RECORD"]
    wheel, mode = entries[metadata + "/WHEEL"]
    entries[metadata + "/WHEEL"] = (
        wheel.replace(b"Root-Is-Purelib: true", b"Root-Is-Purelib: false").replace(
            b"py3-none-any", ("py3-none-" + tag).encode()
        ),
        mode,
    )
    runtime = daemon.read_bytes()
    if edition is Edition.PUBLIC:
        require_public_version(entries[metadata + "/METADATA"][0])
        require_public_runtime(runtime, tag)
    if edition is Edition.PUBLIC:
        if export_tree is None:
            raise PackageRefused(
                PackageRefusal.PUBLIC_EXPORT_TREE_MISSING, "export_tree", "--edition public requires --export-tree"
            )
        # The export already rewrote BUILD_EDITION; the wheel carries it unchanged.
        require_wheel_matches_export(entries, export_tree)
        companions = stage_companions(entries, tag, backend_wheelhouse, metadata.removesuffix(".dist-info"))
        entries.update(companions)
    else:
        companions = (
            stage_companions(entries, tag, backend_wheelhouse, metadata.removesuffix(".dist-info"))
            if backend_wheelhouse is not None
            else stage_bundled_shared(entries, tag, metadata.removesuffix(".dist-info"))
        )
        entries.update(companions)
        module, module_mode = entries[EDITION_MODULE]
        entries[EDITION_MODULE] = (edition_module(module, edition), module_mode)
    entries["synth_code/native/synth-code-runtime"] = (runtime, 0o100755 << 16)
    entries["synth_code/native/manifest.json"] = (
        native_manifest(entries[metadata + "/METADATA"][0], runtime, tag),
        0o100644 << 16,
    )
    if tag == PLATFORM_TAG:
        # `synth-code desktop install` gives it to the notebook of the app it builds.
        entries.update(app_lua_host(daemon))
    temper = Path(__file__).resolve().parents[1] / "vendor" / "temper"
    for filename in ("LICENSE-APACHE", "LICENSE-MIT", temper_provenance(temper)):
        entries[f"{metadata}/licenses/temper/{filename}"] = (
            (temper / filename).read_bytes(),
            0o100644 << 16,
        )
    lua = Path(__file__).resolve().parents[1] / "crates" / "lua-host" / "lua"
    for filename in LUA_LICENSE_FILES:
        entries[f"{metadata}/licenses/lua/{filename}"] = ((lua / filename).read_bytes(), 0o100644 << 16)
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for name, (data, _) in sorted(entries.items()):
        digest = (
            base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        )
        writer.writerow([name, "sha256=" + digest, len(data)])
    writer.writerow([metadata + "/RECORD", "", ""])
    entries[metadata + "/RECORD"] = (record.getvalue().encode(), 0o100644 << 16)
    output.mkdir(exist_ok=True, parents=True)
    with zipfile.ZipFile(destination, "w") as result:
        for name, (data, mode) in sorted(entries.items()):
            info = zipfile.ZipInfo(name, (2026, 12, 2, 0, 0, 0))
            info.create_system = 3
            info.external_attr = mode
            result.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return {
        "wheel": destination.name,
        "edition": edition.value,
        "platform": tag,
        "artifact_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
        "daemon_sha256": hashlib.sha256(runtime).hexdigest(),
        "backend_wheels": {name: hashlib.sha256(data).hexdigest() for name, (data, _) in companions.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for field in ("wheel", "daemon", "directory"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--edition", type=Edition, choices=list(Edition), default=Edition.BETA)
    parser.add_argument("--export-tree", type=Path, help="exported public tree the pure wheel was built from")
    parser.add_argument("--backend-wheelhouse", type=Path, help="directory of frozen backend dependency wheels")
    args = parser.parse_args()
    print(json.dumps(bundle(
        args.wheel, args.daemon, args.directory, args.edition, args.export_tree,
        backend_wheelhouse=args.backend_wheelhouse,
    ), indent=2))
