"""Passive identity of an installed Lean toolchain. Nothing here runs Lean, Lake or elan."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS

__all__ = (
    "LeanBuild",
    "LeanToolchainError",
    "LeanToolchainRefusal",
    "elan_toolchain",
    "installed_lean",
    "library_build",
    "project_toolchain",
    "read_build",
    "read_pin",
    "release_of",
)

_PIN_BYTES_MAX = LIMITS.notebook_lean_toolchain_pin_bytes_max
_SETTINGS_BYTES_MAX = LIMITS.notebook_lean_toolchain_settings_bytes_max
_HEADER_BYTES = 80
_HEADER_FORMAT = 2
_RELEASE = re.compile(r"(?:leanprover/lean4:)?v?(\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?)")
_PIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:+-]{0,127}")
_STABLE = frozenset({"stable", "leanprover/lean4:stable"})
_STABLE_DIRECTORY = re.compile(r"leanprover--lean4---v(\d+)\.(\d+)\.(\d+)")


class LeanToolchainRefusal(StrEnum):
    PIN_UNREADABLE = "lean_toolchain_pin_unreadable"
    PIN_INVALID = "lean_toolchain_pin_invalid"
    LIBRARY_MISSING = "lean_library_missing"
    OLEAN_UNREADABLE = "lean_olean_unreadable"
    OLEAN_FORMAT = "lean_olean_format_unsupported"
    ELAN_SETTINGS = "lean_elan_settings_invalid"
    ELAN_DEFAULT_MISSING = "lean_elan_default_not_installed"


class LeanToolchainError(ValueError):
    def __init__(self, code: LeanToolchainRefusal, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class LeanBuild:
    """The build recorded in a compiled module header. Lean loads only its own build."""

    version: str
    commit: str


def read_build(olean: Path) -> LeanBuild:
    try:
        with olean.open("rb") as stream:
            header = stream.read(_HEADER_BYTES)
    except OSError as exc:
        raise LeanToolchainError(
            LeanToolchainRefusal.OLEAN_UNREADABLE, f"cannot read {olean.name}"
        ) from exc
    if len(header) < _HEADER_BYTES or header[:5] != b"olean" or header[5] != _HEADER_FORMAT:
        raise LeanToolchainError(
            LeanToolchainRefusal.OLEAN_FORMAT, f"{olean.name} has no supported build header"
        )
    try:
        version = header[7:40].rstrip(b"\0").decode("ascii")
        commit = header[40:80].rstrip(b"\0").decode("ascii")
    except UnicodeDecodeError as exc:
        raise LeanToolchainError(
            LeanToolchainRefusal.OLEAN_FORMAT, f"{olean.name} has a damaged build header"
        ) from exc
    return LeanBuild(version, commit)


def library_build(executable: Path) -> LeanBuild:
    """Build of the core library that ``executable`` loads."""
    library = executable.parent.parent / "lib" / "lean"
    if not library.is_dir():
        raise LeanToolchainError(LeanToolchainRefusal.LIBRARY_MISSING, "Lean library missing")
    return read_build(library / "Init.olean")


def read_pin(project: Path) -> str:
    """Contents of ``lean-toolchain``, such as ``leanprover/lean4:v4.36.0``."""
    try:
        with (project / "lean-toolchain").open("rb") as stream:
            data = stream.read(_PIN_BYTES_MAX + 1)
    except OSError as exc:
        raise LeanToolchainError(
            LeanToolchainRefusal.PIN_UNREADABLE, "lean-toolchain unavailable"
        ) from exc
    pin = data.decode("ascii", errors="replace").strip()
    if len(data) > _PIN_BYTES_MAX or not _PIN.fullmatch(pin):
        raise LeanToolchainError(LeanToolchainRefusal.PIN_INVALID, "lean-toolchain is malformed")
    return pin


def release_of(pin: str) -> str | None:
    """Release number named by a pin; None for a channel, nightly or linked toolchain."""
    match = _RELEASE.fullmatch(pin)
    return match.group(1) if match else None


def _is_elan_proxy(executable: Path, elan_home: Path) -> bool:
    """elan installs ``lean`` as a launcher that has no library of its own."""
    return executable.parent == elan_home / "bin" or executable.resolve().name in {
        "elan",
        "elan-init",
    }


def _default_pin(elan_home: Path) -> str | None:
    settings = elan_home / "settings.toml"
    if not settings.is_file():
        return None
    try:
        with settings.open("rb") as stream:
            data = tomllib.loads(stream.read(_SETTINGS_BYTES_MAX).decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise LeanToolchainError(
            LeanToolchainRefusal.ELAN_SETTINGS, "elan settings unreadable"
        ) from exc
    default = data.get("default_toolchain")
    if default is None:
        return None
    if not isinstance(default, str) or not _PIN.fullmatch(default):
        raise LeanToolchainError(
            LeanToolchainRefusal.ELAN_SETTINGS, "elan default toolchain is malformed"
        )
    return default


def _installed_stable(toolchains: Path) -> Path | None:
    releases = [
        (tuple(int(part) for part in match.groups()), entry)
        for entry in (toolchains.iterdir() if toolchains.is_dir() else ())
        if (match := _STABLE_DIRECTORY.fullmatch(entry.name))
    ]
    return max(releases)[1] if releases else None


def elan_toolchain(elan_home: Path, pin: str | None) -> Path | None:
    """The installed ``bin/lean`` that elan runs for ``pin``, or for its default when None."""
    selected = _default_pin(elan_home) if pin is None else pin
    if selected is None:
        return None
    toolchains = elan_home / "toolchains"
    if selected in _STABLE:
        directory = _installed_stable(toolchains)
    else:
        release = release_of(selected)
        name = f"leanprover/lean4:v{release}" if release else selected
        directory = toolchains / name.replace("/", "--").replace(":", "---")
    if directory is None or not (directory / "lib" / "lean").is_dir():
        return None
    binary = directory / "bin" / "lean"
    return binary if binary.is_file() else None


def installed_lean(candidate: Path, elan_home: Path) -> Path:
    """The Lean that ``candidate`` runs, looking through elan's launcher."""
    if not _is_elan_proxy(candidate, elan_home):
        return candidate
    installed = elan_toolchain(elan_home, None)
    if installed is None:
        raise LeanToolchainError(
            LeanToolchainRefusal.ELAN_DEFAULT_MISSING, "elan default toolchain is not installed"
        )
    return installed


def project_toolchain(elan_home: Path, project: Path) -> Path | None:
    """The installed elan toolchain that a Lean project pins, if any."""
    try:
        pin = read_pin(project)
    except LeanToolchainError:
        return None  # The project's own status reports its unreadable pin.
    return elan_toolchain(elan_home, pin)
