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

from .composer_delivery import MAX_PENDING, AuthoredInput, ComposerDelivery
from .fault_words import failed_line
from .history_wire import received_text
from .limits import LIMITS
from .paste_blob import readable_draft
from .renderer_events import EventKind, RenderEvent
from .turn_phase import steering_target

WITHDRAW_USAGE = "/withdraw [N]"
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


class TypeAhead:
    """Authored text by identity, kept after the outbox hands an input to the daemon.

    Handed-off inputs that the daemon has not (yet) reported as queued are kept
    FIFO up to `MAX_PENDING`, the most the outbox can hold at once.
    """

    def __init__(self) -> None:
        self._authored: OrderedDict[str, AuthoredInput] = OrderedDict()
        self._withdrawing: dict[str, Future] = {}

    def observe(self, deliveries: ComposerDelivery, daemon_queued: Collection[str]) -> None:
        for entry in deliveries.waiting:
            self._authored[entry.identity] = entry
        local = {entry.identity for entry in deliveries.waiting}
        handed = [key for key in self._authored if key not in local and key not in daemon_queued]
        for key in handed[: max(0, len(handed) - MAX_PENDING)]:
            del self._authored[key]

    def _restore(self, daemon_queued: Collection[str], timeline: Sequence[RenderEvent]) -> None:
        """The owner's messages to Core that wait since before this terminal opened, in the order sent."""
        missing = {key for key in daemon_queued if key not in self._authored}
        if not missing:
            return
        earlier = OrderedDict[str, AuthoredInput]()
        for event in timeline:
            if event.kind is not EventKind.INPUT_RECEIVED:
                continue
            sent = event["payload"]
            if sent["id"] in missing and sent.get("from") == "owner" and sent.get("target") == "core":
                earlier[sent["id"]] = AuthoredInput(received_text(event), sent["id"], None)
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
        if paused:
            self._restore(daemon_queued, timeline)
        target = steering_target(current_turn, timeline)
        local = [entry.identity for entry in deliveries.waiting]
        local_set = set(local)
        queued = [key for key in self._authored if key in daemon_queued and key not in local_set]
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
        if any(waiting.identity == entry.identity for waiting in deliveries.waiting):
            if deliveries.in_flight(entry.identity):
                raise TypeAheadInFlight(entry.identity)
            deliveries.withdraw_waiting(entry.identity)
            self._authored.pop(entry.identity, None)
            return WithdrawOutcome(entry, WithdrawPath.LOCAL, "Typed-ahead prompt withdrawn")
        self._withdrawing[entry.identity] = submit(withdraw_input, client, entry.identity)
        return WithdrawOutcome(entry, WithdrawPath.DAEMON, "Withdrawing typed-ahead prompt")

    def poll(self) -> str:
        """Settle finished daemon withdrawals; a refusal comes back as status text."""
        failure = ""
        for identity, future in list(self._withdrawing.items()):
            if not future.done():
                continue
            del self._withdrawing[identity]
            error = future.exception()
            if error is None:
                self._authored.pop(identity, None)
            else:
                failure = failed_line("Withdraw refused", error)
        return failure


def parse_position(rest: str) -> int | None:
    text = rest.strip()
    if not text:
        return None
    if not text.isdigit():
        raise ValueError(f"Usage: {WITHDRAW_USAGE}")
    return int(text)


def type_ahead_rows(listed: Sequence[TypeAheadEntry]) -> tuple[tuple[str, str], ...]:
    """`(style, label)` rows: the prompts that wait, `Next · deploy`, the newest `ROWS_MAX` of them.

    More than one carries the number that `/withdraw` takes.
    """
    waiting = [(number, entry) for number, entry in enumerate(listed, 1) if entry.waits]
    shown = waiting[-ROWS_MAX:]
    earlier = len(waiting) - len(shown)
    rows = [("muted", f"{earlier} more")] if earlier else []
    for number, entry in shown:
        line = " ".join(readable_draft(entry.text).split())
        place = f"{_ROUTE_WORDS[entry.route]} {number}" if len(waiting) > 1 else _ROUTE_WORDS[entry.route]
        rows.append(("muted", f"{place} · {line}"))
    return tuple(rows)
