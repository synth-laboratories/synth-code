"""OAuth for MCP servers: the pinned SDK `OAuthClientProvider` plus our storage and guards.

- Registration order: a pre-registered `client_id` (server def), then CIMD (`CLIENT_ID_URL`, when the
  authorization server advertises `client_id_metadata_document_supported`), then DCR with
  `application_type: "native"`.
- PKCE S256 and `resource=` on authorize, token and refresh requests come from the SDK (it sends
  `resource` whenever protected-resource metadata was found). `iss` (RFC 9207) is checked here.
- Headless runs never prompt: any need for a browser refuses `mcp_auth_required`.
- Tokens live only in 0600 files under a 0700 directory and never leave the host process.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
import webbrowser
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.utils import extract_field_from_www_auth, issuers_match
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)

from ..limits import LIMITS
from ..sign_in_page import send_sign_in_page
from .refusal import Code, McpRefusal, Stage, register_secret
from .registry import Home, ServerDef, check_auth_binding

# Hosted with the release on the Synth Code public site; the source is docs/oauth/synth-code-client.json.
CLIENT_ID_URL: Final = "https://www.usesynth.ai/synth-code/oauth/synth-code-client.json"
CLIENT_NAME: Final = "Synth Code"
CALLBACK_PATH: Final = "/callback"
HEADLESS_REDIRECT: Final = "http://127.0.0.1/callback"
CREDENTIAL_FILE_MODE: Final = 0o600
UNKNOWN_SUBJECT: Final = ""


class Mode(StrEnum):
    HEADLESS = "headless"
    INTERACTIVE = "interactive"


class NativeClientMetadata(OAuthClientMetadata):
    """DCR metadata: the 2026-07-28 client-registration page requires `application_type: native`."""

    application_type: Literal["native"] = "native"


_TOKEN_STORAGE_LOCK: Final = threading.Lock()
_ACCOUNT_LABEL: Final = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def validate_account_label(label: str) -> str:
    """Validate an explicit multi-account label (`[a-z0-9][a-z0-9_.-]{0,63}`)."""
    if not isinstance(label, str) or not _ACCOUNT_LABEL.match(label):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"invalid MCP account label {label!r}")
    return label


def _account_key(issuer: str, subject: str) -> str:
    return f"{issuer}\n{subject}"


class FileTokenStorage:
    """SDK `TokenStorage`, keyed by (identity, issuer, subject) with optional named labels.

    One 0600 JSON file per identity (`sha256(identity).json`) holds `accounts`, keyed by issuer and
    subject, optional `labels` mapping user account names to keys (SYN-6598 multi-account), and
    the `active` account key. Backward compatible with v1 single-account credential files.
    """

    def __init__(self, home: Home, server: ServerDef, *, account_label: str | None = None) -> None:
        self.server = server
        self.account_label = None if account_label is None else validate_account_label(account_label)
        self.dir = home.credentials
        digest = hashlib.sha256(server.identity.encode()).hexdigest()
        self.path = self.dir / f"{digest}.json"

    @contextmanager
    def _locked(self, *, exclusive: bool = True) -> Iterator[Path]:
        directory = Home(self.dir.parent).private_dir(self.dir)
        lock_path = directory / f".{self.path.stem}.lock"
        if lock_path.is_symlink():
            raise McpRefusal(Code.AUTH_FAILED, Stage.AUTH, "refusing symlink credential lock")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with _TOKEN_STORAGE_LOCK:
            fd = os.open(lock_path, flags, CREDENTIAL_FILE_MODE)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                yield directory
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _read(self) -> dict[str, Any]:
        if not self.dir.is_dir():
            return self._read_unlocked(invalid_code=Code.AUTH_FAILED)
        with self._locked(exclusive=False):
            return self._read_unlocked(invalid_code=Code.AUTH_FAILED)

    def _read_unlocked(self, *, invalid_code: Code) -> dict[str, Any]:
        if self.path.is_symlink():
            raise McpRefusal(Code.AUTH_FAILED, Stage.AUTH, "refusing symlink credential file")
        if not self.path.exists():
            return {"identity": self.server.identity, "active": None, "accounts": {}, "labels": {}}
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError as exc:
            raise McpRefusal(Code.AUTH_FAILED, Stage.AUTH, f"cannot open credential file safely: {exc}") from None
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o077) != 0 or info.st_uid != os.getuid():
                raise McpRefusal(Code.AUTH_FAILED, Stage.AUTH, "credential file has unsafe mode or owner")
            try:
                data = json.load(handle)
            except (ValueError, RecursionError):
                raise McpRefusal(invalid_code, Stage.AUTH, "unreadable saved account data") from None
        invalid = McpRefusal(invalid_code, Stage.AUTH, "invalid saved account data")
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            raise invalid
        labels = data.setdefault("labels", {})
        if not isinstance(labels, dict) or not all(isinstance(key, str) for key in labels.values()):
            raise invalid
        if data.get("active") is not None and not isinstance(data["active"], str):
            raise invalid
        for account in data["accounts"].values():
            if not isinstance(account, dict):
                raise invalid
            for field, keys in (("tokens", ("access_token", "refresh_token", "id_token")), ("client", ("client_secret",))):
                values = account.get(field)
                if values is None:
                    continue
                if not isinstance(values, dict):
                    raise invalid
                for key in keys:
                    value = values.get(key)
                    if value is not None and not isinstance(value, str):
                        raise invalid
                    register_secret(value)
        return data

    def _write(self, data: dict[str, Any], *, directory: Path | None = None) -> None:
        target_dir = directory if directory is not None else Home(self.dir.parent).private_dir(self.dir)
        if self.path.is_symlink():
            raise McpRefusal(Code.AUTH_FAILED, Stage.AUTH, "refusing to overwrite symlink credential file")
        tmp = target_dir / f".{self.path.name}.{secrets.token_hex(4)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp, flags, CREDENTIAL_FILE_MODE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(data, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.path)
            self._fsync_dir(target_dir)
        finally:
            tmp.unlink(missing_ok=True)

    def _selected_key(self, data: dict[str, Any]) -> str | None:
        if self.account_label is not None:
            return data.get("labels", {}).get(self.account_label)
        return data.get("active")

    def _active(self, data: dict[str, Any]) -> dict[str, Any]:
        labels = data.setdefault("labels", {})
        if self.account_label is not None:
            key = labels.get(self.account_label)
            if key is None:
                if len(data["accounts"]) >= LIMITS.mcp_accounts_per_server_max:
                    raise McpRefusal(
                        Code.AUTH_FAILED,
                        Stage.AUTH,
                        f"server exceeds mcp_accounts_per_server_max ({LIMITS.mcp_accounts_per_server_max})",
                    )
                key = _account_key("", f"label:{self.account_label}")
                labels[self.account_label] = key
            data["active"] = key
            return data["accounts"].setdefault(
                key, {"issuer": "", "subject": f"label:{self.account_label}", "label": self.account_label}
            )
        key = data.get("active")
        if key is None:
            key = _account_key("", UNKNOWN_SUBJECT)
            data["active"] = key
        return data["accounts"].setdefault(key, {"issuer": "", "subject": UNKNOWN_SUBJECT})

    def account(self) -> dict[str, Any] | None:
        data = self._read()
        key = self._selected_key(data)
        return None if key is None else data["accounts"].get(key)

    def list_accounts(self) -> list[dict[str, Any]]:
        """Redacted metadata for every persisted account on this server identity."""
        data = self._read()
        active = data.get("active")
        labels_by_key = {k: name for name, k in data.get("labels", {}).items()}
        rows: list[dict[str, Any]] = []
        for key in sorted(data["accounts"]):
            entry = data["accounts"][key]
            rows.append({
                "label": entry.get("label") or labels_by_key.get(key),
                "issuer": entry.get("issuer", ""),
                "subject": entry.get("subject", UNKNOWN_SUBJECT),
                "signed_in": entry.get("tokens") is not None,
                "active": key == active,
            })
        return rows

    def select_account(self, label: str) -> dict[str, Any]:
        """Set the active account for this server identity to `label`."""
        wanted = validate_account_label(label)
        with self._locked() as directory:
            data = self._read_unlocked(invalid_code=Code.AUTH_REQUIRED)
            key = data.get("labels", {}).get(wanted)
            if key is None or key not in data["accounts"]:
                raise McpRefusal(
                    Code.AUTH_REQUIRED,
                    Stage.AUTH,
                    f"no account {wanted!r} saved for {self.server.id!r}; run `synth-code mcp login {self.server.id} --account {wanted}`",
                )
            data["active"] = key
            self._write(data, directory=directory)
            entry = data["accounts"][key]
            return {"label": wanted, "issuer": entry.get("issuer", ""), "signed_in": entry.get("tokens") is not None}

    async def get_tokens(self) -> OAuthToken | None:
        account = self.account()
        raw = None if account is None else account.get("tokens")
        return None if raw is None else OAuthToken.model_validate(raw)

    def _set_tokens_sync(self, tokens: OAuthToken) -> None:
        with self._locked() as directory:
            data = self._read_unlocked(invalid_code=Code.AUTH_REQUIRED)
            account = self._active(data)
            account["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
            account["expires_at"] = None if tokens.expires_in is None else time.time() + tokens.expires_in
            self._write(data, directory=directory)

    async def set_tokens(self, tokens: OAuthToken) -> None:
        register_secret(tokens.access_token)
        register_secret(tokens.refresh_token)
        await anyio.to_thread.run_sync(self._set_tokens_sync, tokens)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        account = self.account()
        raw = None if account is None else account.get("client")
        if raw is not None:
            return OAuthClientInformationFull.model_validate(raw)
        if self.server.client_id is not None:
            return OAuthClientInformationFull(
                client_id=self.server.client_id,
                redirect_uris=None,
                token_endpoint_auth_method="none",
            )
        return None

    def _set_client_info_sync(self, client_info: OAuthClientInformationFull) -> None:
        with self._locked() as directory:
            data = self._read_unlocked(invalid_code=Code.AUTH_REQUIRED)
            account = self._active(data)
            old_key = data["active"]
            issuer = client_info.issuer or account.get("issuer", "")
            subject = account.get("subject", UNKNOWN_SUBJECT)
            key = _account_key(issuer, subject)
            if key != old_key:
                data["accounts"][key] = data["accounts"].pop(old_key)
                data["active"] = key
                for name, mapped in list(data.get("labels", {}).items()):
                    if mapped == old_key:
                        data["labels"][name] = key
                account = data["accounts"][key]
            account["issuer"] = issuer
            account["client"] = client_info.model_dump(mode="json", exclude_none=True)
            self._write(data, directory=directory)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        register_secret(getattr(client_info, "client_secret", None))
        await anyio.to_thread.run_sync(self._set_client_info_sync, client_info)

    def save_metadata(
        self,
        metadata: OAuthMetadata | None,
        resource: ProtectedResourceMetadata | None,
        *,
        iss_supported: bool | None = None,
    ) -> None:
        """Keep discovery results so a later one-shot op refreshes against the right endpoint, with `resource=`."""
        with self._locked() as directory:
            data = self._read_unlocked(invalid_code=Code.AUTH_REQUIRED)
            account = self._active(data)
            if metadata is not None:
                account["as_metadata"] = metadata.model_dump(mode="json", exclude_none=True)
            if resource is not None:
                account["resource_metadata"] = resource.model_dump(mode="json", exclude_none=True)
            if iss_supported is not None:
                account["iss_supported"] = bool(iss_supported)
            self._write(data, directory=directory)

    def clear(self, account_label: str | None = None) -> bool:
        target = self.account_label if account_label is None else validate_account_label(account_label)
        if not self.path.exists():
            return False
        with self._locked() as directory:
            if not self.path.exists():
                return False
            if target is None:
                self.path.unlink()
                self._fsync_dir(directory)
                return True
            data = self._read_unlocked(invalid_code=Code.AUTH_REQUIRED)
            key = data.get("labels", {}).pop(target, None)
            if key is None:
                return False
            data["accounts"].pop(key, None)
            if not data["accounts"]:
                self.path.unlink()
                self._fsync_dir(directory)
                return True
            if data.get("active") == key:
                data["active"] = next(iter(sorted(data["accounts"])))
            self._write(data, directory=directory)
            return True


@dataclass(slots=True)
class Loopback:
    """The loopback redirect receiver. Only a request that carries this sign-in's `state` ends the wait."""

    server: HTTPServer
    result: dict[str, str]
    expected: dict[str, str]  # {"state": value} once the sign-in started

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{CALLBACK_PATH}"

    @classmethod
    def bind(cls, port: int | None) -> Loopback:
        result: dict[str, str] = {}
        expected: dict[str, str] = {}

        class Callback(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path != CALLBACK_PATH:
                    self.send_response(404)
                    self.end_headers()
                    return
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                state = expected.get("state")
                if state is None or not secrets.compare_digest(query.get("state", "").encode(), state.encode()):
                    self.send_error(400, "Not this sign-in")
                    return
                result.update(query)
                send_sign_in_page(self, query)

            def log_message(self, format: str, *args: object) -> None:
                return

        return cls(HTTPServer(("127.0.0.1", port or 0), Callback), result, expected)

    def begin(self, authorization_url: str) -> bool:
        """Expect the answer to AUTHORIZATION_URL. False when it names no state to recognise it by."""
        self.result.clear()
        self.expected.clear()
        states = parse_qs(urlparse(authorization_url).query).get("state", [])
        if len(states) != 1:
            return False
        self.expected["state"] = states[0]
        return True

    def wait(self, timeout: float) -> dict[str, str]:
        deadline = time.monotonic() + timeout
        self.server.timeout = LIMITS.mcp_auth_poll_seconds
        while not self.result and time.monotonic() < deadline:
            self.server.handle_request()
        return dict(self.result)

    def close(self) -> None:
        self.server.server_close()


class SynthOAuthProvider(OAuthClientProvider):
    """Adds: headless refusal, capped scope step-up, `iss` validation, persisted AS metadata/expiry."""

    def __init__(
        self,
        server: ServerDef,
        storage: FileTokenStorage,
        mode: Mode,
        *,
        open_browser: Callable[[str], bool] = webbrowser.open,
        loopback: Loopback | None = None,
        client_id_url: str | None = CLIENT_ID_URL,
    ) -> None:
        self.mode = mode
        self.server = server
        self.storage = storage
        self.loopback = loopback
        self.open_browser = open_browser
        self.authorizations = 0
        self.last_challenge: tuple[int, str | None] | None = None
        self.iss_supported = False
        self.failure: McpRefusal | None = None
        redirect = loopback.redirect_uri if loopback is not None else HEADLESS_REDIRECT
        metadata = NativeClientMetadata(
            client_name=CLIENT_NAME,
            redirect_uris=[redirect],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
            scope=server.scopes,
        )
        super().__init__(
            server_url=server.url,
            client_metadata=metadata,
            storage=storage,
            redirect_handler=self._redirect,
            callback_handler=self._callback,
            timeout=LIMITS.mcp_auth_timeout_seconds,
            client_metadata_url=client_id_url,
        )

    async def _initialize(self) -> None:
        await super()._initialize()
        account = self.storage.account() or {}
        if account.get("expires_at") is not None:
            self.context.token_expiry_time = account["expires_at"]
        metadata = account.get("as_metadata")
        if metadata is not None:
            self.context.oauth_metadata = OAuthMetadata.model_validate(metadata)
        # The SDK may omit this extension when serializing discovery metadata.
        self.iss_supported = account.get("iss_supported") is True or (
            isinstance(metadata, dict) and metadata.get("authorization_response_iss_parameter_supported") is True
        )
        if account.get("resource_metadata") is not None:
            prm = ProtectedResourceMetadata.model_validate(account["resource_metadata"])
            self.context.protected_resource_metadata = prm
            self.context.auth_server_url = str(prm.authorization_servers[0])
        info = self.context.client_info
        current = self.context.client_metadata.redirect_uris
        if info is None or self.loopback is None or (info.redirect_uris and current[0] in info.redirect_uris):
            return
        if info.redirect_uris is None or info.client_id in (self.context.client_metadata_url, self.server.client_id):
            # Pre-registered or CIMD: the client is ours to describe; use this run's redirect URI.
            self.context.client_info = info.model_copy(update={"redirect_uris": current})
        else:
            # A DCR client registered for another loopback port: register again rather than send
            # a redirect_uri the server never saw.
            self.context.client_info = None

    async def _auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        """Proxy the SDK flow to observe challenges and the raw AS metadata (`iss` support)."""
        flow = super()._auth_flow(request)
        try:
            outgoing = await flow.__anext__()
            while True:
                response = yield outgoing
                await self._observe(response)
                outgoing = await flow.asend(response)
        except StopAsyncIteration:
            return

    async def _observe(self, response: httpx.Response) -> None:
        if response.status_code in (401, 403) and "www-authenticate" in response.headers:
            self.last_challenge = (response.status_code, extract_field_from_www_auth(response, "error"))
        path = response.request.url.path
        if response.status_code == 200 and (
            "oauth-authorization-server" in path or "openid-configuration" in path
        ):
            try:
                body = json.loads(await response.aread())
            except ValueError:
                return
            self.iss_supported = body.get("authorization_response_iss_parameter_supported") is True

    async def _redirect(self, authorization_url: str) -> None:
        status, error = self.last_challenge or (401, None)
        step_up = status == 403 and error == "insufficient_scope"
        if step_up:
            self.authorizations += 1
            if self.authorizations > LIMITS.mcp_auth_scope_stepups_max:
                raise self._fail(Code.SCOPE_INSUFFICIENT, Stage.AUTH, "scope step-up retry cap reached")
        if self.mode is Mode.HEADLESS or self.loopback is None:
            code = Code.SCOPE_INSUFFICIENT if step_up else Code.AUTH_REQUIRED
            cause = "sign-in needed ({}); run `synth-code mcp login`".format(error or "no valid token")
            raise self._fail(code, Stage.AUTH, cause)
        parsed_auth = urlparse(authorization_url)
        auth_host = (parsed_auth.hostname or "").lower()
        if not (
            (parsed_auth.scheme == "https" and auth_host)
            or (parsed_auth.scheme == "http" and auth_host in ("127.0.0.1", "localhost", "::1"))
        ):
            raise self._fail(Code.AUTH_FAILED, Stage.AUTH, "authorization URL must use https (or loopback http)")
        if not self.loopback.begin(authorization_url):
            raise self._fail(Code.AUTH_FAILED, Stage.AUTH, "the sign-in URL names no state")
        # Always name the URL (stderr: stdout carries the JSON reply), so whoever drives the
        # browser can finish the sign-in when no browser opens here. No token is in it.
        print("Open this URL to sign in:", authorization_url, file=sys.stderr, flush=True)
        self.open_browser(authorization_url)

    async def _callback(self) -> tuple[str, str | None]:
        assert self.loopback is not None
        received = await anyio.to_thread.run_sync(self.loopback.wait, LIMITS.mcp_auth_timeout_seconds)
        if "error" in received:
            raise self._fail(Code.AUTH_FAILED, Stage.AUTH, f"authorization refused: {received['error']}")
        if "code" not in received:
            raise self._fail(Code.AUTH_FAILED, Stage.AUTH, "authorization timed out")
        self._check_iss(received.get("iss"))
        self.storage.save_metadata(
            self.context.oauth_metadata, self.context.protected_resource_metadata, iss_supported=self.iss_supported
        )
        return received["code"], received.get("state")

    def _fail(self, code: Code, stage: Stage, cause: str) -> McpRefusal:
        """Remember the refusal: the SDK transport may wrap or swallow what the auth flow raises."""
        self.failure = McpRefusal(code, stage, cause)
        return self.failure

    def _check_iss(self, iss: str | None) -> None:
        """RFC 9207: the response must name the issuer we discovered, before the code is redeemed."""
        metadata = self.context.oauth_metadata
        if iss is None:
            if self.iss_supported:
                raise self._fail(Code.AUTH_FAILED, Stage.AUTH, "authorization response is missing iss")
            return
        if metadata is None or not issuers_match(str(metadata.issuer), iss):
            raise self._fail(Code.AUTH_FAILED, Stage.AUTH, "authorization response iss does not match the issuer")


def provider(
    home: Home,
    server: ServerDef,
    mode: Mode,
    *,
    open_browser: Callable[[str], bool] = webbrowser.open,
    loopback: Loopback | None = None,
    client_id_url: str | None = CLIENT_ID_URL,
    account_label: str | None = None,
) -> SynthOAuthProvider:
    return SynthOAuthProvider(
        server, FileTokenStorage(home, server, account_label=account_label), mode,
        open_browser=open_browser, loopback=loopback, client_id_url=client_id_url,
    )


def cimd_document_published(url: str) -> bool:
    """True only when `url` serves our client-ID document itself: HTTP 200, no redirect, and a
    `client_id` equal to `url`. An authorization server rejects a CIMD client whose document is
    missing or moved, so sign-in must not offer one before the release hosts it."""
    try:
        response = httpx.get(url, trust_env=False, follow_redirects=False, timeout=LIMITS.mcp_cimd_probe_seconds)
        return response.status_code == 200 and response.json().get("client_id") == url
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def _environment_bearer(server: ServerDef, account_label: str | None) -> str:
    check_auth_binding(server)
    if server.auth != "bearer_env" or not server.auth_token_env or account_label is not None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.AUTH, "invalid environment authentication binding")
    token = os.environ.get(server.auth_token_env, "").strip()
    return token if token.isascii() and token.isprintable() else ""


def environment_headers(server: ServerDef, account_label: str | None) -> dict[str, str]:
    token = _environment_bearer(server, account_label)
    if not token:
        raise McpRefusal(Code.AUTH_REQUIRED, Stage.AUTH, f"missing or invalid bearer for {server.id!r}")
    register_secret(token)
    return {"Authorization": f"Bearer {token}"}


def has_tokens(home: Home, server: ServerDef, *, account_label: str | None = None) -> bool:
    if server.auth == "bearer_env":
        return bool(_environment_bearer(server, account_label))
    if server.transport == "stdio":
        return True
    label = server.account if account_label is None else account_label
    account = FileTokenStorage(home, server, account_label=label).account()
    return account is not None and account.get("tokens") is not None


def credential_dir_mode(home: Home) -> int:
    return os.stat(home.credentials).st_mode & 0o777


def credential_paths(home: Home) -> list[Path]:
    return sorted(home.credentials.glob("*.json")) if home.credentials.is_dir() else []
