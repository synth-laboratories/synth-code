"""Offline mode inherited by the native runtime and its adapters."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

__all__ = ("OFFLINE_ENV", "is_offline", "offline_invocation")

OFFLINE_ENV = "SYNTH_CODE_OFFLINE"


def is_offline(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get(OFFLINE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


@contextmanager
def offline_invocation(requested: bool) -> Iterator[bool]:
    """Preserve inherited mode and restore it for embedded CLI callers."""
    if not requested and not is_offline():
        yield False
        return
    prior = os.environ.get(OFFLINE_ENV)
    os.environ[OFFLINE_ENV] = "1"
    try:
        yield True
    finally:
        if prior is None:
            os.environ.pop(OFFLINE_ENV, None)
        else:
            os.environ[OFFLINE_ENV] = prior
