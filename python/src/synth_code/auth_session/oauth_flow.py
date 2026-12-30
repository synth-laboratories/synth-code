"""Cancelable, secret-safe PKCE and RFC 8628 device OAuth flows outside credential locks."""

from __future__ import annotations

import base64
import hashlib
import math
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from .. import oauth
from ..limits import LIMITS
from ..sign_in_page import send_sign_in_page
from .schema import AuthProvider, AuthSurface, DeviceChallengeEvent, InteractionMode

__all__ = [
    "OAuthCancelled",
    "OAuthResult",
    "commit_oauth_token",
    "decide_interaction_mode",
    "run_device_flow",
    "run_pkce_flow",
]


class OAuthCancelled(RuntimeError):
    """Raised when an in-flight OAuth attempt is cancelled before completion."""


@dataclass(frozen=True, slots=True)
class OAuthResult:
    """In-memory OAuth token exchange result, committed under lock only after generation checks."""

    base_url: str
    issuer: str
    client_id: str
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    expires_at: float


def decide_interaction_mode(
    surface: AuthSurface,
    requested: InteractionMode,
    *,
    browser_available: bool,
    stdin_isatty: bool,
    stderr_isatty: bool,
) -> InteractionMode:
    """Resolve effective interaction mode.

    Desktop opens browser PKCE even when parent stdin/stderr are null, falling back to
    structured device challenge only when no browser is available or launch fails.
    """
    if requested is InteractionMode.BROWSER_PKCE:
        return InteractionMode.BROWSER_PKCE
    if requested is InteractionMode.DEVICE_CODE:
        return InteractionMode.DEVICE_CODE
    if surface is AuthSurface.DESKTOP:
        return InteractionMode.BROWSER_PKCE if browser_available else InteractionMode.DEVICE_CODE
    if surface is AuthSurface.ISOLATED:
        return InteractionMode.BROWSER_PKCE if browser_available else InteractionMode.DEVICE_CODE
    if browser_available and stdin_isatty and stderr_isatty:
        return InteractionMode.BROWSER_PKCE
    return InteractionMode.DEVICE_CODE


def _oauth_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"]
    return f"HTTP {response.status_code}"


def run_pkce_flow(
    sdk: Any,
    base_url: str | None = None,
    *,
    scopes: tuple[str, ...] = oauth.SYNTH_CODE_OAUTH_SCOPES,
    timeout: float | None = None,
    open_browser: Callable[[str], bool] | None = None,
    cancel_event: threading.Event | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> OAuthResult:
    """Run browser PKCE S256 strictly outside the credential lock and without stderr output."""
    from synth_ai._auth_models import OAuthToken
    from synth_ai.errors import SynthError

    if cancel_event is not None and cancel_event.is_set():
        raise OAuthCancelled("attempt_cancelled")

    effective_timeout = float(LIMITS.mcp_auth_timeout_seconds if timeout is None else timeout)
    base = sdk.status(base_url).base_url
    issuer = sdk.oauth_base(base)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    result: dict[str, str] = {}

    class _Callback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if cancel_event is not None and cancel_event.is_set():
                self.send_response(410)
                self.end_headers()
                return
            received = sdk.callback_result(self.path, state=state, issuer=issuer)
            if received is None:
                self.send_response(400)
                self.end_headers()
                return
            result.update(received)
            send_sign_in_page(self, received)

        def log_message(self, format: str, *args: object) -> None:
            return

    with (
        HTTPServer(("127.0.0.1", 0), _Callback) as server,
        httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False, trust_env=False) as client,
    ):
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        metadata = sdk.discover(client, issuer)
        client_id = oauth.SYNTH_CODE_CLIENT_ID
        authorization = (
            sdk.endpoint(metadata, "authorization_endpoint", issuer)
            + "?"
            + urlencode(
                {
                    "client_id": client_id,
                    "redirect_uri": redirect,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": state,
                    "resource": issuer + "/mcp",
                    "scope": " ".join(scopes),
                }
            )
        )
        opener = open_browser or webbrowser.open
        if not opener(authorization):
            raise oauth.BrowserUnavailable("The browser did not open.")

        deadline = clock() + effective_timeout
        server.timeout = LIMITS.credential_lock_poll_seconds
        while not result and clock() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise OAuthCancelled("attempt_cancelled")
            server.handle_request()
        if cancel_event is not None and cancel_event.is_set():
            raise OAuthCancelled("attempt_cancelled")
        if "error" in result:
            raise SynthError("OAuth authorization refused: " + result["error"])
        if "code" not in result:
            raise oauth.SignInTimedOut(effective_timeout)
        try:
            tok_resp = client.post(
                sdk.endpoint(metadata, "token_endpoint", issuer),
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": result["code"],
                    "code_verifier": verifier,
                    "redirect_uri": redirect,
                    "resource": issuer + "/mcp",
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
        if cancel_event is not None and cancel_event.is_set():
            raise OAuthCancelled("attempt_cancelled")
        return OAuthResult(
            base_url=base,
            issuer=issuer,
            client_id=client_id,
            access_token=parsed.access_token,
            refresh_token=parsed.refresh_token,
            expires_at=time.time() + parsed.expires_in,
        )


def run_device_flow(
    sdk: Any,
    base_url: str | None = None,
    *,
    attempt_id: str,
    emit_challenge: Callable[[DeviceChallengeEvent], None],
    scopes: tuple[str, ...] = oauth.SYNTH_CODE_OAUTH_SCOPES,
    cancel_event: threading.Event | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> OAuthResult:
    """Run RFC 8628 device authorization strictly outside credential locks, emitting structured events."""
    from synth_ai._auth_models import DeviceAuthorization, OAuthToken
    from synth_ai.errors import SynthError

    if cancel_event is not None and cancel_event.is_set():
        raise OAuthCancelled("attempt_cancelled")

    base = sdk.status(base_url).base_url
    issuer = sdk.oauth_base(base)
    with httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False, trust_env=False) as client:
        metadata = sdk.discover(client, issuer)
        if metadata.device_authorization_endpoint is None:
            raise SynthError("Device sign-in is not offered by this server")
        try:
            response = client.post(
                sdk.endpoint(metadata, "device_authorization_endpoint", issuer),
                data={
                    "client_id": oauth.SYNTH_CODE_CLIENT_ID,
                    "scope": " ".join(scopes),
                    "resource": issuer + "/mcp",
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

        expires_at_iso = (
            datetime.fromtimestamp(time.time() + float(device.expires_in), tz=UTC)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        challenge = DeviceChallengeEvent(
            attempt_id=attempt_id,
            provider=AuthProvider.SYNTH,
            verification_uri=device.verification_uri,
            user_code=device.user_code,
            expires_at=expires_at_iso,
        )
        emit_challenge(challenge)

        token_url = sdk.endpoint(metadata, "token_endpoint", issuer)
        interval = float(device.interval)
        deadline = clock() + float(device.expires_in)
        max_polls = max(
            LIMITS.oauth_device_polls_min,
            math.ceil(float(device.expires_in) / max(interval, LIMITS.credential_lock_poll_seconds)) + 16,
        )
        for _ in range(max_polls):
            if cancel_event is not None:
                if cancel_event.wait(interval):
                    raise OAuthCancelled("attempt_cancelled")
            else:
                sleep(interval)
            if clock() >= deadline:
                raise SynthError("Device sign-in code expired")
            try:
                response = client.post(
                    token_url,
                    data={
                        "grant_type": sdk.DEVICE_GRANT_TYPE,
                        "client_id": oauth.SYNTH_CODE_CLIENT_ID,
                        "device_code": device.device_code,
                        "resource": issuer + "/mcp",
                    },
                )
            except httpx.TransportError as error:
                raise SynthError("Device sign-in poll failed") from error
            if cancel_event is not None and cancel_event.is_set():
                raise OAuthCancelled("attempt_cancelled")
            if response.is_success:
                break
            err_code = _oauth_error(response)
            if err_code == "authorization_pending":
                continue
            if err_code == "slow_down":
                interval += 5
                continue
            if err_code == "access_denied":
                raise SynthError("Device sign-in denied")
            if err_code == "expired_token":
                raise SynthError("Device sign-in code expired")
            raise SynthError("Device sign-in failed: " + err_code)
        else:
            raise SynthError("Device sign-in exceeded maximum poll attempts")
        try:
            parsed = OAuthToken.model_validate_json(response.content)
        except ValidationError as error:
            raise SynthError("Device token response invalid") from error
        if cancel_event is not None and cancel_event.is_set():
            raise OAuthCancelled("attempt_cancelled")
        return OAuthResult(
            base_url=base,
            issuer=issuer,
            client_id=oauth.SYNTH_CODE_CLIENT_ID,
            access_token=parsed.access_token,
            refresh_token=parsed.refresh_token,
            expires_at=time.time() + parsed.expires_in,
        )


def commit_oauth_token(sdk: Any, result: OAuthResult) -> None:
    """Persist an `OAuthResult` into the SDK token store (caller holds the short write lock)."""
    from synth_ai._auth_models import CredentialRecord

    from ..synth_authority import new_sign_in

    records = sdk.read_tokens()
    records[result.base_url] = new_sign_in(CredentialRecord(
        access_token=result.access_token,
        refresh_token=result.refresh_token,
        client_id=result.client_id,
        expires_at=result.expires_at,
    ))
    sdk.save_tokens(records)
