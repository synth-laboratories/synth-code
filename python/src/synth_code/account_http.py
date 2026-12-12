"""Bounded JSON calls to the account and inference authorities."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from urllib import error, request

from .limits import LIMITS
from .shoal import opener

INKLING = "inkling-2-mini"


SERVICE_HTTP = "service_http"


class FreeUsageRefusal(StrEnum):
    """The Core/Shoal free-usage refusal codes supported by sign-in."""

    ALLOWANCE_EXHAUSTED = "weekly_allowance_exhausted"
    LEASE_CAP_REACHED = "shoal_budget_limit_exceeded"
    SESSION_EXPIRED = "shoal_session_expired"
    ACCOUNT_INELIGIBLE = "free_usage_account_ineligible"

    @property
    def message(self) -> str:
        return {
            self.ALLOWANCE_EXHAUSTED: "You've used your free allowance. Try again after it resets.",
            self.LEASE_CAP_REACHED: (
                "This session has reached its usage limit. Sign in again to start a new session."
            ),
            self.SESSION_EXPIRED: "Your Synth session expired. Sign in again to continue.",
            self.ACCOUNT_INELIGIBLE: (
                "This account is not eligible for free usage. Sign in with an eligible Synth account."
            ),
        }[self]

    @classmethod
    def parse(cls, code: str) -> FreeUsageRefusal | None:
        try:
            return cls(code)
        except ValueError:
            return None


@dataclass(frozen=True, slots=True)
class AdapterCode:
    """A refusal code split into its stable base, optional detail and HTTP status.

    The wire form is ``base[_status][:detail]``: ``service_http_401``,
    ``customer_credential_unavailable:sdk``. Classifiers match ``base`` and
    ``status``; ``detail`` only narrows the diagnosis.
    """

    base: str
    detail: str | None = None
    status: int | None = None

    def __post_init__(self):
        if not self.base or ":" in self.base:
            raise ValueError(f"invalid adapter code base: {self.base!r}")

    @classmethod
    def parse(cls, wire: str) -> AdapterCode:
        base, sep, detail = wire.partition(":")
        head, _, tail = base.rpartition("_")
        if head == SERVICE_HTTP and tail.isdigit():
            return cls(head, detail if sep else None, int(tail))
        return cls(base, detail if sep else None)

    def __str__(self) -> str:
        wire = self.base if self.status is None else f"{self.base}_{self.status}"
        return wire if self.detail is None else f"{wire}:{self.detail}"


class AdapterError(RuntimeError):
    """An account/inference authority refusal; ``kind`` is the structured code."""

    def __init__(self, code: str | AdapterCode, *, uncertain, retry_after: str | None = None):
        self.kind = code if isinstance(code, AdapterCode) else AdapterCode.parse(code)
        self.code = str(self.kind)
        self.uncertain = uncertain
        self.retry_after = retry_after
        super().__init__(self.code)


def _core_error_code(response):
    raw = response.read(LIMITS.account_http_response_bytes_max + 1)
    if len(raw) > LIMITS.account_http_response_bytes_max:
        return SERVICE_HTTP
    try:
        body = json.loads(raw)
        code = body["error"]["code"]
    except (TypeError, ValueError, KeyError):
        return SERVICE_HTTP
    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code):
        return code
    return SERVICE_HTTP


def api(url, token, *, payload=None, key=None, method=None, typed_core_errors=False):
    mutating = payload is not None or (
        method is not None and method not in ("GET", "HEAD")
    )
    headers = {"Authorization": "Bearer " + token}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    req = request.Request(
        url,
        headers=headers,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
    )
    try:
        with opener().open(req, timeout=LIMITS.account_http_timeout_seconds) as response:
            data = response.read(LIMITS.account_http_response_bytes_max + 1)
            if len(data) > LIMITS.account_http_response_bytes_max:
                raise AdapterError("service_response_limit", uncertain=mutating)
            if not data and response.status == 204:
                return {}, response.headers
            return json.loads(data), response.headers
    except error.HTTPError as exc:
        with exc:
            code = _core_error_code(exc) if typed_core_errors else SERVICE_HTTP
        raise AdapterError(
            AdapterCode(code, status=exc.code),
            uncertain=mutating and exc.code >= 500,
            retry_after=exc.headers.get("Retry-After") if typed_core_errors else None,
        ) from exc
    except (TimeoutError, error.URLError) as exc:
        raise AdapterError("service_unreachable", uncertain=mutating) from exc
