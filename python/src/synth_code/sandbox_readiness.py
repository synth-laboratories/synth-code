"""Whether an approved command can run confined on this computer: one row of `synth-code readiness`.

The row asks the same check that a command meets when it starts, so the two cannot disagree.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Final

from . import bubblewrap
from .bubblewrap import SandboxRefused, SandboxUnavailable
from .labels import refusal_words

__all__ = ("sandbox_row",)

_READY: Final = "Command sandbox · Ready"
_GUIDE: Final = "docs/INSTALL.md#commands-on-linux"
_NEXT: Final[Mapping[SandboxUnavailable, str]] = MappingProxyType({
    SandboxUnavailable.BWRAP_MISSING: f"Install the system package `bubblewrap`. See {_GUIDE}.",
    SandboxUnavailable.BWRAP_UNUSABLE: f"Allow unprivileged user namespaces for /usr/bin/bwrap. See {_GUIDE}.",
})


def sandbox_row(platform: str = sys.platform, require: Callable[[], str] = bubblewrap.require) -> str:
    """The row in the words of the other rows: a state, then why and what to do when it is not ready."""
    if platform == "darwin":  # Part of macOS.
        return _READY
    try:
        if platform != "linux":
            raise SandboxRefused(SandboxUnavailable.PLATFORM)
        require()
    except SandboxRefused as refused:
        why = refusal_words(refused.code.value)
        lines = ["Command sandbox · Unavailable", f"  {why[:1].upper()}{why[1:]}. Approved commands are refused."]
        if refused.code in _NEXT:
            lines.append(f"  {_NEXT[refused.code]}")
        return "\n".join(lines)
    return _READY
