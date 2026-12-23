"""``synth.notebook-widget.v1``: a small tool an agent wrote, kept in one notebook block.

Its panels take their rows from the same sources a view reads. Its Lua script has the block API
and nothing else: ``synth.block`` can filter, sort, select and propose a message. The definition
grants nothing. A script starts only when a person runs that exact code (``notebook_widget_runtime``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from .limits import LIMITS
from .notebook_outline import block_metadata
from .notebook_project import Block, Page, new_id
from .notebook_views_codec import decode_view, encode_view
from .notebook_views_document import ViewEdit, strict_json
from .notebook_views_document import review_text as view_review_text
from .notebook_views_schema import VIEW_SCHEMA, TableBlock, View
from .notebook_views_store import dump

__all__ = (
    "WIDGET_SCHEMA", "PanelStyle", "Widget", "WidgetError", "WidgetErrorCode", "WidgetPanel", "WidgetStage",
    "block_review_text", "capture_widget_edit", "code_revision", "decode_widget", "encode_widget", "find_widget",
    "holds_widget", "read_widget", "script_keys", "widget_revision", "write_widget",
)

WIDGET_SCHEMA = "synth.notebook-widget.v1"
_KEY = "widget"
_KEYBIND_NAME = "keybind"
_KEYBIND = re.compile(rf"synth\s*\.\s*{_KEYBIND_NAME}\s*\(")
_KEY_NAME = re.compile(r"""\s*(?P<q>["'])(?P<name>[^"'\\\n]+)(?P=q)\s*,""")
_KEY_TITLE = re.compile(r"""description\s*=\s*(?P<q>["'])(?P<title>[^"'\\\n]*)(?P=q)""")
_PANELS_MAX = LIMITS.notebook_widgets_schema_panels_max
_SCRIPT_BYTES_MAX = LIMITS.notebook_widgets_schema_script_bytes_max
_METADATA_MAX = LIMITS.notebook_widgets_schema_metadata_max
_PANEL_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
_PANEL = frozenset({"id", "title", "style", "unit", "source", "label", "value"})
_ROWS = frozenset({"where", "sort", "limit"})


class WidgetErrorCode(StrEnum):
    INVALID = "widget_invalid"
    TOO_LARGE = "widget_too_large"
    MISSING = "widget_missing"
    CHANGED = "widget_changed"
    CODE_CHANGED = "widget_code_changed"
    NOT_RUNNING = "widget_not_running"
    DATA_UNAVAILABLE = "widget_data_unavailable"
    NO_MESSAGE = "widget_no_message"
    AGENT_REFUSED = "widget_agent_refused"
    STORAGE = "widget_storage_unavailable"
    UNKNOWN_ACTION = "widget_operation_unknown"


class WidgetStage(StrEnum):
    DECODE = "decode"
    AUTHORIZE = "authorize"
    REVIEW = "review"
    STORE = "store"
    RUN = "run"


class WidgetError(ValueError):
    """A refusal that names its service, stage and cause."""

    service = "notebook_widgets"

    def __init__(self, code: WidgetErrorCode, stage: WidgetStage, detail: str, *, cause: str | None = None) -> None:
        self.code, self.stage, self.detail, self.cause = code, stage, detail, cause
        suffix = "" if cause is None else f" (cause: {cause})"
        super().__init__(f"{code}: {self.service}/{stage}: {detail}{suffix}")


class PanelStyle(StrEnum):
    BARS = "bars"
    METRICS = "metrics"
    TABLE = "table"


@dataclass(frozen=True, slots=True)
class WidgetPanel:
    id: str
    title: str
    style: PanelStyle
    unit: str


@dataclass(frozen=True, slots=True)
class Widget:
    """``data`` is a view with one table for each panel, in the same order: a label column and a value column."""

    title: str
    panels: tuple[WidgetPanel, ...]
    data: View
    script: str


def _invalid(detail: str) -> WidgetError:
    return WidgetError(WidgetErrorCode.INVALID, WidgetStage.DECODE, detail)


def _line(value: object, label: str, maximum: int, *, empty: bool = False) -> str:
    if (
        not isinstance(value, str) or len(value) > maximum or not value.isprintable()
        or not (value.strip() or empty and value == "")
    ):
        raise _invalid(f"{label} must be one line of at most {maximum} characters")
    return value


def _panel(raw: object) -> tuple[WidgetPanel, dict[str, object]]:
    if not isinstance(raw, dict) or not _PANEL <= raw.keys() <= _PANEL | _ROWS:
        raise _invalid("a panel has id, title, style, unit, source, label and value, and may have where, sort and limit")
    name = raw["id"]
    if not isinstance(name, str) or _PANEL_ID.fullmatch(name) is None:
        raise _invalid("a panel id is a lowercase word")
    if raw["style"] not in {str(style) for style in PanelStyle}:
        raise _invalid("a panel style is bars, metrics or table")
    panel = WidgetPanel(
        name, _line(raw["title"], "a panel title", 96), PanelStyle(raw["style"]),
        _line(raw["unit"], "a unit", 16, empty=True),
    )
    rows = {key: raw[key] for key in _ROWS if key in raw}
    return panel, {"kind": "table", "source": raw["source"], "columns": [raw["label"], raw["value"]], **rows}


def _script(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value or value.startswith("\x1b"):
        raise _invalid("script must be Lua text")
    if len(value.encode()) > _SCRIPT_BYTES_MAX:
        raise WidgetError(WidgetErrorCode.TOO_LARGE, WidgetStage.DECODE, f"a script holds at most {_SCRIPT_BYTES_MAX} bytes")
    return value


def decode_widget(raw: object) -> Widget:
    """The one decoder. ``decode_view`` checks the sources, columns, filters and order."""
    if not isinstance(raw, dict) or raw.keys() != {"schema", "title", "sources", "panels", "script"}:
        raise _invalid("a widget has schema, title, sources, panels and script")
    if raw["schema"] != WIDGET_SCHEMA:
        raise _invalid(f"this build reads {WIDGET_SCHEMA}")
    panels = raw["panels"]
    if not isinstance(panels, list) or not 1 <= len(panels) <= _PANELS_MAX:
        raise _invalid(f"a widget has 1 to {_PANELS_MAX} panels")
    decoded = [_panel(panel) for panel in panels]
    if len({panel.id for panel, _ in decoded}) != len(decoded):
        raise _invalid("panel ids must be distinct")
    title = _line(raw["title"], "a title", 240)
    data = decode_view({
        "schema": VIEW_SCHEMA, "title": title, "sources": raw["sources"], "controls": [],
        "blocks": [block for _, block in decoded],
    })
    return Widget(title, tuple(panel for panel, _ in decoded), data, _script(raw["script"]))


def _tables(widget: Widget) -> tuple[TableBlock, ...]:
    return tuple(block for block in widget.data.blocks if isinstance(block, TableBlock))


def encode_widget(widget: Widget) -> dict[str, object]:
    encoded = encode_view(widget.data)
    blocks = encoded["blocks"]
    assert isinstance(blocks, list)
    panels = []
    for panel, table, block in zip(widget.panels, _tables(widget), blocks, strict=True):
        label, value = table.columns
        panels.append({
            "id": panel.id, "title": panel.title, "style": str(panel.style), "unit": panel.unit,
            "source": table.source, "label": str(label), "value": str(value),
            **{key: block[key] for key in sorted(_ROWS) if key in block},
        })
    return {
        "schema": WIDGET_SCHEMA, "title": widget.title, "sources": encoded["sources"], "panels": panels,
        "script": widget.script,
    }


def _digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(dump(value).encode()).hexdigest()


def widget_revision(widget: Widget) -> str:
    return _digest(encode_widget(widget))


def code_revision(widget: Widget) -> str:
    """What a person approves when they press Run: the script, and which data it can read.

    New numbers in the same source keep it. A changed line, panel or source does not.
    """
    encoded = encode_widget(widget)
    sources = [(str(source.kind), source.id, source.locator) for source in widget.data.sources]
    return _digest({"script": widget.script, "panels": encoded["panels"], "sources": sources})


@dataclass(frozen=True, slots=True)
class ScriptKeys:
    """The keys a script names, read from its text. ``unread`` counts every other mention of a keybind, so none is only said of none."""

    named: tuple[tuple[str, str], ...]
    unread: int


def script_keys(script: str) -> ScriptKeys:
    code = "\n".join(line for line in script.split("\n") if not line.lstrip().startswith("--"))
    parts = _KEYBIND.split(code)[1:]
    named = []
    for part in parts:
        if (key := _KEY_NAME.match(part)) is None:
            continue
        title = _KEY_TITLE.search(part)
        named.append((key["name"], "" if title is None else title["title"]))
    return ScriptKeys(tuple(named), script.count(_KEYBIND_NAME) - len(named))


def holds_widget(block: Block) -> bool:
    return _KEY in block_metadata(block)


def read_widget(block: Block) -> Widget:
    stored = block_metadata(block).get(_KEY)
    if not isinstance(stored, dict) or "title" in stored:
        raise _invalid("the block holds no widget")
    return decode_widget({**stored, "title": block.text})


def write_widget(block: Block | None, widget: Widget) -> Block:
    stored = encode_widget(widget)
    del stored["title"]
    base = Block(new_id(), widget.title) if block is None else block
    metadata = dump({**block_metadata(base), _KEY: stored})
    if len(metadata) > _METADATA_MAX:
        raise WidgetError(WidgetErrorCode.TOO_LARGE, WidgetStage.DECODE, "the widget does not fit in one block")
    return replace(base, text=widget.title, metadata=metadata)


def find_widget(pages: Sequence[Page], widget_id: object) -> tuple[Page, Block, Widget]:
    for page in pages:
        for block in page.blocks:
            if block.id == widget_id and holds_widget(block):
                return page, block, read_widget(block)
    raise WidgetError(WidgetErrorCode.MISSING, WidgetStage.STORE, "no widget has this ID")


def capture_widget_edit(pages: Sequence[Page], target: str, after: str) -> tuple[str, Block | None, Block]:
    """Page, block before and block after. A new widget joins the page of its target block."""
    edit = strict_json(after)
    match edit:
        case {"operation": ViewEdit.CREATE.value, "widget": raw, **rest} if not rest:
            page = next((page for page in pages if any(block.id == target for block in page.blocks)), None)
            if page is None:
                raise WidgetError(WidgetErrorCode.MISSING, WidgetStage.REVIEW, "no block has this ID")
            return page.id, None, write_widget(None, decode_widget(raw))
        case {"operation": ViewEdit.UPDATE.value, "expected_revision": expected, "widget": raw, **rest} if not rest:
            page, block, current = find_widget(pages, target)
            if expected != widget_revision(current):
                raise WidgetError(WidgetErrorCode.CHANGED, WidgetStage.REVIEW, "the widget changed since it was read")
            return page.id, block, write_widget(block, decode_widget(raw))
    raise WidgetError(WidgetErrorCode.INVALID, WidgetStage.REVIEW, "a widget edit creates or updates one widget")


def block_review_text(block: Mapping[str, object]) -> str:
    """What a review shows for a structured block. Every line of a script is on its own line."""
    metadata = str(block["metadata"])
    stored = json.loads(metadata).get(_KEY) if metadata else None
    if not isinstance(stored, dict):
        return view_review_text(block)
    lines = [str(block["text"])]
    for part in ("sources", "panels"):
        for item in stored[part]:
            shown = (f"{key} {value if isinstance(value, str) else dump(value)}" for key, value in sorted(item.items()))
            lines.append(f"{part[:-1]} {' · '.join(shown)}")
    return "\n".join((*lines, "script", *str(stored["script"]).splitlines()))
