"""What the panel server hands to the launcher of an approved panel program.

The card names the environment; the values (the panel's one-time secret, its socket and its frame
file) stay here, in one private file for each proposal. Without that file nothing starts: it goes
away when the panel is retired, when its server stops, and when the proposal expires.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from .limits import LIMITS
from .script_sandbox import Surface

__all__ = ("PANEL_CONNECTED", "PANEL_SOCKET", "Handoff", "HandoffCode", "HandoffRefused", "handoff_path", "now_ms", "read", "withdraw", "write")

_FOLDER = "panel-launches"
_FIELDS = frozenset({"digest", "expires_ms", "environment", "socket", "frame", "port"})


class HandoffCode(StrEnum):
    WITHDRAWN = "panel_proposal_withdrawn"
    EXPIRED = "panel_proposal_expired"
    CHANGED = "panel_proposal_changed"
    INVALID = "panel_proposal_invalid"


class HandoffRefused(ValueError):
    def __init__(self, code: HandoffCode, cause: str) -> None:
        super().__init__(f"{code.value}: {cause}")
        self.code = code
        self.cause = cause


# Where a panel's program finds its panel: a path to connect to, or, for an approved program on Linux, its
# standard input, which is connected already.
PANEL_SOCKET: Final = "SYNTH_PANEL_MUX_SOCK"
PANEL_CONNECTED: Final = "fd:0"


@dataclass(frozen=True, slots=True)
class Handoff:
    digest: str
    expires_ms: int
    environment: dict[str, str]
    surface: Surface


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def handoff_path(state: Path, effect: str) -> Path:
    if not effect or not all(character.isalnum() or character == "-" for character in effect):
        raise HandoffRefused(HandoffCode.INVALID, "effect")
    return state / _FOLDER / f"{effect}.json"


def write(state: Path, effect: str, handoff: Handoff) -> None:
    path = handoff_path(state, effect)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path.parent, 0o700)
    surface = handoff.surface
    encoded = json.dumps({
        "digest": handoff.digest, "expires_ms": handoff.expires_ms, "environment": handoff.environment,
        "socket": None if surface.socket is None else str(surface.socket),
        "frame": None if surface.frame is None else str(surface.frame), "port": surface.port,
    }).encode()
    partial = path.with_suffix(".partial")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(encoded)
    partial.replace(path)


def withdraw(state: Path, effect: str) -> None:
    """An approval that comes later starts nothing."""
    handoff_path(state, effect).unlink(missing_ok=True)


def _path(value: object, field: str) -> Path | None:
    if value is None:
        return None
    if isinstance(value, str) and value.startswith("/") and "\0" not in value:
        return Path(value)
    raise HandoffRefused(HandoffCode.INVALID, field)


def read(state: Path, effect: str, digest: str) -> Handoff:
    """The handoff of the approved card with DIGEST. Raises HandoffRefused."""
    path = handoff_path(state, effect)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as error:
        raise HandoffRefused(HandoffCode.WITHDRAWN, "handoff_missing") from error
    with os.fdopen(descriptor, "rb") as stream:
        raw = stream.read(LIMITS.panel_request_frame_bytes_max + 1)
    try:
        body = json.loads(raw)
    except ValueError as error:
        raise HandoffRefused(HandoffCode.INVALID, "json") from error
    if len(raw) > LIMITS.panel_request_frame_bytes_max or not isinstance(body, dict) or set(body) != _FIELDS:
        raise HandoffRefused(HandoffCode.INVALID, "fields")
    environment, expires, port = body["environment"], body["expires_ms"], body["port"]
    if not isinstance(environment, dict) or not all(isinstance(value, str) for value in environment.values()):
        raise HandoffRefused(HandoffCode.INVALID, "environment")
    if type(expires) is not int or not (port is None or (type(port) is int and 0 < port < 1 << 16)):
        raise HandoffRefused(HandoffCode.INVALID, "numbers")
    if body["digest"] != digest:
        raise HandoffRefused(HandoffCode.CHANGED, "digest")
    if now_ms() >= expires:
        raise HandoffRefused(HandoffCode.EXPIRED, "expires_ms")
    return Handoff(digest, expires, environment,
                   Surface(_path(body["socket"], "socket"), _path(body["frame"], "frame"), port))
