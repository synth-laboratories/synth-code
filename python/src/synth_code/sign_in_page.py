"""The page a browser shows after a sign-in, served by the loopback listeners.

The answer to a sign-in arrives in the address of the page, with a one-time code in it. The page
replaces that address with a clean one, so the code is neither on screen nor in the history. Its one
script is a constant that the Content-Security-Policy names by hash, and nothing of the request is
ever written into the page.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from enum import StrEnum
from http.server import BaseHTTPRequestHandler
from typing import Final

__all__ = ["SignInPage", "send_sign_in_page"]

_SCRIPT: Final = 'history.replaceState(null,"","/")'
_SCRIPT_HASH: Final = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
_HEADERS: Final[tuple[tuple[str, str], ...]] = (
    ("Content-Type", "text/html; charset=utf-8"),
    ("Content-Security-Policy",
     f"default-src 'none'; script-src 'sha256-{_SCRIPT_HASH}'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
)


class SignInPage(StrEnum):
    """What the page says, as its title and its one line."""

    RECEIVED = "Sign-in received"
    NOT_COMPLETED = "Sign-in not completed"

    @classmethod
    def of(cls, answer: Mapping[str, str]) -> SignInPage:
        """The page for an ANSWER whose state was already checked. Only a code without an error can sign in."""
        return cls.RECEIVED if answer.get("code") and "error" not in answer else cls.NOT_COMPLETED

    @property
    def html(self) -> bytes:
        return (
            f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{self.value} · Synth Code</title>'
            f"<script>{_SCRIPT}</script></head><body><h1>{self.value}</h1></body></html>"
        ).encode()


def send_sign_in_page(handler: BaseHTTPRequestHandler, answer: Mapping[str, str]) -> None:
    """Answer HANDLER's request, whose state was already checked, with the page for ANSWER."""
    body = SignInPage.of(answer).html
    handler.send_response(200)
    for name, value in _HEADERS:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
