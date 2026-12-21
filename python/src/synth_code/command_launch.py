"""Start an owner-approved `command_run` card as a confined, detached job (SYN-6712).

Delivery runs ``python -I -m synth_code.command_launch deliver <state> <run> <effect> <operation>``
after the runtime moved the effect to ``dispatching``. The adapter re-reads the effect from the
runtime (never from its argv), so the card it runs is the card the owner approved: its digest
binds command, cwd, timeout, writes and network (``src/command_run.rs``).

:func:`start` resolves the card's paths (:func:`synth_code.script_sandbox.command_confinement`),
builds the confined argv (seatbelt on macOS, Bubblewrap on Linux), writes ``job.json`` and starts
:mod:`synth_code.command_supervisor` in its own session. The supervisor runs the command in its
own process group, so a timeout kills the whole tree, and records ``exit.json``. The settle receipt
is ``{"status": "started", ...}``, like ``script_launch``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_code_plugins._sdk.backend_process import BackendRefused

from . import code_mode
from .limits import LIMITS
from .script_sandbox import (
    CommandPathRefused,
    command_confinement,
    command_run_argv,
    command_search_path,
    prepare_command_writes,
)

__all__ = ("JOB_SCHEMA", "Card", "cancel", "cancel_job", "parse_card", "run_id", "start", "stream_id", "verify_dispatch")

JOB_SCHEMA = "synth-code.command-job.v1"
_STAGE = "launch"
_CARD_FIELDS = {"tool", "approval", "command", "cwd", "timeout_seconds", "writes", "network"}


def stream_id(operation: str) -> str:
    """The Glyph stream one command job registers (``src/command_run.rs`` ``stream_id``)."""
    return f"command-{operation[:LIMITS.command_stream_prefix_chars]}"


def run_id(operation: str) -> UUID:
    """The Glyph run the job's supervisor closes."""
    return uuid5(NAMESPACE_URL, "synth-code/command/" + operation)


def _refuse(code: str, cause: str) -> BackendRefused:
    return BackendRefused(code, _STAGE, cause)


@dataclass(frozen=True, slots=True)
class Card:
    """The approved card's fields, as ``CommandCard`` (src/command_run.rs) serialises them."""

    program: tuple[str, ...]
    cwd: str
    timeout_seconds: int
    writes: tuple[str, ...]
    network: bool


def _program(command: object) -> tuple[str, ...]:
    match command:
        case {"kind": "argv", "argv": [str(), *_] as argv} if all(isinstance(a, str) for a in argv):
            return tuple(argv)
        case {"kind": "shell", "command": str(text)} if text.strip():
            return ("/bin/sh", "-c", text)
    raise _refuse("command_card_invalid", "command")


def parse_card(content: str) -> Card:
    """The card the owner approved. Raises BackendRefused(command_card_invalid)."""
    try:
        card = json.loads(content)
    except ValueError as error:
        raise _refuse("command_card_invalid", "json") from error
    if not isinstance(card, dict) or set(card) != _CARD_FIELDS or card["tool"] != "command_run":
        raise _refuse("command_card_invalid", "fields")
    timeout, writes, network = card["timeout_seconds"], card["writes"], card["network"]
    if type(timeout) is not int or not 1 <= timeout <= LIMITS.script_launch_timeout_seconds_max:
        raise _refuse("command_card_invalid", "timeout_seconds")
    if not isinstance(writes, list) or not all(isinstance(path, str) for path in writes):
        raise _refuse("command_card_invalid", "writes")
    if network not in ("off", "on") or not isinstance(card["cwd"], str):
        raise _refuse("command_card_invalid", "network_or_cwd")
    return Card(_program(card["command"]), card["cwd"], timeout, tuple(writes), network == "on")


def start(workspace: Path, content: str, root: Path, operation: str, *, effect: str,
          home: Path | None = None, session: str | None = None) -> dict:
    """Confine and start the approved command detached; return the ``started`` receipt.

    ROOT is the dispatch's exclusive retained directory (already created). HOME is whose
    credential locations the profile denies (default: this user's).
    """
    card = parse_card(content)
    tmp = root / "tmp"
    tmp.mkdir(mode=0o700)
    (root / "glyph").mkdir(mode=0o700)
    stream, run = stream_id(operation), run_id(operation)
    try:
        confinement = command_confinement(workspace, card.cwd, list(card.writes), tmp,
                                          home if home is not None else Path.home(), card.network)
        prepare_command_writes(confinement, bind=sys.platform == "linux")
    except CommandPathRefused as error:
        raise _refuse(error.code, error.path) from error
    try:
        program = code_mode.program(
            card.program, workspace=confinement.workspace, session=session or operation, writes=card.writes,
        )
        argv = command_run_argv(confinement, program)
    except ValueError as error:
        raise _refuse(str(error), "host_confinement_required") from error
    job = {
        "schema": JOB_SCHEMA, "operation": operation, "effect": effect, "run_id": str(run),
        "cwd": str(confinement.cwd), "timeout_seconds": card.timeout_seconds, "network": card.network,
        "stop_grace_seconds": LIMITS.research_job_stop_grace_seconds,
        "read_chunk_bytes": LIMITS.research_job_read_chunk_bytes,
        "output_bytes_max": LIMITS.script_launch_output_bytes_max,
        "writes": [str(path) for path in confinement.writes],
        "env": {"LC_ALL": "C", "HOME": str(confinement.home), "TMPDIR": str(confinement.tmp),
                "SYNTH_GRADE_REFS": str(confinement.tmp / "grade-refs"),
                "PATH": os.pathsep.join(command_search_path())},
        "argv": argv,
    }
    (root / "job.json").write_text(json.dumps(job, separators=(",", ":")), encoding="utf-8")
    # Bind the isolated supervisor and its generated limits to this checkout.
    source = str(Path(__file__).resolve().parents[1])
    bootstrap = (
        "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
        "runpy.run_module('synth_code.command_supervisor', run_name='__main__', alter_sys=True)"
    )
    with (root / "worker.log").open("ab") as log:
        worker = subprocess.Popen(
            [sys.executable, "-I", "-c", bootstrap, source, str(root)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=root,
            env={"LC_ALL": "C"}, start_new_session=True,
        )
    pending = root / "worker.pid.tmp"
    pending.write_text(str(worker.pid), encoding="utf-8")
    pending.replace(root / "worker.pid")
    return {"effect": effect, "status": "started", "job": operation,
            "timeout_seconds": card.timeout_seconds, "network": card.network,
            "stream": stream, "window_ms": LIMITS.script_launch_window_ms, "run_id": str(run)}


def cancel(root: Path) -> bool:
    """Ask a running job's supervisor to kill its process group and record ``command_cancelled``.

    Returns False when the job already ended (``exit.json`` exists) or its worker is gone.
    """
    if (root / "exit.json").exists():
        return False
    try:
        pid = int((root / "worker.pid").read_text(encoding="utf-8").strip())
    except FileNotFoundError as error:
        raise _refuse("command_cancel_unavailable", "worker_pid_missing") from error
    if pid <= 1:
        raise _refuse("command_cancel_unavailable", "worker_pid_invalid")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    return True


def cancel_job(state: Path, operation: str) -> bool | None:
    """The user cancel path: cancel the command job OPERATION of the runtime at STATE.

    Returns None when OPERATION names no command job there (the caller then treats it as a turn
    id), else :func:`cancel`'s answer. The job root is ``<state>/research-effects/<operation>``,
    the dispatch's retained effect root, and must hold this launcher's ``job.json``.
    """
    if not operation or not all(c.isalnum() or c in "-_" for c in operation):
        return None
    root = state / "research-effects" / operation
    try:
        job = json.loads((root / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(job, dict) or job.get("schema") != JOB_SCHEMA or job.get("operation") != operation:
        return None
    return cancel(root)


_EFFECT_KINDS = ("effect.proposed", "effect.approved", "effect.dispatching")


def verify_dispatch(client, effect: str, operation: str) -> dict:
    """Require Core's proposal, the owner's approval of this exact digest and the engine's dispatch
    as OPERATION, in that order (like ``research_actions.verify_dispatch``); return the preview.

    Raises BackendRefused(command_approval_invalid) naming the failed check.
    """
    from .history import events

    preview = client.send("preview", effect=effect)
    if preview.get("phase") != "dispatching":
        raise _refuse("command_approval_invalid", "effect_phase")
    rows = {}
    for row in events(client):
        if row["kind"] in _EFFECT_KINDS and row["payload"].get("effect") == effect:
            rows[row["kind"]] = row
    proposed, approved, dispatched = (rows.get(kind) for kind in _EFFECT_KINDS)
    if proposed is None or approved is None or dispatched is None:
        raise _refuse("command_approval_invalid", "dispatch_events_missing")
    if proposed.get("actor_ref") != {"kind": "agent", "id": "core"}:
        raise _refuse("command_approval_invalid", "core_proposal_required")
    if approved.get("actor_ref") != {"kind": "owner"} or approved["payload"].get("digest") != preview.get("digest"):
        raise _refuse("command_approval_invalid", "owner_approval_digest")
    if dispatched.get("actor_ref") != {"kind": "engine"} or dispatched["payload"].get("op_id") != operation:
        raise _refuse("command_approval_invalid", "dispatch_operation")
    if not proposed["seq"] < approved["seq"] < dispatched["seq"]:
        raise _refuse("command_approval_invalid", "dispatch_order")
    return preview


def _deliver(state: Path, run: str, effect: str, operation: str) -> None:
    from .client import Client
    from .research_actions import _retained, _save

    with Client(state, run) as client:
        preview = verify_dispatch(client, effect, operation)
        workspace = Path(client.send("describe")["target"])
        root = _retained(state, operation)
        root.parent.mkdir(mode=0o700, exist_ok=True)
        root.mkdir(mode=0o700)  # Exclusive claim: an interrupted launch is reconciled, never rerun.
        session = f"{state.resolve()}:{run}"
        _save(root, start(workspace, preview["content"], root, operation, effect=effect, session=session))
    # The durable receipt already exists. Wait outside the journal transaction
    # and client connection, so long jobs retain normal cancellation and recovery.
    _wait_for_exit(root)


def _wait_for_exit(root: Path, window: float = 2.0) -> None:
    import time

    deadline = time.monotonic() + window
    while not (root / "exit.json").exists():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.025, remaining))


def main(argv: list[str]) -> int:
    if len(argv) != 5 or argv[0] != "deliver":
        raise ValueError("usage: deliver <state> <run> <effect> <operation>")
    _, state, run, effect, operation = argv
    try:
        _deliver(Path(state), run, effect, operation)
    except BackendRefused as error:
        print(json.dumps(error.payload()), flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
