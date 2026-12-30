"""Send an explicit, account-authenticated Synth Code report."""

from __future__ import annotations

import sys
from importlib.metadata import PackageNotFoundError, version
from uuid import UUID

from .account import authority
from .account_http import AdapterError, api
from .fault_words import notice
from .limits import LIMITS
from .share_check import Audience, Consent, Piece, ShareKind, ShareRefused, Sharing, require
from .synth_authority import AuthorityRefused, sdk_error

PATH = "/v1/synth-code/feedback"


class FeedbackError(ValueError):
    """A validation or delivery error safe to display without report text."""

    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


def validate_message(message: str) -> str:
    message = message.strip()
    if not message:
        raise FeedbackError("Feedback message required.")
    if "\0" in message or len(message.encode()) > LIMITS.feedback_message_bytes_max:
        raise FeedbackError(f"Feedback must be valid text up to {LIMITS.feedback_message_bytes_max} bytes.")
    return message


def _agree(consent: Consent, message: str, release: str, platform: str) -> None:
    """Return when the person agreed to send exactly this."""
    pieces = (Piece("message", message.encode()), Piece("details", f"Version {release}, {platform}".encode()))
    try:
        require(Sharing(ShareKind.FEEDBACK, consent.project, Audience.SYNTH, "feedback", pieces), consent.answer)
    except ShareRefused as refused:
        raise FeedbackError(f"{refused}.") from refused


def submit(message: str, report_id: UUID, consent: Consent) -> dict[str, str]:
    message = validate_message(message)
    if report_id.version != 4:
        raise FeedbackError("Feedback report ID must be a version 4 UUID.")
    sign_in = "Sign in with your Synth account to send feedback."
    synth_error = sdk_error("feedback")
    try:
        base, token = authority().credentials(oauth_only=True)
    except (AuthorityRefused, synth_error) as error:
        raise FeedbackError(sign_in) from error
    if token is None:
        raise FeedbackError(sign_in)
    try:
        release = version("synth-code")
    except PackageNotFoundError:
        release = "unknown"
    platform = {"darwin": "macos", "linux": "linux"}.get(sys.platform, "other")
    identity = str(report_id)
    _agree(consent, message, release, platform)
    try:
        receipt, _ = api(
            base + PATH,
            token,
            payload={
                "report_id": identity,
                "message": message,
                "version": release,
                "platform": platform,
            },
            typed_core_errors=True,
        )
    except AdapterError as error:
        if error.kind.status in (401, 403):
            raise FeedbackError(sign_in) from error
        if error.kind.status == 429:
            raise FeedbackError("Feedback rate limit reached. Try again shortly.") from error
        if not error.uncertain:
            raise FeedbackError(f"Feedback refused. {notice(error)}.") from error
        raise FeedbackError(
            f"Feedback delivery unconfirmed. Report ID {identity}.", uncertain=True
        ) from error
    except ValueError as error:
        raise FeedbackError(
            f"Feedback delivery unconfirmed. Report ID {identity}.", uncertain=True
        ) from error
    if (
        not isinstance(receipt, dict)
        or receipt.get("report_id") != identity
        or not isinstance(receipt.get("received_at"), str)
        or not receipt["received_at"]
    ):
        raise FeedbackError(
            f"Feedback delivery unconfirmed. Report ID {identity}.", uncertain=True
        )
    return {"report_id": identity, "received_at": receipt["received_at"]}
