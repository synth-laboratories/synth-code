"""Which calls wait for the owner's decision, read from the journal: one record for every surface."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from .renderer_events import EventKind

__all__ = ["RUNNING", "WAITING", "CallKey", "OwnerWaits"]

CallKey = tuple[str, str]
RUNNING = "running"
WAITING = "waiting"

_ASKS = frozenset({EventKind.EFFECT_PROPOSED, EventKind.APPROVAL_REQUESTED})
# Neither decides: the call is named, or a decision was not taken.
_STILL_ASKS = frozenset({EventKind.TOOL_APPROVAL_PENDING, EventKind.APPROVAL_REFUSED})


def _question(kind: str, turn: object, data: Mapping[str, object]) -> str | None:
    """The effect or the request that KIND is about."""
    if kind == EventKind.TOOL_APPROVAL_PENDING:
        effect = data.get("effect_id")
    elif kind.startswith("effect."):
        effect = data.get("effect")
    elif kind.startswith("approval.") and "request" in data:
        return f"{turn}:{data['request']}"
    else:
        return None
    return effect if isinstance(effect, str) else None


def _call(data: Mapping[str, object]) -> str | None:
    params = data.get("params")
    item = params.get("itemId") if isinstance(params, Mapping) else None
    named = (data.get("call_id"), data.get("source_tool_id"), data.get("tool_id"), item)
    return next((call for call in named if isinstance(call, str)), None)


class OwnerWaits:
    """A call waits from its proposal until the owner decides; only then does it run."""

    def __init__(self) -> None:
        self._open: set[str] = set()
        self._calls: dict[str, CallKey] = {}

    def observe(self, kind: str, turn: object, data: Mapping[str, object]) -> CallKey | None:
        """Take one event; the call it is about, when the journal has named one."""
        if kind == EventKind.TURN_FINISHED:
            self._calls = {question: call for question, call in self._calls.items() if call[0] != turn}
            return None
        question = _question(kind, turn, data)
        if question is None:
            return None
        if isinstance(turn, str) and (call := _call(data)) is not None:
            self._calls.setdefault(question, (turn, call))
        if kind in _ASKS:
            self._open.add(question)
        elif kind not in _STILL_ASKS:
            self._open.discard(question)
        return self._calls.get(question)

    def asks(self, call: CallKey) -> bool:
        return any(waiting == call and question in self._open for question, waiting in self._calls.items())

    def all_ask(self, turn: str, calls: Iterable[str]) -> bool:
        """TURN has open calls and each one waits: nothing runs."""
        open_calls = tuple(calls)
        return bool(open_calls) and all(self.asks((turn, call)) for call in open_calls)

    def state(self, call: CallKey, state: str) -> str:
        """How far CALL got: a call that is open either waits or runs."""
        if state not in (RUNNING, WAITING):
            return state
        return WAITING if self.asks(call) else RUNNING
