"""Bounded JSON calls to the account and inference authorities."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from http.client import HTTPException
from urllib import error, request

from .limits import LIMITS
from .shoal import CREDENTIAL_EXPIRED, SESSION_EXPIRED, opener
from .sign_in_token import AuthorityRefusal, AuthorityRefused, bearer_after_refusal

INKLING = "inkling-2-mini"
CREDENTIAL_UNAVAILABLE = "customer_credential_unavailable"


SERVICE_HTTP = "service_http"
_SAFE_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,95}")
_SAFE_REASON_CATEGORY_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SAFE_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_JWT_FRAGMENT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")


def sanitize_error_code(value: object) -> str | None:
    """Return a bounded lowercase snake_case error code or None."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed if _SAFE_CODE_RE.fullmatch(trimmed) is not None else None


def sanitize_reason_category(value: object) -> str | None:
    """Return a bounded lowercase snake_case reason_category identifier or None."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip().lower()
    return trimmed if _SAFE_REASON_CATEGORY_RE.fullmatch(trimmed) is not None else None


def sanitize_request_id(value: object) -> str | None:
    """Return a bounded, secret-free request ID token or None."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed or _SAFE_REQUEST_ID_RE.fullmatch(trimmed) is None:
        return None
    if trimmed.lower().startswith("sk-") or _JWT_FRAGMENT_RE.search(trimmed) is not None:
        return None
    return trimmed


def extract_request_id(headers: object) -> str | None:
    """Read and sanitize `X-Request-Id` from an HTTP header mapping."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    return sanitize_request_id(getter("X-Request-Id")) or sanitize_request_id(getter("x-request-id"))


def parse_eligibility_payload(
    body: object,
    headers: object = None,
    *,
    expected_kind: str,
) -> dict[str, object]:
    """Validate and sanitize a read-only Core eligibility projection envelope."""
    header_req_id = extract_request_id(headers)
    if not isinstance(body, Mapping) or not isinstance(body.get("eligible"), bool):
        raise AdapterError(
            "eligibility_response_invalid",
            uncertain=False,
            request_id=header_req_id,
        )
    raw_models = body.get("allowed_models")
    allowed_models = (
        [item.strip() for item in raw_models]
        if isinstance(raw_models, list)
        and all(isinstance(item, str) and item.strip() for item in raw_models)
        else None
    )
    raw_reset = body.get("reset_at")
    reset_at = raw_reset.strip() if isinstance(raw_reset, str) and raw_reset.strip() else None
    raw_kind = body.get("session_kind")
    session_kind = raw_kind.strip() if isinstance(raw_kind, str) and raw_kind.strip() else expected_kind
    raw_funding = body.get("funding_source")
    funding_source = raw_funding.strip() if isinstance(raw_funding, str) and raw_funding.strip() else None
    remaining = body.get("remaining_micros")
    max_lease = body.get("max_lease_micros")
    result: dict[str, object] = {
        "schema_version": body.get("schema_version") if isinstance(body.get("schema_version"), str) else None,
        "provisional": bool(body.get("provisional", True)),
        "session_kind": session_kind,
        "eligible": body["eligible"],
        "funding_source": funding_source,
        "remaining_micros": remaining if type(remaining) is int and remaining >= 0 else None,
        "max_lease_micros": max_lease if type(max_lease) is int and max_lease >= 0 else None,
        "reset_at": reset_at,
        "code": sanitize_error_code(body.get("code")),
        "reason_category": sanitize_reason_category(body.get("reason_category")),
        "request_id": sanitize_request_id(body.get("request_id")) or header_req_id,
    }
    if "allowed_models" in body:
        result["allowed_models"] = allowed_models
    return result


class FreeUsageRefusal(StrEnum):
    """The Core/Shoal free-usage refusal codes supported by sign-in."""

    ALLOWANCE_EXHAUSTED = "weekly_allowance_exhausted"
    LEASE_CAP_REACHED = "shoal_budget_limit_exceeded"
    SESSION_EXPIRED = SESSION_EXPIRED
    CREDENTIAL_EXPIRED = CREDENTIAL_EXPIRED
    ACCOUNT_INELIGIBLE = "free_usage_account_ineligible"

    @property
    def message(self) -> str:
        return {
            self.ALLOWANCE_EXHAUSTED: "You've used your free allowance. Try again after it resets.",
            self.LEASE_CAP_REACHED: (
                "This session has reached its usage limit. Sign in again to start a new session."
            ),
            self.SESSION_EXPIRED: "Your Synth session expired. Sign in again to continue.",
            self.CREDENTIAL_EXPIRED: "Your Synth session expired. Sign in again to continue.",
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
        if head and tail.isdigit() and len(tail) == 3 and 100 <= int(tail) <= 599:
            return cls(head, detail if sep else None, int(tail))
        return cls(base, detail if sep else None)

    def __str__(self) -> str:
        wire = self.base if self.status is None else f"{self.base}_{self.status}"
        return wire if self.detail is None else f"{wire}:{self.detail}"


class AdapterError(RuntimeError):
    """An account/inference authority refusal; ``kind`` is the structured code."""

    def __init__(
        self,
        code: str | AdapterCode,
        *,
        uncertain,
        retry_after: str | None = None,
        reason_category: str | None = None,
        request_id: str | None = None,
        service_code: object = None,
    ):
        self.kind = code if isinstance(code, AdapterCode) else AdapterCode.parse(code)
        self.code = str(self.kind)
        self.uncertain = uncertain
        self.retry_after = retry_after
        self.reason_category = sanitize_reason_category(reason_category)
        self.request_id = sanitize_request_id(request_id)
        # What the service itself said, where ``code`` names only the HTTP status.
        self.service_code = sanitize_error_code(service_code)
        super().__init__(self.code)


def sign_in_error(refused: AuthorityRefused) -> AdapterError:
    """The account call's error for a sign-in authority that gave no token."""
    if refused.code is AuthorityRefusal.CREDENTIAL_STORE_BUSY:
        return AdapterError(refused.code.value, uncertain=False)
    return AdapterError(AdapterCode(CREDENTIAL_UNAVAILABLE, refused.code.value), uncertain=False)


def _error_body(response) -> Mapping[str, object]:
    """The JSON object of an error reply; empty when it is not one, or was cut."""
    try:
        raw = response.read(LIMITS.account_http_response_bytes_max + 1)
        body = json.loads(raw) if len(raw) <= LIMITS.account_http_response_bytes_max else None
    except (OSError, HTTPException, ValueError):
        return {}
    return body if isinstance(body, Mapping) else {}


def service_code(body: Mapping[str, object]) -> object:
    """The code of an error reply, in Core's envelope or as a plain problem document."""
    envelope = body.get("error")
    return envelope.get("code") if isinstance(envelope, Mapping) else body.get("code")


def _parse_core_error(body: Mapping[str, object]) -> tuple[str, str | None, str | None]:
    """Parse safe `(code, reason_category, request_id)` from a structured Core error body."""
    err = body.get("error")
    err_obj = err if isinstance(err, Mapping) else {}
    code = sanitize_error_code(err_obj.get("code")) or SERVICE_HTTP
    reason_category = sanitize_reason_category(
        err_obj.get("reason_category") or body.get("reason_category")
    )
    request_id = sanitize_request_id(
        err_obj.get("request_id") or body.get("request_id")
    )
    return code, reason_category, request_id


def api(url, token, *, payload=None, key=None, method=None, typed_core_errors=False):
    """One JSON call. A saved sign-in whose token ended early is renewed, and the call sent once more.

    A 401 means that the service did nothing, and the second call carries the same key and body.
    """
    options = {"payload": payload, "key": key, "method": method, "typed_core_errors": typed_core_errors}
    try:
        return _call(url, token, **options)
    except AdapterError as refused:
        try:
            renewed = bearer_after_refusal(
                url, token, refused.kind.status or 0, refused.service_code, reads=not _mutating(payload, method)
            )
        except AuthorityRefused as failure:
            raise sign_in_error(failure) from failure
        if renewed is None:
            raise
    return _call(url, renewed, **options)


def _mutating(payload: object, method: str | None) -> bool:
    return payload is not None or method not in (None, "GET", "HEAD")


def _call(url, token, *, payload, key, method, typed_core_errors):
    mutating = _mutating(payload, method)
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
                raise AdapterError(
                    "service_response_limit",
                    uncertain=mutating,
                    request_id=extract_request_id(response.headers),
                )
            if not data and response.status == 204:
                return {}, response.headers
            return json.loads(data), response.headers
    except error.HTTPError as exc:
        header_req_id = extract_request_id(exc.headers)
        with exc:
            body = _error_body(exc) if typed_core_errors or exc.code == HTTPStatus.UNAUTHORIZED else {}
            if typed_core_errors:
                code, reason_category, body_req_id = _parse_core_error(body)
            else:
                code, reason_category, body_req_id = SERVICE_HTTP, None, None
        retry_after = (
            exc.headers.get("Retry-After")
            if typed_core_errors and exc.headers is not None
            else None
        )
        raise AdapterError(
            AdapterCode(code, status=exc.code),
            uncertain=mutating and exc.code >= 500,
            retry_after=retry_after,
            reason_category=reason_category,
            request_id=body_req_id or header_req_id,
            service_code=service_code(body),
        ) from exc
    # A connection dropped before or inside the reply arrives raw, not as a URLError.
    except (TimeoutError, error.URLError, ConnectionError, HTTPException) as exc:
        raise AdapterError("service_unreachable", uncertain=mutating) from exc
