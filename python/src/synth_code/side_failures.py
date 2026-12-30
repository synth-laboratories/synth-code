"""Which failed side-agent turns the main thread shows, so an owner need not open F2 to learn of one."""

from __future__ import annotations

from collections.abc import Mapping

from .provider_fault import Code
from .renderer_events import TurnOutcome

__all__ = ["SideFailures"]

_UNSUCCESSFUL = frozenset({TurnOutcome.FAILED, TurnOutcome.REFUSED})


class SideFailures:
    """One row per agent and cause: a side agent that fails on every scheduled check is told once."""

    def __init__(self) -> None:
        self._told: dict[str, str] = {}

    def tell(self, role: str, finished: Mapping[str, object], outcome: TurnOutcome, cause: str) -> bool:
        """Whether this `turn.finished` payload needs a row of its own in the main thread.

        A scheduled check that found nothing new completes without calling a model, so it proves
        nothing about the last failure. Only its payload says so: the page a reopened session
        starts from leaves the `side_digest` events out.
        """
        if outcome not in _UNSUCCESSFUL:
            if outcome is TurnOutcome.COMPLETED and (finished.get("usage") or finished.get("message_ids")):
                self._told.pop(role, None)
            return False
        fault = finished.get("fault")
        if isinstance(fault, Mapping) and fault.get("code") in (Code.SIGNED_OUT, Code.ACCESS_DENIED):
            return False
        if self._told.get(role) == cause:
            return False
        self._told[role] = cause
        return True
