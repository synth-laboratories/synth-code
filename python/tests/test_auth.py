import io
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from synth_ai import auth as sdk_auth
from synth_ai._auth_models import AuthStatus, CredentialSource
from synth_ai._generated.models import LimitList, LimitRow
from synth_ai.errors import SynthError

from synth_code import oauth
from synth_code.auth import main

ROOT = Path(__file__).resolve().parents[2]
(ROOT / "artifacts").mkdir(exist_ok=True)

# The exact read-only grant Synth Code requests. Changing it is a product scope decision.
EXPECTED_SCOPES = ("offline_access", "user:org:read", "account:limits:read")
OAUTH = "https://mcp.usesynth.ai"
METADATA = {
    "issuer": OAUTH + "/",
    "authorization_endpoint": OAUTH + "/authorize",
    "token_endpoint": OAUTH + "/token",
    "registration_endpoint": OAUTH + "/register",
    "revocation_endpoint": OAUTH + "/revoke",
    "device_authorization_endpoint": OAUTH + "/device/code",
    "code_challenge_methods_supported": ["S256"],
}
_CLIENT = httpx.Client
TOKEN = {"access_token": "access", "refresh_token": "refresh", "expires_in": 3600}


def _sdk_login_forbidden(*args, **kwargs):
    raise AssertionError("SDK default-scope sign-in must not be used")


class _OAuthServer:
    """In-memory OAuth server recording every request Synth Code sends."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json=METADATA)
        if path == "/register":
            return httpx.Response(201, json={"client_id": "registered-client"})
        if path == "/device/code":
            return httpx.Response(
                200,
                json={
                    "device_code": "device",
                    "user_code": "USER-CODE",
                    "verification_uri": OAUTH + "/device",
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        if path == "/token":
            return httpx.Response(200, json=TOKEN)
        return httpx.Response(404)

    def client(self, **kwargs) -> httpx.Client:
        return _CLIENT(transport=httpx.MockTransport(self.handle), **kwargs)

    def form(self, path: str) -> dict[str, list[str]]:
        (request,) = [r for r in self.requests if r.url.path == path]
        return parse_qs(request.content.decode())


class AccountBoundaryTests(unittest.TestCase):
    def test_product_store_is_isolated_and_restored_after_sign_in_failure(self):
        seen_paths: list[Path] = []

        def fail_login(sdk, base_url=None, **kwargs):
            seen_paths.append(sdk.token_path())
            self.assertEqual(os.environ["SYNTH_AUTH_STORAGE"], "file")
            self.assertTrue(
                os.environ["SYNTH_AUTH_FILE"].endswith("synth-code/account/credentials.json")
            )
            raise RuntimeError("test refusal")

        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(oauth, "login_pkce", side_effect=fail_login),
            patch.object(sdk_auth, "login", side_effect=_sdk_login_forbidden),
        ):
            with self.assertRaisesRegex(RuntimeError, "test refusal"):
                main(["login"])
            self.assertEqual(len(seen_paths), 1)
            self.assertTrue(str(seen_paths[0]).endswith("synth-code/account/credentials.json"))
            self.assertNotIn("SYNTH_AUTH_FILE", os.environ)
            self.assertNotIn("SYNTH_AUTH_STORAGE", os.environ)

    def test_scope_list_is_exactly_the_product_list(self):
        self.assertEqual(oauth.SYNTH_CODE_OAUTH_SCOPES, EXPECTED_SCOPES)

    def _sign_in(self, arguments: list[str], open_browser=None) -> _OAuthServer:
        server = _OAuthServer()
        with tempfile.TemporaryDirectory(dir=ROOT / "artifacts") as temporary:
            credentials = Path(temporary) / "credentials.json"
            patches = [
                patch.dict(os.environ, {"SYNTH_AUTH_FILE": str(credentials)}, clear=True),
                patch.object(oauth.httpx, "Client", side_effect=server.client),
                patch.object(sdk_auth, "login", side_effect=_sdk_login_forbidden),
                patch.object(sdk_auth, "login_device", side_effect=_sdk_login_forbidden),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", io.StringIO()),
            ]
            if open_browser is not None:
                patches.append(patch.object(oauth.webbrowser, "open", side_effect=open_browser))
            for active in patches:
                active.start()
            try:
                self.assertEqual(main(arguments), 0)
                stored = json.loads(credentials.read_text())
            finally:
                for active in reversed(patches):
                    active.stop()
        self.assertEqual(stored["https://api.usesynth.ai"]["access_token"], "access")
        return server

    def test_browser_sign_in_requests_exactly_the_product_scopes(self):
        def approve(authorization: str) -> bool:
            query = parse_qs(urlparse(authorization).query)
            self.assertEqual(query["scope"], [" ".join(EXPECTED_SCOPES)])
            callback = query["redirect_uri"][0] + "?" + urlencode(
                {"code": "granted", "state": query["state"][0], "iss": OAUTH + "/"}
            )
            threading.Thread(
                target=lambda: urllib.request.urlopen(callback, timeout=10).read(),
                daemon=True,
            ).start()
            return True

        server = self._sign_in(["login"], open_browser=approve)
        token = server.form("/token")
        self.assertEqual(token["grant_type"], ["authorization_code"])
        self.assertEqual(token["code"], ["granted"])

    def test_device_sign_in_requests_exactly_the_product_scopes(self):
        server = self._sign_in(["login", "--device"])
        self.assertEqual(server.form("/device/code")["scope"], [" ".join(EXPECTED_SCOPES)])
        self.assertEqual(server.form("/token")["device_code"], ["device"])

    def test_existing_sdk_store_is_not_selected_by_default(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "artifacts") as temporary:
            expected_path = Path(temporary) / "synth-code" / "account" / "credentials.json"
            observed_path: list[Path] = []

            def fake_status(base_url=None):
                observed_path.append(sdk_auth.token_path())
                return AuthStatus(
                    base_url=base_url or sdk_auth.DEFAULT_BASE_URL,
                    authenticated=False,
                    source=CredentialSource.NONE,
                    expires_at=None,
                )

            stdout = io.StringIO()
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": temporary}, clear=True),
                patch.object(sdk_auth, "status", side_effect=fake_status),
                patch("sys.stdout", stdout),
            ):
                rc = main(["auth", "status", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(observed_path, [expected_path])
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["authenticated"])
            self.assertEqual(payload["source"], "none")

    def test_keychain_is_not_opened_by_account_commands(self):
        with (
            patch.dict(os.environ, {"SYNTH_AUTH_STORAGE": "keychain"}),
            self.assertRaisesRegex(ValueError, "file account storage"),
        ):
            main(["auth", "status"])

    def test_account_limits_uses_synth_client_account_limits(self):
        sample = LimitList(
            plan="pro",
            payg_credits_active=True,
            observed_at="2026-12-04T00:00:00Z",
            items=[
                LimitRow(
                    resource="swarms",
                    metric="concurrent_runs",
                    window="instant",
                    unit="runs",
                    cap=10.0,
                    current=2.0,
                    reset_at=None,
                )
            ],
        )
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.account.limits.return_value = sample

        stdout_json = io.StringIO()
        with (
            patch("synth_ai.SynthClient", return_value=fake_client) as mock_ctor,
            patch("sys.stdout", stdout_json),
        ):
            rc = main(["account", "limits", "--json"])
        self.assertEqual(rc, 0)
        mock_ctor.assert_called_once_with(base_url=None, environment=None, retries=0)
        payload = json.loads(stdout_json.getvalue())
        self.assertEqual(payload["source"], "synth.account.limits")
        self.assertEqual(payload["limits"]["plan"], "pro")
        self.assertEqual(payload["limits"]["items"][0]["resource"], "swarms")

        stdout_tsv = io.StringIO()
        with (
            patch("synth_ai.SynthClient", return_value=fake_client),
            patch("sys.stdout", stdout_tsv),
        ):
            rc = main(["account", "limits"])
        self.assertEqual(rc, 0)
        lines = stdout_tsv.getvalue().splitlines()
        self.assertEqual(lines[0], "Resource\tMetric\tWindow\tCurrent\tCap\tUnit\tResetAt")
        self.assertEqual(lines[1], "swarms\tconcurrent_runs\tinstant\t2.0\t10.0\truns\tUnknown")

    def test_account_limits_reports_synth_error_as_json_to_stderr(self):
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.account.limits.side_effect = SynthError("unauthenticated")

        stderr = io.StringIO()
        with (
            patch("synth_ai.SynthClient", return_value=fake_client),
            patch("sys.stderr", stderr),
        ):
            rc = main(["account", "limits"])
        self.assertEqual(rc, 1)
        payload = json.loads(stderr.getvalue())
        self.assertEqual(payload["code"], "sdk_error")
        self.assertIsNone(payload["status"])
        self.assertIsNone(payload["request_id"])
