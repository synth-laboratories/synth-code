"""Prompts typed ahead of a running turn, listed above the composer (SYN-6450).

An authored input is "typed ahead" while it is still in the composer outbox
(`ComposerDelivery.waiting`) or the daemon holds it as queued (`input.queued`
without a later admitted/steered/withdrawn event). Each one is labelled with
where it will land: `STEER` reaches the running turn it was aimed at, `QUEUE`
starts the next turn. The label comes from the authored `expected_turn` and the
typed `turn_phase`, never from display text.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from enum import StrEnum

from .composer_delivery import MAX_PENDING, AuthoredInput, ComposerDelivery, UnknownWaitingInput
from .fault_words import failed_line
from .history_wire import received_text
from .limits import LIMITS
from .paste_blob import readable_draft
from .renderer_events import EventKind, RenderEvent
from .turn_phase import steering_target

WITHDRAW_USAGE = "/withdraw [N]"
_WITHDRAWING = "Withdrawing typed-ahead prompt"
ROWS_MAX = LIMITS.type_ahead_rows_max


class TypeAheadRoute(StrEnum):
    # Aimed at the turn that is running now: the daemon binds it as a steer.
    STEER = "steer"
    # No running target (or the target stopped): it starts the next turn.
    QUEUE = "queue"


_ROUTE_WORDS = {TypeAheadRoute.STEER: "Steer", TypeAheadRoute.QUEUE: "Next"}


@dataclass(frozen=True, slots=True)
class TypeAheadEntry:
    identity: str
    text: str
    route: TypeAheadRoute
    # Whether something is before it. The one that starts now is the message that the talk shows.
    waits: bool = True


class NoTypeAhead(LookupError):
    """`/withdraw` ran while nothing is typed ahead, or named a missing position."""

    def __init__(self, position: int | None) -> None:
        detail = "Nothing typed ahead" if position is None else f"No typed-ahead prompt {position}"
        super().__init__(detail)
        self.position = position


class TypeAheadInFlight(RuntimeError):
    """The prompt is mid-submit: the daemon may or may not hold it yet."""

    def __init__(self, identity: str) -> None:
        super().__init__("Prompt is being sent; withdraw it once it is queued")
        self.identity = identity


class WithdrawPath(StrEnum):
    # Removed from the local outbox; the daemon never saw it.
    LOCAL = "local"
    # Sent `withdraw_input` to the daemon, which holds it as queued.
    DAEMON = "daemon"


@dataclass(frozen=True, slots=True)
class WithdrawOutcome:
    entry: TypeAheadEntry
    path: WithdrawPath
    status: str


def withdraw_input(client, identity: str):
    return client.send("withdraw_input", id=identity)


def give_input(client, identity: str):
    """Give a waiting message to its agent now: to the turn that runs, or as the next one."""
    return client.send("give_input", id=identity)


class TypeAhead:
    """Authored text by identity, kept after the outbox hands an input to the daemon.

    Handed-off inputs that the daemon has not (yet) reported as queued are kept
    FIFO up to `MAX_PENDING`, the most the outbox can hold at once.
    """

    def __init__(self, resumed: object = None) -> None:
        # Only this named view's own outstanding IDs may rejoin an active queue.
        saved = resumed if isinstance(resumed, list) else ()
        self._mine = dict.fromkeys(
            key for key in saved if isinstance(key, str) and 0 < len(key) <= LIMITS.wire_identifier_max
        )
        self._resuming = bool(self._mine)
        self._authored: OrderedDict[str, AuthoredInput] = OrderedDict()
        self._withdrawing: dict[str, Future] = {}

    def snapshot(self) -> list[str]:
        """Store identities only. A journal receipt still has to prove the owner and target."""
        # The daemon may hold several batches from the local outbox. Dropping a
        # queued id here changes which prompt /withdraw 1 targets after a restart.
        return list(self._mine)

    def observe(self, deliveries: ComposerDelivery, daemon_queued: Collection[str]) -> None:
        for entry in deliveries.waiting:
            self._authored[entry.identity] = entry
            self._mine[entry.identity] = None
        local = {entry.identity for entry in deliveries.waiting}
        handed = [key for key in self._authored if key not in local and key not in daemon_queued]
        for key in handed[: max(0, len(handed) - MAX_PENDING)]:
            del self._authored[key]
            self._mine.pop(key, None)

    def _restore(self, daemon_queued: Collection[str], timeline: Sequence[RenderEvent]) -> None:
        """The owner's messages to Core that wait since before this terminal opened, in the order sent."""
        if all(key in self._authored for key in daemon_queued):
            return
        earlier = OrderedDict[str, AuthoredInput]()
        for event in timeline:
            if event.kind is not EventKind.INPUT_RECEIVED:
                continue
            sent = event["payload"]
            key = sent["id"]
            if key not in daemon_queued or sent.get("from") != "owner" or sent.get("target") != "core":
                continue
            if sent.get("delivery") == "turn_only":
                continue
            # A later journal page may fill a gap. Rebuild the order from all matching events.
            try:
                earlier[key] = self._authored.get(key) or AuthoredInput(received_text(event), key, None)
            except ValueError:
                continue  # No usable text in this projection.
        self._authored = earlier | self._authored

    def entries(
        self,
        deliveries: ComposerDelivery,
        daemon_queued: Collection[str],
        current_turn: str | None,
        timeline: Sequence[RenderEvent],
        daemon_steer_targets: Mapping[str, str | None] | None = None,
        *,
        paused: bool = False,
    ) -> tuple[TypeAheadEntry, ...]:
        """Typed-ahead prompts in authored order: daemon-queued first, then the outbox.

        With Core's provider `paused` nothing starts: every message waits for the resume.
        """
        self.observe(deliveries, daemon_queued)
        if self._resuming and timeline:
            # The first frame can precede history. Reconcile only after the journal
            # arrives, so repeated restarts keep neither stale ids nor other views' work.
            self._mine = dict.fromkeys(key for key in self._mine if key in daemon_queued or key in self._authored)
            self._resuming = False
        visible = daemon_queued if paused else self._mine.keys() & daemon_queued
        self._restore(visible, timeline)
        target = steering_target(current_turn, timeline)
        local = [entry.identity for entry in deliveries.waiting]
        local_set = set(local)
        queued = [key for key in self._authored if key in visible and key not in local_set]
        # With no turn before it, the oldest one starts now: the runtime holds it, or it is on its way there.
        first = next(iter((*queued, *local)), None)
        starts = first if current_turn is None and not paused and (queued or deliveries.in_flight(first)) else None
        listed = []
        for key in (*queued, *local):
            if key in self._withdrawing:
                continue
            entry = self._authored[key]
            if key not in local_set and daemon_steer_targets is not None and key in daemon_steer_targets:
                # Once the daemon has emitted `input.queued`, its `steering.turn` is
                # authoritative (e.g. None when queued directly or demoted after refusal).
                bound_turn = daemon_steer_targets[key]
            else:
                bound_turn = entry.expected_turn
            steers = bound_turn is not None and bound_turn == target
            listed.append(
                TypeAheadEntry(key, entry.text, TypeAheadRoute.STEER if steers else TypeAheadRoute.QUEUE, key != starts)
            )
        return tuple(listed)

    def withdraw(
        self,
        listed: Sequence[TypeAheadEntry],
        position: int | None,
        deliveries: ComposerDelivery,
        submit: Callable[..., Future],
        client,
    ) -> WithdrawOutcome:
        """Withdraw the prompt at 1-based `position`, or the newest one."""
        if not listed or (position is not None and not 1 <= position <= len(listed)):
            raise NoTypeAhead(position)
        entry = listed[-1 if position is None else position - 1]
        if any(item.identity == entry.identity for item in deliveries.waiting):
            try:
                deliveries.withdraw_waiting(entry.identity)
            except UnknownWaitingInput as error:
                raise TypeAheadInFlight(entry.identity) from error
            self._authored.pop(entry.identity, None)
            self._mine.pop(entry.identity, None)
            return WithdrawOutcome(entry, WithdrawPath.LOCAL, "Typed-ahead prompt withdrawn")
        self._withdrawing[entry.identity] = submit(withdraw_input, client, entry.identity)
        return WithdrawOutcome(entry, WithdrawPath.DAEMON, _WITHDRAWING)

    def poll(self, shown: str = "") -> str:
        """Clear only our progress notice. The journal owns the final receipt."""
        failure = ""
        for identity, future in list(self._withdrawing.items()):
            if not future.done():
                continue
            del self._withdrawing[identity]
            error = future.exception()
            if error is None:
                self._authored.pop(identity, None)
                self._mine.pop(identity, None)
            else:
                failure = failed_line("Withdraw refused", error)
        if failure:
            return failure
        return "" if shown == _WITHDRAWING and not self._withdrawing else shown


def parse_position(rest: str) -> int | None:
    text = rest.strip()
    if not text:
        return None
    if not text.isdigit():
        raise ValueError(f"Usage: {WITHDRAW_USAGE}")
    return int(text)


def waiting_messages(listed: Sequence[TypeAheadEntry]) -> frozenset[str]:
    """The messages that stand in `type_ahead_rows`, so the talk does not show them. It shows the older ones.

    A steer belongs to the turn that runs, so the talk shows it at once.
    """
    return frozenset(entry.identity for _, entry in _numbered(listed)[-ROWS_MAX:] if entry.route is TypeAheadRoute.QUEUE)


def _numbered(listed: Sequence[TypeAheadEntry]) -> list[tuple[int, TypeAheadEntry]]:
    """The prompts that wait, each with the number that `/withdraw` takes."""
    return [(number, entry) for number, entry in enumerate(listed, 1) if entry.waits]


def type_ahead_rows(listed: Sequence[TypeAheadEntry]) -> tuple[tuple[str, str], ...]:
    """`(style, label)` rows: the prompts that wait, `Next · deploy`, the newest `ROWS_MAX` of them.

    More than one carries the number that `/withdraw` takes.
    """
    waiting = _numbered(listed)
    shown = waiting[-ROWS_MAX:]
    earlier = len(waiting) - len(shown)
    rows = [("muted", f"{earlier} more")] if earlier else []
    for number, entry in shown:
        line = " ".join(readable_draft(entry.text).split())
        place = f"{_ROUTE_WORDS[entry.route]} {number}" if len(waiting) > 1 else _ROUTE_WORDS[entry.route]
        rows.append(("muted", f"{place} · {line}"))
    return tuple(rows)
