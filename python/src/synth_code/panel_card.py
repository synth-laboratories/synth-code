"""The approval card of a panel program that an outside agent asks for.

The card is the whole content of the effect, so the digest a person approves binds every row:
the program, its snapshot program, the folder, the environment names, and what it reads and writes.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from .approval_marks import visible
from .limits import LIMITS
from .word_enum import WordEnum

__all__ = ("PANEL_LAUNCH", "Network", "PanelCard", "PanelCardFault", "PanelCardRefused", "is_panel_card", "panel_card")

PANEL_LAUNCH: Final = "panel_launch"
_APPROVAL: Final = "native_approval"
_REQUESTED_BY: Final = "outside_agent"
# The command sandbox: everything on disk except credentials and Synth Code's own state.
_READS: Final = "disk_except_credentials"
_FIELDS: Final = frozenset({
    "tool", "approval", "requested_by", "panel", "command", "snapshot_command", "cwd", "timeout_seconds",
    "writes", "reads", "network", "environment",
})


class Network(WordEnum):
    OFF = "off"
    ON = "on"


class PanelCardFault(StrEnum):
    JSON = "json"
    FIELDS = "fields"
    PANEL = "panel"
    COMMAND = "command"
    COMMAND_TOO_LONG = "command_too_long"
    CWD = "cwd"
    TIMEOUT = "timeout_seconds"
    WRITES = "writes"
    NETWORK = "network"
    ENVIRONMENT = "environment"


class PanelCardRefused(ValueError):
    """The content is not a card this version starts."""

    code = "panel_card_invalid"

    def __init__(self, fault: PanelCardFault) -> None:
        super().__init__(f"{self.code}: {fault.value}")
        self.fault = fault


@dataclass(frozen=True, slots=True)
class PanelCard:
    panel_id: str
    title: str
    kind: str
    program: tuple[str, ...]
    snapshot: tuple[str, ...] | None
    timeout_seconds: int
    network: Network
    environment: tuple[str, ...]

    def content(self) -> str:
        return json.dumps({
            "tool": PANEL_LAUNCH,
            "approval": _APPROVAL,
            "requested_by": _REQUESTED_BY,
            "panel": {"id": self.panel_id, "title": self.title, "kind": self.kind},
            "command": _argv_json(self.program),
            "snapshot_command": None if self.snapshot is None else _argv_json(self.snapshot),
            "cwd": ".",
            "timeout_seconds": self.timeout_seconds,
            "writes": [],
            "reads": _READS,
            "network": self.network.value,
            "environment": list(self.environment),
        }, ensure_ascii=False, indent=2)

    def summary(self) -> str:
        return f"Outside agent · Run {_shown(self.program)} · {self._limits()}"

    def rows(self) -> list[str]:
        snapshot = [] if self.snapshot is None else [f"Also runs · {_shown(self.snapshot)}"]
        return [
            _shown(self.program),
            *snapshot,
            self._limits(),
            "Reads the whole disk, except credentials",
            f"Environment · {visible(', '.join(self.environment))}",
            f"Panel · {visible(self.title)} ({visible(self.kind)})",
            "Asked by an outside agent",
        ]

    def _limits(self) -> str:
        from .command_card import limit_words
        from .command_network import CommandNetwork

        return limit_words(".", self.timeout_seconds, (), network=CommandNetwork(self.network.value))


def _argv_json(argv: Iterable[str]) -> dict[str, object]:
    return {"kind": "argv", "argv": list(argv)}


def _shown(argv: Iterable[str]) -> str:
    from .command_card import exact

    return exact(shlex.join(argv))


def _argv(value: object) -> tuple[str, ...]:
    match value:
        case {"kind": "argv", "argv": [str(), *_] as argv} if set(value) == {"kind", "argv"} and all(
            isinstance(word, str) and word and "\0" not in word for word in argv
        ):
            if sum(len(word) for word in argv) > LIMITS.panel_command_chars_max:
                raise PanelCardRefused(PanelCardFault.COMMAND_TOO_LONG)
            return tuple(argv)
    raise PanelCardRefused(PanelCardFault.COMMAND)


def is_panel_card(content: str) -> bool:
    """Whether CONTENT says it is a panel card. A broken one still says so, and is then refused."""
    try:
        body = json.loads(content)
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("tool") == PANEL_LAUNCH


def panel_card(content: str) -> PanelCard:
    """The one decoder of a panel card. Raises PanelCardRefused."""
    try:
        body = json.loads(content)
    except ValueError as error:
        raise PanelCardRefused(PanelCardFault.JSON) from error
    if not isinstance(body, dict) or set(body) != _FIELDS or (
        body["tool"], body["approval"], body["requested_by"], body["reads"]
    ) != (PANEL_LAUNCH, _APPROVAL, _REQUESTED_BY, _READS):
        raise PanelCardRefused(PanelCardFault.FIELDS)
    panel = body["panel"]
    if not isinstance(panel, dict) or set(panel) != {"id", "title", "kind"} or not all(
        isinstance(value, str) and value for value in panel.values()
    ):
        raise PanelCardRefused(PanelCardFault.PANEL)
    if body["cwd"] != ".":
        raise PanelCardRefused(PanelCardFault.CWD)
    if body["writes"] != []:
        raise PanelCardRefused(PanelCardFault.WRITES)
    timeout = body["timeout_seconds"]
    if type(timeout) is not int or not 1 <= timeout <= LIMITS.script_launch_timeout_seconds_max:
        raise PanelCardRefused(PanelCardFault.TIMEOUT)
    if body["network"] not in tuple(Network):
        raise PanelCardRefused(PanelCardFault.NETWORK)
    names = body["environment"]
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        raise PanelCardRefused(PanelCardFault.ENVIRONMENT)
    snapshot = body["snapshot_command"]
    return PanelCard(
        panel_id=panel["id"], title=panel["title"], kind=panel["kind"], program=_argv(body["command"]),
        snapshot=None if snapshot is None else _argv(snapshot), timeout_seconds=timeout,
        network=Network(body["network"]), environment=tuple(names),
    )
