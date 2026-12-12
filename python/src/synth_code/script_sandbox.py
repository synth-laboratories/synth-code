"""The confined command a launched script runs under, and its package environment (SYN-6629).

macOS runs the script under ``/usr/bin/sandbox-exec`` with a deny-default profile; Linux under
``/usr/bin/bwrap --unshare-all``. Either way the script reads only the system libraries, the
interpreter, Synth Code's own code (so ``synth_code.glyph_progress`` and ``synth_glyph`` import),
its package environment when it named packages, its snapshot, its Glyph directory and its output
directory; it writes only the Glyph and output directories. Network is denied unless the owner
approved ``network: true``. The environment is the caller's literal dict; this module never reads
``os.environ``.

A launch that names packages runs under a cached virtual environment keyed by
:func:`env_key`. The detached worker builds it on the host (``uv`` preferred, ``python -m venv``
plus pip otherwise) before the script starts; a ``.pth`` file appends Synth Code's own import
roots after the environment's site-packages, so the script's packages win and
``synth_code.glyph_progress`` and ``synth_glyph`` still import.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .limits import LIMITS

__all__ = (
    "COMMAND_CREDENTIAL_PATHS",
    "Builder",
    "CommandConfinement",
    "CommandPathCode",
    "CommandPathRefused",
    "Confinement",
    "EnvInstallFailed",
    "PackageEnv",
    "SandboxUnavailable",
    "builder",
    "command",
    "command_confinement",
    "command_path",
    "command_run_argv",
    "command_search_path",
    "default_env_cache",
    "ensure_env",
    "host_import_roots",
    "interpreter",
    "package_env",
    "prepare_command_writes",
    "requirement_refusal",
)

_MAC_PROFILE = """(version 1)
(deny default)
(allow process-fork process-exec)
(allow sysctl-read)
(allow file-read* (subpath "/System") (subpath "/usr/lib") (subpath "/usr/share")
  (subpath (param "python")) (subpath (param "venv")) (subpath (param "code")) (subpath (param "env"))
  (subpath (param "snapshot")) (subpath (param "glyph")) (subpath (param "output"))
  (literal "/") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-write* (subpath (param "glyph")) (subpath (param "output")) (literal "/dev/null"))
(allow file-read-metadata)
"""
# Outbound IP sockets and name resolution only: no Unix-domain sockets (the daemon's agent.sock,
# Docker's) and nothing listens; the filesystem rules are unchanged.
_MAC_NETWORK = """(allow network-outbound (remote ip) (literal "/private/var/run/mDNSResponder"))
(allow system-socket)
(allow mach-lookup (global-name "com.apple.dnssd.service") (global-name "com.apple.SystemConfiguration.configd")
  (global-name "com.apple.trustd") (global-name "com.apple.trustd.agent"))
(allow file-read* (subpath "/private/etc") (subpath "/private/var/run") (literal "/etc") (literal "/var"))
"""
# Applied inside the sandbox before the script runs: CPU seconds and the largest file it may write.
_BOOTSTRAP = """import resource, runpy, sys
cpu, fsize = int(sys.argv[1]), int(sys.argv[2])
resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
script, *roots = sys.argv[3:]
sys.argv = [script]
sys.path[0:0] = [".", *roots]
runpy.run_path(script, run_name="__main__")
"""
# A PEP 508 project name with optional ==, >= or < pins; no URLs, paths, extras, markers or flags.
_REQUIREMENT_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_REQUIREMENT_VERSION = re.compile(r"[A-Za-z0-9.*+!]+")
_ENV_PREFIX = "script-"
_PTH = "synth-code-host.pth"
_READY = "ready.json"
# Where the builders are looked for: the worker's own environment carries no PATH.
_SYSTEM_BIN = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")


# SYN-6712 `command_run`: an owner-approved shell command reads anything except the user's
# credential locations, writes only the card's paths and its private temp directory, may exec
# binaries anywhere, and has no network unless the card says `on`. Mach services are limited to
# the ones libc and the toolchains need (never the keychain's SecurityServer).
_COMMAND_MAC_PROFILE = """(version 1)
(deny default)
(allow process-fork process-exec process-info* signal)
(allow sysctl-read)
(allow ipc-posix-shm-read* ipc-posix-shm-write-data ipc-posix-sem)
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo")
  (global-name "com.apple.system.notification_center") (global-name "com.apple.system.logger")
  (global-name "com.apple.logd") (global-name "com.apple.diagnosticd")
  (global-name "com.apple.CoreServices.coreservicesd") (global-name "com.apple.coreservices.launchservicesd"))
(allow file-read*)
(allow file-ioctl)
"""
# Outbound IP and name resolution only, as for scripts: no Unix-domain sockets (agent.sock, Docker's).
_COMMAND_MAC_NETWORK = """(allow network-outbound (remote ip) (literal "/private/var/run/mDNSResponder"))
(allow system-socket)
(allow mach-lookup (global-name "com.apple.dnssd.service") (global-name "com.apple.SystemConfiguration.configd")
  (global-name "com.apple.trustd") (global-name "com.apple.trustd.agent"))
"""
# Home-relative credential locations a command never reads, on either platform.
COMMAND_CREDENTIAL_PATHS = (
    ".ssh", ".aws", ".gnupg", ".netrc", ".git-credentials", ".docker", ".kube", ".codex",
    ".synth-code", ".config/gcloud", ".config/gh", ".azure", ".pypirc", ".npmrc", "Library/Keychains",
)


def _search_path() -> tuple[str, ...]:
    """The user's tool directories (uv's standalone installer, cargo), then the system's."""
    home = Path.home()
    return (str(home / ".local" / "bin"), str(home / ".cargo" / "bin"), *_SYSTEM_BIN)


def command_search_path() -> tuple[str, ...]:
    """The PATH an approved command runs with: the user's tool directories, then the system's."""
    return _search_path()


class SandboxUnavailable(StrEnum):
    """Why this host cannot confine a script (a typed refusal code)."""

    PLATFORM = "script_sandbox_platform_unsupported"
    BWRAP_MISSING = "script_sandbox_bwrap_missing"


class EnvInstallFailed(Exception):
    """Building a launch's package environment failed; ``detail`` is the install log's tail."""

    def __init__(self, cause: str, detail: str | None) -> None:
        super().__init__(cause)
        self.cause = cause
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Confinement:
    snapshot: Path
    glyph: Path
    output: Path
    script: str
    timeout_seconds: int
    network: bool
    env: Path | None = None


@dataclass(frozen=True, slots=True)
class PackageEnv:
    """One cached environment: its key, directory and (unresolved) interpreter."""

    key: str
    requirements: tuple[str, ...]
    root: Path

    @property
    def python(self) -> Path:
        # Unresolved: a venv interpreter is a symlink whose pyvenv.cfg activates the venv.
        return self.root / "bin" / "python"


@dataclass(frozen=True, slots=True)
class Builder:
    """The host tool that builds environments: ``uv`` (preferred) or this Python's venv + pip."""

    kind: str  # "uv" or "venv"
    executable: Path


def requirement_refusal(requirement: object) -> str | None:
    """None when ``requirement`` is an admitted pin; otherwise why not (mirrors src/script_launch.rs)."""
    if not isinstance(requirement, str) or len(requirement) > LIMITS.script_launch_package_chars_max:
        return "package_requirement_length"
    cut = next((i for i, c in enumerate(requirement) if c in "=<>"), len(requirement))
    name, specifiers = requirement[:cut], requirement[cut:]
    if not _REQUIREMENT_NAME.fullmatch(name):
        return "package_requirement_name"
    if not specifiers:
        return None
    for clause in specifiers.split(","):
        version_text = next((clause[len(op):] for op in ("==", ">=", "<") if clause.startswith(op)), None)
        if version_text is None or not _REQUIREMENT_VERSION.fullmatch(version_text):
            return "package_requirement_specifier"
    return None


def _normalized(requirement: str) -> str:
    cut = next((i for i, c in enumerate(requirement) if c in "=<>"), len(requirement))
    return re.sub(r"[-_.]+", "-", requirement[:cut]).lower() + requirement[cut:]


def host_import_roots() -> tuple[Path, ...]:
    """Synth Code's own import roots a package environment appends: its code and synth_glyph's."""
    import synth_glyph

    from . import glyph_progress

    code = Path(glyph_progress.__file__).resolve(strict=True).parent.parent
    glyph = Path(synth_glyph.__file__).resolve(strict=True).parent.parent
    return tuple(dict.fromkeys((code, glyph)))


def _synth_code_identity() -> str:
    try:
        release = version("synth-code")
    except PackageNotFoundError:
        release = "unversioned"
    # The roots are part of the identity: two checkouts on one version append different code.
    return json.dumps([release, [str(root) for root in host_import_roots()]])


def env_key(packages: tuple[str, ...]) -> str:
    """sha256 of the normalized sorted requirements, this Python and this Synth Code."""
    material = {
        "requirements": sorted(_normalized(p) for p in packages),
        "python": [platform.python_version(), sys.implementation.cache_tag, sys.platform, platform.machine()],
        "synth_code": _synth_code_identity(),
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def default_env_cache() -> Path:
    """The per-user environment cache the pack backends already use (``~/.synth-code/plugins/envs``)."""
    return Path.home() / ".synth-code" / "plugins" / "envs"


def package_env(packages: tuple[str, ...], cache: Path) -> PackageEnv | None:
    """The environment a launch with ``packages`` runs under; None for the empty set."""
    if not packages:
        return None
    key = env_key(packages)
    return PackageEnv(key, tuple(sorted(_normalized(p) for p in packages)), cache / f"{_ENV_PREFIX}{key}")


def interpreter(packages: tuple[str, ...], cache: Path | None = None) -> Path:
    """The Python a launch with ``packages`` runs under (built later, by the worker)."""
    env = package_env(packages, cache if cache is not None else default_env_cache())
    if env is not None:
        return env.python
    return Path(sys.executable).absolute()


def builder() -> Builder:
    """The host's environment builder. Raises ValueError("script_env_unavailable")."""
    search = os.pathsep.join(_search_path())
    uv = shutil.which("uv", path=search)
    if uv:
        return Builder("uv", Path(uv))
    probe = subprocess.run([sys.executable, "-I", "-c", "import venv, ensurepip"],
                           env={"LC_ALL": "C"}, capture_output=True, check=False,
                           timeout=LIMITS.script_launch_env_install_seconds_max)
    if probe.returncode == 0:
        return Builder("venv", Path(sys.executable).absolute())
    raise ValueError("script_env_unavailable")


def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                continue
    return total


def _site_packages(env: Path) -> Path:
    sites = sorted((env / "lib").glob("python*/site-packages"))
    if len(sites) != 1:
        raise EnvInstallFailed("script_env_site_packages_missing", None)
    return sites[0]


def _tail(log: Path, secrets: list[str]) -> str | None:
    try:
        text = log.read_bytes()[-8 * LIMITS.script_launch_env_log_tail_chars:].decode("utf-8", "replace")
    except OSError:
        return None
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    text = " | ".join(line.strip() for line in text.strip().splitlines() if line.strip())
    limit = LIMITS.script_launch_env_log_tail_chars
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


def _run(argv: list[str], env: dict[str, str], log: Path) -> None:
    with log.open("ab") as stream:
        done = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                              timeout=LIMITS.script_launch_env_install_seconds_max, check=False)
    if done.returncode:
        raise EnvInstallFailed(f"{Path(argv[0]).name}_exit_{done.returncode}", None)


def _build(env: PackageEnv, tool: Builder, log: Path) -> None:
    base = str(Path(sys.executable).absolute())
    literal = {"LC_ALL": "C", "HOME": str(Path.home()), "PATH": os.pathsep.join(_search_path())}
    if tool.kind == "uv":
        uv_env = {**literal, "UV_PYTHON_DOWNLOADS": "never", "UV_NO_CONFIG": "1"}
        _run([str(tool.executable), "venv", "--quiet", "--python", base, str(env.root)], uv_env, log)
        _run([str(tool.executable), "pip", "install", "--python", str(env.python), "--only-binary", ":all:",
              *env.requirements], uv_env, log)
    else:
        _run([str(tool.executable), "-I", "-m", "venv", str(env.root)], literal, log)
        _run([str(env.python), "-I", "-m", "pip", "install", "--disable-pip-version-check", "--only-binary",
              ":all:", *env.requirements], literal, log)


def ensure_env(env: PackageEnv, tool: Builder, log: Path, *, secrets: list[str]) -> bool:
    """Build ``env`` once under its lock; True when this call built it. Raises EnvInstallFailed."""
    cache = env.root.parent
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    ready = env.root / _READY
    with (cache / f"{env.root.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if ready.is_file():
            return False
        if env.root.exists():
            # An interrupted build never becomes a ready environment.
            shutil.rmtree(env.root)
        try:
            _build(env, tool, log)
            site = _site_packages(env.root)
            # Appended after the environment's own site-packages: the script's pins win.
            (site / _PTH).write_text("".join(f"{root}\n" for root in host_import_roots()), encoding="utf-8")
            size = _tree_bytes(env.root)
            if size > LIMITS.script_launch_env_bytes_max:
                raise EnvInstallFailed("script_env_too_large", f"{size} bytes")
            staged = cache / f"{env.root.name}.ready.tmp"
            staged.write_text(json.dumps({"key": env.key, "requirements": list(env.requirements),
                                          "builder": tool.kind, "bytes": size}), encoding="utf-8")
            staged.replace(ready)
        except EnvInstallFailed as error:
            shutil.rmtree(env.root, ignore_errors=True)
            raise EnvInstallFailed(error.cause, error.detail or _tail(log, secrets)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            shutil.rmtree(env.root, ignore_errors=True)
            raise EnvInstallFailed(type(error).__name__, _tail(log, secrets)) from error
    return True


def command(confinement: Confinement, python: Path) -> list[str]:
    """The argv that runs ``confinement.script`` confined. Raises ValueError(SandboxUnavailable)."""
    prefix = Path(sys.base_prefix).resolve(strict=True)
    venv = Path(sys.prefix).resolve(strict=True)
    code = host_import_roots()
    # The sandbox binds the real environment directory. Resolve installer aliases
    # such as current/venv while preserving the interpreter's virtual environment.
    interpreter = python.parent.resolve() / python.name
    # Explicit package environments already append host roots via their .pth file.
    bootstrap_roots = code if confinement.env is None else ()
    entrypoint = [str(interpreter), "-I", "-B", "-c", _BOOTSTRAP, str(confinement.timeout_seconds),
                  str(LIMITS.script_launch_output_bytes_max), confinement.script,
                  *map(str, bootstrap_roots)]
    # The package environment, or (no packages) a path already readable.
    env = confinement.env if confinement.env is not None else venv
    if sys.platform == "darwin":
        profile = _MAC_PROFILE + (_MAC_NETWORK if confinement.network else "")
        params = {"python": prefix, "venv": venv, "code": code[0], "env": env,
                  "snapshot": confinement.snapshot, "glyph": confinement.glyph, "output": confinement.output}
        if len(code) > 1:
            profile = profile.replace('(subpath (param "code"))', '(subpath (param "code")) (subpath (param "code2"))')
            params["code2"] = code[1]
        defined = [arg for key, value in params.items() for arg in ("-D", f"{key}={value}")]
        return ["/usr/bin/sandbox-exec", *defined, "-p", profile, *entrypoint]
    if sys.platform == "linux":
        bwrap = Path("/usr/bin/bwrap")
        if not bwrap.exists():
            raise ValueError(SandboxUnavailable.BWRAP_MISSING.value)
        # No --clearenv: the caller's environment is already a literal dict, and --setenv would
        # put credential values on the command line.
        argv = [str(bwrap), "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
        if confinement.network:
            argv.extend(("--share-net", "--ro-bind-try", "/etc/resolv.conf", "/etc/resolv.conf",
                         "--ro-bind-try", "/etc/ssl", "/etc/ssl", "--ro-bind-try", "/etc/hosts", "/etc/hosts"))
        argv.extend(("--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"))
        system = ("/usr", "/bin", "/lib", "/lib64")
        for path in system:
            if Path(path).exists():
                argv.extend(("--ro-bind", path, path))
        for root in dict.fromkeys((prefix, venv, *code, env)):
            if not any(root.is_relative_to(path) for path in system):
                argv.extend(("--ro-bind", str(root), str(root)))
        argv.extend(("--ro-bind", str(confinement.snapshot), str(confinement.snapshot),
                     "--bind", str(confinement.glyph), str(confinement.glyph),
                     "--bind", str(confinement.output), str(confinement.output),
                     "--chdir", str(confinement.snapshot)))
        return [*argv, "--", *entrypoint]
    raise ValueError(SandboxUnavailable.PLATFORM.value)


class CommandPathCode(StrEnum):
    INVALID = "command_path_invalid"
    ESCAPES_WORKSPACE = "command_path_escapes_workspace"
    CWD_MISSING = "command_cwd_missing"
    WRITE_UNAVAILABLE = "command_write_path_unavailable"


class CommandPathRefused(ValueError):
    """A card path that is invalid or unavailable at launch."""

    def __init__(self, code: CommandPathCode, path: str) -> None:
        super().__init__(f"{code}: {path}")
        self.code = code
        self.path = path


@dataclass(frozen=True, slots=True)
class CommandConfinement:
    """Where one approved command runs: all paths are resolved real paths."""

    workspace: Path
    cwd: Path
    writes: tuple[Path, ...]
    tmp: Path
    home: Path
    network: bool


def command_path(workspace: Path, relative: str) -> Path:
    """The real path of a workspace-relative card path; refuses any symlink that leaves the workspace.

    Missing tails are allowed (``mkdir -p out`` creates ``out``): the deepest existing ancestor is
    resolved and must sit inside the real workspace, and the missing parts are appended lexically.
    """
    real = workspace.resolve(strict=True)
    parts = [part for part in relative.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise CommandPathRefused(CommandPathCode.INVALID, relative)
    current = real
    for index, part in enumerate(parts):
        candidate = current / part
        if not os.path.lexists(candidate):
            return current.joinpath(*parts[index:])
        try:
            current = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise CommandPathRefused(CommandPathCode.INVALID, relative) from error
        if not current.is_relative_to(real):
            raise CommandPathRefused(CommandPathCode.ESCAPES_WORKSPACE, relative)
    return current


def command_confinement(workspace: Path, cwd: str, writes: list[str], tmp: Path, home: Path,
                        network: bool) -> CommandConfinement:
    """Resolve a card's cwd and writes. Raises CommandPathRefused."""
    real = workspace.resolve(strict=True)
    directory = real if cwd in ("", ".") else command_path(real, cwd)
    if not directory.is_dir():
        raise CommandPathRefused(CommandPathCode.CWD_MISSING, cwd)
    return CommandConfinement(real, directory, tuple(command_path(real, path) for path in writes),
                              tmp.resolve(strict=True), home.resolve(), network)


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@contextmanager
def _walk_directory(root: int, parts: Sequence[str], *, create: bool) -> Iterator[int]:
    descriptor = os.dup(root)
    try:
        for part in parts:
            if create:
                # The next open verifies the type even when this name already exists.
                with suppress(FileExistsError):
                    os.mkdir(part, dir_fd=descriptor)
            parent = descriptor
            descriptor = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent)
            os.close(parent)
        yield descriptor
    finally:
        os.close(descriptor)


def _prepare_bind_source(parent: int, relative: Path) -> None:
    # Bubblewrap needs an existing bind source. Keep a regular file when the card
    # already names one. Missing paths denote directories, as in the original launcher.
    with suppress(FileExistsError):
        os.mkdir(relative.name, dir_fd=parent)
    mode = os.stat(relative.name, dir_fd=parent, follow_symlinks=False).st_mode
    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        raise CommandPathRefused(CommandPathCode.INVALID, str(relative))


def prepare_command_writes(confinement: CommandConfinement, *, bind: bool) -> None:
    """Prepare only the approved parents and paths needed for write mounts."""
    if not confinement.writes:
        return
    try:
        root = os.open("/", _DIRECTORY_FLAGS)
    except OSError as error:
        raise CommandPathRefused(CommandPathCode.WRITE_UNAVAILABLE, ".") from error
    relative = Path(".")
    try:
        # Reopen the canonical workspace without following symlinks in any component.
        with _walk_directory(root, confinement.workspace.parts[1:], create=False) as workspace:
            for path in confinement.writes:
                relative = path.relative_to(confinement.workspace)
                if not relative.parts:
                    raise CommandPathRefused(CommandPathCode.INVALID, str(relative))
                with _walk_directory(workspace, relative.parts[:-1], create=True) as parent:
                    if bind:
                        _prepare_bind_source(parent, relative)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise CommandPathRefused(CommandPathCode.INVALID, str(relative)) from error
        raise CommandPathRefused(CommandPathCode.WRITE_UNAVAILABLE, str(relative)) from error
    finally:
        os.close(root)


def _command_mac(confinement: CommandConfinement, program: list[str]) -> list[str]:
    params: dict[str, Path] = {"tmp": confinement.tmp}
    params.update({f"w{i}": path for i, path in enumerate(confinement.writes)})
    credentials = [confinement.home / relative for relative in COMMAND_CREDENTIAL_PATHS]
    params.update({f"c{i}": path for i, path in enumerate(credentials)})
    denied = " ".join(f'(subpath (param "c{i}"))' for i in range(len(credentials)))
    writable = " ".join(f'(subpath (param "w{i}"))' for i in range(len(confinement.writes)))
    profile = (_COMMAND_MAC_PROFILE
               + f"(deny file-read* {denied})\n"
               # The job's temp dir and the card's writes stay readable even under a denied home path.
               + f'(allow file-read* (subpath (param "tmp")) {writable})\n'
               + f'(allow file-write* (subpath (param "tmp")) {writable} (literal "/dev/null")'
               + ' (literal "/dev/tty") (regex #"^/dev/fd/"))\n'
               + (_COMMAND_MAC_NETWORK if confinement.network else ""))
    defined = [arg for key, value in params.items() for arg in ("-D", f"{key}={value}")]
    return ["/usr/bin/sandbox-exec", *defined, "-p", profile, *program]


def _command_linux(confinement: CommandConfinement, program: list[str]) -> list[str]:
    bwrap = Path("/usr/bin/bwrap")
    if not bwrap.exists():
        raise ValueError(SandboxUnavailable.BWRAP_MISSING.value)
    argv = [str(bwrap), "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
    if confinement.network:
        argv.append("--share-net")
    # Everything read-only, then the credential locations hidden, then the card's writes bound.
    argv.extend(("--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"))
    system_tmp = Path("/tmp")
    if system_tmp in confinement.workspace.parents:
        # The private tmp mount masks host files, including temporary git worktrees.
        workspace = str(confinement.workspace)
        argv.extend(("--ro-bind", workspace, workspace))
    for relative in COMMAND_CREDENTIAL_PATHS:
        hidden = confinement.home / relative
        if hidden.is_dir():
            argv.extend(("--tmpfs", str(hidden)))
        elif hidden.exists():
            argv.extend(("--ro-bind", "/dev/null", str(hidden)))
    for path in (confinement.tmp, *confinement.writes):
        argv.extend(("--bind", str(path), str(path)))
    return [*argv, "--chdir", str(confinement.cwd), "--", *program]


def command_run_argv(confinement: CommandConfinement, program: list[str]) -> list[str]:
    """The argv that runs ``program`` under the command profile. Raises ValueError(SandboxUnavailable).

    On Linux every write path must exist first (bwrap binds existing paths); the launcher creates
    missing ones as directories. On macOS the seatbelt rule covers a path that does not exist yet.
    """
    if sys.platform == "darwin":
        return _command_mac(confinement, program)
    if sys.platform == "linux":
        return _command_linux(confinement, program)
    raise ValueError(SandboxUnavailable.PLATFORM.value)
