"""Build the Lua host as a program of its own, for a source checkout and for the Mac app's notebook.
An installed package has it inside the runtime.

    python scripts/build_lua_host.py

It compiles the files `crates/lua-host/build.rs` compiles, after checking the Lua ones against
`crates/lua-host/lua/SOURCE.json`, and writes `target/lua-host/synth-lua` with its record.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[1:1] = [str(ROOT / "python"), str(ROOT / "python/src")]  # a checkout, an exported tree
from synth_code.lua_host import LuaHostRefused, verified, write_record

CRATE = ROOT / "crates" / "lua-host"
OUTPUT = ROOT / "target" / "lua-host" / "synth-lua"
# The app and the platform wheel run on macOS 15, whatever macOS builds them.
_TARGET = ("-mmacosx-version-min=15.0",) if sys.platform == "darwin" else ()
FLAGS = (
    "-std=gnu11",
    "-O2",
    "-Wall",
    "-Wextra",
    "-Werror",
    "-DSYNTH_LUA_STANDALONE",
    f"-ffile-prefix-map={ROOT}=/src",
    *_TARGET,
)


class LuaSourceChanged(ValueError):
    """The vendored files are not the ones the record names."""


def lua_sources() -> tuple[Path, ...]:
    """The vendored files, each checked against the recorded digest."""
    recorded = json.loads((CRATE / "lua" / "SOURCE.json").read_text(encoding="utf-8"))["files"]
    found = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
             for path in (CRATE / "lua").iterdir() if path.suffix in {".c", ".h"}}
    if found != recorded:
        names = sorted(name for name in found.keys() | recorded.keys() if found.get(name) != recorded.get(name))
        raise LuaSourceChanged(f"differs from SOURCE.json: {', '.join(names)}")
    return tuple(CRATE / "lua" / name for name in sorted(found) if name.endswith(".c"))


def build(output: Path = OUTPUT) -> Path:
    """Compile once for each version of the source."""
    sources = lua_sources()
    identity = hashlib.sha256(
        (CRATE / "lua" / "SOURCE.json").read_bytes() + (CRATE / "src" / "host.c").read_bytes()
        + " ".join(FLAGS).encode()).hexdigest()
    with suppress(LuaHostRefused):
        if verified(output).source == identity:
            return output
    output.parent.mkdir(parents=True, exist_ok=True)
    pending = output.with_name(f".{output.name}.{os.getpid()}")
    subprocess.run(["cc", *FLAGS, "-I", str(CRATE / "lua"), str(CRATE / "src" / "host.c"), *map(str, sources),
                    "-o", str(pending), "-lm"], check=True)
    os.replace(pending, output)
    write_record(output, identity)
    return output


if __name__ == "__main__":
    print(build())
    sys.exit(0)
