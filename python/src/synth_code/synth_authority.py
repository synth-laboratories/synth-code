"""The Synth sign-in authority: SDK OAuth operations bound to explicit origins and a file.

The ``synth_ai.auth`` module resolves its API origin, OAuth origin and credential file from
``SYNTH_API_BASE_URL``, ``SYNTH_OAUTH_BASE_URL`` and ``SYNTH_AUTH_FILE``. Only part of its
surface accepts them as arguments, so Synth Code never lets the SDK read them:

- Pure SDK helpers that take every input explicitly (``discover``, ``endpoint``,
  ``callback_result``) are called directly.
- SDK gap: ``token_path``, ``read_tokens``, ``save_tokens`` and ``oauth_base`` take no
  path or origin argument, and ``credentials``/``status`` call them internally. Those are
  implemented here against :attr:`SynthAuthority.credential_file` and
  :attr:`SynthAuthority.oauth_override`, with the SDK's own record models and validation.

The public build always uses production and ``~/.config/synth/credentials.json``. The
beta build honours the three overrides through ``edition.beta_env``. The process
environment is only read, never modified.

``synth_ai`` belongs to the optional ``synth`` extra, so this module imports it only inside
the functions that use it: a base install imports this module, and ``AuthorityRefused``,
without the extra.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import httpx
from pydantic import JsonValue, TypeAdapter, ValidationError

from .edition import beta_env
from .limits import LIMITS
from .synth_extra import SynthExtraMissing

if TYPE_CHECKING:
    from synth_ai._auth_models import AuthStatus, CredentialRecord, OAuthMetadata

__all__ = [
    "AuthorityRefusal",
    "AuthorityRefused",
    "SynthAuthority",
    "credential_file_lock",
    "default_credential_file",
    "sdk_error",
]


class AuthorityRefusal(StrEnum):
    """Why the sign-in authority refused; stable codes callers surface verbatim."""

    CREDENTIAL_FILE_UNREADABLE = "credential_file_unreadable"
    CREDENTIAL_FILE_INVALID = "credential_file_invalid"
    CREDENTIAL_FILE_PERMISSIONS = "credential_file_permissions"
    CREDENTIAL_STORE_BUSY = "credential_store_busy"
    CREDENTIAL_LOCK_UNSAFE = "unsafe_credential_lock"
    CREDENTIAL_LOCK_UNAVAILABLE = "credential_lock_unavailable"
    TOKEN_NOT_REFRESHABLE = "token_not_refreshable"
    TOKEN_REFRESH_REJECTED = "token_refresh_rejected"
    TOKEN_REFRESH_UNAVAILABLE = "token_refresh_unavailable"
    TOKEN_REFRESH_INVALID = "token_refresh_invalid"


class AuthorityRefused(Exception):
    """A typed sign-in authority refusal. ``cause`` never carries token values.

    Not a ``SynthError``: that class lives in the optional extra. Callers catch both.
    """

    def __init__(
        self, code: AuthorityRefusal, *, stage: str, status: int | None = None, cause: str
    ) -> None:
        super().__init__(f"{code.value} at {stage}" + (f" (HTTP {status})" if status else "") + f": {cause}")
        self.code = code
        self.stage = stage
        self.status = status
        self.cause = cause


_credential_locks = threading.local()


@contextmanager
def credential_file_lock(path: Path, *, create: bool = True) -> Iterator[None]:
    """Serialize credential transactions with account flows across threads and processes."""
    if not create and not path.exists():
        yield
        return

    lock_path = path.with_name(path.name + ".synth-code.lock")
    try:
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(
            lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
    except OSError as error:
        code = (
            AuthorityRefusal.CREDENTIAL_LOCK_UNSAFE
            if error.errno == errno.ELOOP
            else AuthorityRefusal.CREDENTIAL_LOCK_UNAVAILABLE
        )
        raise AuthorityRefused(
            code, stage="credential_file.lock", cause=type(error).__name__
        ) from error
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise AuthorityRefused(
                AuthorityRefusal.CREDENTIAL_LOCK_UNSAFE,
                stage="credential_file.lock",
                cause="credential lock must be a user-owned private regular file",
            )
        # Account flows can call credentials again in the same thread. An
        # independent thread or a forked process must still acquire the flock.
        identity = (os.getpid(), info.st_dev, info.st_ino)
        held: set[tuple[int, int, int]] = getattr(_credential_locks, "held", set())
        _credential_locks.held = held
        if identity in held:
            yield
            return
        _acquire_credential_lock(descriptor)
        held.add(identity)
        try:
            yield
        finally:
            held.remove(identity)
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _acquire_credential_lock(descriptor: int) -> None:
    deadline = time.monotonic() + LIMITS.credential_lock_wait_seconds
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining_seconds = deadline - time.monotonic()
            if remaining_seconds <= 0:
                raise AuthorityRefused(
                    AuthorityRefusal.CREDENTIAL_STORE_BUSY,
                    stage="credential_file.lock",
                    cause="another operation holds the credential store lock",
                ) from None
            time.sleep(min(remaining_seconds, LIMITS.credential_lock_poll_seconds))
        except OSError as error:
            raise AuthorityRefused(
                AuthorityRefusal.CREDENTIAL_LOCK_UNAVAILABLE,
                stage="credential_file.lock",
                cause=type(error).__name__,
            ) from error


def sdk_error(command: str) -> type[Exception]:
    """The SDK's ``SynthError`` class, or refuse typed when the ``synth`` extra is absent.

    Only absence maps to the refusal: a failure inside an installed SDK still raises.
    """
    try:
        from synth_ai.errors import SynthError
    except ModuleNotFoundError as error:
        if error.name is None or error.name.split(".")[0] != "synth_ai":
            raise
        raise SynthExtraMissing(command) from error
    return SynthError


def _sdk() -> ModuleType:
    from synth_ai import auth

    return auth


@cache
def _records() -> TypeAdapter[dict[str, CredentialRecord]]:
    from synth_ai._auth_models import CredentialRecord

    return TypeAdapter(dict[str, CredentialRecord])


def default_credential_file() -> Path:
    """Resolved per call: ``HOME`` may change within a process."""
    return Path.home() / ".config" / "synth" / "credentials.json"


def _origin(raw: str) -> str:
    from synth_ai._validation import validate_http_origin
    from synth_ai.errors import SynthError

    try:
        return validate_http_origin(raw, allow_http_loopback=True)
    except ValueError as error:
        raise SynthError(str(error)) from error


@dataclass(frozen=True, slots=True)
class SynthAuthority:
    """SDK sign-in operations against one explicit API origin and credential file."""

    api_base: str
    credential_file: Path
    oauth_override: str | None = None

    @property
    def DEFAULT_BASE_URL(self) -> str:
        return _sdk().DEFAULT_BASE_URL

    @property
    def DEFAULT_OAUTH_BASE_URL(self) -> str:
        return _sdk().DEFAULT_OAUTH_BASE_URL

    @property
    def DEVICE_CLIENT_ID(self) -> str:
        return _sdk().DEVICE_CLIENT_ID

    @property
    def DEVICE_GRANT_TYPE(self) -> str:
        return _sdk().DEVICE_GRANT_TYPE

    @classmethod
    def production(cls) -> SynthAuthority:
        return cls(api_base=_sdk().DEFAULT_BASE_URL, credential_file=default_credential_file())

    @classmethod
    def for_build(cls) -> SynthAuthority:
        """Production; the beta build applies its explicit origin and file overrides."""
        api_base = beta_env("SYNTH_API_BASE_URL") or _sdk().DEFAULT_BASE_URL
        credential_file = beta_env("SYNTH_AUTH_FILE")
        oauth_override = beta_env("SYNTH_OAUTH_BASE_URL") or None
        return cls(
            api_base=_origin(api_base),
            credential_file=Path(credential_file).expanduser()
            if credential_file
            else default_credential_file(),
            oauth_override=_origin(oauth_override) if oauth_override else None,
        )

    # Pure SDK helpers: every input is an argument.
    @staticmethod
    def discover(client: httpx.Client, base: str) -> OAuthMetadata:
        return _sdk().discover(client, base)

    @staticmethod
    def endpoint(metadata: OAuthMetadata | Mapping[str, JsonValue], name: str, base: str) -> str:
        return _sdk().endpoint(metadata, name, base)

    @staticmethod
    def callback_result(location: str, *, state: str, issuer: str) -> dict[str, str] | None:
        return _sdk().callback_result(location, state=state, issuer=issuer)

    # SDK gap: these SDK functions read the process environment and take no argument.
    def token_path(self) -> Path:
        return self.credential_file

    def oauth_base(self, base: str) -> str:
        """The OAuth origin for an API base (production signs in on the MCP host)."""
        if self.oauth_override is not None:
            return self.oauth_override
        return self.DEFAULT_OAUTH_BASE_URL if base == self.DEFAULT_BASE_URL else base

    def read_tokens(self) -> dict[str, CredentialRecord]:
        path = self.credential_file
        if not path.exists():
            return {}
        if path.stat().st_mode & 0o077:
            raise AuthorityRefused(
                AuthorityRefusal.CREDENTIAL_FILE_PERMISSIONS,
                stage="credential_file.read",
                cause="credential file must have permissions 0600",
            )
        try:
            text = path.read_text()
        except OSError as error:
            raise AuthorityRefused(
                AuthorityRefusal.CREDENTIAL_FILE_UNREADABLE,
                stage="credential_file.read",
                cause=type(error).__name__,
            ) from error
        try:
            value = json.loads(text)
            if not isinstance(value, dict):
                raise ValueError("expected object")  # noqa: TRY004 - a malformed payload is a ValueError the except below maps to its typed refusal
            return _records().validate_python(value, strict=True)
        except ValueError as error:
            # Never echo the content: it holds tokens. Only the error class.
            raise AuthorityRefused(
                AuthorityRefusal.CREDENTIAL_FILE_INVALID,
                stage="credential_file.parse",
                cause=type(error).__name__,
            ) from None

    def save_tokens(self, records: Mapping[str, CredentialRecord | dict[str, JsonValue]]) -> None:
        validated = _records().validate_python(dict(records), strict=True)
        path = self.credential_file
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".credentials-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(
                    {key: record.model_dump(exclude_none=True) for key, record in validated.items()},
                    stream,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _base(self, base_url: str | None) -> str:
        return _origin(base_url) if base_url is not None else self.api_base

    def logout(self, base_url: str | None = None) -> None:
        """``synth_ai.auth.logout`` bound to this origin and file: revoke, then forget."""
        from synth_ai.errors import SynthError

        base = self._base(base_url)
        records = self.read_tokens()
        record = records.get(base)
        if record is None:
            return
        oauth = self.oauth_base(base)
        with httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False) as client:
            metadata = self.discover(client, oauth)
            try:
                response = client.post(
                    self.endpoint(metadata, "revocation_endpoint", oauth),
                    data={
                        "token": record.refresh_token or record.access_token,
                        "client_id": record.client_id,
                    },
                )
            except httpx.TransportError as error:
                raise SynthError("OAuth logout request failed") from error
        if not response.is_success:
            raise SynthError(f"OAuth revocation refused: HTTP {response.status_code}")
        records.pop(base)
        self.save_tokens(records)

    def status(self, base_url: str | None = None) -> AuthStatus:
        from synth_ai._auth_models import AuthStatus, CredentialSource

        base = self._base(base_url)
        record = self.read_tokens().get(base)
        # SYNTH_API_KEY is a credential, not a redirect; both builds honour it as the SDK does.
        environment = bool(os.getenv("SYNTH_API_KEY"))
        return AuthStatus(
            base_url=base,
            authenticated=environment or record is not None,
            source=CredentialSource.ENVIRONMENT
            if environment
            else CredentialSource.OAUTH
            if record is not None
            else CredentialSource.NONE,
            expires_at=record.expires_at if record is not None else None,
        )

    def credentials(
        self, base_url: str | None = None, *, oauth_only: bool = False
    ) -> tuple[str, str | None]:
        """The bearer for ``base_url``, refreshing a stored OAuth token near expiry."""
        base = self._base(base_url)
        key = None if oauth_only else os.getenv("SYNTH_API_KEY")
        if key:
            return base, key
        record = self.read_tokens().get(base)
        if record is None:
            return base, None
        if record.expires_at <= time.time() + 30:
            with credential_file_lock(self.credential_file):
                record = self.read_tokens().get(base)
                if record is None:
                    return base, None
                if record.expires_at <= time.time() + 30:
                    record = self._refresh(base, record)
        return base, record.access_token

    def _refresh(self, base: str, record: CredentialRecord) -> CredentialRecord:
        from synth_ai._auth_models import CredentialRecord, OAuthToken

        sdk = _sdk()
        if record.client_id is None or record.refresh_token is None:
            raise AuthorityRefused(
                AuthorityRefusal.TOKEN_NOT_REFRESHABLE,
                stage="token_refresh",
                cause="stored credential has no refresh token; sign in again",
            )
        oauth = self.oauth_base(base)
        with httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False) as client:
            metadata = sdk.discover(client, oauth)
            try:
                response = client.post(
                    sdk.endpoint(metadata, "token_endpoint", oauth),
                    data={
                        "grant_type": "refresh_token",
                        "client_id": record.client_id,
                        "refresh_token": record.refresh_token,
                        "resource": oauth + "/mcp",
                    },
                )
            except httpx.TransportError as error:
                raise AuthorityRefused(
                    AuthorityRefusal.TOKEN_REFRESH_UNAVAILABLE,
                    stage="token_refresh",
                    cause=type(error).__name__,
                ) from error
        if not response.is_success:
            status = response.status_code
            if 400 <= status < 500:
                raise AuthorityRefused(
                    AuthorityRefusal.TOKEN_REFRESH_REJECTED,
                    stage="token_refresh",
                    status=status,
                    cause="refresh token refused; sign in again",
                )
            raise AuthorityRefused(
                AuthorityRefusal.TOKEN_REFRESH_UNAVAILABLE,
                stage="token_refresh",
                status=status,
                cause="token endpoint unavailable",
            )
        try:
            token = OAuthToken.model_validate_json(response.content)
        except ValidationError:
            raise AuthorityRefused(
                AuthorityRefusal.TOKEN_REFRESH_INVALID,
                stage="token_refresh",
                status=response.status_code,
                cause="token response failed validation",
            ) from None
        refreshed = CredentialRecord(
            access_token=token.access_token,
            refresh_token=token.refresh_token or record.refresh_token,
            client_id=record.client_id,
            expires_at=time.time() + token.expires_in,
        )
        records = self.read_tokens()
        records[base] = refreshed
        self.save_tokens(records)
        return refreshed
