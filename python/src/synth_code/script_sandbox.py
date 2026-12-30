"""The confined command a launched script runs under, and its package environment (SYN-6629).

macOS runs the script under ``/usr/bin/sandbox-exec`` with a deny-default profile; Linux under
``/usr/bin/bwrap --unshare-all``. Either way the script reads only the system libraries, the
interpreter, Synth Code's own code (so ``synth_code.glyph_progress`` and ``synth_glyph`` import),
its package environment when it named packages, its snapshot, its Glyph directory and its output
directory; it writes only the Glyph and output directories. Network is denied unless the owner
approved ``network: true``. The confined command receives the caller's literal environment dict.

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
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

from . import (
    bubblewrap,
    bubblewrap_filter,
    command_reach,
    off_limits,
    private_notes,
    project_git,
    project_rules,
)
from .bubblewrap import SandboxRefused, SandboxUnavailable
from .credential_files import (
    CredentialHomes,
    credential_directory,
    credential_file,
    credential_homes,
    seatbelt_directory_rules,
    seatbelt_file_rules,
    seatbelt_rename_rules,
)
from .credential_links import with_links
from .extra_folder import ExtraFolder
from .known_notebooks import NotebookPlaces, known_stores, notebook_places, owner_folders
from .limits import LIMITS
from .off_limits import OffLimits, OffLimitsUnreadable
from .plugin_envs import plugin_envs_root
from .seatbelt import CONFINED_PROGRAM, HOMEBREW_LIBRARIES, OWN_SIGNALS, OWN_TERMINALS

if TYPE_CHECKING:
    from types import ModuleType

    from .egress_door import Door


def _notebook_grants() -> ModuleType | None:
    package = __package__ or "synth_code"
    if find_spec(f"{package}.notebook_grants") is None:
        return None
    from . import notebook_grants

    return notebook_grants

__all__ = (
    "Builder",
    "CommandConfinement",
    "CommandPathCode",
    "CommandPathRefused",
    "Confinement",
    "EnvInstallFailed",
    "PackageEnv",
    "SandboxRefused",
    "SandboxUnavailable",
    "Surface",
    "builder",
    "command",
    "command_confinement",
    "command_mounts",
    "command_path",
    "command_run_argv",
    "command_search_path",
    "default_env_cache",
    "ensure_env",
    "host_import_roots",
    "interpreter",
    "package_env",
    "prepare_command_writes",
    "reach_mounts",
    "requirement_refusal",
    "runtime_state",
    "shown_folders",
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
# Approved credentials arrive on standard input (`credential_pipe`), so the environment the process
# started with, which other programs can read, never holds them. The script finds them in os.environ.
_BOOTSTRAP = """import json, os, resource, runpy, sys
cpu, fsize = int(sys.argv[1]), int(sys.argv[2])
resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
script, *roots = sys.argv[3:]
sys.argv = [script]
sys.path[0:0] = [".", *roots]
os.environ.update(json.loads(sys.stdin.buffer.read() or b"{}"))
empty = os.open(os.devnull, os.O_RDONLY)
os.dup2(empty, 0)
os.close(empty)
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
# Where MacTeX puts `pdflatex` and `latexmk`; nothing links them into a system directory.
_MACTEX_BIN = "/Library/TeX/texbin"


# SYN-6712 `command_run`: an owner-approved shell command reads anything except the user's
# credential locations, writes only the card's paths and its private temp directory, may exec
# binaries anywhere, and has no network unless the card says `on`, or `listed` for the listed sites.
_COMMAND_MAC_PROFILE = CONFINED_PROGRAM + """(allow mach-lookup
  (global-name "com.apple.CoreServices.coreservicesd") (global-name "com.apple.coreservices.launchservicesd"))
"""
# Outbound IP and name resolution only, as for scripts: no Unix-domain sockets (agent.sock, Docker's).
_COMMAND_MAC_NETWORK = """(allow network-outbound (remote ip) (literal "/private/var/run/mDNSResponder"))
(allow system-socket)
(allow mach-lookup (global-name "com.apple.dnssd.service") (global-name "com.apple.SystemConfiguration.configd")
  (global-name "com.apple.trustd") (global-name "com.apple.trustd.agent"))
"""
# Only the proxy of this command (`egress_door`): no name resolution and no other port. The system's certificate
# service stays closed, because it fetches addresses that a certificate names, and so would be a second way out.
_COMMAND_MAC_WAY_OUT = """(allow network-outbound (remote ip "localhost:{port}"))
(allow system-socket)
"""
# What a command may read of its own workspace's state: the outputs of its jobs.
_JOB_OUTPUTS = "research-effects"


def runtime_state(home: Path, environ: Mapping[str, str]) -> tuple[Path, ...]:
    """Where the runtimes keep every workspace's journal and their sockets. Whoever connects to a
    runtime's socket acts as the owner, so no confined process reaches one.
    """
    states = environ.get("XDG_STATE_HOME")
    places = [(Path(states).expanduser() if states else home / ".local" / "state") / "synth-code"]
    if moved := environ.get("SYNTH_CODE_STATE_DIR"):
        places.append(Path(moved).expanduser())
    return tuple(dict.fromkeys(Path(os.path.abspath(place)).resolve() for place in places))


def _private_state(home: Path, environ: Mapping[str, str], state: Path | None) -> tuple[Path, ...]:
    """What a command never reads of Synth Code: its settings, every runtime's state and STATE, the
    state of the command's own workspace. Credentials are a separate, shared list: `credential_files`.
    """
    settings = [home / ".synth-code"]
    if moved := environ.get("SYNTH_CODE_HOME"):
        settings.append(Path(moved).expanduser())
    own = [] if state is None else [state]
    return tuple(dict.fromkeys((*(Path(os.path.abspath(place)).resolve() for place in (*settings, *own)),
                                *runtime_state(home, environ))))


def _search_path() -> tuple[str, ...]:
    """The user's tool directories (uv's standalone installer, cargo, Lean's elan), then the system's and MacTeX's."""
    home = Path.home()
    return (*(str(home / tools / "bin") for tools in (".local", ".cargo", ".elan")), *_SYSTEM_BIN, _MACTEX_BIN)


def command_search_path() -> tuple[str, ...]:
    """The PATH an approved command runs with: the user's tool directories, then the system's."""
    return _search_path()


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
    """Use the same environment cache root as the installed pack backends."""
    return plugin_envs_root()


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
    """The argv that runs ``confinement.script`` confined. Raises SandboxRefused."""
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
        profile = _MAC_PROFILE + HOMEBREW_LIBRARIES + (_MAC_NETWORK if confinement.network else "")
        params = {"python": prefix, "venv": venv, "code": code[0], "env": env,
                  "snapshot": confinement.snapshot, "glyph": confinement.glyph, "output": confinement.output}
        if len(code) > 1:
            profile = profile.replace('(subpath (param "code"))', '(subpath (param "code")) (subpath (param "code2"))')
            params["code2"] = code[1]
        defined = [arg for key, value in params.items() for arg in ("-D", f"{key}={value}")]
        return ["/usr/bin/sandbox-exec", *defined, "-p", profile, *entrypoint]
    if sys.platform == "linux":
        # No --clearenv: the caller's environment is already a literal dict, and --setenv would
        # put credential values on the command line.
        argv = [bubblewrap.require(), "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
        if confinement.network:
            argv.extend(("--share-net", "--ro-bind-try", "/etc/resolv.conf", "/etc/resolv.conf",
                         "--ro-bind-try", "/etc/ssl", "/etc/ssl", "--ro-bind-try", "/etc/hosts", "/etc/hosts",
                         "--ro-bind-try", "/etc/pki/tls", "/etc/pki/tls",
                         "--ro-bind-try", "/etc/pki/ca-trust", "/etc/pki/ca-trust",
                         "--ro-bind-try", "/etc/ca-certificates", "/etc/ca-certificates"))
        argv.extend(("--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"))
        system = ("/usr", "/bin", "/lib", "/lib64")
        for path in system:
            if Path(path).exists():
                argv.extend(("--ro-bind", path, path))
        for root in dict.fromkeys((prefix, venv, *code, env)):
            if not any(root.is_relative_to(path) for path in system):
                argv.extend(("--ro-bind", str(root), str(root)))
        for target in command_reach.linked_prefixes(interpreter):
            if target.is_dir() and not any(target.is_relative_to(path) for path in system):
                argv.extend(("--ro-bind", str(target.resolve()), str(target)))
        argv.extend(("--ro-bind", str(confinement.snapshot), str(confinement.snapshot),
                     "--bind", str(confinement.glyph), str(confinement.glyph),
                     "--bind", str(confinement.output), str(confinement.output),
                     "--chdir", str(confinement.snapshot)))
        return bubblewrap_filter.closed([*argv, "--", *entrypoint])
    raise SandboxRefused(SandboxUnavailable.PLATFORM)


class CommandPathCode(StrEnum):
    INVALID = "command_path_invalid"
    ESCAPES_WORKSPACE = "command_path_escapes_workspace"
    CWD_MISSING = "command_cwd_missing"
    WRITE_UNAVAILABLE = "command_write_path_unavailable"
    # The person's extra folder was taken back or exchanged, or the path in it holds a credential.
    FOLDER_UNAVAILABLE = "command_folder_unavailable"
    # CODEX_HOME or a similar variable names the home folder or one above it.
    CREDENTIAL_HOME_TOO_WIDE = "command_credential_home_too_wide"
    # The project, the folder it starts in, a write or a shown read touches a folder the person closed.
    OFF_LIMITS = "command_off_limits"
    OFF_LIMITS_UNREADABLE = "command_off_limits_list_unreadable"
    # The person's rule for the project gives no command the network, or the rules say nothing.
    NETWORK_CLOSED = "command_network_closed"
    RULES_UNREADABLE = "command_project_rules_unreadable"


class CommandPathRefused(ValueError):
    """A card path that is invalid or unavailable at launch."""

    def __init__(self, code: CommandPathCode, path: str) -> None:
        super().__init__(f"{code}: {path}")
        self.code = code
        self.path = path


@dataclass(frozen=True, slots=True)
class Surface:
    """What one approved panel program shares with its panel: a socket and a frame file, or one local port.

    On a Mac the program connects to SOCKET. On Linux the supervisor does, and hands it the connection.
    """

    socket: Path | None = None
    frame: Path | None = None
    port: int | None = None


@dataclass(frozen=True, slots=True)
class CommandConfinement:
    """Where one approved command runs: all paths are resolved real paths."""

    workspace: Path
    cwd: Path
    writes: tuple[Path, ...]
    tmp: Path
    home: Path
    network: bool
    credentials: CredentialHomes
    private: tuple[Path, ...]
    outputs: Path | None
    notebooks: NotebookPlaces
    surface: Surface = Surface()
    grant_roots: tuple[Path, ...] = ()
    extra: ExtraFolder | None = None
    # Set for a command of a turn a Manager message started, and when the person closed what lies outside
    # the project (``command_reach``). The note tells the program which of the two it is.
    project_only: bool = False
    note: str = command_reach.NOTE
    # The project's own git folders outside it, to read, when the person closed what lies outside.
    git: tuple[Path, ...] = ()
    off_limits: OffLimits = off_limits.NONE
    # The parts of off-limits folders that the person allowed this one command to read.
    off_limits_reads: tuple[Path, ...] = ()
    # The proxy of a command that reaches listed sites only; NETWORK is False then.
    way_out: Door | None = None


def command_path(workspace: Path, relative: str) -> Path:
    """The real path of a workspace-relative card path; refuses any symlink that leaves the workspace
    unless it traverses a single owner-approved Read + Write grant under ``links/<alias>``.

    Missing tails are allowed (``mkdir -p out`` creates ``out``): the deepest existing ancestor is
    resolved and must sit inside the active boundary (the real workspace, or the verified ``rw``
    grant root after crossing ``links/<alias>``), and the missing parts are appended lexically.
    """
    real = workspace.resolve(strict=True)
    if relative.startswith("/") or "\\" in relative or "\x00" in relative:
        raise CommandPathRefused(CommandPathCode.INVALID, relative)
    parts = [part for part in relative.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise CommandPathRefused(CommandPathCode.INVALID, relative)
    boundary = real
    current = real
    used_grant = False
    rw_grants: dict[str, Path] | None = None
    for index, part in enumerate(parts):
        candidate = current / part
        if not os.path.lexists(candidate):
            return current.joinpath(*parts[index:])
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise CommandPathRefused(CommandPathCode.INVALID, relative) from error
        if not resolved.is_relative_to(boundary):
            grants_mod = _notebook_grants()
            if (
                grants_mod is not None
                and not used_grant
                and index == 1
                and parts[0] == grants_mod.LINKS_DIRNAME
                and current == real / grants_mod.LINKS_DIRNAME
                and candidate.is_symlink()
            ):
                if rw_grants is None:
                    rw_grants = grants_mod.writable_grant_map(real)
                granted_root = rw_grants.get(part)
                if granted_root is not None and resolved == granted_root:
                    boundary = granted_root
                    used_grant = True
                    current = resolved
                    continue
            raise CommandPathRefused(CommandPathCode.ESCAPES_WORKSPACE, relative)
        current = resolved
    return current


def _card_path(workspace: Path, extra: ExtraFolder | None, path: str, credentials: CredentialHomes) -> Path:
    """The real path of a card path in the workspace, or, when it is absolute, in the person's extra folder."""
    if not path.startswith("/"):
        return command_path(workspace, path)
    if extra is None or not extra.unchanged() or (rest := extra.below(path)) is None:
        raise CommandPathRefused(CommandPathCode.FOLDER_UNAVAILABLE, path)
    found = command_path(extra.path, rest) if rest else extra.path
    if credential_file(str(found), credentials):
        raise CommandPathRefused(CommandPathCode.FOLDER_UNAVAILABLE, path)
    return found


def command_confinement(workspace: Path, cwd: str, writes: list[str], tmp: Path, home: Path, network: bool, *,
                        environ: Mapping[str, str] | None = None, state: Path | None = None,
                        extra: ExtraFolder | None = None, project_only: bool = False,
                        off_limits_reads: Sequence[str] = ()) -> CommandConfinement:
    """Resolve a card's cwd and writes. ENVIRON says where credentials were moved to (default: this
    process's), STATE is the runtime state of the workspace, EXTRA the one folder outside the
    workspace that the person gave this run. OFF_LIMITS_READS are the parts of off-limits folders that
    the person allowed on this card. Raises CommandPathRefused.
    """
    variables = os.environ if environ is None else environ
    real = workspace.resolve(strict=True)
    owner = home.resolve()
    credentials = credential_homes(owner, variables)
    try:
        rules = project_rules.rules_of(real, owner, variables)
    except project_rules.RulesUnreadable as error:
        raise CommandPathRefused(CommandPathCode.RULES_UNREADABLE, ".") from error
    if network and rules.network is project_rules.Network.NONE:
        raise CommandPathRefused(CommandPathCode.NETWORK_CLOSED, ".")
    if rules.project_only:
        extra = None  # It lies outside the project.
    directory = real if cwd in ("", ".") else _card_path(real, extra, cwd, credentials)
    if not directory.is_dir():
        raise CommandPathRefused(CommandPathCode.CWD_MISSING, cwd)
    for place, _ in credentials.directories:
        if owner.is_relative_to(place):
            raise CommandPathRefused(CommandPathCode.CREDENTIAL_HOME_TOO_WIDE, str(place))
    grants_mod = _notebook_grants()
    grant_roots = () if (rules.project_only or grants_mod is None) else tuple(grants_mod.writable_grant_roots(real))
    targets = tuple(_card_path(real, extra, path, credentials) for path in writes)
    closed, opened = _off_limits(real, owner, variables, (real, directory, *targets), off_limits_reads,
                                 within=real if rules.project_only else None)
    return CommandConfinement(real, directory, targets,
                              tmp.resolve(strict=True), owner, network, credentials,
                              _private_state(owner, variables, state),
                              None if state is None else state.resolve() / _JOB_OUTPUTS,
                              notebook_places(owner, variables), grant_roots=grant_roots, extra=extra,
                              project_only=project_only or rules.project_only,
                              note=command_reach.OWNER_NOTE if rules.project_only else command_reach.NOTE,
                              git=project_git.outside_folders(real) if rules.project_only else (),
                              off_limits=closed, off_limits_reads=opened)


def _off_limits(project: Path, home: Path, environ: Mapping[str, str], used: Iterable[Path],
                reads: Sequence[str], *, within: Path | None) -> tuple[OffLimits, tuple[Path, ...]]:
    """The person's closed folders, and the READS that the card opens. Refuses a card that USES a closed one.
    With WITHIN, everything outside that folder is closed as well."""
    try:
        closed = OffLimits.of_person(home, environ, project)
    except OffLimitsUnreadable as error:
        raise CommandPathRefused(CommandPathCode.OFF_LIMITS_UNREADABLE, ".") from error
    if (inside := next((path for path in used if closed.holding(path) is not None), None)) is not None:
        raise CommandPathRefused(CommandPathCode.OFF_LIMITS, str(inside))
    opened = tuple(Path(path) for path in reads)
    for path in opened:
        # The card shows real paths: one that leads elsewhere now is not what the person allowed.
        if closed.by_label(path) or not path.is_absolute() or path.resolve() != path or not path.exists() or not (
                closed.holding(path) is not None or (within is not None and not path.is_relative_to(within))):
            raise CommandPathRefused(CommandPathCode.OFF_LIMITS, str(path))
    return closed, opened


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
    extra = confinement.extra
    try:
        places = (confinement.workspace, *(() if extra is None else (extra.path,)), *confinement.grant_roots)
        handled: set[Path] = set()
        for place in places:
            inside = [path for path in confinement.writes if path not in handled and path.is_relative_to(place)]
            if not inside:
                continue
            handled.update(inside)
            # Reopen the canonical folder without following symlinks in any component.
            with _walk_directory(root, place.parts[1:], create=False) as opened:
                if extra is not None and place == extra.path and not extra.is_open_at(opened):
                    raise CommandPathRefused(CommandPathCode.FOLDER_UNAVAILABLE, str(place))
                for path in inside:
                    relative = path.relative_to(place)
                    if not relative.parts:
                        if place in confinement.grant_roots:
                            continue
                        raise CommandPathRefused(CommandPathCode.INVALID, str(relative))
                    with _walk_directory(opened, relative.parts[:-1], create=True) as parent:
                        if bind:
                            _prepare_bind_source(parent, relative)
        for path in confinement.writes:
            if path not in handled:
                raise CommandPathRefused(CommandPathCode.ESCAPES_WORKSPACE, str(path))
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise CommandPathRefused(CommandPathCode.INVALID, str(relative)) from error
        raise CommandPathRefused(CommandPathCode.WRITE_UNAVAILABLE, str(relative)) from error
    finally:
        os.close(root)


def _opened(confinement: CommandConfinement) -> tuple[Path, ...]:
    """Card paths inside a closed directory: naming one opens it. One that only contains a closed
    directory opens nothing.
    """
    return tuple(path for path in confinement.writes
                 if credential_directory(path, confinement.credentials)
                 or any(path.is_relative_to(place) for place in confinement.private))


def _surface_mac(surface: Surface, params: dict[str, Path]) -> str:
    """The frame file exists already: a program changes its bytes, and cannot replace it by a link."""
    rules = ""
    if surface.socket is not None:
        params["socket"] = surface.socket.resolve()
        rules += '(allow network-outbound (literal (param "socket")))\n'
    if surface.frame is not None:
        params["frame"] = surface.frame.resolve()
        params["frames"] = params["frame"].parent
        rules += ('(allow file-read* (literal (param "frame")) (literal (param "frames")))\n'
                  '(allow file-write-data file-write-mode (literal (param "frame")))\n'
                  '(allow file-write-mode (literal (param "frames")))\n')
    if surface.port is not None:
        local = f'(local ip "localhost:{surface.port}")'
        rules += (f"(allow network-bind {local})\n(allow network-inbound {local})\n"
                  f'(allow network-outbound (remote ip "localhost:{surface.port}"))\n')
    return rules


def _command_mac(confinement: CommandConfinement, program: list[str]) -> list[str]:
    credentials = with_links(confinement.credentials, confinement.home, confinement.workspace)
    if confinement.extra is not None:
        credentials = with_links(credentials, confinement.home, confinement.extra.path)
    params: dict[str, Path] = {"tmp": confinement.tmp}
    params.update({f"w{i}": path for i, path in enumerate(confinement.writes)})
    params.update({f"s{i}": path for i, path in enumerate(confinement.private)})
    owners = owner_folders(confinement.notebooks, confinement.private, confinement.workspace, confinement.home)
    params.update({f"n{i}": path for i, path in enumerate(owners)})
    above = dict.fromkeys(path for place in (*confinement.private, *owners) for path in place.parents
                          if any(path.is_relative_to(write) for write in confinement.writes))
    params.update({f"a{i}": path for i, path in enumerate(above)})
    if confinement.outputs is not None:
        params["outputs"] = confinement.outputs
    names = {path: f'(param "w{i}")' for i, path in enumerate(confinement.writes)}
    writable = " ".join(f"(subpath {name})" for name in names.values())
    state = " ".join(f'(subpath (param "s{i}"))' for i in range(len(confinement.private)))
    inside = [names[path] for path in _opened(confinement)]
    opened = " ".join(f"(subpath {name})" for name in inside)
    named = [name for path, name in names.items() if credential_file(str(path), credentials)]
    surface = _surface_mac(confinement.surface, params)
    closed, opens = f"{seatbelt_directory_rules(credentials)}(deny file-read* {state})\n", ""
    if confinement.outputs is not None:
        opens = '(allow file-read* (subpath (param "outputs")))\n'
    if confinement.project_only:
        closed, opens = command_reach.mac_closed(closed), command_reach.mac_opened(opens)
    profile = (_COMMAND_MAC_PROFILE
               + OWN_SIGNALS
               + (command_reach.mac_rules(confinement.workspace, confinement.home, confinement.outputs, params,
                                          (*confinement.off_limits_reads, *confinement.git))
                  if confinement.project_only else "")
               + closed
               + opens
               + "".join(f"(allow file-read* (subpath {name}))\n" for name in inside)
               + seatbelt_file_rules(credentials)
               # A credential file is readable only when the card names that file, or the job made it in its temp.
               + "".join(f"(allow file-read* file-read-data file-read-xattr (literal {name}))\n" for name in named)
               + '(allow file-read* file-read-data file-read-xattr (subpath (param "tmp")))\n'
               + (f"(allow file-write* {writable})\n" if writable else "")
               # The card's folder may contain a closed one. That one stays closed, and nothing above it gets another name.
               + f"(deny file-write* {state})\n"
               + "".join(f'(deny file-write-unlink (literal (param "a{i}")))\n' for i in range(len(above)))
               + f'(allow file-write* (subpath (param "tmp")) {opened} (literal "/dev/null") (regex #"^/dev/fd/"))\n'
               + seatbelt_rename_rules(credentials)
               + "".join(f"(allow file-write-unlink (subpath {name}))\n" for name in (*inside, *named))
               + '(allow file-write-unlink (subpath (param "tmp")))\n'
               + OWN_TERMINALS
               + (_COMMAND_MAC_NETWORK if confinement.network else "")
               + ("" if confinement.way_out is None else _COMMAND_MAC_WAY_OUT.format(port=confinement.way_out.port))
               + surface
               + private_notes.seatbelt_rules([f"n{i}" for i in range(len(owners))])
               + confinement.off_limits.seatbelt_rules(params, writes=confinement.writes, opened=confinement.off_limits_reads))
    defined = [arg for key, value in params.items() for arg in ("-D", f"{key}={value}")]
    return ["/usr/bin/sandbox-exec", *defined, "-p", profile, *program]


def _bind(paths: Iterable[Path]) -> list[str]:
    return [part for path in paths for part in ("--bind", str(path), str(path))]


def _command_linux(confinement: CommandConfinement, program: list[str], rules: bytes | None = bubblewrap_filter.CLOSED) -> list[str]:
    """With the filter RULES a command makes no Unix socket, so no socket of the host is closed by name. Closing one by
    name stops the start when its program removes it meanwhile; only a machine without a filter does that."""
    argv = [bubblewrap.require(), "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
    if confinement.network:
        argv.append("--share-net")
    argv.extend(command_mounts(confinement, program, sockets=bubblewrap.SOCKET_TABLE if rules is None else None))
    argv.extend(("--chdir", str(confinement.cwd), "--", *program))
    return bubblewrap_filter.closed(argv, rules)


def shown_folders(confinement: CommandConfinement) -> tuple[Path, ...]:
    """The folders that the command sees even when they lie in a hidden place, such as a temporary one."""
    return (confinement.workspace, *(() if confinement.extra is None else (confinement.extra.path,)))


def _reach(confinement: CommandConfinement) -> command_reach.LinuxReach | None:
    if not confinement.project_only:
        return None
    return command_reach.linux_reach(confinement.workspace, confinement.home, shown=(*confinement.off_limits_reads, *confinement.git))


def reach_mounts(confinement: CommandConfinement) -> list[str]:
    """The part of :func:`command_mounts` that makes a command see less of a Linux disk."""
    reach = _reach(confinement) if sys.platform == "linux" else None
    return [] if reach is None else reach.mounts()


def command_mounts(confinement: CommandConfinement, program: Sequence[str] = (), *,
                   sockets: Path | None = bubblewrap.SOCKET_TABLE) -> list[str]:
    """What an approved command sees on Linux. A later mount covers an earlier one, so the order is the rule:
    the disk, the card's writes, everything closed, then only what a card or the job itself opens again.
    Notebook stores come last: no card opens one. Raises SandboxRefused and CredentialScanLimit.
    """
    extra = () if confinement.extra is None else (confinement.extra.path,)
    opened = confinement.off_limits_reads
    visible = (*shown_folders(confinement), *confinement.grant_roots)
    closed = bubblewrap.hidden(
        confinement.home, confinement.workspace, confinement.credentials, confinement.writes, *extra,
        *(path for path in opened if path.is_dir()))
    private = confinement.private
    grant_stores = tuple(
        store for grant in confinement.grant_roots
        for name in private_notes.STORES
        if (store := grant / name).is_dir() and not store.is_symlink()
    )
    stores = list(dict.fromkeys((*closed.stores, *grant_stores, *known_stores(
        confinement.notebooks, private, confinement.workspace, confinement.cwd, confinement.home, program))))
    if (reach := _reach(confinement)) is not None:
        closed, private, stores = closed.only(reach.leaves), tuple(filter(reach.leaves, private)), list(
            filter(reach.leaves, stores))
    there = confinement.off_limits.leaves(opened)
    closed, stores = closed.only(there), list(filter(there, stores))
    if len(stores) + len(closed.files) + len(closed.directories) > LIMITS.command_credential_hidden_max:
        raise bubblewrap.CredentialScanLimit
    argv = [*bubblewrap.host_view(visible, network=confinement.network, table=sockets, reach=[] if reach is None else reach.mounts()),
            *_bind(confinement.writes), *confinement.off_limits.bubblewrap_masks(opened), *closed.masks()]
    for place in private:
        if place.is_dir():
            argv.extend(("--tmpfs", str(place)))
    if confinement.outputs is not None and confinement.outputs.is_dir():
        argv.extend(("--ro-bind", str(confinement.outputs), str(confinement.outputs)))
    shared = () if confinement.surface.frame is None else (confinement.surface.frame,)
    return [*argv, *_bind((*_opened(confinement), confinement.tmp)), *closed.closed_files(confinement.writes),
            *_bind(shared), *private_notes.bubblewrap_masks(stores)]


def command_run_argv(confinement: CommandConfinement, program: list[str]) -> list[str]:
    """The argv that runs ``program`` under the command profile. Raises SandboxRefused.

    On Linux every write path must exist first (bwrap binds existing paths); the launcher creates
    missing ones as directories. On macOS the seatbelt rule covers a path that does not exist yet.
    """
    if confinement.project_only:
        program = command_reach.noted(program, confinement.note)
    if confinement.way_out is not None:
        program = confinement.way_out.started(program)
    if sys.platform == "darwin":
        return _command_mac(confinement, program)
    if sys.platform == "linux":
        return _command_linux(confinement, program)
    raise SandboxRefused(SandboxUnavailable.PLATFORM)
