"""Track reserved turns and their provider-reported actions across TUI attaches."""

import math
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from threading import Thread
from time import time

from .agent_messages import steering_line
from .fault_words import failed_line, why
from .history_wire import OwnerSteerStatus, owner_steer_rpc_status
from .image_input import image_draft
from .limits import LIMITS
from .owner_waits import OwnerWaits
from .paste_blob import message_parts, paste_tokens, readable_draft
from .renderer_events import EventKind, RenderEvent
from .session import validate_message
from .transcript_frames import LiveTranscript
from .turn_phase import owner_steering, stop_taken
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


def submit_core_turn(
    client, text, identity, expected_turn_id=None, parts=None, *, research_revision=None, research_sample=None,
):
    """PARTS: the text as a client that sends long messages split it (``long_message_parts``)."""
    from .core_accounts import require_account

    require_account()
    if image_draft(text):
        raise ValueError("Image attachments are not supported by the Core model")
    if parts is None:
        validate_message(text)
        parts = message_parts(text)
    research = {}
    if research_revision is not None:
        research["research_revision"] = research_revision
    if research_sample is not None:
        from .research_comparison import sample_reference

        if research_revision is None or expected_turn_id is not None:
            raise ValueError("invalid_run_goal")
        research["research_sample"] = sample_reference(research_sample)
    return client.send(
        "submit_input",
        id=identity,
        target="core",
        parts=parts,
        expected_turn_id=expected_turn_id,
        **research,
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


class SteerRefused(ValueError):
    """`Steer refused · <reason> · <the turns that can be steered, by name>` (qra27 06B): one lasting
    transcript line, so an owner who cannot type a 32-hex turn id sees what to name instead."""

    def __init__(self, reason: str, choices: Sequence[str] = ()) -> None:
        self.reason = reason
        super().__init__(" · ".join(("Steer refused", reason, *([", ".join(choices)] if choices else ()))))

    def record(self, sequence: int) -> dict:
        """The local `terminal.command` record the Core transcript paints as one lasting line."""
        from .job_control import REFUSAL_KEY

        return {"seq": sequence, "kind": "terminal.command",
                "payload": {"summary": str(self), REFUSAL_KEY: {"action": "Steer", "job": "", "reason": self.reason}}}


STEER_PREFIX_MIN = LIMITS.steer_turn_prefix_chars_min


class LiveActivityKind(StrEnum):
    PROGRESS = "turn.progress"
    MESSAGE = "message.delta"
    REASONING = "reasoning.delta"
    RETRY = "turn.retrying"
    SNAPSHOT = "turn.live_snapshot"


WRITING_REPLY = "Writing a reply…"
STOPPING = "Stopping…"
NOT_STOPPED = "Not stopped"


class RetryState(StrEnum):
    """Observed backoff phase matching `shoal.RetryState` and Rust `RetryState`."""

    ADMISSION_BACKOFF = "admission_backoff"
    UPSTREAM_THROTTLE = "upstream_throttle"


_RETRY_LABELS = {
    RetryState.ADMISSION_BACKOFF: "Waiting for the provider",
    RetryState.UPSTREAM_THROTTLE: "Rate-limited",
}


_ACTIVITY_KINDS = {kind.value: kind for kind in LiveActivityKind}


def _parse_retry_state(raw: object) -> RetryState | None:
    if not isinstance(raw, str):
        return None
    try:
        return RetryState(raw)
    except ValueError:
        return None


def _parse_retry_cause(frame: dict, fault: object) -> str | None:
    candidates = (
        fault.get("cause") if isinstance(fault, dict) else None,
        frame.get("cause"),
    )
    for raw in candidates:
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned and not any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
                return fit_cells(cleaned, LIMITS.rex_refusal_code_chars_max)
    return None


def _parse_retry_at(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _format_retry_duration(seconds: int) -> str:
    minutes, remainder = divmod(max(0, seconds), 60)
    return f"{minutes}m {remainder:02d}s" if minutes else f"{remainder}s"


@dataclass(frozen=True, slots=True)
class LiveRetry:
    turn: str | None
    attempt: int | None
    limit: int | None
    state: RetryState | None = None
    cause: str | None = None
    status: int | None = None
    retry_after_seconds: float | None = None
    retry_at: float | None = None

    @property
    def has_backoff_detail(self) -> bool:
        return (
            self.state is not None
            or self.retry_at is not None
            or self.retry_after_seconds is not None
        )

    def remaining_seconds(self, now: float) -> int | None:
        if self.retry_at is not None:
            return max(0, math.ceil(self.retry_at - now))
        if self.retry_after_seconds is not None:
            return max(0, math.ceil(self.retry_after_seconds))
        return None

    @classmethod
    def decode(cls, frame, *, turn: str | None = None) -> "LiveRetry":
        fault = frame.get("fault")
        ids = fault.get("ids") if isinstance(fault, dict) else None
        identity = ids.get("turn") if isinstance(ids, dict) else turn
        attempt, limit = frame.get("attempt"), frame.get("limit")
        attempt = attempt if type(attempt) is int and attempt > 0 else None
        limit = limit if type(limit) is int and limit > 0 else None
        if attempt is not None and limit is not None and attempt > limit:
            attempt, limit = None, None
        raw_status = (
            fault.get("upstream_status")
            if isinstance(fault, dict) and "upstream_status" in fault
            else frame.get("status")
        )
        status = raw_status if type(raw_status) is int and raw_status > 0 else None
        raw_delay = frame.get("retry_after_seconds")
        delay = (
            float(raw_delay)
            if isinstance(raw_delay, (int, float))
            and not isinstance(raw_delay, bool)
            and math.isfinite(raw_delay)
            and raw_delay >= 0
            else None
        )
        return cls(
            identity if isinstance(identity, str) else None,
            attempt,
            limit,
            state=_parse_retry_state(frame.get("state")),
            cause=_parse_retry_cause(frame, fault),
            status=status,
            retry_after_seconds=delay,
            retry_at=_parse_retry_at(frame.get("retry_at")),
        )


def _retrying(attempt_limit: tuple[int | None, int | None]) -> str:
    """`Retrying 2/5`, with only the numbers the runtime gave."""
    attempt, limit = attempt_limit
    return "Retrying" if not attempt else f"Retrying {attempt}/{limit}" if limit else f"Retrying {attempt}"


def format_retry_label(
    retry: LiveRetry | None,
    attempt_limit: tuple[int | None, int | None],
    now: float,
    *,
    default_head: str | None = None,
) -> str:
    """Concise non-instructional label for a live retry or admission-backoff wait."""
    if retry is not None and retry.has_backoff_detail:
        head = (
            _RETRY_LABELS[retry.state]
            if retry.state is not None
            else default_head or _retrying(attempt_limit)
        )
        parts = [head]
        if retry.cause and (words := why(retry.cause)):
            parts.append(words)
        if (remaining := retry.remaining_seconds(now)) is not None:
            parts.append(f"retry {_format_retry_duration(remaining)}")
        return " · ".join(parts)
    if default_head is not None:
        return default_head
    return f"{_retrying(attempt_limit)}…"


@dataclass(frozen=True, slots=True)
class SteeringDraft:
    operation: str
    turn: str
    message: str
    next_step: bool

    @classmethod
    def restore(cls, raw: object, operation: str):
        if not isinstance(raw, dict) or raw.get("operation") != operation:
            return None
        turn, message, next_step = raw.get("turn"), raw.get("message"), raw.get("next_step")
        if (
            not isinstance(turn, str) or not turn or len(turn) > LIMITS.wire_identifier_max
            or not isinstance(message, str) or not message.strip() or "\0" in message
            or type(next_step) is not bool
        ):
            return None
        return cls(operation, turn, message, next_step)

    def to_dict(self) -> dict[str, str | bool]:
        return {"operation": self.operation, "turn": self.turn, "message": self.message,
                "next_step": self.next_step}


class LiveTurns:
    def __init__(self):
        self.active = {}
        self.known = set()
        self.queued_inputs = set()
        self.queued_steer_targets: dict[str, str | None] = {}
        self.retrying = {}
        self.retry_details: dict[str, LiveRetry] = {}
        self.transcript = LiveTranscript()
        # Cancels in flight off the UI thread: turn -> (job, action shown before "Stopping…").
        self._cancels: dict[str, tuple[UiJob, str | None]] = {}
        # What the status line says about a turn that is being stopped: turn -> its words.
        self._stopping: dict[str, str] = {}
        self._waits = OwnerWaits()

    def observe_live(self, frame, after=0):
        self.transcript.observe(frame, after)
        kind = _ACTIVITY_KINDS.get(frame["kind"])
        if kind is None:
            return
        if kind is LiveActivityKind.RETRY:
            retry = LiveRetry.decode(frame)
            if retry.turn in self.active:
                self.retrying[retry.turn] = retry.attempt, retry.limit
                self.retry_details[retry.turn] = retry
            return
        identity = frame["turn"]
        self.retrying.pop(identity, None)
        self.retry_details.pop(identity, None)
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
            elif kind is LiveActivityKind.SNAPSHOT and isinstance(frame.get("retrying"), dict):
                retry = LiveRetry.decode(frame["retrying"], turn=identity)
                self.retrying[identity] = retry.attempt, retry.limit
                self.retry_details[identity] = retry

    def reset_live(self):
        self.retrying.clear()
        self.retry_details.clear()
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
        self._observe_effect_link(event["kind"], identity, data)
        if kind in {
            EventKind.TURN_CANCEL_REQUESTED, EventKind.TURN_FINISHED, EventKind.MESSAGE_COMPLETED,
            EventKind.TOOL_STARTED, EventKind.TOOL_FINISHED, EventKind.REASONING_SUMMARY,
        }:
            self.retrying.pop(identity, None)
            self.retry_details.pop(identity, None)
        if kind == EventKind.TURN_RESERVED:
            self.known.add(identity)
            self.active[identity] = {
                "role": data["role"],
                "provider": data["provider"],
                "model": data.get("model"),
                "effort": data.get("effort"),
                "service_tier": data.get("service_tier"),
                "owner_steering": owner_steering(data),
                # The owner steers a turn with an owner-steering mode or a steerable capability (qra27).
                "steerable": owner_steering(data) is not None
                or (data.get("capabilities") or {}).get("steerable") is not False,
                "name": str(data.get("display_name") or data["role"]),
                "answers_owner": (event.get("cause_ref") or {}).get("kind") == "input",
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
            elif kind == EventKind.PLAN_UPDATED:
                turn["plan_goal"] = data["goal"]
                turn["plan_steps"] = [
                    {"text": step["title"], "state": "active" if step["status"] == "in_progress" else step["status"]}
                    for step in data["steps"]
                ]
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
                if kind == EventKind.MESSAGE_COMPLETED and data.get("phase") == "final":
                    # The answer is on screen; only `turn.finished` is left (qya7: `Thinking · 16s`).
                    turn["answered"] = True
            elif kind == EventKind.CHECKPOINT_WRITTEN:
                turn.pop("live_action", None)
            elif kind == EventKind.TOOL_STARTED:
                # A tool call after a complete message: that message was not the answer after all.
                turn["answered"] = False
                started = event.get("at")
                turn["tools"][data["tool_id"]] = (
                    fit_cells(data["target"], 64),
                    datetime.fromisoformat(started).timestamp() if started else None,
                )
            elif kind == EventKind.TOOL_FINISHED:
                turn["tools"].pop(data["tool_id"], None)
                turn.get("revoked_tools", set()).discard(data["tool_id"])
            elif kind == EventKind.CORE_TURN_SERVICE_TIER:
                turn["service_tier"] = data["service_tier"]

    def _observe_effect_link(self, kind, turn, data) -> None:
        """A revoked read is no longer running: its tool leaves `tools`, so no
        `Running tool` timer counts for it (qha43 frames 118-124)."""
        linked = self._waits.observe(kind, turn, data)
        if kind == "effect.invalidated" and data.get("reason") == "grant_revoked":
            active = self.active.get(linked[0]) if linked is not None else None
            if active is not None and active["tools"].pop(linked[1], None) is not None:
                # The call still waits for the runtime to settle it; nothing runs or thinks.
                active.setdefault("revoked_tools", set()).add(linked[1])

    def asks_owner(self, turn: str) -> bool:
        """Every call TURN has open waits for the owner's decision."""
        return self._waits.all_ask(turn, self.active[turn]["tools"])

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

    def answering_owner(self) -> str | None:
        """The newest side-agent turn that answers an input, not a wake or a check."""
        side = [key for key, value in self.active.items() if value["role"] != "core" and value["answers_owner"]]
        return side[-1] if side else None

    def status_line(self, identity, *, waiting_for_approval="", now=None):
        turn = self.active[identity]
        action = turn.get("live_action", turn["action"])
        started_at = turn["started_at"]
        clock = time() if now is None else now
        if turn["action"] == STOPPING:
            action = turn["action"]
        elif waiting_for_approval:
            action = waiting_for_approval
        elif (retry := self.retrying.get(identity)) is not None:
            action = format_retry_label(self.retry_details.get(identity), retry, clock)
        elif turn["tools"]:
            latest, started_at = next(reversed(turn["tools"].values()))
            action = f"Running · {latest}"
        if started_at is not None and not waiting_for_approval:
            action = f"{_spinner_frame(clock - started_at)} {action}"
        output_bytes = self._output_bytes(identity)
        if output_bytes and turn["action"] != STOPPING and not waiting_for_approval:
            action += f" · ~{(output_bytes + 3) // 4:,} output tokens"
        if started_at is not None:
            elapsed = max(0, int(clock - started_at))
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
        from .subscriptions import preview_tier

        tier = preview_tier(turn["service_tier"], {})
        return " ".join(filter(None, (turn["model"], turn["effort"], tier)))

    def request_cancel(self, worker: UiWorker, client, rest: str, current, *, says: str = "") -> str:
        """Show "Stopping…" now and send the cancel off the UI thread (SYN-6442).

        SAYS stands on the status line until the turn has ended.

        A missing target refuses synchronously; a repeat while the cancel is in flight
        never sends twice. `drain_cancels` applies the daemon's answer on the loop.
        """
        target = rest or current
        if not target:
            raise ValueError("Choose a turn to cancel" if self.active else "No active turn")
        if says:
            self._stopping[target] = says
        if target in self._cancels:
            return says
        prior = self.active[target]["action"] if target in self.active else None
        self._cancels[target] = (worker.submit(CallKind.DAEMON, client.send, "cancel", id=target), prior)
        self._mark_stopping(target)
        return says

    def drain_cancels(self, shown: str = "") -> str | None:
        """Apply finished cancels. The new status line: why a turn did not stop, or "" once the turn SHOWN names ended."""
        status = None
        for target, (job, prior) in tuple(self._cancels.items()):
            outcome = job.outcome()
            if outcome is PENDING:
                continue
            del self._cancels[target]
            if isinstance(outcome, Done) and stop_taken(outcome.value):
                # The live turn owns this acknowledgement; its terminal journal event
                # removes the line even if both arrive in one redraw.
                continue
            turn = self.active.get(target)
            if turn is not None and prior is not None and turn["action"] == STOPPING:
                turn["action"] = prior
            self._stopping.pop(target, None)
            status = failed_line(NOT_STOPPED, outcome.value["outcome"] if isinstance(outcome, Done) else outcome.cause)
        for target in [turn for turn in self._stopping if turn not in self.active and turn not in self._cancels]:
            if self._stopping.pop(target) == shown and status is None:
                status = ""
        return status

    def control(self, client, command, rest, operation, current):
        """Steer a turn; cancel goes through `request_cancel`, off the UI thread."""
        if command != "steer":
            raise ValueError(f"Unknown turn control {command}")
        return self.send_steering(client, self.steering_draft(rest, operation, current))

    def steerable(self) -> dict[str, str]:
        """`turn -> the name the panel shows for it` (`core`, `advisor`, `sales-check`), for live turns
        that take steering."""
        return {turn: data.get("name") or turn for turn, data in self.active.items() if data.get("steerable")}

    def is_open(self, agent: str) -> bool:
        """Whether a turn of AGENT is open, by its id or by its agent's name."""
        return any(agent in (turn, data["role"]) for turn, data in self.active.items())

    def message_turn(self, agent: str) -> str | None:
        """The running turn of a subagent that reads a message at its next step."""
        return next((turn for turn, data in self.active.items()
                     if data["role"] == agent != "core" and data["owner_steering"] is not None
                     and data["action"] != STOPPING), None)

    def _steer_target(self, token: str) -> str:
        """The live turn TOKEN names: its full id, a unique prefix of 4+ characters, or its name."""
        choices = self.steerable()
        if token in choices:
            return token
        if token in self.known:
            raise SteerRefused("turn finished", sorted(set(choices.values())))
        named = [turn for turn, name in choices.items() if name.casefold() == token.casefold()]
        prefixed = [turn for turn in choices if len(token) >= STEER_PREFIX_MIN and turn.startswith(token)]
        matches = named or prefixed
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise SteerRefused("ambiguous", sorted(choices[turn] for turn in matches))
        if token.casefold() in {str(data.get("name")).casefold() for data in self.active.values()}:
            raise SteerRefused("not steerable", sorted(set(choices.values())))
        raise SteerRefused("not found" if choices else "no running turn", sorted(set(choices.values())))

    def steering_draft(self, rest: str, operation: str, current: str | None) -> SteeringDraft:
        first, _, remaining = rest.partition(" ")
        if first == "--turn":
            token, _, message = remaining.lstrip().partition(" ")
            target = self._steer_target(token)
        elif first in self.known:
            target, message = self._steer_target(first), remaining
        else:
            message = rest
            choices = self.steerable()
            if current:
                target = current  # the turn on screen, as before
            elif len(choices) == 1:
                target = next(iter(choices))
            else:
                raise SteerRefused("choose a turn" if choices else "no running turn",
                                   sorted(set(choices.values())))
        if not message.strip():
            raise ValueError("Enter a steering message")
        if paste_tokens(message):
            raise PastedSteerRefused(message)
        active = self.active.get(target, {})
        return SteeringDraft(operation, target, message, active.get("owner_steering") is not None)

    @staticmethod
    def send_steering(client, draft: SteeringDraft) -> str:
        if paste_tokens(draft.message):
            raise PastedSteerRefused(draft.message)
        result = client.send("steer", id=draft.turn, operation=draft.operation, message=draft.message)
        outcome = result.get("outcome")
        status = owner_steer_rpc_status(outcome)
        if not draft.next_step:
            return "Steering queued" if status is not None else "Steering not confirmed"
        if status is None:
            raise ValueError("The steering request could not be queued")
        if status is OwnerSteerStatus.CLAIMED:
            return steering_line(status)
        return "Steering · waiting for the next step"
