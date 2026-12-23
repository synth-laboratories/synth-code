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

A panel program that an outside agent asked for starts here too (:func:`start_panel`), under the same
confinement. Only a person's own decision on its card starts it (:func:`_person_decided`).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_code_plugins._sdk.backend_process import BackendRefused

from . import code_mode, panel_handoff
from .command_custody import WORKER_LEASE, lease
from .limits import LIMITS
from .panel_card import Network, PanelCardRefused, is_panel_card, panel_card
from .panel_handoff import HandoffRefused
from .script_sandbox import (
    CommandConfinement,
    CommandPathRefused,
    command_confinement,
    command_run_argv,
    command_search_path,
    prepare_command_writes,
)

__all__ = ("JOB_SCHEMA", "Card", "cancel", "cancel_job", "parse_card", "run_id", "start", "start_panel",
           "stream_id", "verify_dispatch")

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


def _require_program(program: str, cwd: Path) -> None:
    """Refuse a program that cannot start; the sandbox would only report a status of its own."""
    places = [cwd / program] if "/" in program else [Path(folder) / program for folder in command_search_path()]
    present = [path for path in places if path.is_file()]
    if not present:
        raise _refuse("command_not_found", program)
    if not any(os.access(path, os.X_OK) for path in present):
        raise _refuse("command_not_executable", program)


def start(workspace: Path, content: str, root: Path, operation: str, *, effect: str,
          home: Path | None = None, session: str | None = None, state: Path | None = None,
          automation: bool = False) -> dict:
    """Confine and start the approved command detached; return the ``started`` receipt.

    ROOT is the dispatch's exclusive retained directory (already created). HOME is whose
    credential locations the profile denies (default: this user's). STATE is the runtime state of
    WORKSPACE, of which the command reads job outputs only. With AUTOMATION, nothing the command
    left running outlives it: the next attempt must not run beside the last one.
    """
    card = parse_card(content)
    confinement = _confine(workspace, card, root, home, state)
    try:
        program = code_mode.program(
            card.program, workspace=confinement.workspace, session=session or operation, writes=card.writes,
        )
    except ValueError as error:
        raise _refuse(str(error), "host_confinement_required") from error
    environment = {"SYNTH_GRADE_REFS": str(confinement.tmp / "grade-refs")}
    return _launch(card, confinement, program, root, operation, effect, environment, ends_with_command=automation)


def start_panel(workspace: Path, content: str, digest: str, root: Path, operation: str, *, effect: str, state: Path,
                home: Path | None = None) -> dict:
    """Start the approved panel program with the card's DIGEST as a confined, detached job."""
    try:
        asked = panel_card(content)
        handoff = panel_handoff.read(state, effect, digest)
    except PanelCardRefused as error:
        raise _refuse(error.code, error.fault.value) from error
    except HandoffRefused as error:
        raise _refuse(error.code.value, error.cause) from error
    card = Card(asked.program, ".", asked.timeout_seconds, (), asked.network is Network.ON)
    confinement = replace(_confine(workspace, card, root, home, state), surface=handoff.surface)
    names = {*_environment(confinement), *handoff.environment}
    if names != set(asked.environment):
        raise _refuse("panel_environment_changed", "environment_names")
    private = panel_handoff.handoff_path(state, effect)
    return _launch(card, confinement, list(card.program), root, operation, effect, {}, ends_with_command=False,
                   private_environment=private)


def _confine(workspace: Path, card: Card, root: Path, home: Path | None, state: Path | None) -> CommandConfinement:
    tmp = root / "tmp"
    tmp.mkdir(mode=0o700)
    (root / "glyph").mkdir(mode=0o700)
    try:
        confinement = command_confinement(workspace, card.cwd, list(card.writes), tmp,
                                          home if home is not None else Path.home(), card.network, state=state)
        prepare_command_writes(confinement, bind=sys.platform == "linux")
    except CommandPathRefused as error:
        raise _refuse(error.code, error.path) from error
    return confinement


def _environment(confinement: CommandConfinement) -> dict[str, str]:
    return {"LC_ALL": "C", "HOME": str(confinement.home), "TMPDIR": str(confinement.tmp),
            "PATH": os.pathsep.join(command_search_path())}


def _launch(card: Card, confinement: CommandConfinement, program: list[str], root: Path, operation: str, effect: str,
            environment: dict[str, str], *, ends_with_command: bool, private_environment: Path | None = None) -> dict:
    """Write ``job.json`` and start its supervisor. PRIVATE_ENVIRONMENT names a file whose values only
    the supervisor reads: other commands may read ``job.json``."""
    stream, run = stream_id(operation), run_id(operation)
    try:
        argv = command_run_argv(confinement, program)
    except ValueError as error:
        raise _refuse(str(error), "host_confinement_required") from error
    _require_program(program[0], confinement.cwd)
    job = {
        "schema": JOB_SCHEMA, "operation": operation, "effect": effect, "run_id": str(run),
        "cwd": str(confinement.cwd), "timeout_seconds": card.timeout_seconds, "network": card.network,
        "stop_grace_seconds": LIMITS.research_job_stop_grace_seconds,
        "read_chunk_bytes": LIMITS.research_job_read_chunk_bytes,
        "output_bytes_max": LIMITS.script_launch_output_bytes_max,
        "ends_with_command": ends_with_command,
        "writes": [str(path) for path in confinement.writes],
        # Together with the exit record's ended_ms: when this job could have produced a grade.
        "started_ms": time.time_ns() // 1_000_000,
        "env": {**_environment(confinement), **environment},
        "argv": argv,
        "private_environment": None if private_environment is None else str(private_environment),
    }
    (root / "job.json").write_text(json.dumps(job, separators=(",", ":")), encoding="utf-8")
    # Bind the isolated supervisor and its generated limits to this checkout.
    source = str(Path(__file__).resolve().parents[1])
    bootstrap = (
        "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
        "runpy.run_module('synth_code.command_supervisor', run_name='__main__', alter_sys=True)"
    )
    with (root / "worker.log").open("ab") as log, lease(root / WORKER_LEASE) as held:
        worker = subprocess.Popen(
            [sys.executable, "-I", "-c", bootstrap, source, str(root)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=root,
            env={"LC_ALL": "C"}, start_new_session=True, pass_fds=(held,),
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
# src/effect_delivery.rs READ_ONLY_COMMAND_ACTOR.
_READ_ONLY_RULE = "read_only_command"
# src/effect_delivery/decider.rs `Decider::Automation`.
_AUTOMATION_APPROVAL = "approved_automation"
# src/effect_delivery/decider.rs `Decider::Owner`: a person decided this one card.
_PERSON = "local_owner"
_CORE = {"kind": "agent", "id": "core"}
_OWNER = {"kind": "owner"}
_AUTOMATION = {"kind": "system", "reason": "automation"}


def verify_dispatch(client, effect: str, operation: str) -> dict:
    """Require Core's proposal, an approval of this exact digest and the engine's dispatch as
    OPERATION, in that order (like ``research_actions.verify_dispatch``); return the preview.
    A command of an automation the owner approved is proposed by the engine instead.
    The approval is the owner's, or the runtime's own rule on a card that is read-only.

    Raises BackendRefused(command_approval_invalid) naming the failed check.
    """
    return _checked_dispatch(client, effect, operation)[0]


def _checked_dispatch(client, effect: str, operation: str) -> tuple[dict, bool]:
    """:func:`verify_dispatch`'s preview, and whether an automation started the command."""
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
    if is_panel_card(str(preview.get("content"))):
        if proposed.get("actor_ref") != _OWNER:
            raise _refuse("command_approval_invalid", "panel_proposal_required")
        if not _person_decided(approved):
            raise _refuse("command_approval_invalid", "person_approval_required")
    elif not _proposal_authority(proposed, approved):
        raise _refuse("command_approval_invalid", "core_proposal_required")
    if not _approval_authority(approved, preview) or approved["payload"].get("digest") != preview.get("digest"):
        raise _refuse("command_approval_invalid", "owner_approval_digest")
    if dispatched.get("actor_ref") != {"kind": "engine"} or dispatched["payload"].get("op_id") != operation:
        raise _refuse("command_approval_invalid", "dispatch_operation")
    if not proposed["seq"] < approved["seq"] < dispatched["seq"]:
        raise _refuse("command_approval_invalid", "dispatch_order")
    return preview, approved["payload"].get("actor") == _AUTOMATION_APPROVAL


def _person_decided(approved: dict) -> bool:
    """Not a standing approval, an automation or a session mode: those are the owner's facts as well."""
    return approved.get("actor_ref") == _OWNER and approved["payload"].get("actor") == _PERSON


def _proposal_authority(proposed: dict, approved: dict) -> bool:
    """Core's own card, or a command the engine started under the owner's approval of an automation."""
    automation = approved["payload"].get("actor") == _AUTOMATION_APPROVAL
    if proposed.get("actor_ref") == _CORE:
        return not automation
    return automation and proposed.get("actor_ref") == {"kind": "engine"} and proposed.get("cause_ref") == _AUTOMATION


def _approval_authority(approved: dict, preview: dict) -> bool:
    """The owner's approval, or the runtime's read-only rule on a card this launcher also reads as read-only."""
    from .approvals import read_only_command

    if approved.get("actor_ref") == _OWNER:
        return True
    return (
        approved.get("actor_ref") == {"kind": "engine"}
        and approved["payload"].get("actor") == _READ_ONLY_RULE
        and read_only_command(str(preview.get("content")))
    )


def _deliver(state: Path, run: str, effect: str, operation: str) -> None:
    from .client import Client
    from .research_actions import _retained, _save

    with Client(state, run) as client:
        preview, automation = _checked_dispatch(client, effect, operation)
        workspace = Path(client.send("describe")["target"])
        root = _retained(state, operation)
        root.parent.mkdir(mode=0o700, exist_ok=True)
        root.mkdir(mode=0o700)  # Exclusive claim: an interrupted launch is reconciled, never rerun.
        content = preview["content"]
        if is_panel_card(content):
            started = start_panel(workspace, content, preview["digest"], root, operation, effect=effect, state=state)
        else:
            session = f"{state.resolve()}:{run}"
            started = start(workspace, content, root, operation, effect=effect, session=session, state=state,
                            automation=automation)
        _save(root, started)
    # The durable receipt already exists. Wait outside the journal transaction
    # and client connection, so long jobs retain normal cancellation and recovery.
    _wait_for_exit(root)


def _wait_for_exit(root: Path, window: float = 2.0) -> None:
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
