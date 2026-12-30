"""Keep authored inputs in submission order until the daemon acknowledges them."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, dataclass, replace
from enum import Enum, StrEnum
from math import ceil
from time import monotonic

from .client import Rejected
from .core_eligibility import runtime_core_refusal
from .fault_words import failed_line, why
from .limits import LIMITS
from .live_turns import submit_core_turn
from .omission import clip_chars
from .paste_blob import pending_draft_status, readable_draft
from .session import validate_message

MAX_PENDING = LIMITS.composer_pending_max
RETRY_DELAYS_MS = (80, 240, 600, 1400)
FAILURE_TEXT_MAX = LIMITS.composer_failure_text_max
RETRY_STATUS = "Retrying input"
EXHAUSTED_TEXT = "Delivery retries exhausted"


class DraftRevision(StrEnum):
    """How a draft relates to the restored input it came from."""

    # The text is unchanged: sending it again is the same input, so it keeps its id and
    # the daemon's `submit_input` dedupe returns the prior receipt if it was accepted.
    RESEND = "resend"
    # The owner edited the text: it is a new input and must be sent under a new id.
    EDITED = "edited"


class FailureReason(StrEnum):
    """Why an input left the delivery queue without being accepted."""

    # The daemon refused the input outright (`retryable` was not true).
    REJECTED = "rejected"
    # Every retry in `RETRY_DELAYS_MS` failed with a retryable error.
    RETRIES_EXHAUSTED = "retries_exhausted"
    # Local validation refused the input before it reached the daemon (a `ValueError`
    # from `submit_core_turn`, e.g. an image attachment the Core model cannot take).
    INVALID = "invalid"


class _Attempt(Enum):
    """How one failed submit attempt is classified."""

    # Acceptance is unknown (dropped connection, retryable refusal): retry, same id.
    TRANSIENT = "transient"
    # The daemon refused the input and said retrying will not help.
    REFUSED = "refused"
    # The input never left the terminal: local validation refused it.
    INVALID = "invalid"


_PARKED_REASON = {
    _Attempt.TRANSIENT: FailureReason.RETRIES_EXHAUSTED,
    _Attempt.REFUSED: FailureReason.REJECTED,
    _Attempt.INVALID: FailureReason.INVALID,
}


class PendingLimitReached(ValueError):
    """Typed refusal: the outbox already holds `MAX_PENDING` inputs (waiting or failed)."""

    def __init__(self, limit: int):
        super().__init__(f"Pending input limit {limit} reached")
        self.limit = limit


class UnknownFailedInput(LookupError):
    """Retry or discard named an input that is not in the failed set."""

    def __init__(self, identity: str):
        super().__init__(f"No failed input {identity}")
        self.identity = identity


class UnknownWaitingInput(LookupError):
    """Withdraw named an input that is not waiting, or is mid-submit."""

    def __init__(self, identity: str):
        super().__init__(f"No withdrawable input {identity}")
        self.identity = identity


@dataclass(frozen=True, slots=True)
class AuthoredInput:
    text: str
    identity: str
    expected_turn: str | None
    retry_count: int = 0
    failure: str | None = None
    failure_reason: FailureReason | None = None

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
        if self.failure_reason is not None:
            # Saved views carry the reason as its string value.
            object.__setattr__(self, "failure_reason", FailureReason(self.failure_reason))
        elif self.failure is not None:
            # Views saved before the typed reason carried only the failure text.
            legacy = (
                FailureReason.RETRIES_EXHAUSTED
                if EXHAUSTED_TEXT in self.failure
                else FailureReason.REJECTED
            )
            object.__setattr__(self, "failure_reason", legacy)
        if (self.failure is None) != (self.failure_reason is None):
            raise ValueError("Invalid saved input failure reason")
        validate_message(self.text)

    @property
    def failed(self) -> bool:
        return self.failure is not None

    def revision(self, draft: str) -> DraftRevision:
        return DraftRevision.RESEND if draft == self.text else DraftRevision.EDITED

    def snapshot(self):
        saved = asdict(self)
        if not self.retry_count:
            del saved["retry_count"]
        if self.failure is None:
            del saved["failure"]
            del saved["failure_reason"]
        else:
            saved["failure_reason"] = str(self.failure_reason)
        return saved


class ComposerDelivery:
    """FIFO outbox for authored inputs.

    `waiting[0]` is the only input ever in flight. An input that fails for good (a
    non-retryable refusal, or exhausted retries) is parked in `failed` with a typed
    reason, so the inputs behind it keep flowing; it leaves `failed` only when the
    owner asks, through `retry_failed` (same identity, so an input the daemon already
    accepted deduplicates) or `discard_failed`.
    """

    def __init__(self, saved, submit, *, clock: Callable[[], float] | None = None):
        if len(saved) > MAX_PENDING:
            raise ValueError(f"Pending input count {len(saved)} exceeds {MAX_PENDING}")
        entries = [AuthoredInput(**entry) for entry in saved]
        self.waiting = deque(entry for entry in entries if not entry.failed)
        # Saved inputs can include an outstanding send. The snapshot cannot
        # distinguish that case from a prompt that never left the terminal.
        self._unconfirmed = {entry.identity for entry in self.waiting}
        self.failed: list[AuthoredInput] = [entry for entry in entries if entry.failed]
        self.submit = submit
        self.active: Future | None = None
        self.retry_at: float | None = None
        self._clock = clock

    def _now(self) -> float:
        return monotonic() if self._clock is None else self._clock()

    def __len__(self) -> int:
        return len(self.waiting) + len(self.failed)

    def enqueue(self, text, identity, expected_turn=None):
        if len(self) >= MAX_PENDING:
            raise PendingLimitReached(MAX_PENDING)
        self.waiting.append(AuthoredInput(text, identity, expected_turn))

    def snapshot(self):
        return [entry.snapshot() for entry in (*self.failed, *self.waiting)]

    def retry_failed(self, identity: str, expected_turn: str | None) -> None:
        """Queue a failed input again, at the back, under its authored identity.

        `expected_turn` is the steering target *now*, chosen by the caller exactly as for a
        freshly typed prompt; the authored target is stale by the time the owner retries.
        """
        entry = self._take_failed(identity)
        if entry.failure_reason is FailureReason.RETRIES_EXHAUSTED:
            self._unconfirmed.add(identity)
        self.waiting.append(AuthoredInput(entry.text, entry.identity, expected_turn))

    def discard_failed(self, identity: str) -> AuthoredInput:
        """Drop a failed input from the outbox and hand it back (e.g. to the draft)."""
        return self._take_failed(identity)

    def in_flight(self, identity: str) -> bool:
        """Whether `identity` is the head input with a submit outstanding."""
        return self.active is not None and bool(self.waiting) and self.waiting[0].identity == identity

    def withdraw_waiting(self, identity: str) -> AuthoredInput:
        """Remove only a locally authored prompt known never to have been sent."""
        if identity in self._unconfirmed or self.in_flight(identity):
            raise UnknownWaitingInput(identity)
        for index, entry in enumerate(self.waiting):
            if entry.identity == identity and not entry.retry_count:
                del self.waiting[index]
                if index == 0:
                    self.retry_at = None
                return entry
        raise UnknownWaitingInput(identity)

    def _take_failed(self, identity: str) -> AuthoredInput:
        for index, entry in enumerate(self.failed):
            if entry.identity == identity:
                return self.failed.pop(index)
        raise UnknownFailedInput(identity)

    def timeout_ms(self, now: float) -> int | None:
        if self.retry_at is None:
            return None
        return max(0, ceil((self.retry_at - now) * 1000))

    def advance(self, client, draft):
        """Advance the oldest pending input without taking over the current draft.

        A model dispatch refusal returns the original input to an empty composer.
        The failed outbox retains it when the owner is already editing another draft.
        """
        changed = False
        restored = None
        refusal_status = None
        if self.active is not None and self.active.done():
            try:
                self.active.result()
            except Rejected as error:
                detail = error.refusal or error.fault or {}
                retryable = detail.get("retryable") is True
                refusal = runtime_core_refusal(error.refusal)
                if refusal is not None and not draft:
                    restored = self.waiting.popleft()
                    refusal_status = pending_draft_status(refusal[1])
                else:
                    self._record_failure(
                        ValueError(refusal[1]) if refusal is not None else error,
                        _Attempt.TRANSIENT if retryable else _Attempt.REFUSED,
                    )
            except OSError as error:
                # A dropped or refused connection (including the typed
                # `runtime_connect_refused`/`runtime_not_running` refusals) leaves the
                # daemon's acceptance unknown; the retry keeps the same id, so an input
                # the daemon already accepted is deduped rather than queued twice.
                self._record_failure(error, _Attempt.TRANSIENT)
            except ValueError as error:
                self._record_failure(error, _Attempt.INVALID)
            else:
                self.waiting.popleft()
            changed = True
            self.active = None

        if self.waiting and self.active is None and self.timeout_ms(self._now()) in (None, 0):
            entry = self.waiting[0]
            self.retry_at = None
            self.active = self.submit(
                submit_core_turn, client, entry.text, entry.identity, entry.expected_turn
            )
            # The active submit, then the receipt or retry count, takes over.
            self._unconfirmed.discard(entry.identity)
        return changed, restored, refusal_status or self.status()

    def reconcile_admissions(self, timeline) -> bool:
        """Retire only timed-out requests that later have a positive journal receipt."""
        missing = {
            entry.identity for entry in self.failed
            if entry.failure_reason is FailureReason.RETRIES_EXHAUSTED
        }
        if not missing:
            return False
        delivered = set()
        for event in reversed(timeline):
            if event["kind"] not in ("input.admitted", "input.steered"):
                continue
            identity = event["payload"].get("id")
            if identity in missing:
                delivered.add(identity)
                if delivered == missing:
                    break
        if not delivered:
            return False
        self.failed[:] = [entry for entry in self.failed if entry.identity not in delivered]
        return True

    def status(self) -> str:
        if self.failed:
            more = len(self.failed) - 1
            return self.failed[0].failure + (f" · {more} more failed" if more else "")
        if self.waiting and self.waiting[0].retry_count:
            return f"{RETRY_STATUS} {self.waiting[0].retry_count}/{len(RETRY_DELAYS_MS)}"
        return ""

    def _record_failure(self, error: ValueError | OSError, attempt: _Attempt) -> None:
        entry = self.waiting[0]
        if attempt is _Attempt.TRANSIENT and entry.retry_count < len(RETRY_DELAYS_MS):
            self.retry_at = self._now() + RETRY_DELAYS_MS[entry.retry_count] / 1000
            self.waiting[0] = replace(entry, retry_count=entry.retry_count + 1)
            return

        reason = _PARKED_REASON[attempt]
        prefix = f"{EXHAUSTED_TEXT} · " if reason is FailureReason.RETRIES_EXHAUSTED else ""
        # A refusal may quote the sent text; the failed row shows paste labels, never raw tokens.
        failure = clip_chars(readable_draft(failed_line("Pending draft", prefix + why(error))), FAILURE_TEXT_MAX)
        self.waiting.popleft()
        self.retry_at = None
        self.failed.append(replace(entry, failure=failure, failure_reason=reason))
