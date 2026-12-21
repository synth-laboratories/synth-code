"""Least-privilege environment and OS sandbox wrapper for stdio MCP servers (MCP_PLAN.md §5 P4)."""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from ..limits import LIMITS
from ..rex_protocol import OSC7577_TOKEN_ENV
from .refusal import Code, McpRefusal, Stage
from .registry import Home

__all__ = [
    "BASE_ENV_KEYS",
    "build_env",
    "validate_argv",
    "validate_env_map",
    "wrap_command",
]

BASE_ENV_KEYS: Final = ("PATH", "HOME", "TMPDIR", "LANG")
_ENV_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

# macOS Seatbelt profile for stdio MCP child servers: deny reads/writes to the MCP credential
# store, Synth/Codex local auth files, and outbound network unless the user explicitly disables
# sandboxing on that server definition.
_MAC_STDIO_PROFILE: Final = """(version 1)
(allow default)
(deny network-outbound)
(deny file-read* file-write* (subpath (param "mcp_creds")))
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
        if name not in seen:
            seen.add(name)
            cleaned.append(name)
    return tuple(cleaned)


def build_env(env_map: tuple[str, ...], source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Least-privilege env: only `PATH`, `HOME`, `TMPDIR`, `LANG` plus explicitly mapped names."""
    validated = validate_env_map(env_map)
    parent = os.environ if source is None else source
    allowed = (*BASE_ENV_KEYS, *validated)
    return {key: parent[key] for key in allowed if key in parent and key != OSC7577_TOKEN_ENV}


def _resolve_real(path: Path) -> str:
    return os.path.realpath(path)


def wrap_command(argv: tuple[str, ...], *, home: Home, sandbox: bool) -> tuple[str, list[str]]:
    """Wrap `argv` in a platform sandbox when `sandbox=True`; fail closed if unavailable."""
    argv = validate_argv(argv)
    if not sandbox:
        return argv[0], list(argv[1:])
    creds = _resolve_real(home.credentials)
    user_home = Path.home()
    codex_home = _resolve_real(user_home / ".codex")
    synth_cfg = _resolve_real(user_home / ".config" / "synth")
    if sys.platform == "darwin":
        seatbelt = "/usr/bin/sandbox-exec"
        if not Path(seatbelt).is_file():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, "macOS sandbox-exec is unavailable")
        args = [
            "-D", f"mcp_creds={creds}",
            "-D", f"codex_home={codex_home}",
            "-D", f"synth_cfg={synth_cfg}",
            "-p", _MAC_STDIO_PROFILE,
            *argv,
        ]
        return seatbelt, args
    if sys.platform == "linux":
        bwrap = shutil.which("bwrap") or "/usr/bin/bwrap"
        if not Path(bwrap).is_file():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, "Linux bwrap sandbox is unavailable")
        args = [
            "--unshare-net",
            "--unshare-pid",
            "--die-with-parent",
            "--cap-drop", "ALL",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
        ]
        for secret_dir in (creds, codex_home, synth_cfg):
            if Path(secret_dir).is_dir():
                args.extend(["--tmpfs", secret_dir])
        args.extend(["--", *argv])
        return bwrap, args
    raise McpRefusal(
        Code.TRANSPORT_FAILED,
        Stage.CONNECT,
        f"stdio sandbox is unsupported on platform {sys.platform!r}",
    )
