"""One owner-approved Hillclimb launch's scoped Shoal grant (SYN-6431).

The pack host gives every backend worker a fixed six-variable environment, so a
paid launch never sees an ambient credential. When the owner approves a
``hillclimb_launch`` card with a USD cap, the host mints a fresh Shoal session
for that one launch: its ceiling is the approved cap, its lifetime is Shoal's
session lifetime (at most an hour), and its budget scope is new, so the run can
spend nothing beyond what the card showed. The token goes to that one backend
spawn as ``SHOAL_API_KEY`` and is never stored.

The host can exchange its explicitly configured SYNTH_API_KEY at the production
Shoal origin. Beta installations can supply a deployment-specific private
parent key file. Neither parent credential reaches the worker.
"""

from __future__ import annotations

import json
import os
import stat
import time
import tomllib
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from urllib import error, request

from .edition import beta_env
from .limits import LIMITS
from .shoal import opener

__all__ = [
    "GRANT_ENV",
    "LaunchGrant",
    "LaunchGrantRefused",
    "issue",
]

# The variable Hillclimb >= 0.2.1 reads its proposer credential from.
GRANT_ENV = "SHOAL_API_KEY"
REFUSAL_CODE = "shoal_grant_missing"
PRODUCTION_SHOAL = "https://shoal.usesynth.ai"
_DEFAULT_DEPLOYMENT = "production"
# Where a synth.run.request.v2 names its Shoal deployment (Hillclimb >= 0.2.1).
_NATIVE_CRAFTAX_PATH = ("affordances", "target", "tasks", "native_craftax")
_MICROS_PER_USD = 1_000_000
_KEY_FILE_BYTES_MAX = LIMITS.launch_grant_key_file_bytes_max
_REQUEST_BYTES_MAX = LIMITS.launch_grant_request_bytes_max
_HTTP_TIMEOUT_SECONDS = LIMITS.launch_grant_http_timeout_seconds
# Shoal sessions live at most an hour (enrollment.py and dev_staging.py check the same bound).
_SESSION_SECONDS_MAX = LIMITS.launch_grant_session_seconds_max
_TOKEN_CHARS_MAX = LIMITS.launch_grant_token_chars_max
_GRANT_NAMESPACE = uuid.UUID("6f1f3c52-5d8e-4b8e-9b0c-6a1f9d2c7e41")


class Cause(StrEnum):
    """Why no scoped grant exists for this launch (the refusal's cause)."""

    PARENT_KEY_ABSENT = "parent_key_absent"
    PARENT_KEY_UNREADABLE = "parent_key_unreadable"
    PARENT_KEY_UNSAFE = "parent_key_unsafe"
    PARENT_KEY_EXPIRED = "parent_key_expired"
    BUDGET_INVALID = "budget_invalid"
    REQUEST_UNREADABLE = "request_unreadable"
    DEPLOYMENT_UNPAIRED = "deployment_unpaired"
    MINT_TRANSPORT = "mint_transport"
    MINT_REFUSED = "mint_refused"
    MINT_UNCONFIRMED = "mint_unconfirmed"


class LaunchGrantRefused(Exception):
    """No scoped grant: a definite refusal before any backend spawn or spend."""

    def __init__(self, cause: Cause, detail: str = ""):
        super().__init__(f"{REFUSAL_CODE}: {cause}" + (f" ({detail})" if detail else ""))
        self.code = REFUSAL_CODE
        self.cause = cause
        self.detail = detail


@dataclass(frozen=True)
class LaunchGrant:
    """A minted session token bound to one approved launch. ``repr`` hides the token."""

    token: str
    ceiling_micros: int
    budget_scope_id: str
    expires_at: float
    origin: str

    def __repr__(self) -> str:
        return (
            f"LaunchGrant(ceiling_micros={self.ceiling_micros}, "
            f"budget_scope_id={self.budget_scope_id!r}, origin={self.origin!r})"
        )

    def environment(self) -> dict[str, str]:
        return {GRANT_ENV: self.token}


@dataclass(frozen=True)
class Reply:
    status: int
    body: dict


class Transport(Protocol):
    def post_json(self, url: str, bearer: str, body: dict) -> Reply: ...


class UrllibTransport:
    def post_json(self, url: str, bearer: str, body: dict) -> Reply:
        sent = request.Request(
            url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Authorization": "Bearer " + bearer, "Content-Type": "application/json"},
        )
        try:
            with opener().open(sent, timeout=_HTTP_TIMEOUT_SECONDS) as reply:
                return Reply(reply.status, _json_object(reply.read(_KEY_FILE_BYTES_MAX)))
        except error.HTTPError as refused:
            return Reply(refused.code, _json_object(refused.read(_KEY_FILE_BYTES_MAX)))


def _json_object(data: bytes) -> dict:
    try:
        value = json.loads(data)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def ceiling_micros(cost_usd_max: object) -> int:
    """The approved card's USD cap in micros; refused unless a positive whole micro amount."""
    if not isinstance(cost_usd_max, str):
        raise LaunchGrantRefused(Cause.BUDGET_INVALID)
    try:
        micros = Decimal(cost_usd_max) * _MICROS_PER_USD
    except InvalidOperation as exc:
        raise LaunchGrantRefused(Cause.BUDGET_INVALID) from exc
    if not micros.is_finite() or micros <= 0 or micros != micros.to_integral_value():
        raise LaunchGrantRefused(Cause.BUDGET_INVALID)
    return int(micros)


def deployment_origin(request_path: Path, request_sha256: str, paired: str) -> str:
    """The Shoal origin the approved request selects (``affordances.target.tasks.native_craftax.shoal``)."""
    try:
        with request_path.open("rb") as file:
            contents = file.read(_REQUEST_BYTES_MAX + 1)
        if len(contents) > _REQUEST_BYTES_MAX or sha256(contents).hexdigest() != request_sha256:
            raise LaunchGrantRefused(Cause.REQUEST_UNREADABLE, "digest")
        document = tomllib.loads(contents.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise LaunchGrantRefused(Cause.REQUEST_UNREADABLE, type(exc).__name__) from exc
    native = document
    for key in _NATIVE_CRAFTAX_PATH:
        native = native.get(key) if isinstance(native, dict) else None
    selected = native.get("shoal", _DEFAULT_DEPLOYMENT) if isinstance(native, dict) else _DEFAULT_DEPLOYMENT
    paired = paired.rstrip("/")
    is_production = paired == PRODUCTION_SHOAL
    if selected != ("production" if is_production else "staging"):
        raise LaunchGrantRefused(Cause.DEPLOYMENT_UNPAIRED, str(selected)[: LIMITS.launch_grant_deployment_chars_max])
    return paired


def _parent_key(path: str | None, now: float) -> str:
    if not path:
        raise LaunchGrantRefused(Cause.PARENT_KEY_ABSENT)
    try:
        fd = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            meta = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(meta.st_mode)
                or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077
                or meta.st_size > _KEY_FILE_BYTES_MAX
            ):
                raise LaunchGrantRefused(Cause.PARENT_KEY_UNSAFE)
            value = json.loads(file.read(_KEY_FILE_BYTES_MAX))
    except (OSError, ValueError) as exc:
        raise LaunchGrantRefused(Cause.PARENT_KEY_UNREADABLE, type(exc).__name__) from exc
    if not isinstance(value, dict) or not isinstance(value.get("api_key"), str) or not value["api_key"]:
        raise LaunchGrantRefused(Cause.PARENT_KEY_UNREADABLE, "api_key")
    expiry = value.get("expires_at")
    if type(expiry) not in (int, float) or expiry <= now:
        raise LaunchGrantRefused(Cause.PARENT_KEY_EXPIRED)
    return value["api_key"]


def issue(
    effect: str,
    cost_usd_max: object,
    request_path: Path,
    request_sha256: str,
    *,
    transport: Transport | None = None,
    clock=time.time,
    parent_key_file: str | None = None,
    paired_origin: str | None = None,
) -> LaunchGrant:
    """Mint the scoped grant for one approved launch, or refuse typed before spend.

    ``request_id`` derives from the approved effect, so a retried delivery of the
    same approval cannot open a second budget.
    """
    micros = ceiling_micros(cost_usd_max)
    if paired_origin is None:
        # The inference origin this host is paired with; production unless a beta switch names another.
        paired_origin = beta_env("SYNTH_CODE_SHOAL_ORIGIN") or PRODUCTION_SHOAL
    origin = deployment_origin(request_path, request_sha256, paired_origin)
    now = clock()
    if parent_key_file is None:
        parent_key_file = beta_env("SYNTH_CODE_SHOAL_PARENT_KEY_FILE")
    if parent_key_file is not None:
        parent = _parent_key(parent_key_file, now)
    elif origin == PRODUCTION_SHOAL and (customer_key := os.getenv("SYNTH_API_KEY")):
        if not customer_key.isascii() or not customer_key.isprintable() or len(customer_key) > _TOKEN_CHARS_MAX:
            raise LaunchGrantRefused(Cause.PARENT_KEY_UNREADABLE)
        parent = customer_key
    else:
        raise LaunchGrantRefused(Cause.PARENT_KEY_ABSENT)
    request_id = uuid.uuid5(_GRANT_NAMESPACE, effect).hex
    try:
        reply = (transport or UrllibTransport()).post_json(
            origin + "/v1/sessions", parent, {"request_id": request_id, "ceiling_micros": micros}
        )
    except (OSError, ValueError) as exc:
        raise LaunchGrantRefused(Cause.MINT_TRANSPORT, type(exc).__name__) from exc
    if reply.status not in (200, 201):
        upstream = reply.body.get("error")
        code = upstream.get("code") if isinstance(upstream, dict) else reply.body.get("code")
        raise LaunchGrantRefused(
            Cause.MINT_REFUSED,
            f"http_{reply.status}"
            + (f":{code}"[: LIMITS.launch_grant_error_code_chars_max] if isinstance(code, str) else ""),
        )
    body = reply.body
    token, scope = body.get("session_token"), body.get("budget_scope_id")
    expiry = _epoch(body.get("expires_at"))
    if (
        not isinstance(token, str)
        or not 0 < len(token) <= _TOKEN_CHARS_MAX
        or not token.isprintable()
        or body.get("ceiling_micros") != micros
        or not isinstance(scope, str)
        or not scope
        or expiry is None
        or not now < expiry <= now + _SESSION_SECONDS_MAX
    ):
        raise LaunchGrantRefused(Cause.MINT_UNCONFIRMED)
    return LaunchGrant(token, micros, scope, expiry, origin)


def _epoch(value: object) -> float | None:
    if type(value) in (int, float):
        return float(value)
    if isinstance(value, str):
        from datetime import datetime

        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        if moment.tzinfo is not None:
            return moment.timestamp()
    return None
