"""Why the broker did not use a key. No refusal holds a value, a request's path or its body (SUB-1526)."""

from __future__ import annotations

from enum import StrEnum
from http import HTTPStatus
from typing import Final

__all__ = ("KeyFault", "KeyRefused")


class KeyFault(StrEnum):
    STAND_IN_WRONG = "stand_in_wrong"
    REQUEST_INVALID = "request_invalid"
    PATH_AMBIGUOUS = "path_ambiguous"
    ACTION_NOT_ALLOWED = "action_not_allowed"
    RULE_CLOSED = "project_rule_closed"
    RULE_ASKS = "project_rule_asks"
    RULE_UNREADABLE = "project_rule_unreadable"
    KEY_MISSING = "key_missing"
    STORE_FAILED = "key_store_failed"
    LIMIT_REACHED = "request_limit_reached"
    BODY_TOO_LARGE = "body_too_large"
    BODY_TOO_COMPLEX = "body_too_complex"
    BODY_UNREADABLE = "body_unreadable"
    VENDOR_SEARCH = "vendor_side_reach"
    HOST_FAILED = "host_failed"
    REPLY_ENCODED = "reply_encoded"
    RECORD_FAILED = "record_failed"


_WORDS: Final = {
    KeyFault.STAND_IN_WRONG: (HTTPStatus.UNAUTHORIZED, "the request does not carry the stand-in key of this command"),
    KeyFault.REQUEST_INVALID: (HTTPStatus.BAD_REQUEST, "the request could not be read"),
    KeyFault.PATH_AMBIGUOUS: (HTTPStatus.BAD_REQUEST, "the path can be read in more than one way"),
    KeyFault.ACTION_NOT_ALLOWED: (HTTPStatus.FORBIDDEN, "the card does not allow this request"),
    KeyFault.RULE_CLOSED: (HTTPStatus.FORBIDDEN, "the person keeps this project's text from it"),
    KeyFault.RULE_ASKS: (HTTPStatus.FORBIDDEN, "the person has not let this model get the project's text"),
    KeyFault.RULE_UNREADABLE: (HTTPStatus.FORBIDDEN, "the project's rule could not be read"),
    KeyFault.KEY_MISSING: (HTTPStatus.FORBIDDEN, "no key is kept for it, or the person took it away"),
    KeyFault.STORE_FAILED: (HTTPStatus.FORBIDDEN, "the place where keys are kept did not answer"),
    KeyFault.LIMIT_REACHED: (HTTPStatus.TOO_MANY_REQUESTS, "this command made as many requests with keys as it may"),
    KeyFault.BODY_TOO_LARGE: (HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "the request is too large"),
    KeyFault.BODY_TOO_COMPLEX: (HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "the question has more parts than can be checked"),
    KeyFault.BODY_UNREADABLE: (HTTPStatus.BAD_REQUEST, "a question to a model has to be plain JSON"),
    KeyFault.VENDOR_SEARCH: (HTTPStatus.FORBIDDEN, "the request lets the company's own servers search or open addresses"),
    KeyFault.HOST_FAILED: (HTTPStatus.BAD_GATEWAY, "the service did not answer as expected"),
    KeyFault.REPLY_ENCODED: (HTTPStatus.BAD_GATEWAY, "the reply was compressed, so it could not be checked"),
    KeyFault.RECORD_FAILED: (HTTPStatus.INTERNAL_SERVER_ERROR, "the request could not be recorded, so it was not sent"),
}


class KeyRefused(Exception):
    """NAME is the service, when the request reached one. DETAIL says why in our words; of the
    request it holds at most the name of a model."""

    def __init__(self, fault: KeyFault, name: str = "", detail: str = "") -> None:
        self.fault, self.name, self.detail = fault, name, detail
        super().__init__(self.words)

    @property
    def status(self) -> HTTPStatus:
        return _WORDS[self.fault][0]

    @property
    def words(self) -> str:
        whose = f"your {self.name} key" if self.name else "a key"
        return f"Synth Code did not use {whose}: {_WORDS[self.fault][1]}{f' ({self.detail})' if self.detail else ''}"
