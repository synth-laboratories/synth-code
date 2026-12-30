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
import secrets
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
from typing import TYPE_CHECKING, Annotated, Final

import httpx
from pydantic import BaseModel, BeforeValidator, ConfigDict, JsonValue, TypeAdapter

from .edition import beta_env
from .limits import LIMITS
from .sign_in_exchange import Unanswered, exchange, no_answer, rejected, spend, within
from .sign_in_token import (
    AuthorityRefusal,
    AuthorityRefused,
    SameSignIn,
    StoredBearer,
    asked_by_a_person,
    bearer_after_refusal,
    known_marks,
    sign_in_mark,
)
from .synth_extra import SynthExtraMissing

if TYPE_CHECKING:
    from synth_ai._auth_models import AuthStatus, CredentialRecord, OAuthMetadata

__all__ = [
    "AuthorityRefusal",
    "AuthorityRefused",
    "StoredBearer",
    "SynthAuthority",
    "bearer_after_refusal",
    "credential_file_lock",
    "default_credential_file",
    "gives_a_token",
    "new_sign_in",
    "sdk_error",
]


class Renewal(StrEnum):
    """What became of the saved refresh token, when it brought no new one. Kept in its record as ``renewal``."""

    SENT = "sent"  # No clear answer. Synth may never have seen it, so it is sent again, at a pace.
    REFUSED = "refused"

    @classmethod
    def read(cls, value: object) -> Renewal | None:
        """A value of another version is an unclear answer. It must not cost the whole file, so the sign-in."""
        return None if value is None else cls.REFUSED if value == cls.REFUSED else cls.SENT


@dataclass(slots=True)
class _Held:
    descriptor: int
    lent: bool = False


_credential_locks = threading.local()


def _lend_lock(path: Path) -> int:
    """The descriptor of the lock that this thread holds. It stays locked until a process that inherits it ends."""
    info = os.stat(_lock_path(_real_file(path)))
    held = _credential_locks.held[(os.getpid(), info.st_dev, info.st_ino)]
    held.lent = True
    return held.descriptor


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".synth-code.lock")


@contextmanager
def credential_file_lock(path: Path, *, create: bool = True) -> Iterator[None]:
    """Serialize credential transactions with account flows across threads and processes."""
    if not create and not path.exists():
        yield
        return

    lock_path = _lock_path(_real_file(path))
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
        held: dict[tuple[int, int, int], _Held] = getattr(_credential_locks, "held", {})
        _credential_locks.held = held
        if identity in held:
            yield
            return
        _acquire_credential_lock(descriptor)
        held[identity] = _Held(descriptor)
        try:
            yield
        finally:
            if not held.pop(identity).lent:
                # Explicitly: a child forked meanwhile has the descriptor too. One that it was lent to keeps the lock.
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
def _stored_record() -> type[CredentialRecord]:
    """The SDK's record, keeping what a newer SDK wrote beside the fields we know."""
    from synth_ai._auth_models import CredentialRecord

    class StoredRecord(CredentialRecord):
        model_config = ConfigDict(extra="allow")
        renewal: Annotated[Renewal | None, BeforeValidator(Renewal.read)] = None
        renewal_sent_at: float | None = None
        renewal_tries: int | None = None

        def __repr_args__(self):
            # An unknown field may hold a secret, so it is not shown.
            known = type(self).model_fields
            return [(name, value) for name, value in super().__repr_args__() if name in known]

    return StoredRecord


@cache
def _records() -> TypeAdapter[dict[str, CredentialRecord]]:
    return TypeAdapter(dict[str, _stored_record()])


def _real_file(path: Path) -> Path:
    """The file behind a linked credential file. A save replaces the file, so it would end the link."""
    return path.resolve() if path.is_symlink() else path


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
class _SignedOut:
    """The three fields the local account menu reads when no SDK credential is present."""

    base_url: str
    authenticated: bool = False
    expires_at: None = None


@dataclass(frozen=True, slots=True)
class SynthAuthority:
    """SDK sign-in operations against one explicit API origin and credential file."""

    api_base: str
    credential_file: Path
    oauth_override: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "credential_file", _real_file(self.credential_file))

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
        plain = {
            key: record.model_dump(exclude_none=True) if isinstance(record, BaseModel) else record
            for key, record in records.items()
        }
        validated = _records().validate_python(plain, strict=True)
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
        """``synth_ai.auth.logout`` bound to this origin and file: revoke, and always forget locally."""
        from synth_ai.errors import SynthError

        base = self._base(base_url)
        records = self.read_tokens()
        record = records.get(base)
        if record is None:
            return
        oauth = self.oauth_base(base)
        try:
            with httpx.Client(timeout=LIMITS.oauth_http_timeout_seconds, follow_redirects=False, trust_env=False) as client:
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
        finally:
            # Always clear the local credential record even when offline or remote revocation fails.
            # Read again: a program without the lock may have written while the server answered.
            current = self.read_tokens()
            if base in current:
                current.pop(base, None)
                self.save_tokens(current)

    def local_status(self) -> AuthStatus | _SignedOut:
        """Avoid loading the SDK for an empty account menu. Always validate any credentials as usual."""
        if not self.credential_file.exists() and not os.getenv("SYNTH_API_KEY"):
            return _SignedOut(self.api_base)
        return self.status()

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
        if record is not None and _ending(record):
            try:
                with credential_file_lock(self.credential_file):
                    record = self.read_tokens().get(base)
                    if record is not None and _ending(record):
                        record = self._renewed_early(base, record)
            except AuthorityRefused as refusal:
                if refusal.code is not AuthorityRefusal.CREDENTIAL_STORE_BUSY:
                    raise
                record = self._still_good(base, refusal)
        return base, self._bearer(base, record)

    def _renewed_early(self, base: str, record: CredentialRecord) -> CredentialRecord | None:
        """RECORD renewed. While Synth cannot be reached, its token serves for as long as it is good."""
        try:
            return self._refresh(base, record)
        except AuthorityRefused as refusal:
            if refusal.code is not AuthorityRefusal.TOKEN_REFRESH_UNAVAILABLE:
                raise
            return self._still_good(base, refusal)

    def _still_good(self, base: str, refusal: AuthorityRefused) -> CredentialRecord:
        """The saved record, whose token serves until it ends though REFUSAL kept it from being renewed."""
        now = self.read_tokens().get(base)
        if now is None or now.expires_at <= time.time():
            raise refusal
        return now

    def replace_refused(self, refused: StoredBearer, *, reads: bool) -> StoredBearer | None:
        """The token to use after the server refused REFUSED, or None when signed out.

        One renewal per refused token: when the file already holds another, that one is used. A
        call never goes on under another sign-in, which may be another person's account. One that
        only READS may, while nothing tells the two apart.
        """
        with credential_file_lock(self.credential_file):
            record = self.read_tokens().get(refused.base)
            if record is None:
                return None
            same = _same_or_refuse(refused, record, reads=reads)
            if record.access_token == refused or _ending(record):
                renew = self._refresh if record.access_token == refused else self._renewed_early
                record = renew(refused.base, record)
                if record is None:
                    return None
                same = _same_or_refuse(refused, record, reads=reads)  # Another may have signed in meanwhile.
        # The marks it was known by stay: another program may write one of them back.
        return self._bearer(refused.base, record, refused.marks if same is SameSignIn.YES else frozenset())

    def _bearer(
        self, base: str, record: CredentialRecord | None, marks: frozenset[str] = frozenset()
    ) -> StoredBearer | None:
        return None if record is None else StoredBearer(record.access_token, base, self, marks | known_marks(record))

    def _refresh(self, base: str, record: CredentialRecord) -> CredentialRecord | None:
        """Renew RECORD under the credential lock. None when the person signed out meanwhile."""
        _hold_back(record)
        if record.client_id is None or record.refresh_token is None:
            raise AuthorityRefused(
                AuthorityRefusal.TOKEN_NOT_REFRESHABLE,
                stage="token_refresh",
                cause="stored credential has no refresh token; sign in again",
            )
        oauth = self.oauth_base(base)
        endpoint = within(LIMITS.oauth_discovery_seconds, lambda: _token_endpoint(oauth), late=no_answer)
        now = self.read_tokens().get(base)
        if now is not None and _same_tokens(now, record):
            spend(self, base, endpoint, _lend_lock(self.credential_file))
        return self.read_tokens().get(base)

    def renew_here(self, base: str, endpoint: str) -> None:
        """Send the refresh token for BASE and save what came of it, in the process of ``sign_in_exchange``.

        ``_refresh`` has seen to the pace, under the lock that this process holds now.

        Synth ends the whole sign-in when a used refresh token comes back. After an unclear answer
        it is sent again all the same: if Synth had used it, the new one is lost and only a new
        sign-in helps, and if not, this keeps the sign-in. The file says that it was sent before it
        is, so that other programs keep the pace when this one is ended on the way.
        """
        record = self.read_tokens().get(base)
        if record is None:
            return
        before = {name: getattr(record, name) for name in _RENEWAL_FIELDS}
        tries = (record.renewal_tries or 0) + 1
        sent = {"renewal": Renewal.SENT, "renewal_sent_at": time.time(), "renewal_tries": tries}
        if not self._change(base, record, sent):
            return
        try:
            token = exchange(endpoint, self.oauth_base(base), record)
        except Unanswered:
            # A program without the lock may have used the token first, and may still be saving.
            if self._changed_since(base, record):
                return
            raise
        except AuthorityRefused as refusal:
            if refusal.code is not AuthorityRefusal.TOKEN_REFRESH_REJECTED:
                self._change(base, record, before)  # Nothing was sent, so it does not count.
            elif self._changed_since(base, record):
                return
            else:
                self._change(base, record, {"renewal": Renewal.REFUSED})
            raise
        self._change(base, record, dict.fromkeys(_RENEWAL_FIELDS) | {
            "access_token": token.access_token,
            "refresh_token": token.refresh_token or record.refresh_token,
            "expires_at": time.time() + token.expires_in,
            "sign_in_id": sign_in_mark(record),
        })

    def _change(self, base: str, held: CredentialRecord, changes: Mapping[str, object]) -> bool:
        """Save CHANGES where the file still has HELD's tokens. False when it does not: that change stands.

        A program without the lock may have saved something else beside them, and that stays.
        """
        records = self.read_tokens()
        now = records.get(base)
        if now is None or not _same_tokens(now, held):
            return False
        records[base] = now.model_copy(update=dict(changes))
        self.save_tokens(records)
        return True

    def _changed_since(self, base: str, record: CredentialRecord) -> bool:
        """Whether the file stops holding RECORD's tokens, now or within the time another program needs to save."""
        deadline = time.monotonic() + LIMITS.credential_other_writer_seconds
        while (now := self.read_tokens().get(base)) is not None and _same_tokens(now, record):
            if time.monotonic() >= deadline:
                return False
            time.sleep(LIMITS.credential_lock_poll_seconds)
        return True


def _same_or_refuse(held: StoredBearer, record: CredentialRecord, *, reads: bool) -> SameSignIn:
    same = SameSignIn.of(held, record)
    if same is SameSignIn.NO or (same is SameSignIn.UNPROVEN and not reads):
        raise AuthorityRefused(
            AuthorityRefusal.SIGN_IN_CHANGED, stage="token_refresh", cause="another sign-in replaced this one"
        )
    return same


def _same_tokens(one: CredentialRecord, other: CredentialRecord) -> bool:
    return (one.access_token, one.refresh_token) == (other.access_token, other.refresh_token)


def new_sign_in(record: CredentialRecord) -> CredentialRecord:
    """RECORD of a sign-in made just now, with a mark of its own in the SDK's form."""
    return _stored_record().model_validate(record.model_dump() | {"sign_in_id": secrets.token_hex(8)})


def gives_a_token(record: CredentialRecord, now: float) -> bool:
    """Whether RECORD holds a good token, or can still ask for one. Nothing is sent to find out."""
    if record.expires_at > now + LIMITS.oauth_renew_before_seconds:
        return True
    return record.renewal is not Renewal.REFUSED and None not in (record.client_id, record.refresh_token)


def _ending(record: CredentialRecord) -> bool:
    return record.expires_at <= time.time() + LIMITS.oauth_renew_before_seconds


def _token_endpoint(oauth: str) -> str:
    from synth_ai.errors import SynthError

    sdk = _sdk()
    try:
        with httpx.Client(timeout=LIMITS.oauth_discovery_seconds, follow_redirects=False, trust_env=False) as client:
            return sdk.endpoint(sdk.discover(client, oauth), "token_endpoint", oauth)
    except (SynthError, httpx.HTTPError) as error:
        # That says nothing about the sign-in, and its token was not sent.
        raise no_answer(str(error)) from error


_RENEWAL_FIELDS: Final = frozenset({"renewal", "renewal_sent_at", "renewal_tries"})


def _hold_back(record: CredentialRecord) -> None:
    """Refuse to send RECORD's refresh token: Synth refused it, or its last try was too short a time ago.

    The time between two tries doubles. It is in the record, so all programs keep it together. What
    a person asks for waits only for the first, shortest time.
    """
    if record.renewal is Renewal.REFUSED:
        raise rejected()
    if record.renewal is None:
        return
    first = LIMITS.oauth_renewal_pause_seconds
    paced = min(first * 2 ** ((record.renewal_tries or 1) - 1), LIMITS.oauth_renewal_pause_seconds_max)
    since = time.time() - (record.renewal_sent_at or 0.0)
    if 0 <= since < first or (0 <= since < paced and not asked_by_a_person()):
        raise no_answer("Synth gave no clear answer to the last renewal")
