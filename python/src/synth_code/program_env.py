"""The names of the environment that a program of someone else gets: an MCP server, or a plugin's own tests."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final

__all__ = ("BASE_ENV_KEYS", "named_env")

BASE_ENV_KEYS: Final = ("PATH", "HOME", "TMPDIR", "LANG")


def named_env(names: tuple[str, ...] = (), source: Mapping[str, str] | None = None) -> dict[str, str]:
    """`BASE_ENV_KEYS` and NAMES from SOURCE (the process's own when `None`), and nothing else this shell holds."""
    held = os.environ if source is None else source
    return {name: held[name] for name in (*BASE_ENV_KEYS, *names) if name in held}
