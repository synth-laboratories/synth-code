"""Interactive TUI `/plugins` panel renderer and keyboard controller (SUB-595)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..cells import clip_words
from ..channels import Channel
from ..labels import code_label, refusal_words
from ..plugin_envs import packages_left_behind
from ..plugin_registry_types import PluginOrigin
from . import plain_words
from .controller import PluginsUIController
from .models import (
    PENDING_APPROVAL,
    BlastRadiusPreview,
    ClientPreservedState,
    PluginDetailView,
    PluginListItem,
    PluginMutationAction,
    PluginsChangedEvent,
    PluginSourceFilter,
    PluginsSnapshot,
    PluginStatusBadge,
)
from .refusals import CHANGE_ERRORS, blocker_text, refusal_code, refusal_line
from .slash_handler import SlashCommandResponse, handle_plugins_slash

__all__ = (
    "SOURCE_FILTER_ORDER",
    "PluginsTuiPanel",
    "SlashCommandResponse",
    "TuiActionResult",
    "TuiPanelMode",
    "TuiRenderedFrame",
    "handle_plugins_slash",
)

SOURCE_FILTER_ORDER: tuple[PluginSourceFilter, ...] = (
    PluginSourceFilter.ALL,
    PluginSourceFilter.BUNDLED,
    PluginSourceFilter.LOCAL,
    PluginSourceFilter.USER,
    PluginSourceFilter.PROJECT,
    PluginSourceFilter.COMMUNITY,
    PluginSourceFilter.MCP,
)

# A mark and a word: the state reads the same without colour. The filled mark is only for the person.
_STATES: Mapping[PluginStatusBadge, tuple[str, str]] = {
    PluginStatusBadge.ACTIVE: ("✓", "On"),
    PluginStatusBadge.READY: ("✓", "On"),
    PluginStatusBadge.IDLE: ("○", "Idle"),
    PluginStatusBadge.DISABLED: ("−", "Off"),
    PluginStatusBadge.REVOKED: ("−", "Access revoked"),
    PluginStatusBadge.AWAITING_APPROVAL: ("●", "Needs approval"),
    PluginStatusBadge.AWAITING_ENV: ("!", "Needs setup"),
    PluginStatusBadge.UNAVAILABLE: ("?", "Unavailable"),
    PluginStatusBadge.ERROR: ("×", "Failed"),
    PluginStatusBadge.DEGRADED: ("!", "Partly working"),
}
_STATE_WORDS: Mapping[str, str] = {badge.value: word for badge, (_, word) in _STATES.items()}
_STATE_CELLS = 15
# These words are the reason too, so no second one stands beside them.
_SAYS_WHY = frozenset({PluginStatusBadge.AWAITING_APPROVAL, PluginStatusBadge.REVOKED})

_SOURCE_LABELS: Mapping[PluginSourceFilter, str] = {
    PluginSourceFilter.ALL: "All",
    PluginSourceFilter.BUNDLED: "Bundled",
    PluginSourceFilter.LOCAL: "Local",
    PluginSourceFilter.USER: "User",
    PluginSourceFilter.PROJECT: "Project",
    PluginSourceFilter.COMMUNITY: "Community",
    PluginSourceFilter.MCP: "MCP",
}
_ORIGINS: Mapping[PluginOrigin, str] = {
    PluginOrigin.BUILT_IN: "Bundled",
    PluginOrigin.USER: "Yours",
    PluginOrigin.PROJECT: "This project",
    PluginOrigin.SESSION: "This session",
    PluginOrigin.COMMUNITY: "Community",
}
_NONE = "–"


class TuiPanelMode(StrEnum):
    LIST = "list"
    INSPECT = "inspect"
    PERMISSIONS = "permissions"
    ACTIVITY = "activity"
    CONFIRM = "confirm"
    SEARCH = "search"


def _state(item: PluginListItem) -> tuple[str, str]:
    """The plugin's own mark and word, or why this organization cannot use it."""
    return ("−", item.access.label) if item.locked else _STATES[item.status_badge]


def outcome_word(status: str) -> str:
    """What a change came to: the list's own word for a state it shows, else what was done."""
    return _STATE_WORDS.get(status) or code_label(status)


def _reason(code: str) -> str:
    words = refusal_words(code)
    return words[:1].upper() + words[1:]


@dataclass(frozen=True, slots=True)
class TuiRenderedFrame:
    """Width-bounded rendered TUI frame (invariant: every line <= `width`)."""

    width: int
    height: int
    mode: TuiPanelMode
    lines: tuple[str, ...]
    selected_plugin_id: str | None
    revision: int
    footer_hints: str

    def __post_init__(self) -> None:
        if self.width < 20:
            raise ValueError("tui_width_too_small")
        for idx, line in enumerate(self.lines):
            if len(line) > self.width:
                raise ValueError(f"tui_line_overflow at line {idx}: {len(line)} > {self.width}")

    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass(frozen=True, slots=True)
class TuiActionResult:
    """Outcome of handling one keystroke in `PluginsTuiPanel`."""

    handled: bool
    mode: TuiPanelMode
    closed: bool = False
    status_label: str = ""
    error_code: str | None = None
    revision: int = 0


_LEFT_BEHIND = "Not read: ~/.synth-code/plugins/user. SYNTH_CODE_HOME is another folder."


def _fit(text: str, width: int) -> str:
    clean = text.replace("\n", " ").replace("\r", " ")
    if len(clean) <= width:
        return clean
    if width <= 1:
        return clean[:width]
    return clean[: width - 1] + "…"


class PluginsTuiPanel:
    """Interactive `/plugins` panel with responsive 42/56/84-col rendering and live sync."""

    def __init__(
        self,
        controller: PluginsUIController,
        *,
        client_id: str = "tui",
        initial_source: PluginSourceFilter = PluginSourceFilter.ALL,
        experimental_only: bool | None = None,
    ) -> None:
        self.controller = controller
        self.client_id = client_id
        self.experimental_only = experimental_only
        self.mode = TuiPanelMode.LIST
        self._return_mode = TuiPanelMode.LIST
        self.closed = False
        self.status_label = _LEFT_BEHIND if packages_left_behind() else ""
        self.last_change: str | None = None
        self.pending_preview: BlastRadiusPreview | None = None
        self._confirming = False
        self._selected_index = 0
        self._detail_scroll = 0
        self._snapshot: PluginsSnapshot = controller.list_plugins(
            source=initial_source, experimental=experimental_only
        )
        self._events_received: list[PluginsChangedEvent] = []

        initial_plugin = self._snapshot.items[0].id if self._snapshot.items else None
        self.controller.register_client(
            client_id,
            callback=self.on_plugins_changed,
            initial_state=ClientPreservedState(
                client_id=client_id,
                focused_panel="plugins",
                focused_plugin_id=initial_plugin,
                source_filter=initial_source,
                last_revision=self._snapshot.revision,
            ),
        )

    @property
    def state(self) -> ClientPreservedState:
        return self.controller.client_state(self.client_id)

    @property
    def at_list(self) -> bool:
        return self.mode is TuiPanelMode.LIST

    @property
    def snapshot(self) -> PluginsSnapshot:
        return self._snapshot

    @property
    def events_received(self) -> tuple[PluginsChangedEvent, ...]:
        return tuple(self._events_received)

    @property
    def selected_item(self) -> PluginListItem | None:
        if not self._snapshot.items:
            return None
        idx = min(max(0, self._selected_index), len(self._snapshot.items) - 1)
        return self._snapshot.items[idx]

    def set_draft(self, text: str, *, recipient: str = "core") -> ClientPreservedState:
        return self.controller.update_client_state(
            self.client_id, draft_text=text, draft_recipient=recipient
        )

    def set_pinned_threads(self, threads: tuple[str, ...]) -> ClientPreservedState:
        return self.controller.update_client_state(self.client_id, pinned_threads=threads)

    def set_source_filter(self, source: PluginSourceFilter) -> PluginsSnapshot:
        self.controller.update_client_state(self.client_id, source_filter=source)
        return self.refresh()

    def set_search_query(self, query: str) -> PluginsSnapshot:
        self.controller.update_client_state(self.client_id, search_query=query)
        return self.refresh()

    def refresh(self) -> PluginsSnapshot:
        st = self.state
        prev_id = st.focused_plugin_id
        self._snapshot = self.controller.list_plugins(
            source=st.source_filter,
            query=st.search_query,
            experimental=self.experimental_only,
        )
        if not self._snapshot.items:
            self._selected_index = 0
        elif prev_id is not None:
            ids = [item.id for item in self._snapshot.items]
            if prev_id in ids:
                self._selected_index = ids.index(prev_id)
            else:
                self._selected_index = min(self._selected_index, len(self._snapshot.items) - 1)
                self.controller.update_client_state(
                    self.client_id, focused_plugin_id=self._snapshot.items[self._selected_index].id
                )
        else:
            self._selected_index = 0
            self.controller.update_client_state(
                self.client_id, focused_plugin_id=self._snapshot.items[0].id
            )
        return self._snapshot

    def on_plugins_changed(self, event: PluginsChangedEvent) -> None:
        """Live cross-client sync callback; preserves drafts, focus, pinned threads, and filter."""
        self._events_received.append(event)
        self.refresh()
        self.status_label = f"{event.plugin_id} · {plain_words.done(event.action)} elsewhere"

    def disconnect(self) -> None:
        self.controller.unregister_client(self.client_id)

    def reconnect(self) -> tuple[PluginsSnapshot, ClientPreservedState, bool]:
        """Reconnect after transport drop, preserving drafts, focus, search, filter, and pins."""
        snap, state, changed = self.controller.reconnect_client(
            self.client_id, callback=self.on_plugins_changed
        )
        self._snapshot = self.controller.list_plugins(
            source=state.source_filter,
            query=state.search_query,
            experimental=self.experimental_only,
        )
        if self._snapshot.items and state.focused_plugin_id is not None:
            ids = [item.id for item in self._snapshot.items]
            self._selected_index = ids.index(state.focused_plugin_id) if state.focused_plugin_id in ids else 0
        else:
            self._selected_index = 0
        if changed:
            self.status_label = f"synced r{snap.revision}"
        return self._snapshot, self.state, changed

    # ------------------------------------------------------------------
    # Keyboard navigation
    # ------------------------------------------------------------------

    def handle_key(self, key: str) -> TuiActionResult:
        """Process one keystroke (`↑/↓`, `Tab`, `/`, `Enter`, `e`, `p`, `a`, `x`, `Esc`).

        A refused read or change is a result with its code: the caller's key loop keeps running.
        """
        try:
            return self._handle_key(key)
        except CHANGE_ERRORS as error:
            return self._refused(refusal_code(error), refusal_line(error))

    def look_again(self) -> None:
        """Show what another process changed. The rows stay when the files cannot be read."""
        try:
            self.controller.look_again()
        except CHANGE_ERRORS as error:
            self.status_label = f"Stale · {refusal_line(error)}"

    def _refused(self, code: str, text: str) -> TuiActionResult:
        self.status_label = text
        return TuiActionResult(
            True, self.mode, status_label=text, error_code=code, revision=self._snapshot.revision
        )

    def _handle_key(self, key: str) -> TuiActionResult:
        if self.mode is TuiPanelMode.SEARCH:
            return self._handle_search_key(key)
        if self.mode is TuiPanelMode.CONFIRM:
            return self._handle_confirm_key(key)

        if key in ("Esc", "Escape", "\x1b"):
            if self.mode is TuiPanelMode.LIST:
                self.closed = True
                return TuiActionResult(True, self.mode, closed=True, revision=self._snapshot.revision)
            self.mode = TuiPanelMode.LIST
            self._detail_scroll = 0
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)

        if key in ("Up", "↑", "k"):
            if self.mode is TuiPanelMode.LIST and self._snapshot.items:
                self._selected_index = max(0, self._selected_index - 1)
                self.controller.update_client_state(
                    self.client_id, focused_plugin_id=self._snapshot.items[self._selected_index].id
                )
            elif self.mode is not TuiPanelMode.LIST:
                self._detail_scroll = max(0, self._detail_scroll - 1)
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)

        if key in ("Down", "↓", "j"):
            if self.mode is TuiPanelMode.LIST and self._snapshot.items:
                self._selected_index = min(len(self._snapshot.items) - 1, self._selected_index + 1)
                self.controller.update_client_state(
                    self.client_id, focused_plugin_id=self._snapshot.items[self._selected_index].id
                )
            elif self.mode is not TuiPanelMode.LIST:
                self._detail_scroll += 1
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)

        if self.mode is TuiPanelMode.LIST and key in ("Tab", "Right", "→"):
            idx = SOURCE_FILTER_ORDER.index(self.state.source_filter)
            self.set_source_filter(SOURCE_FILTER_ORDER[(idx + 1) % len(SOURCE_FILTER_ORDER)])
            return TuiActionResult(True, self.mode, status_label=self.state.source_filter.value, revision=self._snapshot.revision)

        if self.mode is TuiPanelMode.LIST and key in ("Shift+Tab", "Left", "←"):
            idx = SOURCE_FILTER_ORDER.index(self.state.source_filter)
            self.set_source_filter(SOURCE_FILTER_ORDER[(idx - 1) % len(SOURCE_FILTER_ORDER)])
            return TuiActionResult(True, self.mode, status_label=self.state.source_filter.value, revision=self._snapshot.revision)

        if self.mode is TuiPanelMode.LIST and key == "/":
            self.mode = TuiPanelMode.SEARCH
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)

        selected = self.selected_item
        if selected is None:
            return TuiActionResult(False, self.mode, status_label="empty", revision=self._snapshot.revision)

        if key in ("Enter", "Return", "\r", "\n"):
            self.mode = TuiPanelMode.INSPECT
            self._detail_scroll = 0
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)

        if key == "p":
            self.mode = TuiPanelMode.PERMISSIONS
            self._detail_scroll = 0
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)

        if key == "a":
            self.mode = TuiPanelMode.ACTIVITY
            self._detail_scroll = 0
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)

        # A letter only asks. Its preview stands on Cancel, so a typed word and Enter change nothing.
        if key == "e":
            action = PluginMutationAction.DISABLE if selected.enabled else PluginMutationAction.ENABLE
            return self._open_preview(action, selected.id)

        if key == "x":
            return self._open_preview(PluginMutationAction.REMOVE, selected.id)

        if key == "u":
            return self._open_preview(PluginMutationAction.UNDO, selected.id)

        if self.mode is TuiPanelMode.PERMISSIONS and key == "g":
            return self._open_preview(
                PluginMutationAction.GRANT_PERMISSION,
                selected.id,
                params={"role": "owner", "action_name": "invoke", "tools": list(selected.tool_names)},
            )

        if self.mode is TuiPanelMode.PERMISSIONS and key == "r":
            return self._open_preview(PluginMutationAction.REVOKE_PERMISSION, selected.id)

        return TuiActionResult(False, self.mode, revision=self._snapshot.revision)

    def _handle_search_key(self, key: str) -> TuiActionResult:
        if key in ("Esc", "Escape", "\x1b"):
            self.set_search_query("")
            self.mode = TuiPanelMode.LIST
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
        if key in ("Enter", "Return", "\r", "\n"):
            self.mode = TuiPanelMode.LIST
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
        if key in ("Backspace", "\x7f", "\b"):
            self.set_search_query(self.state.search_query[:-1])
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
        if len(key) == 1 and key.isprintable():
            self.set_search_query(self.state.search_query + key)
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
        return TuiActionResult(False, self.mode, revision=self._snapshot.revision)

    def _open_preview(
        self,
        action: PluginMutationAction,
        plugin_id: str,
        *,
        params: Mapping[str, Any] | None = None,
    ) -> TuiActionResult:
        preview = self.controller.preview_mutation(action, plugin_id, params=params)
        self.ask(preview, confirming=False)
        return TuiActionResult(True, self.mode, status_label=preview.summary_label, revision=self._snapshot.revision)

    def ask(self, preview: BlastRadiusPreview, *, confirming: bool) -> None:
        """Show PREVIEW. A whole command asked for it already, so there Enter confirms at once."""
        self.status_label = ""
        self._return_mode = self.mode
        self.pending_preview = preview
        self._confirming = confirming and not preview.blocked
        self.mode = TuiPanelMode.CONFIRM
        self._detail_scroll = 0

    def _handle_confirm_key(self, key: str) -> TuiActionResult:
        preview = self.pending_preview
        if preview is None:
            self.mode = self._return_mode
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
        if (step := {"Up": -1, "↑": -1, "Down": 1, "↓": 1}.get(key)) is not None:
            # What is being confirmed can be longer than the pane: all of it can be read.
            self._detail_scroll = max(0, self._detail_scroll + step)
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
        if key in ("Right", "→", "Left", "←", "Tab", "Shift+Tab"):
            self._confirming = not preview.blocked and key in ("Right", "→", "Tab")
            return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
        entered = key in ("Enter", "Return", "\r", "\n")
        if key in ("Esc", "Escape", "\x1b") or _is_letter(key) or (entered and not self._confirming):
            self._leave_confirm()
            self.controller.decline_mutation(preview.preview_id)
            self.status_label = "" if preview.blocked else f"Declined {_verb(preview)} {preview.plugin_id}"
            return TuiActionResult(True, self.mode, status_label=self.status_label, revision=self._snapshot.revision)
        if not entered:
            return TuiActionResult(False, self.mode, revision=self._snapshot.revision)
        self._leave_confirm()
        result = self.controller.commit_mutation(
            preview.preview_id,
            confirmation_digest=preview.confirmation_digest,
            confirm=True,
            source_client=self.client_id,
        )
        self.controller.update_client_state(self.client_id, focused_plugin_id=result.plugin_id)
        self.refresh()
        self.status_label = f"{code_label(result.action.value).lower()} {result.plugin_id} · {outcome_word(result.status)}"
        self.last_change = self.status_label
        return TuiActionResult(True, self.mode, status_label=self.status_label, revision=result.revision)

    def _leave_confirm(self) -> None:
        self.pending_preview = None
        self.mode = self._return_mode
        self._detail_scroll = 0

    # ------------------------------------------------------------------
    # Responsive rendering at 42, 56, 84+ columns (zero instructional copy)
    # ------------------------------------------------------------------

    def render(self, width: int = 84, height: int = 24) -> TuiRenderedFrame:
        if width < 20:
            raise ValueError("tui_width_too_small")
        narrow = width <= 48
        medium = 48 < width <= 72
        lines: list[str] = []

        # Header
        title = "Plugins" if not self.experimental_only else "Experimental"
        shown, total = len(self._snapshot.items), self._snapshot.total_count
        lines.append(_fit(f"{title} · {total}" if shown == total else f"{title} · {shown} of {total}", width))

        # Source tabs & search row
        if self.mode in (TuiPanelMode.LIST, TuiPanelMode.SEARCH):
            lines.append(_fit(self._render_tabs(width, narrow=narrow, medium=medium), width))
            q = self.state.search_query
            search_prefix = "/ " if self.mode is TuiPanelMode.SEARCH else "Filter: "
            if q or self.mode is TuiPanelMode.SEARCH:
                cursor = "▌" if self.mode is TuiPanelMode.SEARCH else ""
                lines.append(_fit(f"{search_prefix}{q}{cursor}", width))
            lines.append("─" * width)
            body = self._render_list_body(width, narrow=narrow, medium=medium)
            footer = self._footer_for(self.mode, narrow=narrow)
        elif self.mode is TuiPanelMode.CONFIRM and self.pending_preview is not None:
            lines.append("─" * width)
            body = self._render_confirm_body(self.pending_preview, width, narrow=narrow)
            footer = _confirm_footer(self.pending_preview, confirming=self._confirming)
        else:
            lines.append("─" * width)
            selected = self.selected_item
            if selected is None:
                body = ["No plugin selected"]
            else:
                detail = self.controller.inspect_plugin(selected.id)
                if self.mode is TuiPanelMode.INSPECT:
                    body = self._render_inspect_body(detail, width, narrow=narrow)
                elif self.mode is TuiPanelMode.PERMISSIONS:
                    body = self._render_permissions_body(detail, width, narrow=narrow)
                else:
                    body = self._render_activity_body(detail, width, narrow=narrow)
            footer = self._footer_for(self.mode, narrow=narrow)

        status = [_fit(self.status_label, width)] if self.status_label else []
        reserved = len(lines) + len(status) + 2  # separator + footer
        body_budget = max(1, height - reserved)
        if self.mode in (TuiPanelMode.LIST, TuiPanelMode.SEARCH):
            start = max(0, self._selected_index - body_budget + 1)
        else:
            start = self._detail_scroll = min(self._detail_scroll, max(0, len(body) - body_budget))
        visible = body[start : start + body_budget]
        if self.mode is TuiPanelMode.CONFIRM and len(body) > body_budget:
            # The whole change can be read before it is confirmed, so it says where it is.
            footer = f"↑↓ {start + len(visible)}/{len(body)} · {footer}"
        lines.extend(_fit(row, width) for row in visible)
        lines.append("─" * width)
        lines.extend(status)
        lines.append(_fit(footer, width))

        selected_id = self.selected_item.id if self.selected_item else None
        return TuiRenderedFrame(
            width=width,
            height=height,
            mode=self.mode,
            lines=tuple(lines[:height]),
            selected_plugin_id=selected_id,
            revision=self._snapshot.revision,
            footer_hints=_fit(footer, width),
        )

    def _render_tabs(self, width: int, *, narrow: bool, medium: bool) -> str:
        active = self.state.source_filter
        counts = self._snapshot.counts_by_source
        def token(src: PluginSourceFilter) -> str:
            named = f"{_SOURCE_LABELS[src]} {counts.get(src.value, 0)}"
            return f"[{named}]" if src is active else named

        if narrow or medium:
            # The filter in use; Tab shows the others one by one.
            return token(active)

        # What came with the product and what the person added; Tab brings any other filter to the third place.
        shown = [PluginSourceFilter.ALL, PluginSourceFilter.BUNDLED, PluginSourceFilter.LOCAL]
        if active not in shown:
            shown[-1] = active
        return _fit(" · ".join(map(token, shown)), width)

    def _render_list_body(self, width: int, *, narrow: bool, medium: bool) -> list[str]:
        if not self._snapshot.items:
            if self.state.search_query:
                return [f"No matches: {self.state.search_query}"]
            return ["No plugins"]
        rows: list[str] = []
        for idx, item in enumerate(self._snapshot.items):
            marker = "› " if idx == self._selected_index else "  "
            mark, word = _state(item)
            name_w = min(22, width - len(marker) - len(mark) - _STATE_CELLS - 2)
            row = f"{marker}{mark} {_fit(item.id, name_w):<{name_w}} {word}"
            if item.refusal_reason and item.status_badge not in _SAYS_WHY and not item.locked and not narrow:
                lead = f"{row:<{len(marker) + name_w + _STATE_CELLS + 4}}"
                row = lead + clip_words(_reason(item.refusal_reason), width - len(lead))
            rows.append(row)
        return rows

    def _render_inspect_body(self, detail: PluginDetailView, width: int, *, narrow: bool) -> list[str]:
        item = detail.item
        _, word = _state(item)
        lines: list[str] = [
            f"{item.id} {item.version} · {word}",
            *([] if item.channel is Channel.STANDARD else [
                f"Channel: {code_label(item.channel.value)}" + ("" if item.locked else f" · Access: {item.access.label}")]),
            f"From: {_ORIGINS[item.origin]}",
            f"Used by: {', '.join(item.roles) or _NONE}",
        ]
        # Contributions
        adds = ", ".join(f"{len(v)} {plain_words.words(k)}" for k, v in detail.contributions.items()) or _NONE
        lines.append(f"Adds: {adds}")
        if detail.test_report is not None:
            lines.append(f"Tests: {detail.test_report.label}")
        # Tool availability
        if detail.tool_availability:
            for tool in detail.tool_availability:
                state = "On" if tool.available else f"Off, {refusal_words(tool.reason_code)}" if tool.reason_code else "Off"
                lines.append(f"  {tool.tool_id} · {state}")
        # Dependencies & dependents
        deps = ", ".join(
            f"{plain_words.need(d.target, d.kind)}{' (optional)' if d.optional else ''}{'' if d.satisfied is not False else ' (missing)'}"
            for d in detail.dependencies
        ) or _NONE
        lines.append(f"Needs: {deps}")
        if detail.dependents:
            lines.append(f"Needed by: {', '.join(detail.dependents)}")
        # Effective settings & conflicts
        cfg = detail.effective_config
        cfg_pairs = " · ".join(plain_words.settings(dict(sorted(cfg.values.items())[: (2 if narrow else 4)])))
        lines.append(f"Settings: {cfg_pairs or 'As shipped'}")
        if cfg.conflicts:
            first = cfg.conflicts[0]
            lines.append(f"Conflicts: {len(cfg.conflicts)} ({plain_words.conflict(first.key, first.kind)})")
        if detail.approval_note is not None:
            lines.append(f"Approval: {detail.approval_note}")
        # Recoverable errors
        if detail.recoverable_errors:
            for err in detail.recoverable_errors[:3]:
                lines.append(
                    f"Blocked: {err.detail}" if err.stage in ("services", "roles") else f"Failed: {code_label(err.code)}"
                )
        elif detail.item.refusal_reason and item.status_badge not in _SAYS_WHY:
            lines.append(f"Cause: {_reason(detail.item.refusal_reason)}")
        if detail.active_jobs:
            lines.append(f"Active jobs: {len(detail.active_jobs)}")
        return lines

    def _render_permissions_body(self, detail: PluginDetailView, width: int, *, narrow: bool) -> list[str]:
        perms = detail.permissions
        lines: list[str] = [
            f"{detail.item.id} · Permissions",
            f"Asks for: {', '.join(map(plain_words.capability, perms.declared_permissions)) or _NONE}",
            f"Has: {', '.join(map(plain_words.capability, perms.effective_permissions)) or _NONE}",
            f"Your approval: {'Required' if perms.requires_owner_approval else 'Not needed'}",
        ]
        if detail.role_access:
            lines.append("Access:")
            for role in detail.role_access:
                because = f", {refusal_words(role.refusal_reason)}" if role.refusal_reason else ""
                lines.append(f"  {role.role}: {'Allowed' if role.allowed else f'Not allowed{because}'}")
        if not perms.declared_permissions and not detail.role_access:
            lines.append("No permissions")
        return lines

    def _render_activity_body(self, detail: PluginDetailView, width: int, *, narrow: bool) -> list[str]:
        lines: list[str] = [
            f"{detail.item.id} · Activity · {code_label(detail.item.runtime_activity.value)}",
            f"Sources: {', '.join(detail.active_sources) or _NONE}",
        ]
        if not detail.recent_attempts and not detail.decision_receipts and not detail.recoverable_errors:
            lines.append("No activity")
            return lines
        for entry in detail.recent_attempts[-6:]:
            refused = f" · {code_label(entry.refusal_code)}" if entry.refusal_code else ""
            lines.append(f"  {code_label(entry.kind)}{refused}")
        for rec in detail.decision_receipts[-4:]:
            verdict = "Allowed" if rec["allowed"] else code_label(rec["code"])
            lines.append(f"  {rec['role']} · {plain_words.words(rec['action'])} · {verdict}")
        for err in detail.recoverable_errors[:3]:
            lines.append(f"  Failed · {code_label(err.code)}")
        return lines

    def _render_confirm_body(self, preview: BlastRadiusPreview, width: int, *, narrow: bool) -> list[str]:
        lines: list[str] = [f"{'Blocked' if preview.blocked else 'Confirm'}: {_verb(preview)} {preview.plugin_id}"]
        if preview.blocked:
            # Its effects are not listed: none of them will happen.
            return [*lines, *_labelled_wrap("Cause: ", [blocker_text(preview.blocker_reason, preview.plugin_id)], width)]
        # `/plugins confirm` takes this value, so it stands above what can be longer than the screen.
        lines.append(f"Digest: {preview.confirmation_digest[:12]}")
        # One phrase per role change: a revoke of six capabilities is one `craftax loses access`.
        role_phrases = tuple(dict.fromkeys(
            plain_words.role_impact(r.role, r.impact, preview.plugin_id) for r in preview.affected_roles
            if plain_words.review(r.impact) is None))
        reviews = dict.fromkeys(filter(None, (plain_words.review(r.impact) for r in preview.affected_roles)))
        roles = ", ".join(role_phrases) or _NONE
        deps = ", ".join(f"{d.plugin_id} {plain_words.words(d.impact)}" for d in preview.dependent_plugins) or _NONE
        lines.append(f"Roles ({len(role_phrases)}): {roles}")
        lines.append(f"Dependents ({len(preview.dependent_plugins)}): {deps}")
        # qsb43: what the change stops: reads waiting on approval, then running jobs; never `none` while one waits.
        pending = [j for j in preview.active_jobs if j.state == PENDING_APPROVAL]
        running = [j for j in preview.active_jobs if j.state != PENDING_APPROVAL]
        if pending:
            lines.extend(_labelled_wrap(f"Pending reads ({len(pending)}): ", [", ".join(j.subject or "file" for j in pending)], width))
        if running or not pending:
            jobs = ", ".join(f"{j.subject or j.operation or j.job_id}" for j in running) or _NONE
            lines.append(f"Active jobs ({len(running)}): {jobs}")
        # Every change in full, hard-wrapped: the widened part is what the owner judges (qfr43).
        changes = dict.fromkeys([*(("Review", asked) for asked in reviews), *map(plain_words.access_change, preview.permission_changes)])
        for label, text in changes:
            lines.extend(_labelled_wrap(f"{label}: ", [text], width))
        lines.extend(plain_words.setting_change(change) for change in preview.config_changes[:3])
        if preview.review is not None:
            lines.extend(part for row in preview.review.rows() for part in _labelled_wrap("", [row], width))
        return lines

    @staticmethod
    def _footer_for(mode: TuiPanelMode, *, narrow: bool) -> str:
        if mode is TuiPanelMode.SEARCH:
            return "Enter apply · Esc clear"
        if mode is TuiPanelMode.PERMISSIONS:
            return "g grant · r revoke · Esc back"
        if mode in (TuiPanelMode.INSPECT, TuiPanelMode.ACTIVITY):
            return "e on/off · p permissions · a activity · Esc back" if not narrow else "e on/off · Esc back"
        return "Enter open · e on/off · / search · Tab source · Esc close" if not narrow else "Enter open · e on/off · Esc close"


def _is_letter(key: str) -> bool:
    return len(key) == 1 and key.isprintable() and key not in "↑↓←→"


def _confirm_footer(preview: BlastRadiusPreview, *, confirming: bool) -> str:
    """What Enter does now. A change that cannot be made has nothing to confirm."""
    if preview.blocked:
        return "Esc back"
    return "Enter confirm · Esc cancel" if confirming else "→ confirm · Enter cancel"


def _labelled_wrap(label: str, values, width: int) -> list[str]:
    """LABEL then each value on its own rows, hard-wrapped to WIDTH so none is clipped."""
    indent = " " * len(label)
    room = max(1, width - len(label))
    rows: list[str] = []
    for value in values:
        for start in range(0, max(1, len(value)), room):
            rows.append(f"{label if not rows else indent}{value[start:start + room]}")
    return rows


def _verb(preview: BlastRadiusPreview) -> str:
    return plain_words.action(preview.action, installed=preview.current_revision is not None)
