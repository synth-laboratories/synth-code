"""One read of the ChatGPT subscription's usage windows, and why a read gave none (SUB-616)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from http.client import HTTPException
from typing import Any
from urllib import error, request

from .limits import LIMITS

__all__ = ["UsageReadFault", "UsageReply", "read_usage"]


class UsageReadFault(StrEnum):
    """Why ChatGPT reported no usage windows."""

    NO_ANSWER = "chatgpt_usage_no_answer"
    SIGN_IN_REFUSED = "chatgpt_usage_sign_in_refused"
    RATE_LIMITED = "chatgpt_usage_rate_limited"
    SERVER_FAULT = "chatgpt_usage_server_fault"
    REFUSED = "chatgpt_usage_refused"
    UNREADABLE = "chatgpt_usage_unreadable"
    NOT_REPORTED = "chatgpt_usage_not_reported"

    @property
    def cause(self) -> str:
        return {
            self.NO_ANSWER: "ChatGPT did not answer",
            self.SIGN_IN_REFUSED: "ChatGPT no longer accepts the sign-in",
            self.RATE_LIMITED: "ChatGPT is limiting usage reads",
            self.SERVER_FAULT: "ChatGPT answered with a server fault",
            self.REFUSED: "ChatGPT refused the usage read",
            self.UNREADABLE: "ChatGPT's usage reply could not be read",
            self.NOT_REPORTED: "ChatGPT reported no limits",
        }[self]


@dataclass(frozen=True, slots=True)
class UsageReply:
    """The reported plan and limits; ``fault`` is set exactly when ``rate_limit`` is absent."""

    plan: str | None
    rate_limit: Mapping[str, Any] | None
    fault: UsageReadFault | None


def _refused(status: int) -> UsageReadFault:
    if status >= 500:
        return UsageReadFault.SERVER_FAULT
    return {
        401: UsageReadFault.SIGN_IN_REFUSED,
        403: UsageReadFault.SIGN_IN_REFUSED,
        429: UsageReadFault.RATE_LIMITED,
    }.get(status, UsageReadFault.REFUSED)


def read_usage(req: request.Request, open_url: Callable[..., Any]) -> UsageReply:
    """Send the usage GET. It starts no model turn and changes nothing at ChatGPT."""
    try:
        with open_url(req, timeout=LIMITS.account_http_timeout_seconds) as response:
            raw = response.read(LIMITS.account_http_response_bytes_max + 1)
    except error.HTTPError as refused:
        with refused:
            return UsageReply(None, None, _refused(refused.code))
    except (OSError, HTTPException):
        return UsageReply(None, None, UsageReadFault.NO_ANSWER)
    if len(raw) > LIMITS.account_http_response_bytes_max:
        return UsageReply(None, None, UsageReadFault.UNREADABLE)
    try:
        payload = json.loads(raw)
    except ValueError:
        return UsageReply(None, None, UsageReadFault.UNREADABLE)
    if not isinstance(payload, Mapping):
        return UsageReply(None, None, UsageReadFault.UNREADABLE)
    plan = payload.get("plan_type") or payload.get("chatgpt_plan_type") or payload.get("plan")
    rate_limit = payload.get("rate_limit")
    if not isinstance(rate_limit, Mapping):
        return UsageReply(plan, None, UsageReadFault.NOT_REPORTED)
    return UsageReply(plan, rate_limit, None)
