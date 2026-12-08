"""Origin-bound OAuth PKCE and RFC 8628 device sign-in with Synth Code scopes."""

from __future__ import annotations

import base64
import hashlib
import math
import secrets
import sys
import time
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from .limits import LIMITS

# All 9 scopes are declared in production ConsentScopes() on https://mcp.usesynth.ai:
# - account:usage:read authorizes GET /v1/usage/summary in `synth-code account`
# - account:limits:read authorizes GET /v1/limits and checkout-key scope intersection
# - account:write authorizes DELETE /v1/api-keys/{key_id} so `synth-code logout`
#   revokes the Shoal parent checkout key server-side instead of waiting for TTL expiry
SYNTH_CODE_OAUTH_SCOPES = (
    "account:billing:read",
    "account:billing:write",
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


def show_authorization_url(url: str) -> None:
    """Tell the user where to sign in; stderr, because stdout carries command JSON."""
    print(
        "Could not open a browser. Open this URL on this machine to sign in:\n" + url,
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
    """Whether this machine has a browser ``login_pkce`` could open."""
    try:
        webbrowser.get()
    except webbrowser.Error:
        return False
    return True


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

    When no browser opens, the authorization URL is shown instead and the loopback
    callback keeps waiting until the timeout.
    """
    from synth_ai._auth_models import ClientRegistration, CredentialRecord, OAuthToken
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
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Sign-in complete. You can close this window.")

        def log_message(self, format: str, *args: object) -> None:
            return

    with (
        HTTPServer(("127.0.0.1", 0), Callback) as server,
        httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False) as client,
    ):
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        metadata = sdk.discover(client, oauth)
        try:
            reg = client.post(
                sdk.endpoint(metadata, "registration_endpoint", oauth),
                json={
                    "client_name": "Synth Code CLI",
                    "redirect_uris": [redirect],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                },
            )
        except httpx.TransportError as error:
            raise SynthError("OAuth client registration failed") from error
        if not reg.is_success:
            raise SynthError("OAuth client registration refused: " + _oauth_error(reg))
        try:
            client_id = ClientRegistration.model_validate_json(reg.content).client_id
        except ValidationError as error:
            raise SynthError("OAuth client registration response invalid") from error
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
        if not (open_browser or webbrowser.open)(authorization):
            show_url(authorization)
        deadline = time.monotonic() + timeout
        server.timeout = 1
        while not result and time.monotonic() < deadline:
            server.handle_request()
        if "error" in result:
            raise SynthError("OAuth authorization refused: " + result["error"])
        if "code" not in result:
            raise SynthError("OAuth authorization denied or timed out")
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
        records = sdk.read_tokens()
        records[base] = CredentialRecord(
            access_token=parsed.access_token,
            refresh_token=parsed.refresh_token,
            client_id=client_id,
            expires_at=time.time() + parsed.expires_in,
        )
        sdk.save_tokens(records)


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
    with httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False) as client:
        metadata = sdk.discover(client, oauth)
        if metadata.device_authorization_endpoint is None:
            raise SynthError("This server does not offer device sign-in; use synth-code login")
        try:
            response = client.post(
                sdk.endpoint(metadata, "device_authorization_endpoint", oauth),
                data={
                    "client_id": sdk.DEVICE_CLIENT_ID,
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
        token_url = sdk.endpoint(metadata, "token_endpoint", oauth)
        interval = float(device.interval)
        deadline = clock() + device.expires_in
        max_polls = max(LIMITS.oauth_device_polls_min, math.ceil(device.expires_in / max(interval, 0.001)) + 16)
        for _ in range(max_polls):
            sleep(interval)
            if clock() >= deadline:
                raise SynthError("Device sign-in code expired; run synth-code login --device again")
            try:
                response = client.post(
                    token_url,
                    data={
                        "grant_type": sdk.DEVICE_GRANT_TYPE,
                        "client_id": sdk.DEVICE_CLIENT_ID,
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
                raise SynthError("Device sign-in denied")
            if err_code == "expired_token":
                raise SynthError("Device sign-in code expired; run synth-code login --device again")
            raise SynthError("Device sign-in failed: " + err_code)
        else:
            raise SynthError("Device sign-in exceeded maximum poll attempts")
        try:
            parsed = OAuthToken.model_validate_json(response.content)
        except ValidationError as error:
            raise SynthError("Device token response invalid") from error
        records = sdk.read_tokens()
        records[base] = CredentialRecord(
            access_token=parsed.access_token,
            refresh_token=parsed.refresh_token,
            client_id=sdk.DEVICE_CLIENT_ID,
            expires_at=time.time() + parsed.expires_in,
        )
        sdk.save_tokens(records)
