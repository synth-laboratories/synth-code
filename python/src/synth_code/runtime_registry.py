"""Host-owned runtime identity registry (SYN-6385 S1).

The registry records which loopback HTTP endpoint a bundled pack may drive for one
(scope, pack, pack digest). It lives at ``~/.synth-code/runtime-registry``, outside
the ``~/.synth-code/plugins`` tree, and is never under any path a pack worker can
read or write. Only the host process acting for the owner opens it.

SQLite stores (this registry and the broker ledger) are opened with
``open_private_sqlite``: the directory is verified owner-only through a held
descriptor, files are created under a 0077 umask, and the path SQLite opened is
checked afterwards against the descriptor that was verified (no check-then-reopen
gap). A stored credential is bound to its SHA-256 at registration; a later change
to its content refuses with ``runtime_credential_invalid``.

Every refusal is a ``BackendRefused`` with ``service:"plugins"`` and a stable code.
Causes are fixed tokens: they never carry an endpoint, path or secret.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from synth_code_plugins._sdk.backend_process import BackendRefused

from .limits import LIMITS
from .synth_home import synth_home

__all__ = [
    "Endpoint",
    "Probe",
    "RuntimeCode",
    "RuntimeKind",
    "RuntimeRecord",
    "RuntimeRegistry",
    "Transport",
    "credential_file_digest",
    "default_root",
    "http_probe",
    "open_private_sqlite",
    "parse_endpoint",
]

_CREDENTIAL_MAX_BYTES = LIMITS.runtime_registry_credential_bytes_max
_PROBE_TIMEOUT_SECONDS = LIMITS.runtime_registry_probe_timeout_seconds
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_REDACTED = "<redacted>"


class RuntimeCode(StrEnum):
    """Stable refusal codes raised by the registry (design 5.4 plus S1 additions)."""

    UNREGISTERED = "runtime_unregistered"
    REVOKED = "runtime_revoked"
    UNAUTHORIZED = "runtime_unauthorized"
    UNAVAILABLE = "runtime_unavailable"
    REFUSED = "runtime_refused"
    OP_INVALID = "runtime_op_invalid"
    # S1 additions: no 5.4 code names these conditions accurately.
    ENDPOINT_INVALID = "runtime_endpoint_invalid"
    CREDENTIAL_INVALID = "runtime_credential_invalid"
    REGISTRY_UNSAFE = "runtime_registry_unsafe"
    REGISTRY_UNAVAILABLE = "runtime_registry_unavailable"
    ALREADY_REGISTERED = "runtime_already_registered"


class RuntimeKind(StrEnum):
    COUNTER = "counter"
    HARBOR = "harbor"


class Transport(StrEnum):
    LOOPBACK_HTTP = "loopback_http"


# The bundled pack decides the service kind and its probe route; nothing else may.
_PACK_KIND = {"containers": RuntimeKind.COUNTER, "harbor": RuntimeKind.HARBOR}
_PROBE_PATH = {RuntimeKind.COUNTER: "/metadata", RuntimeKind.HARBOR: "/jobs"}


@dataclass(frozen=True)
class Endpoint:
    transport: Transport
    host: str
    port: int

    def as_text(self) -> str:
        host = f"[{self.host}]" if self.host == "::1" else self.host
        return f"http://{host}:{self.port}"


@dataclass(frozen=True)
class RuntimeRecord:
    runtime_id: str
    kind: RuntimeKind
    pack: str
    pack_digest: str
    scope: str
    endpoint: Endpoint
    credential_ref: str | None
    credential_sha256: str | None
    registered_effect: str
    created_at: float
    revoked_at: float | None

    def redacted(self) -> dict:
        """Owner-facing view: no runtime id, no credential, no credential path."""
        return {
            "kind": self.kind.value,
            "pack": self.pack,
            "pack_digest": self.pack_digest,
            "scope": self.scope,
            "transport": self.endpoint.transport.value,
            "endpoint": self.endpoint.as_text(),
            "credential": _REDACTED if self.credential_ref else None,
            "registered_effect": self.registered_effect,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
        }


# A probe sends one GET and returns the HTTP status. ``credential`` is None for the
# unauthenticated probe. It must not follow redirects or honour proxy settings.
Probe = Callable[[Endpoint, str, "str | None"], int]


def _refuse(code: RuntimeCode, stage: str, cause: str) -> BackendRefused:
    return BackendRefused(code.value, stage, cause)


def default_root() -> Path:
    return synth_home() / "runtime-registry"


def parse_endpoint(endpoint: str) -> Endpoint:
    """Accept only a literal loopback ``http://127.0.0.1:port`` or ``http://[::1]:port``."""
    stage = "register"
    if not isinstance(endpoint, str) or any(
        ord(c) <= 0x20 or ord(c) == 0x7F for c in endpoint
    ):
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_characters")
    parts = urlsplit(endpoint)
    if parts.scheme != "http":
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_scheme")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_userinfo")
    if parts.query or "?" in endpoint:
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_query")
    if parts.fragment or "#" in endpoint:
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_fragment")
    if parts.path not in ("", "/"):
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_path")
    try:
        port = parts.port
    except ValueError:
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_port") from None
    host = parts.hostname
    # Literal comparison on purpose: ipaddress would admit 127.1, ::ffff:127.0.0.1.
    raw_host = parts.netloc.rsplit(":", 1)[0] if port is not None else parts.netloc
    if raw_host.startswith("[") and raw_host.endswith("]"):
        raw_host = raw_host[1:-1]
    if raw_host not in _LOOPBACK_HOSTS or host != raw_host:
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_not_loopback")
    if port is None or not 1 <= port <= 65535:
        raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_port")
    return Endpoint(Transport.LOOPBACK_HTTP, host=raw_host, port=port)


def http_probe(endpoint: Endpoint, path: str, credential: str | None) -> int:
    """One GET with no redirect following, no proxy and a 5 s timeout."""
    connection = http.client.HTTPConnection(
        endpoint.host, endpoint.port, timeout=_PROBE_TIMEOUT_SECONDS
    )
    headers = {"Accept": "application/json"}
    if credential is not None:
        headers["Authorization"] = f"Bearer {credential}"
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        response.read(65536)
        return response.status
    except (OSError, http.client.HTTPException):
        raise _refuse(RuntimeCode.UNAVAILABLE, "register", "probe_transport") from None
    finally:
        connection.close()


def _check_probe(
    probe: Probe, endpoint: Endpoint, kind: RuntimeKind, credential: str | None
) -> None:
    stage = "register"
    path = _PROBE_PATH[kind]

    def status(value: int) -> int:
        if 300 <= value < 400:
            raise _refuse(RuntimeCode.REFUSED, stage, "probe_redirect")
        return value

    if kind is RuntimeKind.HARBOR:
        if credential is None:
            raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_required")
        anonymous = status(probe(endpoint, path, None))
        if anonymous != 401:
            # A service that admits anonymous callers is not the measured Harbor service.
            raise _refuse(RuntimeCode.REFUSED, stage, "probe_anonymous_not_401")
    authenticated = status(probe(endpoint, path, credential))
    if authenticated in (401, 403):
        cause = "probe_credential_rejected" if credential else "probe_credential_missing"
        raise _refuse(RuntimeCode.UNAUTHORIZED, stage, cause)
    if authenticated != 200:
        raise _refuse(RuntimeCode.REFUSED, stage, "probe_status")


_OWNER_ONLY_UMASK = 0o077


@contextmanager
def _owner_only_umask() -> Iterator[None]:
    """Create files and directories 0600/0700 while the block runs (process-wide umask)."""
    previous = os.umask(_OWNER_ONLY_UMASK)
    try:
        yield
    finally:
        os.umask(previous)


def _is_private(meta: os.stat_result, kind: Callable[[int], bool]) -> bool:
    return kind(meta.st_mode) and meta.st_uid == os.getuid() and not meta.st_mode & 0o077


def _private_directory(path: Path, stage: str) -> None:
    with _owner_only_umask():
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "directory_create") from None
    if not _is_private(os.lstat(path), stat.S_ISDIR):
        raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "directory_not_private")


def _open_private_directory(path: Path, stage: str) -> int:
    """A descriptor on ``path`` verified owner-only, owned by us and not a symlink."""
    _private_directory(path, stage)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "directory_open") from None
    if not _is_private(os.fstat(fd), stat.S_ISDIR):
        os.close(fd)
        raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "directory_not_private")
    return fd


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def open_private_sqlite(
    path: Path,
    stage: str,
    *,
    schema: str | None = None,
    isolation_level: str | None = "",
    timeout: float = 5.0,
) -> sqlite3.Connection:
    """Open SQLite at ``path`` with no check-then-reopen gap (SYN-6385 C4).

    1. The parent directory is opened ``O_NOFOLLOW`` and ``fstat``-checked: a
       directory, owned by us, no group/other bits. That descriptor stays open.
    2. The database file is opened ``O_NOFOLLOW | O_CREAT`` relative to that
       descriptor and ``fstat``-checked: regular, ours, 0600 or stricter.
    3. SQLite opens the path under a 0077 umask. SQLite derives ``-journal``,
       ``-wal`` and ``-shm`` modes from the main file (0600), and any sidecar it
       creates while the umask is in effect is 0600 regardless.
    4. After the open, the directory and file at the path must still be the
       same inodes the held descriptors verified; otherwise the connection is
       closed and the open refuses ``runtime_registry_unsafe``.

    The broker ledger should call this too and map ``BackendRefused`` to its
    ledger code.
    """
    path = Path(path)
    dir_fd = _open_private_directory(path.parent, stage)
    try:
        dir_meta = os.fstat(dir_fd)
        with _owner_only_umask():
            try:
                fd = os.open(
                    path.name,
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                    0o600,
                    dir_fd=dir_fd,
                )
            except OSError:
                raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "file_open") from None
            try:
                file_meta = os.fstat(fd)
                if not _is_private(file_meta, stat.S_ISREG):
                    raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "file_not_private")
                try:
                    db = sqlite3.connect(
                        path, timeout=timeout, isolation_level=isolation_level
                    )
                except sqlite3.Error:
                    raise _refuse(
                        RuntimeCode.REGISTRY_UNAVAILABLE, stage, "sqlite"
                    ) from None
                try:
                    same = _same_file(os.lstat(path.parent), dir_meta) and _same_file(
                        os.lstat(path), file_meta
                    )
                except OSError:
                    same = False
                if not same:
                    db.close()
                    raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "file_replaced")
                if schema is not None:
                    try:
                        db.executescript(schema)
                    except sqlite3.Error:
                        db.close()
                        raise _refuse(
                            RuntimeCode.REGISTRY_UNAVAILABLE, stage, "sqlite"
                        ) from None
                return db
            finally:
                os.close(fd)
    finally:
        os.close(dir_fd)


def _private_file(path: Path, stage: str, *, create: bool) -> int:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "file_open") from None
    meta = os.fstat(fd)
    if not _is_private(meta, stat.S_ISREG):
        os.close(fd)
        raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "file_not_private")
    return fd


def _credential_digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def credential_file_digest(path: Path) -> str:
    """SHA-256 of a credential file's normalized content, for the owner approval.

    The approval binds this digest; ``register(credential_sha256=...)`` refuses if
    the file no longer holds the approved content. The value is never shown.
    """
    return _credential_digest(_read_credential_source(Path(path)))


def _read_credential_source(path: Path) -> str:
    stage = "register"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_open") from None
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(meta.st_mode)
            or meta.st_uid != os.getuid()
            or meta.st_mode & 0o077
            or meta.st_size > _CREDENTIAL_MAX_BYTES
        ):
            raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_not_private")
        raw = f.read(_CREDENTIAL_MAX_BYTES + 1)
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_encoding") from None
    if not value or any(ord(c) < 0x21 or ord(c) > 0x7E for c in value):
        raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_format")
    return value


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runtimes (
    runtime_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    pack TEXT NOT NULL,
    pack_digest TEXT NOT NULL,
    scope TEXT NOT NULL,
    transport TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    credential_ref TEXT,
    credential_sha256 TEXT,
    registered_effect TEXT NOT NULL,
    created_at REAL NOT NULL,
    revoked_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS runtimes_live
    ON runtimes(scope, pack, pack_digest) WHERE revoked_at IS NULL;
"""
_COLUMNS = (
    "runtime_id, kind, pack, pack_digest, scope, transport, host, port,"
    " credential_ref, credential_sha256, registered_effect, created_at, revoked_at"
)


class RuntimeRegistry:
    """The owner's runtime registry. ``root`` is injectable for tests."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else default_root()

    @property
    def database(self) -> Path:
        return self.root / "registry.sqlite"

    @property
    def secrets_dir(self) -> Path:
        return self.root / "secrets"

    def _connect(self, stage: str) -> sqlite3.Connection:
        db = open_private_sqlite(self.database, stage, schema=_SCHEMA)
        try:
            columns = {row[1] for row in db.execute("PRAGMA table_info(runtimes)")}
            if "credential_sha256" not in columns:
                # Pre-C7 registries: rows without a digest refuse at credential().
                with db:
                    db.execute("ALTER TABLE runtimes ADD COLUMN credential_sha256 TEXT")
        except sqlite3.Error:
            db.close()
            raise _refuse(RuntimeCode.REGISTRY_UNAVAILABLE, stage, "sqlite") from None
        return db

    def register(
        self,
        *,
        scope: str,
        pack: str,
        pack_digest: str,
        endpoint: str,
        registered_effect: str,
        credential_file: Path | None = None,
        credential_sha256: str | None = None,
        probe: Probe = http_probe,
    ) -> RuntimeRecord:
        """Probe, then record the endpoint. Run only after the owner approved the effect.

        ``credential_sha256`` is the digest the owner approved
        (``credential_file_digest``); if given, the file must still hold that
        content or registration refuses ``runtime_credential_invalid``. The stored
        secret is bound to its digest in the record either way.

        A live registration for the same (scope, pack, digest) refuses with
        ``runtime_already_registered``; revoke it first.
        """
        stage = "register"
        kind = _PACK_KIND.get(pack)
        if kind is None:
            raise _refuse(RuntimeCode.OP_INVALID, stage, "pack")
        for name, value in (
            ("scope", scope),
            ("pack_digest", pack_digest),
            ("registered_effect", registered_effect),
        ):
            if not isinstance(value, str) or not value or len(value) > 512:
                raise _refuse(RuntimeCode.OP_INVALID, stage, name)
        parsed = parse_endpoint(endpoint)
        credential = (
            _read_credential_source(Path(credential_file))
            if credential_file is not None
            else None
        )
        credential_sha256_value = None
        if credential is not None:
            credential_sha256_value = _credential_digest(credential)
            if credential_sha256 is not None and not hmac.compare_digest(
                credential_sha256.lower(), credential_sha256_value
            ):
                raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_changed")
        elif credential_sha256 is not None:
            raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_missing")
        db = self._connect(stage)
        try:
            if self._query(db, stage, self._live_row, scope, pack, pack_digest) is not None:
                raise _refuse(RuntimeCode.ALREADY_REGISTERED, stage, "live_registration")
            _check_probe(probe, parsed, kind, credential)
            runtime_id = secrets.token_hex(16)
            credential_ref = None
            if credential is not None:
                credential_ref = self._store_secret(runtime_id, credential)
            record = RuntimeRecord(
                runtime_id=runtime_id,
                kind=kind,
                pack=pack,
                pack_digest=pack_digest,
                scope=scope,
                endpoint=parsed,
                credential_ref=credential_ref,
                credential_sha256=credential_sha256_value,
                registered_effect=registered_effect,
                created_at=time.time(),
                revoked_at=None,
            )
            try:
                with db:
                    db.execute(
                        f"INSERT INTO runtimes ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            record.runtime_id,
                            kind.value,
                            pack,
                            pack_digest,
                            scope,
                            parsed.transport.value,
                            parsed.host,
                            parsed.port,
                            credential_ref,
                            credential_sha256_value,
                            registered_effect,
                            record.created_at,
                            None,
                        ),
                    )
            except sqlite3.Error as error:
                if credential_ref is not None:
                    Path(credential_ref).unlink(missing_ok=True)
                if isinstance(error, sqlite3.IntegrityError):
                    raise _refuse(
                        RuntimeCode.ALREADY_REGISTERED, stage, "live_registration"
                    ) from None
                raise _refuse(RuntimeCode.REGISTRY_UNAVAILABLE, stage, "sqlite") from None
            return record
        finally:
            db.close()

    def _store_secret(self, runtime_id: str, credential: str) -> str:
        stage = "register"
        path = self.secrets_dir / runtime_id
        dir_fd = _open_private_directory(self.secrets_dir, stage)
        try:
            with _owner_only_umask():
                fd = os.open(
                    runtime_id,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=dir_fd,
                )
        except OSError:
            raise _refuse(RuntimeCode.REGISTRY_UNSAFE, stage, "secret_create") from None
        finally:
            os.close(dir_fd)
        with os.fdopen(fd, "w") as f:
            f.write(credential)
        return str(path)

    @staticmethod
    def _query(db, stage, read, *args):
        try:
            return read(db, *args)
        except sqlite3.Error:
            raise _refuse(RuntimeCode.REGISTRY_UNAVAILABLE, stage, "sqlite") from None

    @staticmethod
    def _any_row(db, scope, pack, pack_digest):
        return db.execute(
            "SELECT 1 FROM runtimes WHERE scope=? AND pack=? AND pack_digest=? LIMIT 1",
            (scope, pack, pack_digest),
        ).fetchone()

    @staticmethod
    def _live_row(db, scope, pack, pack_digest):
        return db.execute(
            f"SELECT {_COLUMNS} FROM runtimes WHERE scope=? AND pack=? AND pack_digest=?"
            " AND revoked_at IS NULL",
            (scope, pack, pack_digest),
        ).fetchone()

    @staticmethod
    def _record(row, stage: str) -> RuntimeRecord:
        (rid, kind, pack, digest, scope, transport, host, port, cref, csha, effect,
         created, revoked) = row
        if transport != Transport.LOOPBACK_HTTP.value or host is None or port is None:
            # A pre-SYN-6385 AF_UNIX row: no supported service speaks it.
            raise _refuse(RuntimeCode.ENDPOINT_INVALID, stage, "endpoint_transport")
        return RuntimeRecord(
            runtime_id=rid,
            kind=RuntimeKind(kind),
            pack=pack,
            pack_digest=digest,
            scope=scope,
            endpoint=Endpoint(Transport.LOOPBACK_HTTP, host, port),
            credential_ref=cref,
            credential_sha256=csha,
            registered_effect=effect,
            created_at=created,
            revoked_at=revoked,
        )

    def resolve(
        self, scope: str, pack: str, pack_digest: str, *, stage: str = "resolve"
    ) -> RuntimeRecord:
        """The live registration, or ``runtime_revoked`` / ``runtime_unregistered``."""
        db = self._connect(stage)
        try:
            row = self._query(db, stage, self._live_row, scope, pack, pack_digest)
            if row is not None:
                return self._record(row, stage)
            revoked = self._query(db, stage, self._any_row, scope, pack, pack_digest)
        finally:
            db.close()
        if revoked is not None:
            raise _refuse(RuntimeCode.REVOKED, stage, "registration_revoked")
        raise _refuse(RuntimeCode.UNREGISTERED, stage, "no_registration")

    def show(self, scope: str, pack: str, pack_digest: str) -> dict:
        return self.resolve(scope, pack, pack_digest, stage="show").redacted()

    def revoke(self, scope: str, pack: str, pack_digest: str) -> dict:
        """Withdraw the live registration and delete its stored credential."""
        record = self.resolve(scope, pack, pack_digest, stage="revoke")
        revoked_at = time.time()
        db = self._connect("revoke")
        try:
            with db:
                db.execute(
                    "UPDATE runtimes SET revoked_at=? WHERE runtime_id=?",
                    (revoked_at, record.runtime_id),
                )
        except sqlite3.Error:
            raise _refuse(RuntimeCode.REGISTRY_UNAVAILABLE, "revoke", "sqlite") from None
        finally:
            db.close()
        if record.credential_ref is not None:
            try:
                os.unlink(record.credential_ref)
            except FileNotFoundError:
                pass
        return {**replace(record, revoked_at=revoked_at).redacted(), "revoked": True}

    def credential(self, record: RuntimeRecord) -> str | None:
        """Host-only: the stored credential for the broker's Authorization header.

        The content must still hash to the digest bound at registration, else
        ``runtime_credential_invalid`` (C7).
        """
        stage = "credential"
        if record.credential_ref is None:
            return None
        fd = _private_file(Path(record.credential_ref), stage, create=False)
        with os.fdopen(fd, "rb") as f:
            raw = f.read(_CREDENTIAL_MAX_BYTES + 1)
        try:
            value = raw.decode("ascii")
        except UnicodeDecodeError:
            raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_encoding") from None
        if record.credential_sha256 is None or not hmac.compare_digest(
            _credential_digest(value), record.credential_sha256
        ):
            raise _refuse(RuntimeCode.CREDENTIAL_INVALID, stage, "credential_changed")
        return value
