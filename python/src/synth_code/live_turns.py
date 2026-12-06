"""Track reserved turns and their provider-reported actions across TUI attaches."""

from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from threading import Thread
from time import time

from .image_input import image_draft
from .renderer_events import EventKind, RenderEvent
from .session import validate_message
from .subscriptions import preview_tier
from .transcript_frames import LiveTranscript
from .view import fit_cells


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
        parts=[{"type": "text", "text": text}],
        expected_turn_id=expected_turn_id,
    )


class LiveActivityKind(StrEnum):
    PROGRESS = "turn.progress"
    MESSAGE = "message.delta"
    REASONING = "reasoning.delta"
    RETRY = "turn.retrying"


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
        self.retrying = {}
        self.transcript = LiveTranscript()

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
            elif kind is LiveActivityKind.MESSAGE:
                turn["live_action"] = "Writing a reply…"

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
        elif kind in (
            EventKind.INPUT_ADMITTED,
            EventKind.INPUT_STEERED,
            EventKind.INPUT_WITHDRAWN,
            EventKind.INPUT_NOT_DELIVERED,
            EventKind.INPUT_QUARANTINED,
        ):
            self.queued_inputs.discard(identity)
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
                turn["action"] = "Stopping…"
                turn.pop("live_action", None)
            elif kind == EventKind.AGENT_UI_CHANGED and data["action"] == "checklist":
                if (event.get("actor_ref") or {}).get("kind") == "agent":
                    turn["checklist"] = data["items"]
            elif kind in {EventKind.MESSAGE_COMPLETED, EventKind.REASONING_SUMMARY}:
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

    def current(self, preferred=None):
        if preferred in self.active:
            return preferred
        core = [key for key, value in self.active.items() if value["role"] == "core"]
        return core[0] if len(core) == 1 else None

    def status_line(self, identity):
        turn = self.active[identity]
        action = turn.get("live_action", turn["action"])
        if turn["action"] == "Stopping…":
            action = turn["action"]
        elif (retry := self.retrying.get(identity)) is not None:
            attempt, limit = retry
            action = f"Retrying {attempt or '?'}/{limit or '?'}…"
        elif turn["tools"]:
            latest = next(reversed(turn["tools"].values()))
            action = f"Running {latest}"
        output_bytes = turn.get("output_bytes", 0) + sum(
            pending.offset
            for streams in (self.transcript.messages, self.transcript.reasoning)
            for (active, _), pending in streams.items()
            if active == identity
        )
        tokens = f"~{(output_bytes + 3) // 4:,}" if output_bytes else "?"
        if turn["action"] != "Stopping…":
            action += f" · {tokens} output tokens"
        if turn["started_at"] is not None:
            elapsed = max(0, int(time() - turn["started_at"]))
            minutes, seconds = divmod(elapsed, 60)
            duration = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
            action += f" · {duration}"
        if turn["action"] != "Stopping…":
            action += " · Ctrl+C"
        return action

    def core_model_label(self):
        turn = self.active.get(self.current())
        if turn is None or turn["role"] != "core" or not turn["model"]:
            return ""
        tier = preview_tier(turn["service_tier"], {})
        return " ".join(filter(None, (turn["model"], turn["effort"], tier)))

    def control(self, client, command, rest, operation, current):
        if command == "cancel":
            target = rest or current
            if not target:
                raise ValueError(
                    "Choose a turn to cancel" if self.active else "No active turn"
                )
            result = client.send("cancel", id=target)
            return "Stopping…" if result["outcome"] == "stopping" else result["outcome"]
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
        result = client.send("steer", id=target, operation=operation, message=message)
        return (
            "Steering queued"
            if result.get("outcome") == "pending"
            else result.get("outcome", "Steering requested")
        )
