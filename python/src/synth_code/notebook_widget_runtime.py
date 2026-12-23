"""Run one widget's script for the person who approved that exact code.

Actor: the notebook's owner. Operation: run an agent's script. Protected: the notebook, its files, the
account and the network. Authority: the owner's Run, kept in the owner's store against the code revision.
The script gets copies of the panels it declared and queues block calls. ``PanelScripts`` applies each one
with the authority of a click, so a script cannot approve, send, write a note or read a file.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from .block_keys import BoundKey
from .block_lua import PanelScripts, ScriptReport, ScriptState, load_script
from .block_store import BlockStore, SurfaceId, first_payload, surface_id
from .blocks import METHODS, Block, BlockId, Panel, describe, new_block
from .limits import LIMITS
from .notebook_views_evaluate import decode_values, evaluate
from .notebook_views_sources import Resolved
from .notebook_views_store import dump
from .notebook_widgets_schema import Widget, WidgetError, WidgetErrorCode, WidgetPanel, WidgetStage, code_revision
from .surface_graph import (
    ActorKind,
    SurfaceGraphStore,
    SurfaceIntent,
    SurfaceKind,
    SurfaceRole,
    SurfaceVisibility,
    TrustState,
)
from .surface_lua import LuaScriptSource

__all__ = ("RunState", "WidgetPanels", "WidgetRuntime", "widget_panels")

_RUN_SCHEMA = "synth.notebook-widget-run.v1"
_RUN_BYTES_MAX = LIMITS.notebook_widget_runtime_run_bytes_max
_SCRIPT_NAME = "widget.lua"
# A script that filters a panel must find every row a study of this size has. ``shown`` and ``matched`` say when not.
_ROWS_MAX = LIMITS.notebook_widget_runtime_rows_max
_LABEL_BYTES = LIMITS.notebook_widget_runtime_label_bytes
_VALUE_CHARS = LIMITS.notebook_widget_runtime_value_chars
# What stops a script, for the person who decides about it. `lua_host` and `block_lua` enforce these same limits.
_SCRIPT_LIMITS = {
    "steps": LIMITS.surface_lua_instructions, "seconds": LIMITS.surface_lua_seconds,
    "memory_bytes": LIMITS.surface_lua_memory_bytes,
}


class RunState(StrEnum):
    """``stopped``: this code has not been run by its owner. The panels still show their rows."""

    STOPPED = "stopped"
    RUNNING = "running"
    FAILED = "failed"
    NO_INTERPRETER = "no_interpreter"


@dataclass(frozen=True, slots=True)
class WidgetPanels:
    """The rows the sources give now, and how many rows each panel left out."""

    panels: tuple[tuple[WidgetPanel, Panel], ...]
    counts: Mapping[str, Mapping[str, object]]


def _clip(text: str, maximum: int) -> str:
    """One printable line. A longer text ends in an ellipsis, so nobody takes it for the whole."""
    shown = "".join(char if char.isprintable() else " " for char in text).strip() or "(blank)"
    if len(shown.encode()) <= maximum:
        return shown
    return shown.encode()[: maximum - 3].decode(errors="ignore").rstrip() + "…"


def _value(cell: Mapping[str, object]) -> int | float | str:
    """A missing value keeps its reason as text. The block API never counts text as a number."""
    if "absent" in cell:
        return _clip(str(cell["absent"]), _VALUE_CHARS)
    value = cell["value"]
    if type(value) in (int, float):
        return value  # type: ignore[return-value]
    return _clip("yes" if value is True else "no" if value is False else str(value), _VALUE_CHARS)


def _label(cell: Mapping[str, object]) -> str:
    return _clip(str(cell["absent"] if "absent" in cell else cell["value"]), _LABEL_BYTES)


def widget_panels(widget: Widget, sources: Mapping[str, Resolved]) -> WidgetPanels | None:
    """None when a source cannot be read. The caller shows each source's state instead of old rows."""
    if any(source.rows is None for source in sources.values()):
        return None
    panels, counts = [], {}
    tables = evaluate(widget.data, sources, decode_values(widget.data, {}))
    for panel, table in zip(widget.panels, tables, strict=True):
        label, value = table["columns"]
        rows = [
            {"label": _label(row["cells"][label]), "value": _value(row["cells"][value])}
            for row in table["rows"][:_ROWS_MAX]
        ]
        counts[panel.id] = {"shown": len(rows), "matched": table["matched"], "total": table["total"]}
        panels.append((panel, Panel.decode({
            "title": panel.title, "subtitle": "", "style": str(panel.style), "unit": panel.unit, "rows": rows,
        })))
    return WidgetPanels(tuple(panels), counts)


def _native(panel: Panel) -> dict[str, object]:
    return {
        "subtitle": panel.subtitle, "unit": panel.unit, "style": panel.kind.value.removeprefix("synth."),
        "rows": [{"label": row.label, "value": row.value} for row in panel.rows],
    }


@dataclass(frozen=True, slots=True)
class _Run:
    """One approval, and what the script last did wrong."""

    code: str
    keys: tuple[BoundKey, ...]
    report: ScriptReport

    def wire(self) -> dict[str, object]:
        return {"schema": _RUN_SCHEMA, "code": self.code, "keys": [key.to_json() for key in self.keys],
                "report": self.report.to_json()}

    @classmethod
    def decode(cls, raw: object) -> _Run:
        match raw:
            case {"schema": str(schema), "code": str(code), "keys": list(keys), "report": report, **rest} if (
                    not rest and schema == _RUN_SCHEMA):
                return cls(code, tuple(map(BoundKey.decode, keys)), ScriptReport.decode(report))
        raise ValueError("a run has the wrong fields")

    @property
    def state(self) -> RunState:
        match self.report.scripts[0].state:
            case ScriptState.READY:
                return RunState.RUNNING
            case ScriptState.NO_INTERPRETER:
                return RunState.NO_INTERPRETER
            case ScriptState.FAILED | ScriptState.OFF | ScriptState.WAITING:
                return RunState.FAILED


class WidgetRuntime:
    """The person's side of one widget: its approval, its panels' views and its last errors."""

    def __init__(self, owner: Path, project_id: str, widget_id: str, widget: Widget) -> None:
        # Both IDs come from a project file, so neither becomes a path.
        name = hashlib.sha256(json.dumps([project_id, widget_id]).encode()).hexdigest()[:32]
        self._root = owner / "notebook-widgets" / name
        self._file = self._root / "run.json"
        self._widget = widget
        self._script = LuaScriptSource(_SCRIPT_NAME, widget.script, "project")
        self._blocks = BlockStore(SurfaceGraphStore(self._root / "panels.json"))

    def _saved(self) -> _Run | None:
        """The approval of this exact code. An approval of any other code is no approval."""
        try:
            descriptor = os.open(self._file, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise self._storage(exc) from exc
        with os.fdopen(descriptor, "rb") as source:
            raw = source.read(_RUN_BYTES_MAX + 1)
        try:
            if len(raw) > _RUN_BYTES_MAX:
                raise ValueError("a run is too large")
            run = _Run.decode(json.loads(raw))
        except (ValueError, RecursionError) as exc:
            raise self._storage(exc) from exc
        return run if run.code == code_revision(self._widget) else None

    @property
    def state(self) -> RunState:
        run = self._saved()
        return RunState.STOPPED if run is None else run.state

    def _storage(self, exc: Exception) -> WidgetError:
        return WidgetError(
            WidgetErrorCode.STORAGE, WidgetStage.STORE, "the widget's run could not be read or kept",
            cause=type(exc).__name__,
        )

    def _keep(self, run: _Run) -> _Run:
        pending = self._root / f".run.{secrets.token_hex(4)}"
        try:
            descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as out:
                out.write(dump(run.wire()))
            os.replace(pending, self._file)
        except OSError as exc:
            raise self._storage(exc) from exc
        return run

    def start(self, approved: object, panels: WidgetPanels) -> dict[str, object]:
        """Run the code the person saw. A different code revision is refused and changes nothing."""
        code = code_revision(self._widget)
        if approved != code:
            raise WidgetError(WidgetErrorCode.CODE_CHANGED, WidgetStage.RUN, "the script is not the one that was shown")
        self.stop()
        try:
            self._root.parent.mkdir(mode=0o700, exist_ok=True)
            self._root.mkdir(mode=0o700)
        except OSError as exc:
            raise self._storage(exc) from exc
        report = load_script(self._script)
        self._sync(panels)
        self._blocks.take_changes()
        run = self._keep(_Run(code, report.keys, report))
        return self._shown(run, panels)

    def stop(self) -> None:
        """Take back the approval, then what the script did to the panels."""
        try:
            self._file.unlink(missing_ok=True)
            if self._root.is_symlink():
                raise OSError("a link is in the widget's place")
            if self._root.exists():
                shutil.rmtree(self._root)
        except OSError as exc:
            raise self._storage(exc) from exc

    def show(self, panels: WidgetPanels | None) -> dict[str, object]:
        """The panels now. New rows reach a running script as ``data_changed``."""
        run = self._saved()
        if run is None or panels is None:
            return self._shown(run, panels)
        self._sync(panels)
        return self._shown(self._react(run), panels)

    def peek(self, panels: WidgetPanels | None) -> dict[str, object]:
        """The panels as the person last saw them. It saves nothing and runs nothing."""
        return self._shown(self._saved(), panels)

    def call(self, panel: str, call: object, panels: WidgetPanels) -> dict[str, object]:
        """One filter, order, selection or draft the person made, then what the script does about it."""
        run = self._running(panels)
        self._blocks.click(surface_id(BlockId(panel)), dump(call))
        return self._shown(self._react(run), panels)

    def press(self, keys: str, panels: WidgetPanels) -> dict[str, object]:
        run = self._running(panels)
        return self._shown(self._keep(replace(run, report=self._scripts().press(keys))), panels)

    def draft(self, panel: str) -> str:
        """The message a script or the person proposed. Only the person can send it."""
        if self._saved() is None:
            raise WidgetError(WidgetErrorCode.NOT_RUNNING, WidgetStage.RUN, "the widget is stopped")
        text = self._blocks.read(BlockId(panel)).view.draft
        if text is None:
            raise WidgetError(WidgetErrorCode.NO_MESSAGE, WidgetStage.RUN, "the panel proposes no message")
        return text

    def _running(self, panels: WidgetPanels) -> _Run:
        run = self._saved()
        if run is None:
            raise WidgetError(WidgetErrorCode.NOT_RUNNING, WidgetStage.RUN, "the widget is stopped")
        self._sync(panels)
        return run

    def _scripts(self) -> PanelScripts:
        return PanelScripts(self._blocks, lambda: (self._script,), self._blocks.take_changes())

    def _react(self, run: _Run) -> _Run:
        scripts = self._scripts()
        # A refresh with no change runs nothing, so the last run's errors stay on show.
        return self._keep(replace(run, report=scripts.run())) if scripts.changes else run

    def _sync(self, panels: WidgetPanels) -> None:
        """Save new rows and keep each panel's filter, order and selection where the row still exists."""
        known = {record.surface_id: record for record in self._blocks.graph.list_surfaces()}
        for panel, rows in panels.panels:
            surface, payload = surface_id(BlockId(panel.id)), {"managed_by": "core_swift", "native_panel": _native(rows)}
            record = known.get(surface)
            if record is None:
                self._register(surface, panel.title, payload)
            elif record.to_dict()["payload"]["native_panel"] != payload["native_panel"]:
                self._blocks.replace_panel(surface, title=panel.title, summary="", payload=payload)

    def _register(self, surface: SurfaceId, title: str, payload: dict[str, object]) -> None:
        self._blocks.graph.register_surface(
            surface_id=surface, title=title, kind=SurfaceKind.LOCAL_APP, owner_role="core",
            payload=first_payload(surface, title, payload), actor_kind=ActorKind.AGENT,
            trust_state=TrustState.COMPILED_ONLY,
            intent=SurfaceIntent(visibility=SurfaceVisibility.VISIBLE, role=SurfaceRole.POPUP),
        )

    def _shown(self, run: _Run | None, panels: WidgetPanels | None) -> dict[str, object]:
        if panels is None:
            blocks: Sequence[Block] = ()
        elif run is None:
            blocks = [new_block(BlockId(panel.id), rows) for panel, rows in panels.panels]
        else:
            blocks = [self._blocks.read(BlockId(panel.id)) for panel, _ in panels.panels]
        return {
            "state": str(RunState.STOPPED if run is None else run.state),
            "keys": [] if run is None else [key.to_json() for key in run.keys],
            "errors": [] if run is None else [item.to_json() for item in run.report.diagnostics],
            "panels": [] if panels is None else [{**_panel(block), **panels.counts[block.id]} for block in blocks],
            "methods": [] if run is None else [method.to_json() for method in METHODS],
            "limits": _SCRIPT_LIMITS,
        }


def _panel(block: Block) -> dict[str, object]:
    described = describe(block)
    # Every panel has the same methods, so the answer names them once.
    del described["methods"], described["events"]
    return described
