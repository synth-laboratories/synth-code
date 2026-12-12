"""Bounded decoding and continuation of an accepted Shoal Responses stream."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import IncompleteRead
from time import monotonic

from .limits import LIMITS

__all__ = [
    "PROGRESS_DELTAS",
    "ResponseCursor",
    "ShoalError",
    "StreamInterrupted",
    "require_served_model",
    "response_body",
]

STREAM_PROGRESS_TIMEOUT_SECONDS = LIMITS.provider_stream_progress_timeout_seconds
PROGRESS_DELTAS = frozenset(
    {
        "response.output_text.delta",
        "response.refusal.delta",
        "response.reasoning_text.delta",
        "response.reasoning_summary_text.delta",
        "response.function_call_arguments.delta",
    }
)


class ShoalError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        status: int | None = None,
        stage: str | None = None,
        retry_after: float | None = None,
    ):
        self.code = code
        self.status = status
        # The refusing service's stage when its body names one (Gateway `call_admission`).
        self.stage = stage
        # Server-requested retry delay in seconds (from JSON `retry_after_ms` or HTTP `Retry-After`).
        self.retry_after = retry_after
        self.response_started = False
        self.shoal_response_id: str | None = None
        super().__init__(
            f"Shoal HTTP {status}: {code}"
            if status is not None
            else f"Shoal failed: {code}"
        )


class ResponseProgressTimeout(TimeoutError):
    """A started SSE response stopped producing model output."""


class StreamInterrupted(ShoalError):
    """The HTTP stream ended without a terminal response receipt."""


@dataclass(slots=True)
class ResponseCursor:
    """Last event delivered from a stream with confirmed response retention."""

    response_id: str
    sequence: int = 0
    bytes_read: int = 0
    contiguous: bool = True
    resuming: bool = False

    @classmethod
    def retained(
        cls, response_id: str | None, retention: str | None
    ) -> ResponseCursor | None:
        if response_id is None or retention is None:
            return None
        if re.fullmatch(r"stored:[1-9][0-9]{0,11}s", retention) is None:
            return None
        return cls(response_id)

    @property
    def can_resume(self) -> bool:
        return self.contiguous and self.sequence > 0 and not self.resuming

    def observe(self, event: dict[str, object]) -> None:
        kind = event.get("type")
        sequence = event.get("sequence_number")
        valid = (
            type(sequence) is int
            and sequence == self.sequence + 1
            and sequence < (1 << 63)
        )
        if kind in (
            "response.created",
            "response.in_progress",
            "response.completed",
            "response.incomplete",
            "response.failed",
        ):
            envelope = event.get("response")
            valid = (
                valid
                and isinstance(envelope, dict)
                and envelope.get("id") == self.response_id
            )
        if not valid:
            self.contiguous = False
            if self.resuming:
                raise StreamInterrupted("shoal_resume_cursor_mismatch")
            return
        self.sequence = sequence


def _readline(response, line_bytes: int) -> bytes:
    try:
        return response.readline(line_bytes)
    except (ConnectionError, IncompleteRead) as failure:
        raise StreamInterrupted("incomplete_stream") from failure


def response_body(
    response,
    on_delta,
    on_event,
    *,
    line_bytes,
    stream_bytes,
    clock=monotonic,
    response_id=None,
    expected_model=None,
    cursor=None,
):
    if response.headers.get_content_type() != "text/event-stream":
        if cursor is not None and cursor.resuming:
            raise StreamInterrupted("shoal_resume_not_event_stream")
        body = response.read(line_bytes + 1)
        if len(body) > line_bytes:
            raise ValueError("Response exceeded byte limit")
        return json.loads(body)
    size = cursor.bytes_read if cursor is not None else 0
    event_size = 0
    pieces = []
    deadline = clock() + STREAM_PROGRESS_TIMEOUT_SECONDS
    queued = False

    def consume():
        nonlocal deadline, queued
        event = json.loads(b"\n".join(pieces))
        kind = event.get("type")
        delta = event.get("delta")
        envelope = event.get("response")
        if cursor is not None:
            cursor.observe(event)
        if (
            kind in ("response.created", "response.in_progress", "response.completed")
            and expected_model is not None
            and isinstance(envelope, dict)
            and "model" in envelope
        ):
            require_served_model(envelope, expected_model)
        if (
            response_id is not None
            and isinstance(envelope, dict)
            and envelope.get("id") == response_id
        ):
            if kind == "response.created" and envelope.get("status") == "queued":
                queued = True
                if on_event is not None:
                    on_event({"type": "synth_code.shoal_queued"})
            elif kind == "response.in_progress" and queued:
                queued = False
                deadline = clock() + STREAM_PROGRESS_TIMEOUT_SECONDS
                if on_event is not None:
                    on_event({"type": "synth_code.shoal_dispatched"})
        if kind in PROGRESS_DELTAS and isinstance(delta, str) and delta:
            deadline = clock() + STREAM_PROGRESS_TIMEOUT_SECONDS
        if on_event is not None:
            on_event(event)
        if kind == "response.output_text.delta" and on_delta is not None:
            on_delta(event["delta"])
        elif kind == "response.completed":
            return event["response"]
        elif kind == "response.incomplete":
            raise ShoalError("incomplete_response")
        elif (
            kind == "response.failed"
            and isinstance(envelope, dict)
            and envelope.get("status") == "cancelled"
        ):
            raise ShoalError("shoal_response_cancelled")
        elif kind in ("error", "response.failed"):
            code = event.get("code") or (
                event.get("response", {}).get("error") or {}
            ).get("code")
            raise ShoalError(code if isinstance(code, str) else "untyped_stream_error")
        return None

    while line := _readline(response, line_bytes + 1):
        if clock() >= deadline:
            raise ResponseProgressTimeout("Shoal stream stopped producing model output")
        size += len(line)
        if cursor is not None:
            cursor.bytes_read = size
        event_size += len(line)
        if size > stream_bytes or event_size > line_bytes:
            raise ShoalError("response_too_large")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data = line[5:].lstrip()
            if data == b"[DONE]":
                break
            pieces.append(data)
        elif not line:
            event_size = 0
            if pieces:
                complete = consume()
                pieces.clear()
                if complete is not None:
                    return complete
    raise StreamInterrupted("incomplete_stream")


def require_served_model(result: Mapping[str, object], expected_model: str) -> None:
    if result.get("model") != expected_model:
        raise ValueError("Served model differs from requested model")
