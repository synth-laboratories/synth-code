"""Work an agent could not do, and what puts it right, folded from journal events for both clients.

`AgentState` says how an agent's latest turn stands. An incident says that its work is unavailable,
blocked, declined or late, names the journal event that proves it, and stays until the runtime
records its resolution or a later turn of that agent completes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from .agent_accounts import AgentAccount, Connection, by_provider
from .agent_labels import INCIDENT_LABELS, RECOVERY_LABELS, SIGN_IN_REQUIRED, Cause, Recovery
from .agent_stall import RESUMED, STALLED, Stall
from .limits import LIMITS

__all__ = ["LOST_ANSWER", "SIGN_IN_NEEDED", "AgentIncident", "AgentIncidents", "Incident", "pause_incident",
           "resumable_providers"]

_MAX_WAKES = LIMITS.agent_incident_wakes_max


class Incident(StrEnum):
    UNAVAILABLE = "unavailable"
    BLOCKED = "blocked"
    DECLINED = "declined"
    LATE = "late"
    STALLED = "stalled"


_KINDS = {
    Cause.SIGNED_OUT: (Incident.UNAVAILABLE, Recovery.SIGN_IN),
    Cause.PROVIDER_PAUSED: (Incident.UNAVAILABLE, Recovery.RESUME),
    # Only the service gives side agents a new budget, so there is nothing to press.
    Cause.SIDE_BUDGET: (Incident.UNAVAILABLE, None),
    Cause.WAKE_BLOCKED: (Incident.BLOCKED, Recovery.RESUME),
    Cause.ACCESS_REVOKED: (Incident.BLOCKED, Recovery.GRANT_ACCESS),
    Cause.CORE_DECLINED: (Incident.DECLINED, None),
    Cause.EVIDENCE_REPLACED: (Incident.LATE, None),
    Cause.NOT_DELIVERED: (Incident.LATE, Recovery.SEND_AGAIN),
    Cause.ANSWER_LOST: (Incident.LATE, Recovery.SEND_AGAIN),
    Cause.STALLED: (Incident.STALLED, Recovery.STOP),
}
_FACTS = frozenset({
    "turn.reserved", "turn.finished", "provider.paused", "provider.resumed", "wake.scheduled", "wake.blocked",
    "wake.superseded", "input.received", "input.queued", "input.not_delivered", "effect.invalidated",
    "advisor.handoff_resolved",
    STALLED, RESUMED,
})
_NEEDS_OWNER = frozenset({Incident.UNAVAILABLE, Incident.BLOCKED, Incident.STALLED})
LOST_ANSWER = "answer_lost"
_WAITING_REVIEW: Final = "Waiting review"
_FAULTS = {"signed_out": Cause.SIGNED_OUT, "side_route_budget_exhausted": Cause.SIDE_BUDGET}
# The other reasons are the runtime's own housekeeping: the run ended, or a newer input took its place.
_LOST = frozenset({"turn_ended", "target_unavailable", "deadline"})


@dataclass(frozen=True, slots=True)
class AgentIncident:
    cause: Cause
    seq: int
    """The journal event that records it."""
    subject: str = ""
    """The wake, input, provider or stalled turn whose own later event resolves it, or the owner's own
    question that got no answer."""
    detail: str = ""
    """What the runtime measured about it. The footer leaves it out."""

    @property
    def kind(self) -> Incident:
        return _KINDS[self.cause][0]

    @property
    def recovery(self) -> Recovery | None:
        if (account := self._waits_for) is not None and account.connection is Connection.API_KEY:
            return Recovery.CONNECT
        return _KINDS[self.cause][1]

    @property
    def _waits_for(self) -> AgentAccount | None:
        return by_provider(self.subject) if self.cause is Cause.SIGNED_OUT else None

    @property
    def needs_owner(self) -> bool:
        return self.kind in _NEEDS_OWNER

    @property
    def account(self) -> str:
        """The account that a signed-out agent waits for, or "" where the event names none."""
        return self._waits_for.label if self._waits_for is not None else ""

    @property
    def cause_label(self) -> str:
        if (account := self._waits_for) is not None:
            return f"{account.label} · {account.absent}"
        words = INCIDENT_LABELS[self.cause]
        if self.cause is Cause.EVIDENCE_REPLACED:
            # The line stands under the agent, whose running review is kept: only one that waited is ever replaced.
            words = f"{_WAITING_REVIEW} · {words}"
        return words

    def wire(self, subject: str) -> dict[str, str]:
        """The Mac's fields. SUBJECT is what the recovery acts on: an input to send again, or a provider."""
        return {
            # The app shows the kind as a word of its own, so what was measured says more than the cause's name.
            "incident": self.detail or self.cause_label, "incident_kind": self.kind.value,
            "recovery": self.recovery.value if self.recovery is not None else "", "incident_subject": subject,
        }

    @property
    def label(self) -> str:
        words = self.cause_label
        # A wait for a named account is its label and its state. The sign-in itself starts what waits.
        return words if self.recovery is None or self.account else f"{words} · {RECOVERY_LABELS[self.recovery]}"

    @property
    def full_label(self) -> str:
        """The detail view's line: the cause, the way out, and what was measured."""
        return " · ".join(filter(None, (self.label, self.detail)))


def _started_by(reserved: Mapping) -> str:
    """The input that a turn answers. After a provider pause the turn has an id of its own."""
    match reserved.get("trigger"):
        case {"cause": {"kind": "input", "id": str(question)}}:
            return question
    return ""


def pause_incident(provider: str, seq: int, reason: str | None) -> AgentIncident:
    """A pause that waits for an account ends with the sign-in, and one for any other reason with a resume."""
    return AgentIncident(Cause.SIGNED_OUT if reason == SIGN_IN_REQUIRED else Cause.PROVIDER_PAUSED, seq, provider)


def resumable_providers(pauses: Iterable[Mapping]) -> tuple[str, ...]:
    """The paused providers that a resume lets go on. One that waits for an account comes back with its sign-in."""
    return tuple(row["provider"] for row in pauses if row.get("reason") != SIGN_IN_REQUIRED)


# The one form of a missing sign-in: the talk, the list and the footer all say this.
SIGN_IN_NEEDED: Final = AgentIncident(Cause.SIGNED_OUT, 0).label


class AgentIncidents:
    """The open incident of each agent, by the row key it shows under."""

    def __init__(self) -> None:
        self._rows: Mapping[str, str] = {}
        self._side_provider: str | None = None
        self._open: dict[str, AgentIncident] = {}
        self._pauses: dict[str, AgentIncident] = {}
        self._providers: dict[str, str] = {}
        self._turns: dict[str, tuple[str, int, str]] = {}
        """Each running turn: its agent, the event that reserved it, and the input that started it."""
        self._wakes: dict[str, str] = {}
        self._asked: dict[str, None] = {}

    def configure(self, rows: Mapping[str, str], side_provider: str | None) -> None:
        self._rows, self._side_provider = dict(rows), side_provider

    def _key(self, role: str) -> str:
        return self._rows.get(role, role)

    def observe(self, event: Mapping) -> None:
        kind = event["kind"]
        if kind not in _FACTS:
            return
        data, seq, turn = event["payload"], event["seq"], event.get("turn")
        if kind == "turn.reserved":
            key = self._key(data["role"])
            self._turns = {seen: owner for seen, owner in self._turns.items() if owner[0] != key}
            running = turn or data["id"]
            self._turns[running] = (key, seq, _started_by(data) or running)
            if provider := data.get("provider"):
                self._providers[key] = provider
        elif kind == "input.received":
            if data.get("from") == "owner" and self._key(data["target"]) in self._rows.values():
                self._ask(data["id"])
        elif kind == "input.queued":
            # With a turn it is the owner's message that this turn gave back: a later turn answers it.
            if turn and self._key(data["target"]) in self._rows.values():
                self._ask(data["id"])
        elif kind == "turn.finished":
            self._finished(turn, data, seq)
        elif kind == "provider.paused":
            self._pauses[data["provider"]] = pause_incident(data["provider"], seq, data.get("reason"))
        elif kind == "provider.resumed":
            self._pauses.pop(data["provider"], None)
        elif kind == "wake.scheduled" and data.get("role") and data.get("wake_id"):
            self._resolve(data["wake_id"])
            self._remember(data["wake_id"], self._key(data["role"]))
        elif kind == "wake.blocked" and (key := self._wakes.get(data["wake_id"])) is not None:
            self._raise(key, AgentIncident(Cause.WAKE_BLOCKED, seq, data["wake_id"]))
        elif kind == "wake.superseded" and data.get("superseded_by"):
            if (key := self._wakes.pop(data["wake_id"], None)) is not None:
                self._raise(key, AgentIncident(Cause.EVIDENCE_REPLACED, seq, data["superseded_by"]))
        elif kind == "input.not_delivered" and data.get("delivery") == "turn_only":
            pass  # A message into a running turn: `agent_messages` says what became of it.
        elif kind == "input.not_delivered" and data.get("reason") in _LOST:
            self._raise(self._key(data["target"]), AgentIncident(Cause.NOT_DELIVERED, seq, data["id"]))
        elif kind == "effect.invalidated" and data.get("reason") == "grant_revoked" and turn in self._turns:
            self._raise(self._turns[turn][0], AgentIncident(Cause.ACCESS_REVOKED, seq, data.get("package") or ""))
        elif kind == STALLED:
            stall = Stall.decode(data)
            self._raise(self._key(stall.role), AgentIncident(Cause.STALLED, seq, turn or "", stall.label))
        elif kind == RESUMED:
            self._resolve(turn or "")
        elif kind == "advisor.handoff_resolved":
            self._advice(data["disposition"], seq)

    def _finished(self, turn: str | None, data: Mapping, seq: int) -> None:
        if turn:
            self._resolve(turn)
        if turn not in self._turns:
            return
        key, reserved, question = self._turns.pop(turn)
        # Only the owner's own question can be sent again.
        asked = question in self._asked
        self._asked.pop(question, None)
        fault, ended = data.get("fault"), data["outcome"]["kind"]
        cause = _FAULTS.get(fault.get("code", "")) if ended == "failed" and isinstance(fault, Mapping) else None
        if cause is not None:
            self._raise(key, AgentIncident(cause, seq))
        elif ended == "failed" and asked and isinstance(fault, Mapping) and fault.get("code") == LOST_ANSWER:
            self._raise(key, AgentIncident(Cause.ANSWER_LOST, seq, question))
        elif ended == "completed" and (held := self._open.get(key)) and held.seq < reserved:
            del self._open[key]

    def _advice(self, disposition: str, seq: int) -> None:
        key = self._key("advisor")
        if disposition == "declined":
            self._raise(key, AgentIncident(Cause.CORE_DECLINED, seq))
        elif (held := self._open.get(key)) is not None and held.cause is Cause.CORE_DECLINED:
            del self._open[key]

    def _raise(self, key: str, incident: AgentIncident) -> None:
        """The newest incident shows, except that nothing hides one the owner has to act on."""
        held = self._open.get(key)
        if held is not None and held.needs_owner and not incident.needs_owner:
            return
        self._open[key] = incident

    def _resolve(self, subject: str) -> None:
        self._open = {key: held for key, held in self._open.items() if held.subject != subject}

    def _ask(self, question: str) -> None:
        if len(self._asked) >= _MAX_WAKES:
            self._asked.pop(next(iter(self._asked)))
        self._asked[question] = None

    def _remember(self, wake: str, key: str) -> None:
        if len(self._wakes) >= _MAX_WAKES:
            self._wakes.pop(next(iter(self._wakes)))
        self._wakes[wake] = key

    def restore_stall(self, role: str, turn: str, recorded: Mapping | None) -> None:
        """The open stall of the role's latest turn in the runtime's snapshot, `None` when it has none."""
        key = self._key(role)
        held = self._open.get(key)
        if recorded is None:
            if held is not None and held.cause is Cause.STALLED and held.subject == turn:
                del self._open[key]
        elif held is None or not held.needs_owner or held.seq < recorded["stalled_seq"]:
            stall = Stall.decode({**recorded, "role": role})
            self._open[key] = AgentIncident(Cause.STALLED, recorded["stalled_seq"], turn, stall.label)

    def restore(self, pauses: Iterable[Mapping]) -> None:
        """The provider pauses in force. The runtime's snapshot is authoritative over the events seen."""
        self._pauses = {
            row["provider"]: pause_incident(row["provider"], row["seq"], row.get("reason")) for row in pauses
        }

    def provider(self, key: str) -> str:
        """The provider of this agent's latest turn, else the one its profile gives side agents, else ""."""
        return self._providers.get(key) or (self._side_provider if key in self._rows.values() else None) or ""

    def current(self, key: str) -> AgentIncident | None:
        provider = self.provider(key)
        if (paused := self._pauses.get(provider)) is not None:
            return paused
        return self._open.get(key)

    def stalled(self, key: str) -> bool:
        held = self._open.get(key)
        return held is not None and held.cause is Cause.STALLED

    def summary(self, agents: Iterable[tuple[str, str, str]]) -> str:
        """The footer's words for the agents at a stop: each is `(row key, name, failed state or "")`."""
        waiting: list[tuple[str, str]] = []
        failed: list[tuple[str, str]] = []
        for key, name, state in agents:
            held = self.current(key)
            if held is not None and held.needs_owner:
                waiting.append((name, held.label))
            elif state:
                failed.append((name, state.lower()))
        if waiting and failed:
            return f"{len(waiting) + len(failed)} need attention"
        if failed:
            return " ".join(failed[0]) if len(failed) == 1 else f"{len(failed)} failed"
        if len(waiting) == 1:
            return " · ".join(waiting[0])
        reasons = {label for _, label in waiting}
        return reasons.pop() if len(reasons) == 1 else f"{len(waiting)} blocked" if waiting else ""
