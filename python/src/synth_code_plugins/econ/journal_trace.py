"""Record the model steps of a Synth Code run in the trace, from its committed journal.

The journal commits each step as it ends, so it is the authority. This reader only follows it: it
can stop at any point and catch up later, and it records each step once.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Thread

from synth_code.client import Client
from synth_code.history import events

from .backend.synth_econ_project import EconError, Project
from .backend.synth_econ_trace import CallStatus
from .backend.synth_econ_trace_events import TokenUsage
from .backend.synth_econ_trace_recorder import (
    EndedCall,
    RecordOutcome,
    RunIdentity,
    RunRecorder,
)

__all__ = ["JournalFollower", "recording", "run_identity", "trace_folder"]

POLL_SECONDS = 2.0
STOP_SECONDS = 30.0
_UNREPORTED_MODEL = "unreported"
_STOPPED = frozenset({"cancelled", "interrupted"})


def trace_folder(project: Project, name: str) -> Path:
    return project.root / "traces" / name


def run_identity(project: Project, run: str) -> RunIdentity:
    state = project.read()
    return RunIdentity(
        problem=state["id"],
        question=state["question"].encode(),
        run_id=f"synth-code-{run}",
        stage="discovery",
        runner="synth-code",
    )


def _bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _count(usage: Mapping[str, object], name: str, part: str | None = None) -> int | None:
    value = usage.get(name)
    if part is not None:
        value = value.get(part) if type(value) is dict else None
    return value if type(value) is int and value >= 0 else None


def step_usage(receipt: object) -> TokenUsage | None:
    """Token counts from a step receipt. A count the provider left out stays unknown."""
    usage = receipt.get("usage") if type(receipt) is dict else None
    if type(usage) is not dict:
        return None
    counts = TokenUsage(
        input_tokens=_count(usage, "input_tokens"),
        cached_input_tokens=_count(usage, "input_tokens_details", "cached_tokens"),
        cache_write_input_tokens=_count(usage, "input_tokens_details", "cache_write_tokens"),
        output_tokens=_count(usage, "output_tokens"),
        reasoning_output_tokens=_count(usage, "output_tokens_details", "reasoning_tokens"),
    )
    return counts if counts.known() else None


@dataclass(slots=True)
class _Turn:
    reserved: Mapping[str, object] = field(default_factory=dict)
    rows: list[Mapping[str, object]] = field(default_factory=list)
    open_step: Mapping[str, object] | None = None

    def config(self, step: int) -> bytes:
        fields = ("display_name", "role", "provider", "model", "effort", "service_tier")
        request = self.open_step or {}
        return _bytes(
            {
                "step": step,
                "turn": {name: self.reserved.get(name) for name in fields},
                "request_digest": request.get("request_digest"),
            }
        )


class JournalFollower:
    """Turns journal rows into ended calls. ``cursor`` is the last row it has read."""

    def __init__(self, client: Client, recorder: RunRecorder) -> None:
        self._client = client
        self._recorder = recorder
        self._turns: dict[str, _Turn] = {}
        self.cursor = 0

    def catch_up(self) -> int:
        """Record every step that ended since the last call. Return how many were new."""
        recorded = 0
        for row in events(self._client, after=self.cursor):
            call = self._read(row)
            if call is not None:
                recorded += self._recorder.record(call) is RecordOutcome.RECORDED
            self.cursor = row["seq"]
        return recorded

    def _read(self, row: Mapping[str, object]) -> EndedCall | None:
        turn_id, kind, payload = row["turn"], row["kind"], row["payload"]
        if type(turn_id) is not str:
            return None
        turn = self._turns.setdefault(turn_id, _Turn())
        turn.rows.append(row)
        match kind:
            case "turn.reserved":
                turn.reserved = payload
            case "step.requested":
                turn.open_step = payload | {"at": row["at"]}
            case "step.answered":
                receipt = payload.get("receipt")
                return self._end(turn_id, turn, row, CallStatus.COMPLETED, step_usage(receipt))
            case "turn.finished":
                outcome = payload["outcome"]["kind"]
                open_call = turn.open_step is not None and outcome != "completed"
                status = CallStatus.INTERRUPTED if outcome in _STOPPED else CallStatus.FAILED
                call = self._end(turn_id, turn, row, status, None) if open_call else None
                del self._turns[turn_id]
                return call
        return None

    def _end(
        self,
        turn_id: str,
        turn: _Turn,
        row: Mapping[str, object],
        status: CallStatus,
        usage: TokenUsage | None,
    ) -> EndedCall:
        payload, request = row["payload"], turn.open_step
        if request is None:
            raise EconError(f"Journal row {row['seq']} ends a step nobody requested")
        step = request["step"]
        call_id = f"{turn_id}-{step}"
        outcome = _bytes(payload)
        completed = status is CallStatus.COMPLETED
        calls = payload.get("function_calls") if completed else None
        call = EndedCall(
            id=call_id,
            model=turn.reserved.get("model") or _UNREPORTED_MODEL,
            status=status,
            request=None,
            config=turn.config(step),
            events=b"".join(_bytes(item) for item in turn.rows),
            answer=outcome if completed else None,
            failure=None if completed else outcome,
            usage=usage,
            started_at=request["at"],
            ended_at=row["at"],
            tool_calls=tuple(
                {
                    "tool_call_id": item.get("call_id"),
                    "function_name": item.get("name"),
                    "arguments": item.get("arguments"),
                }
                for item in calls or ()
            ),
        )
        turn.rows, turn.open_step = [], None
        return call


@contextmanager
def recording(project: Project, state: Path, run: str) -> Iterator[None]:
    """Follow ``run`` while the workspace is open, and catch up once more when it closes."""
    recorder = RunRecorder(trace_folder(project, f"run-{run}"), run_identity(project, run))
    stop = Event()
    failures: list[Exception] = []

    def follow() -> None:
        try:
            with Client(state, run) as client:
                follower = JournalFollower(client, recorder)
                while True:
                    last = stop.is_set()
                    follower.catch_up()
                    if last:
                        return
                    stop.wait(POLL_SECONDS)
        except (ValueError, OSError, KeyError) as error:
            failures.append(error)

    thread = Thread(target=follow, name="econ-trace-recorder", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(STOP_SECONDS)
    if thread.is_alive():
        raise EconError("The trace recorder did not stop. Run synth-econ trace record-run to catch up.")
    if failures:
        raise EconError(f"The trace stopped recording: {failures[0]}") from failures[0]
