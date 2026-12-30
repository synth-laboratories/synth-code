"""Translate bounded gateway surface projections into the shared view engine."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from . import downloaded_extensions, wire
from .answer_clock import AnswerClock
from .job_surface import JOB_PACKS, project_job
from .job_tray import TERMINAL
from .limits import LIMITS
from .paused_measurement import (
    PausedMeasurements,
    owner_removed_panel,
    paused_row_text,
    removed_row_text,
    resumed_row_text,
)
from .source_measurement import SourceMeasurement
from .source_standing import Shown, ShownSnapshot
from .transcript_rows import RowOverlay
from .view import fit_cells
from .views import (
    Cursor,
    CursorBinding,
    Density,
    Extent,
    Health,
    Layout,
    RenderContext,
    RenderedSlot,
    Slot,
    SourceSnapshot,
    Style,
    StyledLine,
    Tiling,
    ViewEngine,
    ViewFrame,
    ViewMount,
)
from .views.engine import BADGE_JOIN, STALE_BADGE
from .views.primitives import Payload, render_content

if TYPE_CHECKING:
    from synth_code_plugins._sdk.contracts import JsonObject
    from synth_code_plugins._sdk.pack import Pack
    from synth_code_plugins._sdk.schemas import SchemaCatalog
    from synth_code_plugins._sdk.tools import PackLoadError

    from .declared_source import DeclaredSource


def bundled_packs(*, include: Collection[str], failed: list[PackLoadError]) -> dict[str, Pack]:
    """Keep pack loading and its typed failures behind an actual registration."""
    from synth_code_plugins._sdk.tools import packs

    return packs(include=include, failed=failed)


_STALE_LEAD = STALE_BADGE + BADGE_JOIN

# The native layout bounds mounts and authored pins independently of receipt pins.
_MAX_SOURCES = LIMITS.plugin_host_sources_max
_MAX_PINS = LIMITS.plugin_host_pins_max
_MAX_RECEIPT_PINS = LIMITS.plugin_host_receipt_pins_max
_MAX_PACKS = LIMITS.plugin_host_packs_max
_MAX_ACTIVITY_GROUPS = LIMITS.plugin_host_activity_groups_max
_LOG_TAIL_BYTES = LIMITS.plugin_host_log_tail_bytes
_LOG_LINES = LIMITS.plugin_host_log_lines
_WORKSPACE_SCORE_SOURCE = "native-workspace-scores"


@dataclass(frozen=True, slots=True)
class SourceRefused:
    """Typed refusal: the host is at plugin_host_sources_max and every source is bound to a mount or pin."""

    source: str
    code: str = "plugin_host_sources_max"
    maximum: int = _MAX_SOURCES


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("Expected a surface object")
    return value


def _identity(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= LIMITS.plugin_host_identity_chars_max:
        raise ValueError("Invalid surface identity")
    return value


def _tool_identity(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value.encode()) <= LIMITS.plugin_host_tool_identity_bytes_max:
        raise ValueError("Invalid tool pin identity")
    return value


def _sequence(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid surface sequence")
    return value


def _opt_generation(mapping: Mapping[str, Any]) -> int | None:
    value = mapping.get("generation")
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise ValueError("Invalid surface generation")
    return value


def _opt_health_revision(mapping: Mapping[str, Any]) -> int | None:
    value = mapping.get("health_revision")
    if value is None:
        return None
    return _sequence(value)


_LIVE_TELEMETRY_KEYS = frozenset({"logs", "source_health", "last_read_age_s", "conflict"})
_TERMINAL_STATUSES = TERMINAL | frozenset({"completed", "cancelled", "interrupted"})


def _binding(value: object) -> CursorBinding | None:
    return (
        None if value is None else CursorBinding(_identity(_object(value)["channel"]))
    )


@dataclass(slots=True)
class Source:
    pack: Pack
    catalog: SchemaCatalog
    schema: str
    max_payload_bytes: int
    sequence: int = 0
    fact_sequence: int = 0
    publisher_generation: int = 1
    health_generation: int = 0
    health_revision: int | None = None
    health: Health = Health.UNAVAILABLE
    shown: Shown | None = None
    fact: JsonObject = field(default_factory=dict)
    live: JsonObject = field(default_factory=dict)
    revision: int | None = None
    tail: str = ""
    tail_truncated: bool = False
    next_offset: int = 0
    progress_high_water: int | None = None
    progress_mismatch: bool = False
    # The earliest journal seq that names this source: its registration, else its first fact seen.
    # A reattached client registers sources in id order (06B qna27), so launch order reads this.
    first_sequence: int | None = None

    def noted(self, sequence: int) -> None:
        if sequence > 0 and (self.first_sequence is None or sequence < self.first_sequence):
            self.first_sequence = sequence

    def validate(self, identity: str, payload: object) -> JsonObject:
        data = _object(payload)
        self.catalog.encode(self.schema, identity, data, self.max_payload_bytes)
        return data

    def retain(self, value: str, offset: int) -> None:
        encoded = value.encode("utf-8")
        self.tail_truncated = len(encoded) > _LOG_TAIL_BYTES
        self.tail = encoded[-_LOG_TAIL_BYTES:].decode("utf-8", "ignore")
        self.next_offset = offset

    def advance_generation(self, generation: int) -> None:
        """Reset transient per-stream high-water marks when a replacement publisher claims a new generation."""
        self.publisher_generation = generation
        self.health_generation = generation
        self.health_revision = None
        self.live = {}
        self.revision = None
        self.tail = ""
        self.tail_truncated = False
        self.next_offset = 0
        self.progress_high_water = None
        self.progress_mismatch = False

    def apply_health(
        self,
        generation: int,
        health_revision: int | None,
        feed: Health,
        *,
        shown: Shown | None = None,
        stream_revision: int | None = None,
        allow_equal: bool = True,
    ) -> bool:
        """Order health updates by `(generation, health_revision)` independently of stream revisions."""
        if generation < self.publisher_generation or generation < self.health_generation:
            return False
        if health_revision is not None:
            known = self.health_revision if generation == self.health_generation else None
            if known is not None and (health_revision < known or (not allow_equal and health_revision == known)):
                return False
            self.health_generation = generation
            self.health_revision = health_revision
            return self._show(feed, shown)
        if (
            generation == self.publisher_generation
            and stream_revision is not None
            and self.revision is not None
            and stream_revision < self.revision
        ):
            return False
        if generation == self.health_generation and self.health_revision is not None:
            return False
        self.health_generation = generation
        return self._show(feed, shown)

    def _show(self, feed: Health, shown: Shown | None) -> bool:
        before = (self.health, self.shown)
        self.health, self.shown = feed if shown is None else shown.health(feed), shown
        return (self.health, self.shown) != before

    def apply_fact(self, payload: JsonObject, sequence: int) -> None:
        """Install an authoritative durable state fact and rebase job progress when sequence advances."""
        advances = sequence > self.fact_sequence
        if advances and self.shown is not None:
            self.shown = self.shown.superseded()
        self.noted(sequence)
        self.fact = payload
        self.fact_sequence = sequence
        if not advances or self.pack.manifest.id not in JOB_PACKS:
            return
        observed_seq = self.live.get("observed_fact_seq")
        if type(observed_seq) is int and observed_seq > sequence:
            return
        counter = "ended" if self.pack.manifest.id == "glyph" else "completed"
        fact_count = payload.get(counter)
        count_corrected = False
        if type(fact_count) is int:
            count_corrected = (
                self.progress_high_water is not None and fact_count < self.progress_high_water
            )
            self.progress_high_water = fact_count
        status_corrected = (
            self.live.get("status") in _TERMINAL_STATUSES
            and payload.get("status") not in _TERMINAL_STATUSES
        )
        if count_corrected or status_corrected:
            self.live = {
                key: value for key, value in self.live.items() if key in _LIVE_TELEMETRY_KEYS
            }
            self.progress_mismatch = False

    def reset_live(self) -> None:
        self.health = Health.STALE if self.fact else Health.UNAVAILABLE
        self.shown = None if self.shown is None else self.shown.disconnected()
        self.health_generation = 0
        self.health_revision = None
        self.live = {}
        self.revision = None
        self.tail = ""
        self.tail_truncated = False
        self.next_offset = 0

    def snapshot(self) -> SourceSnapshot:
        live = self.live
        observed_seq = live.get("observed_fact_seq")
        if (
            self.fact
            and self.fact_sequence > 0
            and type(observed_seq) is int
            and observed_seq < self.fact_sequence
        ):
            live = {key: value for key, value in live.items() if key in _LIVE_TELEMETRY_KEYS}
        if self.tail:
            live = live | {"logs": self.log_rows()}
        return ShownSnapshot(
            self.sequence, Payload(self.pack.manifest.id, self.fact, live), self.health, self.shown
        )

    def log_rows(self) -> list[str]:
        """Newest plugin_host_log_lines lines; a cut shows as a leading omitted row, never silently."""
        lines = self.tail.splitlines()
        kept = lines[-_LOG_LINES:]
        omitted = len(lines) - len(kept)
        if not (omitted or self.tail_truncated):
            return kept
        earlier = f"{omitted} earlier lines" if omitted else "earlier output"
        cut = f", output over {_LOG_TAIL_BYTES} bytes" if self.tail_truncated else ""
        return [f"… {earlier} omitted{cut}", *kept]


@dataclass(frozen=True, slots=True)
class PinPositions:
    """Map rows through the inline pills inserted after visible tool anchors."""

    inserted: tuple[tuple[int, int], ...] = ()

    def base_row(self, visible_row: int) -> tuple[int, int]:
        shift = 0
        for anchor, count in self.inserted:
            if visible_row <= anchor + shift:
                break
            if visible_row <= anchor + shift + count:
                return anchor, visible_row - anchor - shift
            shift += count
        return visible_row - shift, 0

    def visible_row(self, base_row: int, pill: int = 0) -> int:
        shift = 0
        for anchor, count in self.inserted:
            if anchor == base_row:
                return base_row + shift + min(pill, count)
            if anchor > base_row:
                break
            shift += count
        return base_row + shift


class SurfaceHost:
    """Consumes subscriptions without querying the journal or owning any layout state."""

    def __init__(
        self, packs: Iterable[Pack] | None = None, *, run: str | None = None
    ) -> None:
        self.run = run
        self._history_pills: dict[tuple[str, str, str, str], tuple[str, str]] = {}
        self.failures: list[PackLoadError] = []
        self.receipt_pins_evicted = 0
        self.sources_refused = 0
        self.last_refused: SourceRefused | None = None
        # Keep the startup inventory bound. Only the first source needs the SDK,
        # its reviewed download catalog and distribution entry points.
        self._downloaded = downloaded_extensions.names("pack") if packs is None else ()
        self._unloaded: set[str] | None = None if packs is None else set()
        self.packs: dict[str, Pack] = {}
        for pack in packs or ():
            if len(self.packs) < _MAX_PACKS:
                self.packs[pack.manifest.id] = pack
                continue
            self._pack_limit_failure(pack.manifest.id)
        self._renderers = {
            view.id: self._render(pack, view.id)
            for pack in self.packs.values()
            for view in pack.manifest.views
        }
        self.engine = ViewEngine(self._renderers)
        self.sources: dict[str, Source] = {}
        # Registered sources no loaded pack renders; mounts of their declared views still render (SYN-6462).
        self.declared: dict[str, DeclaredSource] = {}
        self.answers = AnswerClock()
        self.layout = Layout(0, Tiling.BALANCED, ())
        self.mount_ids: dict[str, ViewMount] = {}
        self.stalled_panels: set[str] = set()
        # Panels whose checks the owner removed (journal facts); they stay mounted but read Removed.
        self.removed_panels: set[str] = set()
        # Each paused panel's last committed measurement: after Resume it shows until the next tick.
        self._paused_last: dict[str, SourceMeasurement] = {}
        self.focus: str | None = None
        # Attention rank per mount id: the render that last saw its state change. Equal ranks keep
        # registration order; ranks move only when a panel's state does, so the band never flickers.
        self._attention: dict[str, tuple[tuple[object, ...], int]] = {}
        self._attention_clock = 0
        self.approval_pending = False
        self.pins: tuple[tuple[str | None, str, str, str], ...] = ()
        self._receipt_pins: dict[tuple[str, str], tuple[str, str, str, str]] = {}
        self.generation = 0
        self.activity_groups: tuple[dict[str, Any], ...] = ()

    @staticmethod
    def _render(pack: Pack, view_id: str):
        def render(content: Payload, context: RenderContext):
            if content.plugin != pack.manifest.id:
                raise ValueError("Mounted view belongs to a different pack")
            if pack.responsive is not None:
                return pack.responsive(view_id, content.fact, content.live, context)
            widget = pack.present(view_id, content.fact, content.live, context.selected_key)
            return render_content(widget, context)

        return render

    def set_layout(self, value: object) -> None:
        """Decode the whole layout first, then apply it: a fault leaves state unchanged."""
        state = _object(value)
        revision = _sequence(state["revision"])
        if revision < self.layout.revision:
            return
        layout = _object(state["layout"])
        mounts: dict[str, ViewMount] = {}
        # No cut here: Layout (views/model.py) refuses more than plugin_host_mounts_max.
        for index, raw in enumerate(layout["mounts"]):
            mount = _object(raw)
            at = f"layout.mounts.{index}"
            mounts[_identity(mount["id"])] = ViewMount(
                _identity(mount["view_id"]),
                _identity(mount["source_id"]),
                Slot(wire.choice(mount, "slot", f"{at}.slot", Slot)),
                Density(wire.choice(mount, "density", f"{at}.density", Density)),
                consumes=_binding(mount.get("consumes")),
                emits=_binding(mount.get("emits")),
                review_criterion=mount.get("review_criterion"),
                review_checks=mount.get("review_checks"),
                full_rows=wire.opt_integer(mount, "full_rows", f"{at}.full_rows", low=1),
                comparison=mount.get("comparison"),
            )
        # No cut here: Layout refuses more than plugin_host_layout_cursors_max.
        cursors = tuple(
            Cursor(_identity(channel), _identity(key))
            for channel, key in _object(layout["cursors"]).items()
        )
        raw_pins = list(layout.get("pins", state.get("pins", ())))
        if len(raw_pins) > _MAX_PINS:
            raise ValueError(f"layout has {len(raw_pins)} pins, maximum {_MAX_PINS}")
        pins = tuple(
            (
                pin.get("turn"),
                _tool_identity(pin["tool_id"]),
                _identity(pin["source_id"]),
                _identity(pin["view_id"]),
            )
            for pin in map(_object, raw_pins)
            if self.run is None or pin.get("run") == self.run
        )
        raw_groups = list(layout.get("activity_groups", ()))
        if len(raw_groups) > _MAX_ACTIVITY_GROUPS:
            raise ValueError(f"layout has {len(raw_groups)} activity groups, maximum {_MAX_ACTIVITY_GROUPS}")
        activity_groups = tuple(
            item
            for item in map(_object, raw_groups)
            if self.run is None or item.get("run", self.run) == self.run
        )
        tiling = Tiling(wire.choice(layout, "tiling", "layout.tiling", Tiling))
        focus = _object(state.get("effective_focus", layout["focus"]))
        decoded = Layout(revision, tiling, tuple(mounts.values()), cursors)
        stalled = {_identity(panel) for panel in state.get("stalled_panels", ())} & mounts.keys()
        # Apply: nothing below may raise.
        self.activity_groups = activity_groups
        self.layout = decoded
        self.mount_ids = mounts
        self.stalled_panels = stalled
        self.pins = pins
        self.approval_pending = focus.get("kind") == "approval"
        self.focus = focus.get("mount") if focus.get("kind") == "mount" else None
        self.generation += 1

    def pin_bindings(self) -> tuple[tuple[str | None, str, str, str], ...]:
        return tuple(dict.fromkeys((*self.pins, *self._receipt_pins.values())))

    def seed_receipt_pins(self, pins) -> None:
        self._receipt_pins.clear()
        self.receipt_pins_evicted = 0
        for pin in pins:
            self._receipt_pin(_identity(pin["turn"]), _tool_identity(pin["tool_id"]), pin)
        self.generation += 1

    def seed_answers(self, history: Mapping[str, Any]) -> None:
        """A reopened session's latest page, in journal order."""
        self.answers = AnswerClock()
        rows = (*history.get("rows", ()), *history.get("active_turns", ()))
        for row in sorted(rows, key=lambda row: row["seq"]):
            self.answers.observe(row)
        self.generation += 1

    def _receipt_pin(self, turn: str, tool: str, pin: dict[str, Any]) -> None:
        identity = (turn, tool)
        previous = self._receipt_pins.get(identity)
        binding = (turn, tool, _identity(pin["source_id"]), _identity(pin["view_id"]))
        if previous == binding:
            return
        if previous is not None:
            raise ValueError("Committed tool pin changed")
        self._receipt_pins[identity] = binding
        if len(self._receipt_pins) > _MAX_RECEIPT_PINS:
            # drop_flagged: the oldest pin goes and the eviction is counted.
            del self._receipt_pins[next(iter(self._receipt_pins))]
            self.receipt_pins_evicted += 1
        self.generation += 1

    def _pack_limit_failure(self, plugin: str) -> None:
        from synth_code_plugins._sdk.tools import PackLoadError

        self.failures.append(
            PackLoadError(plugin, "plugin_host", f"plugin_host_packs_max: host loads at most {_MAX_PACKS} packs")
        )

    def registration(self, payload: dict[str, Any]) -> Source | SourceRefused | None:
        """None: not a source this host renders. SourceRefused: at the source cap with nothing evictable."""
        identity = _identity(payload["source"])
        plugin = _identity(payload["plugin"])
        if self._unloaded is None:
            from synth_code_plugins._sdk.discovery import bundled_entries

            catalog = {entry.name for entry in bundled_entries("synth_code.bundled_packs")}
            if self._downloaded:
                from .downloaded_packs import CATALOG

                catalog.update(name for name in self._downloaded if name in CATALOG)
            self._unloaded = catalog
        if plugin in self._unloaded:
            self._unloaded.remove(plugin)
            if len(self.packs) >= _MAX_PACKS:
                self._pack_limit_failure(plugin)
                return self._declare(identity, payload)
            loaded = bundled_packs(include={plugin}, failed=self.failures)
            self.packs.update(loaded)
            for pack in loaded.values():
                for view in pack.manifest.views:
                    self._renderers[view.id] = self._render(pack, view.id)
            self.engine = ViewEngine(self._renderers)
        pack = self.packs.get(plugin)
        if pack is None:
            return self._declare(identity, payload)
        if identity in self.sources:
            return self.sources[identity]
        expected = next(
            (
                spec
                for spec in pack.manifest.sources
                if (spec.dialect, spec.dialect_version, spec.schema_ref)
                == (
                    payload["dialect"],
                    payload["dialect_version"],
                    payload["schema_ref"],
                )
            ),
            None,
        )
        if expected is None:
            return self._declare(identity, payload)
        if len(self.sources) >= _MAX_SOURCES:
            retained = {mount.source_id for mount in self.layout.mounts}
            retained.update(source for _, _, source, _ in self.pin_bindings())
            retained.update(self.companion_sources())
            evict = next((known for known in self.sources if known not in retained), None)
            if evict is None:
                # Recorded, never swallowed: the UI shows a typed row for it.
                self.sources_refused += 1
                self.last_refused = SourceRefused(identity)
                return self.last_refused
            del self.sources[evict]
        from synth_code_plugins._sdk.schemas import SchemaCatalog

        source = Source(
            pack,
            SchemaCatalog(pack.manifest.id, pack.schemas),
            expected.schema_ref,
            expected.bounds.max_payload_bytes,
        )
        if payload.get("transport") == "journal":
            source.health = Health.CONNECTED
        self.sources[identity] = source
        return source

    def _declare(self, identity: str, payload: dict[str, Any]) -> SourceRefused | None:
        """Keep a registered source no pack renders, by its declared views; ``None`` stays "not a pack source"."""
        if identity in self.declared:
            return None
        from .declared_source import DeclaredSource

        declared = DeclaredSource.from_registration(payload)
        if declared is None:
            return None
        if len(self.declared) >= _MAX_SOURCES:
            retained = {mount.source_id for mount in self.layout.mounts}
            evict = next((known for known in self.declared if known not in retained), None)
            if evict is None:
                self.sources_refused += 1
                self.last_refused = SourceRefused(identity)
                return self.last_refused
            del self.declared[evict]
        self.declared[identity] = declared
        self.generation += 1
        return None

    def snapshot(self, value: object) -> None:
        result = _object(value)
        registration = _object(result["registration"])
        source = self.registration(registration)
        if not isinstance(source, Source):
            declared = self.declared.get(registration["source"])
            if declared is not None:
                for kind, head in sorted(result.get("facts", {}).items(), key=lambda item: item[1]["seq"]):
                    declared.fact(head["fact"]["payload"], head["seq"], kind)
                live = result.get("live")
                if live and not declared.journal_backed:
                    self._declared_health(declared, live, "health", Shown.decode(result))
                self.generation += 1
            return
        identity = registration["source"]
        # A pushed change can arrive while the snapshot request is in flight.
        # Monotonic stream revisions ensure old snapshots cannot overwrite it.
        live = _object(result["live"])
        try:
            latest_fact = _object(result.get("facts", {})).get("state")
            if (
                latest_fact is not None
                and (fact_seq := _sequence(latest_fact["seq"])) >= source.fact_sequence
            ):
                source.apply_fact(source.validate(identity, latest_fact["fact"]["payload"]), fact_seq)
                source.sequence = max(source.sequence, source.fact_sequence)
            raw_generation = _opt_generation(live)
            generation = source.publisher_generation if raw_generation is None else raw_generation
            if generation < source.publisher_generation:
                self.generation += 1
                return
            if generation > source.publisher_generation:
                source.advance_generation(generation)
            streams = _object(live["streams"])
            status = streams.get("status")
            status_revision: int | None = None
            if status is not None:
                status_obj = _object(status)
                status_revision = _sequence(status_obj["revision"])
                self._latest(source, identity, status_obj, generation=generation)
            logs = streams.get("logs")
            if (
                logs is not None
                and _sequence(logs["next_offset"]) >= source.next_offset
            ):
                source.retain(logs["tail"], logs["next_offset"])
            incoming_health = Health(wire.choice(live, "health", "live.health", Health))
            source.apply_health(
                generation,
                _opt_health_revision(live),
                incoming_health,
                shown=Shown.decode(result),
                stream_revision=status_revision,
            )
        except (KeyError, TypeError, ValueError):
            source.health = Health.ERROR
        self.generation += 1

    def event(self, event: dict[str, Any]) -> None:
        kind = event["kind"]
        if self.answers.observe(event):
            self.generation += 1
        if (removed := owner_removed_panel(event)) is not None:
            self.removed_panels.add(removed)
            self.generation += 1
            return
        if kind in {"panel.updated", "panel.stale", "panel.fresh"}:
            payload = event["payload"]
            panel = payload["panel_id"]
            mount = self.mount_ids.get(panel)
            stalled = kind == "panel.stale" or (kind == "panel.updated" and payload.get("stalled") is True)
            if stalled and mount is not None and mount.source_id == payload.get("source"):
                self.stalled_panels.add(panel)
            elif kind != "panel.stale":
                self.stalled_panels.discard(panel)
            self.generation += 1
            return
        if kind == "tool.finished" and (pin := event["payload"].get("pin")) is not None:
            self._receipt_pin(_identity(event["turn"]), _tool_identity(event["payload"]["tool_id"]), _object(pin))
        if kind == "glyph.event":
            payload = _object(event["payload"])
            if (declared := self.declared.get(payload.get("source"))) is not None:
                declared.glyph(payload, _sequence(event["seq"]))
                self.generation += 1
            return
        if kind not in {"source.registered", "source.fact"}:
            return
        self._source_event(kind, _object(event["payload"]), _sequence(event["seq"]))

    def live(self, body: dict[str, Any]) -> None:
        kind = body.get("kind")
        if kind in {"source.health", "source.frame"}:
            self._source_event(kind, body, 0)

    @staticmethod
    def _declared_health(declared: DeclaredSource, body: dict[str, Any], key: str, shown: Shown | None) -> None:
        generation = _opt_generation(body)
        revision = _opt_health_revision(body)
        if generation is not None and revision is not None:
            declared.source_health(
                Health(wire.choice(body, key, f"source.{key}", Health)), generation, revision, shown,
            )

    def _source_event(self, kind: str, body: dict[str, Any], sequence: int) -> None:
        identity = body.get("source")
        if not isinstance(identity, str):
            return
        source = self.sources.get(identity)
        declared = self.declared.get(identity)
        if source is None and declared is not None:
            if kind == "source.fact":
                declared.fact(body.get("payload"), sequence, body.get("kind", "state"))
                self.generation += 1
                return
            if kind == "source.health":
                self._declared_health(declared, body, "state", Shown.decode(body))
                self.generation += 1
                return
        try:
            if kind == "source.registered":
                registered = self.registration(body)
                source = registered if isinstance(registered, Source) else None
            elif source is not None:
                if kind == "source.fact" and sequence > source.fact_sequence:
                    source.apply_fact(source.validate(identity, body["payload"]), sequence)
                elif kind == "source.fact":
                    return
                elif kind == "source.health":
                    raw_generation = _opt_generation(body)
                    generation = source.publisher_generation if raw_generation is None else raw_generation
                    if generation < source.publisher_generation:
                        return
                    if generation > source.publisher_generation:
                        source.advance_generation(generation)
                    health = Health(wire.choice(body, "state", "source.health.state", Health))
                    if not source.apply_health(
                        generation,
                        _opt_health_revision(body),
                        health,
                        shown=Shown.decode(body),
                        allow_equal=False,
                    ):
                        return
                else:
                    raw_generation = _opt_generation(body)
                    generation = source.publisher_generation if raw_generation is None else raw_generation
                    if generation < source.publisher_generation:
                        return
                    if generation > source.publisher_generation:
                        source.advance_generation(generation)
                    self._frame(source, identity, _object(body["frame"]), generation=generation)
            if source is not None:
                if kind == "source.registered":
                    source.noted(sequence)
                source.sequence = max(source.sequence + 1, sequence)
        except (KeyError, TypeError, ValueError):
            if source is not None:
                source.health = Health.ERROR
        self.generation += 1

    @staticmethod
    def _latest(
        source: Source,
        identity: str,
        frame: dict[str, Any],
        *,
        generation: int | None = None,
    ) -> None:
        effective_gen = source.publisher_generation if generation is None else generation
        if effective_gen < source.publisher_generation:
            return
        if effective_gen > source.publisher_generation:
            source.advance_generation(effective_gen)
        revision = _sequence(frame["revision"])
        if source.revision is None or revision > source.revision:
            live = source.validate(identity, frame["payload"])
            plugin = source.pack.manifest.id
            observed_seq = live.get("observed_fact_seq")
            stale_fact_frame = (
                source.fact_sequence > 0
                and type(observed_seq) is int
                and observed_seq < source.fact_sequence
            )
            if plugin in JOB_PACKS and not stale_fact_frame:
                counter = "ended" if plugin == "glyph" else "completed"
                previous, current = source.progress_high_water, live.get(counter)
                regression = previous is not None and current is not None and current < previous
                terminal = source.live.get("status") in TERMINAL
                terminal_regression = terminal and live.get("status") not in TERMINAL
                if regression or terminal_regression:
                    source.progress_mismatch = True
                    source.revision = revision
                    return
                if type(current) is int:
                    source.progress_high_water = current
                source.progress_mismatch = False
            source.live = live
            source.revision = revision

    def _frame(
        self,
        source: Source,
        identity: str,
        frame: dict[str, Any],
        *,
        generation: int | None = None,
    ) -> None:
        effective_gen = source.publisher_generation if generation is None else generation
        if effective_gen < source.publisher_generation:
            return
        if effective_gen > source.publisher_generation:
            source.advance_generation(effective_gen)
        if frame.get("mode") == "latest_value":
            self._latest(source, identity, frame, generation=effective_gen)
        elif frame.get("mode") == "offset_append":
            offset = _sequence(frame["offset"])
            text = frame["payload"]
            if not isinstance(text, str):
                raise ValueError("Invalid source log chunk")
            next_offset = offset + len(text.encode("utf-8"))
            if offset == source.next_offset:
                source.retain(source.tail + text, next_offset)
            elif next_offset > source.next_offset:
                source.health = Health.STALE

    def disconnected(self) -> None:
        for source in self.sources.values():
            source.reset_live()
        self.generation += 1

    def companion_sources(self) -> tuple[str, ...]:
        if _WORKSPACE_SCORE_SOURCE in self.sources and any(m.view_id == "glyph-status" for m in self.layout.mounts):
            return (_WORKSPACE_SCORE_SOURCE,)
        return ()

    def workspace_summary(self, frame: ViewFrame) -> str | None:
        workspace = self.sources.get(_WORKSPACE_SCORE_SOURCE)
        glyph_slots = tuple(s for s in frame.slots if s.mount.view_id == "glyph-status")
        if workspace is None or not glyph_slots:
            return None
        metrics = {row["name"]: row["value"] for row in workspace.fact.get("metrics", ())}
        if "Saved policy reward" in metrics:
            saved, delta = metrics["Saved policy reward"], metrics.get("Saved policy delta")
            if saved is None:
                return "Saved policy · Unmeasured"
            return f"Saved policy reward {saved:g}" + (f" · Δ {delta:+g}" if delta is not None else "")
        if any(s.mount.source_id == _WORKSPACE_SCORE_SOURCE for s in glyph_slots):
            return None
        reward, delta = metrics.get("Mean reward"), metrics.get("Delta vs incumbent")
        if reward is None:
            return None
        return f"Workspace reward {reward:g}" + (f" · Δ {delta:+g}" if delta is not None else "")

    def render(
        self, columns: int, regions: dict[Slot, Extent], *, loading_sources: Collection[str] = (),
        paused_measurements: PausedMeasurements | None = None,
    ) -> ViewFrame:
        inputs = self._inputs(self.layout.mounts)
        # Generated Craftax boards share a seat. Put the newest producer there on
        # reconnect, while keeping an explicitly focused board and other seats stable.
        mounts = list(self.layout.mounts)
        boards = []
        for identity, mount in self.mount_ids.items():
            if (mount.slot is not Slot.RIGHT_TOP or mount.view_id != "glyph-job"
                    or not re.fullmatch(r"craftax-[0-9a-f]{32}", identity)):
                continue
            snapshot = inputs.get(mount.source_id)
            if snapshot is not None and isinstance(snapshot.content, Payload):
                run = snapshot.content.fact.get("run")
                if isinstance(run, str) and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", run):
                    boards.append((identity == self.focus, run, mount))
        if len(boards) > 1:
            prior = {id(mount) for _, _, mount in boards}
            ordered = iter(mount for _, _, mount in sorted(boards, key=lambda item: item[:2], reverse=True))
            mounts = [next(ordered) if id(mount) in prior else mount for mount in mounts]
        stalled = {id(self.mount_ids[panel]) for panel in self.stalled_panels}
        focused = self.mount_ids.get(self.focus) if self.focus is not None else None
        priority = ()
        if regions.keys() == {Slot.COMPOSER_TOP}:
            ranks = self._attention_ranks(inputs, stalled, loading_sources, paused_measurements)
            identities = {id(mount): identity for identity, mount in self.mount_ids.items()}
            top = 2 * (max(ranks.values(), default=0) + 1)
            priority = tuple(
                top if mount is focused else 2 * ranks.get(identities.get(id(mount), ""), 0) + int(
                    id(mount) not in stalled and mount.source_id in inputs
                    and inputs[mount.source_id].health is Health.CONNECTED
                    and inputs[mount.source_id].content is not None
                )
                for mount in mounts
            )
        frame = self.engine.render_regions(
            replace(self.layout, mounts=tuple(mounts)), inputs, columns=columns, regions=regions,
            overflow_priority=priority,
        )
        slots = [self._annotate_slot(slot, id(slot.mount) in stalled, loading_sources) for slot in frame.slots]
        if paused_measurements is not None:
            mount_ids = {id(mount): identity for identity, mount in self.mount_ids.items()}
            slots = [self._paused_slot(slot, mount_ids.get(id(slot.mount)), paused_measurements) for slot in slots]
        if self.removed_panels:
            panels = {id(mount): identity for identity, mount in self.mount_ids.items()}
            slots = [self._removed_slot(slot, panels.get(id(slot.mount))) for slot in slots]
        return replace(frame, slots=tuple(slots))

    def _removed_slot(self, slot: RenderedSlot, panel: str | None) -> RenderedSlot:
        """After the owner's Remove the panel keeps its place but shows no live counters."""
        if panel is None or panel not in self.removed_panels:
            return slot
        text = removed_row_text(panel)
        return replace(slot, lines=(StyledLine(fit_cells(text, slot.placement.columns), Style.MUTED),),
                       frame_ir=None, selectable_keys=(), fault=None)

    def _attention_ranks(
        self, inputs: Mapping[str, SourceSnapshot], stalled: set[int], loading_sources: Collection[str],
        paused_measurements: PausedMeasurements | None,
    ) -> dict[str, int]:
        """Rank each mount by the last render in which its state changed (mounted, paused, resumed, failed).

        Every mount that changed in the same render shares one rank, so equal ranks keep
        registration order. A source still loading keeps its previous state.
        """
        changed: list[tuple[str, tuple[object, ...]]] = []
        for identity, mount in self.mount_ids.items():
            previous = self._attention.get(identity)
            if previous is not None and mount.source_id in loading_sources:
                continue
            snapshot = inputs.get(mount.source_id)
            declared = self.declared.get(mount.source_id)
            paused = (
                paused_measurements is not None and declared is not None
                and paused_measurements.get(identity, mount.source_id, mount.view_id) is not None
            )
            state = (
                mount.source_id, mount.view_id, mount.slot, id(mount) in stalled, paused,
                None if snapshot is None else snapshot.health,
                None if declared is None else declared.measurement_health,
            )
            if previous is None or previous[0] != state:
                changed.append((identity, state))
        if changed:
            self._attention_clock += 1
            for identity, state in changed:
                self._attention[identity] = (state, self._attention_clock)
        for identity in tuple(self._attention):
            if identity not in self.mount_ids:
                del self._attention[identity]
        return {identity: rank for identity, (_, rank) in self._attention.items()}

    def _paused_slot(self, slot: RenderedSlot, panel: str | None, measurements: PausedMeasurements) -> RenderedSlot:
        mount = slot.mount
        declared = self.declared.get(mount.source_id)
        if panel is None or declared is None or "measurement" not in declared.facts.get("state", {}):
            return slot
        paused = measurements.get(panel, mount.source_id, mount.view_id)
        if paused is None:
            return self._resumed_slot(slot, panel, declared)
        measurement = paused.measurement
        if measurement is not None:
            self._paused_last[panel] = measurement
        text = paused_row_text(measurement)
        return replace(slot, lines=(StyledLine(fit_cells(text, slot.placement.columns), Style.MUTED),),
                       capture=replace(slot.capture, source_seq=paused.journal_seq or None),
                       frame_ir=None, selectable_keys=(), fault=None)

    def _resumed_slot(self, slot: RenderedSlot, panel: str, declared: DeclaredSource) -> RenderedSlot:
        """Just resumed, next tick not yet in: the last committed value and cursor, not `View out
        of date` with no cursor (qjb39 09B). The next measurement replaces it."""
        held = self._paused_last.get(panel)
        if held is None:
            return slot
        try:
            current = SourceMeasurement.from_fact(declared.facts["state"]["measurement"])
        except ValueError:
            current = None
        if current is not None and current.source_cursor > held.source_cursor:
            del self._paused_last[panel]
            return slot
        text = resumed_row_text(held)
        return replace(slot, lines=(StyledLine(fit_cells(text, slot.placement.columns), Style.MUTED),),
                       frame_ir=None, selectable_keys=(), fault=None)

    def _annotate_slot(
        self, slot: RenderedSlot, is_stalled: bool, loading_sources: Collection[str],
    ) -> RenderedSlot:
        cols = slot.placement.columns
        if slot.health is Health.UNAVAILABLE and slot.mount.source_id in loading_sources:
            slot = replace(slot, lines=(StyledLine(fit_cells("Loading source…", cols), Style.MUTED),), fault=None)
        glyph_column = (
            slot.mount.view_id == "glyph-status"
            and slot.placement.slot in {Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM}
            and slot.health in {Health.CONNECTED, Health.STALE}
            and slot.placement.rows > 1
        )
        if glyph_column:
            if slot.mount.source_id == _WORKSPACE_SCORE_SOURCE:
                title = "Workspace evaluation · Complete"
                workspace = self.sources.get(_WORKSPACE_SCORE_SOURCE)
                metrics = workspace.fact.get("metrics", ()) if workspace is not None else ()
                reward_label = (
                    "Latest trial reward " if any(m["name"] == "Saved policy reward" for m in metrics)
                    else "Workspace reward "
                )
                lines = tuple(
                    replace(line, text=fit_cells(line.text.replace("Mean reward ", reward_label, 1), cols))
                    if line.text.startswith("Mean reward ") else line
                    for line in slot.lines if not line.text.startswith(("Ended ", "Saved policy "))
                )
            else:
                label = "Last reported feed" if is_stalled else (
                    "Update delayed · Feed" if slot.health is Health.STALE else "Score feed"
                )
                title = f"{label} · {slot.mount.source_id}"
                lines = slot.lines
                if slot.health is Health.STALE and lines:
                    health_line, *measurements = lines
                    if health_line.text == STALE_BADGE:
                        lines = tuple(measurements)
                    elif health_line.text.startswith(_STALE_LEAD):
                        lines = (replace(health_line, text=health_line.text.removeprefix(_STALE_LEAD)), *measurements)
                if is_stalled:
                    source = self.sources[slot.mount.source_id]
                    progress = source.fact | source.live
                    ended, planned = progress.get("ended"), progress.get("planned")
                    if ended is not None and planned is not None:
                        lines = tuple(
                            replace(line, text=fit_cells(f"{ended}/{planned} ended at last update", cols))
                            if line.text.startswith("Ended ") else line
                            for line in lines if not line.text.startswith(("Planned ", "Queued ", "Running "))
                        )
                    lines = tuple(
                        replace(line, text=fit_cells("Last feed " + line.text, cols))
                        if line.text.startswith("score ") else line
                        for line in lines
                    )
            heading = StyledLine(fit_cells(title, cols), Style.MUTED)
            slot = replace(slot, lines=(heading, *lines[:slot.placement.rows - 1]))
        if is_stalled and slot.lines:
            first, *rest = slot.lines
            reported = first.text
            if not glyph_column and slot.mount.view_id == "glyph-status" and reported.startswith(_STALE_LEAD):
                reported = "Last " + reported.removeprefix(_STALE_LEAD)
            stalled = f"Data stalled · {reported}"
            # A cut row ends with `…` (qfu27 D4 ended mid-id).
            stalled = stalled if fit_cells(stalled, cols) == stalled else fit_cells(stalled, max(cols - 1, 0)) + "…"
            slot = replace(slot, lines=(StyledLine(stalled, Style.WARNING, first.key), *rest))
        return slot

    def single_slot(
        self,
        view: str,
        source: str,
        columns: int,
        rows: int,
        *,
        compact: bool = False,
        consumes: CursorBinding | None = None,
        cursors: tuple[Cursor, ...] | None = None,
        full_rows: int | None = None,
        tier_columns: int | None = None,
        comparison: dict | None = None,
        inspecting_comparison: bool = False,
        review_criterion: str | None = None,
        review_checks: dict | None = None,
    ) -> RenderedSlot | None:
        slot = Slot.INLINE if compact else Slot.REX_RIGHT
        mount = ViewMount(
            view, source, slot, Density.COMPACT if compact else Density.FULL, consumes,
            full_rows=full_rows, tier_columns=tier_columns, comparison=comparison, inspecting_comparison=inspecting_comparison,
            review_criterion=review_criterion, review_checks=review_checks,
        )
        layout = Layout(
            self.layout.revision,
            self.layout.tiling,
            (mount,),
            self.layout.cursors if cursors is None else cursors,
        )
        frame = self.engine.render_regions(
            layout,
            self._inputs((mount,)),
            columns=columns,
            regions={slot: Extent(columns, rows)},
        )
        return frame.slots[0] if frame.slots else None

    def single(
        self,
        view: str,
        source: str,
        columns: int,
        rows: int,
        *,
        compact: bool = False,
        consumes: CursorBinding | None = None,
        cursors: tuple[Cursor, ...] | None = None,
        full_rows: int | None = None,
        tier_columns: int | None = None,
        comparison: dict | None = None,
        inspecting_comparison: bool = False,
        review_criterion: str | None = None,
        review_checks: dict | None = None,
    ):
        rendered = self.single_slot(
            view,
            source,
            columns,
            rows,
            compact=compact,
            consumes=consumes,
            cursors=cursors,
            full_rows=full_rows,
            tier_columns=tier_columns,
            comparison=comparison,
            inspecting_comparison=inspecting_comparison,
            review_criterion=review_criterion,
            review_checks=review_checks,
        )
        return rendered.lines if rendered is not None else ()

    def _inputs(self, mounts: tuple[ViewMount, ...]) -> dict[str, SourceSnapshot]:
        result: dict[str, SourceSnapshot] = {}
        for mount in mounts:
            source = self.sources.get(mount.source_id)
            if source is not None and any(
                view.id == mount.view_id for view in source.pack.manifest.views
            ):
                result[mount.source_id] = source.snapshot()
            elif (
                source is None
                and (declared := self.declared.get(mount.source_id)) is not None
                and mount.view_id in declared.views
            ):
                result[mount.source_id] = declared.snapshot(self.answers)
        return result

    def _job_pin(self, binding, width: int, live_turns: Mapping | None):
        turn, _, source_id, view = binding
        source = self.sources.get(source_id)
        if source is None or not view.endswith("-pill"):
            return None
        plugin = source.pack.manifest.id
        if plugin not in JOB_PACKS or (live_turns is None and plugin != "jobs"):
            return None
        cached = self._history_pills.get(binding)
        if cached is not None and live_turns is not None and turn not in live_turns:
            style, label = cached
            marker = " · live in tray"
            if style == "status":
                return style, fit_cells(label, max(0, width - len(marker))) + fit_cells(marker, width)
            return style, fit_cells(label, width)
        if not (source.fact or source.live):
            return None
        row = project_job(plugin, source.fact, source.live)
        style = "tool" if row.state in TERMINAL else "status"
        label = row.pill
        if source.progress_mismatch:
            label = "? mismatch · " + label
        self._history_pills[binding] = style, label
        if live_turns is not None and turn not in live_turns and style == "status":
            marker = " · live in tray"
            return style, fit_cells(label, max(0, width - len(marker))) + fit_cells(marker, width)
        return style, fit_cells(label, width)

    def pin_rows(
        self, rows: Sequence, anchors: Mapping, width: int, group_rows: dict[str, int],
        *, live_turns: Mapping | None = None,
    ) -> tuple[Sequence, dict[str, int], PinPositions]:
        pins = self.pin_bindings()
        for binding in self._history_pills.keys() - set(pins):
            del self._history_pills[binding]
        if not pins or not anchors:
            return rows, group_rows, PinPositions()
        positions: dict[int, list] = {}
        for turn, tool, source, view in pins:
            index = anchors.get((turn, tool))
            if index is not None:
                binding = turn, tool, source, view
                if pill := self._job_pin(binding, max(1, width - 4), live_turns):
                    positions.setdefault(index, []).append((pill[0], "    " + pill[1]))
                else:
                    positions.setdefault(index, []).extend(
                        (line.style.value, "    " + line.text)
                        for line in self.single(
                            view, source, max(1, width - 4), 1, compact=True
                        )
                    )
        pin_positions = PinPositions(tuple(
            (anchor, len(pills)) for anchor, pills in sorted(positions.items()) if pills
        ))
        group_rows = {group: pin_positions.visible_row(index) for group, index in group_rows.items()}
        additions = [
            (index + 1, (index, slot), pill)
            for index, pills in positions.items()
            for slot, pill in enumerate(pills)
        ]
        return RowOverlay(rows, (), additions), group_rows, pin_positions
