"""Track reserved turns and their provider-reported actions across TUI attaches."""

import math
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from threading import Thread
from time import time

from .image_input import image_draft
from .limits import LIMITS
from .paste_blob import message_parts, paste_tokens, readable_draft
from .renderer_events import EventKind, RenderEvent
from .session import validate_message
from .subscriptions import preview_tier
from .transcript_frames import LiveTranscript
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker
from .view import fit_cells

_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def _spinner_frame(elapsed: float) -> str:
    interval = LIMITS.live_turn_spinner_seconds
    return _SPINNER_FRAMES[int(max(0.0, elapsed) / interval) % len(_SPINNER_FRAMES)]


def submit(fn, *args, **kwargs):
    future = Future()

    def execute():
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as error:  # noqa: BLE001 -- propagate the worker failure to its Future.
            future.set_exception(error)

    Thread(target=execute, name="synth-client-request", daemon=True).start()
    return future


def wake_after(future, wake):
    future.add_done_callback(lambda _: wake())
    return future


def submit_core_turn(client, text, identity, expected_turn_id=None):
    if image_draft(text):
        raise ValueError("Image attachments are not supported by the Core model")
    validate_message(text)
    return client.send(
        "submit_input",
        id=identity,
        target="core",
        parts=message_parts(text),
        expected_turn_id=expected_turn_id,
    )


class PastedSteerRefused(ValueError):
    """Typed refusal: ``steer`` carries text only, so a draft holding a paste token is kept.

    Sent as-is, the raw ``[Pasted N lines · blob …]`` token would reach the model and the
    transcript; the message names the readable label instead (SYN-6455).
    """

    def __init__(self, message: str) -> None:
        super().__init__(
            f"Steering takes text only; send pasted text as a message · {readable_draft(message)}"
        )


class LiveActivityKind(StrEnum):
    PROGRESS = "turn.progress"
    MESSAGE = "message.delta"
    REASONING = "reasoning.delta"
    RETRY = "turn.retrying"
    SNAPSHOT = "turn.live_snapshot"


WRITING_REPLY = "Writing a reply…"
STOPPING = "Stopping…"


_ACTIVITY_KINDS = {kind.value: kind for kind in LiveActivityKind}


@dataclass(frozen=True, slots=True)
class LiveRetry:
    turn: str | None
    attempt: int | None
    limit: int | None

    @classmethod
    def decode(cls, frame) -> "LiveRetry":
        fault = frame.get("fault")
        ids = fault.get("ids") if isinstance(fault, dict) else None
        identity = ids.get("turn") if isinstance(ids, dict) else None
        attempt, limit = frame.get("attempt"), frame.get("limit")
        attempt = attempt if type(attempt) is int and attempt > 0 else None
        limit = limit if type(limit) is int and limit > 0 else None
        if attempt is not None and limit is not None and attempt > limit:
            attempt, limit = None, None
        return cls(identity if isinstance(identity, str) else None, attempt, limit)


class LiveTurns:
    def __init__(self):
        self.active = {}
        self.known = set()
        self.queued_inputs = set()
        self.queued_steer_targets: dict[str, str | None] = {}
        self.retrying = {}
        self.transcript = LiveTranscript()
        # Cancels in flight off the UI thread: turn -> (job, action shown before "Stopping…").
        self._cancels: dict[str, tuple[UiJob, str | None]] = {}

    def observe_live(self, frame, after=0):
        self.transcript.observe(frame, after)
        kind = _ACTIVITY_KINDS.get(frame["kind"])
        if kind is None:
            return
        if kind is LiveActivityKind.RETRY:
            retry = LiveRetry.decode(frame)
            if retry.turn in self.active:
                self.retrying[retry.turn] = retry.attempt, retry.limit
            return
        identity = frame["turn"]
        self.retrying.pop(identity, None)
        if (turn := self.active.get(identity)) is not None:
            if kind is LiveActivityKind.PROGRESS:
                turn["live_action"] = frame["label"]
            # Derived from the streams the transcript holds, so a reattach
            # snapshot restores the same label and a rejected delta sets none.
            elif kind in (
                LiveActivityKind.MESSAGE,
                LiveActivityKind.SNAPSHOT,
            ) and self.transcript.has_message(identity):
                turn["live_action"] = WRITING_REPLY

    def reset_live(self):
        self.retrying.clear()
        self.transcript.reset()
        for turn in self.active.values():
            turn.pop("live_action", None)

    def observe(self, event):
        kind = event.kind if isinstance(event, RenderEvent) else EventKind(event["kind"])
        data = event["payload"]
        identity = data.get("id")
        if kind == EventKind.INPUT_QUEUED:
            self.queued_inputs.add(identity)
            steering = data.get("steering")
            steer_turn = steering.get("turn") if isinstance(steering, dict) else None
            self.queued_steer_targets[identity] = steer_turn if isinstance(steer_turn, str) else None
        elif kind in (
            EventKind.INPUT_ADMITTED,
            EventKind.INPUT_STEERED,
            EventKind.INPUT_WITHDRAWN,
            EventKind.INPUT_NOT_DELIVERED,
            EventKind.INPUT_QUARANTINED,
        ):
            self.queued_inputs.discard(identity)
            self.queued_steer_targets.pop(identity, None)
        self.transcript.commit(event)
        identity = event.get("turn") or data.get("id")
        if kind in {
            EventKind.TURN_CANCEL_REQUESTED, EventKind.TURN_FINISHED, EventKind.MESSAGE_COMPLETED,
            EventKind.TOOL_STARTED, EventKind.TOOL_FINISHED, EventKind.REASONING_SUMMARY,
        }:
            self.retrying.pop(identity, None)
        if kind == EventKind.TURN_RESERVED:
            self.known.add(identity)
            self.active[identity] = {
                "role": data["role"],
                "provider": data["provider"],
                "model": data.get("model"),
                "effort": data.get("effort"),
                "service_tier": data.get("service_tier"),
                "action": "Working…",
                "tools": {},
                "started_at": (
                    datetime.fromisoformat(started).timestamp()
                    if (started := event.get("at"))
                    else None
                ),
            }
        elif kind == EventKind.TURN_FINISHED:
            self.active.pop(identity, None)
        elif identity in self.active:
            turn = self.active[identity]
            if kind == EventKind.TURN_CANCEL_REQUESTED:
                self._mark_stopping(identity)
            elif kind == EventKind.AGENT_UI_CHANGED and data["action"] == "checklist":
                if (event.get("actor_ref") or {}).get("kind") == "agent":
                    turn["checklist"] = data["items"]
            elif kind in {EventKind.MESSAGE_COMPLETED, EventKind.REASONING_SUMMARY}:
                if (
                    turn.get("live_action") == WRITING_REPLY
                    and not self.transcript.has_message(identity)
                ):
                    turn.pop("live_action")
                text = data.get("text")
                reference = data.get("text_ref")
                size = len(text.encode("utf-8")) if isinstance(text, str) else (
                    reference["bytes"] if isinstance(reference, dict) else 0
                )
                turn["output_bytes"] = turn.get("output_bytes", 0) + size
            elif kind == EventKind.TOOL_STARTED:
                turn["tools"][data["tool_id"]] = fit_cells(data["target"], 64)
            elif kind == EventKind.TOOL_FINISHED:
                turn["tools"].pop(data["tool_id"], None)
            elif kind == EventKind.CORE_TURN_SERVICE_TIER:
                turn["service_tier"] = data["service_tier"]

    def _mark_stopping(self, identity):
        if identity in self.active:
            turn = self.active[identity]
            turn["action"] = STOPPING
            turn.pop("live_action", None)

    def current(self, preferred=None):
        if preferred in self.active:
            return preferred
        core = [key for key, value in self.active.items() if value["role"] == "core"]
        return core[0] if len(core) == 1 else None

    def status_line(self, identity, *, waiting_for_approval="", now=None):
        turn = self.active[identity]
        action = turn.get("live_action", turn["action"])
        if turn["action"] == STOPPING:
            action = turn["action"]
        elif waiting_for_approval:
            action = waiting_for_approval
        elif (retry := self.retrying.get(identity)) is not None:
            attempt, limit = retry
            action = f"Retrying {attempt or '?'}/{limit or '?'}…"
        elif turn["tools"]:
            latest = next(reversed(turn["tools"].values()))
            action = f"Running {latest}"
        clock = time() if now is None else now
        if turn["started_at"] is not None and not waiting_for_approval:
            action = f"{_spinner_frame(clock - turn['started_at'])} {action}"
        output_bytes = self._output_bytes(identity)
        tokens = f"~{(output_bytes + 3) // 4:,}" if output_bytes else "?"
        if turn["action"] != STOPPING and not waiting_for_approval:
            action += f" · {tokens} output tokens"
        if turn["started_at"] is not None:
            elapsed = max(0, int(clock - turn["started_at"]))
            minutes, seconds = divmod(elapsed, 60)
            duration = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
            action += f" · {duration}"
        if turn["action"] != STOPPING:
            action += " · Ctrl+C"
        return action

    def spinner_tick_ms(self, identity, now: float, *, waiting_for_approval: str = "") -> int | None:
        """Milliseconds until the next braille spinner frame, or None when idle/waiting."""
        if identity is None or identity not in self.active or waiting_for_approval:
            return None
        started_at = self.active[identity]["started_at"]
        if started_at is None:
            return None
        interval = LIMITS.live_turn_spinner_seconds
        into_frame = max(0.0, now - started_at) % interval
        return max(1, math.ceil((interval - into_frame) * 1000))

    def _output_bytes(self, identity):
        """Durable plus streaming bytes, never lower than already shown for this turn.

        A reasoning summary is shorter than the reasoning it replaces, and a gap
        drops a stream until its receipt lands; neither may lower the estimate.
        """
        turn = self.active[identity]
        current = turn.get("output_bytes", 0) + sum(
            pending.offset
            for streams in (self.transcript.messages, self.transcript.reasoning)
            for (active, _), pending in streams.items()
            if active == identity
        )
        peak = max(turn.get("output_peak", 0), current)
        turn["output_peak"] = peak
        return peak

    def core_model_label(self):
        turn = self.active.get(self.current())
        if turn is None or turn["role"] != "core" or not turn["model"]:
            return ""
        tier = preview_tier(turn["service_tier"], {})
        return " ".join(filter(None, (turn["model"], turn["effort"], tier)))

    def request_cancel(self, worker: UiWorker, client, rest: str, current) -> str:
        """Show "Stopping…" now and send the cancel off the UI thread (SYN-6442).

        A missing target refuses synchronously; a repeat while the cancel is in flight
        never sends twice. `drain_cancels` applies the daemon's answer on the loop.
        """
        target = rest or current
        if not target:
            raise ValueError("Choose a turn to cancel" if self.active else "No active turn")
        if target in self._cancels:
            return ""
        prior = self.active[target]["action"] if target in self.active else None
        self._cancels[target] = (worker.submit(CallKind.DAEMON, client.send, "cancel", id=target), prior)
        self._mark_stopping(target)
        return ""

    def drain_cancels(self) -> str | None:
        """Apply finished cancels; return a status line for one that did not stop its turn."""
        status = None
        for target, (job, prior) in tuple(self._cancels.items()):
            outcome = job.outcome()
            if outcome is PENDING:
                continue
            del self._cancels[target]
            if isinstance(outcome, Done) and outcome.value["outcome"] == "stopping":
                # The live turn owns this acknowledgement; its terminal journal event
                # removes the line even if both arrive in one redraw.
                continue
            turn = self.active.get(target)
            if turn is not None and prior is not None and turn["action"] == STOPPING:
                turn["action"] = prior
            # The daemon's own words, as when the cancel ran inline.
            detail = outcome.value["outcome"] if isinstance(outcome, Done) else str(outcome.cause)
            status = f"Cancel turn {target} · {detail}"
        return status

    def control(self, client, command, rest, operation, current):
        """Steer a turn; cancel goes through `request_cancel`, off the UI thread."""
        if command != "steer":
            raise ValueError(f"Unknown turn control {command}")
        first, _, remaining = rest.partition(" ")
        target, message = (
            (first, remaining)
            if command == "steer" and first in self.known
            else (current, rest)
        )
        if not target:
            raise ValueError(
                "Choose a turn to steer" if self.active else "No active turn"
            )
        if not message.strip():
            raise ValueError("Enter a steering message")
        if paste_tokens(message):
            raise PastedSteerRefused(message)
        result = client.send("steer", id=target, operation=operation, message=message)
        return (
            "Steering queued"
            if result.get("outcome") == "pending"
            else result.get("outcome", "Steering requested")
        )
