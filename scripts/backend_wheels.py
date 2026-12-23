"""Identify local pack dependencies from frozen uv locks and verify their bytes."""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from zipfile import ZipFile

PACKS = ("containers", "glyph", "harbor", "hillclimb")
PREFIX = "synth_code_plugins/"
# The macOS app's PDF wheel is locked in the same format; `synth-code desktop install` reads
# it from the installed package, so its place is fixed there rather than at the prefix.
APP = "desktop"
APP_WHEELS = "synth_code/desktop_src/NotebookVendor/"
LOCKS = {
    **{pack: f"{PREFIX}{pack}/backend/uv.lock" for pack in PACKS},
    APP: "synth_code/schema/pdf_wheel.lock",
}
WHEELHOUSE = ".data/data/share/synth-code/wheelhouse/"
SHA256 = re.compile(r"sha256:([0-9a-f]{64})\Z")
WHEEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*\.whl\Z")
MACOS_ARM64 = re.compile(r"macosx_(\d+)_(\d+)_arm64\Z")
MANYLINUX_X86_64 = re.compile(r"manylinux_(\d+)_(\d+)_x86_64\Z")
MAX_COMPANION_BYTES = 32 * 1024 * 1024


class BackendWheelRefused(ValueError):
    """A backend wheel differs from the frozen local dependency set."""


@dataclass(frozen=True, slots=True)
class Companion:
    packs: frozenset[str]
    filename: str
    sha256: str

    def member(self, distribution: str) -> str:
        if APP in self.packs:
            return f"{APP_WHEELS}{self.filename}"
        return f"{distribution}{WHEELHOUSE}{self.filename}"

    def verify(self, data: bytes) -> None:
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise BackendWheelRefused(f"Checksum mismatch for {self.filename}")


def is_companion(member: str) -> bool:
    return (
        WHEELHOUSE in member
        or member.startswith(APP_WHEELS)
        or (member.startswith(PREFIX) and "/backend/wheelhouse/" in member)
    )


def _platform_matches(filename: str, platform: str) -> bool:
    wheel_platform = filename.removesuffix(".whl").rsplit("-", 1)[-1]
    if wheel_platform == "any":
        return True
    if wheel_platform == "linux_x86_64":
        return MANYLINUX_X86_64.fullmatch(platform) is not None
    for matcher in (MACOS_ARM64, MANYLINUX_X86_64):
        wheel, release = matcher.fullmatch(wheel_platform), matcher.fullmatch(platform)
        if wheel and release:
            return tuple(map(int, wheel.groups())) <= tuple(map(int, release.groups()))
    return False


def _locked_wheel(pack: str, package: dict, platform: str) -> Companion | None:
    if pack == APP and MACOS_ARM64.fullmatch(platform) is None:
        return None
    source = package["source"]
    direct = source.get("path")
    if source.get("registry") != "wheelhouse" and not (
        isinstance(direct, str) and direct.startswith("wheelhouse/")
    ):
        return None
    matches = []
    for wheel in package.get("wheels", ()):
        filename = wheel.get("path", wheel.get("filename"))
        digest = SHA256.fullmatch(wheel.get("hash", ""))
        if not isinstance(filename, str) or not WHEEL_NAME.fullmatch(filename) or digest is None:
            raise BackendWheelRefused(f"Invalid local wheel entry in the {pack} lock")
        if direct is not None and direct != f"wheelhouse/{filename}":
            raise BackendWheelRefused(f"Invalid local wheel path in the {pack} lock")
        if _platform_matches(filename, platform):
            matches.append(Companion(frozenset({pack}), filename, digest[1]))
    if len(matches) != 1:
        raise BackendWheelRefused(f"Expected one wheel for {package['name']} on {platform}")
    return matches[0]


def expected(files: Mapping[str, bytes], platform: str, distribution: str) -> dict[str, Companion]:
    result = {}
    for pack, lock in LOCKS.items():
        raw = files.get(lock)
        if raw is None:
            continue
        try:
            packages = tomllib.loads(raw.decode("utf-8"))["package"]
            for package in packages:
                if item := _locked_wheel(pack, package, platform):
                    member = item.member(distribution)
                    previous = result.get(member)
                    if previous is not None:
                        if pack in previous.packs or previous.sha256 != item.sha256:
                            raise BackendWheelRefused(f"Conflicting local wheel pin for {item.filename} in {pack}")
                        item = Companion(previous.packs | item.packs, item.filename, item.sha256)
                    result[member] = item
        except (AttributeError, KeyError, TypeError, UnicodeError, tomllib.TOMLDecodeError) as error:
            raise BackendWheelRefused(f"Invalid backend lock for {pack}") from error
    return result


def verify(files: Mapping[str, bytes], platform: str, distribution: str) -> dict[str, Companion]:
    companions = expected(files, platform, distribution)
    actual = {member for member in files if is_companion(member)}
    if actual != companions.keys():
        raise BackendWheelRefused(
            f"Backend wheel set mismatch: missing={sorted(companions.keys() - actual)} "
            f"extra={sorted(actual - companions.keys())}"
        )
    for member, item in companions.items():
        item.verify(files[member])
    return companions


def archive_files(archive: ZipFile) -> dict[str, bytes]:
    """Read only local wheel and lock members with a per-member size cap."""
    files = {}
    for item in archive.infolist():
        if not is_companion(item.filename) and item.filename not in LOCKS.values():
            continue
        if item.filename in files or item.file_size > MAX_COMPANION_BYTES:
            raise BackendWheelRefused(f"Invalid archive member {item.filename}")
        files[item.filename] = archive.read(item)
    return files
