"""Who owns the next key in the owner terminal (SYN-6439).

The terminal projects its open surfaces into an ``InputStack`` once per key, innermost
first. Esc, Ctrl+C, Ctrl+D and the approval letters ask the stack which owner they reach
instead of each walking its own if-chain, so a key can never skip past an open picker or
overlay to a more destructive owner (detach, turn cancel, approval decision).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from math import ceil

from .limits import LIMITS


class InputOwner(Enum):
    """A surface that can own keys. Declaration order is stacking order, innermost first."""

    SELECTION = "selection"
    TOOL_DETAIL = "tool_detail"
    JOB_FOLLOW = "job_follow"
    TRAY = "tray"
    GROUP_FOCUS = "group_focus"
    PICKER = "picker"
    COMPLETIONS = "completions"
    GLYPH_PREVIEW = "glyph_preview"
    OVERLAY = "overlay"
    # The `/context` dock above the composer; it hides nothing, so it sits under every popup.
    DOCK = "dock"
    APPROVAL = "approval"
    PANEL = "panel"
    EVENT_DETAIL = "event_detail"
    JOURNAL = "journal"
    DRAFT = "draft"
    TURN = "turn"
    # Named absence: the empty composer is always the bottom of the stack.
    COMPOSER = "composer"


# Esc closes the innermost of these; the approval card and a running turn are not closed by Esc.
_ESC_CLOSES = frozenset({
    InputOwner.SELECTION, InputOwner.TOOL_DETAIL, InputOwner.JOB_FOLLOW, InputOwner.TRAY,
    InputOwner.GROUP_FOCUS, InputOwner.PICKER, InputOwner.COMPLETIONS, InputOwner.OVERLAY,
    InputOwner.GLYPH_PREVIEW, InputOwner.DOCK, InputOwner.PANEL, InputOwner.EVENT_DETAIL, InputOwner.JOURNAL,
})
# Ctrl+D closes these before it detaches (its long-standing behaviour); views stay open.
_DETACH_CLOSES = frozenset({
    InputOwner.TOOL_DETAIL, InputOwner.JOB_FOLLOW, InputOwner.TRAY, InputOwner.GROUP_FOCUS,
    InputOwner.PICKER, InputOwner.GLYPH_PREVIEW, InputOwner.PANEL,
})
# Ctrl+C unwinds one level: popups first, then the draft, and cancels the turn last.
_INTERRUPT_UNWINDS = frozenset({
    InputOwner.TOOL_DETAIL, InputOwner.JOB_FOLLOW, InputOwner.PICKER, InputOwner.COMPLETIONS,
    InputOwner.OVERLAY, InputOwner.GLYPH_PREVIEW, InputOwner.TURN, InputOwner.DRAFT,
})
APPROVAL_KEYS = frozenset({"a", "d", "l", "v", "t", "!"})  # t/! approve with a session grant (SYN-6659)
# These allow more than the act on the card, so they also need Enter.
WIDER_KEYS = frozenset({"t", "!"})


@dataclass(frozen=True, slots=True)
class InputStack:
    owners: tuple[InputOwner, ...]

    @classmethod
    def of(cls, open_owners: Mapping[InputOwner, bool]) -> InputStack:
        """Stack from ``{owner: is_open}``; owners left out are closed. COMPOSER is always last."""
        return cls(
            tuple(o for o in InputOwner if o is not InputOwner.COMPOSER and open_owners.get(o))
            + (InputOwner.COMPOSER,)
        )

    def _first(self, among: frozenset[InputOwner]) -> InputOwner:
        return next((o for o in self.owners if o in among), InputOwner.COMPOSER)

    def escape(self) -> InputOwner:
        """What Esc reaches: the innermost closable owner, else DRAFT or COMPOSER (a hint).

        Esc never detaches; detaching takes Ctrl+D or ``/exit``.
        """
        closable = self._first(_ESC_CLOSES)
        if closable is not InputOwner.COMPOSER:
            return closable
        return InputOwner.DRAFT if InputOwner.DRAFT in self.owners else InputOwner.COMPOSER

    def detach(self) -> InputOwner:
        """What Ctrl+D reaches: an owner to close first, else COMPOSER meaning detach."""
        return self._first(_DETACH_CLOSES)

    def interrupt(self) -> InputOwner:
        """What Ctrl+C reaches: popup, then DRAFT (clear), then TURN (cancel), else COMPOSER."""
        return self._first(_INTERRUPT_UNWINDS)

    def owns_approval_key(self, stroke: object) -> bool:
        """The painted, focused card owns ``a``/``d``/``l``/``v`` only as the innermost owner."""
        return stroke in APPROVAL_KEYS and self.owners[0] is InputOwner.APPROVAL


# A person needs roughly this long to see a newly painted card; ``a``/``d``/``v`` typed ahead
# of that (keys meant for the composer) must not decide a card the user has not seen.
APPROVAL_GRACE_SECONDS = LIMITS.approval_grace_seconds
PaintedCard = tuple[str, str]


class ApprovalGrace:
    """Times each painted card ``(effect, digest)`` from its first paint (SYN-6439).

    Repaints of the same card keep its first-paint time; a different card restarts the
    grace, so ``aa`` typed ahead cannot approve the card that replaces a decided one.
    """

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._card: PaintedCard | None = None
        self._painted_at = 0.0

    def observe(self, card: PaintedCard | None) -> None:
        """Record a frame's painted card; ``None`` (nothing painted) keeps the last card."""
        if card is not None and card != self._card:
            self._card, self._painted_at = card, self._clock()

    def settled(self, card: PaintedCard | None) -> bool:
        """Whether ``card`` has been on screen for the whole grace period."""
        return (
            card is not None and card == self._card
            and self._clock() - self._painted_at >= APPROVAL_GRACE_SECONDS
        )


@dataclass(frozen=True, slots=True)
class HeldAnswer:
    """A key that answers QUESTION once it stood alone; until then it may be the first letter of a message."""

    key: str
    question: object
    at: float
    # A key that allows more than this one act also needs Enter.
    needs_enter: bool = False


class AnswerKeys:
    """A key answers a question only when it stands alone and nobody was typing.

    Text typed in one go never answers and is never lost: the key that was held becomes its first letter.
    """

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._typed_at = float("-inf")
        self.held: HeldAnswer | None = None

    def typed(self) -> None:
        self._typed_at = self._clock()

    @property
    def typing(self) -> bool:
        return self._clock() - self._typed_at < LIMITS.answer_after_typing_seconds

    def hold(self, key: str, question: object) -> None:
        self.held, self._typed_at = HeldAnswer(key, question, self._clock()), float("-inf")

    def ask_enter(self, held: HeldAnswer) -> None:
        self.held = replace(held, needs_enter=True)

    def take(self) -> HeldAnswer | None:
        held, self.held = self.held, None
        return held

    def timeout_ms(self) -> int | None:
        """How long until the held key stood alone."""
        if self.held is None or self.held.needs_enter:
            return None
        left = self.held.at + LIMITS.answer_alone_seconds - self._clock()
        return max(0, ceil(left * 1000))


# Long enough for a deliberate second press, short enough that a stray Ctrl+C much later
# (meant to clear a draft or stop a turn) never detaches.
EXIT_CONFIRM_SECONDS = LIMITS.exit_confirm_seconds
EXIT_CONFIRM_HINT = "Ctrl+C again to exit"


class ExitConfirm:
    """Ctrl+C on an empty prompt arms detach; a second press inside the window detaches.

    Any typed key, paste or edit disarms it.
    """

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._armed_at: float | None = None

    def press(self) -> bool:
        """Record a Ctrl+C that reached the empty composer; ``True`` means detach now."""
        now = self._clock()
        if self._armed_at is not None and now - self._armed_at <= EXIT_CONFIRM_SECONDS:
            self._armed_at = None
            return True
        self._armed_at = now
        return False

    def disarm(self) -> None:
        self._armed_at = None
