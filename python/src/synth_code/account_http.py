"""Bounded JSON calls to the account and inference authorities."""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib import error, request

from .limits import LIMITS
from .shoal import opener

INKLING = "inkling-2-mini"


SERVICE_HTTP = "service_http"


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

    def __init__(self, code: str | AdapterCode, *, uncertain):
        self.kind = code if isinstance(code, AdapterCode) else AdapterCode.parse(code)
        self.code = str(self.kind)
        self.uncertain = uncertain
        super().__init__(self.code)


def api(url, token, *, payload=None, key=None, method=None):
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
        raise AdapterError(
            AdapterCode(SERVICE_HTTP, status=exc.code),
            uncertain=mutating and exc.code >= 500,
        ) from exc
    except (TimeoutError, error.URLError) as exc:
        raise AdapterError("service_unreachable", uncertain=mutating) from exc
