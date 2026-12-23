"""What a `rex` command started by Synth Code receives from this process, and nothing more.

The names are listed, so a provider key, a sign-in or a setting added later stays here by default.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from enum import StrEnum

__all__ = ["Reach", "rex_environment"]


class Reach(StrEnum):
    """Which inherited Rex selector the command may use. The rest must be named on its command line."""

    NAMED = "named"  # the command line names its server
    SERVER = "server"  # the command goes to the server of the pane this process runs in
    PANE = "pane"

    @classmethod
    def of(cls, server: str | None) -> Reach:
        return cls.SERVER if server is None else cls.NAMED


_NEEDS = frozenset({"HOME", "PATH", "TMPDIR", "USER", "LOGNAME", "LANG", "TERM", "SHELL"})
_NEEDS_PREFIXES = ("LC_", "XDG_")
# Where Rex keeps its own files. Its other variables describe the pane that started us.
_REX_FOLDERS = frozenset({"REX_CONFIG", "REX_HOME", "REX_RUNTIME_DIR"})
_SELECTORS = {
    Reach.NAMED: frozenset(),
    Reach.SERVER: frozenset({"REX_SERVER"}),
    Reach.PANE: frozenset({"REX_SERVER", "REX_BLOCK", "REX_SESSION", "REX_CLIENT"}),
}


def rex_environment(source: Mapping[str, str] | None = None, *, reach: Reach = Reach.SERVER) -> dict[str, str]:
    """SOURCE (this process by default) reduced to what the Rex command line needs."""
    allowed = _NEEDS | _REX_FOLDERS | _SELECTORS[reach]
    given = os.environ if source is None else source
    return {name: value for name, value in given.items() if name in allowed or name.startswith(_NEEDS_PREFIXES)}
