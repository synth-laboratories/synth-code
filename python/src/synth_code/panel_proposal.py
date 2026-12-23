"""A panel program that an outside agent asks for: one card, one person's answer, one confined job.

:class:`PanelPrograms` proposes the card to the runtime. The runtime starts the program itself, after a
person accepts the card (:func:`synth_code.command_launch.start_panel`); this process never starts it.
:class:`ProposedProgram` is what the panel manager holds in place of a child process.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol, TypedDict

from . import panel_handoff
from .limits import LIMITS
from .panel_card import Network, PanelCard, panel_card
from .script_sandbox import Surface, command_confinement, command_run_argv, command_search_path

__all__ = ("Launch", "LaunchState", "PanelPrograms", "ProposalCode", "ProposalRefused", "ProposedProgram")

_ACTION: Final = "command_run"
_STAGE: Final = "propose"
_CLOSED: Final = re.compile(r'"(code|cause)": "([a-z_]{1,64})"')
_APPROVAL: Final = "command_approval_invalid"


class LaunchState(StrEnum):
    """Where the program is. Only `running` has a process."""

    AWAITING_APPROVAL = "awaiting_approval"
    DECLINED = "declined"
    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"
    STARTING = "starting"
    RUNNING = "running"
    ENDED = "ended"
    REFUSED = "refused"


# A program in one of these never runs again: another start needs another card.
SETTLED: Final = frozenset({
    LaunchState.DECLINED, LaunchState.EXPIRED, LaunchState.WITHDRAWN, LaunchState.ENDED, LaunchState.REFUSED,
})
_PHASES: Final[Mapping[str, LaunchState]] = {
    "proposed": LaunchState.AWAITING_APPROVAL,
    "approved": LaunchState.STARTING,
    "claimed": LaunchState.STARTING,
    "dispatching": LaunchState.STARTING,
    "in_doubt": LaunchState.STARTING,
    "succeeded": LaunchState.STARTING,
    "denied": LaunchState.DECLINED,
    "superseded": LaunchState.WITHDRAWN,
    "refused": LaunchState.REFUSED,
}


class ProposalCode(StrEnum):
    UNAVAILABLE = "panel_approval_unavailable"
    DECLINED = "panel_command_declined"
    PHASE = "panel_approval_phase_unknown"
    NOT_RUNNING = "panel_not_running"
    SNAPSHOT = "panel_snapshot_command_failed"


class ProposalRefused(ValueError):
    def __init__(self, code: ProposalCode, cause: str) -> None:
        super().__init__(f"{code.value} stage={_STAGE} cause={cause}")
        self.code = code


class Launch(TypedDict):
    """What the agent and the panel registry read about a proposed program."""

    state: str
    effect: str
    digest: str
    code: str | None


class Runtime(Protocol):
    """The runtime client's part that a proposal uses."""

    state: Path

    def send(self, operation: str, /, **fields: object) -> dict: ...


def _operation_root(state: Path, operation: str) -> Path:
    return state / "research-effects" / operation


@dataclass(slots=True)
class ProposedProgram:
    """Stands where the panel manager keeps a child process: poll, terminate, wait and pid."""

    client: Runtime
    workspace: Path
    effect: str
    digest: str
    operation: str
    card: PanelCard
    handoff: panel_handoff.Handoff
    declined: set[str]
    withdrawn: bool = False

    def launch(self) -> Launch:
        state, code = self._observe()
        return Launch(state=state.value, effect=self.effect, digest=self.digest, code=code)

    @property
    def output(self) -> Path:
        """What the program prints. The file is there once the program runs."""
        return _operation_root(self.client.state, self.operation) / "stdout.log"

    @property
    def pid(self) -> int | None:
        root = self._root()
        if root is None or (root / "exit.json").exists():
            return None
        try:
            return int((root / "command.pid").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None

    def poll(self) -> int | None:
        """The exit status once the program ended, else None. A card that waits has not ended."""
        root = self._root()
        return None if root is None else _exit_status(root)

    def settled(self) -> bool:
        return self._observe()[0] in SETTLED

    def terminate(self) -> None:
        """Stop the program, or make a later approval start nothing."""
        self.withdrawn = True
        panel_handoff.withdraw(self.client.state, self.effect)
        if self._root() is not None:
            from .command_launch import cancel_job  # Panel programs import the panel module; keep it small.

            cancel_job(self.client.state, self.operation)

    def wait(self, timeout: float) -> int | None:
        deadline = time.monotonic() + timeout
        while self.pid is not None:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.card.program, timeout)
            time.sleep(LIMITS.daemon_connect_retry_seconds)
        return self.poll()

    def snapshot(self, private: Path) -> bytes | None:
        """Run the card's snapshot program once, confined like the panel. None when it made no picture."""
        if self.card.snapshot is None:
            return None
        if self._observe()[0] is not LaunchState.RUNNING:
            raise ProposalRefused(ProposalCode.NOT_RUNNING, "panel_program")
        with tempfile.TemporaryDirectory(dir=private, prefix="snap-") as folder:
            confinement = replace(
                command_confinement(self.workspace, ".", [], Path(folder), Path.home(),
                                    self.card.network is Network.ON, state=self.client.state),
                surface=self.handoff.surface,
            )
            picture = confinement.tmp / "snapshot.png"
            environment = _base_environment(confinement.home, confinement.tmp) | self.handoff.environment
            try:
                done = subprocess.run(
                    command_run_argv(confinement, [*self.card.snapshot, "--snap", str(picture)]),
                    env=environment, cwd=confinement.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=LIMITS.panel_forward_ready_seconds, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                raise ProposalRefused(ProposalCode.SNAPSHOT, type(error).__name__) from error
            return _picture(picture) if done.returncode == 0 else None

    def _root(self) -> Path | None:
        root = _operation_root(self.client.state, self.operation)
        return root if (root / "job.json").is_file() else None

    def _observe(self) -> tuple[LaunchState, str | None]:
        phase = self.client.send("preview", effect=self.effect)["phase"]
        state = _PHASES.get(phase)
        if state is None:
            raise ProposalRefused(ProposalCode.PHASE, str(phase))
        if state is LaunchState.DECLINED:
            self.declined.add(_program_digest(self.card))
            panel_handoff.withdraw(self.client.state, self.effect)
            return state, None
        if state is LaunchState.AWAITING_APPROVAL:
            if self.withdrawn:
                return LaunchState.WITHDRAWN, None
            if panel_handoff.now_ms() >= self.handoff.expires_ms:
                panel_handoff.withdraw(self.client.state, self.effect)
                return LaunchState.EXPIRED, None
        if state is LaunchState.REFUSED:
            return state, _refused_cause(self.client, self.effect)
        root = self._root()
        if root is None:
            return state, None
        if (ending := _ending(root)) is not None:
            return LaunchState.ENDED, ending
        return (LaunchState.STARTING if self.pid is None else LaunchState.RUNNING), None


def _refused_cause(client: Runtime, effect: str) -> str | None:
    """The launcher's closed code, as the runtime recorded it. Other text of the refusal is not passed on."""
    from .history import events  # Panel programs import the panel module; keep it small.

    for row in events(client):
        if row["kind"] == "effect.refused" and row["payload"].get("effect") == effect:
            told = dict(_CLOSED.findall(str(row["payload"].get("detail"))))
            return told.get("cause") if told.get("code") == _APPROVAL else told.get("code")
    return None


def _exit_record(root: Path) -> dict | None:
    try:
        return json.loads((root / "exit.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _exit_status(root: Path) -> int | None:
    record = _exit_record(root)
    return None if record is None else int(record["status"])


def _ending(root: Path) -> str | None:
    record = _exit_record(root)
    return None if record is None else str(record["code"] or f"command_exit_{record['status']}")


def _picture(path: Path) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(LIMITS.image_attachment_bytes_max + 1)
    if len(data) > LIMITS.image_attachment_bytes_max:
        raise ProposalRefused(ProposalCode.SNAPSHOT, "picture_too_large")
    return data


def _base_environment(home: Path, tmp: Path) -> dict[str, str]:
    return {"LC_ALL": "C", "HOME": str(home), "TMPDIR": str(tmp), "PATH": os.pathsep.join(command_search_path())}


def _program_digest(card: PanelCard) -> str:
    return hashlib.sha256(json.dumps([card.program, card.snapshot, card.kind]).encode()).hexdigest()


class PanelPrograms:
    """Proposes the programs of one outside agent's panels."""

    def __init__(self, client: Runtime, workspace: Path) -> None:
        self._client = client
        self._workspace = workspace
        # What a person already declined in this connection. Asking again needs a changed program.
        self._declined: set[str] = set()

    def propose(self, *, panel_id: str, title: str, kind: str, program: Sequence[str], snapshot: Sequence[str] | None,
                environment: Mapping[str, str], surface: Surface, network: Network) -> ProposedProgram:
        names = sorted({*_base_environment(Path("/"), Path("/")), *environment})
        # The decoder is the one rule for a card: what it refuses is never shown.
        card = panel_card(PanelCard(
            panel_id, title, kind, tuple(program), None if snapshot is None else tuple(snapshot),
            LIMITS.script_launch_timeout_seconds_max, network, tuple(names),
        ).content())
        if _program_digest(card) in self._declined:
            raise ProposalRefused(ProposalCode.DECLINED, "declined_by_person")
        identity = os.urandom(16).hex()
        effect = f"panel-launch-{identity}"
        try:
            receipt = self._client.send("propose", cause=None, action=_ACTION, before=None, effect=effect,
                                        name=f"{effect}.json", content=card.content())
            digest, operation = receipt["digest"], self._client.send("preview", effect=effect)["op_id"]
        except (OSError, ValueError, KeyError) as error:
            raise ProposalRefused(ProposalCode.UNAVAILABLE, str(error)) from error
        expires = panel_handoff.now_ms() + LIMITS.panel_proposal_seconds * 1000
        handoff = panel_handoff.Handoff(digest, expires, dict(environment), surface)
        panel_handoff.write(self._client.state, effect, handoff)
        return ProposedProgram(self._client, self._workspace, effect, digest, operation, card, handoff, self._declined)

    def abandon(self, effect: str) -> None:
        """A proposal of an earlier server: nobody listens for its program any more."""
        panel_handoff.withdraw(self._client.state, effect)
