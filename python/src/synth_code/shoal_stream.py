"""Bounded decoding and continuation of an accepted Shoal Responses stream."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import IncompleteRead
from time import monotonic

from .limits import LIMITS
from .provider_problem import ProviderProblem

__all__ = [
    "PROGRESS_DELTAS",
    "IncompleteResponse",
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
        detail: str | None = None,
    ):
        self.code = code
        # The provider's own sentence, for refusals whose code is not one we know.
        self.detail = detail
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


class IncompleteResponse(ShoalError):
    """The service ended its answer early and settled it: RESPONSE has its usage and its charge."""

    REASONS = frozenset({"max_output_tokens", "content_filter"})

    def __init__(self, response: object):
        self.response = response if isinstance(response, dict) else {}
        details = self.response.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        self.reason: str | None = reason if reason in self.REASONS else None
        super().__init__("incomplete_response", detail=self.reason)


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


# Shorter text is a test's placeholder, and replacing it would damage ordinary words.
_CREDENTIAL_CHARS_MIN = 8


def without_credential(data: bytes, credential: str | None) -> bytes:
    """An error's DATA without the credential of its request; None is a request that carried none.

    An error can quote the request it refuses, and its words go into the journal. This runs on
    the bytes received, because a later cut of a long sentence could leave part of the credential.
    """
    if credential is None or len(credential) < _CREDENTIAL_CHARS_MIN:
        return data
    for form in {credential, json.dumps(credential)[1:-1]}:
        data = data.replace(form.encode(), b"[credential]")
    return data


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
    credential: str | None = None,
):
    if response.headers.get_content_type() != "text/event-stream":
        if cursor is not None and cursor.resuming:
            raise StreamInterrupted("shoal_resume_not_event_stream")
        body = response.read(line_bytes + 1)
        if len(body) > line_bytes:
            raise ValueError("Response exceeded byte limit")
        return json.loads(without_credential(body, credential))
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
            raise IncompleteResponse(envelope)
        elif (
            kind == "response.failed"
            and isinstance(envelope, dict)
            and envelope.get("status") == "cancelled"
        ):
            raise ShoalError("shoal_response_cancelled")
        elif kind in ("error", "response.failed"):
            event = json.loads(without_credential(b"\n".join(pieces), credential))
            problem = (
                ProviderProblem.from_error_event(event)
                if kind == "error"
                else ProviderProblem.from_failed_response(event.get("response"))
            )
            raise ShoalError(
                problem.code or "untyped_stream_error", status=problem.status, detail=problem.message
            )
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
