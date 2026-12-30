"""Public synth.flow.v1 exports require an explicit supported lane on each record."""

from __future__ import annotations

from typing import Final

__all__ = ("COMPUTE_LANES", "LEGACY_COMPUTE_LANE", "LEGACY_REMOTE_LANE", "REMOTE_LANES")

REMOTE_LANES: Final = frozenset({"daytona", "modal"})
COMPUTE_LANES: Final = REMOTE_LANES | {"cloud_swarms", "local_lightweight"}
LEGACY_COMPUTE_LANE: Final[str | None] = None
LEGACY_REMOTE_LANE: Final[str | None] = None
