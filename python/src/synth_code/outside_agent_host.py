"""This computer's end of an outside agent in a box (SUB-1537).

`src/agent_box/agent_run.rs` starts it with the folder of one run, and joins its input and output to `box_way.py` in the
box. It alone reaches the key, through the broker. Nothing listens here: each connection comes as frames over that one
stream, so no other program of this computer can use the way. The box ends with it, and it ends with the box.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final

from . import agent_program, box_way, codex_agent, grok_agent, mirror_agent
from .agent_program import ProgramRefused
from .box_way import Frames, FramesBroken
from .codex_talk import Said, TalkFailed, talk
from .egress_proxy import EgressProxy
from .key_broker import KeyBroker
from .key_rule import KeyRule
from .key_store import KeyStore, StoreFailed, keychain
from .limits import LIMITS
from .off_limits import own_folders
from .outside_agent import AgentPlan, PlanInvalid, Protocol, way

__all__ = ("PROGRAMS", "Outside", "Run", "main", "perform", "plan_of")

PROGRAMS: Final = "agent-programs"
JOB: Final = "job.json"
RESULT: Final = "result.json"


class RunRefused(ValueError):
    """The agent did not start, or did not come to its end."""


@dataclass(frozen=True, slots=True)
class Run:
    """One task. ROOT keeps the records of it."""

    root: Path
    plan: AgentPlan
    task: str
    programs: Path
    store: KeyStore
    rule: KeyRule
    broker: Callable[..., KeyBroker] = KeyBroker
    # In the box: the copy of the folder, the place of the program and the way's port.
    work: str = "/work"
    place: str = box_way.PROGRAM
    port: int = box_way.PORT


def plan_of(agent: str, image: str, model: str) -> AgentPlan:
    """Raises PlanInvalid or ProgramRefused."""
    if agent == "codex":
        return codex_agent.plan(agent_program.program(agent), image, model)
    if agent == "mirror":
        return mirror_agent.plan(mirror_agent.PROGRAM, image, model)
    if agent == "grok-build":
        return grok_agent.plan(grok_agent.PROGRAM, image, model)
    raise PlanInvalid(f"Unknown agent · {agent} · supported agents are codex, mirror, and grok-build")


class _Way:
    """The connections of the box, each to the proxy, and the program's own words."""

    def __init__(self, frames: Frames, proxy: EgressProxy) -> None:
        self._frames, self._proxy = frames, proxy
        self._open: dict[int, socket.socket] = {}
        self._lock = threading.Lock()
        out, into = os.pipe()
        self.lines, self._into = os.fdopen(out, "rb"), os.fdopen(into, "wb", buffering=0)
        self.fault: str | None = None
        self.exit_code: int | None = None
        self._stderr = bytearray()

    def say(self, piece: bytes) -> None:
        self._frames.send(box_way.INPUT, 0, piece)

    def end_input(self) -> None:
        self._frames.send(box_way.INPUT, 0, b"")

    def stderr_text(self) -> str:
        return " ".join(self._stderr.decode("utf-8", "replace").split())[: LIMITS.box_cause_chars]

    def run(self) -> None:
        try:
            while (found := self._frames.next()) is not None and self._take(*found):
                pass
        except (FramesBroken, OSError):
            self.fault = self.fault or "the box ended"
        finally:
            self._into.close()

    def _take(self, kind: int, stream: int, body: bytes) -> bool:
        match kind:
            case box_way.OPEN:
                self._begin(stream)
            case box_way.DATA | box_way.CLOSE:
                self._pass(stream, body if kind == box_way.DATA else None)
            case box_way.GONE:
                self._drop(stream)
            case box_way.OUTPUT:
                self._into.write(body)
            case box_way.ERROR:
                room = LIMITS.box_cause_chars * 4 - len(self._stderr)
                if room > 0:
                    self._stderr += body[:room]
            case box_way.FAULT:
                self.fault = f"its box said: {' '.join(body.decode('utf-8', 'replace').split())[: LIMITS.box_cause_chars]}"
                return False
            case box_way.ENDED:
                with contextlib.suppress(ValueError):
                    self.exit_code = int(body.decode("ascii", "replace").strip())
                return False
        return True

    def _begin(self, stream: int) -> None:
        with self._lock:  # Only this thread adds one.
            full = stream in self._open or len(self._open) >= LIMITS.egress_connections_max
        try:
            pair = None if full else socket.socketpair()
        except OSError:  # This process has no room for more open files.
            pair = None
        if pair is None:
            self._frames.send(box_way.CLOSE, stream)
            return
        near, far = pair
        with self._lock:
            self._open[stream] = far
        far.settimeout(LIMITS.egress_idle_seconds)
        threading.Thread(target=self._serve, args=(near,), daemon=True).start()
        threading.Thread(target=self._back, args=(stream, far), daemon=True).start()

    def _serve(self, near: socket.socket) -> None:
        with near, contextlib.suppress(OSError):  # One of the two ends went away.
            self._proxy.serve(near)

    def _back(self, stream: int, far: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while piece := far.recv(box_way.FRAME_BYTES):
                self._frames.send(box_way.DATA, stream, piece)
        with self._lock:
            self._open.pop(stream, None)
        far.close()
        with contextlib.suppress(OSError):
            self._frames.send(box_way.CLOSE, stream)

    def _drop(self, stream: int) -> None:
        """End it both ways, and with it the request to the company, which costs money as long as it goes on."""
        with self._lock:
            far = self._open.get(stream)
        if far is not None:
            with contextlib.suppress(OSError):
                far.shutdown(socket.SHUT_RDWR)

    def _pass(self, stream: int, piece: bytes | None) -> None:
        with self._lock:
            far = self._open.get(stream)
        if far is None:
            return
        with contextlib.suppress(OSError):
            if piece is None:
                far.shutdown(socket.SHUT_WR)
            else:
                far.sendall(piece)


@dataclass(frozen=True, slots=True)
class Outside:
    """What a run needs of this computer beside its own folder."""

    plan: Callable[[str, str, str], AgentPlan] = plan_of
    store: Callable[[], KeyStore] = keychain
    broker: Callable[..., KeyBroker] = KeyBroker


def _exec_once(reached: _Way, reader: threading.Thread, task: str) -> Said:
    """Send TASK on stdin, close stdin, and read bounded stdout until the process ends. Raises RunRefused."""
    payload = task.encode("utf-8")
    if payload:
        reached.say(payload)
    reached.end_input()
    kept, limit = bytearray(), LIMITS.outside_agent_said_chars * 4
    while chunk := reached.lines.read(box_way.FRAME_BYTES):
        room = limit - len(kept)
        if room > 0:
            kept += chunk[:room]
    reader.join(LIMITS.egress_connect_seconds)
    if reached.fault is not None:
        raise RunRefused(reached.fault)
    if reached.exit_code is None:
        raise RunRefused("the box ended")
    text = kept.decode("utf-8", "replace").strip()[: LIMITS.outside_agent_said_chars]
    if reached.exit_code == 0:
        return Said(text, None)
    detail = reached.stderr_text()
    fault = f"exited with {reached.exit_code}: {detail}" if detail else f"exited with {reached.exit_code}"
    return Said(text, fault[: LIMITS.box_cause_chars])


def perform(run: Run, source: BinaryIO, sink: BinaryIO) -> Said:
    """Send the program and its start into the box, give it the task, and wait. Raises RunRefused."""
    proxy, broker = way(run.plan, run.root, run.store, run.rule, broker=run.broker)
    start = run.plan.start(broker, f"http://127.0.0.1:{run.port}")
    program, frames = run.plan.program, Frames(source, sink)
    folders = [start.environment[name] for name in ("HOME", "TMPDIR") if name in start.environment]
    archive_info = (
        None
        if program.in_image
        else {"sha256": program.sha256, "bytes": program.bytes, "take": list(program.take), "root": run.place}
    )
    begin = {"archive": archive_info,
             "port": run.port, "folders": folders,
             "files": dict(start.files), "environment": dict(start.environment), "program": list(start.program), "cwd": run.work}
    reached = _Way(frames, proxy)
    reader = threading.Thread(target=reached.run, daemon=True)
    reader.start()
    try:
        inside = Path(box_way.__file__).read_bytes()
        if program.in_image:
            sink.write(b"%d\n%b" % (len(inside), inside))
            frames.send(box_way.START, 0, json.dumps(begin).encode())
        else:
            with program.checked(run.programs) as archive:
                sink.write(b"%d\n%b" % (len(inside), inside))
                frames.send(box_way.START, 0, json.dumps(begin).encode())
                while piece := archive.read(box_way.FRAME_BYTES):
                    frames.send(box_way.PART, 0, piece)
        if run.plan.protocol is Protocol.STDIN_EXEC:
            return _exec_once(reached, reader, run.task)
        return talk(reached.say, reached.lines, run.work, run.task)
    except ProgramRefused as refused:
        raise RunRefused(str(refused)) from refused
    except (TalkFailed, OSError) as failed:
        if isinstance(failed, OSError):
            reader.join(LIMITS.egress_connect_seconds)  # The box says why before it goes.
        raise RunRefused(reached.fault or (str(failed) if isinstance(failed, TalkFailed) else "the box ended")) from failed


def _answer(root: Path, outside: Outside) -> dict[str, object]:
    job = json.loads((root / JOB).read_text("utf-8"))
    (root / JOB).unlink()  # It holds the task. The records hold no text.
    home = Path.home()
    try:
        plan = outside.plan(job["agent"], job["image"], job["model"])
        if plan.shown() != job["plan"]:
            raise RunRefused("It is not what you agreed to. Look at it again")
        run = Run(root, plan, job["task"], own_folders(home, os.environ)[-1] / PROGRAMS, outside.store(),
                  KeyRule.here(Path(job["workspace"]), home), outside.broker)
        said = perform(run, sys.stdin.buffer, sys.stdout.buffer)
        return {"said": said.text, "fault": said.fault}
    except (PlanInvalid, ProgramRefused, RunRefused, StoreFailed) as refused:
        return {"said": "", "fault": str(refused)}


def main(outside: Outside | None = None) -> None:
    root = Path(sys.argv[1])
    answer = _answer(root, outside or Outside())
    part = root / f"{RESULT}.part"
    part.write_text(json.dumps(answer))
    part.replace(root / RESULT)
    # A thread may still wait for the box, which the runtime removes now.
    os._exit(0)


if __name__ == "__main__":
    main()
