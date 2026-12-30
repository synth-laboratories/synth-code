"""A scoped inference grant that lets side agents run without a sign-in (SUB-304).

Actor: the machine's owner installs a grant file. Operation: inference by side agents. Resource:
one organization's balance, up to the grant's ceiling. Authority: the grant, which its issuer
made for one organization, model, ceiling and expiry and can revoke. Core's own calls never use it.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Final, NoReturn

from .limits import LIMITS
from .provider_problem import GrantCode
from .shoal_stream import ShoalError
from .side_model_bindings import SideAgentsPreferenceError, atomic_write_json

FILENAME: Final = "synth-code-side-grant.json"
ENDED_FILENAME: Final = "synth-code-side-grant-ended.json"
_BYTES_MAX: Final = LIMITS.side_grant_file_bytes_max
_TOKEN_MAX: Final = LIMITS.side_grant_token_chars_max
_IDENTIFIER: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_ORIGIN: Final = re.compile(r"https://[a-z0-9.-]{1,253}(?::[0-9]{1,5})?/?")
_TOKEN: Final = re.compile(r"[\x21-\x7e]+")


class GrantRefused(ShoalError):
    """A refusal that names the grant when it is known, and never its token or its path."""

    def __str__(self) -> str:
        return f"{self.code}: {self.detail}"


def _refuse(code: GrantCode, reason: str, *, status: int | None = None) -> NoReturn:
    raise GrantRefused(code.value, status=status, stage="side_grant", detail=reason)


@dataclass(frozen=True, slots=True, kw_only=True)
class SideGrant:
    schema: int
    grant_id: str
    origin: str
    organization: str
    model: str
    scope: str
    spend_ceiling_micros: int
    expires_at: int
    token: str = field(repr=False)


_FIELDS: Final = frozenset(SideGrant.__dataclass_fields__)


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate key")
    return value


def decode(raw: bytes) -> SideGrant:
    try:
        value = json.loads(raw, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        _refuse(GrantCode.INVALID, "not one JSON object")
    return from_wire(value)


def from_wire(value: object) -> SideGrant:
    """The grant in one decoded JSON value: a file, or Core's answer to the request that made it."""
    if type(value) is not dict or value.keys() != _FIELDS:
        _refuse(GrantCode.INVALID, "fields differ from the grant's schema")
    texts = ("grant_id", "origin", "organization", "model", "scope", "token")
    numbers = ("schema", "spend_ceiling_micros", "expires_at")
    if any(type(value[name]) is not str for name in texts) or any(type(value[name]) is not int for name in numbers):
        _refuse(GrantCode.INVALID, "a field has the wrong type")
    grant = SideGrant(**value)
    if not (is_grant_id(grant.grant_id) and is_grant_id(grant.organization)):
        _refuse(GrantCode.INVALID, "grant_id or organization is not an identifier")
    named = f"grant {grant.grant_id}"
    if grant.schema != 1 or grant.scope != "side_agents" or grant.model != "inkling-2-mini":
        _refuse(GrantCode.INVALID, f"{named} is not for side agents on this model")
    if _ORIGIN.fullmatch(grant.origin) is None:
        _refuse(GrantCode.INVALID, f"{named} names no service")
    if grant.spend_ceiling_micros <= 0:
        _refuse(GrantCode.INVALID, f"{named} has no spend ceiling")
    if len(grant.token) > _TOKEN_MAX or _TOKEN.fullmatch(grant.token) is None:
        _refuse(GrantCode.INVALID, f"{named} has an unusable token")
    return grant


def _admit(grant: SideGrant, origin: str) -> SideGrant:
    if grant.origin.rstrip("/") != origin.rstrip("/"):
        # Also in the beta build: an installed grant outlives this run, and later runs use production.
        # The beta build's own grant file setting (`grant.read`) pairs a staging grant with staging.
        made_for, used = grant.origin.rstrip("/"), origin.rstrip("/")
        _refuse(GrantCode.ORIGIN_MISMATCH, f"grant {grant.grant_id} is for {made_for}; this Synth Code uses {used}", status=403)
    if grant.expires_at <= time.time():
        _refuse(GrantCode.EXPIRED, f"grant {grant.grant_id}", status=401)
    return grant


def is_grant_id(value: str) -> bool:
    return _IDENTIFIER.fullmatch(value) is not None


def read(path: Path) -> SideGrant | None:
    """The grant in one private regular file; None only when no such file exists."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        _refuse(GrantCode.UNREADABLE, type(error).__name__)
    with os.fdopen(descriptor, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            _refuse(GrantCode.UNREADABLE, "not a private regular file")
        raw = stream.read(_BYTES_MAX + 1)
    if len(raw) > _BYTES_MAX:
        _refuse(GrantCode.INVALID, "larger than a grant")
    return decode(raw)


def location() -> Path:
    """Beside the sign-in, so everything that hides the sign-in hides the grant."""
    from .account import authority

    return authority().token_path().parent / FILENAME


def current(origin: str) -> SideGrant | None:
    """The installed grant, or None when none is installed. A grant that is there but does not
    hold is a refusal: side agents never move on to the owner's own lease because of it."""
    grant = read(location())
    if grant is None:
        return None
    if (code := _ended(grant)) is not None:
        _refuse(code, f"grant {grant.grant_id}", status=403)
    return _admit(grant, origin)


def holds(origin: str) -> bool:
    """Whether a grant is installed that pays for side agents at ORIGIN now, as far as this Mac knows."""
    try:
        return current(origin) is not None
    except GrantRefused:
        return False


def installed_id() -> str | None:
    """The installed grant's name, also of one that has ended. None without a readable one."""
    try:
        grant = read(location())
    except GrantRefused:
        return None
    return None if grant is None else grant.grant_id


def id_of(token: str) -> str | None:
    """The name of the installed grant if TOKEN is its own. After a replacement during a call it is not."""
    try:
        grant = read(location())
    except GrantRefused:
        return None
    return grant.grant_id if grant is not None and grant.token == token else None


def ended_by_issuer(token: str, code: GrantCode) -> str | None:
    """The words that name the installed grant when the issuer refused its TOKEN, or None.

    The issuer's answer carries only the CODE. It is written down beside the grant, so no later
    work of side agents starts on a grant that is known to have ended."""
    grant_id = id_of(token)
    if grant_id is None:
        return None
    path = location().with_name(ENDED_FILENAME)
    try:
        atomic_write_json(path.parent, path.name, {"grant_id": grant_id, "code": code.value}, prefix="side_grant")
    except (OSError, SideAgentsPreferenceError) as error:  # the refusal itself is what the caller has to see
        print(f"side_grant_end_not_noted cause={type(error).__name__}", file=sys.stderr)
    return f"grant {grant_id}"


def _ended(grant: SideGrant) -> GrantCode | None:
    path = location().with_name(ENDED_FILENAME)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return GrantCode.UNREADABLE
    try:
        noted = json.loads(raw)
        if not isinstance(noted, dict):
            return GrantCode.UNREADABLE
        return GrantCode(noted["code"]) if noted["grant_id"] == grant.grant_id else None
    except (ValueError, KeyError, TypeError):
        return GrantCode.UNREADABLE


def install(source: Path, origin: str, target: Path | None = None) -> SideGrant:
    """Copy a grant that holds now into place; a refused one leaves the installed grant alone."""
    grant = read(source)
    if grant is None:
        _refuse(GrantCode.UNREADABLE, "no such file")
    _admit(grant, origin)
    target = location() if target is None else target
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_json(target.parent, target.name, asdict(grant), prefix="side_grant")
    target.with_name(ENDED_FILENAME).unlink(missing_ok=True)
    return grant
