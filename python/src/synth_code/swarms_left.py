"""The swarms of before, from any version: see them, stop one that runs, close one whose process is gone.

It needs none of the modules that run swarms, so it also stands in an edition without them.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .limits import LIMITS
from .swarm_guard import CONFIRM_SECONDS, TERM_SECONDS, Family, process_table, started_at
from .synth_home import synth_home

__all__ = (
    "SwarmsLeftError",
    "close",
    "earlier_page",
    "earlier_rows",
    "ended_row",
    "register",
    "run",
    "running",
    "stop",
)

_V1: Final = "synth.jesterky-swarm.v1"
_V2: Final = "synth.jesterky-swarm.v2"
_LOST: Final = "ended without a result"
_NO_PAYER: Final = "Not recorded"
_LIVE: Final = frozenset({"pending", "running"})


class SwarmsLeftError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass(frozen=True, slots=True)
class _Left:
    """A swarm whose record has no end. IDENTITY is its process in version 1, where that is proven to run."""

    path: Path
    snapshot: dict[str, Any]
    runs: bool
    identity: tuple[int, int] | None = None


def register(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("words", nargs=argparse.REMAINDER, metavar="list | cancel ID | close ID")


def run(words: Sequence[str]) -> int:
    """`list`, `cancel ID` and `close ID`. Everything else is refused in words."""
    root = synth_home() / "swarms"
    match list(words):
        case ["list"]:
            found = tuple(_unended(root))
            if not found:
                print("No swarm runs.")
            for left in found:
                goal = str(left.snapshot.get("goal", ""))[: LIMITS.swarm_goal_listed_chars_max]
                print(f"{left.path.stem:26s} {'running' if left.runs else _LOST:24s} {goal}")
        case ["cancel", swarm_id]:
            print(f"{swarm_id} {stop(root, swarm_id)}")
        case ["close", swarm_id]:
            close(root, swarm_id)
            print(f"{swarm_id} closed")
        case _:
            raise SwarmsLeftError(
                "swarms_not_offered",
                "This version starts no swarms. `swarm list` shows those without an end; "
                "`swarm cancel ID` stops one that runs, `swarm close ID` closes one whose process is gone.",
            )
    return 0


def running(root: Path) -> tuple[str, ...]:
    """The names of the swarms, of any version, whose process is proven to run."""
    return tuple(left.path.stem for left in _unended(root) if left.runs)


def earlier_rows(root: Path, workspace: str, run: str | None) -> list[dict[str, Any]]:
    """Version 1 swarms of this project or thread that have no end yet, as rows of the app."""
    project = str(Path(workspace).expanduser().resolve())
    return [
        _row(left.snapshot, left.path.stem, *(("Running", "") if left.runs else ("Pending", _LOST.capitalize())))
        for left in _unended(root)
        if left.snapshot["schema"] == _V1
        and (left.snapshot.get("workspace") == project or run is not None and left.snapshot.get("run") == run)
    ]


def ended_row(root: Path, swarm_id: str) -> dict[str, Any]:
    """The row of a version 1 swarm after it was stopped or closed."""
    snapshot = json.loads((root / f"{swarm_id}.json").read_text(encoding="utf-8"))
    word = "Cancelled" if snapshot["state"] == "cancelled" else "Failed"
    return _row(snapshot, swarm_id, word, str(snapshot["activity"]))


def _row(snapshot: Mapping[str, Any], swarm_id: str, status: str, activity: str) -> dict[str, Any]:
    config = snapshot.get("config")
    config = config if isinstance(config, dict) else {}
    return {
        "id": swarm_id,
        "parent": "core",
        "group": "swarm",
        "name": str(snapshot.get("name") or "Earlier swarm")[: LIMITS.swarm_name_chars_max],
        "status": status,
        "elapsed_ms": 0,
        "goal": str(snapshot.get("goal", ""))[: LIMITS.swarm_goal_shown_chars_max],
        "activity": activity,
        "result": "",
        "output": [],
        "settings": {
            "harness": str(config.get("harness") or ""),
            "model": str(config.get("model") or ""),
            "payer": _NO_PAYER,
        },
        "progress": {"output": []},
    }


def earlier_page(row: Mapping[str, Any]) -> dict[str, Any]:
    """The page of such a row. Its version kept no account and no log that could be shown."""
    return {**row, "payer": {"label": _NO_PAYER}, "state_path": [], "artifacts": [], "workers": []}


def _unended(root: Path) -> Iterator[_Left]:
    table = process_table()
    for path in sorted(root.glob("*.json")):
        try:
            if path.stat().st_size > LIMITS.swarm_record_bytes_max:
                continue
            found = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, RecursionError, ValueError):
            continue
        if not isinstance(found, dict) or found.get("state") not in _LIVE:
            continue
        if found.get("schema") == _V2:
            yield _Left(path, found, _works(root / path.stem))
        elif found.get("schema") == _V1:
            pid, written = found.get("worker_pid"), found.get("started_ms")
            process = table.get(pid) if type(pid) is int else None
            # A number alone may belong to another program by now. Its start time has to fit too.
            runs = (
                process is not None
                and type(written) is int
                and process.group == process.pid
                and 0 <= started_at(process) - written / 1_000 <= LIMITS.swarm_left_start_seconds_max
            )
            yield _Left(path, found, runs, process.identity if runs and process is not None else None)


def _works(folder: Path) -> bool:
    """Whether the process of a version 2 swarm runs, or a worker of it: each holds its lock until it ends."""
    return _held(folder / "run.lock") or _held(folder / "tree.lock")


def _held(lock: Path) -> bool:
    try:
        descriptor = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def _named(root: Path, swarm_id: str) -> _Left:
    left = next((left for left in _unended(root) if left.path.stem == swarm_id), None)
    if left is None:
        raise SwarmsLeftError("swarm_not_running", f"No swarm {swarm_id} runs.")
    return left


def close(root: Path, swarm_id: str) -> None:
    """Write the end of a swarm whose process is gone. One that runs has to be stopped."""
    left = _named(root, swarm_id)
    if left.runs:
        raise SwarmsLeftError("swarm_still_runs", f"{swarm_id} still runs. Cancel it instead.")
    _write_end(left, "failed", _LOST.capitalize())


def stop(root: Path, swarm_id: str) -> str:
    """Stop a swarm, or close it when nothing of it runs. Returns the word for what was done."""
    left = _named(root, swarm_id)
    if not left.runs:
        close(root, swarm_id)
        return "closed"
    if left.identity is None:
        stopped = _ask(root / swarm_id)
    elif stopped := Family([left.identity]).end() == 0:
        _write_end(left, "cancelled", "Cancelled")
    if not stopped:
        raise SwarmsLeftError("stop_not_confirmed", f"{swarm_id} did not stop; some of its processes may still run.")
    return "stopped"


def _ask(folder: Path) -> bool:
    """Version 2 ends its workers itself once this file is there. Whether it did in time."""
    os.close(os.open(folder / "cancel", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    until = time.monotonic() + 2 * (TERM_SECONDS + CONFIRM_SECONDS)
    while _works(folder):
        if time.monotonic() >= until:
            return False
        time.sleep(0.05)
    return True


def _write_end(left: _Left, state: str, why: str) -> None:
    """Nobody of the swarm is left to write its end down, and it would be shown as unfinished for ever."""
    ended = left.snapshot | {"state": state, "activity": why, "cancel_requested": state == "cancelled"}
    ended |= {"result": ended.get("result") or why, "finished_ms": int(time.time() * 1000)}
    for node in (ended.get("nodes") or {}).values():
        if node.get("status") in _LIVE:
            node.update({"status": "cancelled", "activity": why})
    descriptor, name = tempfile.mkstemp(dir=left.path.parent, prefix=".swarm-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(ended, stream, indent=2, ensure_ascii=False)
        os.replace(name, left.path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name)
