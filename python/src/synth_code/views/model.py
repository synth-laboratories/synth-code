"""Surface-neutral view inputs and rendered slot records."""

from __future__ import annotations

import importlib.util
import json
import math
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from enum import StrEnum
from typing import Any, overload

from synth_glyph.widgets.model import Density, Health, Style, StyledLine

from synth_code.limits import LIMITS

__all__ = [
    "FRAME_IR_SCHEMA",
    "MAX_LINE_SPANS",
    "RGB",
    "VALID_SPAN_ROLES",
    "Capture",
    "CellLine",
    "CellSpan",
    "Cursor",
    "CursorBinding",
    "Density",
    "Extent",
    "FrameIRValidationError",
    "Health",
    "Layout",
    "Placement",
    "RenderedFrame",
    "RenderedSlot",
    "Slot",
    "SlotFault",
    "Style",
    "StyledLine",
    "Tiling",
    "ViewFrame",
    "ViewMount",
    "Viewport",
    "line_spans",
    "validate_frame_ir",
]

RGB = tuple[int, int, int]
FRAME_IR_SCHEMA = "synth.glyph-frame-ir.v1"
MAX_LINE_SPANS = LIMITS.view_line_spans_max
_MAX_FRAME_IR_DEPTH = LIMITS.view_frame_ir_depth_max
_MAX_FRAME_IR_ITEMS = LIMITS.view_frame_ir_items_max
_MAX_FRAME_IR_TEXT_LEN = LIMITS.view_frame_ir_text_chars_max
_ANSI_INTRODUCERS = ("\x1b", "\x9b", "\x9d")
_FRAME_IR_SCENE_KEYS = frozenset(
    {
        "schema",
        "title",
        "tabs",
        "active_tab",
        "badge",
        "root",
        "footer_left",
        "footer_right",
        "cursor",
    }
)
_FRAME_IR_SEMANTIC_ROLES = frozenset(
    {
        "bg",
        "bar",
        "surface",
        "ink",
        "soft",
        "muted",
        "rule",
        "accent",
        "accent_hi",
        "good",
        "info",
        "steel",
        "warn",
        "crit",
        "magenta",
    }
)
VALID_SPAN_ROLES: frozenset[str] = _FRAME_IR_SEMANTIC_ROLES | frozenset(
    style.value for style in Style
)


class FrameIRValidationError(ValueError):
    """Typed failure for malformed or unsafe FrameIR v1 payloads."""

    def __init__(self, cause: str, message: str) -> None:
        super().__init__(message)
        self.cause = cause


def _validate_rgb_tuple(value: object, label: str) -> None:
    if (
        not isinstance(value, tuple)
        or len(value) != 3
        or not all(type(channel) is int and 0 <= channel <= 255 for channel in value)
    ):
        raise ValueError(f"{label} must be a 3-tuple of ints in 0..255, got {value!r}")


def _check_frame_ir_text(value: str, path: str) -> str:
    if len(value) > _MAX_FRAME_IR_TEXT_LEN:
        raise FrameIRValidationError(
            "frame_ir_text_limit",
            f"frame_ir text at {path} exceeds {_MAX_FRAME_IR_TEXT_LEN} chars",
        )
    for introducer in _ANSI_INTRODUCERS:
        if introducer in value:
            raise FrameIRValidationError(
                "frame_ir_raw_ansi",
                f"raw ANSI escape forbidden in frame_ir at {path}",
            )
    return str(value) if type(value) is not str else value


def _normalize_frame_ir_tree(root: Mapping[str, Any]) -> dict[str, Any]:
    """Iteratively validate and clone a FrameIR mapping into JSON-native types."""
    out: dict[str, Any] = {}
    stack: list[tuple[object, object, str, str | int, int]] = []
    seen = 1
    for key, value in reversed(list(root.items())):
        stack.append((out, value, "frame_ir", key, 1))
    while stack:
        container, value, parent_path, slot, depth = stack.pop()
        if depth > _MAX_FRAME_IR_DEPTH:
            raise FrameIRValidationError(
                "frame_ir_depth",
                f"frame_ir nesting exceeds {_MAX_FRAME_IR_DEPTH} at {parent_path}",
            )
        seen += 1
        if seen > _MAX_FRAME_IR_ITEMS:
            raise FrameIRValidationError(
                "frame_ir_size",
                f"frame_ir exceeds {_MAX_FRAME_IR_ITEMS} items",
            )
        if isinstance(container, dict):
            if not isinstance(slot, str):
                raise FrameIRValidationError(
                    "frame_ir_type",
                    f"frame_ir object key must be str at {parent_path}",
                )
            clean_key = _check_frame_ir_text(slot, f"{parent_path}.<key>")
            path = f"{parent_path}.{clean_key}"
        else:
            clean_key = slot
            path = f"{parent_path}[{slot}]"

        if value is None or type(value) is bool or type(value) is int:
            normalized: Any = value
        elif type(value) is float:
            if not math.isfinite(value):
                raise FrameIRValidationError(
                    "frame_ir_non_finite",
                    f"non-finite float in frame_ir at {path}",
                )
            normalized = value
        elif isinstance(value, str):
            normalized = _check_frame_ir_text(value, path)
        elif isinstance(value, Mapping):
            child_dict: dict[str, Any] = {}
            normalized = child_dict
            for child_key, child_value in reversed(list(value.items())):
                stack.append((child_dict, child_value, path, child_key, depth + 1))
        elif isinstance(value, (list, tuple)):
            child_list: list[Any] = [None] * len(value)
            normalized = child_list
            for index in range(len(value) - 1, -1, -1):
                stack.append((child_list, value[index], path, index, depth + 1))
        else:
            raise FrameIRValidationError(
                "frame_ir_type",
                f"unsupported type {type(value).__name__} in frame_ir at {path}",
            )

        if isinstance(container, dict):
            container[clean_key] = normalized
        else:
            assert isinstance(container, list) and isinstance(clean_key, int)
            container[clean_key] = normalized
    return out


def validate_frame_ir(raw: object) -> dict[str, Any]:
    """Validate and normalize a ``synth.glyph-frame-ir.v1`` payload (rejects raw ANSI)."""
    source = asdict(raw) if is_dataclass(raw) and not isinstance(raw, type) else raw
    if not isinstance(source, Mapping):
        raise FrameIRValidationError("frame_ir_type", "frame_ir must be a JSON object")
    schema = source.get("schema")
    if not isinstance(schema, str) or schema != FRAME_IR_SCHEMA:
        raise FrameIRValidationError(
            "frame_ir_schema",
            f"unsupported frame_ir schema {schema!r}; expected {FRAME_IR_SCHEMA!r}",
        )
    normalized = _normalize_frame_ir_tree(source)
    if set(normalized) != _FRAME_IR_SCENE_KEYS:
        raise FrameIRValidationError(
            "frame_ir_shape",
            f"frame_ir keys {sorted(normalized)} do not match {sorted(_FRAME_IR_SCENE_KEYS)}",
        )
    for field_name in ("title", "active_tab", "badge", "footer_left", "footer_right"):
        if not isinstance(normalized[field_name], str):
            raise FrameIRValidationError(
                "frame_ir_type", f"frame_ir.{field_name} must be a string"
            )
    tabs = normalized["tabs"]
    if not isinstance(tabs, list) or any(
        not isinstance(tab, list)
        or len(tab) != 2
        or not isinstance(tab[0], str)
        or not isinstance(tab[1], str)
        for tab in tabs
    ):
        raise FrameIRValidationError("frame_ir_type", "frame_ir.tabs must be [key, label] pairs")
    if not isinstance(normalized["root"], dict) or not isinstance(normalized["cursor"], dict):
        raise FrameIRValidationError("frame_ir_type", "frame_ir.root and cursor must be objects")
    if importlib.util.find_spec("synth_glyph.studio") is not None:
        from synth_glyph.studio.ir import FrameError, scene_from_json

        try:
            scene_from_json(json.dumps(normalized, allow_nan=False))
        except (FrameError, KeyError, TypeError, ValueError) as exc:
            raise FrameIRValidationError("frame_ir_invalid", str(exc)) from exc
    return normalized


@dataclass(frozen=True, slots=True)
class CellSpan(StyledLine):
    """Typed styled text segment preserving semantic style/role, RGB color, and text attributes."""

    fg_rgb: RGB | None = None
    bg_rgb: RGB | None = None
    bold: bool = False
    dim: bool = False
    italic: bool = False
    underline: bool = False
    role: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise TypeError("CellSpan text must be str")
        if not isinstance(self.style, Style):
            raise TypeError("CellSpan style must be a Style enum member")
        if self.key is not None and not isinstance(self.key, str):
            raise TypeError("CellSpan key must be str or None")
        if self.fg_rgb is not None:
            _validate_rgb_tuple(self.fg_rgb, "fg_rgb")
        if self.bg_rgb is not None:
            _validate_rgb_tuple(self.bg_rgb, "bg_rgb")
        for flag_name in ("bold", "dim", "italic", "underline"):
            if type(getattr(self, flag_name)) is not bool:
                raise TypeError(f"CellSpan.{flag_name} must be bool")
        if self.role is not None:
            if not isinstance(self.role, str) or self.role not in VALID_SPAN_ROLES:
                raise ValueError(f"unknown CellSpan role: {self.role!r}")
            if type(self.role) is not str:
                object.__setattr__(self, "role", str(self.role))

    def has_rich_attrs(self) -> bool:
        return (
            self.fg_rgb is not None
            or self.bg_rgb is not None
            or self.bold
            or self.dim
            or self.italic
            or self.underline
            or self.role is not None
        )


@dataclass(frozen=True, slots=True)
class CellLine(StyledLine):
    """A display line with existing semantic styles on bounded text segments."""

    spans: tuple[StyledLine, ...] = ()

    @classmethod
    def compose(
        cls,
        *spans: StyledLine,
        style: Style = Style.NORMAL,
        key: str | None = None,
    ) -> CellLine:
        return cls("".join(span.text for span in spans), style=style, key=key, spans=spans)


def line_spans(line: StyledLine) -> tuple[StyledLine, ...]:
    return line.spans if isinstance(line, CellLine) else (line,)


@dataclass(frozen=True, slots=True)
class RenderedFrame:
    """Typed renderer result pairing bounded display lines with an optional FrameIR v1 scene."""

    lines: tuple[StyledLine, ...]
    frame_ir: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.lines, tuple):
            raise TypeError("RenderedFrame.lines must be a tuple of StyledLine")
        if self.frame_ir is not None:
            object.__setattr__(self, "frame_ir", validate_frame_ir(self.frame_ir))

    def __iter__(self) -> Iterator[StyledLine]:
        return iter(self.lines)

    def __len__(self) -> int:
        return len(self.lines)

    @overload
    def __getitem__(self, index: int) -> StyledLine: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[StyledLine, ...]: ...

    def __getitem__(self, index: int | slice) -> StyledLine | tuple[StyledLine, ...]:
        return self.lines[index]


class Slot(StrEnum):
    INLINE = "transcript.inline"
    COMPOSER_TOP = "composer.top"
    RIGHT_TOP = "right.top"
    RIGHT_BOTTOM = "right.bottom"
    FOOTER = "footer"
    REX_RIGHT = "rex.split[right]"
    REX_BELOW = "rex.split[below]"


class Tiling(StrEnum):
    BALANCED = "balanced"
    COMPACT = "compact"
    SUBAGENT_SWARM = "subagent-swarm"
    HARBOR_EVAL = "harbor-eval"
    HILLCLIMB_DASHBOARD = "hillclimb-dashboard"
    REX_DUAL = "rex-dual"


class SlotFault(StrEnum):
    SOURCE_MISSING = "source_missing"
    SOURCE_INVALID = "source_invalid"
    VIEW_FAILED = "view_failed"


@dataclass(frozen=True, slots=True)
class Cursor:
    channel: str
    key: str


# A pair cursor ``<left>|<right>`` asks a consuming view to compare ``right`` against ``left``
# (the Hillclimb case compare). Row keys never hold the separator; a view that keys its own rows
# by single ids highlights the pair's ``right`` side (``pair_selection``).
PAIR_SEPARATOR = "|"


def pair_cursor(left: str, right: str) -> str:
    """The cursor value pairing ``right`` with the anchor ``left``; consumers validate it."""
    return f"{left}{PAIR_SEPARATOR}{right}"


def pair_selection(key: str | None) -> str | None:
    """The row a cursor selects in a single-id table: a pair's right side, else ``key``."""
    if key is None or PAIR_SEPARATOR not in key:
        return key
    return key.rpartition(PAIR_SEPARATOR)[2] or None


@dataclass(frozen=True, slots=True)
class CursorBinding:
    channel: str


@dataclass(frozen=True, slots=True)
class ViewMount:
    view_id: str
    source_id: str
    slot: Slot
    density: Density = Density.FULL
    consumes: CursorBinding | None = None
    emits: CursorBinding | None = None
    full_rows: int | None = None
    # The width the view keys its layout tier on, when the host's chrome makes the panel
    # narrower than the terminal the user sees (the full-screen source viewer).
    tier_columns: int | None = None
    comparison: dict | None = None
    inspecting_comparison: bool = False
    review_criterion: str | None = None
    review_checks: dict | None = None

    def __post_init__(self) -> None:
        if self.full_rows is not None and (
            type(self.full_rows) is not int or not 1 <= self.full_rows < 2**32
        ):
            raise ValueError("full_rows must be a positive 32-bit integer")
        if self.tier_columns is not None and (
            type(self.tier_columns) is not int or not 0 <= self.tier_columns < 2**16
        ):
            raise ValueError("tier_columns must be a 16-bit nonnegative integer")



_MAX_MOUNTS = LIMITS.plugin_host_mounts_max
_MAX_CURSORS = LIMITS.plugin_host_layout_cursors_max


@dataclass(frozen=True, slots=True)
class Layout:
    revision: int
    tiling: Tiling
    mounts: tuple[ViewMount, ...]
    cursors: tuple[Cursor, ...] = ()

    def __post_init__(self) -> None:
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError(f"layout revision must be a nonnegative integer, got {self.revision}")
        if len(self.mounts) > _MAX_MOUNTS:
            raise ValueError(f"layout has {len(self.mounts)} mounts, maximum {_MAX_MOUNTS}")
        if len(self.cursors) > _MAX_CURSORS:
            raise ValueError(f"layout has {len(self.cursors)} cursors, maximum {_MAX_CURSORS}")
        channels = {cursor.channel for cursor in self.cursors}
        if len(channels) != len(self.cursors):
            raise ValueError("layout cursor channels must be unique")


@dataclass(frozen=True, slots=True)
class Extent:
    columns: int
    rows: int

    def __post_init__(self) -> None:
        if self.columns < 0 or self.rows < 0:
            raise ValueError(f"extent must be nonnegative, got {self.columns}×{self.rows}")


@dataclass(frozen=True, slots=True)
class Viewport:
    """Writable capacities supplied by the adapter, excluding composer and approvals.

    Inline capacity counts only rows the transcript adapter can allocate to views.
    Side slots share the screen's height, and Rex extents describe existing panes.
    """

    columns: int
    rows: int
    transcript_width: int
    transcript_rows: int
    composer_top_rows: int
    footer_rows: int
    right_width: int = 0
    rex_right: Extent | None = None
    rex_below: Extent | None = None
    right_rows: int | None = None

    def __post_init__(self) -> None:
        columns = self.transcript_width + self.right_width
        rows = self.transcript_rows + self.composer_top_rows + self.footer_rows
        if (
            min(
                self.columns,
                self.rows,
                self.transcript_width,
                self.right_width,
                self.transcript_rows,
                self.composer_top_rows,
                self.footer_rows,
            )
            < 0
            or columns > self.columns
            or rows > self.rows
        ):
            raise ValueError(
                f"view areas {columns}×{rows} exceed viewport {self.columns}×{self.rows} "
                "or a dimension is negative"
            )
        if self.right_rows is not None and not 0 <= self.right_rows <= self.rows:
            raise ValueError(f"side rows must be in 0..{self.rows}, got {self.right_rows}")


@dataclass(frozen=True, slots=True)
class Placement:
    slot: Slot
    row: int
    columns: int
    rows: int
    density: Density


@dataclass(frozen=True, slots=True)
class Capture:
    view_revision: int
    source_seq: int | None
    view_id: str
    source_id: str


@dataclass(frozen=True, slots=True)
class RenderedSlot:
    mount: ViewMount
    placement: Placement
    capture: Capture
    lines: tuple[StyledLine, ...]
    health: Health
    fault: SlotFault | None = None
    selectable_keys: tuple[str, ...] = ()
    frame_ir: Mapping[str, Any] | None = None

    @property
    def slot(self) -> Slot:
        """The requested slot, which survives viewport degradation."""
        return self.mount.slot

    def select(self, key: str) -> Cursor | None:
        if self.mount.emits is None or key not in self.selectable_keys:
            return None
        return Cursor(self.mount.emits.channel, key)


@dataclass(frozen=True, slots=True)
class ViewFrame:
    revision: int
    slots: tuple[RenderedSlot, ...]
    hidden: tuple[ViewMount, ...]
