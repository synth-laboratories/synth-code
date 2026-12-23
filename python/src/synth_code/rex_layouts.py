"""Named Rex layouts: which Synth Code panels are open, and where. One JSON file each, made to be edited.

A layout holds panel names, places, and references to the evidence its panels showed. It cannot hold a
command, a pane ID or the evidence itself. The receipt of an applied layout is a second kind of file here: what was open before, and the key of each pane that was made.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import NewType, TypeVar, assert_never

from .companion.storage import canonical, decode, exclusive, read, replace
from .limits import LIMITS
from .rex_action_file import home
from .rex_actions import RexActionRefused
from .rex_layers import Bounds
from .rex_layout_evidence import Kept, decode_kept
from .rex_panels import Side

__all__ = [
    "Detached", "Fault", "Floating", "Layout", "LayoutName", "Moved", "Opened", "Operation", "PanelKind", "PanelName",
    "Placed", "Receipt", "Split", "Spot", "Tab", "delete", "folder", "layout_name", "load", "names", "parse", "read_receipt",
    "refuse", "same", "save", "spot_json", "write_receipt",
]

LAYOUT_SCHEMA = "synth-code.rex-layout.v1"
RECEIPT_SCHEMA = "synth-code.rex-layout-receipt.v1"
_LAYOUT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_PANEL_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")

LayoutName = NewType("LayoutName", str)
PanelName = NewType("PanelName", str)
Operation = NewType("Operation", str)
_Word = TypeVar("_Word", bound=StrEnum)


class Fault(StrEnum):
    """Every reason a layout is refused. No two causes share one."""

    NAME = "invalid_layout_name"
    MALFORMED = "malformed_layout"
    SCHEMA = "stale_layout_schema"
    UNKNOWN_FIELD = "unknown_layout_field"
    MISSING_FIELD = "missing_layout_field"
    FIELD = "invalid_layout_field"
    UNREADABLE = "unreadable_layout"
    CHANGED = "layout_file_changed"
    MISSING = "layout_missing"
    EXISTS = "layout_exists"
    TOO_MANY = "too_many_layouts"
    OFF = "layout_off"
    NOTHING_OPEN = "no_panel_open"
    NOT_APPLIED = "no_layout_applied"
    RECEIPT = "layout_receipt_damaged"
    SESSION_FLOATING = "session_pane_floating"
    EVIDENCE = "layout_evidence_changed"
    OTHER_WINDOW = "panel_in_other_window"
    KIND = "panel_kind_changed"
    FOCUSED = "panel_focused"
    NOT_A_FOLDER = "layout_store_not_a_folder"
    NEIGHBOUR = "neighbour_not_open"
    QUESTION = "question_ambiguous"
    REX_REPLY = "rex_view_damaged"
    UNDONE = "layout_undone"
    IN_DOUBT = "layout_in_doubt"


def refuse(fault: Fault, detail: str, cause: object = None) -> RexActionRefused:
    return RexActionRefused(fault, "layout", detail, cause=None if cause is None else str(cause))


class PanelKind(StrEnum):
    COMPARISON = "comparison"
    QUESTION = "question"
    EXCERPT = "excerpt"
    SCRIPT = "script"


class _Put(StrEnum):
    """The words of ``at.place`` in a file."""

    FLOAT = "float"
    RIGHT = "right"
    LEFT = "left"
    ABOVE = "above"
    BELOW = "below"
    TAB = "tab"
    DETACHED = "detached"


@dataclass(frozen=True, slots=True)
class Floating:
    bounds: Bounds
    minimized: bool


@dataclass(frozen=True, slots=True)
class Split:
    """Beside the session's own pane when ``beside`` is None, else beside that panel."""

    side: Side
    share: float
    beside: PanelName | None

    def __post_init__(self) -> None:
        if self.side is Side.FLOAT or not (math.isfinite(self.share) and 0 < self.share < 1):
            raise ValueError("a split has a side, and a share between 0 and 1")


@dataclass(frozen=True, slots=True)
class Tab:
    """Alone in a window of its own."""


@dataclass(frozen=True, slots=True)
class Detached:
    """In no window. Its program keeps running."""


Spot = Floating | Split | Tab | Detached


def same(one: Spot, other: Spot) -> bool:
    match one, other:
        case Floating(), Floating():
            return one.minimized is other.minimized and all(
                map(math.isclose, one.bounds.to_list(), other.bounds.to_list()))
        case Split(), Split():
            return (one.side, one.beside) == (other.side, other.beside) and math.isclose(one.share, other.share)
        case (Detached(), Detached()) | (Tab(), Tab()):
            return True
        case _:
            return False


@dataclass(frozen=True, slots=True)
class Placed:
    name: PanelName
    kind: PanelKind
    spot: Spot
    pin: Kept | None = None

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "panel": self.kind.value, "at": spot_json(self.spot)} | (
            {} if self.pin is None else {"pin": self.pin.to_json()})


@dataclass(frozen=True, slots=True)
class Layout:
    """Panels in the order that builds the arrangement: a panel comes after the one it is beside."""

    panels: tuple[Placed, ...]
    enabled: bool = True
    evidence: Kept | None = None  # what the panels that are not pinned show

    def __post_init__(self) -> None:
        if not 0 < len(self.panels) <= LIMITS.rex_layout_panels:
            raise refuse(Fault.FIELD, f"panels holds 1 to {LIMITS.rex_layout_panels} panels")
        split: set[PanelName] = set()
        seen: set[PanelName] = set()
        for index, panel in enumerate(self.panels):
            if panel.name in seen:
                raise refuse(Fault.FIELD, f"panels[{index}].name repeats {panel.name}")
            seen.add(panel.name)
            if isinstance(panel.spot, Split):
                if panel.spot.beside is not None and panel.spot.beside not in split:
                    raise refuse(Fault.FIELD, f"panels[{index}].at.beside names {panel.spot.beside}, "
                                              "which is not a split listed before it")
                split.add(panel.name)
            if panel.pin is not None and panel.kind is not PanelKind.COMPARISON:
                raise refuse(Fault.FIELD, f"panels[{index}].pin is for a comparison")

    def to_json(self) -> dict[str, object]:
        return {"schema": LAYOUT_SCHEMA, "enabled": self.enabled, "panels": [p.to_json() for p in self.panels]} | (
            {} if self.evidence is None else {"evidence": self.evidence.to_json()})


@dataclass(frozen=True, slots=True)
class Moved:
    """A panel that was open before the layout, and where."""

    name: PanelName
    spot: Spot


@dataclass(frozen=True, slots=True)
class Opened:
    """A panel that a layout opens. Its pane is the layout's own only while it carries this key."""

    name: PanelName
    operation: Operation


@dataclass(frozen=True, slots=True)
class Receipt:
    """``focus`` is the pane that had the keyboard focus before the first layout.

    ``showed`` and ``pins`` are the evidence a layout selected and pinned, so that only those are taken back.
    """

    layout: LayoutName
    focus: str
    rows: tuple[Moved | Opened, ...]
    showed: Kept | None = None
    pins: tuple[tuple[PanelName, Kept], ...] = ()

    def to_json(self) -> dict[str, object]:
        rows = [{"name": r.name, "opened": r.operation} if isinstance(r, Opened) else
                {"name": r.name, "before": spot_json(r.spot)} for r in self.rows]
        return {"schema": RECEIPT_SCHEMA, "layout": self.layout, "focus": self.focus, "panels": rows} | (
            {} if self.showed is None else {"showed": self.showed.to_json()}) | (
            {"pins": [{"name": name, "kept": kept.to_json()} for name, kept in self.pins]} if self.pins else {})


def spot_json(spot: Spot) -> dict[str, object]:
    match spot:
        case Floating(bounds, minimized):
            return {"place": _Put.FLOAT.value, "x": bounds.x, "y": bounds.y, "width": bounds.w, "height": bounds.h,
                    "minimized": minimized}
        case Split(side, share, beside):
            return {"place": side.value, "share": share} | ({} if beside is None else {"beside": beside})
        case Tab():
            return {"place": _Put.TAB.value}
        case Detached():
            return {"place": _Put.DETACHED.value}
        case _:
            assert_never(spot)


def _object(value: object, where: str, required: frozenset[str], optional: frozenset[str] = frozenset()) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise refuse(Fault.FIELD, f"{where} is not an object")
    if unknown := sorted(set(value) - required - optional):
        raise refuse(Fault.UNKNOWN_FIELD, f"{where} has an unknown field: {', '.join(unknown)}")
    if missing := sorted(required - set(value)):
        raise refuse(Fault.MISSING_FIELD, f"{where} needs {', '.join(missing)}")
    return value


def _list(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise refuse(Fault.FIELD, f"{where} is not a list")
    return value


def _number(row: Mapping[str, object], name: str, where: str) -> float:
    value = row[name]
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise refuse(Fault.FIELD, f"{where}.{name} is not a number from 0 to 1")
    return float(value)


def _flag(row: Mapping[str, object], name: str, where: str) -> bool:
    value = row[name]
    if type(value) is not bool:
        raise refuse(Fault.FIELD, f"{where}.{name} is not true or false")
    return value


def _panel_name(value: object, where: str) -> PanelName:
    if type(value) is not str or not _PANEL_NAME.fullmatch(value):
        raise refuse(Fault.FIELD, f"{where} is not a panel name")
    return PanelName(value)


def _word(words: type[_Word], value: object, where: str) -> _Word:
    try:
        return words(value)
    except ValueError as error:
        raise refuse(Fault.FIELD, f"{where} is not one of {', '.join(words)}", error) from error


def _spot(value: object, where: str) -> Spot:
    if not isinstance(value, dict) or "place" not in value:
        raise refuse(Fault.MISSING_FIELD, f"{where} needs place")
    place = _word(_Put, value["place"], where + ".place")
    if place in (_Put.DETACHED, _Put.TAB):
        _object(value, where, frozenset({"place"}))
        return Tab() if place is _Put.TAB else Detached()
    if place is _Put.FLOAT:
        row = _object(value, where, frozenset({"place", "x", "y", "width", "height", "minimized"}))
        x, y, width, height = (_number(row, name, where) for name in ("x", "y", "width", "height"))
        for name, start, size in (("width", x, width), ("height", y, height)):
            if size == 0 or start + size > 1:
                raise refuse(Fault.FIELD, f"{where}.{name} does not fit in the window")
        return Floating(Bounds(x, y, width, height), _flag(row, "minimized", where))
    row = _object(value, where, frozenset({"place", "share"}), frozenset({"beside"}))
    share = _number(row, "share", where)
    if not 0 < share < 1:
        raise refuse(Fault.FIELD, f"{where}.share is not between 0 and 1")
    beside = _panel_name(row["beside"], where + ".beside") if "beside" in row else None
    return Split(Side(place.value), share, beside)


def _kept(row: Mapping[str, object], name: str, where: str) -> Kept | None:
    if name not in row:
        return None
    try:
        return decode_kept(row[name])
    except ValueError as error:
        raise refuse(Fault.FIELD, f"{where}.{name} {error}", error) from error


def _document(raw: bytes, schema: str, fields: frozenset[str], damaged: Fault,
              optional: frozenset[str] = frozenset()) -> Mapping[str, object]:
    try:
        document = decode(raw)
    except ValueError as error:
        raise refuse(damaged, "The file is not one JSON object", error) from error
    if document.get("schema") != schema:
        raise refuse(Fault.SCHEMA, f'The file needs "schema": "{schema}"')
    return _object(document, "file", fields | {"schema"}, optional)


def parse(raw: bytes) -> Layout:
    """Decode one layout completely, or name the field that is wrong."""
    document = _document(raw, LAYOUT_SCHEMA, frozenset({"enabled", "panels"}), Fault.MALFORMED, frozenset({"evidence"}))
    panels = []
    for index, value in enumerate(_list(document["panels"], "panels")):
        where = f"panels[{index}]"
        row = _object(value, where, frozenset({"name", "panel", "at"}), frozenset({"pin"}))
        panels.append(Placed(_panel_name(row["name"], where + ".name"), _word(PanelKind, row["panel"], where + ".panel"),
                             _spot(row["at"], where + ".at"), _kept(row, "pin", where)))
    return Layout(tuple(panels), _flag(document, "enabled", "file"), _kept(document, "evidence", "file"))


def _parse_receipt(raw: bytes) -> Receipt:
    document = _document(raw, RECEIPT_SCHEMA, frozenset({"layout", "focus", "panels"}), Fault.RECEIPT, frozenset({"showed", "pins"}))
    if type(focus := document["focus"]) is not str:
        raise refuse(Fault.RECEIPT, "focus is not a pane")
    rows: list[Moved | Opened] = []
    for index, value in enumerate(_list(document["panels"], "panels")):
        where = f"panels[{index}]"
        row = _object(value, where, frozenset({"name"}), frozenset({"before", "opened"}))
        name = _panel_name(row["name"], where + ".name")
        match row:
            case {"opened": str(operation), **rest} if "before" not in rest:
                rows.append(Opened(name, Operation(operation)))
            case {"before": before, **rest} if "opened" not in rest:
                rows.append(Moved(name, _spot(before, where + ".before")))
            case _:
                raise refuse(Fault.RECEIPT, f"{where} needs either before or opened")
    pins = []
    for index, value in enumerate(_list(document.get("pins", []), "pins")):
        where = f"pins[{index}]"
        row = _object(value, where, frozenset({"name", "kept"}))
        pins.append((_panel_name(row["name"], where + ".name"), _kept(row, "kept", where)))
    return Receipt(layout_name(document["layout"]), focus, tuple(rows), _kept(document, "showed", "file"), tuple(pins))


def layout_name(value: object) -> LayoutName:
    if type(value) is not str or not _LAYOUT_NAME.fullmatch(value):
        raise refuse(Fault.NAME, "A layout name takes lowercase letters, digits, - and _")
    return LayoutName(value)


def folder() -> Path:
    return home() / "layouts"


def _path(name: LayoutName, store: Path | None = None) -> Path:
    return (folder() if store is None else store) / f"{name}.json"


def _bytes(path: Path) -> bytes | None:
    try:
        return read(path, limit=LIMITS.rex_layout_file_bytes)
    except (OSError, ValueError) as error:
        raise refuse(Fault.UNREADABLE, f"{path.name} cannot be read", error) from error


def _write(path: Path, before: bytes | None, after: bytes | None) -> None:
    try:
        replace(path, before, after)
    except ValueError as error:
        raise refuse(Fault.CHANGED, f"{path.name} changed while it was being written", error) from error


def names(store: Path | None = None) -> tuple[LayoutName, ...]:
    """The layouts in this person's folder, or in another one. A folder that does not exist yet holds none."""
    root = folder() if store is None else store
    if not root.exists():
        return ()
    if not root.is_dir():
        raise refuse(Fault.NOT_A_FOLDER, f"{root.name} is not a folder of layouts")
    found = sorted(path.stem for path in root.glob("*.json") if _LAYOUT_NAME.fullmatch(path.stem))
    if len(found) > LIMITS.rex_layouts:
        raise refuse(Fault.TOO_MANY, f"The layouts folder holds more than {LIMITS.rex_layouts} layouts")
    return tuple(LayoutName(name) for name in found)


def load(name: LayoutName, store: Path | None = None) -> Layout:
    if (raw := _bytes(_path(name, store))) is None:
        raise refuse(Fault.MISSING, f"There is no layout named {name}")
    return parse(raw)


def save(name: LayoutName, layout: Layout, *, overwrite: bool) -> Path:
    """Write one layout. An existing file with other contents is replaced only when asked."""
    path, raw = _path(name), (json.dumps(layout.to_json(), indent=2) + "\n").encode()
    with exclusive(folder(), "layouts"):
        before = _bytes(path)
        if before is not None and before != raw and not overwrite:
            raise refuse(Fault.EXISTS, f"A layout named {name} exists")
        if before is None and len(names()) >= LIMITS.rex_layouts:
            raise refuse(Fault.TOO_MANY, f"There are already {LIMITS.rex_layouts} layouts")
        _write(path, before, raw)
    return path


def delete(name: LayoutName) -> None:
    """Remove one file. A damaged layout can be deleted too."""
    with exclusive(folder(), "layouts"):
        path = _path(name)
        if (before := _bytes(path)) is None:
            raise refuse(Fault.MISSING, f"There is no layout named {name}")
        _write(path, before, None)


def _receipt_path(owner: str) -> Path:
    return folder() / "applied" / f"{owner}.json"


def read_receipt(owner: str) -> Receipt | None:
    """The layout applied for one session in one Rex session, or None when none is."""
    raw = _bytes(_receipt_path(owner))
    return None if raw is None else _parse_receipt(raw)


def write_receipt(owner: str, receipt: Receipt | None) -> None:
    path = _receipt_path(owner)
    _write(path, _bytes(path), None if receipt is None else canonical(receipt.to_json()))
