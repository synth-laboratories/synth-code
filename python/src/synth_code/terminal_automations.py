"""The terminal's drawer groups, and its automations list and detail (SUB-643)."""

from __future__ import annotations

import curses
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from rich.segment import Segment
from rich.style import Style

from .automation_model import AutomationAction, AutomationState, StepState
from .automation_view import AutomationsView, ControlView, DetailView, HistoryView, StepView
from .automation_words import ControlRefusal, control_done_text
from .cells import cell_width, fit_cells, sanitize_text
from .transcript_wrap import wrap_line

__all__ = [
    "CONTROL_KEYS",
    "AutomationControlOutcome",
    "AutomationsPane",
    "DrawerGroup",
    "OfferedControl",
    "SendControl",
    "ThreeGroupDrawerState",
    "automation_panel_names",
    "render_automation_detail",
    "render_automation_list",
    "render_three_group_drawer",
    "state_row",
    "state_style",
]

# The accent is for what runs now; what waits, is over or was cancelled is quiet, as in the agent lists.
_STATE_STYLES: Final[Mapping[AutomationState, str]] = {
    AutomationState.RUNNING: "task-running",
    AutomationState.WAITING: "muted",
    AutomationState.STALE: "task-failed",
    AutomationState.PAUSED: "muted",
    AutomationState.DONE: "muted",
    AutomationState.FAILED: "task-failed",
    AutomationState.CANCELLED: "muted",
}
_STEP_STYLES: Final[Mapping[StepState, str]] = {
    StepState.WAITING: "muted",
    StepState.RUNNING: "task-running",
    StepState.DONE: "muted",
    StepState.FAILED: "task-failed",
    StepState.BLOCKED: "task-failed",
    StepState.UNKNOWN: "task-failed",
    StepState.CANCELLED: "muted",
}

_KEYS: Final[Mapping[AutomationAction, str]] = {
    AutomationAction.PAUSE: "p",
    AutomationAction.RESUME: "p",
    AutomationAction.RUN_NOW: "r",
    AutomationAction.CANCEL: "x",
    AutomationAction.REMOVE: "d",
}
# What each key asks for; the first the runtime allows now is the one it means.
CONTROL_KEYS: Final[Mapping[int | str, tuple[AutomationAction, ...]]] = {
    "p": (AutomationAction.PAUSE, AutomationAction.RESUME),
    "r": (AutomationAction.RUN_NOW,),
    "x": (AutomationAction.CANCEL,),
    "d": (AutomationAction.REMOVE,),
    curses.KEY_DC: (AutomationAction.REMOVE,),
}


COLLAPSED: Final = "▸"
COLLAPSED_RIGHT: Final = "◂"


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
    """What one key did in the automations pane; `notice` is the footer row it leaves."""

    handled: bool
    automation_id: str | None = None
    action: AutomationAction | None = None
    allowed: bool = True
    close_drawer: bool = False
    notice: str = ""


SendControl = Callable[[str, AutomationAction], ControlRefusal | None]
# A row is one text in one style, or parts that bring their own.
StyledRow = tuple[str, str | tuple[Segment, ...]]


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


def _fit_header_pair(left: str, right: str, width: int) -> tuple[str, str, str]:
    """LEFT, the gap and RIGHT, together at most WIDTH cells."""
    if width <= 0:
        return "", "", ""
    clean_left = sanitize_text(left)
    clean_right = sanitize_text(right)
    if not clean_right:
        return _fit_ellipsis(clean_left, width), "", ""
    if not clean_left:
        right_fitted = _fit_ellipsis(clean_right, width)
        return "", " " * max(0, width - cell_width(right_fitted)), right_fitted
    left_w = cell_width(clean_left)
    right_w = cell_width(clean_right)
    if left_w + right_w + 1 <= width:
        return clean_left, " " * (width - left_w - right_w), clean_right
    if width <= 2:
        return _fit_ellipsis(clean_left, width), "", ""
    half = max(1, (width - 1) // 2)
    right_budget = min(right_w, width - 1 - min(left_w, half))
    left_budget = max(1, width - 1 - right_budget)
    l_fit = _fit_ellipsis(clean_left, left_budget)
    r_fit = _fit_ellipsis(clean_right, max(1, width - 1 - cell_width(l_fit)))
    return l_fit, " " * max(1, width - cell_width(l_fit) - cell_width(r_fit)), r_fit


def _format_header_pair(left: str, right: str, width: int) -> str:
    return "".join(_fit_header_pair(left, right, width))


@dataclass(frozen=True, slots=True)
class _GroupName:
    """What stands for one group in the drawer. No text: the group is left out."""

    text: str
    strong: bool

    @classmethod
    def of(
        cls, noun: str, count: int | None, *, opened: bool, members: bool = False, refused: int = 0, right: bool = False,
    ) -> _GroupName:
        """`▸ 2 subagents`, and `  No subagents` for an open group that has none. A COUNT of None is not read yet.

        MEMBERS: the group lists rows that its count leaves out; REFUSED: how many of them were assignments refused.
        """
        if not count and not members and not opened:
            return cls("", False)
        if count == 0 and not members:
            return cls(f"  No {noun}s", False)
        name = f"{count} {noun}{'' if count == 1 else 's'}" if count else f"{noun.capitalize()}s"
        if opened and refused:
            name += f" · {refused} refused"
        # A closed group is `▸`/`◂`, never `›`: `›` marks the selected row and the input line (qhb23:
        # three `›` on one screen at 42 columns).
        mark = "⌄" if opened else COLLAPSED_RIGHT if right else COLLAPSED
        return cls(f"{name} {mark}" if right else f"{mark} {name}", opened)


def _group_header(left: _GroupName, right: _GroupName, width: int) -> list[StyledRow]:
    """Two group names in one row, or none. The open group is bold; a closed one is quiet."""
    if not left.text and not right.text:
        return []
    fitted_left, gap, fitted_right = _fit_header_pair(left.text, right.text, width)
    return [("muted", (
        _group_name(fitted_left, left.strong), Segment(gap), _group_name(fitted_right, right.strong)))]


def _group_name(text: str, is_open: bool) -> Segment:
    return Segment(text, Style(bold=True, meta={"task_state": "detail"}) if is_open else None)


def state_row(prefix: str, name: str, word: str, width: int, style: str, *, strong: bool = False) -> StyledRow:
    """`Checks      Cancelled`: only the state's word takes the state's colour."""
    text = _format_aligned_row(prefix, name, word, width)
    clean = sanitize_text(word)
    named = text.removesuffix(clean) if text.endswith(clean) else text
    return "detail", (
        Segment(named, Style(bold=True) if strong else None),
        Segment(text[len(named):], Style(meta={"task_state": style})))


_HASHED_ID = re.compile(r"(?P<stem>.+?-)(?P<digest>[0-9a-f]{8})[0-9a-f]{8,}")


def state_style(state: AutomationState) -> str:
    return _STATE_STYLES[state]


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
    view: AutomationsView | None, width: int, *, selected_id: str | None = None, focused: bool = True,
    refusal: str = "",
) -> list[StyledRow]:
    """Render compact drawer rows, `name → target` with the state on the right.

    A control refused from the list leaves its words under it until the selection moves.
    """
    if width <= 0:
        return []
    if view is None:
        return []  # Not read yet: whether there are any is not known.
    rows: list[StyledRow] = []
    for index, item in enumerate(view.rows):
        branch = "└ " if index == len(view.rows) - 1 else "├ "
        selected = item.id == selected_id
        prefix = f"› {branch}" if selected else f"  {branch}"
        rows.append(state_row(
            prefix, item.title, item.badge, width, _STATE_STYLES[item.state], strong=selected and focused))
    if refusal:
        _append_wrapped(rows, "error", refusal, width, indent="  ")
    return rows


def _append_wrapped(
    rows: list[StyledRow],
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
    wrapped = wrap_line(clean, body_width) or [""]
    for piece in wrapped:
        rows.append((style, fit_cells(indent + piece, width)))


def _append_section(rows: list[StyledRow], name: str, width: int, *, style: str = "muted") -> None:
    """A heading, set apart from what stands above it."""
    rows.append(("muted", ""))
    _append_wrapped(rows, style, name, width)


def _append_controls(rows: list[StyledRow], detail: DetailView, width: int) -> None:
    allowed = [f"{_KEYS[control.action]} {control.label.lower()}" for control in detail.controls if control.allowed]
    if allowed:
        _append_section(rows, "Controls", width)
        _append_wrapped(rows, "status", " · ".join(allowed), width, indent="  ")


def _append_step(rows: list[StyledRow], step: StepView, width: int) -> None:
    rows.append(state_row("  ", step.name, step.badge, width, _STEP_STYLES[step.state]))
    for line in (step.detail, step.command):
        if line:
            _append_wrapped(rows, "muted", line, width, indent="    ")


_HISTORY_TEXT_CELLS_MIN: Final = 12


def _history_text(entry: HistoryView, room: int) -> str:
    """One row's words within ROOM: what it came from goes first, how it ended never."""
    ending = f" · {entry.ending}" if entry.ending else ""
    whole = sanitize_text(entry.text + ending)
    return whole if cell_width(whole) <= room else _fit_ellipsis(entry.what, room - cell_width(ending)) + ending


def _append_history(rows: list[StyledRow], entry: HistoryView, width: int) -> None:
    """One line: what happened on the left, when on the right."""
    room = width - cell_width(entry.when) - 4
    if room < _HISTORY_TEXT_CELLS_MIN:
        text = " · ".join(filter(None, (entry.text, entry.ending, entry.when)))
        _append_wrapped(rows, "detail", text, width, indent="  ")
        return
    rows.append(state_row("  ", _history_text(entry, room), entry.when, width, "muted"))


def render_automation_detail(detail: DetailView, width: int, *, refusal: str = "") -> list[StyledRow]:
    """Render one automation within `width` cells: its state, what it watches and does, and what it did.

    No revision, digest, trigger key or journal cursor (qft39).
    """
    if width <= 0:
        return []
    row = detail.row
    rows: list[StyledRow] = [
        state_row("", row.label, row.state_word, width, _STATE_STYLES[row.state], strong=True)]
    _append_wrapped(rows, "muted", row.kind, width)
    for fact in detail.facts:
        style = _STATE_STYLES[row.state] if fact.label == "Reason" else "detail"
        _append_wrapped(rows, style, f"{fact.label} · {fact.value}", width)
    # Before the long parts: what the owner can do stays on screen in a short terminal.
    _append_controls(rows, detail, width)
    if refusal:
        _append_wrapped(rows, "error", refusal, width, indent="  ")
    if detail.steps:
        _append_section(rows, "Steps", width)
        for step in detail.steps:
            _append_step(rows, step, width)
    if (machine := detail.machine) is not None:
        limit = " · Limit reached" if machine.limit_reached else ""
        style = "task-failed" if machine.limit_reached else "muted"
        _append_section(rows, f"States · {machine.used} moves{limit}", width, style=style)
        for state in machine.states:
            mark = "●" if state.current else "○"
            _append_wrapped(rows, "detail" if state.current else "muted",
                            f"{mark} {state.name}{' · End' if state.terminal else ''}", width, indent="  ")
        for transition in machine.transitions:
            _append_wrapped(rows, "muted", transition, width, indent="  ")
    if detail.history:
        _append_section(rows, "History", width)
        for entry in detail.history:
            _append_history(rows, entry, width)
    return rows


def render_three_group_drawer(
    state: ThreeGroupDrawerState,
    width: int,
    *,
    subagent_count: int,
    subagents_refused: int = 0,
    side_agent_count: int,
    automations: AutomationsPane,
    subagent_rows: Sequence[StyledRow] = (),
    side_agent_rows: Sequence[StyledRow] = (),
    focused: bool = True,
    experiments_label: str = "",
    experiments_expanded: bool = False,
    experiments_rows: Sequence[StyledRow] = (),
) -> list[StyledRow]:
    """Render the mutually exclusive 3-group drawer cleanly at 42, 56, and 84+ columns.

    A closed group is named only when it has members; an open one without them says `No …` in the place of its name.
    """
    if width <= 0:
        return []
    subagents_open, side_open, automations_open = map(state.is_expanded, (
        DrawerGroup.SUBAGENTS, DrawerGroup.SIDE_AGENTS, DrawerGroup.AUTOMATIONS))
    subagents = _GroupName.of(
        "subagent", subagent_count, opened=subagents_open, members=bool(subagent_rows), refused=subagents_refused)
    side = _GroupName.of("side agent", side_agent_count, opened=side_open, members=bool(side_agent_rows), right=True)
    automation = _GroupName.of(
        "automation", None if automations.view is None else len(automations.row_ids()), opened=automations_open)
    experiments = _GroupName(experiments_label, experiments_expanded and state.expanded is None)

    if side_open and not side.strong:
        # The name of this group stands on the right; what it says when it is empty is a row like the others.
        side_agent_rows, side = [("muted", _fit_ellipsis(side.text, width))], _GroupName("", False)

    top = _group_header(subagents, side, width)
    bottom = _group_header(automation, experiments, width)
    if subagents_open:
        return [*top, *subagent_rows, *bottom]
    if side_open:
        return [*top, *side_agent_rows, *bottom]
    if automations_open:
        return [*top, *bottom, *(automations.rows(width, focused=focused) if automations.row_ids() else ())]
    return [*top, *bottom, *(experiments_rows if experiments_expanded and experiments_label else ())]


@dataclass(frozen=True, slots=True)
class OfferedControl:
    """One change the runtime allows now for one automation."""

    automation_id: str
    label: str
    control: ControlView

    @property
    def question(self) -> str:
        return f"{self.control.label} {self.label}?"


class AutomationsPane:
    """The automations drawer's selection, open detail and controls."""

    def __init__(self, view: AutomationsView | None = None) -> None:
        self.view: AutomationsView | None = None
        self.selected_id: str | None = None
        self.detail_open: bool = False
        self.refusal: str = ""
        if view is not None:
            self.set_view(view)

    def set_view(self, view: AutomationsView | None) -> None:
        self.view = view
        ids = self.row_ids()
        if self.selected_id not in ids:
            self.selected_id = ids[0] if ids else None
            self.detail_open = False
            self.refusal = ""

    def row_ids(self) -> tuple[str, ...]:
        return () if self.view is None else tuple(row.id for row in self.view.rows)

    def selected_detail(self) -> DetailView | None:
        return None if self.view is None or self.selected_id is None else self.view.detail(self.selected_id)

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
            return  # the pane scrolls the detail
        ids = self.row_ids()
        if not ids:
            self.selected_id = None
            return
        index = ids.index(self.selected_id) if self.selected_id in ids else 0
        chosen = ids[max(0, min(len(ids) - 1, index + step))]
        if chosen != self.selected_id:
            self.selected_id = chosen
            self.refusal = ""

    def choose(self, automation_id: str | None) -> bool:
        """Stand on this one, if the list has it."""
        if automation_id not in self.row_ids():
            return False
        self.selected_id, self.refusal = automation_id, ""
        return True

    def enter(self) -> bool:
        if self.selected_detail() is None:
            return False
        self.detail_open = True
        self.refusal = ""
        return True

    def back(self) -> bool:
        if not self.detail_open:
            return False
        self.detail_open = False
        self.refusal = ""
        return True

    def offered(self, key: int | str) -> OfferedControl | AutomationControlOutcome:
        """The change KEY asks for now; otherwise why there is none."""
        detail = self.selected_detail()
        if detail is None:
            return AutomationControlOutcome(handled=True, allowed=False, notice="No automation selected")
        offered = [control for action in CONTROL_KEYS[key] if (control := detail.control(action)) is not None]
        control = next((control for control in offered if control.allowed), None)
        if control is not None:
            return OfferedControl(detail.row.id, detail.row.label, control)
        blocked = offered[0] if offered else None
        self.refusal = (
            "" if blocked is None else f"{blocked.label} unavailable · {(blocked.refusal or '').lower()}")
        return AutomationControlOutcome(
            handled=True, automation_id=detail.row.id, allowed=False, notice=self.refusal,
            action=None if blocked is None else blocked.action)

    def _control(self, key: int | str, send: SendControl) -> AutomationControlOutcome:
        chosen = self.offered(key)
        if isinstance(chosen, AutomationControlOutcome):
            return chosen
        control = chosen.control
        refusal = send(chosen.automation_id, control.action)
        # The send may have redrawn the list without this row, which clears the pane's own state.
        self.refusal = "" if refusal is None else refusal.text
        return AutomationControlOutcome(
            handled=True, automation_id=chosen.automation_id, action=control.action, allowed=refusal is None,
            notice=control_done_text(control.action, chosen.label) if refusal is None else refusal.text)

    def handle_key(self, key: int | str, *, on_control: SendControl) -> AutomationControlOutcome:
        match key:
            case curses.KEY_UP:
                self.move(-1)
            case curses.KEY_DOWN:
                self.move(1)
            case 10 | 13 | "\n" | "\r":
                self.enter()
            case 27 | "esc":
                if not self.back():
                    return AutomationControlOutcome(
                        handled=True, automation_id=self.selected_id, close_drawer=True)
            case _ if key in CONTROL_KEYS:
                return self._control(key, on_control)
            case _:
                return AutomationControlOutcome(handled=False)
        return AutomationControlOutcome(handled=True, automation_id=self.selected_id)

    def rows(self, width: int, *, focused: bool = True) -> list[StyledRow]:
        if self.detail_open and (detail := self.selected_detail()) is not None:
            return render_automation_detail(detail, width, refusal=self.refusal)
        return render_automation_list(
            self.view, width, selected_id=self.selected_id, focused=focused, refusal=self.refusal)
