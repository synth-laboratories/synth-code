"""Another company's agent in a box: what it is, what it may reach, and how it starts (SUB-1537).

Actor: the agent's program, in a box of its own that has no network. Operation: ask one model of its maker. Resource:
that service, with the person's key. Authority: the person, who sees the plan and says yes to exactly it; the project's
rule and the broker decide about each request after that. The box gets a stand-in key, never the real one and never a
sign-in. The program's own limits are not relied on: the box is the only limit, so nothing starts without one. Its work
leaves as a patch that the person sees.

:class:`AgentPlan` is what the person allows. :meth:`AgentPlan.start` adds the stand-in key of one start.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final

from . import box_kinds
from .agent_program import AgentProgram
from .egress_proxy import EgressProxy
from .egress_record import RECORD, EgressRecord
from .egress_sites import Sites
from .key_broker import KEY_RECORD, KeyBroker, KeyRecord
from .key_rule import KeyRule
from .key_services import Body, Grant
from .key_store import KeyStore
from .plain_file import canonical

__all__ = ("BOX_KIND", "ORIGIN", "STAND_IN", "AgentPlan", "AgentStart", "PlanInvalid", "Protocol", "way")

BOX_KIND: Final = "docker-agent"
ORIGIN: Final = "{origin}"
STAND_IN: Final = "{stand_in}"
_DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")
_MODEL: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class PlanInvalid(ValueError):
    """There is no such plan, so nothing starts."""


class Protocol(StrEnum):
    """How the host gives the task to the program in the box."""

    CODEX = "codex-app-server"  # JSON-RPC app server over stdin/stdout
    STDIN_EXEC = "stdin-exec"  # single-shot task on stdin (closed at EOF), answer on stdout


@dataclass(frozen=True, slots=True)
class AgentStart:
    """One start in a box. ENVIRONMENT is all that the program gets, and holds the stand-in key. FILES are written first."""

    program: tuple[str, ...]
    environment: Mapping[str, str]
    files: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class AgentPlan:
    """What the person allows: this PROGRAM in a box of this IMAGE, asking this MODEL with this GRANT.

    SETTINGS writes the program's own files for the address at which the box finds the broker.
    """

    name: str
    program: AgentProgram
    image: str
    model: str
    grant: Grant
    argv: tuple[str, ...]
    environment: Mapping[str, str]
    settings: Callable[[str, str], Mapping[str, str]]
    protocol: Protocol = Protocol.CODEX

    def __post_init__(self) -> None:
        if not _DIGEST.fullmatch(self.image):
            raise PlanInvalid("the box's image is named by its sha256 digest")
        if not _MODEL.fullmatch(self.model):
            raise PlanInvalid("name one model")
        if self.grant.models != {self.model} or self.grant.action.body is not Body.AGENT:
            raise PlanInvalid("the key is for questions to the one model of the plan, which leave nothing at the company")

    def start(self, broker: KeyBroker, origin: str) -> AgentStart:
        """ORIGIN is where the box finds the proxy of :func:`way`."""
        keyed = {name: text for name, text in broker.environment(origin).items() if name in self.grant.service.environment}
        env = {name: text.replace(ORIGIN, origin).replace(STAND_IN, broker.stand_in) for name, text in self.environment.items()}
        argv = tuple(arg.replace(ORIGIN, origin) for arg in self.argv)
        return AgentStart(argv, MappingProxyType({**env, **keyed}), self.settings(self.model, origin))

    def lines(self) -> tuple[str, ...]:
        """The plan as the person's card shows it."""
        maker = self.grant.service.name
        return (f"{self.name} {self.program.version} works in a box of its own, on a copy of this folder",
                f"The box is the only limit: {self.name} runs every command in it without asking you",
                f"It asks {self.model} at {maker} with your {maker} key, which spends money. {maker} gets what it reads in the copy",
                "It gets a stand-in for the key and reaches no other address and no other file of this computer",
                "Nothing is changed in your folder. You see its changes and decide whether they are copied",
                self.program.line, f"Image · {self.image}", box_kinds.card_line(BOX_KIND))

    def shown(self) -> str:
        """The digest that the person's yes is for. The program's settings are in it."""
        exact = {"name": self.name, "program": asdict(self.program), "image": self.image, "model": self.model,
                 "grant": str(self.grant), "argv": list(self.argv), "environment": dict(self.environment),
                 "settings": dict(self.settings(self.model, "")), "protocol": str(self.protocol)}
        return hashlib.sha256(canonical(exact)).hexdigest()


def way(plan: AgentPlan, root: Path, store: KeyStore, rule: KeyRule, *,
        broker: Callable[..., KeyBroker] = KeyBroker) -> tuple[EgressProxy, KeyBroker]:
    """The one way out of the box: no site is open, and the broker takes the plan's requests alone. ROOT keeps the records."""
    made = broker((plan.grant,), store, KeyRecord(root / KEY_RECORD), rule)
    return EgressProxy(lambda: Sites(frozenset()), EgressRecord(root / RECORD), broker=made), made
