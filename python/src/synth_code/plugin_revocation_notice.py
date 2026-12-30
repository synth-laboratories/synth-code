"""Deliver a local owner revocation. Only an explicit owner retry contacts a reattached runtime.

The runtime invalidates each effect at most once. A lost response leaves the package pending.
The journal has no authority over a hosted backend, payer, or a remote session.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Protocol

from . import plugin_revocation_store as store

__all__ = [
    "PLUGIN_ACCESS_REVOKED",
    "RevocationLockBusyError",
    "RevocationNotice",
    "RevocationNoticeWarning",
    "notify_access_revoked",
    "pending_revocation",
    "prepare_revocation",
    "retry_revocation",
    "review_revocation",
]

PLUGIN_ACCESS_REVOKED = "plugin.access.revoked"
_LOCK_OWNER = "plugin_revocation_store"


class RevocationLockBusyError(BlockingIOError):
    """Retryable contention on the local plugin revocation authority lock."""

    code: str = "revocation_lock_busy"
    retryable: bool = True

    def __init__(self, package: str, owner: str = _LOCK_OWNER) -> None:
        self.package = package
        self.owner = owner
        super().__init__(f"{self.code}: {package} (owner={owner})")


class OwnerSender(Protocol):
    def send(self, op: str, **fields: object) -> object: ...


@dataclass(frozen=True, slots=True)
class RevocationNoticeWarning:
    """The revoke is saved but the runtime was not told: pending reads stay until refused."""

    package: str
    cause: str
    code: str = "plugin_revocation_not_recorded"
    stage: str = "notify"
    retryable: bool = False
    owner: str | None = None

    @property
    def line(self) -> str:
        return f"Access revoked · {self.package} · runtime not notified ({self.cause})"


@dataclass(frozen=True, slots=True)
class RevocationNotice:
    package: str
    sent: bool
    invalidated: tuple[str, ...] = ()
    warning: RevocationNoticeWarning | None = None
    pending: bool = False


@dataclass(frozen=True, slots=True)
class _Prepared:
    entry: store.Pending | None
    conditional_owner: str | None = None
    lock_busy: bool = False
    lock_owner: str | None = None


@dataclass(frozen=True, slots=True)
class _Review:
    entry: store.Pending
    issued: float


def _attached(client) -> bool:
    return client is not None and callable(getattr(client, "send", None)) and hasattr(client, "state")


def pending_revocation(client, package: str) -> bool:
    """Read locally only. An unreadable journal cannot permit access to be restored."""
    if not _attached(client):
        return False
    try:
        return store.pending(client, package) is not None
    except (OSError, ValueError, AttributeError, TypeError):
        return True


def prepare_revocation(client, package: str, *, workspace: str = "", conditional: bool = False) -> _Prepared:
    """Capture the identity before local withdrawal. A failure must not prevent revoking."""
    if not _attached(client):
        return _Prepared(None)
    try:
        owner = store.capture(client, package, workspace)
        if conditional:
            # An upgrade or undo might withdraw access. Only record it if it does.
            return _Prepared(None, owner)
        return _Prepared(store.begin(client, package, owner))
    except BlockingIOError:
        return _Prepared(None, lock_busy=True, lock_owner=_LOCK_OWNER)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return _Prepared(None)


def review_revocation(client, package: str, *, workspace: str = "") -> _Review | None:
    """Review only the pending local withdrawal. An interrupted local commit cannot be replayed."""
    if not _attached(client):
        return None
    try:
        entry = store.pending(client, package)
        if entry is not None and entry.committed and entry.owner == store.scope(client, package, workspace):
            return _Review(entry, time.monotonic())
    except BlockingIOError as exc:
        raise RevocationLockBusyError(package) from exc
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None
    return None


def _warning(
    package: str,
    cause: str,
    pending: bool,
    *,
    code: str = "plugin_revocation_not_recorded",
    stage: str = "notify",
    retryable: bool = False,
    owner: str | None = None,
) -> RevocationNotice:
    return RevocationNotice(
        package,
        False,
        warning=RevocationNoticeWarning(
            package, cause, code=code, stage=stage, retryable=retryable, owner=owner
        ),
        pending=pending,
    )


def _lock_busy_notice(package: str, *, owner: str = _LOCK_OWNER) -> RevocationNotice:
    return _warning(
        package,
        "revocation_lock_busy",
        True,
        code="revocation_lock_busy",
        stage="lock",
        retryable=True,
        owner=owner,
    )


def _send(client: OwnerSender, package: str) -> RevocationNotice:
    reply = client.send(PLUGIN_ACCESS_REVOKED, package=package)
    invalidated = reply.get("invalidated") if isinstance(reply, dict) and set(reply) == {"invalidated"} else None
    if (
        not isinstance(invalidated, list)
        or not all(isinstance(effect, str) and re.fullmatch("[A-Za-z0-9_-]{1,96}", effect) for effect in invalidated)
        or len(set(invalidated)) != len(invalidated)
    ):
        return _warning(package, "invalid_reply", True)
    return RevocationNotice(package, True, tuple(invalidated))


def _deliver(client, package: str, workspace: str, entry: store.Pending, review: _Review | None) -> RevocationNotice:
    with store.locked(client, package) as journal:
        if review is None:
            entry = journal.commit(entry)
        elif journal.read() != entry or not entry.committed:
            return _warning(package, "stale_review", journal.read() is not None)
        if entry.owner != store.scope(client, package, workspace):
            return _warning(package, "owner_changed", True)
        if review is not None and not 0 <= time.monotonic() - review.issued < 60:
            return _warning(package, "expired_review", True)
        if review is not None:
            entry = journal.renew_attempt(entry)
    # Release the exclusive revocation flock before blocking daemon Unix socket RPC (Rule 24).
    notice = _send(client, package)
    if not notice.sent:
        return notice
    with store.locked(client, package) as journal:
        if journal.read() != entry:
            return _warning(package, "stale_review", journal.read() is not None)
        if entry.owner != store.scope(client, package, workspace):
            return _warning(package, "owner_changed", True)
        journal.acknowledge(entry)
    return notice


def retry_revocation(
    client, package: str, review: _Review | None, *, confirmed: bool, workspace: str = ""
) -> RevocationNotice:
    """Explicit owner action, with no retry loop and zero offline execution allowance."""
    if confirmed is not True or not isinstance(review, _Review):
        return _warning(package, "confirmation_required", pending_revocation(client, package))
    try:
        return _deliver(client, package, workspace, review.entry, review)
    except BlockingIOError:
        return _lock_busy_notice(package)
    except Exception as error:  # noqa: BLE001 - owner transport failures must leave the revoke in place
        return _warning(package, type(error).__name__, pending_revocation(client, package))


def notify_access_revoked(
    client: OwnerSender | None,
    package: str,
    *,
    workspace: str = "",
    prepared: _Prepared | None = None,
) -> RevocationNotice:
    """After successful local withdrawal, attempt once. Report any undelivered notice."""
    if client is None or not callable(getattr(client, "send", None)):
        return RevocationNotice(package, False)
    try:
        if getattr(client, "viewer", None) is not None:
            return _warning(package, "owner_required", False)
        if not _attached(client):
            # Stateless adapters have no owner journal and cannot offer durable retries.
            notice = _send(client, package)
            if notice.warning is not None:
                return _warning(package, notice.warning.cause, False)
            return notice
        request = prepared or prepare_revocation(client, package, workspace=workspace)
        entry = request.entry
        if request.lock_busy:
            return _lock_busy_notice(package, owner=request.lock_owner or _LOCK_OWNER)
        if request.conditional_owner is not None:
            entry = store.begin(client, package, request.conditional_owner)
        if entry is None:
            return _warning(package, "journal_unavailable", pending_revocation(client, package))
        return _deliver(client, package, workspace, entry, None)
    except BlockingIOError:
        return _lock_busy_notice(package)
    except Exception as error:  # noqa: BLE001 - owner transport failures must leave the revoke in place
        return _warning(package, type(error).__name__, pending_revocation(client, package))
