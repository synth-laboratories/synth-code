"""Renew the saved sign-in under a Synth SDK client.

The SDK gets our token as an ``api_key`` and keeps it for its whole life. This HTTP client puts the
current token on each request to its own origin, and answers one refusal of it with one renewal.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Mapping
from typing import Final

import httpx

from .account_http import service_code
from .sign_in_token import AuthorityRefused, StoredBearer, bearer_after_refusal

__all__ = ["WRITTEN_FOR", "sdk_http_client"]

# The Synth SDK that this is written for. A later one renews the sign-in itself, with an ``auth`` of its
# own on each request, which httpx uses instead of ``_SavedSignIn``. Two owners of one renewal must not
# both be there, so whoever moves the pin decides here which one stays.
WRITTEN_FOR: Final = "0.44.2"

# A kept connection would outlive the SDK client, which does not close an HTTP client it was given.
_NO_KEPT_CONNECTIONS: Final = httpx.Limits(max_keepalive_connections=0)


def sdk_http_client(token: str, *, timeout: float) -> httpx.AsyncClient | None:
    """The HTTP client for a ``SynthClient`` with TOKEN; None, the SDK's own, for an API key."""
    if not isinstance(token, StoredBearer):
        return None
    return httpx.AsyncClient(
        auth=_SavedSignIn(token), timeout=timeout, follow_redirects=False, limits=_NO_KEPT_CONNECTIONS, trust_env=False
    )


class _SavedSignIn(httpx.Auth):
    def __init__(self, token: StoredBearer) -> None:
        self._issued = f"Bearer {token}"
        self._current = token

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        url, sent = str(request.url), self._current
        ours = request.headers.get("Authorization") == self._issued and sent.belongs_to(url)
        if ours:
            request.headers["Authorization"] = f"Bearer {sent}"
        response = yield request
        # A body that was streamed is used up and cannot be sent again.
        if not ours or response.status_code != httpx.codes.UNAUTHORIZED or not isinstance(request.stream, httpx.ByteStream):
            return
        code, reads = _problem_code(await response.aread()), request.method in ("GET", "HEAD")
        try:
            renewed = await asyncio.to_thread(
                bearer_after_refusal, url, sent, response.status_code, code, reads=reads
            )
        except AuthorityRefused as failure:
            from synth_ai.errors import SynthError

            raise SynthError(f"Synth sign-in unavailable: {failure.code.value}") from failure
        if renewed is None:
            return
        self._current = renewed
        request.headers["Authorization"] = f"Bearer {renewed}"
        yield request


def _problem_code(raw: bytes) -> object:
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return service_code(body) if isinstance(body, Mapping) else None
