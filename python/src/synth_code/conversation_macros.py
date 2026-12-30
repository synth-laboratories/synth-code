"""Which macros hold at each block of a conversation, read from the blocks themselves.

A macro counts from its definition on. What the person or the project's manuscript defines holds for every agent;
an agent's own definitions hold for that agent alone.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence

from .codex_turn_notes import STALE
from .math_macros import NO_MACROS, Definition, Owner, Scope, may_define

__all__ = ["ConversationMacros"]

_PERSON = ""
_SPEAKING = frozenset({"user", "core", "side", "agent"})

Block = tuple[str, str, list[str]]


def _speaker(block: Block) -> str:
    """Whose text BLOCK is: `Manager → Core · stale` speaks for the Manager."""
    style, speaker, _ = block
    if style == "user":
        return _PERSON
    return f"{style} {speaker.partition(' → ')[0].removesuffix(f' · {STALE}')}"


class ConversationMacros:
    def __init__(self) -> None:
        self._manuscript = NO_MACROS
        self._read = 0
        # The blocks that define something, in order, with whose text each is.
        self._places: list[int] = []
        self._definers: list[tuple[str, tuple[Definition, ...]]] = []
        # Per speaker, the scope after each of the first definers.
        self._scopes: dict[str, list[Scope]] = {}

    def hold_manuscript(self, scope: Scope) -> bool:
        """Take the macros of the project's manuscript; True when they are other ones."""
        if scope == self._manuscript:
            return False
        self._manuscript = scope
        self._scopes.clear()
        return True

    def follow(self, blocks: Sequence[Block], changed: int) -> None:
        """Read the blocks from CHANGED on, and the new ones."""
        kept = min(self._read, changed)
        if (count := bisect_left(self._places, kept)) < len(self._places):
            del self._places[count:], self._definers[count:]
            self._scopes = {speaker: scopes[:count + 1] for speaker, scopes in self._scopes.items()}
        for index in range(kept, len(blocks)):
            block = blocks[index]
            if block[0] not in _SPEAKING or not may_define(text := "".join(block[2])):
                continue
            from .transcript_markdown import definitions_in

            if found := definitions_in(text):
                self._places.append(index)
                self._definers.append((_speaker(block), found))
        self._read = len(blocks)

    def before(self, index: int, block: Block) -> Scope:
        """The macros that hold where BLOCK starts, at INDEX."""
        speaker = _speaker(block)
        scopes = self._scopes.setdefault(speaker, [self._manuscript])
        count = bisect_left(self._places, index)
        for who, definitions in self._definers[len(scopes) - 1:count]:
            owner = Owner.SHARED if who == _PERSON else Owner.AGENT
            scopes.append(scopes[-1].with_all(definitions, owner) if who in (_PERSON, speaker) else scopes[-1])
        return scopes[count]
