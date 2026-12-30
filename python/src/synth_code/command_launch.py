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
confinement. Only a person's own decision on its card starts it (:func:`person_decided`).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_code_plugins._sdk.backend_process import BackendRefused

from . import code_mode, command_reach, extra_folder, panel_handoff
from .command_card import boxed_command, read_only_command
from .command_custody import WORKER_LEASE, lease
from .command_network import CommandNetwork, Reach, refusal
from .egress_door import Door, door
from .egress_sites import SitesUnreadable, list_folders, sites_of
from .extra_folder import ExtraFolder
from .install_card import InstallCard, InstallCardInvalid
from .key_rule import KeyRule
from .key_services import Grant, GrantInvalid, grants_of
from .key_store import KeyStore, StoreFailed, keychain
from .limits import LIMITS
from .package_names import InstallRefused
from .panel_card import PanelCardRefused, is_panel_card, panel_card
from .panel_handoff import HandoffRefused
from .project_rules import RulesUnreadable, rules_of
from .script_sandbox import (
    CommandConfinement,
    CommandPathRefused,
    command_confinement,
    command_run_argv,
    command_search_path,
    prepare_command_writes,
    reach_mounts,
    shown_folders,
)

__all__ = ("JOB_SCHEMA", "Card", "cancel", "cancel_job", "parse_card", "person_decided", "run_id", "start", "start_panel",
           "stream_id", "verify_dispatch")

JOB_SCHEMA = "synth-code.command-job.v1"
_STAGE = "launch"
_CARD_FIELDS = {"tool", "approval", "command", "cwd", "timeout_seconds", "writes", "network"}
_CARD_OPTIONS = {"reach", "off_limits_reads", "sent_to", "keys", "install", "unchecked_install"}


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
    network: CommandNetwork
    project_only: bool = False
    off_limits_reads: tuple[str, ...] = ()
    keys: tuple[Grant, ...] = ()
    install: InstallCard | None = None
    unchecked_install: bool = False  # it brings in packages that nothing checked, so only the person starts it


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
    if (not isinstance(card, dict) or set(card) - _CARD_OPTIONS != _CARD_FIELDS or card["tool"] != "command_run"
            or card.get("reach", "project") != "project"):
        raise _refuse("command_card_invalid", "fields")
    timeout, writes, network = card["timeout_seconds"], card["writes"], card["network"]
    if type(timeout) is not int or not 1 <= timeout <= LIMITS.script_launch_timeout_seconds_max:
        raise _refuse("command_card_invalid", "timeout_seconds")
    if not isinstance(writes, list) or not all(isinstance(path, str) for path in writes):
        raise _refuse("command_card_invalid", "writes")
    reads = card.get("off_limits_reads", [])
    if not isinstance(reads, list) or not all(isinstance(path, str) for path in reads) or (reads and network != "off"):
        raise _refuse("command_card_invalid", "off_limits_reads")
    if network not in tuple(CommandNetwork) or not isinstance(card["cwd"], str):
        raise _refuse("command_card_invalid", "network_or_cwd")
    keys = card.get("keys", [])
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys) or (keys and (network == "on" or reads)):
        raise _refuse("command_card_invalid", "keys")
    try:
        grants = grants_of(keys)
    except GrantInvalid as error:
        raise _refuse("command_card_invalid", "keys") from error
    try:
        install = InstallCard.of(card["install"]) if "install" in card else None
    except InstallCardInvalid as error:
        raise _refuse("command_card_invalid", "install") from error
    if install is not None and (network != "listed" or keys):
        raise _refuse("command_card_invalid", "install")
    return Card(_program(card["command"]), card["cwd"], timeout, tuple(writes), CommandNetwork(network), "reach" in card,
                tuple(reads), grants, install, "unchecked_install" in card)


def _way(card: Card) -> CommandNetwork:
    """What a project's rule judges: a key leads out to its service also when no site is open."""
    return CommandNetwork.LISTED if card.keys and card.network is CommandNetwork.OFF else card.network


def _require_keys(grants: tuple[Grant, ...], store: Callable[[], KeyStore]) -> None:
    """Refuse a command whose key the person does not keep, before it starts."""
    if not grants:
        return
    try:
        kept = store()
        missing = next((grant.service for grant in grants if not kept.holds(grant.service.id)), None)
    except StoreFailed as error:
        raise _refuse("command_key_store_failed", str(error)) from error
    if missing is not None:
        raise _refuse("command_key_missing", f"No {missing.name} key is kept. The person adds one in a terminal: "
                                             f"synth-code command-keys add {missing.id}")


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
          automation: bool = False, extra: ExtraFolder | None = None, reach: Reach | None = None,
          person: bool = False, store: Callable[[], KeyStore] = keychain) -> dict:
    """Confine and start the approved command detached; return the ``started`` receipt.

    ROOT is the dispatch's exclusive retained directory (already created). HOME is whose
    credential locations the profile denies (default: this user's). STATE is the runtime state of
    WORKSPACE, of which the command reads job outputs only. With AUTOMATION, nothing the command
    left running outlives it: the next attempt must not run beside the last one. EXTRA is the folder
    outside WORKSPACE that the person gave the run. REACH is what the project's rule lets commands reach, None
    without a rule, and PERSON says that a person approved this one card (:func:`synth_code.command_network.refusal`).
    """
    card = parse_card(content)
    if reach is not None and (closed := refusal(_way(card), reach, person=person)) is not None:
        raise _refuse("command_network_closed", closed)
    _require_keys(card.keys, store)
    if card.unchecked_install and not person and not automation:
        raise _refuse("install_person_required", "Only the person can say yes to this install, on its own card")
    setup: dict[str, str] = {}
    if card.install is not None:
        try:
            setup = card.install.prepare(workspace, card.cwd, root.resolve() / "tmp", person=person)
        except InstallRefused as error:
            raise _refuse(error.code, str(error)) from error
    confinement = _confine(workspace, card, root, home, state, extra)
    try:
        program = code_mode.program(
            card.program, workspace=confinement.workspace, session=session or operation, writes=card.writes,
        )
    except ValueError as error:
        raise _refuse(str(error), "host_confinement_required") from error
    environment = {"SYNTH_GRADE_REFS": str(confinement.tmp / "grade-refs"), **setup}
    started = _launch(card, confinement, program, root, operation, effect, environment, ends_with_command=automation)
    if card.install is not None:
        try:
            card.install.let_in(workspace / card.cwd, home)
        except (OSError, ValueError) as error:  # The next install only asks once more.
            print(f"packages_not_noted cause={type(error).__name__}", file=sys.stderr)
    return started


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
    card = Card(asked.program, ".", asked.timeout_seconds, (), CommandNetwork(asked.network.value))
    confinement = replace(_confine(workspace, card, root, home, state), surface=handoff.surface)
    names = {*_environment(confinement), *handoff.environment}
    if names != set(asked.environment):
        raise _refuse("panel_environment_changed", "environment_names")
    private = panel_handoff.handoff_path(state, effect)
    return _launch(card, confinement, list(card.program), root, operation, effect, {}, ends_with_command=False,
                   private_environment=private)


def _confine(workspace: Path, card: Card, root: Path, home: Path | None, state: Path | None,
             extra: ExtraFolder | None = None) -> CommandConfinement:
    tmp = root / "tmp"
    tmp.mkdir(mode=0o700)
    (root / "glyph").mkdir(mode=0o700)
    try:
        confinement = command_confinement(workspace, card.cwd, list(card.writes), tmp,
                                          home if home is not None else Path.home(), card.network is CommandNetwork.ON, state=state,
                                          extra=None if card.project_only else extra,
                                          project_only=card.project_only, off_limits_reads=card.off_limits_reads)
        prepare_command_writes(confinement, bind=sys.platform == "linux")
    except CommandPathRefused as error:
        raise _refuse(error.code, error.path) from error
    return confinement


def _environment(confinement: CommandConfinement) -> dict[str, str]:
    return {"LC_ALL": "C", "HOME": str(confinement.home), "TMPDIR": str(confinement.tmp),
            "PATH": os.pathsep.join(command_search_path()),
            **(command_reach.ENVIRONMENT if confinement.project_only else {})}


def _launch(card: Card, confinement: CommandConfinement, program: list[str], root: Path, operation: str, effect: str,
            environment: dict[str, str], *, ends_with_command: bool, private_environment: Path | None = None) -> dict:
    """:func:`_supervise` the program, with a way to the listed sites or to a key's service when the card says so."""
    if card.network is not CommandNetwork.LISTED and not card.keys:
        return _supervise(card, confinement, program, root, operation, effect, environment,
                          ends_with_command=ends_with_command, private_environment=private_environment)
    lists = list_folders(confinement.home) if card.network is CommandNetwork.LISTED else None
    try:
        if lists is not None:
            sites_of(confinement.workspace, lists)
    except SitesUnreadable as error:
        raise _refuse("command_sites_unreadable", str(error)) from error
    rule = KeyRule.here(confinement.workspace, confinement.home) if card.keys else None
    try:
        with door() as opened:
            return _supervise(card, replace(confinement, way_out=opened), program, root, operation, effect, environment,
                              ends_with_command=ends_with_command, private_environment=private_environment,
                              egress=(opened, opened.job(confinement.workspace, lists, tuple(map(str, card.keys)), rule,
                                                          None if card.install is None else card.install.manager.ecosystem.sites)))
    except OSError as error:
        raise _refuse("command_way_out_unavailable", type(error).__name__) from error


def _write_json_atomic(path: Path, payload: object) -> None:
    descriptor, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def _supervise(card: Card, confinement: CommandConfinement, program: list[str], root: Path, operation: str, effect: str,
               environment: dict[str, str], *, ends_with_command: bool, private_environment: Path | None,
               egress: tuple[Door, dict[str, object]] | None = None) -> dict:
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
        "cwd": str(confinement.cwd), "timeout_seconds": card.timeout_seconds, "network": confinement.network,
        "egress": None if egress is None else egress[1],
        "stop_grace_seconds": LIMITS.research_job_stop_grace_seconds,
        "read_chunk_bytes": LIMITS.research_job_read_chunk_bytes,
        "output_bytes_max": LIMITS.script_launch_output_bytes_max,
        "ends_with_command": ends_with_command,
        "writes": [str(path) for path in confinement.writes],
        # Together with the exit record's ended_ms: when this job could have produced a grade.
        "started_ms": time.time_ns() // 1_000_000,
        "env": {**_environment(confinement), **environment},
        "argv": argv,
        "shown": [str(path) for path in shown_folders(confinement)],
        "reach": reach_mounts(confinement),
        "private_environment": None if private_environment is None else str(private_environment),
    }
    _write_json_atomic(root / "job.json", job)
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
            env={"LC_ALL": "C"}, start_new_session=True,
            pass_fds=(held, *(() if egress is None else egress[0].descriptors)),
        )
    pending = root / "worker.pid.tmp"
    pending.write_text(str(worker.pid), encoding="utf-8")
    pending.replace(root / "worker.pid")
    return {"effect": effect, "status": "started", "job": operation,
            "timeout_seconds": card.timeout_seconds, "network": _way(card) is not CommandNetwork.OFF,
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
# src/effect_delivery.rs REVIEWER_ACTOR, and src/auto_approve.rs REVIEWED: the fact with its reason.
_REVIEWER = "auto_approve"
_REVIEWED = "auto_approve.reviewed"
# src/effect_delivery/decider.rs `Decider::Automation`.
_AUTOMATION_APPROVAL = "approved_automation"
# src/effect_delivery/decider.rs `Decider::Owner`: a person decided this one card.
_PERSON = "local_owner"
_CORE = {"kind": "agent", "id": "core"}
_OWNER = {"kind": "owner"}
_AUTOMATION = {"kind": "system", "reason": "automation"}

# The worker has a 50 s delivery limit. A foreground research turn can collect
# both sides of a short offline experiment before the provider has to poll.
_INLINE_SECONDS = LIMITS.command_inline_seconds
_RESEARCH_SECONDS = LIMITS.command_research_inline_seconds


def verify_dispatch(client, effect: str, operation: str) -> dict:
    """Require Core's proposal, an approval of this exact digest and the engine's dispatch as
    OPERATION, in that order (like ``research_actions.verify_dispatch``); return the preview.
    A command of an automation the owner approved is proposed by the engine instead.
    The approval is the owner's, the runtime's own rule on a card that is read-only, or the journaled yes of the
    reviewer that the person switched on.

    Raises BackendRefused(command_approval_invalid) naming the failed check.
    """
    return _checked_dispatch(client, effect, operation).preview


@dataclass(frozen=True, slots=True)
class _Dispatch:
    """:func:`verify_dispatch`'s preview, and who let the command start: an AUTOMATION, or a PERSON on this card."""

    preview: dict
    automation: bool
    person: bool
    inline_seconds: float


def _checked_dispatch(client, effect: str, operation: str) -> _Dispatch:
    from .history import events

    preview = client.send("preview", effect=effect)
    if preview.get("phase") != "dispatching":
        raise _refuse("command_approval_invalid", "effect_phase")
    rows = {}
    reviews: dict[int, dict] = {}
    subagents: set[str] = set()
    research_inputs: set[int] = set()
    research_turns: set[str] = set()
    for row in events(client):
        kind = row["kind"]
        payload = row["payload"]
        # Match the typed owner action and its direct Core reservation. A goal
        # in the transcript or a later timer never changes the launch window.
        if kind == "input.received" and row.get("actor_ref") == _OWNER and payload.get("target") == "core":
            if type(payload.get("research_revision")) is int:
                research_inputs.add(row["seq"])
        elif kind == "turn.reserved" and payload.get("role") == "core" and row.get("cause") in research_inputs:
            if isinstance(turn := row.get("turn"), str) and turn:
                research_turns.add(turn)
        elif kind == "node.opened" and payload.get("class") == "subagent" and isinstance(payload.get("node"), str):
            subagents.add(payload["node"])
        elif kind == _REVIEWED and payload.get("effect") == effect:
            reviews[row["seq"]] = row
        elif kind in _EFFECT_KINDS and payload.get("effect") == effect:
            rows[kind] = row
    proposed, approved, dispatched = (rows.get(kind) for kind in _EFFECT_KINDS)
    if proposed is None or approved is None or dispatched is None:
        raise _refuse("command_approval_invalid", "dispatch_events_missing")
    if is_panel_card(str(preview.get("content"))):
        if proposed.get("actor_ref") != _OWNER:
            raise _refuse("command_approval_invalid", "panel_proposal_required")
        if not person_decided(approved):
            raise _refuse("command_approval_invalid", "person_approval_required")
    elif not _proposal_authority(proposed, approved, subagents=subagents):
        raise _refuse("command_approval_invalid", "core_proposal_required")
    if not _approval_authority(approved, preview, reviews) or approved["payload"].get("digest") != preview.get("digest"):
        raise _refuse("command_approval_invalid", "owner_approval_digest")
    if dispatched.get("actor_ref") != {"kind": "engine"} or dispatched["payload"].get("op_id") != operation:
        raise _refuse("command_approval_invalid", "dispatch_operation")
    if not proposed["seq"] < approved["seq"] < dispatched["seq"]:
        raise _refuse("command_approval_invalid", "dispatch_order")
    actor = approved["payload"].get("actor")
    research = (actor == _READ_ONLY_RULE and approved.get("actor_ref") == {"kind": "engine"}
                and proposed.get("actor_ref") == _CORE and proposed.get("turn") in research_turns)
    return _Dispatch(preview, actor == _AUTOMATION_APPROVAL, person_decided(approved),
                     _RESEARCH_SECONDS if research else _INLINE_SECONDS)


def _reach(workspace: Path) -> Reach | None:
    """How far the person's rule lets a command of WORKSPACE go; None where no rule says."""
    try:
        return rules_of(workspace).network.reach
    except RulesUnreadable as error:
        raise _refuse("command_project_rules_unreadable", str(error)) from error


def person_decided(approved: dict) -> bool:
    """Not a standing approval, an automation or a session mode: those are the owner's facts as well."""
    return approved.get("actor_ref") == _OWNER and approved["payload"].get("actor") == _PERSON


def _proposal_authority(proposed: dict, approved: dict, *, subagents: set[str] | frozenset[str] = frozenset()) -> bool:
    """Core or a journaled delegated subagent's card, or a command started under an approved automation."""
    automation = approved["payload"].get("actor") == _AUTOMATION_APPROVAL
    actor = proposed.get("actor_ref")
    if actor == _CORE or (
        isinstance(actor, dict) and actor.get("kind") == "agent" and actor.get("id") in subagents
    ):
        return not automation
    return automation and actor == {"kind": "engine"} and proposed.get("cause_ref") == _AUTOMATION


def _approval_authority(approved: dict, preview: dict, reviews: Mapping[int, dict]) -> bool:
    """The owner's approval, or one of the runtime's two on a card that this launcher also reads as allowed for it."""
    if approved.get("actor_ref") == _OWNER:
        return True
    if approved.get("actor_ref") != {"kind": "engine"}:
        return False
    content = str(preview.get("content"))
    match approved["payload"].get("actor"):
        case actor if actor == _READ_ONLY_RULE:
            return read_only_command(content)
        case actor if actor == _REVIEWER:
            review = reviews.get(approved["payload"].get("review"))
            return review is not None and boxed_command(content) and _said_yes(review, approved)
        case _:
            return False


def _said_yes(review: dict, approved: dict) -> bool:
    """Whether REVIEW is the engine's record of a yes to exactly this action, made before the approval."""
    payload = review["payload"]
    return (review.get("actor_ref") == {"kind": "engine"} and review["seq"] < approved["seq"]
            and payload.get("digest") == approved["payload"].get("digest")
            and payload.get("decided") == {"decision": "runs"})


def _extra_folder(client, content: str) -> ExtraFolder | None:
    """The run's folder outside the workspace, asked for only when the card names a path there."""
    card = parse_card(content)
    named = any(path.startswith("/") for path in (card.cwd, *card.writes))
    return extra_folder.current(client) if named else None


def _deliver(state: Path, run: str, effect: str, operation: str) -> None:
    from .client import Client
    from .research_receipt import operation_root, save_receipt

    with Client(state, run) as client:
        dispatch = _checked_dispatch(client, effect, operation)
        preview, automation = dispatch.preview, dispatch.automation
        workspace = Path(client.send("describe")["target"])
        root = operation_root(state, operation)
        root.parent.mkdir(mode=0o700, exist_ok=True)
        root.mkdir(mode=0o700)  # Exclusive claim: an interrupted launch is reconciled, never rerun.
        content = preview["content"]
        if is_panel_card(content):
            started = start_panel(workspace, content, preview["digest"], root, operation, effect=effect, state=state)
        else:
            session = f"{state.resolve()}:{run}"
            started = start(workspace, content, root, operation, effect=effect, session=session, state=state,
                            automation=automation, extra=None if automation else _extra_folder(client, content),
                            reach=_reach(workspace), person=dispatch.person)
        save_receipt(root, started)
    # The durable receipt already exists. Wait outside the journal transaction
    # and client connection, so long jobs retain normal cancellation and recovery.
    _wait_for_exit(root, window=dispatch.inline_seconds)


def _wait_for_exit(root: Path, window: float = _INLINE_SECONDS) -> None:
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
