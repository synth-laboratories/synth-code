"""Run the session's panel scripts when a block changes, and keep what went wrong.

A script only reads copies and names calls. Python sends each call through `BlockStore.call`, so a script
has the same authority as a click and no more. No script change can stop a panel refresh: each failure
becomes a `ScriptDiagnostic` on the block and in `synth-code blocks check`.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Final, TypeAlias, assert_never

from .block_keys import BoundKey, refusal
from .block_lua_api import ScriptCode
from .block_script_words import MARK, failure_note
from .block_store import BlockChange, BlockStore, SurfaceId, block_id, is_core_panel, load, surface_id
from .blocks import (
    CALL_SCHEMA,
    Block,
    BlockCode,
    BlockEvent,
    BlockId,
    BlockRefused,
    MethodName,
    Refused,
    RowId,
    describe,
    event_name,
    event_payload,
)
from .labels import code_label
from .limits import LIMITS
from .lua_host import LuaHost
from .panel_script_types import SCRIPT, Choice, ProjectScript, RefusedScript, ScriptOrigin, ScriptSources
from .surface_graph import ActorKind, SurfaceRecord
from .surface_lua import (
    LuaScriptSource,
    LuaSurfaceOrchestrator,
    SurfaceLuaError,
    find_lua_host,
    redact_surface_text,
)

__all__ = [
    "REPORT_SCHEMA", "PanelScripts", "ScriptDiagnostic", "ScriptOrigin", "ScriptReport", "ScriptState",
    "ScriptStatus", "check", "load_script", "panel_scripts", "press_key",
]

REPORT_SCHEMA: Final = "synth.panel-scripts.v1"
_REPORT: Final = "panel_scripts.json"

DiagnosticCode: TypeAlias = ScriptCode | BlockCode


class ScriptState(StrEnum):
    """A project's script is `waiting` until the person answers for these bytes, and `off` when they said no."""

    READY = "ready"
    FAILED = "failed"
    NO_INTERPRETER = "no_interpreter"
    WAITING = "waiting"
    OFF = "off"


class _Malformed(ValueError):
    """A saved report or a sandbox answer does not have the fields this build writes."""


def _code(raw: object) -> DiagnosticCode:
    for code in (*ScriptCode, *BlockCode):
        if code.value == raw:
            return code
    raise _Malformed(f"unknown code {raw!a}")


def _clean(text: str) -> str:
    """Script text the panel can show: no secret, no control character, one short line."""
    shown = "".join(char if char.isprintable() else " " for char in redact_surface_text(text)[0]).strip()
    return shown[:LIMITS.block_script_detail_chars] or "The script gave no message"


@dataclass(frozen=True, slots=True)
class ScriptDiagnostic:
    """One failure. `line` is null when the failure has no line, `block` when the script failed as it loaded."""

    script: str
    line: int | None
    code: DiagnosticCode
    detail: str
    block: BlockId | None = None

    def to_json(self) -> dict[str, object]:
        return {"script": self.script, "line": self.line, "code": self.code.value, "detail": self.detail,
                "block": self.block}

    @classmethod
    def decode(cls, raw: object) -> ScriptDiagnostic:
        match raw:
            case {"script": str(script), "line": int() | None as line, "code": code, "detail": str(detail),
                  "block": str() | None as block, **rest} if not rest and type(line) is not bool:
                return cls(script, line, _code(code), detail, None if block is None else BlockId(block))
        raise _Malformed("a diagnostic has the wrong fields")

    def text(self) -> str:
        where = self.script if self.line is None else f"{self.script}:{self.line}"
        return f"{where} · {code_label(self.code.value)} · {self.detail}"

    def note(self) -> str:
        """The same failure as a panel shows it."""
        return failure_note(self.script, self.line, self.code, self.detail)


@dataclass(frozen=True, slots=True)
class ScriptStatus:
    name: str
    origin: ScriptOrigin
    state: ScriptState
    sha256: str | None = None

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "origin": self.origin.value, "state": self.state.value, "sha256": self.sha256}

    @classmethod
    def decode(cls, raw: object) -> ScriptStatus:
        try:
            match raw:
                case {"name": str(name), "origin": str(origin), "state": str(state), "sha256": str() | None as sha256,
                      **rest} if not rest:
                    return cls(name, ScriptOrigin(origin), ScriptState(state), sha256)
        except ValueError as error:
            raise _Malformed(str(error)) from error
        raise _Malformed("a script status has the wrong fields")


@dataclass(frozen=True, slots=True)
class ScriptReport:
    """What `synth-code blocks check` prints, and what one session keeps about its last run."""

    scripts: tuple[ScriptStatus, ...] = ()
    diagnostics: tuple[ScriptDiagnostic, ...] = ()
    keys: tuple[BoundKey, ...] = ()

    def to_json(self) -> dict[str, object]:
        return {"schema": REPORT_SCHEMA, "scripts": [script.to_json() for script in self.scripts],
                "diagnostics": [item.to_json() for item in self.diagnostics],
                "keys": [key.to_json() for key in self.keys]}

    @classmethod
    def decode(cls, raw: object) -> ScriptReport:
        match raw:
            case {"schema": str(schema), "scripts": list(scripts), "diagnostics": list(items), "keys": list(keys),
                  **rest} if not rest and schema == REPORT_SCHEMA:
                return cls(tuple(map(ScriptStatus.decode, scripts)), tuple(map(ScriptDiagnostic.decode, items)),
                           tuple(map(BoundKey.decode, keys)))
        raise _Malformed("a report has the wrong fields")

    def text(self) -> str:
        lines = [f"{script.name} · {code_label(script.origin.value)} · {code_label(script.state.value)}" for script in self.scripts]
        lines.extend(key.text() for key in self.keys)
        return "\n".join((*lines, *(item.text() for item in self.diagnostics))) or "No panel scripts"


World: TypeAlias = Mapping[BlockId, Block | BlockCode]


@dataclass(frozen=True, slots=True)
class _Fired:
    event: BlockEvent
    world: World


@dataclass(frozen=True, slots=True)
class _Pressed:
    keys: str
    world: World


_Unit: TypeAlias = _Fired | _Pressed


@dataclass(frozen=True, slots=True)
class _ScriptCall:
    """One call a handler queued, against the rows that handler read."""

    block: BlockId
    method: str
    args: object
    data_revision: str
    line: int | None

    @classmethod
    def decode(cls, raw: object) -> _ScriptCall:
        match raw:
            case {"block": str(block), "method": str(method), "args": args, "data_revision": str(revision), **rest} if (
                    rest.keys() <= {"line"}):
                return cls(BlockId(block), method, args, revision, _line(rest.get("line")))
        raise _Malformed("a call has the wrong fields")


@dataclass(frozen=True, slots=True)
class _Failure:
    code: DiagnosticCode
    error: str
    line: int | None

    @classmethod
    def decode(cls, raw: object) -> _Failure:
        match raw:
            case {"code": code, "error": str(error), **rest} if rest.keys() <= {"line"}:
                return cls(_code(code), error, _line(rest.get("line")))
        raise _Malformed("a failure has the wrong fields")


@dataclass(frozen=True, slots=True)
class _Handled:
    unit: _Unit
    calls: tuple[_ScriptCall, ...]
    failure: _Failure | None


@dataclass(frozen=True, slots=True)
class _Bind:
    """One `synth.keybind` of a script. `runs` is false when it names an action, which does nothing in a panel script."""

    keys: str
    title: str
    line: int | None
    runs: bool


@dataclass(frozen=True, slots=True)
class _Answer:
    """What the sandbox returned for one script: each handler that ran, and what the script listens to."""

    handled: tuple[_Handled, ...]
    listens: frozenset[tuple[str, str]]
    binds: tuple[_Bind, ...]

    @classmethod
    def decode(cls, raw: Mapping[str, object], units: Sequence[_Unit]) -> _Answer:
        match raw:
            case {"ok": True, "results": results, "listens": listens, "keys": keys, "instructions_used": int(), **rest} if (
                    not rest):
                return cls(tuple(_handled(item, units) for item in _items(results)),
                           frozenset(_listen(item) for item in _items(listens)), tuple(map(_bind, _items(keys))))
        raise _Malformed("the answer has the wrong fields")


def _items(raw: object) -> Sequence[object]:
    # An empty Lua table has no type, and the sandbox writes it as an object.
    if isinstance(raw, list):
        return raw
    if raw == {}:
        return ()
    raise _Malformed("a list was expected")


def _line(raw: object) -> int | None:
    if raw is None or type(raw) is int:
        return raw
    raise _Malformed("a line is a whole number")


def _listen(raw: object) -> tuple[str, str]:
    match raw:
        case {"block": str(block), "event": str(event), **rest} if not rest:
            return block, event
    raise _Malformed("a listener has the wrong fields")


def _bind(raw: object) -> _Bind:
    match raw:
        case {"keys": str(keys), "title": str(title), "runs": bool(runs), **rest} if rest.keys() <= {"line"}:
            return _Bind(keys.lower(), title, _line(rest.get("line")), runs)
    raise _Malformed("a key has the wrong fields")


def _bound(script: str, binds: Sequence[_Bind]) -> tuple[dict[str, BoundKey], list[ScriptDiagnostic]]:
    """The keys this script may have, and why it cannot have the others. The last binding of one key wins, as in Lua."""
    keys: dict[str, BoundKey] = {}
    refused: list[ScriptDiagnostic] = []
    for bind in binds:
        code = refusal(bind.keys)
        if code is not None:
            refused.append(ScriptDiagnostic(script, bind.line, code, _clean(bind.keys)))
        elif bind.runs:
            keys[bind.keys] = BoundKey(bind.keys, _clean(bind.title) if bind.title else "")
    return keys, refused


def _handled(raw: object, units: Sequence[_Unit]) -> _Handled:
    match raw:
        case {"unit": int(index), "calls": calls, **rest} if rest.keys() <= {"failure"} and 1 <= index <= len(units):
            failure = _Failure.decode(rest["failure"]) if "failure" in rest else None
            return _Handled(units[index - 1], tuple(map(_ScriptCall.decode, _items(calls))), failure)
    raise _Malformed("a handler result has the wrong fields")


def _read(record: SurfaceRecord) -> Block | BlockCode:
    if not record.is_live:
        return BlockCode.BLOCK_REMOVED
    try:
        return load(record)
    except BlockRefused as refused:
        return refused.code


def _world(blocks: BlockStore) -> dict[BlockId, Block | BlockCode]:
    return {block_id(SurfaceId(record.surface_id)): _read(record)
            for record in blocks.graph.list_surfaces(include_retired=True)
            if is_core_panel(record) and "native_panel" in record.payload}


def _fired(blocks: BlockStore, changes: Sequence[BlockChange]) -> tuple[_Fired, ...]:
    """Each event with every block as it was then, although later changes are already saved."""
    world = _world(blocks)
    for change in reversed(changes):
        world[change.block.id] = _read(change.before)
    fired: list[_Fired] = []
    for change in changes:
        world = {**world, change.block.id: change.block}
        fired.extend(_Fired(event, world) for event in change.events)
    return tuple(fired)


def _request(units: Sequence[_Unit], max_calls: int) -> dict[str, object]:
    seen: dict[Block, int] = {}
    bodies: list[dict[str, object]] = []
    encoded: list[dict[str, object]] = []
    for unit in units:
        world: dict[str, int | str] = {}
        for name, block in unit.world.items():
            if isinstance(block, BlockCode):
                world[name] = block.value
                continue
            if block not in seen:
                seen[block] = len(seen) + 1
                body = describe(block)
                # The contract carries these once for every block.
                del body["methods"], body["events"]
                bodies.append(body)
            world[name] = seen[block]
        match unit:
            case _Fired(event=event):
                encoded.append({"event": event_payload(event), "world": world})
            case _Pressed(keys=keys):
                encoded.append({"keys": keys, "world": world})
            case _:
                assert_never(unit)
    return {"units": encoded, "snapshots": bodies, "max_calls": max_calls}


def _placed(script: str, code: DiagnosticCode, error: str, line: int | None, block: BlockId | None) -> ScriptDiagnostic:
    """Lua puts `name:line:` before its own errors. Keep the line as a number and the rest as the detail."""
    found = re.match(rf"{re.escape(script)}:(?:(\d+):)? ?", error)
    if found is None:
        return ScriptDiagnostic(script, line, code, _clean(error), block)
    return ScriptDiagnostic(script, int(found[1]) if found[1] else line, code, _clean(error[found.end():]), block)


def _load_failure(script: str, error: SurfaceLuaError) -> ScriptDiagnostic:
    return _placed(script, _code(error.code), error.detail, _line(error.details.get("line")), None)


@dataclass(slots=True)
class PanelScripts:
    """One refresh's run of the session's scripts. Its calls and its time are shared by every script and round."""

    blocks: BlockStore
    sources: Callable[[], tuple[LuaScriptSource, ...]]
    changes: tuple[BlockChange, ...] = ()
    find_host: Callable[[], LuaHost | None] = find_lua_host
    seconds: float = LIMITS.surface_lua_seconds
    refused: tuple[RefusedScript, ...] = ()
    _diagnostics: list[ScriptDiagnostic] = field(default_factory=list)
    _failed: set[LuaScriptSource] = field(default_factory=set)
    _keys: dict[str, BoundKey] = field(default_factory=dict)
    _applied: int = 0

    @property
    def root(self) -> Path:
        return self.blocks.graph.path.parent

    def run(self) -> ScriptReport:
        """Give every change to the scripts that listen for it. With no change, load each script once."""
        touched = {change.block.id for change in self.changes} if self.changes else self._noted()
        return self._run(lambda: _fired(self.blocks, self.changes), touched)

    def edited(self) -> bool:
        """Whether a failure that is still shown belongs to a script the person has changed since."""
        saved = _saved_report(self.root)
        if saved is None or not saved.diagnostics:
            return False
        try:
            now = {script.sha256 for script in self.sources()} | {None for _ in self.refused}
        except SurfaceLuaError:
            now = {None}  # As `_run` reports a script it could not read.
        return now != {script.sha256 for script in saved.scripts}

    def _noted(self) -> set[BlockId]:
        return {block_id(SurfaceId(record.surface_id)) for record in self.blocks.graph.list_surfaces()
                if is_core_panel(record) and any(note.startswith(MARK) for note in record.diagnostics)}

    def press(self, keys: str) -> ScriptReport:
        """Run the function a script bound to these keys. The terminal's own keys never reach a script."""
        code = refusal(keys.lower())
        if code is not None:
            return ScriptReport((), (ScriptDiagnostic(SCRIPT, None, code, _clean(keys)),))
        return self._run(lambda: (_Pressed(keys.lower(), _world(self.blocks)),), set())

    def _run(self, first: Callable[[], tuple[_Unit, ...]], touched: set[BlockId]) -> ScriptReport:
        try:
            scripts = self.sources()
            host = self.find_host() if scripts else None
        except SurfaceLuaError as error:
            return self._close(touched, (ScriptStatus(SCRIPT, ScriptOrigin.USER, ScriptState.FAILED),),
                               _load_failure(SCRIPT, error))
        self._diagnostics.extend(_load_failure(item.name, item.error) for item in self.refused)
        if scripts and host is None:
            self._diagnostics.extend(map(_missing, scripts))
        elif host is not None:
            touched |= self._rounds(scripts, host, first())
        states = (*(self._status(script, host) for script in scripts), *map(_failed, self.refused))
        return self._close(touched, states, *self._diagnostics)

    def _close(self, touched: set[BlockId], scripts: tuple[ScriptStatus, ...],
               *diagnostics: ScriptDiagnostic) -> ScriptReport:
        report = ScriptReport(scripts, diagnostics, tuple(self._keys.values()))
        if scripts:
            _write_report(self.root, report)
        else:
            (self.root / _REPORT).unlink(missing_ok=True)
        self._note(touched, report)
        return report

    def _status(self, script: LuaScriptSource, host: LuaHost | None) -> ScriptStatus:
        state = (ScriptState.NO_INTERPRETER if host is None
                 else ScriptState.FAILED if script in self._failed else ScriptState.READY)
        return ScriptStatus(script.name, ScriptOrigin(script.origin), state, script.sha256)

    def _rounds(self, scripts: tuple[LuaScriptSource, ...], host: LuaHost, units: tuple[_Unit, ...]) -> set[BlockId]:
        """Run the scripts, apply their calls, and give the changes those calls made back to the scripts."""
        deadline = time.monotonic() + self.seconds
        listens: dict[LuaScriptSource, frozenset[tuple[str, str]]] = {}
        touched: set[BlockId] = set()
        for depth in range(LIMITS.surface_lua_depth + 2):
            queued: list[tuple[LuaScriptSource, _Handled]] = []
            for script in scripts:
                wanted = tuple(unit for unit in units if _wants(listens.get(script), unit)
                               and not (isinstance(unit, _Pressed) and unit.keys in self._keys))
                if script in self._failed or not wanted and (units or script in listens):
                    continue
                if depth > LIMITS.surface_lua_depth:
                    self._diagnostics.append(ScriptDiagnostic(
                        script.name, None, ScriptCode.DEPTH, "The script kept triggering itself", _block(wanted[0])))
                    continue
                answer = self._ask(script, host, wanted, deadline, sum(len(item.calls) for _, item in queued))
                if answer is not None:
                    if script not in listens:
                        keys, refused = _bound(script.name, answer.binds)
                        self._keys = keys | self._keys
                        self._diagnostics.extend(refused)
                    listens[script] = answer.listens
                    queued.extend((script, item) for item in answer.handled)
            if depth == 0 and not queued and not self._failed:
                self._diagnostics.extend(_unbound(unit) for unit in units if isinstance(unit, _Pressed))
            for script, item in queued:
                self._finish(script, item)
            changes = self.blocks.take_changes()
            touched |= {change.block.id for change in changes}
            if not changes:
                break
            units = _fired(self.blocks, changes)
        return touched

    def _ask(self, script: LuaScriptSource, host: LuaHost, units: tuple[_Unit, ...], deadline: float,
             waiting: int) -> _Answer | None:
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                raise SurfaceLuaError("The scripts used all their time", code=ScriptCode.TIMEOUT.value)
            sandbox = LuaSurfaceOrchestrator(host=host, timeout_seconds=remaining)
            budget = LIMITS.surface_lua_operations - self._applied - waiting
            return _Answer.decode(sandbox.run_blocks(script, _request(units, budget)), units)
        except SurfaceLuaError as error:
            self._diagnostics.append(_load_failure(script.name, error))
        except _Malformed as error:
            self._diagnostics.append(ScriptDiagnostic(script.name, None, ScriptCode.PROTOCOL, str(error)))
        self._failed.add(script)
        return None

    def _finish(self, script: LuaScriptSource, item: _Handled) -> None:
        if item.failure is not None:
            self._diagnostics.append(
                _placed(script.name, item.failure.code, item.failure.error, item.failure.line, _block(item.unit)))
        chosen: dict[BlockId, RowId | None] = {}
        for call in item.calls:
            self._applied += 1
            now, read = _chosen(self.blocks, call.block), item.unit.world.get(call.block)
            wanted = chosen.setdefault(call.block, read.view.selected if isinstance(read, Block) else None)
            if call.method == MethodName.DRAFT and now != wanted:
                continue  # A message about a row that is no longer chosen. The newer choice has its own event.
            raw = {"schema": CALL_SCHEMA, "call_id": secrets.token_hex(8), "data_revision": call.data_revision,
                   "method": call.method, "args": call.args}
            try:
                answer = self.blocks.call(surface_id(call.block), raw, actor=ActorKind.LUA_HOOK).answer
            except BlockRefused as refused:
                self._refused(script, call, refused.code, str(refused), item)
                continue
            if isinstance(answer, Refused):
                self._refused(script, call, answer.code, answer.detail, item)
            elif now == wanted or call.method == MethodName.SELECT:
                chosen[call.block] = _chosen(self.blocks, call.block)

    def _refused(self, script: LuaScriptSource, call: _ScriptCall, code: BlockCode, detail: str,
                 item: _Handled) -> None:
        self._diagnostics.append(ScriptDiagnostic(
            script.name, call.line, code, _clean(detail), _block(item.unit) or call.block))

    def _note(self, touched: set[BlockId], report: ScriptReport) -> None:
        """Put this run's failures on the blocks they belong to, and take the last run's off."""
        for record in self.blocks.graph.list_surfaces():
            if not is_core_panel(record):
                continue
            name = block_id(SurfaceId(record.surface_id))
            kept = tuple(note for note in record.diagnostics if not note.startswith(MARK))
            notes = [item.note() for item in report.diagnostics
                     if item.block == name or item.block is None and name in touched]
            wanted = (*kept, *dict.fromkeys(notes))[-LIMITS.paste_message_parts_max:]
            if wanted != record.diagnostics:
                self.blocks.graph.update_surface(record.surface_id, diagnostics=wanted, actor_kind=ActorKind.SYSTEM)


def _chosen(blocks: BlockStore, name: BlockId) -> RowId | None:
    """The row that is chosen now. A block that cannot be read refuses the call itself."""
    try:
        return blocks.read(name).view.selected
    except BlockRefused:
        return None


def _wants(listens: frozenset[tuple[str, str]] | None, unit: _Unit) -> bool:
    """Before a script has loaded once, nobody knows what it listens to."""
    match unit:
        case _Fired(event=event):
            return listens is None or (event.block, event_name(event).value) in listens
        case _Pressed():
            return True
        case _:
            assert_never(unit)


def _unbound(unit: _Pressed) -> ScriptDiagnostic:
    return ScriptDiagnostic(SCRIPT, None, ScriptCode.KEY_UNBOUND, _clean(f"No script binds {unit.keys}"))


def _block(unit: _Unit) -> BlockId | None:
    match unit:
        case _Fired(event=event):
            return event.block
        case _Pressed():
            return None
        case _:
            assert_never(unit)


def _saved_report(root: Path) -> ScriptReport | None:
    try:
        return ScriptReport.decode(json.loads((root / _REPORT).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        # The next run replaces the file. Until then the person sees why its failures are unknown.
        return ScriptReport((), (ScriptDiagnostic(SCRIPT, None, ScriptCode.REPORT_CORRUPT, str(error)),))


def _still_failing(root: Path) -> bool:
    """Whether the last run left a failure on a panel. Only then can an edited script matter without a change."""
    saved = _saved_report(root)
    return saved is not None and bool(saved.diagnostics)


def _write_report(root: Path, report: ScriptReport) -> None:
    pending = root / f".{_REPORT}.{secrets.token_hex(4)}"
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as out:
        json.dump(report.to_json(), out, ensure_ascii=True)
    os.replace(pending, root / _REPORT)


def _run_of(blocks: BlockStore, found: ScriptSources, changes: tuple[BlockChange, ...] = ()) -> PanelScripts:
    return PanelScripts(blocks, lambda: found.scripts, changes, refused=found.refused)


def panel_scripts(blocks: BlockStore, sources: Callable[[], ScriptSources]) -> PanelScripts | None:
    """The run this refresh owes the session's scripts, or None when nothing changed or no script is there."""
    changes = blocks.take_changes()
    if not changes and not _still_failing(blocks.graph.path.parent):
        return None
    found = sources()
    run = _run_of(blocks, found, changes)
    if not changes:
        return run if run.edited() else None
    # A report without a script means the script was deleted, so its failures leave the panels.
    return run if found.found or (run.root / _REPORT).exists() else None


def press_key(blocks: BlockStore, keys: str, found: ScriptSources) -> ScriptReport:
    """Run what a script of the session bound to `keys`, inside `refresh_session_panels(client, call=...)`."""
    return _run_of(blocks, found).press(keys)


def _failed(refused: RefusedScript) -> ScriptStatus:
    return ScriptStatus(refused.name, refused.origin, ScriptState.FAILED)


def _not_running(project: ProjectScript | None) -> tuple[ScriptStatus, ...]:
    if project is None or project.choice is Choice.ALLOWED:
        return ()
    state = ScriptState.OFF if project.choice is Choice.OFF else ScriptState.WAITING
    return (ScriptStatus(project.source.name, ScriptOrigin.PROJECT, state, project.source.sha256),)


def check(found: ScriptSources, root: Path | None, *, find_host: Callable[[], LuaHost | None] = find_lua_host,
          ) -> ScriptReport:
    """Load every script afresh, and add what its handlers last did wrong in the session at `root`."""
    saved = _saved_report(root) if root is not None else None
    refused = tuple(map(_failed, found.refused))
    problems: list[ScriptDiagnostic] = [_load_failure(item.name, item.error) for item in found.refused]
    try:
        host = find_host() if found.scripts else None
    except SurfaceLuaError as error:
        broken = tuple(ScriptStatus(item.name, ScriptOrigin(item.origin), ScriptState.FAILED) for item in found.scripts)
        return ScriptReport((*broken, *refused, *_not_running(found.project)),
                            (*problems, *(_load_failure(item.name, error) for item in found.scripts)))
    states: list[ScriptStatus] = []
    keys: dict[str, BoundKey] = {}
    for script in found.scripts:
        loaded = _load_once(script, host)
        states.append(ScriptStatus(script.name, ScriptOrigin(script.origin), loaded.state, script.sha256))
        problems.extend(loaded.failures)
        keys = dict(loaded.keys) | keys
        if loaded.state is ScriptState.READY and saved is not None and any(item.sha256 == script.sha256 for item in saved.scripts):
            problems.extend(item for item in saved.diagnostics if item.script == script.name)
    if saved is not None and not saved.scripts:
        problems.extend(saved.diagnostics)
    # A refused key is found by this load and by the last run.
    return ScriptReport((*states, *refused, *_not_running(found.project)), tuple(dict.fromkeys(problems)),
                        tuple(keys.values()))


@dataclass(frozen=True, slots=True)
class _Loaded:
    state: ScriptState
    failures: tuple[ScriptDiagnostic, ...] = ()
    keys: Mapping[str, BoundKey] = field(default_factory=dict)


def _loaded(script: LuaScriptSource, host: LuaHost) -> Mapping[str, object]:
    """Load the script. A busy computer can run out the time of a first load, and a load has no effect: try once more."""
    sandbox = LuaSurfaceOrchestrator(host=host)
    try:
        return sandbox.run_blocks(script, _request((), 0))
    except SurfaceLuaError as error:
        if error.code != ScriptCode.TIMEOUT.value:
            raise
        return sandbox.run_blocks(script, _request((), 0))


def _load_once(script: LuaScriptSource, host: LuaHost | None) -> _Loaded:
    if host is None:
        return _Loaded(ScriptState.NO_INTERPRETER, (_missing(script),))
    try:
        answer = _Answer.decode(_loaded(script, host), ())
    except SurfaceLuaError as error:
        return _Loaded(ScriptState.FAILED, (_load_failure(script.name, error),))
    except _Malformed as error:
        return _Loaded(ScriptState.FAILED, (ScriptDiagnostic(script.name, None, ScriptCode.PROTOCOL, str(error)),))
    keys, refused = _bound(script.name, answer.binds)
    return _Loaded(ScriptState.READY, tuple(refused), keys)


def load_script(script: LuaScriptSource) -> ScriptReport:
    """Load one script with no event, so a mistake shows at once and not at the first click."""
    try:
        loaded = _load_once(script, find_lua_host())
    except SurfaceLuaError as error:
        loaded = _Loaded(ScriptState.FAILED, (_load_failure(script.name, error),))
    status = ScriptStatus(script.name, ScriptOrigin(script.origin), loaded.state, script.sha256)
    return ScriptReport((status,), loaded.failures, tuple(loaded.keys.values()))


def _missing(script: LuaScriptSource) -> ScriptDiagnostic:
    return ScriptDiagnostic(script.name, None, ScriptCode.INTERPRETER_MISSING, "This build has no Lua host")
