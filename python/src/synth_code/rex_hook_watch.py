"""Follow one session's journal and run the hooks that are on, within their limits.

The record of a run is written before the run starts. A run that was cut off is therefore known and is
never repeated: its outcome is in doubt. Each run is ``synth-code rex run`` in its own process, so a hook
goes through the same checks as the command a person types, and its time limit can end it.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from . import rex_action_file as action_file
from . import rex_action_run, rex_hooks, rex_module, rex_teach
from .companion.storage import canonical, decode, exclusive, key, read, replace
from .limits import LIMITS
from .omission import clip_chars
from .rex_actions import RexActionRefused
from .rex_environment import rex_environment
from .rex_event_hooks import redact_text
from .rex_hooks import EVENTS, Hook, HookState, HookStatus
from .rex_scope import Owner, Place, Scope

__all__ = ["Outcome", "Result", "Watcher", "child", "decide", "listing", "runs", "shown", "try_hook"]

_SCHEMA = 1
_PATH = re.compile(r"/[^\s:]+")  # a record names what failed, never where on this computer


class Outcome(StrEnum):
    STARTED = "started"  # written before the action; what is left when the watcher died
    DONE = "done"
    REFUSED = "refused"
    IN_DOUBT = "in_doubt"  # it ran out of time and may have acted
    SKIPPED = "skipped"


class Skip(StrEnum):
    CAUSED_BY_HOOK = "caused_by_hook"
    COALESCED = "coalesced"
    RATE_LIMIT = "rate_limit"
    TOTAL_LIMIT = "total_limit"


@dataclass(frozen=True, slots=True)
class Result:
    outcome: Outcome
    code: str | None = None
    detail: str | None = None


Execute = Callable[[Hook, Place], Result]


class Journal(Protocol):
    def send(self, op: str) -> Mapping[str, object]: ...
    def subscribe(self, after: int = 0, *, wake: Callable[[], None] = ...): ...


def child(launcher: Sequence[str]) -> Execute:
    """The action as a process of its own. It gets the arguments as a list and no key."""
    def execute(hook: Hook, place: Place) -> Result:
        argv = [*launcher, *(("--rex-server", place.server) if place.server else ()), "rex", "run", hook.action,
                "--args", json.dumps(dict(hook.args)), "--session", place.session, "--block", place.block]
        env = rex_environment()
        if (home := os.environ.get("SYNTH_CODE_HOME")) is not None:
            env["SYNTH_CODE_HOME"] = home
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env,
                                           start_new_session=True)
            except OSError as error:
                return Result(Outcome.REFUSED, "launch_failed", type(error).__name__)
            try:
                code = process.wait(hook.timeout_seconds)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                return Result(Outcome.IN_DOUBT, "time_limit", f"Stopped after {hook.timeout_seconds} s")
            stream = out if code == 0 else err
            stream.seek(0)
            return _result(code, stream.read(LIMITS.rex_hook_reply_bytes))
    return execute


def _result(code: int, reply: bytes) -> Result:
    try:
        body = decode(reply)
    except ValueError:
        return Result(Outcome.REFUSED if code else Outcome.IN_DOUBT, "reply_damaged", f"Exit {code}")
    if code == 0 and body.get("complete", True) is True:
        return Result(Outcome.DONE)
    steps = body.get("steps")
    failed = [row for row in steps if isinstance(row, dict) and "error" in row] if isinstance(steps, list) else []
    error = failed[0]["error"] if failed else body.get("error")
    if not isinstance(error, dict):
        return Result(Outcome.REFUSED, "reply_damaged", f"Exit {code}")
    return Result(Outcome.REFUSED, clip_chars(str(error.get("code")), LIMITS.rex_refusal_code_chars_max),
                  shown(str(error.get("detail", ""))))


def shown(words: str) -> str:
    """Words from a refusal, without a secret or a path, short enough to list."""
    return clip_chars(_PATH.sub("…", redact_text(words)[0]), LIMITS.rex_lua_refusal_reason_chars)


def decide(hook: Hook, recent: Sequence[float], total: int, now: float, *, caused: bool = False) -> Skip | None:
    """Why this event does not run the hook, or None when it does."""
    if caused:
        return Skip.CAUSED_BY_HOOK
    if total >= hook.max_total:
        return Skip.TOTAL_LIMIT
    if recent and now - recent[-1] < hook.coalesce_seconds:
        return Skip.COALESCED
    if sum(now - at < hook.window_seconds for at in recent) >= hook.max_runs:
        return Skip.RATE_LIMIT
    return None


def _folder() -> Path:
    return action_file.home() / "hooks"


def _read(path: Path) -> tuple[bytes | None, dict]:
    try:
        raw = read(path)
        data = {"schema": _SCHEMA, "hooks": {}, "runs": []} if raw is None else decode(raw)
    except (OSError, ValueError) as error:
        raise RexActionRefused("damaged_record", "hooks", "The record of hook runs is damaged", cause=str(error)) from error
    if data.get("schema") != _SCHEMA or not isinstance(data.get("hooks"), dict) or not isinstance(data.get("runs"), list):
        raise RexActionRefused("damaged_record", "hooks", "The record of hook runs is damaged")
    return raw, data


class Watcher:
    """The hooks of one session, seen from the pane that shows it."""

    def __init__(self, place: Place, owner: Owner, execute: Execute, *, config: Path,
                 clock: Callable[[], float] = time.time):
        self.place, self.owner, self.execute, self.config, self.clock = place, owner, execute, config, clock
        self.name = key([str(owner.state), owner.run])[:32]
        self.path = _folder() / (self.name + ".json")

    def _edit(self, change: Callable[[dict], object]) -> object:
        with exclusive(_folder(), self.name):
            raw, data = _read(self.path)
            result = change(data)
            data["runs"] = data["runs"][-LIMITS.rex_hook_runs_kept:]
            replace(self.path, raw, canonical(data))
            return result

    def begin(self, tip: int) -> int:
        """Where to read from. A hook that is new here starts at the end: history never runs it."""
        on = [state for state in rex_hooks.load() if state.status is HookStatus.ON]

        def change(data: dict) -> int:
            data["hooks"] = {name: row for name, row in data["hooks"].items() if name in {s.hook.name for s in on}}
            after = [self._row(data, state, tip)["after"] for state in on]
            return max(min([tip, *after]), tip - LIMITS.rex_hook_backlog_events, 0)
        return self._edit(change)

    @staticmethod
    def _row(data: dict, state: HookState, tip: int) -> dict:
        row = data["hooks"].get(state.hook.name)
        if row is None or row["since"] != state.since:
            row = data["hooks"][state.hook.name] = {"since": state.since, "after": tip, "total": 0, "recent": []}
        return row

    def _claim(self, state: HookState, seq: int, kind: str, caused: bool) -> str | None:
        """Take this event for this hook. Two watchers, a replay and a restart all find it taken."""
        hook, now = state.hook, self.clock()

        def change(data: dict) -> str | None:
            row = self._row(data, state, seq - 1)
            if seq <= row["after"]:
                return None
            row["after"] = seq
            skip = decide(hook, row["recent"], row["total"], now, caused=caused)
            identity = f"{hook.name}:{state.since}:{seq}"
            data["runs"].append({
                "id": identity, "hook": hook.name, "event": kind, "seq": seq, "action": hook.action, "at": round(now, 3),
                "outcome": Outcome.STARTED if skip is None else Outcome.SKIPPED, "code": skip, "detail": None})
            if skip is not None:
                return None
            row["total"] += 1
            row["recent"] = [*(at for at in row["recent"] if now - at < hook.window_seconds), now][-hook.max_runs:]
            return identity
        return self._edit(change)

    def _settle(self, identity: str, result: Result) -> None:
        def change(data: dict) -> None:
            for row in data["runs"]:
                if row["id"] == identity:
                    row |= {"outcome": result.outcome, "code": result.code, "detail": result.detail,
                            "ms": round((self.clock() - row["at"]) * 1000)}
        self._edit(change)

    def _guard(self, hook: Hook) -> Result:
        """Look again just before the effect: the pane, safe mode and the switch may have changed."""
        if rex_module.status(self.config)["mode"] == rex_module.Mode.SAFE:
            return Result(Outcome.REFUSED, "safe_mode", "Rex safe mode runs no hook")
        try:
            if Scope.at(self.place).owner() != self.owner:
                return Result(Outcome.REFUSED, "stale_scope", "This pane shows another session now")
            if rex_hooks.named(hook.name).status is not HookStatus.ON:
                return Result(Outcome.REFUSED, "hook_off", "The hook was turned off")
            if rex_teach.current(self.owner) is not None:
                return Result(Outcome.REFUSED, "teaching_on", "A lesson records what the person does, so no hook runs")
        except RexActionRefused as refusal:
            return Result(Outcome.REFUSED, refusal.code, str(refusal))
        return self.execute(hook, self.place)

    def take(self, seq: int, kind: str, *, caused: bool = False) -> int:
        """Give one event to every hook that wants it. One hook's failure does not stop the next."""
        ran = 0
        for state in rex_hooks.load() if kind in EVENTS else ():
            if state.status is not HookStatus.ON or not state.hook.matches(kind, self.owner.workspace, self.owner.run):
                continue
            if (identity := self._claim(state, seq, kind, caused)) is not None:
                self._settle(identity, self._guard(state.hook))
                ran += 1
        return ran

    def watch(self, journal: Journal, stop: threading.Event) -> None:
        """Until STOP. What the session recorded while a hook ran counts as caused by it and runs nothing."""
        wake = threading.Event()
        caused: list[tuple[int, int]] = []
        with journal.subscribe(self.begin(int(journal.send("snapshot")["cursor"])), wake=wake.set) as frames:
            while not stop.is_set():
                wake.clear()
                for frame in frames.drain():
                    if frame["type"] == "refused":
                        raise frame["error"]
                    if frame["type"] != "event" or stop.is_set() or frame["event"]["kind"] not in EVENTS:
                        continue
                    seq = frame["event"]["seq"]
                    caused = [span for span in caused if seq <= span[1]]
                    before = int(journal.send("snapshot")["cursor"])
                    if self.take(seq, frame["event"]["kind"], caused=any(first < seq for first, _last in caused)):
                        caused.append((before, int(journal.send("snapshot")["cursor"])))
                wake.wait(LIMITS.rex_hook_poll_seconds)


def runs(name: str | None = None) -> list[dict]:
    """The last runs and skips, oldest first, over the sessions of this person."""
    folder = _folder()
    paths = sorted(folder.glob("*.json"), key=lambda p: p.lstat().st_mtime_ns) if folder.is_dir() else []
    rows = [row for path in paths[-LIMITS.rex_hook_sessions_listed:] for row in _read(path)[1]["runs"]]
    return sorted((row for row in rows if name in (None, row["hook"])), key=lambda row: row["at"])


def listing() -> dict[str, object]:
    """Every hook with its switch, its limits and how it last went, and what a hook can be made of."""
    past, rows = runs(), []
    for state in rex_hooks.load():
        mine = [row for row in past if row["hook"] == state.hook.name]
        ran = [row for row in mine if row["outcome"] != Outcome.SKIPPED]
        failed = [row for row in ran if row["outcome"] in (Outcome.REFUSED, Outcome.IN_DOUBT)]
        rows.append(state.hook.to_json() | {"status": state.status.value, "sha256": state.sha256,
                                           "last_run": ran[-1] if ran else None, "last_error": failed[-1] if failed else None,
                                           "last_skip": next((r for r in reversed(mine) if r["outcome"] == Outcome.SKIPPED), None)})
    return {"schema": rex_hooks.FILE_SCHEMA, "file": str(rex_hooks.file()), "hooks": rows,
            "events": {event.value: list(rex_hooks.events_of(event)) for event in rex_hooks.HookEvent},
            "actions": list(rex_hooks.allowed_actions()),
            "own_actions": [a.name for a in action_file.load_user().actions
                            if all(step.action in rex_hooks.allowed_actions() for step in a.steps)]}


def try_hook(name: str, place: Place, kind: str | None = None) -> dict[str, object]:
    """What a made-up event would do here now. Nothing runs and nothing is recorded."""
    state = rex_hooks.named(name)
    hook, owner = state.hook, Scope.at(place).owner()
    kind = kind or (hook.only or rex_hooks.events_of(hook.on))[0]
    if kind not in EVENTS:
        raise RexActionRefused("unknown_event", "hooks", f"There is no event {kind}")
    row = _read(_folder() / (key([str(owner.state), owner.run])[:32] + ".json"))[1]["hooks"].get(name)
    fresh = row is None or row["since"] != state.since
    skip = decide(hook, () if fresh else row["recent"], 0 if fresh else row["total"], time.time())
    return {"hook": name, "status": state.status.value, "event": kind, "matches": hook.matches(kind, owner.workspace, owner.run),
            "skip": skip, "preview": rex_action_run.preview(hook.action, dict(hook.args), place)}
