"""Spend the refresh token of the saved sign-in in a process of its own.

Synth takes a refresh token once, and has used it up even when nobody hears the answer. A
program can end at any moment: a stopped step, Ctrl-C, SIGTERM, a closed window. So the request
runs in a session of its own that none of them reaches. It holds the caller's credential lock
until the answer is saved, and only the caller stops waiting.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, TypeVar

import httpx
from pydantic import ValidationError

from .limits import LIMITS
from .sign_in_token import AuthorityRefusal, AuthorityRefused

if TYPE_CHECKING:
    from synth_ai._auth_models import CredentialRecord, OAuthToken

    from .synth_authority import SynthAuthority

T = TypeVar("T")

__all__ = ["Unanswered", "exchange", "no_answer", "rejected", "spend", "within"]

_START: Final = (
    "import json, sys; sys.path[:] = json.loads(sys.argv.pop(1)); "
    "from synth_code.sign_in_exchange import main; main()"
)
# What a token endpoint answers when the sign-in itself is gone. Any other failure may pass.
_SIGN_IN_GONE: Final = frozenset({HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED})


def spend(authority: SynthAuthority, base: str, endpoint: str, lock: int) -> None:
    """Renew the sign-in for BASE that is in the file, under the locked descriptor LOCK, and wait for it.

    The file has the outcome. Raises what became of the renewal when there is no new token.
    """
    order = {
        "api_base": authority.api_base, "credential_file": str(authority.credential_file),
        "oauth_override": authority.oauth_override, "base": base, "endpoint": endpoint,
    }
    try:
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", _START, json.dumps(sys.path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True, pass_fds=(lock,), text=True,
        )
    except OSError as error:
        raise no_answer(f"the renewal could not start: {type(error).__name__}") from error
    try:
        said, _ = child.communicate(json.dumps(order), timeout=LIMITS.oauth_renewal_wait_seconds)
    except subprocess.TimeoutExpired as error:
        raise no_answer("Synth has not answered yet") from error
    try:
        outcome = json.loads(said)
    except ValueError:
        raise no_answer("the renewal ended early") from None
    if outcome["code"] is not None:
        raise AuthorityRefused(
            AuthorityRefusal(outcome["code"]), stage="token_refresh", status=outcome["status"], cause=outcome["cause"]
        )


def main() -> None:
    from .synth_authority import SynthAuthority

    order = json.loads(sys.stdin.read())
    base, endpoint = order.pop("base"), order.pop("endpoint")
    authority = SynthAuthority(**order | {"credential_file": Path(order["credential_file"])})
    said: dict[str, object] = {"code": None}
    try:
        authority.renew_here(base, endpoint)
    except AuthorityRefused as refusal:
        said = {"code": refusal.code.value, "status": refusal.status, "cause": refusal.cause}
    with contextlib.suppress(BrokenPipeError):  # The caller may have ended. The file has the outcome.
        print(json.dumps(said), flush=True)


class Unanswered(AuthorityRefused):
    """The refresh token was sent, and nothing says whether it is used up. The sign-in may still hold."""

    def __init__(self, cause: str, *, status: int | None = None) -> None:
        super().__init__(
            AuthorityRefusal.TOKEN_REFRESH_UNAVAILABLE, stage="token_refresh", status=status, cause=cause
        )


def within(seconds: float, call: Callable[[], T], *, late: Callable[[], AuthorityRefused]) -> T:
    """CALL's result, or LATE after SECONDS: httpx bounds each wait, not their sum."""
    answer: Future[T] = Future()

    def run() -> None:
        try:
            answer.set_result(call())
        except BaseException as error:  # noqa: BLE001 - result() raises it in the caller
            answer.set_exception(error)

    threading.Thread(target=run, name="synth-sign-in", daemon=True).start()
    try:
        return answer.result(timeout=seconds)
    except TimeoutError as error:
        raise late() from error


def exchange(endpoint: str, oauth: str, record: CredentialRecord) -> OAuthToken:
    """``_exchange`` with an end: an answer that comes in drops would hold the lock for as long as it comes."""
    return within(
        LIMITS.oauth_renewal_total_seconds, lambda: _exchange(endpoint, oauth, record),
        late=lambda: Unanswered("the answer took too long"),
    )


def _exchange(endpoint: str, oauth: str, record: CredentialRecord) -> OAuthToken:
    """Send the refresh token, once. ``Unanswered`` when it may have been used up."""
    from synth_ai._auth_models import OAuthToken

    limit = httpx.Timeout(LIMITS.oauth_renewal_seconds, connect=LIMITS.oauth_discovery_seconds)
    with httpx.Client(timeout=limit, follow_redirects=False, trust_env=False) as client:
        try:
            response = client.post(
                endpoint,
                data={
                    "grant_type": "refresh_token",
                    "client_id": record.client_id,
                    "refresh_token": record.refresh_token,
                    "resource": oauth + "/mcp",
                },
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
            raise no_answer(type(error).__name__) from error
        except httpx.TransportError as error:
            raise Unanswered(type(error).__name__) from error
    status = response.status_code
    if response.is_success:
        try:
            return OAuthToken.model_validate_json(response.content)
        except ValidationError:
            raise Unanswered("token response failed validation", status=status) from None
    # An OAuth error is the issuer's own answer. Anything else may come from a gateway in front of it.
    if status in _SIGN_IN_GONE and _oauth_error(response) is not None:
        raise rejected(status)
    raise Unanswered("token endpoint unavailable", status=status)


def _oauth_error(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) and code else None


def no_answer(cause: str = "no answer in time", *, status: int | None = None) -> AuthorityRefused:
    """The sign-in still holds, and its renewal can be tried again."""
    return AuthorityRefused(
        AuthorityRefusal.TOKEN_REFRESH_UNAVAILABLE, stage="token_refresh", status=status, cause=cause
    )


def rejected(status: int | None = None) -> AuthorityRefused:
    return AuthorityRefused(
        AuthorityRefusal.TOKEN_REFRESH_REJECTED,
        stage="token_refresh",
        status=status,
        cause="refresh token refused; sign in again",
    )
