"""Translate bounded gateway surface projections into the shared view engine."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from synth_code_plugins._sdk.contracts import JsonObject
from synth_code_plugins._sdk.discovery import bundled_entries
from synth_code_plugins._sdk.pack import Pack
from synth_code_plugins._sdk.schemas import SchemaCatalog
from synth_code_plugins._sdk.tools import PackLoadError
from synth_code_plugins._sdk.tools import packs as bundled_packs

from .job_surface import JOB_PACKS, project_job
from .job_tray import TERMINAL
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
    Slot,
    SourceSnapshot,
    Tiling,
    ViewEngine,
    ViewFrame,
    ViewMount,
)
from .views.primitives import Payload, render_content

# The native layout bounds mounts and authored pins independently of receipt pins.
_MAX_SOURCES = 32 + 32 + 32
_MAX_MOUNTS = 32
_MAX_PINS = 128
_MAX_RECEIPT_PINS = 32
_MAX_PACKS = 16


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("Expected a surface object")
    return value


def _identity(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 128:
        raise ValueError("Invalid surface identity")
    return value


def _tool_identity(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value.encode()) <= 256:
        raise ValueError("Invalid tool pin identity")
    return value


def _sequence(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid surface sequence")
    return value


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
    health: Health = Health.UNAVAILABLE
    fact: JsonObject = field(default_factory=dict)
    live: JsonObject = field(default_factory=dict)
    revision: int | None = None
    tail: str = ""
    next_offset: int = 0
    progress_high_water: int | None = None
    progress_mismatch: bool = False

    def validate(self, identity: str, payload: object) -> JsonObject:
        data = _object(payload)
        self.catalog.encode(self.schema, identity, data, self.max_payload_bytes)
        return data

    def retain(self, value: str, offset: int) -> None:
        self.tail = value.encode("utf-8")[-4096:].decode("utf-8", "ignore")
        self.next_offset = offset

    def reset_live(self) -> None:
        self.health = Health.STALE if self.fact else Health.UNAVAILABLE
        self.live = {}
        self.revision = None
        self.tail = ""
        self.next_offset = 0

    def snapshot(self) -> SourceSnapshot:
        live = self.live
        if self.tail:
            live = live | {"logs": self.tail.splitlines()[-32:]}
        return SourceSnapshot(
            self.sequence, Payload(self.pack.manifest.id, self.fact, live), self.health
        )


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
        self._unloaded = (
            {entry.name for entry in bundled_entries("synth_code.bundled_packs")}
            if packs is None else set()
        )
        self.packs = {pack.manifest.id: pack for pack in islice(packs or (), _MAX_PACKS)}
        self._renderers = {
            view.id: self._render(pack, view.id)
            for pack in self.packs.values()
            for view in pack.manifest.views
        }
        self.engine = ViewEngine(self._renderers)
        self.sources: dict[str, Source] = {}
        self.layout = Layout(0, Tiling.BALANCED, ())
        self.mount_ids: dict[str, ViewMount] = {}
        self.focus: str | None = None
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
        state = _object(value)
        revision = _sequence(state["revision"])
        if revision < self.layout.revision:
            return
        layout = _object(state["layout"])
        mounts: dict[str, ViewMount] = {}
        for raw in islice(layout["mounts"], _MAX_MOUNTS):
            mount = _object(raw)
            mounts[_identity(mount["id"])] = ViewMount(
                _identity(mount["view_id"]),
                _identity(mount["source_id"]),
                Slot(mount["slot"]),
                Density(mount["density"]),
                consumes=_binding(mount.get("consumes")),
                emits=_binding(mount.get("emits")),
                full_rows=mount.get("full_rows"),
            )
        cursors = tuple(
            Cursor(_identity(channel), _identity(key))
            for channel, key in islice(_object(layout["cursors"]).items(), 64)
        )
        pins = tuple(
            (
                pin.get("turn"),
                _tool_identity(pin["tool_id"]),
                _identity(pin["source_id"]),
                _identity(pin["view_id"]),
            )
            for pin in map(
                _object, islice(layout.get("pins", state.get("pins", ())), _MAX_PINS)
            )
            if self.run is None or pin.get("run") == self.run
        )
        self.activity_groups = tuple(
            item
            for item in map(_object, islice(layout.get("activity_groups", ()), 32))
            if self.run is None or item.get("run", self.run) == self.run
        )
        self.layout = Layout(
            revision, Tiling(layout["tiling"]), tuple(mounts.values()), cursors
        )
        self.mount_ids = mounts
        self.pins = pins
        focus = _object(state.get("effective_focus", layout["focus"]))
        self.approval_pending = focus.get("kind") == "approval"
        self.focus = focus.get("mount") if focus.get("kind") == "mount" else None
        self.generation += 1

    def pin_bindings(self) -> tuple[tuple[str | None, str, str, str], ...]:
        return tuple(dict.fromkeys((*self.pins, *self._receipt_pins.values())))

    def seed_receipt_pins(self, pins) -> None:
        self._receipt_pins.clear()
        for pin in islice(pins, _MAX_RECEIPT_PINS):
            self._receipt_pin(_identity(pin["turn"]), _tool_identity(pin["tool_id"]), pin)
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
            del self._receipt_pins[next(iter(self._receipt_pins))]
        self.generation += 1

    def registration(self, payload: dict[str, Any]) -> Source | None:
        identity = _identity(payload["source"])
        plugin = _identity(payload["plugin"])
        if plugin in self._unloaded:
            self._unloaded.remove(plugin)
            loaded = bundled_packs(include={plugin}, failed=self.failures)
            self.packs.update(loaded)
            for pack in loaded.values():
                for view in pack.manifest.views:
                    self._renderers[view.id] = self._render(pack, view.id)
            self.engine = ViewEngine(self._renderers)
        pack = self.packs.get(plugin)
        if pack is None:
            return None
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
            return None
        if len(self.sources) >= _MAX_SOURCES:
            retained = {mount.source_id for mount in self.layout.mounts}
            retained.update(source for _, _, source, _ in self.pin_bindings())
            evict = next((known for known in self.sources if known not in retained), None)
            if evict is None:
                return None
            del self.sources[evict]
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

    def snapshot(self, value: object) -> None:
        result = _object(value)
        registration = _object(result["registration"])
        source = self.registration(registration)
        if source is None:
            return
        identity = registration["source"]
        # A pushed change can arrive while the snapshot request is in flight.
        # Monotonic stream revisions ensure old snapshots cannot overwrite it.
        live = _object(result["live"])
        try:
            latest_fact = _object(result.get("facts", {})).get("state")
            if (
                latest_fact is not None
                and _sequence(latest_fact["seq"]) >= source.fact_sequence
            ):
                source.fact = source.validate(identity, latest_fact["fact"]["payload"])
                source.fact_sequence = latest_fact["seq"]
                source.sequence = max(source.sequence, source.fact_sequence)
            status = _object(live["streams"]).get("status")
            if status is not None:
                self._latest(source, identity, _object(status))
            logs = _object(live["streams"]).get("logs")
            if (
                logs is not None
                and _sequence(logs["next_offset"]) >= source.next_offset
            ):
                source.retain(logs["tail"], logs["next_offset"])
            source.health = Health(live["health"])
        except (KeyError, TypeError, ValueError):
            source.health = Health.ERROR
        self.generation += 1

    def event(self, event: dict[str, Any]) -> None:
        kind = event["kind"]
        if kind == "tool.finished" and (pin := event["payload"].get("pin")) is not None:
            self._receipt_pin(_identity(event["turn"]), _tool_identity(event["payload"]["tool_id"]), _object(pin))
        if kind not in {"source.registered", "source.fact"}:
            return
        self._source_event(kind, _object(event["payload"]), _sequence(event["seq"]))

    def live(self, body: dict[str, Any]) -> None:
        kind = body.get("kind")
        if kind in {"source.health", "source.frame"}:
            self._source_event(kind, body, 0)

    def _source_event(self, kind: str, body: dict[str, Any], sequence: int) -> None:
        identity = body.get("source")
        if not isinstance(identity, str):
            return
        source = self.sources.get(identity)
        try:
            if kind == "source.registered":
                source = self.registration(body)
            elif source is not None:
                if kind == "source.fact" and sequence > source.fact_sequence:
                    source.fact = source.validate(identity, body["payload"])
                    source.fact_sequence = sequence
                elif kind == "source.fact":
                    return
                elif kind == "source.health":
                    health = Health(body["state"])
                    if source.health == health:
                        return
                    source.health = health
                else:
                    self._frame(source, identity, _object(body["frame"]))
            if source is not None:
                source.sequence = max(source.sequence + 1, sequence)
        except (KeyError, TypeError, ValueError):
            if source is not None:
                source.health = Health.ERROR
        self.generation += 1

    @staticmethod
    def _latest(source: Source, identity: str, frame: dict[str, Any]) -> None:
        revision = _sequence(frame["revision"])
        if source.revision is None or revision > source.revision:
            live = source.validate(identity, frame["payload"])
            plugin = source.pack.manifest.id
            if plugin in JOB_PACKS:
                counter = "ended" if plugin == "glyph" else "completed"
                previous, current = source.progress_high_water, live.get(counter)
                regression = previous is not None and current is not None and current < previous
                terminal = source.live.get("status") in TERMINAL
                terminal_regression = terminal and live.get("status") not in TERMINAL
                if regression or terminal_regression:
                    source.progress_mismatch = True
                    source.revision = revision
                    return
                if current is not None:
                    source.progress_high_water = current
                source.progress_mismatch = False
            source.live = live
            source.revision = revision

    def _frame(self, source: Source, identity: str, frame: dict[str, Any]) -> None:
        if frame.get("mode") == "latest_value":
            self._latest(source, identity, frame)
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

    def render(self, columns: int, regions: dict[Slot, Extent]) -> ViewFrame:
        return self.engine.render_regions(
            self.layout,
            self._inputs(self.layout.mounts),
            columns=columns,
            regions=regions,
        )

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
    ):
        slot = Slot.INLINE if compact else Slot.REX_RIGHT
        mount = ViewMount(
            view, source, slot, Density.COMPACT if compact else Density.FULL, consumes,
            full_rows=full_rows,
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
        return frame.slots[0].lines if frame.slots else ()

    def _inputs(self, mounts: tuple[ViewMount, ...]) -> dict[str, SourceSnapshot]:
        result: dict[str, SourceSnapshot] = {}
        for mount in mounts:
            source = self.sources.get(mount.source_id)
            if source is not None and any(
                view.id == mount.view_id for view in source.pack.manifest.views
            ):
                result[mount.source_id] = source.snapshot()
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
