"""Interactive TUI `/plugins` panel renderer and keyboard controller (SUB-595)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..labels import code_label
from ..plugin_registry_types import PluginNotFoundError
from . import plain_words
from .controller import PluginsUIController
from .models import (
    PENDING_APPROVAL,
    BlastRadiusPreview,
    ClientPreservedState,
    PluginDetailView,
    PluginListItem,
    PluginMutationAction,
    PluginSourceFilter,
    PluginStatusBadge,
    PluginsChangedEvent,
    PluginsSnapshot,
    PluginsUiError,
)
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

_BADGE_COMPACT: Mapping[PluginStatusBadge, str] = {
    PluginStatusBadge.ACTIVE: "ON",
    PluginStatusBadge.READY: "RDY",
    PluginStatusBadge.IDLE: "IDL",
    PluginStatusBadge.DISABLED: "OFF",
    PluginStatusBadge.REVOKED: "REV",
    PluginStatusBadge.AWAITING_APPROVAL: "APR",
    PluginStatusBadge.AWAITING_ENV: "ENV",
    PluginStatusBadge.UNAVAILABLE: "N/A",
    PluginStatusBadge.ERROR: "ERR",
    PluginStatusBadge.DEGRADED: "DEG",
}

_BADGE_WIDE: Mapping[PluginStatusBadge, str] = {
    PluginStatusBadge.ACTIVE: "active",
    PluginStatusBadge.READY: "ready",
    PluginStatusBadge.IDLE: "idle",
    PluginStatusBadge.DISABLED: "disabled",
    PluginStatusBadge.REVOKED: "revoked",
    PluginStatusBadge.AWAITING_APPROVAL: "approval",
    PluginStatusBadge.AWAITING_ENV: "env",
    PluginStatusBadge.UNAVAILABLE: "unavailable",
    PluginStatusBadge.ERROR: "error",
    PluginStatusBadge.DEGRADED: "degraded",
}

_SOURCE_SHORT: Mapping[PluginSourceFilter, str] = {
    PluginSourceFilter.ALL: "all",
    PluginSourceFilter.BUNDLED: "bnd",
    PluginSourceFilter.LOCAL: "loc",
    PluginSourceFilter.USER: "usr",
    PluginSourceFilter.PROJECT: "prj",
    PluginSourceFilter.COMMUNITY: "com",
    PluginSourceFilter.MCP: "mcp",
}


class TuiPanelMode(StrEnum):
    LIST = "list"
    INSPECT = "inspect"
    PERMISSIONS = "permissions"
    ACTIVITY = "activity"
    CONFIRM = "confirm"
    SEARCH = "search"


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
        self.status_label = ""
        self.pending_preview: BlastRadiusPreview | None = None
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
        self.status_label = f"r{event.revision} · {code_label(event.action.value).lower()} {event.plugin_id}"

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
        """Process one keystroke (`↑/↓`, `Tab`, `/`, `Enter`, `e`, `p`, `a`, `x`, `Esc`)."""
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

        if key == "e":
            action = PluginMutationAction.DISABLE if selected.enabled else PluginMutationAction.ENABLE
            return self._open_preview(action, selected.id)

        if key == "x":
            return self._open_preview(PluginMutationAction.REMOVE, selected.id)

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
        try:
            preview = self.controller.preview_mutation(action, plugin_id, params=params)
        except (PluginsUiError, PluginNotFoundError) as exc:
            code = exc.code if hasattr(exc, "code") else "preview_error"
            self.status_label = code
            return TuiActionResult(True, self.mode, status_label=code, error_code=code, revision=self._snapshot.revision)
        self._return_mode = self.mode
        self.pending_preview = preview
        self.mode = TuiPanelMode.CONFIRM
        return TuiActionResult(True, self.mode, status_label=preview.summary_label, revision=self._snapshot.revision)

    def _handle_confirm_key(self, key: str) -> TuiActionResult:
        if key in ("Esc", "Escape", "\x1b", "n"):
            self.pending_preview = None
            self.mode = self._return_mode
            self.status_label = "cancelled"
            return TuiActionResult(True, self.mode, status_label="cancelled", revision=self._snapshot.revision)
        if key in ("Enter", "Return", "\r", "\n", "y"):
            preview = self.pending_preview
            if preview is None:
                self.mode = self._return_mode
                return TuiActionResult(True, self.mode, revision=self._snapshot.revision)
            if preview.blocked:
                code = preview.blocker_reason or "mutation_blocked"
                self.status_label = code
                return TuiActionResult(True, self.mode, status_label=code, error_code=code, revision=self._snapshot.revision)
            try:
                res = self.controller.commit_mutation(
                    preview.preview_id,
                    confirmation_digest=preview.confirmation_digest,
                    confirm=True,
                    source_client=self.client_id,
                )
            except PluginsUiError as exc:
                self.status_label = exc.code
                self.pending_preview = None
                self.mode = self._return_mode
                return TuiActionResult(True, self.mode, status_label=exc.code, error_code=exc.code, revision=self._snapshot.revision)
            self.pending_preview = None
            self.mode = self._return_mode
            self.status_label = f"{code_label(res.action.value).lower()} {res.plugin_id} · {res.status}"
            return TuiActionResult(True, self.mode, status_label=self.status_label, revision=res.revision)
        return TuiActionResult(False, self.mode, revision=self._snapshot.revision)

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
        meta = f"r{self._snapshot.revision} · {len(self._snapshot.items)}/{self._snapshot.total_count}"
        if narrow:
            lines.append(_fit(f"{title} {meta}", width))
        else:
            lines.append(_fit(f"{title} · {self._snapshot.edition} · {meta}", width))

        # Source tabs & search row
        if self.mode in (TuiPanelMode.LIST, TuiPanelMode.SEARCH):
            lines.append(_fit(self._render_tabs(width, narrow=narrow, medium=medium), width))
            q = self.state.search_query
            search_prefix = "/ " if self.mode is TuiPanelMode.SEARCH else "Filter: "
            if q or self.mode is TuiPanelMode.SEARCH:
                cursor = "▌" if self.mode is TuiPanelMode.SEARCH else ""
                lines.append(_fit(f"{search_prefix}{q}{cursor}", width))
            lines.append("-" * width)
            body = self._render_list_body(width, narrow=narrow, medium=medium)
            footer = self._footer_for(self.mode, narrow=narrow)
        elif self.mode is TuiPanelMode.CONFIRM and self.pending_preview is not None:
            lines.append("-" * width)
            body = self._render_confirm_body(self.pending_preview, width, narrow=narrow)
            footer = self._footer_for(self.mode, narrow=narrow)
        else:
            lines.append("-" * width)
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

        reserved = len(lines) + 2  # separator + footer
        body_budget = max(1, height - reserved)
        if self.mode in (TuiPanelMode.INSPECT, TuiPanelMode.PERMISSIONS, TuiPanelMode.ACTIVITY):
            start = min(self._detail_scroll, max(0, len(body) - body_budget))
            visible = body[start : start + body_budget]
        else:
            visible = body[:body_budget]
        lines.extend(_fit(row, width) for row in visible)
        lines.append("-" * width)
        status_suffix = f" · {self.status_label}" if self.status_label and not narrow else ""
        lines.append(_fit(footer + status_suffix, width))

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
        if narrow:
            cnt = counts.get(active.value, 0)
            return f"[{active.value}:{cnt}] ({len(SOURCE_FILTER_ORDER)} src)"

        def token(src: PluginSourceFilter) -> str:
            label = _SOURCE_SHORT[src] if medium else src.value
            cnt = counts.get(src.value, 0)
            return f"[{label}:{cnt}]" if src is active else f"{label}:{cnt}"

        # Origins add up to all; local nests user and project (their plugins count in local too);
        # mcp is a kind that overlaps the origins, so it stands apart after a separator.
        nested = f"({token(PluginSourceFilter.USER)} {token(PluginSourceFilter.PROJECT)})"
        origins = " ".join((
            token(PluginSourceFilter.BUNDLED), token(PluginSourceFilter.LOCAL), nested,
            token(PluginSourceFilter.COMMUNITY),
        ))
        joined = " · ".join((token(PluginSourceFilter.ALL), origins, token(PluginSourceFilter.MCP)))
        return _fit(joined, width)

    def _render_list_body(self, width: int, *, narrow: bool, medium: bool) -> list[str]:
        if not self._snapshot.items:
            if self.state.search_query:
                return [f"No matches: {self.state.search_query}"]
            return [f"No plugins ({self.state.source_filter.value})"]
        rows: list[str] = []
        for idx, item in enumerate(self._snapshot.items):
            marker = "› " if idx == self._selected_index else "  "
            err = f" !{item.error_count}" if item.error_count else ""
            if narrow:
                badge = f"[{_BADGE_COMPACT[item.status_badge]}]"
                name_w = max(8, width - len(marker) - len(badge) - len(err) - 1)
                rows.append(f"{marker}{_fit(item.id, name_w):<{name_w}} {badge}{err}")
            elif medium:
                badge = f"[{_BADGE_COMPACT[item.status_badge]}]"
                orig = _SOURCE_SHORT.get(item.source_buckets[0], item.origin.value[:3])
                name_w = max(10, width - len(marker) - len(badge) - len(orig) - len(err) - 3)
                rows.append(f"{marker}{_fit(item.id, name_w):<{name_w}} {orig} {badge}{err}")
            else:
                badge = f"[{_BADGE_WIDE[item.status_badge]}]"
                caps = f"{sum(item.capability_counts.values())}c"
                rows.append(
                    f"{marker}{_fit(item.id, 22):<22} {item.origin.value:<9} {item.effective_scope.value:<8} {badge:<13} {caps}{err}"
                )
        return rows

    def _render_inspect_body(self, detail: PluginDetailView, width: int, *, narrow: bool) -> list[str]:
        item = detail.item
        lines: list[str] = [
            f"{item.id} v{item.version} [{_BADGE_WIDE[item.status_badge]}]",
            f"Origin: {item.origin.value} · Scope: {item.effective_scope.value}",
            f"State: {item.readiness.value} · Activity: {item.runtime_activity.value}",
            f"Roles: {', '.join(item.roles) or 'none'}",
        ]
        # Contributions
        contrib_summary = ", ".join(f"{k}:{len(v)}" for k, v in detail.contributions.items()) or "none"
        lines.append(f"Contrib: {contrib_summary}")
        # Tool availability
        if detail.tool_availability:
            for tool in detail.tool_availability:
                state = "ok" if tool.available else code_label(f"off:{tool.reason_code}")
                lines.append(f"  tool {tool.tool_id} [{state}]")
        # Dependencies & dependents
        deps = ", ".join(
            f"{d.target}{'?' if d.optional else ''}{'' if d.satisfied is not False else '!'}"
            for d in detail.dependencies
        ) or "none"
        lines.append(f"Deps: {deps}")
        if detail.dependents:
            lines.append(f"Dependents: {', '.join(detail.dependents)}")
        # Effective settings & conflicts
        cfg = detail.effective_config
        cfg_pairs = " · ".join(plain_words.settings(dict(sorted(cfg.values.items())[: (2 if narrow else 4)])))
        lines.append(f"Config: {cfg_pairs or 'default'}")
        if cfg.conflicts:
            first = cfg.conflicts[0]
            lines.append(f"Conflicts: {len(cfg.conflicts)} ({plain_words.conflict(first.key, first.kind)})")
        # Recoverable errors
        if detail.recoverable_errors:
            for err in detail.recoverable_errors[:3]:
                act = f" [{err.suggested_action}]" if err.suggested_action else ""
                lines.append(f"Error: {err.code}{act}")
        elif detail.item.refusal_reason:
            lines.append(f"Refusal: {detail.item.refusal_reason}")
        if detail.active_jobs:
            lines.append(f"Active jobs: {len(detail.active_jobs)}")
        return lines

    def _render_permissions_body(self, detail: PluginDetailView, width: int, *, narrow: bool) -> list[str]:
        perms = detail.permissions
        lines: list[str] = [
            f"{detail.item.id} · Permissions",
            f"Declared: {', '.join(map(plain_words.capability, perms.declared_permissions)) or 'none'}",
            f"Effective: {', '.join(map(plain_words.capability, perms.effective_permissions)) or 'none'}",
            f"Approval: {'required' if perms.requires_owner_approval else 'none'}",
        ]
        if detail.role_access:
            lines.append("Role access:")
            for role in detail.role_access:
                st = "allow" if role.allowed else f"deny:{role.refusal_reason or 'off'}"
                grants = f" g={len(role.active_grant_ids)}" if role.active_grant_ids else ""
                lines.append(f"  {role.role}: {st}{grants}")
        if not perms.declared_permissions and not detail.role_access:
            lines.append("No permissions")
        return lines

    def _render_activity_body(self, detail: PluginDetailView, width: int, *, narrow: bool) -> list[str]:
        lines: list[str] = [
            f"{detail.item.id} · Activity ({detail.item.runtime_activity.value})",
            f"Sources: {', '.join(detail.active_sources) or 'none'}",
        ]
        if not detail.recent_attempts and not detail.decision_receipts and not detail.recoverable_errors:
            lines.append("No activity")
            return lines
        for entry in detail.recent_attempts[-6:]:
            ref = f" [{entry.refusal_code}]" if entry.refusal_code else ""
            lines.append(f"  #{entry.seq} {entry.kind}{ref}")
        for rec in detail.decision_receipts[-4:]:
            verdict = "ok" if rec["allowed"] else rec["code"]
            lines.append(f"  dec {rec['role']}:{rec['action']} [{verdict}]")
        for err in detail.recoverable_errors[:3]:
            lines.append(f"  err {err.code} ({err.stage})")
        return lines

    def _render_confirm_body(self, preview: BlastRadiusPreview, width: int, *, narrow: bool) -> list[str]:
        status = "BLOCKED" if preview.blocked else "Confirm"
        lines: list[str] = [
            f"{status}: {plain_words.action(preview.action, installed=preview.current_revision is not None)} "
            f"{preview.plugin_id}",
            f"Digest: {preview.confirmation_digest[:12]}",
        ]
        if preview.blocked and preview.blocker_reason:
            lines.append(f"Blocker: {_plain_blocker(preview)}")
        # One phrase per role change: a revoke of six capabilities is one `craftax loses access`.
        role_phrases = tuple(dict.fromkeys(
            plain_words.role_impact(r.role, r.impact, preview.plugin_id) for r in preview.affected_roles))
        roles = ", ".join(role_phrases) or "none"
        deps = ", ".join(f"{d.plugin_id} {plain_words.words(d.impact)}" for d in preview.dependent_plugins) or "none"
        lines.append(f"Roles ({len(role_phrases)}): {roles}")
        lines.append(f"Dependents ({len(preview.dependent_plugins)}): {deps}")
        # qsb43: what the change stops: reads waiting on approval, then running jobs; never `none` while one waits.
        pending = [j for j in preview.active_jobs if j.state == PENDING_APPROVAL]
        running = [j for j in preview.active_jobs if j.state != PENDING_APPROVAL]
        if pending:
            lines.extend(_labelled_wrap(f"Pending reads ({len(pending)}): ", [", ".join(j.subject or "file" for j in pending)], width))
        if running or not pending:
            jobs = ", ".join(f"{j.subject or j.operation or j.job_id}" for j in running) or "none"
            lines.append(f"Active jobs ({len(running)}): {jobs}")
        # Every change in full, hard-wrapped: the widened part is what the owner judges (qfr43).
        for label, text in map(plain_words.access_change, preview.permission_changes):
            lines.extend(_labelled_wrap(f"{label}: ", [text], width))
        lines.extend(plain_words.setting_change(change) for change in preview.config_changes[:3])
        return lines

    @staticmethod
    def _footer_for(mode: TuiPanelMode, *, narrow: bool) -> str:
        if mode is TuiPanelMode.SEARCH:
            return "↵ apply · Esc clear"
        if mode is TuiPanelMode.CONFIRM:
            return "↵ confirm · Esc cancel"
        if mode is TuiPanelMode.PERMISSIONS:
            return "g grant · r revoke · Esc back" if not narrow else "g/r · Esc"
        if mode in (TuiPanelMode.INSPECT, TuiPanelMode.ACTIVITY):
            return "e toggle · p perms · a act · Esc back" if not narrow else "e p a · Esc"
        return "↑↓ · Tab src · / find · ↵ open · e p a · Esc" if not narrow else "↑↓ ↵ e p a Esc"


def _labelled_wrap(label: str, values, width: int) -> list[str]:
    """LABEL then each value on its own rows, hard-wrapped to WIDTH so none is clipped."""
    indent = " " * len(label)
    room = max(1, width - len(label))
    rows: list[str] = []
    for value in values:
        for start in range(0, max(1, len(value)), room):
            rows.append(f"{label if not rows else indent}{value[start:start + room]}")
    return rows


def _plain_blocker(preview: BlastRadiusPreview) -> str:
    """`no_matching_active_grant` in words (10B): the extension has no access left to revoke."""
    if preview.blocker_reason == "no_matching_active_grant":
        return f"{preview.plugin_id} has no access to revoke"
    return str(preview.blocker_reason)
