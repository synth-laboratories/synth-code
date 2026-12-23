"""The one state the runtime decides for a source, as the terminal and the Mac panel show it.

`src/surface/source_standing.rs` decides it. Nothing here makes a value more current than the runtime said.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from synth_glyph.widgets.model import Health
from synth_glyph.widgets.primitives import SourceSnapshot

from . import wire
from .source_measurement import local_clock

__all__ = ["Shown", "ShownSnapshot", "Standing"]


class Standing(StrEnum):
    LIVE = "live"
    FINISHED = "finished"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class Shown:
    standing: Standing
    recorded_at: datetime | None = None

    @classmethod
    def decode(cls, body: Mapping[str, Any]) -> Shown | None:
        """From a snapshot reply or a health notice. ``None``: a runtime older than 0.0.7 sends no state."""
        if "standing" not in body:
            return None
        standing = Standing(wire.choice(body, "standing", "source.standing", Standing))
        raw = body["recorded_at"]
        if raw is None:
            return cls(standing)
        if not isinstance(raw, str) or not raw.endswith("Z"):
            raise ValueError("invalid_source_recorded_at")
        return cls(standing, datetime.fromisoformat(raw))

    def health(self, feed: Health) -> Health:
        """What a view draws. A feed's own fault stays beside the state, and a result is drawn whatever the feed does."""
        if self.standing is Standing.FINISHED or feed in (Health.ERROR, Health.IN_DOUBT):
            return feed
        return {
            Standing.LIVE: Health.CONNECTED, Standing.STALE: Health.STALE, Standing.UNAVAILABLE: Health.UNAVAILABLE,
        }[self.standing]

    def superseded(self) -> Shown:
        """A newer live value arrived. The runtime tells its time when it matters, so the old time goes now."""
        return replace(self, recorded_at=None) if self.standing is Standing.LIVE else self

    def disconnected(self) -> Shown:
        """The runtime is out of reach, so nothing is live."""
        return replace(self, standing=Standing.STALE) if self.standing is Standing.LIVE else self

    def recorded(self) -> str | None:
        """`Recorded 3:00:51 PM`, with the day when that is not today."""
        if self.recorded_at is None:
            return None
        return f"Recorded {local_clock(self.recorded_at.astimezone(), datetime.now(UTC).astimezone().date())}"


@dataclass(frozen=True, slots=True)
class ShownSnapshot(SourceSnapshot):
    shown: Shown | None = None
