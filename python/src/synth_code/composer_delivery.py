"""Keep authored inputs in submission order until the daemon acknowledges them."""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from math import ceil
from time import monotonic

from .client import Rejected
from .live_turns import submit_core_turn
from .session import validate_message

MAX_PENDING = 16
RETRY_DELAYS_MS = (80, 240, 600, 1400)
FAILURE_TEXT_MAX = 256
RETRY_STATUS = "Retrying input"


class DraftRevision(StrEnum):
    """How a draft relates to the restored input it came from."""

    # The text is unchanged: sending it again is the same input, so it keeps its id and
    # the daemon's `submit_input` dedupe returns the prior receipt if it was accepted.
    RESEND = "resend"
    # The owner edited the text: it is a new input and must be sent under a new id.
    EDITED = "edited"


@dataclass(frozen=True, slots=True)
class AuthoredInput:
    text: str
    identity: str
    expected_turn: str | None
    retry_count: int = 0
    failure: str | None = None

    def __post_init__(self):
        if not isinstance(self.text, str) or not isinstance(self.identity, str) or not self.identity:
            raise ValueError("Invalid saved input")
        if self.expected_turn is not None and not isinstance(self.expected_turn, str):
            raise ValueError("Invalid saved steering target")
        if type(self.retry_count) is not int or not 0 <= self.retry_count <= len(RETRY_DELAYS_MS):
            raise ValueError("Invalid saved input retry count")
        if self.failure is not None and (
            not isinstance(self.failure, str) or not 1 <= len(self.failure) <= FAILURE_TEXT_MAX
        ):
            raise ValueError("Invalid saved input failure")
        validate_message(self.text)

    def revision(self, draft: str) -> DraftRevision:
        return DraftRevision.RESEND if draft == self.text else DraftRevision.EDITED

    def snapshot(self):
        saved = asdict(self)
        if not self.retry_count:
            del saved["retry_count"]
        if self.failure is None:
            del saved["failure"]
        return saved


class ComposerDelivery:
    def __init__(self, saved, submit):
        if len(saved) > MAX_PENDING:
            raise ValueError(f"Pending input count {len(saved)} exceeds {MAX_PENDING}")
        self.waiting = deque(AuthoredInput(**entry) for entry in saved)
        self.submit = submit
        self.active: Future | None = None
        self.retry_at: float | None = None

    def enqueue(self, text, identity, expected_turn=None):
        if len(self.waiting) == MAX_PENDING:
            raise ValueError(f"Pending input limit {MAX_PENDING} reached")
        self.waiting.append(AuthoredInput(text, identity, expected_turn))

    def snapshot(self):
        return [entry.snapshot() for entry in self.waiting]

    def timeout_ms(self, now: float) -> int | None:
        if self.retry_at is None:
            return None
        return max(0, ceil((self.retry_at - now) * 1000))

    def advance(self, client, draft):
        """Advance the oldest pending input without taking over the current draft."""
        changed = False
        restored = None
        if self.active is not None and self.active.done():
            try:
                self.active.result()
            except Rejected as error:
                detail = error.refusal or error.fault or {}
                self._record_failure(error, retryable=detail.get("retryable") is True)
            except OSError as error:
                # A dropped or refused connection (including the typed
                # `runtime_connect_refused`/`runtime_not_running` refusals) leaves the
                # daemon's acceptance unknown; the retry keeps the same id, so an input
                # the daemon already accepted is deduped rather than queued twice.
                self._record_failure(error, retryable=True)
            except ValueError as error:
                self._record_failure(error, retryable=False)
            else:
                self.waiting.popleft()
            changed = True
            self.active = None

        status = ""
        if self.waiting:
            entry = self.waiting[0]
            if entry.failure is not None:
                status = entry.failure
                if not draft:
                    restored = self.waiting.popleft()
                    changed = True
            elif entry.retry_count:
                status = f"{RETRY_STATUS} {entry.retry_count}/{len(RETRY_DELAYS_MS)}"

        if self.waiting and self.active is None:
            entry = self.waiting[0]
            if entry.failure is None and self.timeout_ms(monotonic()) in (None, 0):
                self.retry_at = None
                self.active = self.submit(
                    submit_core_turn, client, entry.text, entry.identity, entry.expected_turn
                )
        return changed, restored, status

    def _record_failure(self, error: ValueError | OSError, *, retryable: bool) -> None:
        entry = self.waiting[0]
        if retryable and entry.retry_count < len(RETRY_DELAYS_MS):
            self.retry_at = monotonic() + RETRY_DELAYS_MS[entry.retry_count] / 1000
            self.waiting[0] = replace(entry, retry_count=entry.retry_count + 1)
            return

        reason = "Delivery retries exhausted · " if retryable else ""
        failure = f"Pending draft · {reason}{error}"[:FAILURE_TEXT_MAX]
        self.waiting[0] = replace(entry, failure=failure)
