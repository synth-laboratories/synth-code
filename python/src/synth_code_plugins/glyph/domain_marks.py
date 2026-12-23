"""Installed-pack custom domain mark registration with keyboard & text parity (SYN-6523).

Lets domain packs register bounded spatial (e.g. ``craftax.terrain_map``) and
non-spatial (e.g. ``dspy.compile_span``, ``tracepress.span_timeline``) visuals using
``StyledLine`` outputs so adding new extensions requires **zero** core terminal
renderer changes. The host retains focus, mounting, approval, and execution authority.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from synth_code.views import Style, StyledLine

__all__ = [
    "DOMAIN_MARK_SCHEMA",
    "DomainMarkError",
    "DomainMarkRegistry",
    "DomainMarkRender",
    "DomainMarkSpec",
    "HostAuthorityState",
    "HostCapability",
    "MarkDatum",
    "MarkGeometry",
    "build_craftax_terrain_map",
    "build_span_timeline_mark",
    "default_domain_mark_registry",
    "select_from_native_lines",
    "select_from_plain_text",
    "verify_selection_parity",
]

DOMAIN_MARK_SCHEMA = "synth.glyph-custom-mark.v1"
MarkGeometry = Literal["spatial_2d", "non_spatial"]
_KIND_RE = re.compile(r"^[a-z][a-z0-9_.:-]{1,63}$")
_ANSI_CHARS = ("\x1b", "\x9b", "\x9d")
_MAX_ITEMS = 1024
_MAX_GRID_DIM = 32
_TILE_GLYPHS: Mapping[str, str] = {
    "grass": ".",
    "water": "~",
    "stone": "#",
    "tree": "T",
    "coal": "c",
    "iron": "I",
    "diamond": "D",
    "lava": "^",
    "agent": "@",
    "path": "+",
    "unknown": "?",
}


class HostCapability(StrEnum):
    PLAIN_TEXT = "plain_text"
    ANSI_MONOCHROME = "ansi_monochrome"
    ANSI_COLOR = "ansi_color"
    REX_NATIVE = "rex_native"
    UNSUPPORTED = "unsupported"


class DomainMarkError(ValueError):
    """Typed fail-closed error for custom domain mark registration and inspection."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _clean_text(value: Any, label: str, *, allow_empty: bool = False, max_len: int = 256) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise DomainMarkError("invalid_mark_text", f"{label} must be a non-empty string")
    if len(value) > max_len:
        raise DomainMarkError("text_too_long", f"{label} exceeds {max_len} chars")
    if any(ch in value for ch in _ANSI_CHARS):
        raise DomainMarkError("raw_ansi_forbidden", f"raw ANSI escape forbidden in {label}")
    if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise DomainMarkError("control_char_forbidden", f"control character forbidden in {label}")
    return value


def _fit_wrap(text: str, width: int) -> list[str]:
    if len(text) <= width:
        return [text]
    return [text[i : i + width] for i in range(0, len(text), width)]


@dataclass(frozen=True, slots=True)
class HostAuthorityState:
    """Host-owned interaction authority that custom mark builders cannot mutate."""

    focus_owner: str = "host"
    mounted_pane: str = "primary"
    approval_required: bool = True
    execution_allowed: bool = False


@dataclass(frozen=True, slots=True)
class MarkDatum:
    """One selectable datum carrying explicit coordinates/scale and evidence identity."""

    record_id: str
    label: str
    value: float | None
    units: str
    source_ref: str
    coord: tuple[float, float] | None = None
    glyph: str = "•"
    disclosure: str = ""
    unavailable_reason: str = "missing"

    def __post_init__(self) -> None:
        _clean_text(self.record_id, "datum.record_id", max_len=64)
        _clean_text(self.label, "datum.label", max_len=96)
        _clean_text(self.units, "datum.units", allow_empty=True, max_len=32)
        _clean_text(self.source_ref, "datum.source_ref", max_len=256)
        _clean_text(self.glyph, "datum.glyph", max_len=4)
        _clean_text(self.disclosure, "datum.disclosure", allow_empty=True, max_len=256)
        _clean_text(self.unavailable_reason, "datum.unavailable_reason", allow_empty=True, max_len=64)
        if self.value is not None and (
            type(self.value) not in (int, float) or not math.isfinite(self.value) or abs(self.value) > 1e308
        ):
            raise DomainMarkError("invalid_measurement", f"{self.record_id}: non-finite measurement")
        if self.coord is not None and (
            len(self.coord) != 2 or any(type(c) not in (int, float) or not math.isfinite(c) for c in self.coord)
        ):
            raise DomainMarkError("invalid_coord", f"{self.record_id}: invalid coordinate {self.coord!r}")

    def formatted_value(self) -> str:
        if self.value is None:
            return f"Unavailable ({self.unavailable_reason})" if self.unavailable_reason else "Unavailable"
        fv = float(self.value)
        num = f"{int(fv)}" if fv.is_integer() and abs(fv) < 1e12 else f"{fv:.4g}"
        return f"{num} {self.units}".strip()

    def plain_row(self, *, selected: bool = False) -> str:
        pointer = "▸" if selected else " "
        xy = f" ({self.coord[0]:g},{self.coord[1]:g})" if self.coord is not None else ""
        return f"{pointer} [{self.record_id}] {self.glyph} {self.label}{xy} | {self.formatted_value()} | {self.source_ref}"


@dataclass(frozen=True, slots=True)
class DomainMarkRender:
    """Host-governed render output with native ``StyledLine``s and plain-text parity."""

    kind: str
    title: str
    geometry: MarkGeometry
    width: int
    capability: HostCapability
    monochrome: bool
    scale_label: str
    items: tuple[MarkDatum, ...]
    native_lines: tuple[StyledLine, ...]
    plain_text: str
    target_map: Mapping[str, str]
    focus_index: int = 0
    disclosed_ids: frozenset[str] = frozenset()
    degraded_from: str | None = None
    authority: HostAuthorityState = HostAuthorityState()

    def selected_datum(self) -> MarkDatum | None:
        return self.items[self.focus_index] if self.items else None

    def selected_ref(self) -> str:
        cur = self.selected_datum()
        if cur is None:
            raise DomainMarkError("no_selectable_item", f"{self.kind} has no selectable items")
        return cur.source_ref


@dataclass(frozen=True, slots=True)
class DomainMarkSpec:
    """Pack-registered custom domain mark specification."""

    kind: str
    pack_id: str
    geometry: MarkGeometry
    builder: Callable[[Mapping[str, Any], int, int, frozenset[str], bool], tuple[str, str, tuple[MarkDatum, ...], tuple[StyledLine, ...]]]
    supported_hosts: frozenset[HostCapability] = frozenset({
        HostCapability.PLAIN_TEXT,
        HostCapability.ANSI_MONOCHROME,
        HostCapability.ANSI_COLOR,
        HostCapability.REX_NATIVE,
    })
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not _KIND_RE.fullmatch(self.kind):
            raise DomainMarkError("invalid_mark_kind", f"invalid kind {self.kind!r}")
        _clean_text(self.pack_id, "spec.pack_id", max_len=64)
        if self.geometry not in ("spatial_2d", "non_spatial"):
            raise DomainMarkError("invalid_geometry", f"unsupported geometry {self.geometry!r}")
        if not callable(self.builder):
            raise DomainMarkError("invalid_builder", f"{self.kind}: builder must be callable")
        _clean_text(self.description, "spec.description", allow_empty=True)


def _render_plain_block(
    *,
    title: str,
    geometry: MarkGeometry,
    scale_label: str,
    items: tuple[MarkDatum, ...],
    focus_index: int,
    disclosed_ids: frozenset[str],
    width: int,
    degraded_from: str | None,
    monochrome: bool,
) -> str:
    mode_tag = "mono" if monochrome else "color"
    head = f"{title} [{geometry} · {mode_tag}]" + (f" · {scale_label}" if scale_label else "")
    lines: list[str] = _fit_wrap(head, width)
    if degraded_from is not None:
        lines.extend(_fit_wrap(f"host_note: degraded from {degraded_from} to plain_text", width))
    if not items:
        lines.append("  No observations available")
        return "\n".join(lines) + "\n"
    for idx, item in enumerate(items):
        lines.extend(_fit_wrap(item.plain_row(selected=(idx == focus_index)), width))
        if item.record_id in disclosed_ids and item.disclosure:
            lines.extend(_fit_wrap(f"    detail: {item.disclosure}", width))
    return "\n".join(lines) + "\n"


def _step_focus(
    geometry: MarkGeometry,
    items: tuple[MarkDatum, ...],
    focus_index: int,
    disclosed_ids: frozenset[str],
    key: str,
) -> tuple[int, frozenset[str]]:
    if not items:
        return 0, disclosed_ids
    norm = key.strip().lower()
    n = len(items)
    if norm in ("toggle", "enter", "space"):
        rid = items[focus_index].record_id
        return focus_index, (disclosed_ids - {rid}) if rid in disclosed_ids else (disclosed_ids | {rid})
    if norm == "home":
        return 0, disclosed_ids
    if norm == "end":
        return n - 1, disclosed_ids
    if geometry == "spatial_2d" and norm in ("up", "down", "left", "right") and items[focus_index].coord is not None:
        cx, cy = items[focus_index].coord  # type: ignore[misc]
        cands = [
            (abs(d.coord[0] - cx) + abs(d.coord[1] - cy), i)
            for i, d in enumerate(items)
            if i != focus_index
            and d.coord is not None
            and (
                (norm == "right" and d.coord[0] > cx)
                or (norm == "left" and d.coord[0] < cx)
                or (norm == "down" and d.coord[1] > cy)
                or (norm == "up" and d.coord[1] < cy)
            )
        ]
        if cands:
            return min(cands)[1], disclosed_ids
        return (focus_index + (1 if norm in ("right", "down") else -1)) % n, disclosed_ids
    if norm in ("next", "j", "down", "right", "tab"):
        return (focus_index + 1) % n, disclosed_ids
    if norm in ("prev", "k", "up", "left", "backtab"):
        return (focus_index - 1) % n, disclosed_ids
    raise DomainMarkError("unknown_navigation_key", f"unsupported navigation key {key!r}")


class DomainMarkRegistry:
    """Host-owned registry for pack-supplied domain visual marks."""

    def __init__(self, *, authority: HostAuthorityState | None = None) -> None:
        self._specs: dict[str, DomainMarkSpec] = {}
        self._authority = authority or HostAuthorityState()

    @property
    def authority(self) -> HostAuthorityState:
        return self._authority

    def register(self, spec: DomainMarkSpec) -> None:
        if spec.kind in self._specs:
            raise DomainMarkError("duplicate_mark_kind", f"{spec.kind!r} is already registered")
        self._specs[spec.kind] = spec

    def kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._specs))

    def get(self, kind: str) -> DomainMarkSpec:
        if kind not in self._specs:
            raise DomainMarkError("unknown_mark_kind", f"{kind!r} is not registered")
        return self._specs[kind]

    def render(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        width: int = 80,
        focus_index: int = 0,
        disclosed_ids: frozenset[str] = frozenset(),
        capability: HostCapability = HostCapability.ANSI_COLOR,
        monochrome: bool = False,
        degrade_to_plain: bool = False,
    ) -> DomainMarkRender:
        if type(width) is not int or not 20 <= width <= 512:
            raise DomainMarkError("invalid_width", "width must be integer 20..512")
        if not isinstance(capability, HostCapability):
            raise DomainMarkError("unsupported_host", f"unknown capability {capability!r}")
        spec = self.get(kind)
        degraded_from: str | None = None
        eff_cap = capability
        if capability is HostCapability.UNSUPPORTED or capability not in spec.supported_hosts:
            if not degrade_to_plain:
                raise DomainMarkError("unsupported_host", f"{kind} does not support host {capability.value}")
            degraded_from = capability.value
            eff_cap = HostCapability.PLAIN_TEXT
        eff_mono = monochrome or eff_cap in (HostCapability.PLAIN_TEXT, HostCapability.ANSI_MONOCHROME)

        # Pass defensive shallow snapshot so builder cannot mutate host authority or caller dict.
        title, scale_label, items, native = spec.builder(dict(payload), width, focus_index, disclosed_ids, eff_mono)
        _clean_text(title, "mark.title", max_len=96)
        _clean_text(scale_label, "mark.scale_label", allow_empty=True, max_len=96)
        if len(items) > _MAX_ITEMS:
            raise DomainMarkError("too_many_items", f"max {_MAX_ITEMS} items")
        target_map: dict[str, str] = {}
        for item in items:
            if item.record_id in target_map:
                raise DomainMarkError("duplicate_record_id", f"duplicate record_id {item.record_id!r}")
            target_map[item.record_id] = item.source_ref
        if items and not (0 <= focus_index < len(items)):
            raise DomainMarkError("invalid_focus_index", f"focus_index {focus_index} out of range")

        for line in native:
            if not isinstance(line, StyledLine):
                raise DomainMarkError("invalid_native_line", "builder must emit StyledLine objects")
            if any(ch in line.text for ch in _ANSI_CHARS):
                raise DomainMarkError("raw_ansi_forbidden", "native StyledLine contained raw ANSI escape")
            if len(line.text) > width:
                raise DomainMarkError("line_exceeds_width", f"line length {len(line.text)} > {width}")

        plain = _render_plain_block(
            title=title, geometry=spec.geometry, scale_label=scale_label, items=items,
            focus_index=focus_index, disclosed_ids=disclosed_ids, width=width,
            degraded_from=degraded_from, monochrome=eff_mono,
        )
        if any(ch in plain for ch in _ANSI_CHARS):
            raise DomainMarkError("raw_ansi_forbidden", "plain text contained raw ANSI escape")

        out_native = (
            tuple(StyledLine(ln, Style.NORMAL) for ln in plain.splitlines())
            if degraded_from is not None
            else native
        )
        return DomainMarkRender(
            kind=kind, title=title, geometry=spec.geometry, width=width, capability=eff_cap,
            monochrome=eff_mono, scale_label=scale_label, items=items, native_lines=out_native,
            plain_text=plain, target_map=target_map, focus_index=focus_index,
            disclosed_ids=disclosed_ids, degraded_from=degraded_from, authority=self._authority,
        )

    def navigate(
        self,
        current: DomainMarkRender,
        payload: Mapping[str, Any],
        key: str,
        *,
        degrade_to_plain: bool = False,
    ) -> DomainMarkRender:
        """Apply one host-owned keyboard action and re-render with updated focus/disclosure."""
        next_idx, next_disc = _step_focus(current.geometry, current.items, current.focus_index, current.disclosed_ids, key)
        return self.render(
            current.kind, payload, width=current.width, focus_index=next_idx,
            disclosed_ids=next_disc, capability=current.capability, monochrome=current.monochrome,
            degrade_to_plain=degrade_to_plain,
        )


def select_from_plain_text(plain_text: str, record_id: str) -> str:
    """Resolve ``source_ref`` for ``record_id`` strictly from rendered plain text (handles wrapping)."""
    tag = f"[{record_id}]"
    joined = ""
    capturing = False
    for line in plain_text.splitlines():
        if tag in line:
            joined = line
            capturing = True
        elif capturing:
            if line.startswith(("▸ [", "  [", "    detail:")):
                break
            joined += line
    if not capturing or " | " not in joined:
        raise DomainMarkError("unknown_record_id", f"{record_id!r} not found in plain text")
    return joined.rsplit(" | ", 1)[-1].strip()


def select_from_native_lines(render: DomainMarkRender, record_id: str) -> str:
    """Resolve ``source_ref`` by selecting a keyed row from the native ``StyledLine`` view."""
    if not any(ln.key == record_id for ln in render.native_lines):
        raise DomainMarkError("unknown_record_id", f"key {record_id!r} absent from native lines")
    if record_id not in render.target_map:
        raise DomainMarkError("missing_target_ref", f"no source_ref registered for {record_id!r}")
    return render.target_map[record_id]


def verify_selection_parity(
    registry: DomainMarkRegistry,
    kind: str,
    payload: Mapping[str, Any],
    record_id: str,
    *,
    width: int = 80,
    monochrome: bool = False,
) -> str:
    """Prove keyboard, plain-text, and native-line selection resolve the exact same ``source_ref``."""
    rendered = registry.render(kind, payload, width=width, focus_index=0, monochrome=monochrome)
    for _ in range(len(rendered.items)):
        cur = rendered.selected_datum()
        if cur is not None and cur.record_id == record_id:
            break
        rendered = registry.navigate(rendered, payload, "next")
    kb_ref = rendered.selected_ref()
    plain_ref = select_from_plain_text(rendered.plain_text, record_id)
    native_ref = select_from_native_lines(rendered, record_id)
    if not (kb_ref == plain_ref == native_ref):
        raise DomainMarkError("selection_parity_mismatch", f"kb={kb_ref!r} plain={plain_ref!r} native={native_ref!r}")
    return kb_ref


# ── Example Installed-Pack Registrations (zero core renderer changes) ────────


def build_craftax_terrain_map(
    payload: Mapping[str, Any],
    width: int,
    focus_index: int,
    disclosed_ids: frozenset[str],
    monochrome: bool,
) -> tuple[str, str, tuple[MarkDatum, ...], tuple[StyledLine, ...]]:
    """Spatial 2D mark: Craftax terrain grid with explicit ``(x, y)`` coords and tile keys."""
    title = _clean_text(payload.get("title", "Craftax terrain map"), "title", max_len=96)
    cols = payload.get("cols", 0)
    rows = payload.get("rows", 0)
    if type(cols) is not int or type(rows) is not int or not (1 <= cols <= _MAX_GRID_DIM and 1 <= rows <= _MAX_GRID_DIM):
        raise DomainMarkError("invalid_grid_dims", f"cols/rows must be 1..{_MAX_GRID_DIM}")
    raw_tiles = payload.get("tiles", ())
    grid = [["." for _ in range(cols)] for _ in range(rows)]
    items: list[MarkDatum] = []
    for t in raw_tiles:
        x, y = t.get("x"), t.get("y")
        if type(x) is not int or type(y) is not int or not (0 <= x < cols and 0 <= y < rows):
            raise DomainMarkError("invalid_coord", f"tile coordinate ({x!r},{y!r}) out of bounds")
        terrain = _clean_text(t.get("terrain", "unknown"), "tile.terrain", max_len=32)
        glyph = _TILE_GLYPHS.get(terrain, "?")
        val = t.get("reward_delta")
        datum = MarkDatum(
            record_id=t["id"],
            label=terrain,
            value=None if val is None else val,
            units=str(t.get("units", "reward")),
            source_ref=t["source_ref"],
            coord=(x, y),
            glyph=glyph,
            disclosure=str(t.get("note", "")),
            unavailable_reason=str(t.get("unavailable_reason", "missing")),
        )
        items.append(datum)
        grid[y][x] = glyph
    t_items = tuple(items)
    sel_coord = t_items[focus_index].coord if t_items and 0 <= focus_index < len(t_items) else None
    scale = f"grid {cols}x{rows} (x=0..{cols - 1}, y=0..{rows - 1})"
    native: list[StyledLine] = [StyledLine(ln, Style.HEADING) for ln in _fit_wrap(f"{title} · {scale}", width)]
    for y in range(rows):
        cells = [
            f"[{grid[y][x]}]" if sel_coord == (x, y) else f" {grid[y][x]} "
            for x in range(cols)
        ]
        row_str = f"y{y}: " + "".join(cells)
        native.extend(StyledLine(ln, Style.NORMAL) for ln in _fit_wrap(row_str, width))
    for idx, d in enumerate(t_items):
        sel = idx == focus_index
        st = Style.NORMAL if monochrome else (Style.ADDED if sel else Style.MUTED)
        for ln in _fit_wrap(d.plain_row(selected=sel), width):
            native.append(StyledLine(ln, st, key=d.record_id))
        if d.record_id in disclosed_ids and d.disclosure:
            for ln in _fit_wrap(f"    detail: {d.disclosure}", width):
                native.append(StyledLine(ln, Style.MUTED, key=d.record_id))
    return title, scale, t_items, tuple(native)


def build_span_timeline_mark(
    payload: Mapping[str, Any],
    width: int,
    focus_index: int,
    disclosed_ids: frozenset[str],
    monochrome: bool,
) -> tuple[str, str, tuple[MarkDatum, ...], tuple[StyledLine, ...]]:
    """Non-spatial mark: horizontal scaled span bars (DSPy compile stage / TracePress span)."""
    title = _clean_text(payload.get("title", "Compile span timeline"), "title", max_len=96)
    unit = _clean_text(payload.get("unit", "ms"), "unit", max_len=16)
    raw_spans = payload.get("spans", ())
    items: list[MarkDatum] = []
    for sp in raw_spans:
        sp_unit = sp.get("unit", unit)
        if sp_unit != unit:
            raise DomainMarkError("incompatible_units", f"span {sp.get('id')!r} [{sp_unit}] != [{unit}]")
        dur = sp.get("duration")
        items.append(MarkDatum(
            record_id=sp["id"],
            label=sp["stage"],
            value=None if dur is None else dur,
            units=unit,
            source_ref=sp["source_ref"],
            glyph="▪" if dur is not None else "⊘",
            disclosure=str(sp.get("detail", "")),
            unavailable_reason=str(sp.get("unavailable_reason", "unmeasured")),
        ))
    t_items = tuple(items)
    measured = [d.value for d in t_items if d.value is not None]
    vmax = max(measured) if measured and max(measured) > 0 else 1.0
    scale = f"linear 0..{vmax:g} {unit}"
    bar_cols = max(6, min(20, width - 30))
    native: list[StyledLine] = [StyledLine(ln, Style.HEADING) for ln in _fit_wrap(f"{title} · {scale}", width)]
    for idx, d in enumerate(t_items):
        sel = idx == focus_index
        if d.value is None:
            bar = "?" * min(4, bar_cols)
        else:
            filled = 0 if d.value <= 0 else max(1, round((d.value / vmax) * bar_cols))
            bar = ("█" if not monochrome else "#") * filled + "·" * (bar_cols - filled)
        st = Style.NORMAL if monochrome else (Style.ADDED if sel else (Style.WARNING if d.value is None else Style.NORMAL))
        line_text = f"{'▸' if sel else ' '} {d.record_id} {bar} {d.formatted_value()} | {d.source_ref}"
        for ln in _fit_wrap(line_text, width):
            native.append(StyledLine(ln, st, key=d.record_id))
        if d.record_id in disclosed_ids and d.disclosure:
            for ln in _fit_wrap(f"    detail: {d.disclosure}", width):
                native.append(StyledLine(ln, Style.MUTED, key=d.record_id))
    return title, scale, t_items, tuple(native)


def default_domain_mark_registry() -> DomainMarkRegistry:
    """Create a registry preloaded with one spatial (Craftax) and one non-spatial (DSPy) mark."""
    reg = DomainMarkRegistry()
    reg.register(DomainMarkSpec(
        kind="craftax.terrain_map",
        pack_id="craftax-pack",
        geometry="spatial_2d",
        builder=build_craftax_terrain_map,
        description="2D Craftax terrain map with coordinate navigation and tile receipts",
    ))
    reg.register(DomainMarkSpec(
        kind="dspy.compile_span",
        pack_id="dspy-pack",
        geometry="non_spatial",
        builder=build_span_timeline_mark,
        description="Scaled horizontal DSPy compile stage span timeline",
    ))
    return reg
