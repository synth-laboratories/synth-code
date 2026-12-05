"""Track reserved turns and their provider-reported actions across TUI attaches."""

from concurrent.futures import Future
from datetime import datetime
from threading import Thread
from time import time

from .image_input import image_draft
from .session import validate_message
from .subscriptions import preview_tier
from .transcript_frames import LiveTranscript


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


class LiveTurns:
    def __init__(self):
        self.active = {}
        self.known = set()
        self.queued_inputs = set()
        self.retrying = set()
        self.transcript = LiveTranscript()

    def observe_live(self, frame, after=0):
        self.transcript.observe(frame, after)
        kind = frame["kind"]
        if kind == "turn.progress":
            if (turn := self.active.get(frame["turn"])) is not None:
                turn["live_action"] = frame["label"]
        elif kind == "message.delta":
            if (turn := self.active.get(frame["turn"])) is not None:
                turn["live_action"] = "Writing a reply…"
        elif kind == "turn.retrying":
            fault = frame.get("fault")
            ids = fault.get("ids") if isinstance(fault, dict) else None
            identity = ids.get("turn") if isinstance(ids, dict) else None
            if identity in self.active:
                self.retrying.add(identity)

    def reset_live(self):
        self.retrying.clear()
        self.transcript.reset()
        for turn in self.active.values():
            turn.pop("live_action", None)

    def observe(self, event):
        kind, data = event["kind"], event["payload"]
        identity = data.get("id")
        if kind == "input.queued":
            self.queued_inputs.add(identity)
        elif kind in (
            "input.admitted",
            "input.steered",
            "input.withdrawn",
            "input.not_delivered",
            "input.quarantined",
        ):
            self.queued_inputs.discard(identity)
        self.transcript.commit(event)
        identity = event.get("turn") or data.get("id")
        if kind in {
            "turn.cancel_requested", "turn.finished", "message.completed",
            "tool.started", "tool.finished", "reasoning.summary",
        }:
            self.retrying.discard(identity)
        if kind == "turn.reserved":
            self.known.add(identity)
            self.active[identity] = {
                "role": data["role"],
                "provider": data["provider"],
                "model": data.get("model"),
                "effort": data.get("effort"),
                "service_tier": data.get("service_tier"),
                "action": "Working…",
                "started_at": (
                    datetime.fromisoformat(started).timestamp()
                    if (started := event.get("at"))
                    else None
                ),
            }
        elif kind == "turn.finished":
            self.active.pop(identity, None)
        elif identity in self.active:
            turn = self.active[identity]
            if kind == "turn.cancel_requested":
                turn["action"] = "Stopping…"
                turn.pop("live_action", None)
            elif kind == "core.turn.service_tier":
                turn["service_tier"] = data["service_tier"]

    def current(self, preferred=None):
        if preferred in self.active:
            return preferred
        core = [key for key, value in self.active.items() if value["role"] == "core"]
        return core[0] if len(core) == 1 else None

    def status_line(self, identity):
        turn = self.active[identity]
        action = "Retrying…" if identity in self.retrying else turn.get("live_action", turn["action"])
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
