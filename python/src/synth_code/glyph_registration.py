"""Register a Glyph producer path with the runtime's Glyph bridge (SYN-6431).

Every place a Glyph source enters a run calls :func:`register_glyph_source`; the daemon
op ``glyph.register {stream, path}`` records the path and stream so the ticker follows
the producer file and journals typed ``glyph.event`` facts.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path

from .client import Rejected

OP = "glyph.register"


class Registered(Enum):
    """Outcome of a registration: newly followed, or already followed by this run."""

    NEW = "new"
    ALREADY = "already"


class GlyphRefusal(str, Enum):
    INVALID = "invalid_glyph_registration"
    ALREADY_REGISTERED = "glyph_source_already_registered"
    # The stream is followed at another endpoint: raised, never treated as already followed.
    PATH_CONFLICT = "glyph_source_path_conflict"


def _code(error: Rejected) -> str | None:
    refusal = error.refusal
    return refusal.get("code") if isinstance(refusal, dict) else None


def register_glyph_source(client, stream: str, path: Path) -> Registered:
    """Ask the runtime to follow ``path`` as Glyph stream ``stream`` in ``client.run``.

    A re-attach of a stream this run already follows at the same path is
    :attr:`Registered.ALREADY`; every other refusal, including
    :attr:`GlyphRefusal.PATH_CONFLICT` for another path, is raised unchanged.
    """
    try:
        client.send(OP, stream=stream, path=str(path))
    except Rejected as error:
        if _code(error) == GlyphRefusal.ALREADY_REGISTERED.value:
            return Registered.ALREADY
        raise
    return Registered.NEW


def local_glyph_path(endpoint: str | None) -> Path | None:
    """The local producer path an endpoint names; ``None`` for URLs, references or absence."""
    if endpoint is None or "://" in endpoint or ":" in endpoint.split("/", 1)[0]:
        return None
    return Path(endpoint).expanduser().absolute()
