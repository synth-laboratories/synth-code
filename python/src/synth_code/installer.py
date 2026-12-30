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
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import tomllib
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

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
INSTALLER_RELEASE = "0.0.9"
# Earliest 0.0.9 reader that enforces plugin revocation holds and disconnected ChatGPT profiles.
_COMPAT_READER_MIN = "0.0.9.dev16"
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
SHORT_SOCKET_ROOT = "/tmp"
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
    raw = (os.environ.get(variable) or "").strip()
    return (Path(raw) if raw else default).expanduser().absolute()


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


# The systems the wheels are built for: macOS 15 (Darwin 24) and glibc 2.34. scripts/package.py refuses
# a Linux wheel whose programs need another glibc than this one.
DARWIN_MIN = 24
GLIBC_MIN = (2, 34)
MACOS_TAG = "macosx_15_0_arm64"
LINUX_TAG = "manylinux_{}_{}_x86_64".format(*GLIBC_MIN)
# Every updater up to 0.0.7 and 0.0.8.dev3 takes a Linux wheel of exactly this name and no other. So each
# release publishes its Linux wheel under both names, and the release list gives this one as the platform's wheel
# and LINUX_TAG's beside it, under RENAMED. The second name may be dropped from 0.1.0 on: whoever still has one of
# those versions then needs the install command. Dropping it means this constant and what uses it.
EARLIER_LINUX_TAG = "manylinux_2_39_x86_64"
RENAMED = "renamed"
# Releases up to 0.0.7 have the earlier name only; they can still be asked for.
LINUX_WHEEL_TAG = re.compile(r"manylinux_(\d+)_(\d+)_x86_64", re.ASCII)


def _platform() -> tuple[str, str]:
    system = platform.system()
    machine = platform.machine()
    if (system, machine) == ("Darwin", "arm64"):
        return "darwin/arm64", MACOS_TAG
    if (system, machine) == ("Linux", "x86_64"):
        return "linux/x86_64", LINUX_TAG
    raise InstallRefused("unsupported_platform", "platform", (
        f"Synth Code runs on Apple silicon Macs and x86-64 Linux. This computer is {system}/{machine}."
    ))


def _glibc(libc: str | None) -> tuple[int, int] | None:
    found = re.fullmatch(r"glibc (\d+)\.(\d+).*", libc or "")
    return (int(found[1]), int(found[2])) if found else None


def _check_system(system: str, kernel: str, libc: str | None) -> None:
    """Refuse a system that is too old before anything is downloaded."""
    if system == "Darwin":
        if int(kernel.split(".")[0]) < DARWIN_MIN:
            raise InstallRefused("macos_too_old", "platform", "Synth Code needs macOS 15 or later.")
        return
    found = _glibc(libc)
    if found is None:
        raise InstallRefused("glibc_missing", "platform", "Synth Code needs a Linux with glibc, such as Ubuntu 24.04. This one uses another C library.")
    if found < GLIBC_MIN:
        needed = "{}.{}".format(*GLIBC_MIN)
        raise InstallRefused("glibc_too_old", "platform", f"Synth Code needs glibc {needed} or later, as in Ubuntu 22.04. This computer has {libc}.")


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


def _wheel_tag(artifact: dict, version: str, tag: str) -> str:
    """The platform tag of the listed wheel: this release's own, or an older Linux release's if it runs here."""
    listed = str(artifact.get("wheel")).removesuffix(".whl").rsplit("-", 1)[-1]
    older = LINUX_WHEEL_TAG.fullmatch(listed)
    if tag != LINUX_TAG or older is None:
        return tag
    needed = (int(older[1]), int(older[2]))
    libc = _libc()
    if (_glibc(libc) or GLIBC_MIN) < needed:
        raise InstallRefused("glibc_too_old", "resolve", (
            f"Synth Code {version} needs glibc {needed[0]}.{needed[1]} or later. This computer has {libc}."
        ))
    return listed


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
        runtime_hash = artifact.get("runtime_sha256")
        renamed = artifact.get(RENAMED)
        if isinstance(renamed, dict) and renamed.get("wheel") == f"synth_code-{version}-py3-none-{tag}.whl":
            artifact = renamed
        filename = f"synth_code-{version}-py3-none-{_wheel_tag(artifact, version, tag)}.whl"
        wheel_hash = artifact.get("wheel_sha256")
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


_ORIG_SUBPROCESS_RUN = subprocess.run


def _signal_group(group: int, number: signal.Signals) -> bool:
    """Send NUMBER to every process of GROUP; False when none is left to receive it."""
    try:
        os.killpg(group, number)
    except ProcessLookupError:
        return False
    except PermissionError:
        if sys.platform != "darwin":
            raise
        return False
    return True


def _terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    """Terminate PROC's process group cleanly: SIGTERM -> grace -> SIGKILL."""
    if proc.poll() is not None:
        return
    for stop in (signal.SIGTERM, signal.SIGKILL):
        _signal_group(proc.pid, stop)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=DAEMON_SOCKET_TIMEOUT_SECONDS)
            return
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=DAEMON_SOCKET_TIMEOUT_SECONDS)


def _run_bounded_subprocess(
    argv: Sequence[str | os.PathLike[str]],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Run ARGV in a new session with bounded timeout and process-group teardown."""
    cmd = [os.fspath(part) for part in argv]
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "stdin": subprocess.DEVNULL,
            "timeout": timeout,
            "start_new_session": True,
        }
        if env is not None:
            kwargs["env"] = dict(env)
        if pass_fds:
            kwargs["pass_fds"] = pass_fds
        return subprocess.run(cmd, check=False, **kwargs)

    proc = subprocess.Popen(
        cmd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        pass_fds=pass_fds,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        with suppress(OSError, subprocess.SubprocessError):
            proc.communicate(timeout=DAEMON_SOCKET_TIMEOUT_SECONDS)
        raise
    except BaseException:
        _terminate_process_group(proc)
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _run_uv(
    uv: str,
    arguments: Sequence[str],
    *,
    holds: tuple[int, ...] = (),
    timeout: float | None = None,
) -> str:
    """Run uv. It shares the descriptors in `holds`: an install lock then lasts until uv ends, even without its parent."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(UV_SETTINGS_IGNORED)
    }
    environment.update(NETRC=os.devnull, UV_KEYRING_PROVIDER="disabled")
    effective_timeout = timeout if timeout is not None else PROBE_TIMEOUT_SECONDS * 15
    try:
        result = _run_bounded_subprocess(
            [uv, "--no-config", *arguments],
            timeout=effective_timeout,
            env=environment,
            pass_fds=holds,
        )
    except subprocess.TimeoutExpired as cause:
        subcommand = " ".join(part for index, part in enumerate(arguments) if index < 2)
        raise InstallRefused(
            "uv_timeout",
            "uv",
            f"uv {subcommand} timed out after {int(effective_timeout)}s. Check the network connection and try again.",
        ) from cause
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
    try:
        probe = _run_bounded_subprocess(
            [
                interpreter,
                "-I",
                "-c",
                (
                    "import json; from synth_code.native import installed_runtime; "
                    "r = installed_runtime(); print(json.dumps([r.version, r.sha256]))"
                ),
            ],
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as cause:
        raise InstallRefused(
            "installed_runtime_invalid",
            "verify",
            f"v{release.version} did not start on this computer. {REPORT}",
        ) from cause
    try:
        identity = json.loads(probe.stdout)
    except ValueError:
        identity = None
    if probe.returncode or identity != [release.version, release.runtime_sha256]:
        raise InstallRefused("installed_runtime_invalid", "verify", f"v{release.version} does not start on this computer. {REPORT}")
    version = verify_launcher(launcher)
    if version != release.version:
        raise InstallRefused(
            "installed_launcher_mismatch", "verify",
            f"Expected Synth Code {release.version}, but the launcher reported {version or 'no release version'}. {REPORT}",
        )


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
    # The desktop pins the resolved console script, not the symlink in generation/bin.
    client = environment / "bin" / PACKAGE
    fd = os.open(client, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_mode & stat.S_IXUSR:
            raise InstallRefused("launcher_unavailable", "verify", "Expected a standalone executable launcher.")
        os.fchmod(fd, info.st_mode & 0o555)
    finally:
        os.close(fd)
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
            _require_reader_compatibility(release.version, state)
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
                _require_reader_compatibility(release.version, state)
                with _quiet_workspaces(state, workspace):
                    _require_reader_compatibility(release.version, state)
                    take_over(root, bin_dir, generation, installed)
                    attempt.in_place = release.version
            except BaseException:
                withdraw(root, bin_dir, generation)
                raise
    screen.progress(f"Installed v{release.version}", done=True)


def _require_reader_compatibility(version: str | None, state: Path | None) -> None:
    """The standalone installer cannot import the package's plugin revocation store."""
    _require_profile_compatibility(version)
    if version is not None and _version_key(version) >= _version_key(_COMPAT_READER_MIN):
        return
    home = _directory("XDG_STATE_HOME", Path.home() / ".local/state") / PACKAGE
    try:
        if state is not None:
            if state.is_symlink():
                raise PermissionError("linked workspace state")
            _require_revocations_delivered(state)
        # The owner can withdraw access before the runtime creates journal.sqlite.
        try:
            entries = os.scandir(home)
        except FileNotFoundError:
            return
        with entries:
            for entry in entries:
                # session.state_key names a workspace even before its first journal.
                # Never ignore or follow a linked workspace to admit an older reader.
                if entry.is_symlink() and re.fullmatch(r"[0-9a-f]{16}", entry.name):
                    raise PermissionError("linked workspace state")
                if entry.is_dir(follow_symlinks=False):
                    _require_revocations_delivered(Path(entry.path))
        # A workspace may have moved outside this scan without leaving a link.
        _require_revocations_delivered(home, ".revocation-holds")
    except OSError as error:
        raise InstallRefused(
            "rollback_revocation_unverified", "quiesce", "Could not verify pending plugin revocations."
        ) from error


def _require_revocations_delivered(state: Path, folder_name: str = "plugin-revocations") -> None:
    """Only private, empty, idle package lock files may remain after acknowledgment."""
    try:
        folder = os.open(state / folder_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        info = os.fstat(folder)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("unsafe revocation directory")
        with os.scandir(folder) as entries:
            for entry in entries:
                if re.fullmatch(r"[0-9a-f]{64}", entry.name):
                    raise InstallRefused(
                        "rollback_revocation_pending", "quiesce",
                        "This release cannot enforce a pending plugin revocation. Confirm delivery before switching releases.",
                    )
                if not re.fullmatch(r"[0-9a-f]{64}\.lock", entry.name):
                    raise OSError("unknown revocation record")
                lock_fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                try:
                    info = os.fstat(lock_fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size):
                        raise PermissionError("unsafe revocation lock")
                    fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                finally:
                    os.close(lock_fd)
    finally:
        os.close(folder)


def _require_profile_compatibility(version: str | None) -> None:
    """Older readers ignore a detached profile. Inspect only selection metadata and file existence."""
    if version is not None and _version_key(version) >= _version_key(_COMPAT_READER_MIN):
        return
    root = _directory("XDG_CONFIG_HOME", Path.home() / ".config") / PACKAGE
    try:
        try:
            fd = os.open(root / "chatgpt-profile.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise ValueError
            raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError
            profile = json.loads(raw)
        if not isinstance(profile, dict):
            raise TypeError
        if "disconnected" not in profile:
            return
        if profile.get("disconnected") is not True or profile.get("choice") != "sign_in_synth_profile":
            raise ValueError
    except (OSError, TypeError, ValueError, RecursionError) as error:
        raise InstallRefused("rollback_profile_unverified", "quiesce", "Could not verify the ChatGPT profile choice.") from error
    # Prior readers (< 0.0.9) may read ~/.codex/auth.json when disconnected (MIG-01).
    locations = [root / "chatgpt"]
    if version is None or _version_key(version) < _version_key("0.0.9"):
        locations.append(Path.home() / ".codex")
    if configured := (os.environ.get("CODEX_HOME") or "").strip():
        locations.append(Path(configured).expanduser())
    for directory in locations:
        try:
            (directory / "auth.json").lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise InstallRefused("rollback_profile_unverified", "quiesce", "Could not verify the ChatGPT profile choice.") from error
        raise InstallRefused("rollback_profile_unsupported", "quiesce", (
            "This release could reconnect a signed-out ChatGPT account. "
            "Choose the intended account in Synth Code before switching releases."
        ))


def _rollback_bin_dir() -> Path:
    uv_bin: Path | None = None
    if (uv := shutil.which("uv")) is not None:
        try:
            uv_bin = Path(_run_uv(uv, ["tool", "dir", "--bin"]))
            if (uv_bin / PACKAGE).exists():
                return uv_bin
        except InstallRefused:
            uv_bin = None
    if (found := shutil.which(PACKAGE)) is not None:
        return Path(found).parent
    if uv_bin is not None:
        return uv_bin
    return _directory("XDG_BIN_HOME", Path.home() / ".local/bin")


def rollback_release(state: Path, workspace: Path) -> None:
    root = _root()
    current = root / "current"
    bin_dir = _rollback_bin_dir()
    with _refusing(root, bin_dir), lock(root, exclusive=True):
        previous = current / "previous"
        if not previous.is_symlink() or not previous.exists():
            raise InstallRefused("rollback_unavailable", "rollback", (
                "There is no earlier version to go back to. To choose one, name it: synth-code update --version X.Y.Z."
            ))
        target = previous.resolve(strict=True)
        version = verify_launcher(target / "bin" / PACKAGE)
        _require_reader_compatibility(version, state)
        with _quiet_workspaces(state, workspace, rollback=True):
            _require_reader_compatibility(version, state)
            activate(current, target)
    Screen.stdout().progress("Restored previous release", done=True)


def _state_paths(explicit: Path | None) -> list[Path]:
    state_home = _directory("XDG_STATE_HOME", Path.home() / ".local/state") / PACKAGE
    states = {path.parent.resolve() for path in state_home.glob("*/journal.sqlite")}
    if explicit is not None:
        states.add(explicit.resolve())
    return sorted(path for path in states if (path / "journal.sqlite").is_file())


def require_quiet(database: sqlite3.Connection) -> None:
    """Refuse while the journal holds running work or a request that waits for the person."""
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
                require_quiet(database)
            finally:
                database.close()
    except sqlite3.Error as cause:
        raise InstallRefused("workspace_quiesce_failed", "quiesce", "Could not inspect workspace activity") from cause


def _connect_runtime(connection: socket.socket, state: Path) -> None:
    """Connect through a short name, because a socket address holds only 104 bytes on macOS."""
    with tempfile.TemporaryDirectory(prefix="synth-", dir=SHORT_SOCKET_ROOT) as folder:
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
        try:
            closed = connection.recv(1) == b""
        except (ConnectionResetError, BrokenPipeError):
            closed = True
        if not closed:
            raise InstallRefused("daemon_shutdown_unconfirmed", "quiesce", "Daemon did not close its socket")


def _acquire_exclusive_writer_lock(writer_path: Path, cleanup: ExitStack) -> None:
    """Wait up to DAEMON_SOCKET_TIMEOUT_SECONDS for exclusive flock on writer.lock."""
    writer = cleanup.enter_context(writer_path.open("rb"))
    deadline = time.monotonic() + DAEMON_SOCKET_TIMEOUT_SECONDS
    while True:
        try:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as cause:
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for workspace writer.lock") from cause
            time.sleep(0.02)


@contextmanager
def _quiet_workspaces(explicit: Path | None, workspace: Path | None, *, rollback: bool = False):
    try:
        with ExitStack() as cleanup:
            states = _state_paths(explicit)
            selected = explicit.resolve() if explicit is not None else None
            selected_target = None
            # Verify quiesce and journal schema, then release SQLite transactions
            # BEFORE signaling SIGTERM so the daemon's PRAGMA wal_checkpoint(TRUNCATE)
            # cannot deadlock against an open BEGIN IMMEDIATE transaction (SQL-001).
            for state in states:
                database = sqlite3.connect(
                    (state / "journal.sqlite").as_uri() + "?mode=rw", uri=True, timeout=JOURNAL_TIMEOUT_SECONDS,
                )
                try:
                    database.execute("BEGIN IMMEDIATE")
                    require_quiet(database)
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
                finally:
                    try:
                        database.rollback()
                    except sqlite3.Error:
                        pass
                    database.close()
            if selected is not None and selected_target is not None:
                _stop_daemon(selected, selected_target)
                writer_path = selected / "writer.lock"
                if writer_path.is_file():
                    _acquire_exclusive_writer_lock(writer_path, cleanup)
                # Re-verify quiesce and run WAL checkpoint outside any transaction (autocommit).
                database = sqlite3.connect(
                    (selected / "journal.sqlite").as_uri() + "?mode=rw",
                    uri=True,
                    timeout=JOURNAL_TIMEOUT_SECONDS,
                    isolation_level=None,
                )
                try:
                    require_quiet(database)
                    if rollback:
                        journal_version, = database.execute("PRAGMA user_version").fetchone()
                        application_id, = database.execute("PRAGMA application_id").fetchone()
                        if journal_version != JOURNAL_VERSION or application_id != JOURNAL_APPLICATION_ID:
                            raise InstallRefused(
                                "rollback_journal_schema_unsupported", "quiesce",
                                f"Rollback requires a Synth Code v2 journal. Found SQLite user_version "
                                f"{journal_version} and application_id {application_id:#x}.",
                            )
                    mode_row = database.execute("PRAGMA journal_mode").fetchone()
                    if mode_row and str(mode_row[0]).lower() == "wal":
                        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    database.close()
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
    caller_path = os.environ.get("SYNTH_CALLER_PATH")
    exec_path = caller_path.split(os.pathsep) if caller_path is not None else os.get_exec_path()
    if bin_dir not in exec_path:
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
    encoded = json.dumps(notice).encode("utf-8")
    temporary = cache / f".release-check-{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, cache / "release-check.json")
    finally:
        temporary.unlink(missing_ok=True)
    dir_fd = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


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
