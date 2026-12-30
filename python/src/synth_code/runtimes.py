"""See and stop the workspace runtimes running on this machine (SYN-6658).

Every workspace gets its own ``synth-code-runtime``. The client starts it detached so a turn, an
effect or a launched script can finish after the terminal closes. Current runtimes exit on their
own once no client is connected and no work is in flight (``src/runtime_idle.rs``). Runtimes from
older builds never exit, and a runtime blocks ``synth-code update`` while it runs.

``synth-code runtimes`` lists each running runtime: its workspace, pid, connected clients, time
since its last client, and the work it has in flight. ``synth-code runtimes stop`` stops one
workspace's runtime, every runtime with no client and no work (``--idle``), or every runtime with
no work in flight (``--all``). A runtime with work in flight is refused unless ``--force`` is given.

A stop is authenticated the same way as the installer's: ``describe`` over the runtime's private
socket must name the expected workspace, and the signal goes to the socket's kernel-reported peer.
``installer.py`` ships standalone and keeps its own copy of that handshake.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sqlite3
import struct
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from enum import Enum, StrEnum
from pathlib import Path

from .limits import LIMITS
from .terminal_output import print_text
from .transport import connect_socket

PACKAGE = "synth-code"
SOCKET_TIMEOUT_SECONDS = LIMITS.runtimes_socket_timeout_seconds
STOP_WAIT_SECONDS = LIMITS.runtimes_stop_wait_seconds
UNUSED_CHECK_SECONDS = LIMITS.daemon_connect_retry_seconds
DESCRIBE_REPLY_BYTES_MAX = LIMITS.runtimes_describe_reply_bytes_max
JOURNAL_TIMEOUT_SECONDS = LIMITS.runtimes_journal_timeout_seconds
STARTUP_NOTICE_BUDGET_SECONDS = LIMITS.runtimes_startup_notice_budget_seconds
# A launch writes job.json just before it starts its worker and records the worker's pid just
# after; src/runtime_idle.rs uses the same grace (its idle exit period).
LAUNCH_PID_GRACE_SECONDS = LIMITS.runtimes_launch_pid_grace_seconds
SCRIPT_ROOTS = "research-effects"


class Busy(Enum):
    """Work in flight that a stop would interrupt; values match ``runtime_idle::Busy``."""

    TURN_RUNNING = "turn_running"
    CADENCE_REVIEW = "cadence_review"
    EFFECT_APPLYING = "effect_applying"
    SCRIPT_RUNNING = "script_running"
    OUTSIDE_AGENT_WORKING = "outside_agent_working"
    AUTOMATION_WAITING = "automation_waiting"
    STATE_UNREADABLE = "state_unreadable"


BUSY_TEXT = {
    Busy.TURN_RUNNING.value: "an agent turn is running",
    Busy.CADENCE_REVIEW.value: "a side agent's periodic review is running",
    Busy.EFFECT_APPLYING.value: "an approved action is being applied",
    Busy.SCRIPT_RUNNING.value: "a launched script is still running",
    Busy.OUTSIDE_AGENT_WORKING.value: "an outside agent works in its box",
    Busy.AUTOMATION_WAITING.value: "an automation is waiting for its time or event",
    Busy.STATE_UNREADABLE.value: "its state could not be read",
}


class RuntimeControlRefused(Exception):
    """A typed refusal from listing or stopping runtimes."""

    def __init__(self, code: str, stage: str, detail: str, *, hint: str | None = None,
                 ids: dict[str, object] | None = None):
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.detail = detail
        self.hint = hint
        self.ids = ids or {}

    def payload(self) -> dict[str, object]:
        body: dict[str, object] = {
            "code": self.code, "service": "synth-code-cli", "stage": self.stage,
            "detail": self.detail, "ids": self.ids,
        }
        if self.hint is not None:
            body["hint"] = self.hint
        return body


@dataclass(frozen=True)
class Runtime:
    """One running workspace runtime, as its own ``describe`` reports it.

    ``clients``, ``idle_seconds`` and ``idle_exit_seconds`` are ``None`` for a runtime from an
    older build: it does not report them and never exits on its own.
    """

    state: Path
    workspace: Path
    pid: int
    started: float
    clients: int | None
    idle_seconds: float | None
    idle_exit_seconds: float | None
    busy: tuple[str, ...]

    @property
    def legacy(self) -> bool:
        return self.idle_exit_seconds is None

    @property
    def idle(self) -> bool:
        """No client connected and no work in flight. Never true for an older build."""
        return self.clients == 0 and not self.busy

    def payload(self) -> dict[str, object]:
        return {
            "workspace": str(self.workspace), "state": str(self.state), "pid": self.pid,
            "started": self.started, "clients": self.clients, "idle_seconds": self.idle_seconds,
            "idle_exit_seconds": self.idle_exit_seconds, "busy": list(self.busy),
            "legacy": self.legacy,
        }


def state_home() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / PACKAGE


def states(home: Path | None = None) -> list[Path]:
    """Every workspace state under the state home that has a runtime socket."""
    root = home if home is not None else state_home()
    return sorted(path.parent for path in root.glob("*/agent.sock"))


def _peer_pid(connection: socket.socket) -> int:
    if sys.platform == "darwin":
        return connection.getsockopt(0, 2)  # SOL_LOCAL, LOCAL_PEERPID
    pid, uid, _ = struct.unpack(
        "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")),
    )
    if uid != os.getuid():
        raise RuntimeControlRefused("runtime_owner_mismatch", "identify", "The runtime belongs to another user")
    return pid


def _describe(state: Path, connection: socket.socket) -> dict:
    connection.sendall(b'{"version":2,"run":"main","id":1,"command":{"op":"describe"}}\n')
    with connection.makefile("rb") as stream:
        line = stream.readline(DESCRIBE_REPLY_BYTES_MAX + 1)
    try:
        described = json.loads(line)["result"]
        if not isinstance(described, dict) or not isinstance(described.get("target"), str):
            raise ValueError("describe_reply_shape")  # noqa: TRY004 - a malformed reply is a ValueError with a code
        if not {"describe", "snapshot", "events"} <= set(described.get("commands", ())):
            raise ValueError("describe_commands")
    except (KeyError, TypeError, ValueError) as cause:
        raise RuntimeControlRefused(
            "runtime_identity_unconfirmed", "identify",
            "The socket peer did not identify as a Synth Code workspace runtime",
            ids={"state": str(state)},
        ) from cause
    return described


def probe(state: Path, *, timeout: float = SOCKET_TIMEOUT_SECONDS) -> Runtime | None:
    """Describe the runtime serving ``state``, or ``None`` when none is running."""
    try:
        connection = connect_socket(state / "agent.sock", timeout=timeout)
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    with connection:
        pid = _peer_pid(connection)
        described = _describe(state, connection)
    if pid <= 1 or pid == os.getpid():
        raise RuntimeControlRefused("runtime_peer_invalid", "identify", "Could not identify the runtime process",
                                    ids={"state": str(state)})
    lifecycle = described.get("lifecycle")
    if isinstance(lifecycle, dict):
        return Runtime(
            state=state, workspace=Path(described["target"]), pid=pid,
            started=lifecycle["started_ms"] / 1000, clients=lifecycle["clients"],
            idle_seconds=lifecycle["idle_ms"] / 1000, idle_exit_seconds=lifecycle["idle_exit_after_ms"] / 1000,
            busy=tuple(lifecycle["busy"]),
        )
    # An older runtime reports no lifecycle: read its work in flight from the journal, and take
    # the socket's creation as its start.
    return Runtime(
        state=state, workspace=Path(described["target"]), pid=pid,
        started=(state / "agent.sock").stat().st_mtime, clients=None, idle_seconds=None,
        idle_exit_seconds=None, busy=journal_busy(state),
    )


# An approved automation runs with every client closed. A live view (`panel`) is only for a client
# that shows it, and a closed session's automations no longer act.
_AUTOMATION_WAITING = """
SELECT 1 FROM automations_v1 AS item JOIN run_state AS session ON session.run = item.run
WHERE item.phase = 'active' AND session.phase = 'active' AND json_extract(item.definition, '$.type') <> 'panel'
LIMIT 1"""


def journal_busy(state: Path, *, now: float | None = None) -> tuple[str, ...]:
    """Work in flight read from the journal and launch roots; mirrors ``runtime_idle::busy``."""
    busy: list[str] = []
    try:
        database = sqlite3.connect(
            (state / "journal.sqlite").as_uri() + "?mode=ro", uri=True, timeout=JOURNAL_TIMEOUT_SECONDS,
        )
        try:
            tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            # Table names come from this fixed list; only phase values are parameters.
            for table, phases, reason in (
                ("jobs", ("running", "stopping"), Busy.TURN_RUNNING),
                ("effects", ("claimed", "dispatching"), Busy.EFFECT_APPLYING),
            ):
                marks = ",".join("?" for _ in phases)
                if table in tables and database.execute(
                    f"SELECT 1 FROM {table} WHERE phase IN ({marks}) LIMIT 1", phases,
                ).fetchone() is not None:
                    busy.append(reason.value)
            waiting = (
                {"automations_v1", "run_state"} <= tables
                and database.execute(_AUTOMATION_WAITING).fetchone() is not None
            )
        finally:
            database.close()
        if _script_running(state / SCRIPT_ROOTS, time.time() if now is None else now):
            busy.append(Busy.SCRIPT_RUNNING.value)
        if waiting:
            busy.append(Busy.AUTOMATION_WAITING.value)
    except (sqlite3.Error, OSError, ValueError):
        return (Busy.STATE_UNREADABLE.value,)
    return tuple(busy)


def _script_running(roots: Path, now: float) -> bool:
    if not roots.is_dir():
        return False
    for root in roots.iterdir():
        job = root / "job.json"
        if not job.is_file() or (root / "exit.json").exists():
            continue
        try:
            pid = int((root / "worker.pid").read_text().strip())
        except FileNotFoundError:
            if now - job.stat().st_mtime < LAUNCH_PID_GRACE_SECONDS:
                return True
            continue
        except ValueError:
            return True
        if _pid_alive(pid):
            return True
    return False


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running(home: Path | None = None, *, budget: float | None = None) -> list[Runtime]:
    """Every runtime serving a workspace state under the state home.

    With ``budget``, stop asking once that many seconds have passed; later runtimes are left out.
    """
    found = []
    deadline = None if budget is None else time.monotonic() + budget
    for state in states(home):
        timeout = SOCKET_TIMEOUT_SECONDS
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                break
        try:
            runtime = probe(state, timeout=timeout)
        except (OSError, RuntimeControlRefused):
            continue
        if runtime is not None:
            found.append(runtime)
    return found


def stop(runtime: Runtime, *, force: bool = False) -> None:
    """Stop ``runtime``; refuse when it has work in flight unless ``force``.

    The runtime is described again first, so the signal reaches the process that still holds the
    socket and the refusal reflects its work now.
    """
    try:
        connection = connect_socket(runtime.state / "agent.sock", timeout=SOCKET_TIMEOUT_SECONDS)
    except (FileNotFoundError, ConnectionRefusedError):
        return
    with connection:
        pid = _peer_pid(connection)
        described = _describe(runtime.state, connection)
        if Path(described["target"]).resolve() != runtime.workspace.resolve():
            raise RuntimeControlRefused(
                "runtime_workspace_changed", "identify", "The runtime now serves a different workspace",
                ids={"state": str(runtime.state)},
            )
        lifecycle = described.get("lifecycle")
        busy = tuple(lifecycle["busy"]) if isinstance(lifecycle, dict) else journal_busy(runtime.state)
        if busy and not force:
            raise _busy_refusal(runtime.workspace, pid, busy,
                                "Wait for the work to finish, or pass --force to stop it anyway.")
        if pid <= 1 or pid == os.getpid():
            raise RuntimeControlRefused("runtime_peer_invalid", "identify", "Could not identify the runtime process",
                                        ids={"state": str(runtime.state)})
        _end(connection, pid, runtime.workspace)


def _end(connection: socket.socket, pid: int, workspace: Path) -> None:
    """End the process behind CONNECTION and wait until its socket closes."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    # Do not signal the pid again: it may be reused. The socket closes when its owner exits.
    connection.settimeout(STOP_WAIT_SECONDS)
    try:
        closed = connection.recv(1) == b""
    except TimeoutError:
        closed = False
    except ConnectionResetError:
        closed = True
    if not closed:
        raise RuntimeControlRefused(
            "runtime_stop_unconfirmed", "stop", "The runtime did not exit after SIGTERM",
            ids={"workspace": str(workspace), "pid": pid},
        )


def _busy_refusal(workspace: Path, pid: int, busy: tuple[str, ...], hint: str) -> RuntimeControlRefused:
    return RuntimeControlRefused(
        "runtime_busy", "stop",
        f"The runtime for {workspace} is busy: " + "; ".join(BUSY_TEXT.get(reason, reason) for reason in busy),
        hint=hint, ids={"workspace": str(workspace), "pid": pid, "busy": list(busy)},
    )


# The process that serves a state and the folder it was started in. A runtime keeps that folder open, so the
# system gives its inode to no other folder meanwhile.
SERVED_FOLDER = "served-folder.json"


def _folder(workspace: Path) -> list[int]:
    status = workspace.stat()
    return [status.st_dev, status.st_ino]


def record_served_folder(state: Path, workspace: Path) -> None:
    """Note which process serves WORKSPACE. Call it once that runtime has answered."""
    folder = _folder(workspace)
    with connect_socket(state / "agent.sock", timeout=SOCKET_TIMEOUT_SECONDS) as connection:
        pid = _peer_pid(connection)
    draft = state / f"{SERVED_FOLDER}.{os.getpid()}"
    draft.write_text(json.dumps({"pid": pid, "folder": folder}), encoding="utf-8")
    draft.replace(state / SERVED_FOLDER)


def stop_if_folder_replaced(state: Path, workspace: Path) -> bool:
    """Stop the runtime of a folder that was deleted and made again at the same path; whether there was one.

    Such a runtime fails every request, ``describe`` too, so `stop` cannot identify it: the record does.
    """
    try:
        served = json.loads((state / SERVED_FOLDER).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return False
    if served["folder"] == _folder(workspace):
        return False
    with connect_socket(state / "agent.sock", timeout=SOCKET_TIMEOUT_SECONDS) as connection:
        pid = _peer_pid(connection)
        if pid != served["pid"]:
            return False
        if busy := journal_busy(state):
            raise _busy_refusal(workspace, pid, busy, "This folder was made again while work ran in the old one. "
                                                      "Wait for the work to finish.")
        _end(connection, pid, workspace)
    return True


class HeldBy(StrEnum):
    """What keeps the runtime of another version, by the code that a person's words are found with."""

    CLIENT = "runtime_identity_mismatch"
    WORK = "runtime_other_version_works"
    APPROVAL = "runtime_other_version_approval"
    AUTOMATION = "runtime_other_version_automation"
    JOURNAL = "runtime_journal_other_format"


def stop_other_version(state: Path) -> HeldBy | None:
    """Stop the runtime of STATE that another version started, or say what holds it. None: it has ended.

    The caller has closed its own connection, which the runtime counts until it notices.
    """
    if (held := _journal_holds(state)) is not None:
        return held
    deadline = time.monotonic() + SOCKET_TIMEOUT_SECONDS
    while (runtime := probe(state)) is not None:
        if runtime.busy:
            return HeldBy.AUTOMATION if runtime.busy == (Busy.AUTOMATION_WAITING.value,) else HeldBy.WORK
        if runtime.idle:
            stop(runtime)
            return None
        if runtime.clients is None or time.monotonic() >= deadline:
            return HeldBy.CLIENT
        time.sleep(UNUSED_CHECK_SECONDS)
    return None


def _journal_holds(state: Path) -> HeldBy | None:
    from .installer import JOURNAL_APPLICATION_ID, JOURNAL_VERSION, InstallRefused, require_quiet

    uri = (state / "journal.sqlite").as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=JOURNAL_TIMEOUT_SECONDS)) as database:
            written = tuple(database.execute(f"PRAGMA {name}").fetchone()[0] for name in ("application_id", "user_version"))
            if written != (JOURNAL_APPLICATION_ID, JOURNAL_VERSION):
                return HeldBy.JOURNAL
            require_quiet(database)
    except sqlite3.Error:
        return HeldBy.CLIENT  # Nothing is known about it, and a stop needs to know.
    except InstallRefused as refused:
        return HeldBy.APPROVAL if refused.code == "update_approval_pending" else HeldBy.WORK
    return None


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def _status(runtime: Runtime) -> str:
    if runtime.busy:
        return "busy: " + ", ".join(runtime.busy)
    if runtime.legacy:
        return "older build, never exits on its own"
    if runtime.clients:
        return f"{runtime.clients} client{'s' if runtime.clients != 1 else ''} connected"
    left = max(0.0, (runtime.idle_exit_seconds or 0) - (runtime.idle_seconds or 0))
    return f"idle {_age(runtime.idle_seconds or 0)}, exits in about {_age(left)}"


def table(runtimes: list[Runtime], now: float) -> str:
    if not runtimes:
        return "No Synth Code runtimes are running."
    rows = [("PID", "UP", "STATUS", "WORKSPACE")]
    rows += [(str(r.pid), _age(now - r.started), _status(r), str(r.workspace)) for r in runtimes]
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    lines = ["  ".join(cell.ljust(widths[i]) if i < 3 else cell for i, cell in enumerate(row)) for row in rows]
    legacy = sum(1 for r in runtimes if r.legacy and not r.busy)
    idle = sum(1 for r in runtimes if r.idle)
    if idle:
        lines.append(f"\nStop the {idle} idle runtime{'s' if idle != 1 else ''}: synth-code runtimes stop --idle")
    if legacy:
        lines.append(
            f"{legacy} runtime{'s' if legacy != 1 else ''} from older builds cannot report connected clients. "
            "If no session is open for them, stop them with: synth-code runtimes stop --all"
        )
    return "\n".join(lines)


def startup_notice(workspace: Path, home: Path | None = None) -> str | None:
    """One line for session start when runtimes for other workspaces are idle or from older builds."""
    try:
        current = workspace.resolve()
        others = [r for r in running(home, budget=STARTUP_NOTICE_BUDGET_SECONDS) if r.workspace.resolve() != current]
    except OSError:
        return None
    stale = [r for r in others if r.idle or (r.legacy and not r.busy)]
    if not stale:
        return None
    plural = "s" if len(stale) != 1 else ""
    return f"{len(stale)} idle Synth Code runtime{plural} for other workspaces still running · synth-code runtimes"


def parsers(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--json", dest="as_json", action="store_true")
    actions = sub.add_subparsers(dest="runtimes_action")
    stop_parser = actions.add_parser("stop", help="Stop runtimes; refuses one with work in flight unless --force")
    which = stop_parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--workspace", dest="stop_workspace", type=Path,
                       help="Stop the runtime serving this workspace")
    which.add_argument("--idle", action="store_true", help="Stop runtimes with no client and no work in flight")
    which.add_argument("--all", dest="stop_all", action="store_true",
                       help="Stop every runtime with no work in flight, clients or not")
    stop_parser.add_argument("--force", action="store_true", help="Also stop runtimes with work in flight")
    stop_parser.add_argument("--json", dest="as_json", action="store_true")


def run_cli(args: dict, *, home: Path | None = None, out=None) -> int:
    out = out if out is not None else sys.stdout
    now = time.time()
    if args.get("runtimes_action") != "stop":
        found = running(home)
        if args.get("as_json"):
            print(json.dumps({"runtimes": [r.payload() for r in found]}), file=out)
        else:
            print_text(table(found, now), file=out)
        return 0
    force = bool(args.get("force"))
    if args.get("stop_workspace") is not None:
        workspace = Path(args["stop_workspace"]).resolve(strict=True)
        targets = [r for r in running(home) if r.workspace.resolve() == workspace]
        if not targets:
            raise RuntimeControlRefused(
                "runtime_not_running", "stop", f"No runtime is running for {workspace}",
                ids={"workspace": str(workspace)},
            )
    elif args.get("idle"):
        targets = [r for r in running(home) if r.idle or (force and r.clients == 0)]
    else:
        targets = running(home)
    stopped, refused = [], []
    for runtime in targets:
        try:
            stop(runtime, force=force)
            stopped.append(runtime)
        except RuntimeControlRefused as refusal:
            refused.append((runtime, refusal))
    if args.get("as_json"):
        print(json.dumps({
            "stopped": [r.payload() for r in stopped],
            "refused": [{"runtime": r.payload(), "error": refusal.payload()} for r, refusal in refused],
        }), file=out)
    else:
        for runtime in stopped:
            print_text(f"Stopped {runtime.pid}  {runtime.workspace}", file=out)
        for runtime, refusal in refused:
            print_text(f"Kept    {runtime.pid}  {runtime.workspace}  ({refusal.detail})", file=out)
        if not stopped and not refused:
            print("No runtimes to stop.", file=out)
    if refused and args.get("stop_workspace") is not None:
        raise refused[0][1]
    return 1 if refused else 0
