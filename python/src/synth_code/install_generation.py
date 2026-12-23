"""One managed installation on disk: what is there, how a new one takes over, what a stopped one leaves.

`current` points at the generation in use and the launchers point through it, so replacing that one
link is the only step that changes what runs. A generation holds UNFINISHED until it is in use.
Ships beside installer.py on the release site, so it imports the standard library only.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, MappingProxyType
from typing import IO
from uuid import uuid4

if __package__:
    from .install_errors import InstallRefused
else:
    from install_errors import InstallRefused

__all__ = [
    "ENTRYPOINTS", "PACKAGE", "PROBE_TIMEOUT_SECONDS", "VERSION", "Installed", "activate", "installed_release", "lock",
    "outcome", "prepare", "stop_signals_raise", "sweep", "take_over", "verify_launcher", "withdraw",
]

PACKAGE = "synth-code"
ENTRYPOINTS = ("synth-code", "synth-code-daemon")
UNFINISHED = "unfinished"
VERSION = re.compile(r"\d+\.\d+\.\d+(?:\.dev[1-9]\d{0,3})?", re.ASCII)
# Mirrored in limits.toml (source = "installer").
PROBE_TIMEOUT_SECONDS = 20
_TEMPORARY_LINK = re.compile(r"\.(?:current|synth-code|synth-code-daemon)\.[0-9a-f]{32}")
_DENIED = (errno.EPERM, errno.EACCES, errno.EROFS)


@dataclass(frozen=True, slots=True)
class Installed:
    launcher: Path
    version: str | None  # None: the launcher is there and does not start.


def _probe(launcher: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [launcher, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as cause:
        raise InstallRefused("install_probe_timeout", "verify", (
            f"{launcher} did not answer within {PROBE_TIMEOUT_SECONDS} seconds. Try again when this computer is less busy."
        )) from cause


def installed_release(root: Path, bin_dir: Path) -> Installed | None:
    """The version this user runs now, or None where there is none."""
    managed = (root / "current").is_symlink()
    launcher = root / "current" / "bin" / PACKAGE if managed else bin_dir / PACKAGE
    if not launcher.exists():
        return Installed(launcher, None) if managed else None
    try:
        probe = _probe(launcher)
    except OSError:  # Its interpreter is gone.
        return Installed(launcher, None)
    if probe.returncode:
        return Installed(launcher, None)
    match = re.fullmatch(r"Synth Code (\S+) · (?:stable|nightly|beta)\n?", probe.stdout)
    if match is None or not VERSION.fullmatch(match[1]):
        raise InstallRefused("installed_build_not_a_release", "verify", (
            f"{launcher} is a development build. Remove it before you install a release."
        ))
    return Installed(launcher, match[1])


def outcome(root: Path, bin_dir: Path) -> str:
    """What the user has after a refusal, checked rather than assumed."""
    try:
        installed = installed_release(root, bin_dir)
    except InstallRefused:
        return "Nothing was changed."
    if installed is None:
        return "Nothing was installed."
    if installed.version is None:
        return "Nothing was changed. The installed Synth Code does not start."
    return f"Nothing was changed. Synth Code {installed.version} still works."


def verify_launcher(launcher: Path) -> None:
    if _probe(launcher).returncode:
        raise InstallRefused("launcher_unavailable", "verify", (
            f"{launcher.resolve()} does not start on this computer. "
            "Report it: https://github.com/synth-laboratories/synth-code/issues"
        ))


@contextmanager
def stop_signals_raise() -> Iterator[None]:
    """Closing the terminal or stopping the process undoes a half-made install, as Ctrl-C does."""
    def stop(_number: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    kept = {number: signal.signal(number, stop) for number in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for number, handler in kept.items():
            signal.signal(number, handler)


def _lock_refusal(path: Path, cause: OSError) -> InstallRefused:
    return InstallRefused("install_lock_unavailable", "lock", f"Cannot use the install lock {path}: {cause.strerror or cause}.")


@contextmanager
def lock(root: Path, *, exclusive: bool) -> Iterator[IO[str]]:
    path = root / "install.lock"
    try:
        if exclusive or not path.exists():
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = path.open("a")
        else:
            descriptor = path.open("r")
    except OSError as cause:
        if cause.errno in _DENIED:
            raise _lock_refusal(path, cause) from cause
        raise
    with descriptor:
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as cause:
            raise InstallRefused("install_in_use", "lock", (
                "Another Synth Code command, install or update is running. Let it finish or close it, then try again."
            )) from cause
        except OSError as cause:
            if cause.errno in _DENIED:
                raise _lock_refusal(path, cause) from cause
            raise
        yield descriptor


def activate(link: Path, destination: Path) -> None:
    temporary = link.with_name(f".{link.name}.{uuid4().hex}")
    temporary.symlink_to(destination)
    try:
        os.replace(temporary, link)
    finally:
        temporary.unlink(missing_ok=True)


def _launchers(root: Path, bin_dir: Path) -> Mapping[Path, Path]:
    return MappingProxyType({bin_dir / name: root / "current" / "bin" / name for name in ENTRYPOINTS})


def _is_link_to(link: Path, destination: Path) -> bool:
    return link.is_symlink() and link.readlink() == destination


def prepare(root: Path, version: str) -> Path:
    versions = root / "versions"
    versions.mkdir(exist_ok=True)
    generation = Path(tempfile.mkdtemp(prefix=f"{version}-", dir=versions))
    (generation / UNFINISHED).touch()
    return generation


def sweep(root: Path, bin_dir: Path) -> None:
    """Remove what a killed install left. The caller holds the lock, so none is running."""
    current = root / "current"
    used = {current.resolve(), (current / "previous").resolve()} if current.is_symlink() else set()
    for marker in (root / "versions").glob(f"*/{UNFINISHED}"):
        if marker.parent.resolve() in used:
            marker.unlink()
        else:
            shutil.rmtree(marker.parent)
    for folder in (root, bin_dir):
        for link in folder.glob(".*") if folder.is_dir() else ():
            if link.is_symlink() and _TEMPORARY_LINK.fullmatch(link.name):
                link.unlink()
    _remove_loose_launchers(root, bin_dir)


def _remove_loose_launchers(root: Path, bin_dir: Path) -> None:
    if not (root / "current").is_symlink():
        for link, destination in _launchers(root, bin_dir).items():
            if _is_link_to(link, destination):
                link.unlink()


def _adopt(root: Path, bin_dir: Path) -> Path:
    """Describe a plain uv installation as a generation without changing it."""
    adopted = prepare(root, "legacy")
    (adopted / "bin").mkdir()
    for name in ENTRYPOINTS:
        launcher = bin_dir / name
        if not launcher.is_symlink() or not launcher.exists():
            raise _conflict(launcher)
        (adopted / "bin" / name).symlink_to(launcher.resolve(strict=True))
    return adopted


def _conflict(launcher: Path) -> InstallRefused:
    return InstallRefused("install_conflict", "activate", (
        f"{launcher} was not made by the Synth Code installer or uv. Move or remove it, then try again."
    ))


def take_over(root: Path, bin_dir: Path, generation: Path, installed: Installed | None) -> None:
    """Make `generation` the one in use. Until the last line the installed version still runs."""
    current = root / "current"
    bin_dir.mkdir(parents=True, exist_ok=True)
    adopted = None
    if current.is_symlink():
        previous = current.resolve()
    else:
        previous = adopted = _adopt(root, bin_dir) if installed is not None else None
    for link, destination in _launchers(root, bin_dir).items():
        if os.path.lexists(link) and not _is_link_to(link, destination) and (
            previous is None or link.resolve() != (previous / "bin" / link.name).resolve()
        ):
            raise _conflict(link)
    if previous is not None and previous != generation and installed is not None and installed.version is not None:
        (generation / "previous").symlink_to(previous)
    if adopted is not None:
        activate(current, adopted)
    for link, destination in _launchers(root, bin_dir).items():
        if not _is_link_to(link, destination):
            activate(link, destination)
    activate(current, generation)
    for finished in (generation, adopted):
        if finished is not None:
            (finished / UNFINISHED).unlink(missing_ok=True)


def withdraw(root: Path, bin_dir: Path, generation: Path) -> None:
    """Undo an install that stopped, unless it already took over."""
    if (root / "current").resolve() != generation:
        shutil.rmtree(generation)
    sweep(root, bin_dir)
