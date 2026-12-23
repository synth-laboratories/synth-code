"""Side agents' quiet `ok` replies (SYN-6706).

A side agent that did not act on a wake ends its turn with exactly `ok`. The
runtime records that as a typed `side.outcome` fact of outcome `quiet`, never
as `message.completed`. Journals written before that still carry the reply as a
message; these helpers let every render surface drop it the same way.

The runtime records a bare recap after a steer as `side.outcome` of outcome
`acted`. Old journals carry it as a message after the steer line. Recognize
those recaps while preserving replies that carry new findings.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

SIDE_OUTCOME_KIND = "side.outcome"
QUIET_OUTCOME = "quiet"
ACTED_OUTCOME = "acted"
_QUIET_ACKNOWLEDGEMENTS = frozenset({"ok", "ok."})
_STEER_RECAP_PREFIXES = ("steered core to ", "steered core toward ")
_STEER_RECAP_BREAKS = frozenset(".!?;\n\r")
# Built-in side roles. Subagent roles are node ids, and a subagent's `ok` is a real answer.
_SHIPPED_SIDE_ROLES = frozenset({"side", "advisor", "manager", "visualizer"})


def is_quiet_acknowledgement(text: str) -> bool:
    """True when a reply is only the quiet `ok` acknowledgement (trimmed, any case)."""
    return text.strip().casefold() in _QUIET_ACKNOWLEDGEMENTS


def may_become_quiet_acknowledgement(text: str) -> bool:
    """True while a streaming reply could still settle as the quiet acknowledgement."""
    head = text.strip().casefold()
    return any(ack.startswith(head) for ack in _QUIET_ACKNOWLEDGEMENTS)


def is_quiet_side_message(payload: Mapping[str, object]) -> bool:
    """True for an old-journal `message.completed` payload that is a side agent's quiet `ok`."""
    role = payload.get("role")
    text = payload.get("text")
    side = isinstance(role, str) and role.casefold() in _SHIPPED_SIDE_ROLES
    return side and isinstance(text, str) and is_quiet_acknowledgement(text)


class SideRecapTracker:
    """Which side roles already delivered a steer or notice in their current turn.

    A side agent runs one turn at a time, so the role names the open turn; a new or
    finished turn clears it. The marker allows a bare recap to be filtered.
    """

    def __init__(self) -> None:
        self._steered: set[str] = set()

    def delivered(self, role: object) -> None:
        if isinstance(role, str):
            self._steered.add(role)

    def turn_boundary(self, role: object) -> None:
        if isinstance(role, str):
            self._steered.discard(role)

    def may_be_recap(self, role: object, parts: Iterable[str]) -> bool:
        return isinstance(role, str) and role in self._steered and self.is_recap(
            role, "".join(parts), streaming=True
        )

    def is_recap(self, role: object, text: str, *, streaming: bool = False) -> bool:
        if not isinstance(role, str) or role not in self._steered:
            return False
        folded = text.lstrip().lower() if streaming else text.strip().lower()
        if streaming and any(prefix.startswith(folded) for prefix in _STEER_RECAP_PREFIXES):
            return True
        for prefix in _STEER_RECAP_PREFIXES:
            if folded.startswith(prefix):
                body = folded[len(prefix):].rstrip().rstrip(".!?")
                return (streaming or bool(body.strip())) and not _STEER_RECAP_BREAKS.intersection(body)
        return False
