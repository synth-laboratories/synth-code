"""Synth Code release bootstrap, managed install and the shared startup screen.

This module is also shipped as a standalone installer.py release asset. Keep
its bootstrap path independent of the installed package and its dependencies.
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
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

RELEASES_URL = "https://www.usesynth.ai/synth-code"
# The release host's CDN refuses urllib's default "Python-urllib" agent with 403.
USER_AGENT = "synth-code-installer"
PACKAGE = "synth-code"
ENTRYPOINTS = ("synth-code", "synth-code-daemon")
WHEEL_NATIVE = "synth_code/native/"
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
PROBE_TIMEOUT_SECONDS = 20
JOURNAL_TIMEOUT_SECONDS = 2
DAEMON_SOCKET_TIMEOUT_SECONDS = 2
CHANGELOG_CHARS_MAX = 480
PROGRESS_BAR_CELLS_MAX = 32
STABLE_VERSION = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
NIGHTLY_VERSION = re.compile(r"\d+\.\d+\.\d+\.dev\d{10}", re.ASCII)
VERSION = re.compile(r"\d+\.\d+\.\d+(?:\.dev\d{10})?", re.ASCII)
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


class InstallRefused(RuntimeError):
    def __init__(self, code: str, stage: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.stage = stage

    def payload(self) -> dict:
        return {
            "code": self.code, "service": "installer", "stage": self.stage, "detail": str(self),
        }


def print_refusal(refusal: InstallRefused) -> None:
    print(json.dumps({"error": refusal.payload()}), file=sys.stderr)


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
            for row in textwrap.wrap(paragraph, width=max(1, self.width)):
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


def _fetch(url: str):
    if urlparse(url).scheme not in ("https", "file"):
        raise InstallRefused("release_url_invalid", "download", "A release URL must use HTTPS or a local file")
    return urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=DOWNLOAD_TIMEOUT_SECONDS)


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
        raise InstallRefused("release_index_unavailable", "download", "Could not retrieve the release index") from cause
    except (ValueError, UnicodeError) as cause:
        raise InstallRefused("release_index_invalid", "download", "The release index is invalid") from cause


def _platform() -> tuple[str, str]:
    system = platform.system()
    machine = platform.machine()
    if (system, machine) == ("Darwin", "arm64"):
        return "darwin/arm64", "macosx_15_0_arm64"
    if (system, machine) == ("Linux", "x86_64"):
        return "linux/x86_64", "manylinux_2_39_x86_64"
    raise InstallRefused("unsupported_platform", "platform", f"{system}/{machine}")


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
    changelog: str
    glyph: GlyphRelease | None = None

    @classmethod
    def select(
        cls, index: dict, version: str | None, *, channel: ReleaseChannel = ReleaseChannel.STABLE,
    ) -> Release:
        target, tag = _platform()
        if version is None:
            version = index.get("latest_nightly") if channel is ReleaseChannel.NIGHTLY else index["latest"]
            if version is None:
                raise InstallRefused("release_unavailable", "resolve", "No nightly release is available")
        if not VERSION.fullmatch(version):
            raise InstallRefused("release_version_invalid", "resolve", "Specify a release version (for example X.Y.Z)")
        try:
            entry = index["versions"][version]
            artifact = entry["platforms"][target]
            if not isinstance(artifact, dict):
                raise TypeError
        except (KeyError, TypeError) as cause:
            raise InstallRefused("release_unavailable", "resolve", f"v{version} for {target}") from cause
        filename = f"synth_code-{version}-py3-none-{tag}.whl"
        wheel_hash, runtime_hash = artifact.get("wheel_sha256"), artifact.get("runtime_sha256")
        changelog = entry.get("changelog", "")
        if (
            artifact.get("wheel") != filename
            or not all(isinstance(digest, str) and SHA256.fullmatch(digest) for digest in (wheel_hash, runtime_hash))
            or not isinstance(changelog, str)
        ):
            raise InstallRefused("release_index_invalid", "resolve", f"Invalid artifact record for v{version} on {target}")
        changelog = _changelog(changelog)
        glyph = GlyphRelease.select(artifact["glyph"], target) if "glyph" in artifact else None
        return cls(version, target, filename, wheel_hash, runtime_hash, changelog, glyph)


def _changelog(text: str) -> str:
    """Printable release notes; past the cap a counted row says how much was left out."""
    shown = "".join(char for char in text[:CHANGELOG_CHARS_MAX] if char.isprintable() or char == "\n")
    omitted = len(text) - CHANGELOG_CHARS_MAX
    return shown if omitted <= 0 else f"{shown}\n… {omitted} more characters in the release notes"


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
        with wheel.open("rb") as stream:
            if _digest(stream) != release.wheel_sha256:
                raise InstallRefused("wheel_checksum_mismatch", "verify", "The wheel differs from the release manifest")
        with zipfile.ZipFile(wheel) as archive:
            manifest = json.loads(archive.read(WHEEL_NATIVE + "manifest.json"))
            with archive.open(WHEEL_NATIVE + RUNTIME) as runtime:
                digest = _digest(runtime)
        if (manifest.get("version"), manifest.get("sha256"), digest) != (
            release.version, release.runtime_sha256, release.runtime_sha256,
        ):
            raise InstallRefused("runtime_checksum_mismatch", "verify", "The native runtime differs from the release manifest")
    except (zipfile.BadZipFile, ValueError, KeyError, AttributeError) as cause:
        raise InstallRefused("wheel_manifest_invalid", "verify", "The wheel's native manifest is invalid") from cause
    except OSError as cause:
        code = "disk_full" if cause.errno == errno.ENOSPC else "wheel_download_failed"
        raise InstallRefused(code, "download", "Could not download the release wheel") from cause
    return wheel


def _run_uv(uv: str, arguments: list[str], *, env: dict | None = None) -> str:
    environment = dict(os.environ if env is None else env)
    for key in tuple(environment):
        if key.startswith(("UV_INDEX", "UV_EXTRA_INDEX", "UV_DEFAULT_INDEX")) or key in (
            "UV_FIND_LINKS", "UV_KEYRING_PROVIDER", "UV_NO_INDEX",
        ):
            del environment[key]
    environment.update(NETRC=os.devnull, UV_KEYRING_PROVIDER="disabled")
    try:
        result = subprocess.run(
            [uv, "--no-config", *arguments], env=environment, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, check=False,
        )
    except OSError as cause:
        raise InstallRefused("uv_unavailable", "uv", "Could not start uv") from cause
    if result.returncode:
        # uv reports an error when the current shell lacks the path but its
        # startup file already contains the correct edit.
        if arguments == ["tool", "update-shell"] and "configuration files are already up-to-date" in result.stderr:
            return ""
        code = "disk_full" if "No space left on device" in result.stderr else "uv_command_failed"
        raise InstallRefused(code, "uv", f"uv {' '.join(arguments[:2])} exited {result.returncode}")
    return result.stdout.strip()


def _uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise InstallRefused("uv_unavailable", "uv", "Install uv and retry")
    return uv


def _activate(link: Path, destination: Path) -> None:
    temporary = link.with_name(f".{link.name}.{uuid4().hex}")
    temporary.symlink_to(destination)
    try:
        os.replace(temporary, link)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _lock(root: Path, *, exclusive: bool):
    lock_path = root / "install.lock"
    try:
        if exclusive or not lock_path.exists():
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            open_mode = "a"
        else:
            open_mode = "r"
        descriptor = lock_path.open(open_mode)
    except OSError as cause:
        if isinstance(cause, PermissionError) or cause.errno in (errno.EPERM, errno.EACCES, errno.EROFS):
            raise InstallRefused(
                "install_lock_unavailable",
                "lock",
                f"Cannot access install lock {lock_path}: {cause.strerror or cause}",
            ) from cause
        raise
    with descriptor:
        try:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
        except BlockingIOError as cause:
            raise InstallRefused("install_in_use", "lock", "A Synth Code command is active") from cause
        except OSError as cause:
            if isinstance(cause, PermissionError) or cause.errno in (errno.EPERM, errno.EACCES, errno.EROFS):
                raise InstallRefused(
                    "install_lock_unavailable",
                    "lock",
                    f"Cannot lock {lock_path}: {cause.strerror or cause}",
                ) from cause
            raise
        yield


def command_guard():
    root = _root()
    return _lock(root, exclusive=False) if (root / "current").is_symlink() else nullcontext()


def _previous(root: Path, bin_dir: Path) -> Path | None:
    if (root / "current").is_symlink():
        return (root / "current").resolve(strict=True)
    # Adopt a plain uv installation without modifying its environment.
    if not (bin_dir / PACKAGE).exists():
        return None
    previous = root / "versions" / f"legacy-{uuid4().hex}"
    previous_bin = previous / "bin"
    previous_bin.mkdir(parents=True)
    for name in ENTRYPOINTS:
        launcher = bin_dir / name
        if not launcher.is_symlink() or not launcher.exists():
            raise InstallRefused("install_conflict", "activate", f"Cannot safely adopt {name}")
        (previous_bin / name).symlink_to(launcher.resolve(strict=True))
    return previous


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
        raise InstallRefused("installed_runtime_invalid", "verify", "The staged runtime failed verification")
    _verify_launcher(launcher)


def _verify_launcher(launcher: Path) -> None:
    probe = subprocess.run(
        [launcher, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
        text=True, check=False, timeout=PROBE_TIMEOUT_SECONDS,
    )
    if probe.returncode:
        raise InstallRefused("launcher_unavailable", "verify", "The selected launcher failed its version smoke test")


def _publish_links(root: Path, bin_dir: Path, previous: Path | None, generation: Path) -> None:
    current = root / "current"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ENTRYPOINTS:
        link = bin_dir / name
        destination = current / "bin" / name
        if link.is_symlink() and link.readlink() == destination:
            continue
        if os.path.lexists(link) and (
            previous is None or not link.is_symlink()
            or link.resolve() != (previous / "bin" / name).resolve()
        ):
            raise InstallRefused("install_conflict", "activate", f"An unrelated {name} occupies the uv tool bin")
    # In a migration, the stable links still run the previous wheel until the final swap.
    if previous is not None and not current.is_symlink():
        _activate(current, previous)
    if previous is None:
        _activate(current, generation)
    for name in ENTRYPOINTS:
        link = bin_dir / name
        destination = current / "bin" / name
        if not link.is_symlink() or link.readlink() != destination:
            _activate(link, destination)
    if previous is not None:
        _activate(current, generation)


def _index_wheel(root: Path, name: str, wheel: Path, digest: str) -> None:
    package = root / name
    package.mkdir(parents=True)
    (package / wheel.name).symlink_to(wheel)
    (package / "index.html").write_text(
        f'<a href="{wheel.name}#sha256={digest}">{wheel.name}</a>\n', encoding="utf-8",
    )



def _local_index(root: Path, wheel: Path, release: Release) -> str:
    _index_wheel(root, PACKAGE, wheel, release.wheel_sha256)
    if release.glyph is not None:
        glyph = release.glyph
        companion = root.parent / glyph.filename
        try:
            if not companion.exists():
                with _fetch(_release_url(glyph.filename)) as response, companion.open("xb") as destination:
                    shutil.copyfileobj(response, destination, length=128 * 1024)
            with companion.open("rb") as stream:
                if _digest(stream) != glyph.sha256:
                    raise InstallRefused("glyph_checksum_mismatch", "verify", "The Glyph wheel differs from the release manifest")
        except OSError as cause:
            code = "disk_full" if cause.errno == errno.ENOSPC else "glyph_download_failed"
            raise InstallRefused(code, "download", "Could not download the Glyph wheel") from cause
        _index_wheel(root, "synth-glyph", companion, glyph.sha256)
    return root.as_uri()


def _stage(
    uv: str, release: Release, generation: Path, screen: Screen, *,
    previous: Path | None, previous_release: Release | None,
) -> None:
    screen.progress(f"Downloading v{release.version} ({release.platform})")
    wheel = _download(release, generation, screen)
    screen.progress("Verified release checksums", done=True)
    environment = dict(os.environ, UV_TOOL_DIR=str(generation / "tools"),
                       UV_TOOL_BIN_DIR=str(generation / "bin"))
    index = _local_index(generation / "index", wheel, release)
    options = [
        "--python", ">=3.11", "--no-build", "--compile-bytecode",
        "--default-index", "https://pypi.org/simple", "--index", index,
    ]
    pinned = f"{PACKAGE}=={release.version}"
    if previous is None or previous_release is None:
        _run_uv(uv, ["tool", "install", *options, pinned], env=environment)
    else:
        old_wheel = previous / previous_release.filename
        if not old_wheel.is_file():
            old_wheel = _download(previous_release, generation)
        else:
            with old_wheel.open("rb") as stream:
                if _digest(stream) != previous_release.wheel_sha256:
                    raise InstallRefused("wheel_checksum_mismatch", "verify", "The retained previous wheel differs from the release manifest")
        old_index = _local_index(generation / "previous-index", old_wheel, previous_release)
        # uv persists install requirements and will not upgrade past an old pin.
        # This single-package index contains only the verified previous wheel.
        _run_uv(uv, ["tool", "install", "--python", ">=3.11", "--no-build",
                     "--default-index", "https://pypi.org/simple", "--index", old_index, PACKAGE], env=environment)
        _verify_installed(generation, previous_release)
        _run_uv(uv, ["tool", "upgrade", *options, pinned], env=environment)
        screen.progress("Upgraded staged uv tool", done=True)
    _verify_installed(generation, release)
    screen.progress("Verified installed runtime", done=True)


def _installed_version(launcher: Path) -> str:
    probe = subprocess.run(
        [launcher, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
        text=True, check=False, timeout=PROBE_TIMEOUT_SECONDS,
    )
    match = re.fullmatch(r"Synth Code (\S+) · (?:stable|nightly|beta)\n?", probe.stdout)
    if probe.returncode or match is None or not VERSION.fullmatch(match[1]):
        raise InstallRefused("launcher_unavailable", "verify", "The existing launcher did not report its version")
    return match[1]


def install_release(
    version: str | None, *, state: Path | None = None, workspace: Path | None = None,
    expected_previous: Path | None = None, channel: ReleaseChannel = ReleaseChannel.STABLE,
) -> None:
    _platform()
    screen = Screen.stdout()
    uv = _uv()
    if state is not None:
        _check_workspaces(state)
    index = _index()
    release = Release.select(index, version, channel=channel)
    root = _root()
    bin_dir = Path(_run_uv(uv, ["tool", "dir", "--bin"]))
    with _lock(root, exclusive=True):
        if expected_previous is not None and (root / "current").resolve() != expected_previous:
            raise InstallRefused("update_release_changed", "activate", "The managed release changed while awaiting consent")
        previous = _previous(root, bin_dir)
        installed = _installed_version(previous / "bin" / PACKAGE) if previous is not None else None
        if installed == release.version:
            if (root / "current").is_symlink():
                _publish_links(root, bin_dir, previous, previous)
            screen.line(f"Synth Code {installed} is current")
            return
        previous_release = Release.select(index, installed) if installed in index["versions"] else None
        screen.heading(release.version, f"· updating from v{installed}" if installed else "· install")
        if installed and release.changelog:
            screen.line(release.changelog)
        versions = root / "versions"
        versions.mkdir(exist_ok=True)
        generation = Path(tempfile.mkdtemp(prefix=f"{release.version}-", dir=versions))
        try:
            _stage(uv, release, generation, screen, previous=previous, previous_release=previous_release)
            if previous is not None:
                (generation / "previous").symlink_to(previous)
            with _quiet_workspaces(state, workspace):
                _publish_links(root, bin_dir, previous, generation)
        except BaseException:
            if (root / "current").resolve() != generation:
                shutil.rmtree(generation)
            raise
    screen.progress(f"Installed v{release.version}", done=True)


def rollback_release(state: Path, workspace: Path) -> None:
    root = _root()
    with _lock(root, exclusive=True):
        previous = root / "current" / "previous"
        if not previous.is_symlink() or not previous.exists():
            raise InstallRefused("rollback_unavailable", "rollback", "No previous installation is available")
        target = previous.resolve(strict=True)
        _verify_launcher(target / "bin" / PACKAGE)
        with _quiet_workspaces(state, workspace, rollback=True):
            _activate(root / "current", target)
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
            raise InstallRefused(code, "quiesce", "Finish the active workspace operation before updating")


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


def _stop_daemon(state: Path, target: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(DAEMON_SOCKET_TIMEOUT_SECONDS)
        try:
            connection.connect(os.fspath(state / "agent.sock"))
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


def bootstrap() -> None:
    parser = argparse.ArgumentParser(description="Install Synth Code")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--no-modify-path", action="store_true")
    release = parser.add_mutually_exclusive_group()
    release.add_argument("--version")
    release.add_argument("--channel", type=ReleaseChannel, choices=list(ReleaseChannel))
    args = parser.parse_args()
    if args.channel is None:
        install_release(args.version)
    else:
        install_release(None, channel=args.channel)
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
        if checked - notice.get("checked", 0) < DAY_SECONDS:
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
        if time.time() - notice.get("checked", 0) >= DAY_SECONDS:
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
            screen.heading(version, "loading…")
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
    except OSError as error:
        code = "disk_full" if error.errno == errno.ENOSPC else "install_io_failed"
        print_refusal(InstallRefused(code, "filesystem", "Could not write the managed installation"))
        return None
    except subprocess.TimeoutExpired:
        print_refusal(InstallRefused("install_probe_timeout", "verify", "The staged launcher did not respond"))
        return None
    return launcher


def update(
    *, version: str | None, rollback: bool, state: Path, workspace: Path, offline: bool,
    installed_version: str | None = None, channel: ReleaseChannel | None = None,
) -> None:
    try:
        if rollback:
            rollback_release(state, workspace)
        elif offline or _config().get("offline"):
            raise InstallRefused("update_offline", "resolve", "Release downloads are disabled in offline mode")
        else:
            if version is None and channel is None and installed_version and NIGHTLY_VERSION.fullmatch(installed_version):
                index = _index()
                candidates = (index["latest"], index.get("latest_nightly"))
                version = max((item for item in candidates if item), key=_version_key)
                if _version_key(version) <= _version_key(installed_version):
                    Screen.stdout().line(f"Synth Code {installed_version} is current")
                    return
            if channel is None:
                install_release(version, state=state, workspace=workspace)
            else:
                install_release(version, state=state, workspace=workspace, channel=channel)
    except OSError as cause:
        code = "disk_full" if cause.errno == errno.ENOSPC else "install_io_failed"
        raise InstallRefused(code, "filesystem", "Could not write the managed installation") from cause
    except subprocess.TimeoutExpired as cause:
        raise InstallRefused("install_probe_timeout", "verify", "The staged launcher did not respond") from cause


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--refresh-notice"]:
            _refresh_notice()
        else:
            bootstrap()
    except InstallRefused as refusal:
        print_refusal(refusal)
        raise SystemExit(2) from refusal
    except OSError as cause:
        code = "disk_full" if cause.errno == errno.ENOSPC else "install_io_failed"
        print_refusal(InstallRefused(code, "filesystem", "Could not write the managed installation"))
        raise SystemExit(2) from cause
