"""Synth Code release bootstrap, managed install and the shared startup screen.

The files in STANDALONE_FILES are also release assets of their own. Keep their
bootstrap path independent of the installed package and its dependencies.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import tomllib
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

# The files install.sh fetches, all from this package's folder.
STANDALONE_FILES = (
    "installer.py", "install_errors.py", "install_generation.py", "release_check.py", "release_verifier.py", "release_check.lock",
)
if __package__:
    from .install_errors import InstallRefused, connection_refusal, print_refusal, write_refusal
    from .install_generation import (
        ENTRYPOINTS, PACKAGE, PROBE_TIMEOUT_SECONDS, VERSION, activate, installed_release, lock, outcome, prepare,
        stop_signals_raise, sweep, take_over, verify_launcher, withdraw,
    )
    from .release_check import (
        NIGHTLY_PUBLISHER, PYPI, STABLE_PUBLISHER, PackageIndex, WheelIdentity, check_publisher, locked_environment,
    )
else:  # Run as a file. Its folder goes last, so nothing beside it can stand in for the library.
    _folder = Path(__file__).resolve().parent
    if not all((_folder / name).is_file() for name in STANDALONE_FILES):  # An install.sh saved before v0.0.7 fetches one.
        raise SystemExit(
            "This copy of install.sh is too old. Nothing was changed. Get the current one:\n"
            "curl -fsSL https://www.usesynth.ai/synth-code/install.sh | sh"
        )
    sys.path.append(str(_folder))
    from install_errors import InstallRefused, connection_refusal, print_refusal, write_refusal
    from install_generation import (
        ENTRYPOINTS, PACKAGE, PROBE_TIMEOUT_SECONDS, VERSION, activate, installed_release, lock, outcome, prepare,
        stop_signals_raise, sweep, take_over, verify_launcher, withdraw,
    )
    from release_check import (
        NIGHTLY_PUBLISHER, PYPI, STABLE_PUBLISHER, PackageIndex, WheelIdentity, check_publisher, locked_environment,
    )

# The release this installer ships with. The site cannot offer a new install anything older.
INSTALLER_RELEASE = "0.0.8"
RELEASES_URL = "https://www.usesynth.ai/synth-code"
RELEASE_HOSTS = frozenset({"www.usesynth.ai", "usesynth.ai"})
WHEEL_HOST = "files.pythonhosted.org"
# The release host's CDN refuses urllib's default "Python-urllib" agent with 403.
USER_AGENT = "synth-code-installer"
WHEEL_NATIVE = "synth_code/native/"
WHEEL_LOCK = "synth_code/requirements.lock"
REPOSITORY_URL = "https://github.com/synth-laboratories/synth-code"
REPORT = f"Report it: {REPOSITORY_URL}/issues"
RUNTIME = "synth-code-runtime"
DAY_SECONDS = 86_400
# The v2 journal header shared by the current runtime and the supported rollback baseline.
# Keep this in sync with src/history_startup.rs; the bootstrap also runs standalone.
JOURNAL_VERSION = 2
JOURNAL_APPLICATION_ID = 0x53594332
# Caps and timeouts. This file ships standalone and cannot import synth_code.limits;
# each constant mirrors a `source = "installer"` entry in limits.toml (installer_<name>),
# and tests/test_limits.py fails when they differ.
INDEX_BYTES_MAX = 256 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 10
JOURNAL_TIMEOUT_SECONDS = 2
DAEMON_SOCKET_TIMEOUT_SECONDS = 2
WHEEL_LOCK_BYTES_MAX = 512 * 1024
UV_CAUSE_CHARS_MAX = 400
PROGRESS_BAR_CELLS_MAX = 32
STABLE_VERSION = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
NIGHTLY_VERSION = re.compile(r"\d+\.\d+\.\d+\.dev[1-9]\d{0,3}", re.ASCII)
SHA256 = re.compile(r"[a-f0-9]{64}")
GLYPH_WHEEL = re.compile(
    r"synth_glyph-\d+\.\d+\.\d+-py3-none-(macosx_11_0_arm64|linux_x86_64|manylinux_2_28_x86_64)\.whl",
    re.ASCII,
)
GLYPH_PLATFORMS = {
    "macosx_11_0_arm64": "darwin/arm64",
    "linux_x86_64": "linux/x86_64",
    "manylinux_2_28_x86_64": "linux/x86_64",
}
PIXELS = (
    "███ █ █ █ █ ███ █ █   ███ ███ ██  ███",
    "█   █ █ ███  █  █ █   █   █ █ █ █ █",
    "███ ███ ███  █  ███   █   █ █ █ █ ██",
    "  █  █  ███  █  █ █   █   █ █ █ █ █",
    "███  █  █ █  █  █ █   ███ ███ ██  ███",
)


class ReleaseChannel(StrEnum):
    STABLE = "stable"
    NIGHTLY = "nightly"


@dataclass(frozen=True)
class Screen:
    tty: bool
    width: int

    @classmethod
    def stdout(cls) -> Screen:
        return cls(sys.stdout.isatty(), shutil.get_terminal_size().columns)

    def heading(self, version: str, subtitle: str) -> None:
        if self.tty and self.width >= len(PIXELS[0]):
            for line in PIXELS:
                print(line)
        else:
            print("Synth Code")
        self.line(f"v{version} {subtitle}")
        self.line("Apache-2.0 · Inkling terms: https://usesynth.ai/terms")

    def line(self, message: str) -> None:
        for paragraph in message.splitlines():
            # An address broken across two rows cannot be opened or copied.
            for row in textwrap.wrap(paragraph, width=max(1, self.width), break_long_words=False, break_on_hyphens=False):
                print(row, flush=True)

    def progress(self, step: str, *, done: bool = False) -> None:
        marker = "✓ " if done and self.tty else ("OK " if done else "")
        self.line(f"{marker}{step}")

    def download_progress(self, percentage: int) -> None:
        width = min(PROGRESS_BAR_CELLS_MAX, max(1, self.width - 9))
        filled = width * percentage // 100
        bar = "━" * filled + "─" * (width - filled)
        print(f"\r{bar}  {percentage:3d}%", end="\n" if percentage == 100 else "", flush=True)


def _directory(variable: str, default: Path) -> Path:
    return Path(os.environ.get(variable, default)).expanduser().absolute()


def _root() -> Path:
    return _directory("XDG_DATA_HOME", Path.home() / ".local/share") / PACKAGE / "install"


def _config() -> dict:
    path = _directory("XDG_CONFIG_HOME", Path.home() / ".config") / PACKAGE / "config.toml"
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except FileNotFoundError:
        return {}


def _release_url(name: str) -> str:
    return f"{os.environ.get('SYNTH_CODE_RELEASES', RELEASES_URL).rstrip('/')}/{name}"


class _ReleaseRedirects(HTTPRedirectHandler):
    """Follow a redirect only over HTTPS, to the release site or, for a wheel, to PyPI's file host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hosts = {*RELEASE_HOSTS, urlparse(_release_url("")).hostname}
        if urlparse(req.full_url).path.endswith(".whl"):
            hosts.add(WHEEL_HOST)
        target = urlparse(newurl)
        if target.scheme != "https" or target.hostname not in hosts:
            raise InstallRefused("release_redirect_refused", "download", (
                f"{urlparse(req.full_url).hostname} redirected the download to {target.hostname}, which this installer does not use. "
                "A sign-in page on this network can do that. Open a web page to sign in, then try again."
            ))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(url: str):
    if urlparse(url).scheme not in ("https", "file"):
        raise InstallRefused("release_url_invalid", "download", "SYNTH_CODE_RELEASES must be an https:// or file:// address.")
    opener = build_opener(_ReleaseRedirects)
    return opener.open(Request(url, headers={"User-Agent": USER_AGENT}), timeout=DOWNLOAD_TIMEOUT_SECONDS)


def _unreached(stage: str, name: str, cause: OSError) -> InstallRefused:
    source = urlparse(_release_url(name))
    if source.scheme == "file":
        return InstallRefused("release_file_missing", stage, f"{name} is not in the release folder {Path(source.path).parent}.")
    return connection_refusal(stage, source.netloc, cause)


def _index() -> dict:
    try:
        with _fetch(_release_url("releases.json")) as response:
            content = response.read(INDEX_BYTES_MAX + 1)
        if len(content) > INDEX_BYTES_MAX:
            raise ValueError
        result = json.loads(content)
        if not isinstance(result, dict) or not isinstance(result.get("versions"), dict):
            raise ValueError  # noqa: TRY004 - a malformed payload is a ValueError the except below maps to its typed refusal
        if not isinstance(result.get("latest"), str) or not STABLE_VERSION.fullmatch(result["latest"]):
            raise ValueError
        nightly = result.get("latest_nightly")
        if nightly is not None and (
            not isinstance(nightly, str) or not NIGHTLY_VERSION.fullmatch(nightly)
        ):
            raise ValueError
        return result
    except OSError as cause:
        raise _unreached("index", "releases.json", cause) from cause
    except (ValueError, UnicodeError) as cause:
        raise InstallRefused("release_index_invalid", "index", (
            f"{_release_url('releases.json')} did not return the release list. A sign-in page or proxy on this network "
            "can change it. Try again from another network."
        )) from cause


def _platform() -> tuple[str, str]:
    system = platform.system()
    machine = platform.machine()
    if (system, machine) == ("Darwin", "arm64"):
        return "darwin/arm64", "macosx_15_0_arm64"
    if (system, machine) == ("Linux", "x86_64"):
        return "linux/x86_64", "manylinux_2_39_x86_64"
    raise InstallRefused("unsupported_platform", "platform", (
        f"Synth Code runs on Apple silicon Macs and x86-64 Linux. This computer is {system}/{machine}."
    ))


# The systems the wheels are built for: macosx_15_0 (Darwin 24) and manylinux_2_39.
DARWIN_MIN = 24
GLIBC_MIN = (2, 39)


def _check_system(system: str, kernel: str, libc: str | None) -> None:
    """Refuse a system that is too old before anything is downloaded."""
    if system == "Darwin":
        if int(kernel.split(".")[0]) < DARWIN_MIN:
            raise InstallRefused("macos_too_old", "platform", "Synth Code needs macOS 15 or later.")
        return
    found = re.fullmatch(r"glibc (\d+)\.(\d+).*", libc or "")
    if found is None:
        raise InstallRefused("glibc_missing", "platform", "Synth Code needs a Linux with glibc, such as Ubuntu 24.04. This one uses another C library.")
    if (int(found[1]), int(found[2])) < GLIBC_MIN:
        raise InstallRefused("glibc_too_old", "platform", f"Synth Code needs glibc 2.39 or later, as in Ubuntu 24.04. This computer has {libc}.")


def _libc() -> str | None:
    if "CS_GNU_LIBC_VERSION" not in os.confstr_names:
        return None
    try:
        return os.confstr("CS_GNU_LIBC_VERSION")
    except (OSError, ValueError):  # musl knows the name and has no value for it.
        return None


@dataclass(frozen=True)
class GlyphRelease:
    filename: str
    sha256: str

    @classmethod
    def select(cls, record: object, platform_name: str) -> GlyphRelease:
        if isinstance(record, dict):
            filename, digest = record.get("wheel"), record.get("sha256")
            tag = GLYPH_WHEEL.fullmatch(filename) if isinstance(filename, str) else None
            if tag and GLYPH_PLATFORMS[tag[1]] == platform_name and (
                isinstance(digest, str) and SHA256.fullmatch(digest)
            ):
                return cls(filename, digest)
        raise InstallRefused("release_index_invalid", "resolve", f"Invalid Glyph wheel for {platform_name}")


@dataclass(frozen=True)
class Release:
    version: str
    platform: str
    filename: str
    wheel_sha256: str
    runtime_sha256: str

    @classmethod
    def select(
        cls, index: dict, version: str | None, *, channel: ReleaseChannel = ReleaseChannel.STABLE,
    ) -> Release:
        target, tag = _platform()
        if version is None:
            version = index.get("latest_nightly") if channel is ReleaseChannel.NIGHTLY else index["latest"]
            if version is None:
                raise InstallRefused("release_unavailable", "resolve", "There is no nightly release now.")
        if not VERSION.fullmatch(version):
            raise InstallRefused("release_version_invalid", "resolve", "Specify a release version such as 0.0.7.")
        try:
            entry = index["versions"][version]
            artifact = entry["platforms"][target]
            if not isinstance(artifact, dict):
                raise TypeError
        except (KeyError, TypeError) as cause:
            raise InstallRefused("release_unavailable", "resolve", f"There is no v{version} for {target}. Releases: {REPOSITORY_URL}/releases") from cause
        filename = f"synth_code-{version}-py3-none-{tag}.whl"
        wheel_hash, runtime_hash = artifact.get("wheel_sha256"), artifact.get("runtime_sha256")
        if (
            artifact.get("wheel") != filename
            or not all(isinstance(digest, str) and SHA256.fullmatch(digest) for digest in (wheel_hash, runtime_hash))
        ):
            raise InstallRefused("release_index_invalid", "resolve", f"The release list has a faulty entry for v{version}. Try again later.")
        return cls(version, target, filename, wheel_hash, runtime_hash)


def _digest(stream) -> str:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _download(release: Release, directory: Path, screen: Screen | None = None) -> Path:
    wheel = directory / release.filename
    try:
        with _fetch(_release_url(release.filename)) as response, wheel.open("xb") as destination:
            length = response.headers.get("Content-Length", "")
            if screen is None or not screen.tty or not length.isascii() or not length.isdigit():
                shutil.copyfileobj(response, destination, length=128 * 1024)
            else:
                total = int(length)
                previous = 0
                for chunk in iter(lambda: response.read(128 * 1024), b""):
                    destination.write(chunk)
                    percentage = min(99, 100 * destination.tell() // max(1, total))
                    if percentage > previous:
                        screen.download_progress(percentage)
                        previous = percentage
                screen.download_progress(100)
            received = destination.tell()
        if length.isascii() and length.isdigit() and received != int(length):
            raise InstallRefused("download_incomplete", "download", (
                f"The download stopped after {received} of {length} bytes. Check the network connection and try again."
            ))
        with wheel.open("rb") as stream:
            if _digest(stream) != release.wheel_sha256:
                raise InstallRefused("wheel_checksum_mismatch", "verify", (
                    f"The downloaded file is not v{release.version} as listed. A proxy on this network can change a download. "
                    "Try again from another network."
                ))
    except OSError as cause:
        if cause.errno in (errno.ENOSPC, errno.EDQUOT):
            raise write_refusal("download", cause) from cause
        raise _unreached("download", release.filename, cause) from cause
    return wheel


def _read_wheel(wheel: Path, release: Release) -> bytes:
    """The dependency lock of a wheel whose publisher is known and whose runtime is the listed one."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            manifest = json.loads(archive.read(WHEEL_NATIVE + "manifest.json"))
            with archive.open(WHEEL_NATIVE + RUNTIME) as runtime:
                digest = _digest(runtime)
            if WHEEL_LOCK not in archive.namelist():
                raise InstallRefused("release_lock_missing", "verify", (
                    f"v{release.version} does not list its dependencies' checksums, so this installer cannot check them. "
                    "Choose v0.0.7 or later."
                ))
            with archive.open(WHEEL_LOCK) as member:
                lock = member.read(WHEEL_LOCK_BYTES_MAX + 1)
            if len(lock) > WHEEL_LOCK_BYTES_MAX:
                raise InstallRefused("release_lock_invalid", "verify", f"The dependency list of v{release.version} is too large. {REPORT}")
        if (manifest.get("version"), manifest.get("sha256"), digest) != (
            release.version, release.runtime_sha256, release.runtime_sha256,
        ):
            raise InstallRefused("runtime_checksum_mismatch", "verify", f"The runtime inside v{release.version} is not the listed one. {REPORT}")
    except (zipfile.BadZipFile, ValueError, KeyError, AttributeError) as cause:
        raise InstallRefused("wheel_manifest_invalid", "verify", f"v{release.version} could not be read. {REPORT}") from cause
    return lock


# Settings of the user's own uv that would change what is installed.
UV_SETTINGS_IGNORED = (
    "UV_INDEX", "UV_EXTRA_INDEX", "UV_DEFAULT_INDEX", "UV_FIND_LINKS", "UV_KEYRING_PROVIDER", "UV_NO_INDEX",
    "UV_CONSTRAINT", "UV_OVERRIDE", "UV_EXCLUDE", "UV_INSECURE_HOST", "UV_NO_BINARY",
)
_CHANGED_DEPENDENCY = (
    "A dependency is not the file this release was built with. A proxy on this network can change a download. "
    "Try again from another network."
)
# What uv prints for each cause, checked against uv 0.13.4 by tests/test_installer_trust.py.
UV_CAUSES = (
    ("No space left on device", "disk_full", "The disk is full. Free 1 GB and try again."),
    ("Hash mismatch for", "dependency_checksum_mismatch", _CHANGED_DEPENDENCY),
    # uv unpacks while it hashes, so a changed archive can stop it first. A dropped connection never says this.
    ("Failed to extract archive", "dependency_checksum_mismatch", _CHANGED_DEPENDENCY),
    ("invalid peer certificate", "dependency_connection_untrusted", (
        "The connection for a dependency is not trusted. Check this computer's date and time, or use another network."
    )),
    ("Failed to fetch:", "dependency_download_failed", "A dependency could not be downloaded. Check the network connection and try again."),
    ("Failed to download", "dependency_download_failed", "A dependency could not be downloaded. Check the network connection and try again."),
)


def _run_uv(uv: str, arguments: Sequence[str], *, holds: tuple[int, ...] = ()) -> str:
    """Run uv. It shares the descriptors in `holds`: an install lock then lasts until uv ends, even without its parent."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(UV_SETTINGS_IGNORED)
    }
    environment.update(NETRC=os.devnull, UV_KEYRING_PROVIDER="disabled")
    try:
        result = subprocess.run(
            [uv, "--no-config", *arguments], env=environment, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, check=False, pass_fds=holds,
        )
    except OSError as cause:
        raise InstallRefused("uv_unavailable", "uv", f"{uv} does not start: {cause.strerror}. Install uv again and retry.") from cause
    if result.returncode:
        # uv reports an error when the current shell lacks the path but its
        # startup file already contains the correct edit.
        if list(arguments) == ["tool", "update-shell"] and "configuration files are already up-to-date" in result.stderr:
            return ""
        said = " ".join(result.stderr.split())[-UV_CAUSE_CHARS_MAX:]
        for words, code, reason in UV_CAUSES:
            if words in result.stderr:
                raise InstallRefused(code, "uv", reason)
        raise InstallRefused("uv_command_failed", "uv", f"uv {' '.join(arguments[:2])} stopped with code {result.returncode}: {said}")
    return result.stdout.strip()


RunUv = Callable[[Sequence[str]], str]


def _uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise InstallRefused("uv_unavailable", "uv", "uv is not on PATH. Install it from https://docs.astral.sh/uv/ and try again.")
    return uv


def command_guard():
    root = _root()
    return lock(root, exclusive=False) if (root / "current").is_symlink() else nullcontext()


def _verify_installed(generation: Path, release: Release) -> None:
    launcher = generation / "bin" / PACKAGE
    interpreter = launcher.resolve(strict=True).parent / "python"
    probe = subprocess.run(
        [interpreter, "-I", "-c",
         ("import json; from synth_code.native import installed_runtime; "
          "r = installed_runtime(); print(json.dumps([r.version, r.sha256]))")],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=PROBE_TIMEOUT_SECONDS,
    )
    try:
        identity = json.loads(probe.stdout)
    except ValueError:
        identity = None
    if probe.returncode or identity != [release.version, release.runtime_sha256]:
        raise InstallRefused("installed_runtime_invalid", "verify", f"v{release.version} does not start on this computer. {REPORT}")
    verify_launcher(launcher)


def _stage(run_uv: RunUv, release: Release, generation: Path, screen: Screen, *, package_index: PackageIndex) -> None:
    screen.progress(f"Downloading v{release.version} ({release.platform})")
    wheel = _download(release, generation, screen)
    with tempfile.TemporaryDirectory(prefix="check-", dir=generation) as scratch:
        check_publisher(
            WheelIdentity(release.version, release.filename, release.wheel_sha256),
            NIGHTLY_PUBLISHER if NIGHTLY_VERSION.fullmatch(release.version) else STABLE_PUBLISHER,
            index=package_index, run_uv=run_uv, scratch=Path(scratch),
        )
    screen.progress("Published by the Synth Code release workflow", done=True)
    lock = generation / "requirements.lock"
    own = f"{PACKAGE} @ {wheel.as_uri()} --hash=sha256:{release.wheel_sha256}\n"
    lock.write_bytes(_read_wheel(wheel, release) + own.encode())
    environment = generation / "tools" / PACKAGE
    locked_environment(run_uv, environment, lock, package_index)
    launchers = generation / "bin"
    launchers.mkdir()
    for name in ENTRYPOINTS:
        (launchers / name).symlink_to(environment / "bin" / name)
    screen.progress("Installed dependencies with matching checksums", done=True)
    _verify_installed(generation, release)
    screen.progress("Verified installed runtime", done=True)


def _refuse_older(offered: str, installed: str | None, channel: ReleaseChannel) -> None:
    """The release site may offer something newer; going back takes a version the user names."""
    floors = [version for version in (installed, INSTALLER_RELEASE if channel is ReleaseChannel.STABLE else None) if version]
    if not floors:
        return
    newest = max(floors, key=_version_key)
    if _version_key(offered) < _version_key(newest):
        held = "installed" if newest == installed else "installer's own"
        raise InstallRefused("release_downgrade_refused", "resolve", (
            f"The release site offers v{offered}, older than the {held} v{newest}. "
            f"To choose the older release, name it: --version {offered}."
        ))


@dataclass
class _Attempt:
    in_place: str | None = None


@contextmanager
def _refusing(root: Path, bin_dir: Path) -> Iterator[_Attempt]:
    """Whatever stops an install becomes one refusal that ends with what the user still has."""
    attempt = _Attempt()
    try:
        with stop_signals_raise():
            yield attempt
    except (InstallRefused, OSError, KeyboardInterrupt) as cause:
        match cause:
            case InstallRefused():
                refusal = cause
            case OSError():
                refusal = write_refusal("filesystem", cause)
            case _:
                refusal = InstallRefused("install_interrupted", "interrupt", "Stopped. Run the same command to try again.")
        kept = f"Synth Code {attempt.in_place} is installed." if attempt.in_place else outcome(root, bin_dir)
        raise InstallRefused(refusal.code, refusal.stage, f"{refusal} {kept}") from cause


def install_release(
    version: str | None, *, state: Path | None = None, workspace: Path | None = None,
    expected_previous: Path | None = None, channel: ReleaseChannel = ReleaseChannel.STABLE,
    package_index: PackageIndex = PYPI,
) -> None:
    _platform()
    _check_system(platform.system(), platform.release(), _libc())
    screen = Screen.stdout()
    uv = _uv()
    root, bin_dir = _root(), Path(_run_uv(uv, ["tool", "dir", "--bin"]))
    with _refusing(root, bin_dir) as attempt:
        if state is not None:
            _check_workspaces(state)
        release = Release.select(_index(), version, channel=channel)
        with lock(root, exclusive=True) as held:
            current = root / "current"
            if expected_previous is not None and current.resolve() != expected_previous:
                raise InstallRefused("update_release_changed", "activate", "Another update finished first. Open Synth Code again.")
            sweep(root, bin_dir)
            installed = installed_release(root, bin_dir)
            running = installed.version if installed is not None else None
            if running == release.version:
                if current.is_symlink():
                    take_over(root, bin_dir, current.resolve(), installed)
                screen.line(f"Synth Code {running} is current")
                return
            if version is None:
                _refuse_older(release.version, running, channel)
            screen.heading(release.version, f"· updating from v{running}" if running else "· install")
            screen.line(f"Release notes: {REPOSITORY_URL}/releases/tag/synth-code-v{release.version}")
            if installed is not None and running is None:
                screen.line("The installed Synth Code does not start. This install replaces it.")
            generation = prepare(root, release.version)
            try:
                _stage(partial(_run_uv, uv, holds=(held.fileno(),)), release, generation, screen, package_index=package_index)
                with _quiet_workspaces(state, workspace):
                    take_over(root, bin_dir, generation, installed)
                    attempt.in_place = release.version
            except BaseException:
                withdraw(root, bin_dir, generation)
                raise
    screen.progress(f"Installed v{release.version}", done=True)


def rollback_release(state: Path, workspace: Path) -> None:
    root = _root()
    current = root / "current"
    with _refusing(root, current / "bin"), lock(root, exclusive=True):
        previous = current / "previous"
        if not previous.is_symlink() or not previous.exists():
            raise InstallRefused("rollback_unavailable", "rollback", (
                "There is no earlier version to go back to. To choose one, name it: synth-code update --version X.Y.Z."
            ))
        target = previous.resolve(strict=True)
        verify_launcher(target / "bin" / PACKAGE)
        with _quiet_workspaces(state, workspace, rollback=True):
            activate(current, target)
    Screen.stdout().progress("Restored previous release", done=True)


def _state_paths(explicit: Path | None) -> list[Path]:
    state_home = _directory("XDG_STATE_HOME", Path.home() / ".local/state") / PACKAGE
    states = {path.parent.resolve() for path in state_home.glob("*/journal.sqlite")}
    if explicit is not None:
        states.add(explicit.resolve())
    return sorted(path for path in states if (path / "journal.sqlite").is_file())


def _busy(database: sqlite3.Connection) -> None:
    tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    phases = (
        ("provider_approvals", ("pending",), "update_approval_pending"),
        ("effects", ("proposed",), "update_approval_pending"),
        ("jobs", ("awaiting_approval",), "update_approval_pending"),
        ("jobs", ("running", "stopping"), "update_turn_running"),
        ("effects", ("claimed", "dispatching"), "update_effect_running"),
    )
    for table, values, code in phases:
        if table not in tables:
            continue
        # Table names come from this fixed catalog. Only phase values are parameters.
        placeholders = ", ".join("?" for _ in values)
        if database.execute(
            f"SELECT 1 FROM {table} WHERE phase IN ({placeholders}) LIMIT 1", values,
        ).fetchone() is not None:
            raise InstallRefused(code, "quiesce", "Synth Code is working or waiting for your approval. Finish or stop that, then update.")


def _check_workspaces(explicit: Path | None) -> None:
    try:
        for state in _state_paths(explicit):
            database = sqlite3.connect(
                (state / "journal.sqlite").as_uri() + "?mode=ro", uri=True, timeout=JOURNAL_TIMEOUT_SECONDS,
            )
            try:
                _busy(database)
            finally:
                database.close()
    except sqlite3.Error as cause:
        raise InstallRefused("workspace_quiesce_failed", "quiesce", "Could not inspect workspace activity") from cause


def _connect_runtime(connection: socket.socket, state: Path) -> None:
    """Connect through a short name, because a socket address holds only 104 bytes on macOS."""
    with tempfile.TemporaryDirectory(prefix="synth-", dir="/tmp") as folder:
        short = Path(folder) / "s"
        short.symlink_to(state)
        connection.connect(os.fspath(short / "agent.sock"))


def _stop_daemon(state: Path, target: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(DAEMON_SOCKET_TIMEOUT_SECONDS)
        try:
            _connect_runtime(connection, state)
        except (FileNotFoundError, ConnectionRefusedError):
            return
        # Authenticate the local runtime before signaling its kernel-reported peer.
        connection.sendall(b'{"version":2,"run":"main","id":1,"command":{"op":"describe"}}\n')
        try:
            with connection.makefile("rb") as stream:
                reply = json.loads(stream.readline(INDEX_BYTES_MAX + 1))
            described = reply["result"]
            if Path(described["target"]).resolve() != target or not (
                {"describe", "snapshot", "events"} <= set(described["commands"])
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError) as cause:
            raise InstallRefused("daemon_identity_unconfirmed", "quiesce", "The socket peer did not identify as the selected workspace runtime") from cause
        if sys.platform == "darwin":
            pid = connection.getsockopt(0, 2)  # SOL_LOCAL, LOCAL_PEERPID
        else:
            pid, uid, _ = struct.unpack("3i", connection.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"),
            ))
            if uid != os.getuid():
                raise InstallRefused("daemon_owner_mismatch", "quiesce", "Daemon belongs to another user")
        if pid <= 1 or pid == os.getpid():
            raise InstallRefused("daemon_peer_invalid", "quiesce", "Could not identify the daemon")
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        # Do not signal a PID again. The bound socket closes when its owner exits.
        if connection.recv(1) != b"":
            raise InstallRefused("daemon_shutdown_unconfirmed", "quiesce", "Daemon did not close its socket")


@contextmanager
def _quiet_workspaces(explicit: Path | None, workspace: Path | None, *, rollback: bool = False):
    try:
        with ExitStack() as cleanup:
            states = _state_paths(explicit)
            selected = explicit.resolve() if explicit is not None else None
            selected_target = None
            # Reserve journal admission before checking activity. Other workspaces
            # retain their daemons and may block a global install until they exit.
            for state in states:
                database = sqlite3.connect(
                    (state / "journal.sqlite").as_uri() + "?mode=rw", uri=True, timeout=JOURNAL_TIMEOUT_SECONDS,
                )
                cleanup.callback(database.close)
                database.execute("BEGIN IMMEDIATE")
                _busy(database)
                if rollback:
                    journal_version, = database.execute("PRAGMA user_version").fetchone()
                    application_id, = database.execute("PRAGMA application_id").fetchone()
                    if journal_version != JOURNAL_VERSION or application_id != JOURNAL_APPLICATION_ID:
                        raise InstallRefused(
                            "rollback_journal_schema_unsupported", "quiesce",
                            f"Rollback requires a Synth Code v2 journal. Found SQLite user_version "
                            f"{journal_version} and application_id {application_id:#x}.",
                        )
                if state == selected:
                    binding = database.execute("SELECT target FROM binding WHERE id=1").fetchone()
                    if binding is None or Path(binding[0]).resolve() != workspace:
                        raise InstallRefused("update_workspace_mismatch", "quiesce", "The selected state belongs to another workspace")
                    selected_target = workspace
                else:
                    writer_path = state / "writer.lock"
                    if writer_path.is_file():
                        writer = cleanup.enter_context(writer_path.open("rb"))
                        try:
                            fcntl.flock(writer, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError as cause:
                            raise InstallRefused(
                                "update_other_workspace_active", "quiesce",
                                "Another workspace runtime is running. See them: synth-code runtimes; stop them: synth-code runtimes stop --all",
                            ) from cause
            if selected is not None and selected_target is not None:
                _stop_daemon(selected, selected_target)
            yield
    except (sqlite3.Error, TimeoutError) as cause:
        raise InstallRefused("workspace_quiesce_failed", "quiesce", "Could not confirm workspace is idle") from cause


def _try_consent(prompt: str, *, yes: bool) -> bool:
    if yes:
        return True
    try:
        with open("/dev/tty", encoding="utf-8") as terminal:
            print(f"{prompt} [y/N] ", end="", file=sys.stderr, flush=True)
            return terminal.readline().strip().lower() in ("y", "yes")
    except OSError:
        return False


def bootstrap(package_index: PackageIndex = PYPI) -> None:
    parser = argparse.ArgumentParser(description="Install Synth Code")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--no-modify-path", action="store_true")
    release = parser.add_mutually_exclusive_group()
    release.add_argument("--version")
    release.add_argument("--channel", type=ReleaseChannel, choices=list(ReleaseChannel))
    args = parser.parse_args()
    if args.channel is None:
        install_release(args.version, package_index=package_index)
    else:
        install_release(None, channel=args.channel, package_index=package_index)
    uv = _uv()
    bin_dir = _run_uv(uv, ["tool", "dir", "--bin"])
    if bin_dir not in os.get_exec_path():
        screen = Screen.stdout()
        if not args.no_modify_path and _try_consent("Add the uv tool directory to PATH?", yes=args.yes):
            _run_uv(uv, ["tool", "update-shell"])
            screen.line("Open a new terminal to apply PATH changes.")
        else:
            screen.line(f"Add {bin_dir} to PATH to run Synth Code.")
    Screen.stdout().line(
        "synth-code login\n"
        'synth-code --workspace "$PWD"'
    )


def _version_key(version: str) -> tuple:
    base, separator, dev = version.partition(".dev")
    return (*map(int, base.split(".")), not separator, int(dev or 0))


def _cache() -> Path:
    return _directory("XDG_CACHE_HOME", Path.home() / ".cache") / PACKAGE


def _cached_notice(cache: Path) -> dict:
    try:
        item = json.loads((cache / "release-check.json").read_text())
        if (
            isinstance(item, dict) and isinstance(item.get("checked"), (float, int))
            and (item.get("latest") is None or (
                isinstance(item.get("latest"), str) and STABLE_VERSION.fullmatch(item["latest"])
            ))
            and (item.get("latest_nightly") is None or (
                isinstance(item.get("latest_nightly"), str)
                and NIGHTLY_VERSION.fullmatch(item["latest_nightly"])
            ))
        ):
            return item
    except (OSError, ValueError):
        pass
    return {}


def _check_due(notice: dict, now: float) -> bool:
    """A check dated in the future came from a wrong clock and does not count."""
    return not 0 <= now - notice.get("checked", 0) < DAY_SECONDS


def _write_notice(cache: Path, notice: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=cache, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(notice, stream)
    try:
        os.replace(temporary, cache / "release-check.json")
    finally:
        temporary.unlink(missing_ok=True)


def _refresh_notice() -> None:
    cache = _cache()
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (cache / "release-check.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        notice = _cached_notice(cache)
        checked = time.time()
        if not _check_due(notice, checked):
            return
        notice["checked"] = checked
        _write_notice(cache, notice)  # Reserve the day even if the process is interrupted.
        try:
            index = _index()
            notice["latest"] = index["latest"]
            notice["latest_nightly"] = index.get("latest_nightly")
        except InstallRefused:
            return
        _write_notice(cache, notice)


def _available_release(version: str, *, offline: bool) -> str | None:
    if not VERSION.fullmatch(version):
        return None
    try:
        config = _config()
        if offline or config.get("offline") or not config.get("update_notice", True):
            return None
        notice = _cached_notice(_cache())
        if _check_due(notice, time.time()):
            subprocess.Popen(
                [sys.executable, "-I", __file__, "--refresh-notice"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except (OSError, ValueError):
        return None
    latest = notice.get("latest")
    nightly = notice.get("latest_nightly")
    if NIGHTLY_VERSION.fullmatch(version) and nightly and (
        not latest or _version_key(nightly) > _version_key(latest)
    ):
        latest = nightly
    if latest and _version_key(latest) > _version_key(version):
        return latest
    return None


def update_notice(version: str, *, offline: bool = False) -> str | None:
    if latest := _available_release(version, offline=offline):
        return f"Synth Code {latest} available · synth-code update"
    return None


def _managed_launcher(entrypoint: Path) -> tuple[Path, Path] | None:
    root = _root()
    current = root / "current"
    try:
        if not current.is_symlink() or entrypoint.readlink() != current / "bin" / PACKAGE:
            return None
        generation = current.resolve(strict=True)
        if not generation.is_relative_to(root / "versions") or not entrypoint.is_file():
            return None
    except OSError:
        return None
    return entrypoint, generation


def startup(
    version: str, *, offline: bool, state: Path | None = None, workspace: Path | None = None,
    entrypoint: Path | None = None, offer_managed: bool = False,
) -> Path | None:
    screen = Screen.stdout()
    if not screen.tty:
        return None
    try:
        cache = _cache()
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A nightly or rollback has its own splash, once per installed version.
        if VERSION.fullmatch(version):
            with (cache / f"splash-{version}").open("x"):
                pass
            # These lines are what the terminal shows again after /exit: they must be true then too.
            screen.heading(version, "")
    except OSError:
        pass
    latest = _available_release(version, offline=offline)
    if latest is None:
        return None
    managed = None
    if (
        offer_managed
        and state is not None
        and workspace is not None
        and entrypoint is not None
        and sys.stdin.isatty()
        and ".dev" not in latest
    ):
        managed = _managed_launcher(entrypoint)
    if managed is None:
        screen.line(f"Synth Code {latest} available · synth-code update")
        return None
    launcher, generation = managed
    if not _try_consent(f"Install Synth Code {latest} and reopen this workspace?", yes=False):
        return None
    try:
        install_release(latest, state=state, workspace=workspace, expected_previous=generation)
    except InstallRefused as refusal:
        print_refusal(refusal)
        if refusal.code != "update_release_changed":
            return None
    return launcher


def update(
    *, version: str | None, rollback: bool, state: Path, workspace: Path, offline: bool,
    installed_version: str | None = None, channel: ReleaseChannel | None = None,
    package_index: PackageIndex = PYPI,
) -> None:
    if rollback:
        rollback_release(state, workspace)
        return
    if offline or _config().get("offline"):
        raise InstallRefused("update_offline", "resolve", "Offline mode is on, so nothing was downloaded or changed.")
    if version is None and channel is None and installed_version and NIGHTLY_VERSION.fullmatch(installed_version):
        index = _index()
        candidates = (index["latest"], index.get("latest_nightly"))
        version = max((item for item in candidates if item), key=_version_key)
        if _version_key(version) <= _version_key(installed_version):
            Screen.stdout().line(f"Synth Code {installed_version} is current")
            return
    install_release(
        version, state=state, workspace=workspace, channel=channel or ReleaseChannel.STABLE, package_index=package_index,
    )


def main(package_index: PackageIndex = PYPI) -> int:
    try:
        if sys.argv[1:] == ["--refresh-notice"]:
            _refresh_notice()
        else:
            bootstrap(package_index)
    except InstallRefused as refusal:
        print_refusal(refusal)
        return 2
    except OSError as cause:
        print_refusal(write_refusal("filesystem", cause))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
