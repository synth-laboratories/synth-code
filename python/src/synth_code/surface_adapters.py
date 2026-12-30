"""HostAdapter protocol, MacPill/TUI adapters, and SurfaceMultiplexer.

Projects the canonical daemon ``SurfaceGraph`` onto:
- ``MacPillHostAdapter``: Mac Pill chip-strip + ``VisualPanelWindow`` JSON
  contract (``synth.mac-pill-surfaces.v1``) with unspoofable host-rendered trust
  and stale badges plus ``companion/panels.py``-compatible projection.
- ``TuiHostAdapter``: Zero-dependency modal ANSI/plain-text overlay cards and
  footer tray (``[1: Panel ●] [2: Panel ○]``).
- ``SurfaceMultiplexer``: Coordinates 1..N attached ``HostAdapter`` instances
  over a single ``SurfaceGraphStore`` for zero-duplication cross-host handoff.

Rex panes are not drawn from here: ``rex_panels`` opens, moves and closes them on the person's request.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from textwrap import wrap
from typing import Any, Final, Protocol, runtime_checkable

from .block_store import is_core_panel
from .block_view import card_lines
from .labels import code_label, said_words
from .limits import LIMITS
from .redact import redact as _redact_secrets
from .rex_glyph_floating import (
    DEFAULT_GLYPH_PANEL_BOUNDS,
    FallbackMode,
)
from .rex_layers import (
    Bounds,
)
from .surface_graph import (
    ActorKind,
    FocusPolicy,
    SceneApplyResult,
    SceneRollbackResult,
    SceneSpec,
    SurfaceGraphError,
    SurfaceGraphStore,
    SurfaceKind,
    SurfaceRecord,
    SurfaceRole,
    SurfaceValidationError,
    SurfaceVisibility,
    TargetDigest,
    TrustState,
)

__all__ = [
    "MAC_PILL_SURFACES_SCHEMA",
    "TRUST_BADGE_LABELS",
    "HostActionResult",
    "HostAdapter",
    "HostCapabilities",
    "HostSyncResult",
    "MacPillHostAdapter",
    "SurfaceMultiplexer",
    "SurfaceUserAction",
    "TuiHostAdapter",
    "UserActionKind",
    "format_trust_badge",
]

MAC_PILL_SURFACES_SCHEMA: Final[str] = "synth.mac-pill-surfaces.v1"

TRUST_BADGE_LABELS: Final[Mapping[TrustState, str]] = {
    TrustState.COMPILED_ONLY: "COMPILED ONLY",
    TrustState.SEMANTICALLY_VERIFIED: "SEMANTICALLY VERIFIED",
    TrustState.PROVISIONAL_UNDERSTANDING: "PROVISIONAL",
    TrustState.TIMED_CREDIT: "TIMED CREDIT",
    TrustState.HUMAN_APPROVED: "HUMAN APPROVED",
}

_MAX_PILL_SHORTCUTS: Final[int] = LIMITS.step_tool_calls_max + 1
_DEFAULT_TUI_CARD_WIDTH: Final[int] = LIMITS.rex_pick_choice_chars_max // int("2")

_ANSI_RESET: Final[str] = "\x1b[0m"
_ANSI_BOLD: Final[str] = "\x1b[1m"
_ANSI_DIM: Final[str] = "\x1b[2m"
_ANSI_YELLOW: Final[str] = "\x1b[33m"
_ANSI_GREEN: Final[str] = "\x1b[32m"
_ANSI_RED: Final[str] = "\x1b[31m"
_ANSI_CYAN: Final[str] = "\x1b[36m"

_COMPANION_TARGETS: Final[tuple[str, ...]] = ("rex", "floating", "tui", "text")


def format_trust_badge(trust_state: TrustState | str, *, stale: bool = False) -> str:
    """Return the unspoofable host-rendered trust badge text."""
    state = trust_state if isinstance(trust_state, TrustState) else TrustState(str(trust_state))
    label = TRUST_BADGE_LABELS[state]
    return f"{label} · STALE" if stale else label


class UserActionKind(StrEnum):
    """Host-agnostic user actions emitted by adapters and routed to SurfaceGraph."""

    SHOW = "show"
    HIDE = "hide"
    TOGGLE = "toggle"
    RETIRE = "retire"
    FOCUS = "focus"
    DOCK = "dock"
    FLOAT = "float"
    PIN = "pin"
    UNPIN = "unpin"
    SELECT_CHIP = "select_chip"
    APPROVE = "approve"


@dataclass(frozen=True, slots=True)
class HostCapabilities:
    """Declarative capability vector advertised by a ``HostAdapter``."""

    host_kind: str
    supported_kinds: tuple[SurfaceKind, ...]
    supported_roles: tuple[SurfaceRole, ...]
    supports_floating_layers: bool = False
    supports_splits: bool = False
    supports_detach: bool = False
    supports_focus_free_popup: bool = True
    supports_badges: bool = True
    api_revision: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "host_kind": self.host_kind,
            "supported_kinds": [k.value for k in self.supported_kinds],
            "supported_roles": [r.value for r in self.supported_roles],
            "supports_floating_layers": self.supports_floating_layers,
            "supports_splits": self.supports_splits,
            "supports_detach": self.supports_detach,
            "supports_focus_free_popup": self.supports_focus_free_popup,
            "supports_badges": self.supports_badges,
            "api_revision": self.api_revision,
        }


@dataclass(frozen=True, slots=True)
class SurfaceUserAction:
    """User interaction captured by a host adapter (chip click, Esc, dock, approve, etc.)."""

    action: UserActionKind
    surface_id: str
    adapter_id: str | None = None
    anchor: str | None = None
    bounds: Bounds | None = None
    actor_kind: ActorKind = ActorKind.HUMAN
    target_digests: tuple[TargetDigest, ...] = ()
    user_typing: bool = False

    def __post_init__(self) -> None:
        clean_action = (
            self.action if isinstance(self.action, UserActionKind) else UserActionKind(self.action)
        )
        clean_actor = (
            self.actor_kind
            if isinstance(self.actor_kind, ActorKind)
            else ActorKind(self.actor_kind)
        )
        clean_bounds = Bounds.from_any(self.bounds) if self.bounds is not None else None
        clean_digests = tuple(
            item if isinstance(item, TargetDigest) else TargetDigest.from_dict(item)
            for item in self.target_digests
        )
        object.__setattr__(self, "action", clean_action)
        object.__setattr__(self, "actor_kind", clean_actor)
        object.__setattr__(self, "bounds", clean_bounds)
        object.__setattr__(self, "target_digests", clean_digests)

    @classmethod
    def from_any(cls, action: SurfaceUserAction | Mapping[str, Any]) -> SurfaceUserAction:
        if isinstance(action, cls):
            return action
        if isinstance(action, Mapping):
            return cls(
                action=action["action"],
                surface_id=action["surface_id"],
                adapter_id=action.get("adapter_id"),
                anchor=action.get("anchor"),
                bounds=action.get("bounds"),
                actor_kind=action.get("actor_kind", ActorKind.HUMAN),
                target_digests=tuple(action.get("target_digests", ())),
                user_typing=bool(action.get("user_typing", False)),
            )
        raise SurfaceValidationError(
            "invalid_user_action", "adapter", "action must be a SurfaceUserAction or mapping."
        )


@dataclass(frozen=True, slots=True)
class HostSyncResult:
    """Structured result emitted by ``HostAdapter.sync``."""

    adapter_id: str
    revision: int
    fallback_mode: FallbackMode = FallbackMode.NATIVE
    visible_surface_ids: tuple[str, ...] = ()
    hidden_surface_ids: tuple[str, ...] = ()
    badged_surface_ids: tuple[str, ...] = ()
    retired_surface_ids: tuple[str, ...] = ()
    actions_taken: tuple[str, ...] = ()
    projection: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "revision": self.revision,
            "fallback_mode": self.fallback_mode.value,
            "visible_surface_ids": list(self.visible_surface_ids),
            "hidden_surface_ids": list(self.hidden_surface_ids),
            "badged_surface_ids": list(self.badged_surface_ids),
            "retired_surface_ids": list(self.retired_surface_ids),
            "actions_taken": list(self.actions_taken),
            "projection": dict(self.projection),
        }


@dataclass(frozen=True, slots=True)
class HostActionResult:
    """Structured result emitted by ``HostAdapter.handle_user_action``."""

    adapter_id: str
    action: UserActionKind
    surface_id: str
    accepted: bool
    record: SurfaceRecord | None = None
    detail: str = ""
    requested_mutation: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "action": self.action.value,
            "surface_id": self.surface_id,
            "accepted": self.accepted,
            "record": self.record.to_dict() if self.record is not None else None,
            "detail": self.detail,
            "requested_mutation": dict(self.requested_mutation),
        }


@runtime_checkable
class HostAdapter(Protocol):
    """Protocol implemented by every host surface projection adapter."""

    @property
    def adapter_id(self) -> str: ...

    @property
    def capabilities(self) -> HostCapabilities: ...

    def sync(self, graph_snapshot: Mapping[str, Any]) -> HostSyncResult: ...

    def handle_user_action(
        self, action: SurfaceUserAction | Mapping[str, Any]
    ) -> HostActionResult: ...


# ---------------------------------------------------------------------------
# Snapshot Parsing & Shared Formatting Helpers
# ---------------------------------------------------------------------------


def _parse_snapshot(graph_snapshot: Mapping[str, Any]) -> tuple[int, list[SurfaceRecord]]:
    if not isinstance(graph_snapshot, Mapping):
        raise SurfaceValidationError(
            "invalid_snapshot", "adapter", "graph_snapshot must be a mapping."
        )
    revision = int(graph_snapshot.get("revision", 0))
    raw_surfaces = graph_snapshot.get("surfaces", ())
    if not isinstance(raw_surfaces, Sequence) or isinstance(raw_surfaces, (str, bytes)):
        raise SurfaceValidationError(
            "invalid_snapshot", "adapter", "graph_snapshot['surfaces'] must be a sequence."
        )
    records = [
        item if isinstance(item, SurfaceRecord) else SurfaceRecord.from_dict(item)
        for item in raw_surfaces
    ]
    return revision, records


def _surface_targets_adapter(record: SurfaceRecord, adapter_id: str) -> bool:
    """Return True if ``record`` should visibly display on ``adapter_id``."""
    return record.active_host is None or record.active_host == adapter_id


def _origin(record: SurfaceRecord) -> str:
    """What the card is and who keeps it; its id stands in the list and in `--json`."""
    return " · ".join((code_label(record.kind.value), code_label(record.intent.role.value), code_label(record.owner_role)))


def _render_plain_surface_card(
    record: SurfaceRecord,
    *,
    ansi: bool = False,
    width: int = _DEFAULT_TUI_CARD_WIDTH,
) -> str:
    """Render an unspoofable host-framed plain-text or ANSI card for a surface."""
    badge = format_trust_badge(record.trust_state, stale=record.stale)
    if ansi:
        if record.stale:
            badge_fmt = f"{_ANSI_RED}{_ANSI_BOLD}[{badge}]{_ANSI_RESET}"
        elif record.trust_state in {
            TrustState.SEMANTICALLY_VERIFIED,
            TrustState.HUMAN_APPROVED,
        }:
            badge_fmt = f"{_ANSI_GREEN}{_ANSI_BOLD}[{badge}]{_ANSI_RESET}"
        else:
            badge_fmt = f"{_ANSI_YELLOW}{_ANSI_BOLD}[{badge}]{_ANSI_RESET}"
        title_fmt = f"{_ANSI_BOLD}{record.title}{_ANSI_RESET}"
        meta_fmt = f"{_ANSI_DIM}{_origin(record)}{_ANSI_RESET}"
    else:
        badge_fmt = f"[{badge}]"
        title_fmt = record.title
        meta_fmt = _origin(record)

    border_width = width if width > 1 else _DEFAULT_TUI_CARD_WIDTH
    rule = "-" * border_width
    lines: list[str] = [
        f"+{rule}+",
        f"| {title_fmt}  {badge_fmt}",
        f"| {meta_fmt}",
    ]
    if record.stale:
        reason = record.invalidated_reason or "bound target changed"
        stale_line = f"Out of date · {said_words(reason)}"
        if ansi:
            stale_line = f"{_ANSI_RED}{stale_line}{_ANSI_RESET}"
        lines.append(f"| {stale_line}")
    for line in record.summary.splitlines():
        lines.extend(f"| {part}" for part in wrap(line, border_width - 1, replace_whitespace=False) or [""])
    if is_core_panel(record):
        lines.extend(f"| {line}" for line in card_lines(record))
    if record.local_url:
        lines.append(f"| URL: {record.local_url}")
    if record.evidence is not None:
        ev = record.evidence
        cursor_part = f" cursor={ev.cursor}" if ev.cursor else ""
        label_part = f" source={ev.source_label}" if ev.source_label else ""
        lines.append(f"| Evidence: run={ev.run_id}{cursor_part}{label_part}")
        for target in ev.targets:
            lines.append(f"|   target {target.path} sha256={target.short_sha256}")
    for diag in record.diagnostics:
        lines.append(f"| diag: {diag}")
    lines.append("| Controls: [Hide: Esc] [Dock] [Retire: x]")
    lines.append(f"+{rule}+")
    return "\n".join(lines)


def _apply_action_to_store(
    store: SurfaceGraphStore,
    action: SurfaceUserAction,
    *,
    default_host_id: str | None = None,
) -> HostActionResult:
    host_id = action.adapter_id or default_host_id
    kind = action.action
    sid = action.surface_id
    if kind in {UserActionKind.SHOW, UserActionKind.SELECT_CHIP, UserActionKind.FOCUS}:
        focus_policy = FocusPolicy.REQUEST if kind is UserActionKind.FOCUS else None
        rec = store.show_surface(
            sid,
            anchor=action.anchor,
            bounds=action.bounds,
            focus_policy=focus_policy,
            user_typing=action.user_typing,
            host_id=host_id,
        )
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail="badged_while_typing" if rec.badged else "shown",
        )
    if kind is UserActionKind.HIDE:
        rec = store.hide_surface(sid)
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail="hidden_warm",
        )
    if kind is UserActionKind.TOGGLE:
        current = store.get_surface(sid)
        if current.intent.visibility is SurfaceVisibility.VISIBLE and (
            host_id is None or current.active_host in (None, host_id)
        ):
            rec = store.hide_surface(sid)
            detail = "hidden_warm"
        else:
            rec = store.show_surface(
                sid,
                anchor=action.anchor,
                bounds=action.bounds,
                user_typing=action.user_typing,
                host_id=host_id,
            )
            detail = "badged_while_typing" if rec.badged else "shown"
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail=detail,
        )
    if kind is UserActionKind.RETIRE:
        rec = store.retire_surface(sid, reason=f"user_retired_from_{host_id or 'host'}")
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail="retired",
        )
    if kind is UserActionKind.DOCK:
        rec = store.update_surface(
            sid,
            role=SurfaceRole.WORKSPACE_PANE,
            anchor=action.anchor or "split_right",
            actor_kind=action.actor_kind,
        )
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail="docked_to_workspace_pane",
        )
    if kind is UserActionKind.FLOAT:
        rec = store.update_surface(
            sid,
            role=SurfaceRole.POPUP,
            anchor=action.anchor or "floating",
            bounds=action.bounds,
            actor_kind=action.actor_kind,
        )
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail="floated",
        )
    if kind in {UserActionKind.PIN, UserActionKind.UNPIN}:
        rec = store.update_surface(
            sid,
            pinned=(kind is UserActionKind.PIN),
            actor_kind=action.actor_kind,
        )
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail="pinned" if kind is UserActionKind.PIN else "unpinned",
        )
    if kind is UserActionKind.APPROVE:
        rec = store.update_surface(
            sid,
            trust_state=TrustState.HUMAN_APPROVED,
            actor_kind=action.actor_kind,
            target_digests=action.target_digests,
        )
        return HostActionResult(
            adapter_id=host_id or "store",
            action=kind,
            surface_id=sid,
            accepted=True,
            record=rec,
            detail="human_approved",
        )
    raise SurfaceValidationError("unsupported_action", "adapter", f"Unsupported action: {kind!r}.")


def _redact_panel_value(value: Any) -> Any:
    """Recursively redact secrets from strings inside VisualPanel payloads before IPC/write."""
    if isinstance(value, str):
        return _redact_secrets(value)[0]
    if isinstance(value, list):
        return [_redact_panel_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_panel_value(item) for item in value]
    if isinstance(value, Mapping):
        return {k: _redact_panel_value(v) for k, v in value.items()}
    return value


class MacPillHostAdapter:
    """Projects ``SurfaceGraph`` into the Mac Pill chip-strip and ``VisualPanelWindow`` JSON contract.

    Produces ``schema = "synth.mac-pill-surfaces.v1"`` with:
    - unspoofable host-rendered trust and stale badges,
    - pill chip-strip entries (``●`` visible, ``◉`` badged, ``○`` hidden warm),
    - ``beside_pill`` / ``floating`` non-activating ``VisualPanelWindow`` payloads, and
    - ``companion/panels.py``-compatible ``discover`` projection.
    """

    def __init__(
        self,
        *,
        adapter_id: str = "mac_pill",
        store: SurfaceGraphStore | None = None,
    ) -> None:
        self._adapter_id = adapter_id
        self._store = store
        self._last_projection: dict[str, Any] = {
            "schema": MAC_PILL_SURFACES_SCHEMA,
            "revision": 0,
            "chips": [],
            "windows": [],
            "companion_panels": {"blocks": [], "targets": list(_COMPANION_TARGETS)},
        }

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    @property
    def last_projection(self) -> dict[str, Any]:
        return dict(self._last_projection)

    @property
    def capabilities(self) -> HostCapabilities:
        return HostCapabilities(
            host_kind="mac_pill",
            supported_kinds=(
                SurfaceKind.GLYPH,
                SurfaceKind.LOCAL_APP,
                SurfaceKind.RUNE_APP,
                SurfaceKind.TERMINAL,
            ),
            supported_roles=(
                SurfaceRole.POPUP,
                SurfaceRole.INSPECTOR,
                SurfaceRole.COMPANION,
                SurfaceRole.WORKSPACE_PANE,
                SurfaceRole.BACKGROUND_JOB,
            ),
            supports_floating_layers=True,
            supports_splits=False,
            supports_detach=True,
            supports_focus_free_popup=True,
            supports_badges=True,
        )

    @staticmethod
    def _layout_for_surface(record: SurfaceRecord) -> str:
        if record.intent.anchor == "floating":
            return "floating"
        return "beside_pill"

    @staticmethod
    def _companion_panel_entry(
        record: SurfaceRecord,
        *,
        visible_here: bool,
    ) -> dict[str, Any]:
        panel_type = (
            "question"
            if record.payload.get("panel_kind") == "question"
            else "comparison"
        )
        status = "stale" if record.stale else ("visible" if visible_here else "warm")
        actions = ["inspect", "dismiss"]
        if record.intent.pinned:
            actions.append("follow")
        else:
            actions.append("pin")
        if visible_here:
            actions.append("position")
        bounds = record.intent.bounds
        position = (
            {"display": "main", "x": bounds.x, "y": bounds.y}
            if bounds is not None
            else {"display": "main", "x": 0.5, "y": 0.1}
        )
        return {
            "block": record.surface_id,
            "target": "floating",
            "logical": f"{record.kind.value}:{record.surface_id}",
            "panel": panel_type,
            "pinned": record.intent.pinned,
            "status": status,
            "visible": visible_here,
            "focus": record.intent.focus_policy is FocusPolicy.REQUEST and visible_here,
            "actions": actions,
            "by": record.owner_role,
            "position": position,
            "trust_state": record.trust_state.value,
            "trust_badge": format_trust_badge(record.trust_state, stale=record.stale),
            "stale": record.stale,
        }

    def sync(self, graph_snapshot: Mapping[str, Any]) -> HostSyncResult:
        """Project ``graph_snapshot`` into the Mac Pill JSON contract."""
        revision, records = _parse_snapshot(graph_snapshot)
        chips: list[dict[str, Any]] = []
        windows: list[dict[str, Any]] = []
        companion_blocks: list[dict[str, Any]] = []
        visible_ids: list[str] = []
        hidden_ids: list[str] = []
        badged_ids: list[str] = []
        retired_ids: list[str] = []
        actions: list[str] = []

        live_records = [rec for rec in records if rec.is_live]
        retired_ids.extend(rec.surface_id for rec in records if not rec.is_live)

        for idx, rec in enumerate(live_records, start=1):
            visible_here = (
                rec.intent.visibility is SurfaceVisibility.VISIBLE
                and _surface_targets_adapter(rec, self._adapter_id)
            )
            trust_badge = format_trust_badge(rec.trust_state, stale=rec.stale)
            if visible_here:
                dot = "●"
                visible_ids.append(rec.surface_id)
            elif rec.badged:
                dot = "◉"
                hidden_ids.append(rec.surface_id)
            else:
                dot = "○"
                hidden_ids.append(rec.surface_id)
            if rec.badged:
                badged_ids.append(rec.surface_id)

            shortcut = idx if idx <= _MAX_PILL_SHORTCUTS else None
            safe_title = _redact_secrets(rec.title)[0]
            safe_badge_reason = _redact_secrets(rec.badge_reason)[0] if isinstance(rec.badge_reason, str) else rec.badge_reason
            safe_invalidated_reason = (
                _redact_secrets(rec.invalidated_reason)[0]
                if isinstance(rec.invalidated_reason, str)
                else rec.invalidated_reason
            )
            chips.append(
                {
                    "surface_id": rec.surface_id,
                    "title": safe_title,
                    "kind": rec.kind.value,
                    "role": rec.intent.role.value,
                    "visibility": rec.intent.visibility.value,
                    "visible_on_pill": visible_here,
                    "dot": dot,
                    "badged": rec.badged,
                    "badge_reason": safe_badge_reason,
                    "trust_state": rec.trust_state.value,
                    "trust_badge": trust_badge,
                    "stale": rec.stale,
                    "invalidated_reason": safe_invalidated_reason,
                    "shortcut_index": shortcut,
                    "active_host": rec.active_host,
                }
            )
            companion_blocks.append(
                self._companion_panel_entry(rec, visible_here=visible_here)
            )

            if visible_here:
                layout = self._layout_for_surface(rec)
                bounds = (rec.intent.bounds or DEFAULT_GLYPH_PANEL_BOUNDS).to_dict()
                payload_dict = _redact_panel_value(rec.to_dict()["payload"])
                raw_shm_path = (
                    payload_dict.get("shm_path")
                    if isinstance(payload_dict, Mapping)
                    else None
                )
                shm_path = (
                    raw_shm_path.strip()
                    if isinstance(raw_shm_path, str) and raw_shm_path.strip()
                    else None
                )
                windows.append(
                    {
                        "surface_id": rec.surface_id,
                        "layout": layout,
                        "bounds": bounds,
                        "z_order": rec.intent.z_order,
                        "pinned": rec.intent.pinned,
                        "nonactivating": rec.intent.focus_policy is not FocusPolicy.REQUEST,
                        "can_join_all_spaces": True,
                        # Host-rendered provenance header: never delegated to guest content.
                        "header": {
                            "host_rendered": True,
                            "title": safe_title,
                            "owner_role": rec.owner_role,
                            "kind": rec.kind.value,
                            "trust_state": rec.trust_state.value,
                            "trust_badge": trust_badge,
                            "stale": rec.stale,
                            "invalidated_reason": safe_invalidated_reason,
                            "freshness": "stale" if rec.stale else "fresh",
                            "controls": ["dock", "hide", "retire"],
                        },
                        "content": {
                            "kind": rec.kind.value,
                            "summary": _redact_secrets(rec.summary)[0] if isinstance(rec.summary, str) else rec.summary,
                            "diagnostics": [_redact_secrets(d)[0] if isinstance(d, str) else d for d in rec.diagnostics],
                            "payload": payload_dict,
                            "local_url": rec.local_url,
                            "shm_path": shm_path,
                            "command": [_redact_secrets(c)[0] if isinstance(c, str) else c for c in rec.command],
                        },
                        "evidence": _redact_panel_value(rec.evidence.to_dict()) if rec.evidence is not None else None,
                        "version": rec.version,
                    }
                )
                actions.append(f"project_window:{rec.surface_id}:{layout}")

        projection: dict[str, Any] = {
            "schema": MAC_PILL_SURFACES_SCHEMA,
            "revision": revision,
            "adapter_id": self._adapter_id,
            "chips": chips,
            "windows": windows,
            "companion_panels": {
                "blocks": companion_blocks,
                "targets": list(_COMPANION_TARGETS),
            },
        }
        self._last_projection = projection
        return HostSyncResult(
            adapter_id=self._adapter_id,
            revision=revision,
            fallback_mode=FallbackMode.NATIVE,
            visible_surface_ids=tuple(visible_ids),
            hidden_surface_ids=tuple(hidden_ids),
            badged_surface_ids=tuple(badged_ids),
            retired_surface_ids=tuple(retired_ids),
            actions_taken=tuple(actions),
            projection=projection,
        )

    def handle_user_action(
        self, action: SurfaceUserAction | Mapping[str, Any]
    ) -> HostActionResult:
        parsed = SurfaceUserAction.from_any(action)
        if self._store is not None:
            result = _apply_action_to_store(self._store, parsed, default_host_id=self._adapter_id)
            self.sync(self._store.redacted_snapshot())
            return result
        return HostActionResult(
            adapter_id=self._adapter_id,
            action=parsed.action,
            surface_id=parsed.surface_id,
            accepted=True,
            detail="action_queued_for_multiplexer",
            requested_mutation={"action": parsed.action.value, "surface_id": parsed.surface_id},
        )


# ---------------------------------------------------------------------------
# TuiHostAdapter (Modal ANSI / Plain-Text Cards + Footer Tray)
# ---------------------------------------------------------------------------


class TuiHostAdapter:
    """Zero-dependency TUI projection: modal overlay cards and footer tray."""

    def __init__(
        self,
        *,
        adapter_id: str = "tui",
        ansi: bool = False,
        card_width: int = _DEFAULT_TUI_CARD_WIDTH,
        store: SurfaceGraphStore | None = None,
    ) -> None:
        self._adapter_id = adapter_id
        self.ansi = bool(ansi)
        self.card_width = card_width
        self._store = store
        self._footer_tray: str = ""
        self._overlay_cards: dict[str, str] = {}

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    @property
    def footer_tray(self) -> str:
        return self._footer_tray

    @property
    def overlay_cards(self) -> Mapping[str, str]:
        return dict(self._overlay_cards)

    @property
    def capabilities(self) -> HostCapabilities:
        return HostCapabilities(
            host_kind="tui",
            supported_kinds=(
                SurfaceKind.GLYPH,
                SurfaceKind.LOCAL_APP,
                SurfaceKind.RUNE_APP,
                SurfaceKind.TERMINAL,
            ),
            supported_roles=(
                SurfaceRole.POPUP,
                SurfaceRole.INSPECTOR,
                SurfaceRole.COMPANION,
                SurfaceRole.WORKSPACE_PANE,
                SurfaceRole.BACKGROUND_JOB,
            ),
            supports_floating_layers=False,
            supports_splits=False,
            supports_detach=True,
            supports_focus_free_popup=True,
            supports_badges=True,
        )

    def sync(self, graph_snapshot: Mapping[str, Any]) -> HostSyncResult:
        """Render modal overlay cards and footer tray ``[1: Panel ●] [2: Panel ○]``."""
        revision, records = _parse_snapshot(graph_snapshot)
        visible_ids: list[str] = []
        hidden_ids: list[str] = []
        badged_ids: list[str] = []
        retired_ids: list[str] = []
        tray_items: list[str] = []
        cards: dict[str, str] = {}
        actions: list[str] = []

        live_records = [rec for rec in records if rec.is_live]
        retired_ids.extend(rec.surface_id for rec in records if not rec.is_live)

        for idx, rec in enumerate(live_records, start=1):
            visible_here = (
                rec.intent.visibility is SurfaceVisibility.VISIBLE
                and _surface_targets_adapter(rec, self._adapter_id)
            )
            if visible_here:
                dot = "●"
                visible_ids.append(rec.surface_id)
                cards[rec.surface_id] = _render_plain_surface_card(
                    rec, ansi=self.ansi, width=self.card_width
                )
                actions.append(f"render_card:{rec.surface_id}")
            elif rec.badged:
                dot = "◉"
                hidden_ids.append(rec.surface_id)
            else:
                dot = "○"
                hidden_ids.append(rec.surface_id)
            if rec.badged:
                badged_ids.append(rec.surface_id)

            stale_mark = "!" if rec.stale else ""
            chip_text = f"[{idx}: {rec.title} {dot}{stale_mark}]"
            if self.ansi:
                color = _ANSI_RED if rec.stale else (_ANSI_CYAN if visible_here else _ANSI_DIM)
                chip_text = f"{color}{chip_text}{_ANSI_RESET}"
            tray_items.append(chip_text)

        self._footer_tray = " ".join(tray_items)
        self._overlay_cards = cards
        frame_parts = [*cards.values()]
        if self._footer_tray:
            frame_parts.append(self._footer_tray)
        rendered_frame = "\n\n".join(frame_parts)

        return HostSyncResult(
            adapter_id=self._adapter_id,
            revision=revision,
            fallback_mode=FallbackMode.TEXT,
            visible_surface_ids=tuple(visible_ids),
            hidden_surface_ids=tuple(hidden_ids),
            badged_surface_ids=tuple(badged_ids),
            retired_surface_ids=tuple(retired_ids),
            actions_taken=tuple(actions),
            projection={
                "footer_tray": self._footer_tray,
                "overlay_cards": dict(cards),
                "rendered_frame": rendered_frame,
                "ansi": self.ansi,
            },
        )

    def handle_user_action(
        self, action: SurfaceUserAction | Mapping[str, Any]
    ) -> HostActionResult:
        parsed = SurfaceUserAction.from_any(action)
        if self._store is not None:
            result = _apply_action_to_store(self._store, parsed, default_host_id=self._adapter_id)
            self.sync(self._store.redacted_snapshot())
            return result
        return HostActionResult(
            adapter_id=self._adapter_id,
            action=parsed.action,
            surface_id=parsed.surface_id,
            accepted=True,
            detail="action_queued_for_multiplexer",
            requested_mutation={"action": parsed.action.value, "surface_id": parsed.surface_id},
        )


# ---------------------------------------------------------------------------
# SurfaceMultiplexer (Single Store <-> 1..N Attached HostAdapters)
# ---------------------------------------------------------------------------


class SurfaceMultiplexer:
    """Coordinates 1..N attached ``HostAdapter``s over one canonical ``SurfaceGraphStore``.

    Enables zero-duplication cross-host handoff: hiding a surface in one adapter
    and showing it in another projects the exact
    same warm ``SurfaceRecord`` with preserved payload, evidence, trust state, and version.
    """

    def __init__(
        self,
        store: SurfaceGraphStore,
        adapters: Sequence[HostAdapter] = (),
        *,
        auto_sync: bool = True,
    ) -> None:
        self.store = store
        self.auto_sync = bool(auto_sync)
        self._adapters: dict[str, HostAdapter] = {}
        self._last_sync: dict[str, HostSyncResult] = {}
        for adapter in adapters:
            self.attach_adapter(adapter)

    @property
    def adapters(self) -> Mapping[str, HostAdapter]:
        return dict(self._adapters)

    @property
    def last_sync(self) -> Mapping[str, HostSyncResult]:
        return dict(self._last_sync)

    def attach_adapter(self, adapter: HostAdapter) -> None:
        if not isinstance(adapter, HostAdapter):
            raise SurfaceValidationError(
                "invalid_adapter", "multiplexer", "Adapter must implement the HostAdapter protocol."
            )
        aid = adapter.adapter_id
        if aid in self._adapters:
            raise SurfaceValidationError(
                "duplicate_adapter", "multiplexer", f"HostAdapter {aid!r} is already attached."
            )
        self._adapters[aid] = adapter
        if self.auto_sync:
            self._last_sync[aid] = adapter.sync(self.store.redacted_snapshot())

    def detach_adapter(self, adapter_id: str) -> None:
        self._adapters.pop(adapter_id, None)
        self._last_sync.pop(adapter_id, None)

    def sync_all(self) -> dict[str, HostSyncResult]:
        snapshot = self.store.redacted_snapshot()
        results: dict[str, HostSyncResult] = {}
        for aid, adapter in self._adapters.items():
            results[aid] = adapter.sync(snapshot)
        self._last_sync = dict(results)
        return results

    def _maybe_sync(self) -> None:
        if self.auto_sync and self._adapters:
            self.sync_all()

    def register_surface(self, **kwargs: Any) -> SurfaceRecord:
        record = self.store.register_surface(**kwargs)
        self._maybe_sync()
        return record

    def show_surface(
        self,
        surface_id: str,
        *,
        host_id: str | None = None,
        anchor: str | None = None,
        role: SurfaceRole | str | None = None,
        bounds: Bounds | Sequence[float] | Mapping[str, float] | None = None,
        focus_policy: FocusPolicy | str | None = None,
        pinned: bool | None = None,
        z_order: int | None = None,
        user_typing: bool = False,
    ) -> SurfaceRecord:
        if host_id is not None and host_id not in self._adapters:
            raise SurfaceGraphError(
                "unknown_host_adapter",
                "multiplexer",
                f"HostAdapter {host_id!r} is not attached to SurfaceMultiplexer.",
            )
        record = self.store.show_surface(
            surface_id,
            anchor=anchor,
            role=role,
            bounds=bounds,
            focus_policy=focus_policy,
            pinned=pinned,
            z_order=z_order,
            user_typing=user_typing,
            host_id=host_id,
        )
        self._maybe_sync()
        return record

    def hide_surface(
        self,
        surface_id: str,
        *,
        minimized: bool = False,
        clear_badge: bool = True,
    ) -> SurfaceRecord:
        record = self.store.hide_surface(
            surface_id,
            minimized=minimized,
            clear_badge=clear_badge,
        )
        self._maybe_sync()
        return record

    def handoff_surface(
        self,
        surface_id: str,
        *,
        to_host: str,
        from_host: str | None = None,
        anchor: str | None = None,
        bounds: Bounds | Sequence[float] | Mapping[str, float] | None = None,
        user_typing: bool = False,
    ) -> SurfaceRecord:
        """Hand off an existing warm surface from one host adapter to another without duplication."""
        if to_host not in self._adapters:
            raise SurfaceGraphError(
                "unknown_host_adapter",
                "multiplexer",
                f"Target HostAdapter {to_host!r} is not attached to SurfaceMultiplexer.",
            )
        if from_host is not None and from_host not in self._adapters:
            raise SurfaceGraphError(
                "unknown_host_adapter",
                "multiplexer",
                f"Source HostAdapter {from_host!r} is not attached to SurfaceMultiplexer.",
            )
        # Transition smoothly through HIDDEN_WARM if currently visible on another host, then show on to_host.
        current = self.store.get_surface(surface_id)
        if current.intent.visibility is SurfaceVisibility.VISIBLE and current.active_host != to_host:
            self.store.hide_surface(surface_id)
            self._maybe_sync()
        record = self.store.show_surface(
            surface_id,
            anchor=anchor,
            bounds=bounds,
            user_typing=user_typing,
            host_id=to_host,
        )
        self._maybe_sync()
        return record

    def update_surface(self, surface_id: str, **kwargs: Any) -> SurfaceRecord:
        record = self.store.update_surface(surface_id, **kwargs)
        self._maybe_sync()
        return record

    def retire_surface(self, surface_id: str, *, reason: str | None = None) -> SurfaceRecord:
        record = self.store.retire_surface(surface_id, reason=reason)
        self._maybe_sync()
        return record

    def invalidate_target(
        self,
        path: str,
        new_sha256: str,
        *,
        reason: str | None = None,
    ) -> tuple[SurfaceRecord, ...]:
        invalidated = self.store.invalidate_target(path, new_sha256, reason=reason)
        if invalidated:
            self._maybe_sync()
        return invalidated

    def apply_scene(
        self,
        scene: SceneSpec,
        *,
        user_typing: bool = False,
        host_id: str | None = None,
    ) -> SceneApplyResult:
        result = self.store.apply_scene(scene, user_typing=user_typing, host_id=host_id)
        self._maybe_sync()
        return result

    def restore_scene(
        self,
        scene_name: str,
        *,
        owned_only: bool = True,
    ) -> SceneRollbackResult:
        result = self.store.restore_scene(scene_name, owned_only=owned_only)
        self._maybe_sync()
        return result

    def dispatch_user_action(
        self, action: SurfaceUserAction | Mapping[str, Any]
    ) -> HostActionResult:
        parsed = SurfaceUserAction.from_any(action)
        result = _apply_action_to_store(self.store, parsed, default_host_id=parsed.adapter_id)
        self._maybe_sync()
        return result
