"""Cancel the accepted Shoal response before surrendering adapter custody."""

from __future__ import annotations

import json
from urllib import error, request

from .limits import LIMITS
from .provider_fault import Code, Fault, ProviderFault

__all__ = ["Requested", "cancel", "interrupt"]

CANCEL_RESPONSE_BYTES_MAX = LIMITS.shoal_cancel_response_bytes_max
CANCEL_TIMEOUT_SECONDS = LIMITS.shoal_cancel_timeout_seconds


class Requested(BaseException):
    """The runtime asked the adapter to cancel its in-flight response."""


def interrupt(_signum: int, _frame: object) -> None:
    raise Requested("operator requested Shoal cancellation")


def cancel(origin: str, token: str, response_id: str, transport: request.OpenerDirector) -> ProviderFault:
    """Use the same response identity and credential as the accepted stream."""
    command = request.Request(
        f"{origin.rstrip('/')}/v1/responses/{response_id}/cancel",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with transport.open(command, timeout=CANCEL_TIMEOUT_SECONDS) as response:
            raw = response.read(CANCEL_RESPONSE_BYTES_MAX + 1)
        if len(raw) > CANCEL_RESPONSE_BYTES_MAX:
            raise ValueError("Shoal cancellation response exceeded byte limit")
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("id") != response_id:
            raise ValueError("Shoal cancellation response identity does not match")
    except error.HTTPError as exc:
        with exc:
            outcome = "shoal_cancel_refused" if exc.code in {401, 403} else "shoal_cancel_unconfirmed"
        return ProviderFault(Fault(Code.CANCEL_REQUESTED, outcome, shoal_response_id=response_id))
    except (OSError, ValueError) as exc:
        raise ProviderFault(
            Fault(Code.CANCEL_REQUESTED, "shoal_cancel_unconfirmed", shoal_response_id=response_id)
        ) from exc
    status = result.get("status")
    if status == "cancelled":
        outcome = "shoal_cancel_confirmed"
    elif status in {"completed", "failed", "incomplete"}:
        outcome = "shoal_cancel_already_finished"
    else:
        metadata = result.get("shoal")
        outcome = (
            "shoal_cancel_pending"
            if isinstance(metadata, dict) and metadata.get("state") == "cancelling"
            else "shoal_cancel_unconfirmed"
        )
    return ProviderFault(Fault(Code.CANCEL_REQUESTED, outcome, shoal_response_id=response_id))
