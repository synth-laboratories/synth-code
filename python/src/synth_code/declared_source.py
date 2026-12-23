"""Registered sources that no loaded pack renders: shown through their declared views (SYN-6462).

``panel_update`` (src/agent_tools/panel.rs) admits a mount on any registered source whose registration declares the
view, whatever its plugin. The plugin host renders only sources a bundled pack declares, so such a panel drew
``[unavailable] Source missing`` although the source was registered and fed. This module keeps the runtime's
contract on the terminal side: a registered source without a pack is a :class:`DeclaredSource`, and a mount of one of
its declared views renders the source's latest data as plain metrics:

- the latest ``source.fact`` payload's scalar fields, and
- the Glyph bridge's folded metrics (``glyph.event`` kind ``metric``) for a stream of the same id, which is how
  ``panel::read_source`` reads that source's progress.

A ``glyph.event`` of kind ``source.stalled`` marks the source stale; ``source.ended`` marks it ended (stale too: no
more data will come). No pack-specific rendering happens here.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .answer_clock import AnswerClock
from .limits import LIMITS
from .paused_measurement import registration_digest
from .source_measurement import SourceMeasurement
from .source_standing import Shown, ShownSnapshot
from .views import Health, SourceSnapshot
from .views.engine import AFTER_ANSWER
from .views.primitives import Metric, Metrics

_METRICS_MAX = LIMITS.plugin_host_declared_metrics_max
_LABEL_CHARS_MAX = LIMITS.plugin_host_identity_chars_max

# Glyph bridge kinds (src/glyph_bridge) this fold reads; every other glyph.event kind leaves the source unchanged.
GLYPH_METRIC = "metric"
GLYPH_STALLED = "source.stalled"
GLYPH_ENDED = "source.ended"


def _scalar(value: object) -> bool:
    return isinstance(value, (int, float, str)) and not isinstance(value, bool)


@dataclass(frozen=True, slots=True)
class DeclaredSnapshot(ShownSnapshot):
    facts: dict = field(default_factory=dict)


@dataclass(slots=True)
class DeclaredSource:
    """One registered source no pack renders; ``views`` are the view ids its registration declares."""

    views: frozenset[str]
    sequence: int = 0
    health: Health = Health.CONNECTED
    metrics: dict[str, Any] = field(default_factory=dict)
    omitted: set[str] = field(default_factory=set)
    facts: dict = field(default_factory=dict)
    fact_sequence: int = 0
    journal_backed: bool = False
    measurement_health: Health = Health.UNAVAILABLE
    measurement_health_revision: tuple[int, int] = (0, 0)
    registration_sha256: str | None = None
    shown: Shown | None = None

    @classmethod
    def from_registration(cls, payload: dict[str, Any]) -> DeclaredSource | None:
        """``None`` when the registration declares no view: nothing could ever be mounted on it."""
        views = payload.get("views")
        if not isinstance(views, list):
            return None
        declared = frozenset(view for view in views if isinstance(view, str) and view)
        return cls(
            declared, journal_backed=payload.get("transport") == "journal",
            registration_sha256=registration_digest(payload),
        ) if declared else None

    def _put(self, name: object, value: object) -> None:
        if not isinstance(name, str) or not name or not _scalar(value):
            return
        label = name[:_LABEL_CHARS_MAX]
        if label not in self.metrics and len(self.metrics) >= _METRICS_MAX:
            # drop_flagged: the first names keep their rows; the snapshot counts the rest.
            if len(self.omitted) < _METRICS_MAX:
                self.omitted.add(label)
            return
        self.metrics[label] = value

    def fact(self, payload: object, sequence: int, kind: str = "state") -> None:
        """A journaled ``source.fact``: its scalar fields (one level of nesting) become rows."""
        if not isinstance(payload, dict) or sequence <= self.fact_sequence:
            return
        for key, value in payload.items():
            if kind == "state" and key == "measurement":
                continue
            if isinstance(value, dict):
                for inner, item in value.items():
                    self._put(key if inner == "value" else f"{key}.{inner}", item)
            else:
                self._put(key, value)
        self.facts[kind] = payload
        self.fact_sequence = sequence
        self.sequence = max(sequence, self.sequence)
        self.health = Health.CONNECTED
        if self.shown is not None:
            self.shown = self.shown.superseded()

    def glyph(self, payload: dict[str, Any], sequence: int) -> None:
        """One Glyph bridge fact for the stream of this source's id."""
        kind = payload.get("kind")
        if kind == GLYPH_METRIC:
            ids, values = payload.get("ids"), payload.get("values")
            if isinstance(ids, dict) and isinstance(values, dict):
                self._put(ids.get("name"), values.get("last"))
                self.health = Health.CONNECTED
        elif kind in (GLYPH_STALLED, GLYPH_ENDED):
            self.health = Health.STALE
        else:
            return
        self.sequence = max(self.sequence + 1, sequence)

    def snapshot(self, answers: AnswerClock | None = None) -> SourceSnapshot:
        """Rows in first-seen order; no data yet is the engine's own ``No data`` row."""
        state = self.facts.get("state", {})
        if "measurement" in state:
            return self._measurement_snapshot(state["measurement"], answers or AnswerClock())
        items = tuple(Metric(label, value) for label, value in self.metrics.items())
        if self.omitted:
            items += (Metric("metrics omitted", len(self.omitted)),)
        health = self.health
        if self.shown is not None and self.facts and health is Health.CONNECTED:
            health = self.shown.health(self.measurement_health)
        return DeclaredSnapshot(
            self.sequence, Metrics(items) if items else None, health, self.shown, dict(self.facts),
        )

    def source_health(self, health: Health, generation: int, revision: int, shown: Shown | None) -> None:
        incoming = (generation, revision)
        if incoming > self.measurement_health_revision:
            self.measurement_health_revision = incoming
            self.measurement_health = health
            self.shown = shown

    def _measurement_snapshot(self, raw: object, answers: AnswerClock) -> DeclaredSnapshot:
        try:
            measurement = SourceMeasurement.from_fact(raw)
        except ValueError:
            return DeclaredSnapshot(self.sequence, None, Health.ERROR, None, dict(self.facts))
        health = self.health if self.journal_backed else self.measurement_health
        if self.shown is not None:
            health = self.shown.health(health)
        now_ms = time.time_ns() // 1_000_000
        fresh = measurement.is_fresh(connected=health is Health.CONNECTED, now_ms=now_ms)
        if health is Health.UNAVAILABLE:
            health = Health.STALE
        if not fresh and health is Health.CONNECTED:
            health = Health.STALE
        value_label = "Value · Fresh" if fresh else "Last value"
        # Local clock time, not the raw UTC ISO stamp (qft39 side pane).
        source_time = measurement.local_source_time(now_ms=now_ms)
        if source_time and answers.precedes(measurement.source_time_ms):
            source_time += AFTER_ANSWER
        cursor = str(measurement.source_cursor)
        # A one-line card shows two metrics. A stale value says when it was measured there
        # too (qha19: `View out of date · Queue · Last value 7 · Source cursor 42` had no time).
        # The fresh card names its source time the same way (qib19: it had none).
        items = (
            Metric(f"{measurement.project} · {value_label}", measurement.value),
            Metric("Source cursor", f"{cursor} · Source time {source_time}" if source_time else cursor),
        )
        # The card already says when it was measured, so the badge names no second time.
        return DeclaredSnapshot(self.sequence, Metrics(items), health, None, dict(self.facts))
