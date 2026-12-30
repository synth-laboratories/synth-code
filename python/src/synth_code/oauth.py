"""Origin-bound OAuth PKCE and RFC 8628 device sign-in with Synth Code scopes."""

from __future__ import annotations

import base64
import hashlib
import math
import os
import secrets
import sys
import time
import webbrowser
from collections.abc import Callable, Mapping
from enum import StrEnum
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import MappingProxyType
from typing import TYPE_CHECKING, Final
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from .limits import LIMITS
from .sign_in_page import send_sign_in_page
from .synth_authority import credential_file_lock, new_sign_in

if TYPE_CHECKING:
    from synth_ai._auth_models import CredentialRecord

SYNTH_CODE_CLIENT_ID = "synth-code-cli"

# These scopes are declared by Core’s consent scope registry.
# - account:usage:read authorizes GET /v1/usage/summary in `synth-code account`
# - account:limits:read authorizes GET /v1/limits and checkout-key scope intersection
# - account:write authorizes DELETE /v1/api-keys/{key_id} so `synth-code logout`
#   revokes the Shoal parent checkout key server-side instead of waiting for TTL expiry
SYNTH_CODE_OAUTH_SCOPES = (
    "account:billing:read",
    "account:limits:read",
    "account:usage:read",
    "account:write",
    "offline_access",
    "synth:action",
    "synth:read",
    "user:org:read",
)
# Requested only by `synth-code login --with-index` in editions that ship Index.
INDEX_OAUTH_SCOPES = ("index:read", "index:search")


def _oauth_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"]
    return f"HTTP {response.status_code}"


class BrowserUnavailable(RuntimeError):
    """The browser did not open, so sign-in switches to a device code."""


class SignInTimedOut(RuntimeError):
    """Browser sign-in did not finish before the timeout."""

    def __init__(self, timeout: float) -> None:
        super().__init__(f"Sign-in did not finish within {_minutes(timeout)}.")
        self.timeout = timeout


class SignInStop(StrEnum):
    """Why a sign-in that was shown to a person ended without a credential. ``SynthError.code`` holds it."""

    DENIED = "login_denied"
    CODE_EXPIRED = "login_code_expired"


_STOP_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    SignInStop.DENIED: "The sign-in was denied.",
    SignInStop.CODE_EXPIRED: "The sign-in code expired before it was used.",
})


def stop_words(code: str) -> str | None:
    """What a person reads for CODE, or None when the sign-in failed for another reason."""
    return _STOP_WORDS.get(code)


def _stopped(kind: type[Exception], code: SignInStop, message: str) -> Exception:
    error = kind(message)
    error.code = code.value
    return error


def _minutes(seconds: float) -> str:
    whole = max(1, math.ceil(seconds / 60))
    return f"{whole} minute" + ("" if whole == 1 else "s")


def show_authorization_url(url: str) -> None:
    """Tell the user where to sign in; stderr, because stdout carries command JSON."""
    print(
        "Opening your browser to sign in\u2026 If it didn't open: " + url,
        file=sys.stderr,
        flush=True,
    )


def show_waiting(timeout: float) -> None:
    """Say that sign-in is waiting for the browser, and for how long."""
    print(
        f"Waiting for you to finish signing in (up to {_minutes(timeout)})\u2026",
        file=sys.stderr,
        flush=True,
    )


def show_device_code(grant) -> None:
    """Tell the user where to enter the device code; stderr, like the PKCE URL."""
    print(
        "To sign in, open " + grant.verification_uri + " and enter code " + grant.user_code,
        file=sys.stderr,
        flush=True,
    )


def browser_available() -> bool:
    """Whether this machine has a browser ``login_pkce`` could open.

    A Linux without a display offers only text browsers (lynx, w3m). One would take over the
    terminal, and the sign-in page does not work in it. BROWSER is set by remote editors.
    """
    if sys.platform == "linux" and not any(os.environ.get(name) for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER")):
        return False
    try:
        webbrowser.get()
    except webbrowser.Error:
        return False
    return True


def _save_sign_in(sdk, base: str, record: CredentialRecord) -> None:
    """Save a new sign-in under the credential lock, so that no renewal of the old one writes over it."""
    with credential_file_lock(sdk.token_path()):
        records = sdk.read_tokens()
        records[base] = new_sign_in(record)
        sdk.save_tokens(records)


def login_pkce(
    sdk,
    base_url: str | None = None,
    *,
    scopes: tuple[str, ...] = SYNTH_CODE_OAUTH_SCOPES,
    timeout: float = 180,
    open_browser: Callable[[str], bool] | None = None,
    show_url: Callable[[str], None] = show_authorization_url,
) -> None:
    """Interactive browser PKCE S256 sign-in requesting Synth Code's full scope set.

    The authorization URL is always shown before the browser opens. When no browser
    opens, ``BrowserUnavailable`` is raised so the caller can switch to a device code;
    when no callback arrives in time, ``SignInTimedOut`` is raised.
    """
    from synth_ai._auth_models import CredentialRecord, OAuthToken
    from synth_ai.errors import SynthError

    base = sdk.status(base_url).base_url
    oauth = sdk.oauth_base(base)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    result: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received = sdk.callback_result(self.path, state=state, issuer=oauth)
            if received is None:
                self.send_response(400)
                self.end_headers()
                return
            result.update(received)
            send_sign_in_page(self, received)

        def log_message(self, format: str, *args: object) -> None:
            return

    with (
        HTTPServer(("127.0.0.1", 0), Callback) as server,
        httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False, trust_env=False) as client,
    ):
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        metadata = sdk.discover(client, oauth)
        client_id = SYNTH_CODE_CLIENT_ID
        authorization = (
            sdk.endpoint(metadata, "authorization_endpoint", oauth)
            + "?"
            + urlencode(
                {
                    "client_id": client_id,
                    "redirect_uri": redirect,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": state,
                    "resource": oauth + "/mcp",
                    "scope": " ".join(scopes),
                }
            )
        )
        show_url(authorization)
        if not (open_browser or webbrowser.open)(authorization):
            raise BrowserUnavailable("The browser did not open.")
        show_waiting(timeout)
        deadline = time.monotonic() + timeout
        server.timeout = 1
        while not result and time.monotonic() < deadline:
            server.handle_request()
        if "error" in result:
            raise SynthError("OAuth authorization refused: " + result["error"])
        if "code" not in result:
            raise SignInTimedOut(timeout)
        try:
            tok_resp = client.post(
                sdk.endpoint(metadata, "token_endpoint", oauth),
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": result["code"],
                    "code_verifier": verifier,
                    "redirect_uri": redirect,
                    "resource": oauth + "/mcp",
                },
            )
        except httpx.TransportError as error:
            raise SynthError("OAuth token exchange failed") from error
        if not tok_resp.is_success:
            raise SynthError("OAuth token exchange refused: " + _oauth_error(tok_resp))
        try:
            parsed = OAuthToken.model_validate_json(tok_resp.content)
        except ValidationError as error:
            raise SynthError("OAuth token response invalid") from error
        _save_sign_in(sdk, base, CredentialRecord(
            access_token=parsed.access_token,
            refresh_token=parsed.refresh_token,
            client_id=client_id,
            expires_at=time.time() + parsed.expires_in,
        ))


def login_device(
    sdk,
    base_url: str | None = None,
    *,
    show,
    scopes: tuple[str, ...] = SYNTH_CODE_OAUTH_SCOPES,
    sleep=time.sleep,
    clock=time.monotonic,
) -> None:
    """RFC 8628 device authorization sign-in requesting Synth Code's full scope set."""
    from synth_ai._auth_models import CredentialRecord, DeviceAuthorization, OAuthToken
    from synth_ai.errors import SynthError

    base = sdk.status(base_url).base_url
    oauth = sdk.oauth_base(base)
    with httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False, trust_env=False) as client:
        metadata = sdk.discover(client, oauth)
        if metadata.device_authorization_endpoint is None:
            raise SynthError("This server does not offer device sign-in; use synth-code login")
        try:
            response = client.post(
                sdk.endpoint(metadata, "device_authorization_endpoint", oauth),
                data={
                    "client_id": SYNTH_CODE_CLIENT_ID,
                    "scope": " ".join(scopes),
                    "resource": oauth + "/mcp",
                },
            )
        except httpx.TransportError as error:
            raise SynthError("Device sign-in request failed") from error
        if not response.is_success:
            raise SynthError("Device sign-in refused: " + _oauth_error(response))
        try:
            device = DeviceAuthorization.model_validate_json(response.content)
        except ValidationError as error:
            raise SynthError("Device sign-in response invalid") from error
        show(device)
        show_waiting(float(device.expires_in))
        token_url = sdk.endpoint(metadata, "token_endpoint", oauth)
        interval = float(device.interval)
        deadline = clock() + device.expires_in
        max_polls = max(LIMITS.oauth_device_polls_min, math.ceil(device.expires_in / max(interval, 0.001)) + 16)
        for _ in range(max_polls):
            sleep(interval)
            if clock() >= deadline:
                raise _stopped(SynthError, SignInStop.CODE_EXPIRED, "Device sign-in code expired; run synth-code login --device again")
            try:
                response = client.post(
                    token_url,
                    data={
                        "grant_type": sdk.DEVICE_GRANT_TYPE,
                        "client_id": SYNTH_CODE_CLIENT_ID,
                        "device_code": device.device_code,
                        "resource": oauth + "/mcp",
                    },
                )
            except httpx.TransportError as error:
                raise SynthError("Device sign-in poll failed") from error
            if response.is_success:
                break
            err_code = _oauth_error(response)
            if err_code == "authorization_pending":
                continue
            if err_code == "slow_down":
                interval += 5
                continue
            if err_code == "access_denied":
                raise _stopped(SynthError, SignInStop.DENIED, "Device sign-in denied")
            if err_code == "expired_token":
                raise _stopped(SynthError, SignInStop.CODE_EXPIRED, "Device sign-in code expired; run synth-code login --device again")
            raise SynthError("Device sign-in failed: " + err_code)
        else:
            raise SynthError("Device sign-in exceeded maximum poll attempts")
        try:
            parsed = OAuthToken.model_validate_json(response.content)
        except ValidationError as error:
            raise SynthError("Device token response invalid") from error
        _save_sign_in(sdk, base, CredentialRecord(
            access_token=parsed.access_token,
            refresh_token=parsed.refresh_token,
            client_id=SYNTH_CODE_CLIENT_ID,
            expires_at=time.time() + parsed.expires_in,
        ))
