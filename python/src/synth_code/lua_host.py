"""Find and run the Lua process every script runs in. The runtime ships it as its `lua-host` command;
the Mac app's notebook has no runtime and ships the same source as a program of its own.

The process has no file, network, process or environment access, and its own memory, time and output
limits (`crates/lua-host/src/host.c`). There is no other interpreter: a Lua on the Mac is never used.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from enum import IntEnum
from functools import lru_cache
from pathlib import Path
from typing import Final, assert_never

from . import native
from .block_lua_api import ScriptCode
from .limits import LIMITS

__all__ = ["APP_HOST", "CHECKOUT_HOST", "IDENTITY", "HostExit", "HostRecord", "LuaHost", "LuaHostRefused",
           "find", "record_path", "run", "verified", "write_record"]

_COMMAND: Final = "lua-host"
_MILLISECONDS: Final = 1000
_CHECKOUT: Final = Path(__file__).resolve().parents[2]
# `scripts/build_lua_host.py` writes it. An installed package has no such folder.
CHECKOUT_HOST: Final = _CHECKOUT / "target" / "lua-host" / "synth-lua"
# `desktop_notebook.stage` puts it beside the notebook's modules in the Mac app.
APP_HOST: Final = _CHECKOUT / "vendor" / "synth-lua"

# A library that answers with the Lua version and the code its compiler makes, which differ between releases.
IDENTITY: Final = "synth_host.write(_VERSION .. string.dump(function(a, b) return a // b, #a .. b end, true))"


class HostExit(IntEnum):
    """`enum host_exit` in `crates/lua-host/src/host.c`."""

    ANSWERED = 0
    USAGE = 64
    LIBRARY = 65
    NO_SANDBOX = 66
    MEMORY = 67
    TIME = 68
    OUTPUT = 69
    PIPE = 70


@dataclass(frozen=True, slots=True)
class LuaHost:
    command: tuple[str, ...]


class LuaHostRefused(RuntimeError):
    def __init__(self, code: ScriptCode, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass(frozen=True, slots=True)
class HostRecord:
    """Kept beside a host that is a program of its own: the source it was built from, and its bytes."""

    source: str
    sha256: str


def record_path(program: Path) -> Path:
    return program.with_name(f"{program.name}.json")


def write_record(program: Path, source: str) -> None:
    """Name the bytes PROGRAM has now. Signing changes them, so a signer writes it again."""
    record = HostRecord(source, native.file_sha256(program))
    record_path(program).write_text(json.dumps(asdict(record), sort_keys=True) + "\n", encoding="utf-8")


def verified(program: Path) -> HostRecord:
    """The record of a host that has the bytes it names."""
    if program.is_symlink() or not program.is_file():
        raise LuaHostRefused(ScriptCode.HOST_UNTRUSTED, "lua_host_missing")
    try:
        record = HostRecord(**json.loads(record_path(program).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as error:
        raise LuaHostRefused(ScriptCode.HOST_UNTRUSTED, "lua_host_record_invalid") from error
    if native.file_sha256(program) != record.sha256:
        raise LuaHostRefused(ScriptCode.HOST_UNTRUSTED, "lua_host_changed")
    return record


def find(root: Path = native.NATIVE_ROOT, checkout: Path = CHECKOUT_HOST, *,
         app: Path = APP_HOST, version: str | None = None) -> LuaHost | None:
    """The verified runtime of an installed package, the host of a source checkout or of the Mac app, or None."""
    if (root / native.MANIFEST_NAME).exists():
        seen = tuple((root / name).stat() for name in (native.MANIFEST_NAME, native.RUNTIME_NAME)
                     if (root / name).exists())
        return _installed(root, version, tuple((item.st_ino, item.st_size, item.st_mtime_ns) for item in seen))
    program = next((host for host in (checkout, app) if host.is_file()), None)
    if program is None:
        return None
    item = program.stat()
    return _standalone(program, (item.st_ino, item.st_size, item.st_mtime_ns))


@lru_cache(maxsize=1)
def _standalone(program: Path, seen: tuple[int, int, int]) -> LuaHost:
    verified(program)
    return LuaHost((str(program),))


@lru_cache(maxsize=1)
def _installed(root: Path, version: str | None, seen: tuple[tuple[int, int, int], ...]) -> LuaHost:
    """Hashing the runtime takes tens of milliseconds, so one process verifies one pair of files once."""
    try:
        return LuaHost((str(native.installed_runtime(root, version=version).path), _COMMAND))
    except native.NativeRuntimeRefused as refused:
        raise LuaHostRefused(ScriptCode.HOST_UNTRUSTED, refused.code) from refused


def run(host: LuaHost, library: str, request: bytes, *, seconds: float) -> bytes:
    """Give one request to a fresh process and return its answer, or raise the reason there is none."""
    limits = (LIMITS.surface_lua_memory_bytes, max(1, math.ceil(seconds * _MILLISECONDS)),
              LIMITS.surface_lua_output_bytes)
    with tempfile.TemporaryDirectory(prefix="synth-lua-") as folder:
        path = Path(folder) / "library.lua"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as out:
            out.write(library)
        try:
            done = subprocess.run([*host.command, *map(str, limits), str(path)], input=request,
                                  capture_output=True, cwd=folder, env={}, timeout=seconds, check=False)
        except subprocess.TimeoutExpired as error:
            raise _spent(seconds) from error
        except OSError as error:
            raise LuaHostRefused(ScriptCode.LAUNCH_FAILED, f"The Lua process did not start: {error}") from error
    try:
        code = HostExit(done.returncode)
    except ValueError as error:
        raise LuaHostRefused(
            ScriptCode.PROCESS_FAILED, f"The Lua process ended with status {done.returncode}") from error
    match code:
        case HostExit.ANSWERED:
            return done.stdout
        case HostExit.TIME:
            raise _spent(seconds)
        case HostExit.MEMORY:
            raise LuaHostRefused(ScriptCode.MEMORY, f"The script used more than {limits[0]} bytes of memory")
        case HostExit.OUTPUT:
            raise LuaHostRefused(ScriptCode.OUTPUT_LIMIT, f"The script answered with more than {limits[2]} bytes")
        case HostExit.NO_SANDBOX:
            raise LuaHostRefused(ScriptCode.SANDBOX_UNAVAILABLE, "The system refused the script sandbox")
        case HostExit.USAGE:
            raise LuaHostRefused(ScriptCode.LAUNCH_FAILED, f"The Lua process refused its arguments: {_said(done)}")
        case HostExit.LIBRARY | HostExit.PIPE:
            raise LuaHostRefused(ScriptCode.PROCESS_FAILED, f"The Lua process failed: {_said(done)}")
        case _:
            assert_never(code)


def _spent(seconds: float) -> LuaHostRefused:
    return LuaHostRefused(ScriptCode.TIMEOUT, f"Lua sandbox subprocess exceeded {seconds:g}s wall-clock timeout")


def _said(done: subprocess.CompletedProcess[bytes]) -> str:
    return done.stderr.decode("utf-8", errors="replace").strip() or f"status {done.returncode}"
