"""Read-only keyboard focus for a committed agent Glyph preview."""

from __future__ import annotations

import curses
from dataclasses import dataclass

from .limits import LIMITS
from .terminal_agent_ui import PanelCaption
from .view import InputEventKind, fit_cells


@dataclass(frozen=True, slots=True)
class _Grant:
    panel: str
    source: str
    view: str
    revision: int

    @property
    def state_key(self) -> str:
        return f"agent-preview:{self.panel}:{self.revision}"


class GlyphPreview:
    def __init__(self, client, agent, host):
        self.client, self.agent, self.host = client, agent, host
        self.focus = None
        self.opened = None
        self.state = None
        self.frame = None
        self.painted = ()

    def _grant(self, panel: str) -> _Grant | None:
        if self.client.viewer is not None:
            return None
        binding = self.agent.panels.get(panel)
        if binding is None:
            return None
        from .source_view import _EVIDENCE_VIEW_ID

        if binding["view"] not in ("glyph-job", _EVIDENCE_VIEW_ID):
            return None
        # Legacy history has no stable per-panel revision. It can be inspected,
        # but a subsequent presentation change invalidates its saved selection.
        revision = self.agent.panel_revisions.get(panel, self.agent.revision)
        return _Grant(panel, binding["source"], binding["view"], revision)

    def close(self):
        self.focus = self.opened = self.state = self.frame = None

    def reconcile(self, *, permitted: bool):
        if not permitted or (self.opened and self._grant(self.opened.panel) != self.opened):
            self.close()
        if self.focus and self._grant(self.focus.panel) != self.focus:
            self.focus = None

    def panel_rows(
        self, panel: str, width: int, limit: int, *, compact: bool = False
    ) -> list[tuple[str, str]] | None:
        """Project a saved owner selection onto the untouched composer/sidebar preview.

        Matches strictly by full ``StyledLine.key`` (never by row index or policy hash)
        and returns ``None`` while unavailable or unselected so callers keep the honest
        default render.
        """
        grant = self._grant(panel)
        if grant is None or limit <= 0 or width <= 0:
            return None
        from .source_view import SELECTION_MARKER, _selected_index, load_view_state
        from .views import Health, Style
        from .views.engine import health_badge

        state = load_view_state(
            self.client.state, self.client.run, grant.source, grant.view, grant.state_key,
        )
        target = state.inspecting or state.selected_key
        if target is None:
            return None
        render_rows = max(limit, LIMITS.plugin_host_pins_max)
        all_lines = tuple(
            self.host.single(
                grant.view, grant.source, width, render_rows,
                compact=False, full_rows=render_rows,
            )
        )
        entry = self.host.sources.get(grant.source) or self.host.declared.get(grant.source)
        badge = None
        body_lines = all_lines
        if (
            entry is not None
            and entry.health in (Health.STALE, Health.IN_DOUBT)
            and all_lines
            and all_lines[0].key is None
            and all_lines[0].text == health_badge(entry.health, entry.shown)
        ):
            badge, body_lines = all_lines[0], all_lines[1:]
        occurrence = state.selected_occurrence if state.selected_key == target else 0
        index = _selected_index((line.key for line in body_lines), target, occurrence)
        if index is None:
            # A source can reconnect with a new index that omits the saved row.
            # Preserve renderer errors and cold-start badges when no rows are available.
            if entry is None or entry.health in (Health.UNAVAILABLE, Health.ERROR):
                return None
            if body_lines and body_lines[0].style == Style.ERROR:
                return None
            text = "Selected evaluation unavailable"
            if badge is None:
                return [("warning", fit_cells(text, width))]
            if limit == 1:
                return [(badge.style.value, fit_cells(f"{badge.text} {text}", width))]
            return [(badge.style.value, badge.text), ("warning", fit_cells(text, width))]
        selected = body_lines[index]
        ambiguous = any(
            line.key is not None and line.key != target and line.text == selected.text
            for line in body_lines
        )
        label = f"{selected.text} · {target}" if ambiguous else selected.text
        marked_text = f"{SELECTION_MARKER} {label}"
        if ambiguous and fit_cells(marked_text, width) != marked_text:
            label = target
            marked_text = f"{SELECTION_MARKER} {label}"
            if fit_cells(marked_text, width) != marked_text:
                label = "Selected evaluation"
                marked_text = f"{SELECTION_MARKER} {label}"
        marked = ("selection", fit_cells(marked_text, width))
        if compact:
            if badge is not None:
                combined = f"{badge.text} {SELECTION_MARKER} {label}"
                if limit >= 2 and fit_cells(combined, width) != combined:
                    return [(badge.style.value, badge.text), marked]
                return [(badge.style.value, fit_cells(combined, width))]
            return [marked]
        prefix: list[tuple[str, str]] = []
        body_limit = limit
        if badge is not None:
            if limit == 1:
                return [(badge.style.value, fit_cells(f"{badge.text} {SELECTION_MARKER} {label}", width))]
            prefix.append((badge.style.value, badge.text))
            body_limit = limit - 1
        max_scroll = max(0, len(body_lines) - body_limit)
        scroll = min(state.scroll_offset, max_scroll)
        scroll = min(index, max(scroll, index - body_limit + 1))
        if (
            body_limit >= 2
            and index == scroll + body_limit - 1
            and index + 1 < len(body_lines)
            and body_lines[index + 1].key is None
        ):
            scroll = min(max_scroll, scroll + 1)
        rendered = list(prefix)
        for offset, line in enumerate(body_lines[scroll : scroll + body_limit], start=scroll):
            rendered.append(marked if offset == index else (line.style.value, line.text))
        return rendered

    def decorate(self, rows):
        decorated = []
        for style, text in rows:
            if isinstance(text, PanelCaption) and self._grant(text.panel_id) is not None:
                from .source_view import SELECTION_MARKER

                focused = self.focus is not None and self.focus.panel == text.panel_id
                shortcut = f"Enter  {SELECTION_MARKER}" if focused else "Tab"
                text = PanelCaption(f"{shortcut} {text}", text.panel_id)
                style = "selection" if focused else style
            decorated.append((style, text))
        return decorated

    def observe_paint(self, rows):
        panels = dict.fromkeys(text.panel_id for _, text in rows if isinstance(text, PanelCaption))
        self.painted = tuple(grant for panel in panels if (grant := self._grant(panel)) is not None)
        if self.focus not in self.painted:
            self.focus = None

    def navigate(self, kind, key, *, permitted: bool) -> bool:
        if self.opened:
            self._input(kind, key)
            return True
        if not permitted:
            self.focus = None
            return False
        if kind == InputEventKind.KEY and key in (9, "\t") and self.painted:
            order = (*self.painted, None)
            self.focus = order[(order.index(self.focus) + 1) % len(order)]
            return self.focus is not None
        focus, self.focus = self.focus, None
        if focus is None:
            return False
        from .source_view import _has_evidence_view, load_view_state

        if (
            not (
                kind == InputEventKind.KEY and key in (10, 13, "\n", "\r", curses.KEY_ENTER)
                or kind == InputEventKind.EDIT and key == "newline"
            )
            or self._grant(focus.panel) != focus
            or not _has_evidence_view(self.host, focus.source)
        ):
            return False
        self.opened = focus
        self.state = load_view_state(
            self.client.state, self.client.run, focus.source, focus.view, focus.state_key,
        )
        return True

    def rows(self, capacity, width):
        from .source_view import SELECTION_MARKER, render_frame

        grant = self.opened
        show_actions = capacity >= 3
        self.frame = frame = render_frame(
            self.host, grant.source, grant.view, {}, capacity + 1 - int(show_actions), width + 3, self.state, inspect_hint=False,
        )
        rows = [(frame.header_style, frame.header_text), *(
            ("selection", fit_cells(f"{SELECTION_MARKER} {line.text}", width))
            if index == frame.marked_row else (line.style.value, line.text)
            for index, line in enumerate(frame.visible_lines)
        )]
        if show_actions:
            actions = "Backspace list · Esc composer" if self.state.inspecting else "Esc composer"
            if self.state.inspecting is None and frame.selectable_keys:
                actions = "↑↓ select · Enter inspect · " + actions
            rows.append(("muted", fit_cells(actions, width)))
        return rows[:capacity]

    def _input(self, kind, key):
        from .source_view import _selected_index, apply_input, save_view_state

        grant, frame, state = self.opened, self.frame, self.state
        if frame is None:
            return
        if kind == InputEventKind.KEY and key in (10, 13):
            key = "\n"
        if state.inspecting is not None and kind == InputEventKind.KEY and key in (
            8, 127, curses.KEY_BACKSPACE, "\b", "\x7f",
        ):
            # Use the source viewer's back transition. Physical Esc belongs to the composer.
            kind, key = InputEventKind.ESC, "\x1b"
        before = state.key_tuple()
        if apply_input(state, [(kind, key)], frame.selectable_keys, frame.body_rows, len(frame.all_lines)):
            self.close()
            return
        if state.inspecting is None and (before[0], before[4]) != (state.selected_key, state.selected_occurrence):
            index = _selected_index((line.key for line in frame.all_lines),
                                    state.selected_key, state.selected_occurrence)
            if index is not None:
                state.scroll_offset = min(
                    index, max(state.scroll_offset, index - frame.body_rows + 1),
                )
        if state.key_tuple() != before:
            save_view_state(
                self.client.state, self.client.run, grant.source, grant.view, state, grant.state_key,
            )
