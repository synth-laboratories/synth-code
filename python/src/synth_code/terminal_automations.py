"""Terminal 3-group mutually exclusive drawer and Temper automation views (SUB-643)."""

from __future__ import annotations

import curses
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .cells import cell_width, fit_cells, sanitize_text, wrap_cells
from .labels import CODE_LABELS, code_label
from .temper.errors import TemperControlRefusalError
from .temper.projection import assert_control_allowed
from .temper.projection_models import (
    AutomationDetailView,
    AutomationDrawerProjection,
    AutomationDrawerRow,
    ControlAction,
    ControlAvailability,
    StatusBadgeKind,
)

__all__ = [
    "AutomationControlOutcome",
    "ControlRefusal",
    "control_refusal",
    "automation_panel_names",
    "AutomationsPane",
    "DrawerGroup",
    "ThreeGroupDrawerState",
    "render_automation_detail",
    "render_automation_list",
    "render_three_group_drawer",
]

_BADGE_STYLES: dict[StatusBadgeKind, str] = {
    StatusBadgeKind.LIVE: "task-running",
    StatusBadgeKind.WATCHING: "detail",
    StatusBadgeKind.DUE: "status",
    StatusBadgeKind.PAUSED: "muted",
    StatusBadgeKind.FAILED: "task-failed",
    StatusBadgeKind.LIMIT_REACHED: "task-failed",
}

# Code → label lives in `labels`; these names stay importable from here.
_CODE_LABELS = CODE_LABELS

_PRIMARY_CONTROLS: tuple[tuple[ControlAction, str, str], ...] = (
    (ControlAction.PAUSE, "p", "Pause"),
    (ControlAction.RESUME, "p", "Resume"),
    (ControlAction.RUN_NOW, "r", "Run"),
    (ControlAction.CANCEL, "x", "Cancel"),
    (ControlAction.REMOVE, "d", "Remove"),
)
# The status line after a control says what was done, not the key's verb: `Open reviews ·
# Pause` read like a hint to pause an automation that was already paused (qft39).
_CONTROL_DONE: dict[ControlAction, str] = {
    ControlAction.PAUSE: "Paused",
    ControlAction.RESUME: "Resumed",
    ControlAction.RUN_NOW: "Run started",
    ControlAction.CANCEL: "Cancelled",
    ControlAction.REMOVE: "Removed",
}

# A refused control reads as `<Action> refused · <reason>`; the wire code stays in details (qha39:
# `monitor_control_identity_changed` sat in the footer to the end of the film).
_CONTROL_VERB: dict[ControlAction, str] = {
    ControlAction.PAUSE: "Pause",
    ControlAction.RESUME: "Resume",
    ControlAction.RUN_NOW: "Run",
    ControlAction.CANCEL: "Cancel",
    ControlAction.REMOVE: "Remove",
}
_REFUSAL_REASON = {
    "monitor_control_identity_changed": "check changed",
    "monitor_control_revision_changed": "check changed",
    "monitor_control_identity": "check changed",
    "monitor_control_in_flight": "change pending",
    "temper_monitor_control_pending": "change pending",
    "monitor_control_conflict": "change pending",
    "monitor_control_operation_replay": "change pending",
    "monitor_control_missing": "check missing",
    "monitor_control_binding": "check missing",
    "monitor_control_panel": "panel changed",
    "monitor_control_panel_pin": "panel changed",
    # Client pre-checks and the store (qjd39: each read `not applied`).
    "temper_native_owner_run_mismatch": "another session owns it",
    "temper_stream_changed": "check changed",
    "temper_monitor_control_changed": "check changed",
    "temper_monitor_link_invalid": "check link invalid",
    "temper_monitor_link_control_invalid": "not available for this check",
    "automation_not_found": "check not found",
    "invalid_automation_id": "check not found",
    "invalid_automation_action": "not available for this check",
    "already_active": "already active",
    "already_paused": "already paused",
    "already_running": "already running",
    "already_terminal": "already finished",
    "stream_passive_subscription": "passive stream",
    "control_refused": "not allowed",
    "invalid_monitor_control": "check changed",
    "store_unavailable": "store unavailable",
}


def control_refusal_text(action: ControlAction | str, code: str) -> str:
    """`Resume refused · check changed`: a plain row for a refused control, never the raw code."""
    try:
        verb = _CONTROL_VERB.get(ControlAction(action), code_label(str(action)))
    except ValueError:
        verb = code_label(str(action))
    return f"{verb} refused · {_REFUSAL_REASON.get(code, 'not applied')}"


def control_error_code(error: Exception) -> str:
    """The typed code of a refused control; a store that could not be read or written is
    `store_unavailable`, never an empty code."""
    code = getattr(error, "code", None)
    refusal = getattr(error, "refusal", None)
    if code is None and isinstance(refusal, Mapping):
        code = refusal.get("code")
    if not code and isinstance(error, OSError):
        return "store_unavailable"
    return str(code or "")


def control_error_text(action: ControlAction | str, error: Exception) -> str:
    """The footer row for a control the store or runtime refused: its typed code, read as words."""
    return control_refusal_text(action, control_error_code(error))


@dataclass(frozen=True, slots=True)
class ControlRefusal:
    """A refused owner control: the typed `code` for logs and tests, `text` for the footer row."""

    code: str
    text: str


def control_refusal(action: ControlAction | str, error: Exception) -> ControlRefusal:
    """The refusal for a control the store or runtime refused; the row reads in words, the code stays typed."""
    code = control_error_code(error)
    return ControlRefusal(code=code, text=control_refusal_text(action, code))


_MAX_HISTORY_ROWS = 6
_MAX_OUTPUT_ROWS = 4


class DrawerGroup(StrEnum):
    """Mutually exclusive drawer groups shared across Desktop and TUI."""

    SUBAGENTS = "subagents"
    SIDE_AGENTS = "side_agents"
    AUTOMATIONS = "automations"


class ThreeGroupDrawerState:
    """Enforces that at most one drawer group is expanded at a time."""

    def __init__(self, initial: DrawerGroup | None = None) -> None:
        self._expanded: DrawerGroup | None = initial

    @property
    def expanded(self) -> DrawerGroup | None:
        return self._expanded

    def is_expanded(self, group: DrawerGroup) -> bool:
        return self._expanded is group

    def expand(self, group: DrawerGroup | None) -> DrawerGroup | None:
        self._expanded = group
        return self._expanded

    def toggle(self, group: DrawerGroup) -> DrawerGroup | None:
        self._expanded = None if self._expanded is group else group
        return self._expanded

    def cycle(self, order: Sequence[DrawerGroup] = (
        DrawerGroup.SUBAGENTS,
        DrawerGroup.SIDE_AGENTS,
        DrawerGroup.AUTOMATIONS,
    )) -> DrawerGroup | None:
        if not order:
            self._expanded = None
            return None
        if self._expanded is None or self._expanded not in order:
            self._expanded = order[0]
            return self._expanded
        index = order.index(self._expanded)
        self._expanded = None if index + 1 >= len(order) else order[index + 1]
        return self._expanded


@dataclass(frozen=True, slots=True)
class AutomationControlOutcome:
    """Typed result of handling one keyboard event in the automations pane."""

    handled: bool
    automation_id: str | None = None
    action: ControlAction | None = None
    allowed: bool = True
    refusal_code: str | None = None
    refusal_reason: str | None = None
    close_drawer: bool = False
    notice: str = ""


def _fit_ellipsis(text: str, width: int) -> str:
    clean = sanitize_text(text)
    if width <= 0:
        return ""
    fitted = fit_cells(clean, width)
    if fitted == clean:
        return fitted
    if width == 1:
        return "…"
    return fit_cells(clean, width - 1).rstrip() + "…"


def _format_aligned_row(prefix: str, label: str, badge: str, width: int) -> str:
    if width <= 0:
        return ""
    clean_badge = sanitize_text(badge)
    badge_cells = cell_width(clean_badge)
    prefix_cells = cell_width(prefix)
    if prefix_cells + badge_cells + 2 >= width:
        return _fit_ellipsis(f"{prefix}{label} {clean_badge}".strip(), width)
    label_budget = width - prefix_cells - badge_cells - 1
    fitted_label = _fit_ellipsis(label, label_budget)
    gap = max(1, width - prefix_cells - cell_width(fitted_label) - badge_cells)
    return f"{prefix}{fitted_label}{' ' * gap}{clean_badge}"


def _format_header_pair(left: str, right: str, width: int) -> str:
    if width <= 0:
        return ""
    clean_left = sanitize_text(left)
    clean_right = sanitize_text(right)
    if not clean_right:
        return _fit_ellipsis(clean_left, width)
    if not clean_left:
        right_fitted = _fit_ellipsis(clean_right, width)
        pad = max(0, width - cell_width(right_fitted))
        return (" " * pad) + right_fitted
    left_w = cell_width(clean_left)
    right_w = cell_width(clean_right)
    if left_w + right_w + 1 <= width:
        return clean_left + (" " * (width - left_w - right_w)) + clean_right
    if width <= 2:
        return _fit_ellipsis(clean_left, width)
    half = max(1, (width - 1) // 2)
    right_budget = min(right_w, width - 1 - min(left_w, half))
    left_budget = max(1, width - 1 - right_budget)
    l_fit = _fit_ellipsis(clean_left, left_budget)
    r_fit = _fit_ellipsis(clean_right, max(1, width - 1 - cell_width(l_fit)))
    gap = max(1, width - cell_width(l_fit) - cell_width(r_fit))
    return l_fit + (" " * gap) + r_fit


def _badge_style(row: AutomationDrawerRow, *, selected: bool, focused: bool) -> str:
    if selected and focused:
        return "selection"
    return _BADGE_STYLES[row.status_kind]


_TARGET_ARROW = " → "
_HASHED_ID = re.compile(r"(?P<stem>.+?-)(?P<digest>[0-9a-f]{8})[0-9a-f]{8,}")


def _named_target(summary: str, panel_names: Mapping[str, str]) -> str:
    """Name the panel a row targets; an unnamed hashed panel ID keeps only its short form."""
    head, arrow, target = summary.rpartition(_TARGET_ARROW)
    if not arrow:
        return summary
    return head + arrow + _panel_name(target, panel_names)


def _once(summary: str) -> str:
    """`Intake → Intake` names one thing twice: show it once (qft39)."""
    head, arrow, target = summary.rpartition(_TARGET_ARROW)
    return target if arrow and head.strip().casefold() == target.strip().casefold() else summary


def automation_panel_names(panels: Sequence[Any], labels: Mapping[str, str]) -> dict[str, str]:
    """Map each live panel's ID and raw title to its human name, where one exists."""
    names: dict[str, str] = {}
    for panel in panels:
        surface_id = str(getattr(panel, "surface_id", "") or "")
        title = str(getattr(panel, "title", "") or "")
        name = labels.get(surface_id) or (
            title if title and title != surface_id and _HASHED_ID.fullmatch(title) is None else ""
        )
        if not name:
            continue
        for key in (surface_id, title):
            if key and key != name:
                names[key] = name
    return names


def render_automation_list(
    projection: AutomationDrawerProjection | None,
    width: int,
    *,
    selected_id: str | None = None,
    focused: bool = True,
    panel_names: Mapping[str, str] | None = None,
    last_refusal: tuple[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Render compact automation drawer rows with tree connectors and right-aligned badges.

    A control refused from the list (p/r/x/d without opening the detail) leaves one
    `Refused (…): reason` row under the list until the selection moves.
    """
    if width <= 0:
        return []
    if projection is None or not projection.rows:
        return [("muted", _fit_ellipsis("  No automations", width))]
    rows: list[tuple[str, str]] = []
    total = len(projection.rows)
    for index, item in enumerate(projection.rows):
        branch = "└ " if index == total - 1 else "├ "
        selected = item.id == selected_id
        prefix = f"› {branch}" if selected else f"  {branch}"
        title = (
            _once(_named_target(item.target_summary, panel_names or {}))
            if item.target_summary
            else item.label
        )
        line = _format_aligned_row(prefix, title, item.status_badge, width)
        rows.append((_badge_style(item, selected=selected, focused=focused), line))
    if last_refusal is not None:
        rows.extend(_refusal_rows(last_refusal, width))
    return rows


def _refusal_rows(last_refusal: tuple[str, str], width: int) -> list[tuple[str, str]]:
    code, reason = last_refusal
    rows: list[tuple[str, str]] = []
    _append_wrapped(rows, "error", f"Refused ({code_label(code)}): {reason}", width, indent="  ")
    return rows


def _append_wrapped(
    rows: list[tuple[str, str]],
    style: str,
    text: str,
    width: int,
    *,
    indent: str = "",
) -> None:
    clean = sanitize_text(text)
    if width <= 0:
        return
    indent_w = cell_width(indent)
    body_width = max(1, width - indent_w)
    wrapped = wrap_cells(clean, body_width) or [""]
    for piece in wrapped:
        rows.append((style, fit_cells(indent + piece, width)))


def _control_summary_rows(
    controls: Sequence[ControlAvailability],
    width: int,
    *,
    is_paused: bool,
    last_refusal: tuple[str, str] | None = None,
) -> list[tuple[str, str]]:
    by_action = {item.action: item for item in controls}
    enabled_tokens: list[str] = []
    disabled_tokens: list[str] = []
    for action, key_hint, label in _PRIMARY_CONTROLS:
        if action is ControlAction.PAUSE and is_paused:
            continue
        if action is ControlAction.RESUME and not is_paused:
            continue
        avail = by_action.get(action)
        if avail is None:
            continue
        if avail.allowed:
            enabled_tokens.append(f"[{key_hint}] {label}")
        else:
            disabled_tokens.append(f"{label} ({code_label(avail.refusal_code or '')})")
    rows: list[tuple[str, str]] = [("muted", _fit_ellipsis("Controls", width))]
    if enabled_tokens:
        _append_wrapped(rows, "status", " · ".join(enabled_tokens), width, indent="  ")
    if disabled_tokens:
        _append_wrapped(rows, "muted", "Unavailable: " + ", ".join(disabled_tokens), width, indent="  ")
    if last_refusal is not None:
        rows.extend(_refusal_rows(last_refusal, width))
    return rows


_STREAM_CHANGE = re.compile(r"(?P<prior>[a-z_]+) → (?P<new>[a-z_]+) \(cursor -?\d+\)")


def _panel_name(panel_id: str, names: Mapping[str, str]) -> str:
    """A panel's display name; an unmounted panel's id read as words, never the id (qha39)."""
    named = names.get(panel_id)
    if named:
        return named
    words = _PANEL_ID_NOISE.sub("", panel_id).replace("-", " ").replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else panel_id


_PANEL_ID_NOISE = re.compile(r"^live-|-[0-9a-f]{16,}$")


def _trigger_words(kind: str, summary: str, label: str, names: Mapping[str, str]) -> str:
    """A stream trigger reads `New items → <panel>`, never `journal_events:queue-… → panel-id`."""
    if kind != "stream":
        return _named_target(summary, names)
    _, arrow, target = summary.rpartition(_TARGET_ARROW)
    return f"New items → {_panel_name(target, names)}" if arrow else f"New items · {label}"


def _history_words(entry: Any) -> str:
    """`#1 Active → Paused`: a stream lifecycle change says what changed, not `Cleaned up`."""
    if entry.kind == "stream_cleanup" and (change := _STREAM_CHANGE.fullmatch(entry.summary)):
        return f"#{entry.seq} {code_label(change['prior'])} → {code_label(change['new'])}"
    return f"#{entry.seq} {entry.summary} · {code_label(entry.disposition)}"


def render_automation_detail(
    detail: AutomationDetailView,
    width: int,
    *,
    last_refusal: tuple[str, str] | None = None,
    panel_names: Mapping[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Render one canonical AutomationDetailView cleanly within `width` cells.

    No revision, spec digest, trigger key or journal cursor (qft39): the name, its state,
    who owns it, what it watches and where it delivers, in words. The owner row is the
    journaled `owner_role` by its display name (`Owner · Core`, `Owner · You`; qjb39 09B).
    """
    if width <= 0:
        return []
    rows: list[tuple[str, str]] = []
    row = detail.row
    rows.append(
        (
            "brand",
            _format_aligned_row("", row.label, row.status_badge, width),
        )
    )
    names = panel_names or {}
    if detail.stream_health is None:
        _append_wrapped(rows, "muted", code_label(row.kind.value), width)

    if detail.state_machine is not None:
        sm = detail.state_machine
        budget = (
            f"{sm.transition_count}/{sm.transition_limit}"
            if sm.transition_limit is not None
            else str(sm.transition_count)
        )
        limit_tag = " · Limit reached" if sm.limit_reached else ""
        sm_style = "task-failed" if sm.limit_reached else "detail"
        _append_wrapped(rows, sm_style, f"State · {sm.current_state} · {budget}{limit_tag}", width)
        state_labels = [
            f"● {s.name}" if s.name == sm.current_state else f"{s.name}*" if s.terminal else s.name
            for s in sm.states
        ]
        _append_wrapped(rows, "muted", "States · " + " · ".join(state_labels), width, indent="  ")
        for edge in sm.transitions:
            _append_wrapped(
                rows,
                "muted",
                f"{edge.from_state} → {edge.to_state} ({edge.on_event})",
                width,
                indent="  ",
            )

    if detail.stream_health is not None:
        # The stream's own cursor is a journal position, not the source cursor its panel shows.
        paused = row.status_kind is StatusBadgeKind.PAUSED
        stream_style = "task-running" if detail.stream_health.value == "live" else "task-failed"
        health = "Paused" if paused else code_label(detail.stream_health.value)
        _append_wrapped(rows, "detail" if paused else stream_style, f"Stream · {health}", width)

    if detail.owner_role:
        owner = "You" if detail.owner_role == "owner" else code_label(detail.owner_role)
        _append_wrapped(rows, "muted", f"Owner · {owner}", width)

    if detail.dag_status is not None:
        dag_style = (
            "task-failed"
            if detail.dag_status.value in {"failed", "partially_failed"}
            else "task-running"
            if detail.dag_status.value == "running"
            else "detail"
        )
        _append_wrapped(rows, dag_style, f"DAG · {detail.dag_status.value}", width)
        for node_id, status in sorted(detail.dag_node_statuses.items()):
            _append_wrapped(rows, "muted", f"{node_id} · {status.value}", width, indent="  ")

    if detail.next_wake_label or detail.triggers:
        wake_head = (
            f"Triggers · Next {detail.next_wake_label}"
            if detail.next_wake_label
            else "Triggers"
        )
        rows.append(("muted", _fit_ellipsis(wake_head, width)))
        for trig in detail.triggers:
            suffix = "" if trig.enabled else " (paused)"
            summary = _trigger_words(trig.kind, trig.summary, row.label, names)
            _append_wrapped(rows, "detail", f"{summary}{suffix}", width, indent="  ")

    if detail.history:
        rows.append(("muted", _fit_ellipsis("Recent history", width)))
        for entry in detail.history[:_MAX_HISTORY_ROWS]:
            _append_wrapped(rows, "detail", _history_words(entry), width, indent="  ")

    if detail.linked_panels or detail.recent_outputs:
        rows.append(("muted", _fit_ellipsis("Outputs", width)))
        if detail.linked_panels:
            _append_wrapped(
                rows,
                "detail",
                "Panels · " + ", ".join(_panel_name(panel, names) for panel in detail.linked_panels),
                width,
                indent="  ",
            )
        for output in detail.recent_outputs[:_MAX_OUTPUT_ROWS]:
            _append_wrapped(
                rows,
                "muted",
                f"{output.label} · {output.summary}",
                width,
                indent="  ",
            )

    rows.extend(
        _control_summary_rows(
            detail.controls,
            width,
            is_paused=row.status_kind is StatusBadgeKind.PAUSED,
            last_refusal=last_refusal,
        )
    )
    return rows


COLLAPSED = "▸"
COLLAPSED_RIGHT = "◂"


def render_three_group_drawer(
    state: ThreeGroupDrawerState,
    width: int,
    *,
    subagent_count: int,
    side_agent_count: int,
    automations: AutomationsPane,
    subagent_rows: Sequence[tuple[str, Any]] = (),
    side_agent_rows: Sequence[tuple[str, Any]] = (),
    focused: bool = True,
    experiments_label: str = "",
    experiments_expanded: bool = False,
    experiments_rows: Sequence[tuple[str, Any]] = (),
) -> list[tuple[str, str] | tuple[str, Any]]:
    """Render the mutually exclusive 3-group drawer cleanly at 42, 56, and 84+ columns."""
    if width <= 0:
        return []
    # A closed group is `▸`/`◂`, never `›`: `›` marks the selected row and the input line (qhb23:
    # three `›` on one screen at 42 columns).
    sub_chevron = "⌄" if state.is_expanded(DrawerGroup.SUBAGENTS) else COLLAPSED
    side_chevron = "⌄" if state.is_expanded(DrawerGroup.SIDE_AGENTS) else COLLAPSED_RIGHT
    auto_chevron = "⌄" if state.is_expanded(DrawerGroup.AUTOMATIONS) else COLLAPSED
    sub_label = f"{sub_chevron} {subagent_count} {'subagent' if subagent_count == 1 else 'subagents'}"
    side_label = (
        f"{side_agent_count} {'side agent' if side_agent_count == 1 else 'side agents'} {side_chevron}"
    )
    auto_count = len(automations.row_ids())
    auto_label = f"{auto_chevron} {auto_count} {'automation' if auto_count == 1 else 'automations'}"
    bottom_header = _format_header_pair(auto_label, experiments_label, width)

    top_style = (
        "brand"
        if state.expanded in {DrawerGroup.SUBAGENTS, DrawerGroup.SIDE_AGENTS}
        else "muted"
    )
    rows: list[tuple[str, Any]] = [
        (top_style, _format_header_pair(sub_label, side_label, width))
    ]

    if state.is_expanded(DrawerGroup.SUBAGENTS):
        rows.extend(subagent_rows)
        rows.append(("muted", bottom_header))
        return rows

    if state.is_expanded(DrawerGroup.SIDE_AGENTS):
        rows.extend(side_agent_rows)
        rows.append(("muted", bottom_header))
        return rows

    if state.is_expanded(DrawerGroup.AUTOMATIONS):
        rows.append(("brand", bottom_header))
        if automations.detail_open and (detail := automations.selected_detail()) is not None:
            rows.extend(
                render_automation_detail(
                    detail, width, last_refusal=automations.last_refusal,
                    panel_names=automations.panel_names,
                )
            )
        else:
            rows.extend(
                render_automation_list(
                    automations.projection,
                    width,
                    selected_id=automations.selected_id,
                    focused=focused,
                    panel_names=automations.panel_names,
                    last_refusal=automations.last_refusal,
                )
            )
        return rows

    if experiments_expanded and experiments_label:
        rows.append(("brand", bottom_header))
        rows.extend(experiments_rows)
        return rows

    rows.append(("muted", bottom_header))
    return rows


class AutomationsPane:
    """Stateful controller for TUI automation drawer selection, detail inspection, and controls."""

    def __init__(self, projection: AutomationDrawerProjection | None = None) -> None:
        self.projection: AutomationDrawerProjection | None = None
        self.selected_id: str | None = None
        self.detail_open: bool = False
        self.offset: int = 0
        self.last_refusal: tuple[str, str] | None = None
        self.last_notice: str = ""
        # Panel ID -> panel name, from the session's live panel tray.
        self.panel_names: dict[str, str] = {}
        if projection is not None:
            self.set_projection(projection)

    def set_projection(self, projection: AutomationDrawerProjection | None) -> None:
        self.projection = projection
        ids = self.row_ids()
        if not ids:
            self.selected_id = None
            self.detail_open = False
            self.offset = 0
            self.last_refusal = None
            return
        if self.selected_id not in ids:
            self.selected_id = ids[0]
            self.detail_open = False
            self.offset = 0
            self.last_refusal = None

    def row_ids(self) -> tuple[str, ...]:
        if self.projection is None:
            return ()
        return tuple(row.id for row in self.projection.rows)

    def selected_detail(self) -> AutomationDetailView | None:
        if self.projection is None or self.selected_id is None:
            return None
        return self.projection.detail(self.selected_id)

    def summary(self) -> str:
        count = len(self.row_ids())
        if count == 0:
            return ""
        return f"{count} automation" if count == 1 else f"{count} automations"

    def title(self, *, width: int | None = None) -> str:
        hints = (
            ("Esc back",)
            if self.detail_open
            else ("↑↓ · Enter open", "Enter open")
            if self.row_ids()
            else ()
        )
        base = "Automations"
        for hint in hints:
            candidate = f"{base} · {hint}"
            if width is None or fit_cells(candidate, width) == candidate:
                return candidate
        return base if width is None else fit_cells(base, width)

    def move(self, step: int) -> None:
        if self.detail_open:
            self.offset = max(0, self.offset + step)
            return
        ids = self.row_ids()
        if not ids:
            self.selected_id = None
            return
        index = ids.index(self.selected_id) if self.selected_id in ids else 0
        next_index = max(0, min(len(ids) - 1, index + step))
        if ids[next_index] != self.selected_id:
            self.selected_id = ids[next_index]
            self.last_refusal = None

    def enter(self) -> bool:
        if self.selected_detail() is None:
            return False
        self.detail_open = True
        self.offset = 0
        self.last_refusal = None
        return True

    def back(self) -> bool:
        if self.detail_open:
            self.detail_open = False
            self.offset = 0
            self.last_refusal = None
            return True
        return False

    def dispatch_control(
        self,
        action: ControlAction,
        *,
        on_control: Callable[[str, ControlAction], Any] | None = None,
    ) -> AutomationControlOutcome:
        detail = self.selected_detail()
        if detail is None:
            self.last_refusal = ("no_automation_selected", "No automation selected.")
            self.last_notice = "No automation selected"
            return AutomationControlOutcome(
                handled=True,
                action=action,
                allowed=False,
                refusal_code="no_automation_selected",
                refusal_reason="No automation selected.",
            )
        try:
            assert_control_allowed(detail, action)
        except TemperControlRefusalError as exc:
            self.last_refusal = (exc.refusal_code, exc.reason)
            self.last_notice = f"{action.value} refused · {exc.reason}"
            return AutomationControlOutcome(
                handled=True,
                automation_id=detail.row.id,
                action=action,
                allowed=False,
                refusal_code=exc.refusal_code,
                refusal_reason=exc.reason,
            )
        self.last_refusal = None
        self.last_notice = f"{detail.row.label} · {_CONTROL_DONE.get(action, code_label(action.value))}"
        if on_control is not None:
            on_control(detail.row.id, action)
        return AutomationControlOutcome(
            handled=True,
            automation_id=detail.row.id,
            action=action,
            allowed=True,
            notice=self.last_notice,
        )

    def handle_key(
        self,
        key: int | str,
        *,
        on_control: Callable[[str, ControlAction], Any] | None = None,
    ) -> AutomationControlOutcome:
        if key == curses.KEY_UP:
            self.move(-1)
            return AutomationControlOutcome(handled=True, automation_id=self.selected_id)
        if key == curses.KEY_DOWN:
            self.move(1)
            return AutomationControlOutcome(handled=True, automation_id=self.selected_id)
        if key in (10, 13, "\n", "\r"):
            self.enter()
            return AutomationControlOutcome(handled=True, automation_id=self.selected_id)
        if key in (27, "esc"):
            if self.back():
                return AutomationControlOutcome(handled=True, automation_id=self.selected_id)
            return AutomationControlOutcome(
                handled=True, automation_id=self.selected_id, close_drawer=True
            )
        if key == "p":
            detail = self.selected_detail()
            action = (
                ControlAction.RESUME
                if detail is not None and detail.row.status_kind is StatusBadgeKind.PAUSED
                else ControlAction.PAUSE
            )
            return self.dispatch_control(action, on_control=on_control)
        if key == "r":
            return self.dispatch_control(ControlAction.RUN_NOW, on_control=on_control)
        if key == "R":
            detail = self.selected_detail()
            if detail is None:
                self.last_refusal = ("no_automation_selected", "No automation selected.")
                self.last_notice = "No automation selected"
                return AutomationControlOutcome(
                    handled=True,
                    allowed=False,
                    refusal_code="no_automation_selected",
                    refusal_reason="No automation selected.",
                )
            if detail.row.status_kind is not StatusBadgeKind.FAILED:
                self.last_refusal = ("not_failed", "Automation is not in a failed state.")
                self.last_notice = "retry refused · Automation is not in a failed state."
                return AutomationControlOutcome(
                    handled=True,
                    automation_id=detail.row.id,
                    allowed=False,
                    refusal_code="not_failed",
                    refusal_reason="Automation is not in a failed state.",
                )
            self.last_refusal = None
            self.last_notice = f"{detail.row.label} · Retry started"
            if on_control is not None:
                on_control(detail.row.id, "retry")
            return AutomationControlOutcome(
                handled=True,
                automation_id=detail.row.id,
                allowed=True,
                notice=self.last_notice,
            )
        if key == "x":
            return self.dispatch_control(ControlAction.CANCEL, on_control=on_control)
        if key in ("d", curses.KEY_DC):
            return self.dispatch_control(ControlAction.REMOVE, on_control=on_control)
        return AutomationControlOutcome(handled=False)

    def rows(self, width: int, *, focused: bool = True) -> list[tuple[str, str]]:
        if self.detail_open and (detail := self.selected_detail()) is not None:
            return render_automation_detail(
                detail, width, last_refusal=self.last_refusal, panel_names=self.panel_names
            )
        return render_automation_list(
            self.projection,
            width,
            selected_id=self.selected_id,
            focused=focused,
            panel_names=self.panel_names,
            last_refusal=self.last_refusal,
        )
