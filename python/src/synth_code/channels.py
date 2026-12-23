"""Which channel a feature ships in, and whether this organization may use it now.

Alpha is for hosted features only. It is closed until a Synth admin approves the organization in
Core. Beta and Standard need no approval and never ask Core. ``require`` is the check where an
action runs: it reads Core again each time, and anything but a current approval refuses.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from synth_code_plugins._sdk.backend_process import BackendRefused

from .limits import LIMITS

__all__ = [
    "FEATURES", "SCHEMA", "Access", "AccessBook", "AccessCause", "AccessReader", "AccessState", "Channel", "Feature",
    "Target", "decode_access", "feature_of", "require",
]

SCHEMA = "synth.alpha-access.v1"
_ORGANIZATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_REQUEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_KEYS = frozenset({
    "schema", "organization_id", "feature", "state", "grant_revision", "policy_revision", "request_id", "expires_at",
})
_SHOWN_SECONDS = LIMITS.alpha_access_shown_seconds
_WAIT_SECONDS = LIMITS.alpha_access_wait_seconds


class Channel(StrEnum):
    ALPHA = "alpha"
    BETA = "beta"
    STANDARD = "standard"


class Target(StrEnum):
    CLOUD = "cloud"
    LOCAL = "local"


class AccessState(StrEnum):
    OPEN = "open"
    LOCKED = "locked"
    REQUESTED = "requested"
    APPROVED = "approved"
    REVOKED = "revoked"
    # Core did not answer, or answered something else. It is not a locked organization.
    UNVERIFIED = "unverified"

    @property
    def label(self) -> str:
        return {
            AccessState.OPEN: "Open", AccessState.LOCKED: "Locked", AccessState.REQUESTED: "Requested",
            AccessState.APPROVED: "Approved", AccessState.REVOKED: "Revoked", AccessState.UNVERIFIED: "Not checked",
        }[self]


class AccessCause(StrEnum):
    SIGNED_OUT = "alpha_sign_in_required"
    LOCKED = "alpha_locked"
    REQUESTED = "alpha_approval_pending"
    REVOKED = "alpha_revoked"
    EXPIRED = "alpha_expired"
    UNREACHABLE = "alpha_policy_unreachable"
    NOT_OFFERED = "alpha_policy_not_offered"
    REFUSED = "alpha_policy_refused"
    REPLY_INVALID = "alpha_policy_reply_invalid"
    WRONG_ORGANIZATION = "alpha_policy_wrong_organization"
    NOT_READ = "alpha_policy_not_read"


@dataclass(frozen=True, slots=True)
class Feature:
    id: str
    title: str
    channel: Channel
    target: Target

    def __post_init__(self) -> None:
        if self.channel is Channel.ALPHA and self.target is not Target.CLOUD:
            raise ValueError(f"alpha_is_cloud_only: {self.id}")


FEATURES: Mapping[str, Feature] = {
    feature.id: feature
    for feature in (
        Feature("hillclimb", "Hillclimb", Channel.BETA, Target.LOCAL),
        Feature("local-index", "Local Index", Channel.BETA, Target.LOCAL),
        Feature("docker", "Docker", Channel.BETA, Target.LOCAL),
    )
}


def feature_of(feature_id: str) -> Feature | None:
    """The experimental feature with this id, or None for a standard plugin."""
    return FEATURES.get(feature_id)


@dataclass(frozen=True, slots=True)
class Access:
    state: AccessState
    cause: AccessCause | None = None
    organization_id: str | None = None
    grant_revision: int | None = None
    policy_revision: int | None = None

    @property
    def allowed(self) -> bool:
        return self.state in (AccessState.OPEN, AccessState.APPROVED)

    def wire(self) -> dict[str, object]:
        return {
            "state": self.state.value, "label": self.state.label,
            "cause": None if self.cause is None else self.cause.value,
            "organization_id": self.organization_id, "grant_revision": self.grant_revision,
            "policy_revision": self.policy_revision,
        }


class AccessReader(Protocol):
    def read(self, feature: Feature) -> Access: ...

    def request(self, feature: Feature) -> Access: ...


def _unverified(cause: AccessCause) -> Access:
    return Access(AccessState.UNVERIFIED, cause)


def _revision(value: object) -> bool:
    return type(value) is int and value > 0


def decode_access(body: object, feature: Feature, organization_id: str, now: datetime) -> Access:
    """Read Core's answer for one feature and the signed-in organization. Anything odd is unverified."""
    if not isinstance(body, Mapping) or set(body) != _KEYS or body["schema"] != SCHEMA:
        return _unverified(AccessCause.REPLY_INVALID)
    if body["organization_id"] != organization_id or body["feature"] != feature.id:
        return _unverified(AccessCause.WRONG_ORGANIZATION)
    grant, policy, request, expires = (
        body["grant_revision"], body["policy_revision"], body["request_id"], body["expires_at"],
    )
    try:
        state = AccessState(str(body["state"]))
        expiry = None if expires is None else datetime.fromisoformat(str(expires))
    except ValueError:
        return _unverified(AccessCause.REPLY_INVALID)
    if (
        _ORGANIZATION.fullmatch(organization_id) is None or state in (AccessState.OPEN, AccessState.UNVERIFIED)
        or not _revision(policy) or (expiry is not None and expiry.tzinfo is None)
        or (state is AccessState.APPROVED) != _revision(grant)
        or (state is AccessState.REQUESTED) != (isinstance(request, str) and _REQUEST.fullmatch(request) is not None)
    ):
        return _unverified(AccessCause.REPLY_INVALID)
    if state is AccessState.APPROVED and expiry is not None and expiry <= now:
        return Access(AccessState.LOCKED, AccessCause.EXPIRED, organization_id, None, policy)
    cause = {
        AccessState.LOCKED: AccessCause.LOCKED, AccessState.REQUESTED: AccessCause.REQUESTED,
        AccessState.REVOKED: AccessCause.REVOKED, AccessState.APPROVED: None,
    }[state]
    return Access(state, cause, organization_id, grant if state is AccessState.APPROVED else None, policy)


def require(feature_id: str, reader: AccessReader, stage: str, *, grant_revision: int | None = None) -> Access:
    """Refuse unless the feature may run now. GRANT_REVISION is the approval an owner's card was made under."""
    feature = FEATURES[feature_id]
    if feature.channel is not Channel.ALPHA:
        return Access(AccessState.OPEN)
    access = reader.read(feature)
    if not access.allowed:
        cause = AccessCause.NOT_READ if access.cause is None else access.cause
        raise BackendRefused(cause.value, stage, feature.id)
    if grant_revision is not None and access.grant_revision != grant_revision:
        raise BackendRefused("alpha_grant_changed", stage, feature.id)
    return access


class AccessBook:
    """What the lists show. It may be a few seconds old, so nothing runs on its word."""

    def __init__(self, reader: AccessReader | None, clock: Callable[[], float] = time.monotonic) -> None:
        self._reader, self._clock = reader, clock
        self._read: dict[str, tuple[float, Access]] = {}
        self._reading: threading.Thread | None = None

    def require(self, feature_id: str, stage: str) -> None:
        """The live check before a locked feature is switched on. What the screen showed does not count."""
        feature = FEATURES.get(feature_id)
        if feature is None or feature.channel is not Channel.ALPHA:
            return
        if self._reader is None:
            raise BackendRefused(AccessCause.NOT_READ.value, stage, feature_id)
        require(feature_id, self._reader, stage)

    def refresh(self) -> None:
        """Ask Core about each Alpha feature last read some time ago. The screen waits only briefly."""
        reader = self._reader
        due = [
            feature for feature in FEATURES.values() if feature.channel is Channel.ALPHA
            and ((last := self._read.get(feature.id)) is None or self._clock() - last[0] >= _SHOWN_SECONDS)
        ]
        if reader is None or not due or (self._reading is not None and self._reading.is_alive()):
            return

        def read() -> None:
            for feature in due:
                self._read[feature.id] = (self._clock(), reader.read(feature))

        self._reading = threading.Thread(target=read, name="alpha-access", daemon=True)
        self._reading.start()
        self._reading.join(_WAIT_SECONDS)

    def request(self, feature_id: str) -> Access:
        feature = FEATURES.get(feature_id)
        if feature is None or feature.channel is not Channel.ALPHA:
            raise BackendRefused("alpha_request_not_needed", "request", feature_id)
        if self._reader is None:
            raise BackendRefused(AccessCause.NOT_READ.value, "request", feature_id)
        access = self._reader.request(feature)
        self._read[feature.id] = (self._clock(), access)
        return access

    def shown(self, feature_id: str) -> tuple[Channel, Access]:
        feature = FEATURES.get(feature_id)
        if feature is None:
            return Channel.STANDARD, Access(AccessState.OPEN)
        if feature.channel is not Channel.ALPHA:
            return feature.channel, Access(AccessState.OPEN)
        last = self._read.get(feature_id)
        return Channel.ALPHA, _unverified(AccessCause.NOT_READ) if last is None else last[1]


def utc_now() -> datetime:
    return datetime.now(UTC)
