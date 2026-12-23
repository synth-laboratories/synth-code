"""The one folder in which Synth Code keeps this login's packages, memory, servers and settings."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

__all__ = ("HOME_ENV", "synth_home")

HOME_ENV: Final = "SYNTH_CODE_HOME"


def synth_home(environment: Mapping[str, str] = os.environ) -> Path:
    """``SYNTH_CODE_HOME`` moves the whole home, never one reader's view of it. Blank means unset."""
    named = environment.get(HOME_ENV, "").strip()
    return Path(named).expanduser() if named else Path.home() / ".synth-code"
