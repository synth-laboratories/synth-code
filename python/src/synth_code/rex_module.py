"""Turn the Synth Code module on and off inside a person's Rex configuration.

Only a marked block at the end of ``init.lua`` is ever added or taken away. Everything else in that file
keeps its exact bytes, and a change that Rex's own check refuses is undone before it can load.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import rex_action_file as action_file
from .companion.storage import canonical, decode, exclusive, read, replace
from .limits import LIMITS
from .omission import clip_chars
from .rex_actions import Action, Gesture, RexActionRefused
from .rex_environment import rex_environment
from .rex_lua import BLOCKS_MODULE

__all__ = ["Loaded", "Mode", "Reload", "disable", "enable", "reload", "status", "uninstall"]

OWN_SCHEMA = "synth-code.rex-own-actions.v1"
MODULE, DATA, INIT = "synth_code.lua", "synth_code_actions.json", "init.lua"
_MODULES = (MODULE, BLOCKS_MODULE)
_NO_SERVER = 4  # the rex exit code when nothing listens at the address
_REQUIRE = 'require("synth_code")'
_BEGIN, _END = "-- synth-code: begin\n", "-- synth-code: end\n"
_BLOCK = _BEGIN + _REQUIRE + "\n" + _END
# The file did not end in a newline, so one was added in front of the block and goes away with it.
_JOINED_BLOCK = "\n" + _BLOCK.replace("begin\n", "begin (line added)\n")


class Mode(StrEnum):
    FULL = "full"
    SAFE = "safe"  # Synth Code's own actions only: no user actions, no user keys


class Loaded(StrEnum):
    BY_US = "by_us"
    BY_HAND = "by_hand"
    NO = "no"


class Reload(StrEnum):
    DONE = "done"
    NOT_RUNNING = "not_running"


@dataclass(frozen=True, slots=True)
class Folder:
    path: Path

    @property
    def init(self) -> Path:
        """A linked init.lua is edited where it really lives, so the link survives."""
        return (self.path / INIT).resolve()


def _refuse(code: str, detail: str, cause: object = None) -> RexActionRefused:
    return RexActionRefused(code, "module", detail, cause=None if cause is None else str(cause))


def _read(path: Path) -> bytes | None:
    try:
        return read(path)
    except (OSError, ValueError) as error:
        raise _refuse("config_unreadable", f"{path.name} cannot be read", error) from error


def _write(path: Path, before: bytes | None, after: bytes | None) -> None:
    try:
        replace(path, before, after)
    except (OSError, ValueError) as error:
        raise _refuse("config_write_failed", f"{path.name} was not changed", error) from error


def _loaded(text: str) -> Loaded:
    if _BLOCK in text or _JOINED_BLOCK in text:
        return Loaded.BY_US
    lines = (line.strip() for line in text.splitlines())
    return Loaded.BY_HAND if any(line.startswith(_REQUIRE) for line in lines) else Loaded.NO


def _without_block(text: str) -> str:
    return text.replace(_JOINED_BLOCK, "").replace(_BLOCK, "")


def _rex(argv: list[str], *, stage: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["rex", "--autostart=false", *argv], env=rex_environment(), capture_output=True, text=True,
                              timeout=LIMITS.rex_lua_api_call_timeout_seconds, check=False)
    except subprocess.TimeoutExpired as error:
        raise RexActionRefused("rex_timeout", stage, "Rex did not answer in time") from error
    except OSError as error:
        raise RexActionRefused("rex_unavailable", stage, "The rex command is not available", cause=str(error)) from error


def _check(init: Path) -> None:
    reply = _rex(["config", "check", "--json", str(init)], stage="config_check")
    try:
        problems = decode(reply.stdout).get("diagnostics") or []
    except ValueError as error:
        raise RexActionRefused("config_check_unreadable", "config_check", "Rex did not report on the configuration",
                               cause=clip_chars(reply.stderr.strip(), LIMITS.rex_lua_refusal_reason_chars)) from error
    if reply.returncode:
        first = problems[0].get("message") if problems and isinstance(problems[0], dict) else reply.stderr.strip()
        raise RexActionRefused("config_check_failed", "config_check", "Rex refused the configuration",
                               cause=clip_chars(str(first), LIMITS.rex_lua_refusal_reason_chars))


def _reload(server: str | None) -> Reload:
    argv = [*(("-S", server) if server else ()), "config", "reload"]
    reply = _rex(argv, stage="reload")
    if reply.returncode == 0:
        return Reload.DONE
    if reply.returncode == _NO_SERVER:
        return Reload.NOT_RUNNING
    raise RexActionRefused("reload_failed", "reload", "Rex did not reload its configuration",
                           cause=clip_chars(reply.stderr.strip(), LIMITS.rex_lua_refusal_reason_chars))


def _own_data(mode: Mode) -> bytes:
    own = action_file.load_user() if mode is Mode.FULL else action_file.ActionFile()
    actions = []
    for item in own.actions:
        schema = Action(item.name, item.title, "", item.params).schema()
        entry: dict[str, object] = {"name": item.name, "title": item.title, "category": "Synth Code · Own",
                                    "description": ", ".join(step.action for step in item.steps),
                                    "person": item.gesture is Gesture.PERSON}
        if item.params:
            entry["args"] = {"type": "object", "properties": schema["properties"]}
            if schema["required"]:
                entry["args"]["required"] = schema["required"]
        actions.append(entry)
    keys = [{"key": k.key, "action": k.action, "replace": k.replace} | ({"args": dict(k.args)} if k.args else {})
            for k in own.keys]
    return json.dumps({"schema": OWN_SCHEMA, "mode": mode.value, "actions": actions, "keys": keys}, indent=2).encode()


def _receipt() -> Path:
    return action_file.home() / "module.json"


def status(config: Path) -> dict[str, object]:
    folder = Folder(config)
    init, data = _read(folder.init), _read(config / DATA)
    return {"module": str(config / MODULE), "installed": _read(config / MODULE) is not None,
            "loaded": _loaded("" if init is None else init.decode()).value,
            "mode": None if data is None else decode(data).get("mode")}


def enable(config: Path, *, server: str | None = None, mode: Mode = Mode.FULL, force: bool = False) -> dict[str, object]:
    """Install or refresh the module, load it from init.lua and reload Rex. All of it, or none of it."""
    from .rex_lua import setup

    folder = Folder(config)
    data = _own_data(mode)
    with exclusive(action_file.home(), "module"):
        before_modules = {name: _read(config / name) for name in _MODULES}
        receipt = setup(config, force=force)
        before_init, before_data = _read(folder.init), _read(config / DATA)
        text = "" if before_init is None else before_init.decode()
        loaded = _loaded(text)
        after = text
        if loaded is Loaded.NO:
            after = text + (_BLOCK if not text or text.endswith("\n") else _JOINED_BLOCK)
        _write(config / DATA, before_data, data)
        _write(folder.init, before_init, after.encode())
        try:
            _check(config / INIT)  # Rex looks for the module beside the link, not beside its target
        except RexActionRefused:
            _write(folder.init, after.encode(), before_init)
            _write(config / DATA, data, before_data)
            for name, before in before_modules.items():
                _write(config / name, _read(config / name), before)
            raise
        if before_init is None:
            path = _receipt()
            _write(path, _read(path), canonical({"schema": 1, "created_init": str(folder.init)}))
        return receipt | {"loaded": _loaded(after).value, "mode": mode.value, "reload": _reload(server).value}


def reload(config: Path, *, server: str | None = None, mode: Mode = Mode.FULL) -> dict[str, object]:
    """Read one's own action file again. Rex keeps the last good configuration when it is refused."""
    if status(config)["loaded"] == Loaded.NO.value:
        raise _refuse("module_not_enabled", "The Synth Code module is not enabled in Rex")
    return enable(config, server=server, mode=mode)


def _unload(folder: Folder) -> Loaded:
    raw = _read(folder.init)
    text = "" if raw is None else raw.decode()
    loaded = _loaded(text)
    if loaded is Loaded.BY_US:
        rest = _without_block(text).encode()
        receipt = _read(_receipt())
        created = receipt is not None and decode(receipt).get("created_init") == str(folder.init)
        _write(folder.init, raw, None if created and not rest else rest)
        if created:
            _write(_receipt(), receipt, None)
    return loaded


def disable(config: Path, *, server: str | None = None) -> dict[str, object]:
    """Stop loading the module and put init.lua back. The module and one's own files stay."""
    with exclusive(action_file.home(), "module"):
        was = _unload(Folder(config))
        if was is Loaded.BY_HAND:
            raise _refuse("loaded_by_hand", f"{INIT} loads the module on a line Synth Code did not write")
        return {"was": was.value, "reload": _reload(server).value}


def uninstall(config: Path, *, server: str | None = None, force: bool = False) -> dict[str, object]:
    """Remove the module, its data and its block. A module somebody edited stays unless forced."""
    from .rex_lua import _is_unmodified_shipped_module

    for name in _MODULES:
        module = _read(config / name)
        if module is not None and not _is_unmodified_shipped_module(module) and not force:
            raise _refuse("module_edited", f"{name} has local edits")
    result = disable(config, server=None if server is None else server)
    with exclusive(action_file.home(), "module"):
        removed = []
        for name in (*_MODULES, *(name + ".bak" for name in _MODULES), DATA):
            if (raw := _read(config / name)) is not None:
                _write(config / name, raw, None)
                removed.append(name)
    return result | {"removed": removed}
