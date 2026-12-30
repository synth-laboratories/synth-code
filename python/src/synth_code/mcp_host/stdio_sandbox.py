"""Least-privilege environment and OS sandbox wrapper for stdio MCP servers (MCP_PLAN.md §5 P4)."""

from __future__ import annotations

import fnmatch
import os
import re
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from .. import bubblewrap, bubblewrap_filter, command_reach
from ..credential_files import (
    CredentialHomes,
    credential_directory,
    credential_homes,
    seatbelt_directory_rules,
    seatbelt_file_rules,
    seatbelt_rename_rules,
)
from ..credential_links import CredentialScanLimit, with_links
from ..limits import LIMITS
from ..memory_paths import HOME_ENV
from ..off_limits import NONE, OffLimits, OffLimitsUnreadable
from ..program_env import BASE_ENV_KEYS, named_env
from ..project_rules import RulesUnreadable, rules_of
from ..rex_protocol import OSC7577_TOKEN_ENV
from ..script_sandbox import runtime_state
from ..seatbelt import CONFINED_PROGRAM, OWN_SIGNALS, OWN_TERMINALS
from .refusal import Code, McpRefusal, Stage
from .registry import Home, OpenFiles

__all__ = [
    "BASE_ENV_KEYS",
    "build_env",
    "server_mounts",
    "validate_argv",
    "validate_env_map",
    "validate_writes",
    "wrap_command",
]

_ENV_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

_WRITES_MAX: Final = 16
# After the folders a server may change, because the last rule that matches wins.
_MAC_CLOSED: Final = """(deny file-read* file-write* (subpath (param "mcp_creds")))
(deny file-read* file-write* (subpath (param "codex_home")))
(deny file-read* file-write* (subpath (param "synth_cfg")))
"""


def validate_argv(argv: tuple[str, ...]) -> tuple[str, ...]:
    if not argv:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, "stdio server requires a non-empty argv")
    if len(argv) > LIMITS.mcp_stdio_argv_max:
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.REGISTRY,
            f"stdio argv exceeds mcp_stdio_argv_max ({LIMITS.mcp_stdio_argv_max})",
        )
    for index, item in enumerate(argv):
        if not isinstance(item, str) or "\x00" in item:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"stdio argv[{index}] must be a NUL-free string")
    if not argv[0].strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, "stdio executable argv[0] cannot be empty")
    return argv


_FORBIDDEN_ENV_NAMES: frozenset[str] = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_DEBUG", "LD_DYNAMIC_WEAK",
    "BASH_ENV", "ENV", "CDPATH", "IFS", "SHELLOPTS", "BASHOPTS",
    "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS",
    "GIT_SSH_COMMAND", "GIT_SSH", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_GLOBAL",
    "GIT_EXEC_PATH", "GIT_TEMPLATE_DIR", "GIT_EXTERNAL_DIFF",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "CURL_HOME", "NETRC", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    OSC7577_TOKEN_ENV,
})
_FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = ("DYLD_", "LD_", "PYTHON")


def _is_forbidden_env_name(name: str) -> bool:
    upper = name.upper()
    return name in _FORBIDDEN_ENV_NAMES or upper in _FORBIDDEN_ENV_NAMES or upper.startswith(_FORBIDDEN_ENV_PREFIXES)


def validate_env_map(env_map: tuple[str, ...]) -> tuple[str, ...]:
    if len(env_map) > LIMITS.mcp_stdio_env_vars_max:
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.REGISTRY,
            f"stdio env_map exceeds mcp_stdio_env_vars_max ({LIMITS.mcp_stdio_env_vars_max})",
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for name in env_map:
        if not isinstance(name, str) or not _ENV_NAME.match(name):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"invalid env variable name {name!r}")
        if _is_forbidden_env_name(name):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"env variable {name!r} is not allowed in stdio env_map")
        if name not in seen:
            seen.add(name)
            cleaned.append(name)
    return tuple(cleaned)


def validate_writes(folders: tuple[str, ...]) -> tuple[str, ...]:
    """The folders a server may change, as the person named them: whole, existing and not everything."""
    if len(folders) > _WRITES_MAX:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"a server may change at most {_WRITES_MAX} folders")
    user_home = Path.home().resolve()
    homes = credential_homes(user_home, os.environ)
    own = (Path(os.environ.get(HOME_ENV) or user_home / ".synth-code").resolve(), *runtime_state(user_home, os.environ))
    kept: list[str] = []
    for folder in folders:
        path = Path(folder) if isinstance(folder, str) else None
        if path is None or not path.is_absolute() or not path.is_dir():
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"{folder!r} is not the absolute path of a folder")
        real = path.resolve()
        ours = any(real.is_relative_to(place) or place.is_relative_to(real) for place in own)
        if user_home.is_relative_to(real) or ours or credential_directory(real, homes):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"a server may not change {folder!r}")
        kept.append(str(real))
    return tuple(dict.fromkeys(kept))


def build_env(env_map: tuple[str, ...], source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Least-privilege env: only `PATH`, `HOME`, `TMPDIR`, `LANG` plus explicitly mapped names."""
    named = named_env(validate_env_map(env_map), source)
    for key in list(named):
        if _is_forbidden_env_name(key):
            named.pop(key, None)
    return named


def _resolve_real(path: Path) -> str:
    return os.path.realpath(path)


def _named_files(files: OpenFiles) -> str:
    """The Seatbelt rule for FILES: these names directly in the folder, at its depth and no deeper."""
    depth = "/[^/]+" * (len(files.folder.parts) - 1)
    names = (re.sub(r"[.*]", lambda sign: "[.]" if sign[0] == "." else "[^/]+", name) for name in files.names)
    exact = " ".join(f'(regex #"^{depth}/{name}$")' for name in names)
    return f'(allow file-write* (require-all (subpath (param "files")) (require-any {exact})))\n'


def _file_mounts(files: OpenFiles) -> list[str]:
    """FILES on Linux: SQLite and a rename need the folder itself, so all else that is in it stays closed.

    A mount cannot close a name that is not there yet. A link could be pointed elsewhere, so none may be there.
    """
    mounts = ["--bind", str(files.folder), str(files.folder)]
    for entry in sorted(files.folder.iterdir()):
        if stat.S_ISLNK(entry.lstat().st_mode):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"{files.folder} holds a link: {entry.name}")
        if not any(fnmatch.fnmatchcase(entry.name, name) for name in files.names):
            mounts.extend(("--ro-bind", str(entry), str(entry)))
    return mounts


def server_mounts(user_home: Path, project: Path, homes: CredentialHomes, stores: tuple[Path, ...], *,
                  writes: tuple[Path, ...] = (), files: OpenFiles | None = None,
                  sockets: Path | None = bubblewrap.SOCKET_TABLE, off_limits: OffLimits = NONE, project_only: bool = False) -> list[str]:
    """What a server sees on Linux: the disk read-only but for WRITES and FILES, without sockets, credentials and STORES.

    A server started in the home folder or above it is not in a project, so no project is searched.
    """
    closed = bubblewrap.hidden(user_home, None if user_home.is_relative_to(project) else project, homes)
    closed = closed.only(off_limits.leaves())
    reach = command_reach.linux_reach(project, user_home, shown=(*writes, *(() if files is None else (files.folder,)))) if project_only else None
    if reach is not None:
        closed, stores = closed.only(reach.leaves), tuple(filter(reach.leaves, stores))
    opened = [part for path in writes for part in ("--bind", str(path), str(path))]
    opened += [] if files is None else _file_mounts(files)
    argv = [*bubblewrap.host_view((), network=False, table=sockets, reach=() if reach is None else reach.mounts()), *opened, *off_limits.bubblewrap_masks(), *closed.masks()]
    for place in dict.fromkeys(stores):
        if place.is_dir():
            argv.extend(("--tmpfs", str(place)))
    return [*argv, *closed.closed_files()]


def wrap_command(
    argv: tuple[str, ...], *, home: Home, sandbox: bool, writes: tuple[Path, ...] = (), files: OpenFiles | None = None,
) -> tuple[str, list[str]]:
    """Wrap `argv` in a platform sandbox when `sandbox=True`; fail closed if unavailable.

    Actor: a local MCP server. Operation: change a file, reach the network or a system service.
    Resource: this person's files and programs. Authority: the person who added the server, who named
    WRITES. The caller adds the server's own temporary folder to them. FILES are for a server that
    ships in this package, by the rule in `bundled.for_caller`.
    """
    argv = validate_argv(argv)
    try:
        project_only = rules_of(Path.cwd()).project_only
    except RulesUnreadable as error:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, str(error)) from error
    if project_only and not sandbox:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, "it runs without a sandbox, and everything outside this project is off limits")
    if not sandbox:
        return argv[0], list(argv[1:])
    creds = _resolve_real(home.credentials)
    user_home = Path.home().resolve()
    homes = credential_homes(user_home, os.environ)
    states = runtime_state(user_home, os.environ)
    try:
        off_limits = OffLimits.of_person(user_home, os.environ, Path.cwd())
    except OffLimitsUnreadable as error:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, str(error)) from error
    codex_home = _resolve_real(user_home / ".codex")
    synth_cfg = _resolve_real(user_home / ".config" / "synth")
    if sys.platform == "darwin":
        seatbelt = "/usr/bin/sandbox-exec"
        if not Path(seatbelt).is_file():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, "macOS sandbox-exec is unavailable")
        project = Path.cwd()
        if not user_home.is_relative_to(project):
            try:
                homes = with_links(homes, user_home, project)
            except CredentialScanLimit as error:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"macOS sandbox is unavailable: {error}") from error
        closed: dict[str, Path] = {}
        closes = off_limits.seatbelt_rules(closed, writes=[place.resolve() for place in writes])
        reach, denies = "", (_MAC_CLOSED
                             + "".join(f'(deny file-read* file-write* (subpath (param "state{i}")))\n' for i in range(len(states))))
        directories = seatbelt_directory_rules(homes)
        if project_only:
            shown = [place.resolve() for place in (*writes, *(() if files is None else (files.folder,)))]
            reach = command_reach.mac_rules(project.resolve(), user_home, None, closed, shown)
            denies, directories = command_reach.mac_closed(denies), command_reach.mac_closed(directories)
        args = [
            *(part for name, place in closed.items() for part in ("-D", f"{name}={place}")),
            "-D", f"mcp_creds={creds}",
            "-D", f"codex_home={codex_home}",
            "-D", f"synth_cfg={synth_cfg}",
            *(part for i, place in enumerate(states) for part in ("-D", f"state{i}={place}")),
            *(part for i, place in enumerate(writes) for part in ("-D", f"write{i}={place.resolve()}")),
            *(() if files is None else ("-D", f"files={files.folder}")),
            "-p", (CONFINED_PROGRAM + reach
                   + "".join(f'(allow file-write* (subpath (param "write{i}")))\n' for i in range(len(writes)))
                   + ("" if files is None else _named_files(files))
                   + '(allow file-write* (literal "/dev/null") (regex #"^/dev/fd/"))\n'
                   + denies + OWN_SIGNALS + OWN_TERMINALS + directories
                   + seatbelt_file_rules(homes) + seatbelt_rename_rules(homes) + closes),
            *argv,
        ]
        return seatbelt, args
    if sys.platform == "linux":
        try:
            stores = (Path(creds), Path(codex_home), Path(synth_cfg), *states)
            mounts = server_mounts(user_home, Path.cwd(), homes, stores, files=files,
                                   sockets=bubblewrap.SOCKET_TABLE if bubblewrap_filter.CLOSED is None else None,
                                   writes=tuple(path.resolve() for path in writes), off_limits=off_limits,
                                   project_only=project_only)
            # A new session: a server that shares the terminal's session can type into it.
            confined = [bubblewrap.require(), "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
                        *mounts, "--", *argv]
            started = bubblewrap_filter.closed(confined)
            return started[0], started[1:]
        except (bubblewrap.SandboxRefused, CredentialScanLimit) as error:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"Linux sandbox is unavailable: {error}") from error
    raise McpRefusal(
        Code.TRANSPORT_FAILED,
        Stage.CONNECT,
        f"stdio sandbox is unsupported on platform {sys.platform!r}",
    )
