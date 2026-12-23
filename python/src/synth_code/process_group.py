"""Signals to a process group that Synth Code started."""

from __future__ import annotations

import os
import signal
import sys

__all__ = ("signal_group",)


def signal_group(group: int, number: signal.Signals) -> bool:
    """Send NUMBER to every process of GROUP; False when none is left to receive it."""
    try:
        os.killpg(group, number)
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS answers this for a group whose members all ended and still wait to be collected.
        if sys.platform != "darwin":
            raise
        return False
    return True
