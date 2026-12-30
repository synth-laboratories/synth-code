"""Sending one stateless step again after a refusal that a later identical request can pass.

One rule for every account that a step reaches directly: the service's own delay, else a growing one, and one
bound for all the waits of a step. The caller says which refusals qualify, because only it knows whether the
service may have begun to answer.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import TypeVar

from . import shoal
from .limits_python import LIMITS as PY_LIMITS

__all__ = ["until_answered"]

Answer = TypeVar("Answer")


_MIN_POSITIVE_RETRY_AFTER_SECONDS = PY_LIMITS.provider_retry_min_seconds
_MAX_ATTEMPTS = PY_LIMITS.provider_attempts


def until_answered(
    send: Callable[[], Answer], *, again: Callable[[shoal.ShoalError], bool],
    on_event: Callable[[Mapping[str, object]], None] | None = None,
    clock: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None,
) -> Answer:
    """SEND's answer. The last refusal, once AGAIN says no or the bound is spent."""
    now, pause = clock or time.monotonic, sleep or time.sleep
    delays = shoal._UPSTREAM_BACKOFF_SECONDS
    deadline = now() + shoal.UPSTREAM_THROTTLE_WAIT_SECONDS
    attempt = 1
    while True:
        try:
            return send()
        except shoal.ShoalError as refusal:
            if not again(refusal) or attempt >= _MAX_ATTEMPTS:
                raise
            asked = refusal.retry_after
            if asked is None:
                delay = delays[min(attempt - 1, len(delays) - 1)]
            elif asked > 0:
                delay = min(max(asked, _MIN_POSITIVE_RETRY_AFTER_SECONDS), delays[-1])
            else:
                delay = asked
            if delay < 0 or delay > deadline - now():
                raise
            attempt += 1
            if on_event is not None:
                on_event({"type": shoal.RETRYING_EVENT, "attempt": attempt, "code": refusal.code,
                          "upstream_status": refusal.status, "delay_seconds": delay})
            pause(delay)
