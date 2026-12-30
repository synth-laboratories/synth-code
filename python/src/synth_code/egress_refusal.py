"""Why the proxy did not let a command through, in a code, an HTTP status and words for the person (SUB-1525)."""

from __future__ import annotations

from enum import StrEnum
from http import HTTPStatus
from typing import Final

__all__ = ("EgressFault", "EgressRefused")


class EgressFault(StrEnum):
    SITE_NOT_LISTED = "site_not_listed"
    SITES_UNREADABLE = "sites_unreadable"
    NAME_NOT_FOUND = "name_not_found"
    ADDRESS_NOT_PUBLIC = "address_not_public"
    CONNECT_FAILED = "connect_failed"
    TOKEN_WRONG = "token_wrong"
    REQUEST_INVALID = "request_invalid"
    LENGTH_MISSING = "length_missing"
    BUSY = "busy"
    RECORD_FAILED = "record_failed"


_WORDS: Final = {
    EgressFault.SITE_NOT_LISTED: (HTTPStatus.FORBIDDEN, "not on the list of sites. The person can add it with /sites add {site}"),
    EgressFault.SITES_UNREADABLE: (HTTPStatus.FORBIDDEN, "the list of sites cannot be read, so every site is closed"),
    EgressFault.NAME_NOT_FOUND: (HTTPStatus.BAD_GATEWAY, "no address was found for this name"),
    EgressFault.ADDRESS_NOT_PUBLIC: (HTTPStatus.FORBIDDEN, "the name leads to this computer or a private network"),
    EgressFault.CONNECT_FAILED: (HTTPStatus.BAD_GATEWAY, "the site did not answer"),
    EgressFault.TOKEN_WRONG: (HTTPStatus.PROXY_AUTHENTICATION_REQUIRED, "the request did not come from this command"),
    EgressFault.REQUEST_INVALID: (HTTPStatus.BAD_REQUEST, "the request could not be read"),
    EgressFault.LENGTH_MISSING: (HTTPStatus.LENGTH_REQUIRED, "send the length of the body in Content-Length"),
    EgressFault.BUSY: (HTTPStatus.SERVICE_UNAVAILABLE, "too many connections at once"),
    EgressFault.RECORD_FAILED: (HTTPStatus.INTERNAL_SERVER_ERROR, "the connection could not be recorded, so it was not made"),
}


class EgressRefused(Exception):
    """One connection that was not made. HOST and PORT are empty when the request named none."""

    def __init__(self, fault: EgressFault, host: str = "", port: int = 0) -> None:
        self.fault, self.host, self.port = fault, host, port
        super().__init__(self.words)

    @property
    def status(self) -> HTTPStatus:
        return _WORDS[self.fault][0]

    @property
    def words(self) -> str:
        """`Synth Code did not open example.com:443: …`."""
        site = self.host if self.port == 443 else f"{self.host}:{self.port}"
        place = f"open {self.host}:{self.port}" if self.host else "take this request"
        return f"Synth Code did not {place}: {_WORDS[self.fault][1].format(site=site)}"
