"""Questions put to the ACP host, each of which ends exactly once (SUB-603)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .protocol import AcpErrorCode, AcpProtocolError, JsonRpcResponse

__all__ = ["DecidedElsewhere", "HostQuestions", "LateAnswer", "QuestionEnd", "Unanswered"]


class QuestionEnd(StrEnum):
    """What ended a question. Whatever comes first stands."""

    ANSWERED = "answered"
    TURN_CANCELLED = "turn_cancelled"
    DECIDED_ELSEWHERE = "decided_elsewhere"
    DISCONNECTED = "disconnected"


class Unanswered(Exception):
    """The question ended before the host answered it."""

    def __init__(self, end: QuestionEnd) -> None:
        super().__init__(end.value)
        self.end = end


class DecidedElsewhere:
    """Settled once when someone else decides an approval; wakes whoever is still asking about it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wake: Callable[[], None] | None = None
        self.settled = False

    def settle(self) -> None:
        with self._lock:
            self.settled = True
            wake = self._wake
        if wake is not None:
            wake()

    def wake_with(self, wake: Callable[[], None]) -> None:
        """Call WAKE on settlement; at once when it is already settled."""
        with self._lock:
            self._wake = wake
            settled = self.settled
        if settled:
            wake()


@dataclass(frozen=True, slots=True)
class LateAnswer:
    """An answer to a question that was already over. It decides nothing."""

    session_id: str
    tool_call_id: str
    end: QuestionEnd


@dataclass(slots=True)
class _Question:
    session_id: str
    tool_call_id: str
    over: threading.Event = field(default_factory=threading.Event)
    end: QuestionEnd | None = None
    response: JsonRpcResponse | None = None


class HostQuestions:
    """The questions of one connection. A question waits for its answer without a time limit."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._questions: dict[str, _Question] = {}
        self._disconnected = False

    def ask(
        self,
        send: Callable[[str], None],
        *,
        session_id: str,
        tool_call_id: str,
        decided: DecidedElsewhere | None,
    ) -> Mapping[str, Any]:
        """SEND the question under a fresh request id and return the host's result object."""
        question = _Question(session_id, tool_call_id)
        with self._lock:
            if self._disconnected:
                raise Unanswered(QuestionEnd.DISCONNECTED)
            request_id = f"srv-{len(self._questions) + 1}"
            self._questions[request_id] = question
        if decided is not None:
            decided.wake_with(lambda: self._end(question, QuestionEnd.DECIDED_ELSEWHERE))
        if not question.over.is_set():
            send(request_id)
        question.over.wait()
        response, question.response = question.response, None
        if response is None:
            raise Unanswered(question.end)
        if response.error is not None:
            raise AcpProtocolError(
                AcpErrorCode.INTERNAL_ERROR,
                "client_request_error",
                response.error.message,
                data={"requestId": request_id, "clientErrorCode": response.error.code},
            )
        if not isinstance(response.result, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "invalid_client_response_result",
                "The host's answer must be a JSON object",
                data={"requestId": request_id},
            )
        return response.result

    def answer(self, response: JsonRpcResponse) -> LateAnswer | None:
        """Take the host's answer; a LateAnswer when the question was already over."""
        with self._lock:
            question = self._questions.get(response.req_id) if isinstance(response.req_id, str) else None
            if question is None:
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_REQUEST,
                    "unknown_response_id",
                    f"No question was asked with id {response.req_id!r}",
                )
            if question.end is None:
                question.response = response
                question.end = QuestionEnd.ANSWERED
                question.over.set()
                return None
        if question.end is QuestionEnd.TURN_CANCELLED and _says_cancelled(response):
            return None  # The reply ACP requires of a host that cancelled the turn.
        return LateAnswer(question.session_id, question.tool_call_id, question.end)

    def cancel(self, session_id: str) -> None:
        with self._lock:
            asked = [question for question in self._questions.values() if question.session_id == session_id]
        for question in asked:
            self._end(question, QuestionEnd.TURN_CANCELLED)

    def disconnect(self) -> None:
        with self._lock:
            self._disconnected = True
            asked = list(self._questions.values())
        for question in asked:
            self._end(question, QuestionEnd.DISCONNECTED)

    def _end(self, question: _Question, end: QuestionEnd) -> None:
        with self._lock:
            if question.end is None:
                question.end = end
                question.over.set()


def _says_cancelled(response: JsonRpcResponse) -> bool:
    outcome = response.result.get("outcome") if isinstance(response.result, Mapping) else None
    return isinstance(outcome, Mapping) and outcome.get("outcome") == "cancelled"
