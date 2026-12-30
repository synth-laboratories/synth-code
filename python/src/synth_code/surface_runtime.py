"""Unified SurfaceRuntime bridging SurfaceGraph, HostAdapters, Lua orchestration, and SupervisedPanelManager.

Wires together the four foundation layers under one cohesive runtime (`SUB-494`, `SUB-489`):
- ``SurfaceGraphStore`` (`surface_graph.py`): canonical `0o600` durable state, trust guardrails,
  `user_typing` chip-badging, exact target SHA-256 invalidation, and owned-only scenes.
- ``SurfaceMultiplexer`` (`surface_adapters.py`): coordinates attached ``MacPillHostAdapter``
  and ``TuiHostAdapter`` projections without duplication.
- ``LuaSurfaceOrchestrator`` (`surface_lua.py`): sandboxed Lua 5.x orchestration hooks,
  scenes, keybinds, cooldowns/coalescing, and SEP-3415 `mcp:<server>/<event>` routing.
- ``SupervisedPanelManager`` (`panel_mux_runner.py`): out-of-process supervised panel
  processes (`panel-surface.v1`), snapshots, and target invalidation.

Also provides the standalone zero-daemon ``synth-code surfaces`` CLI helpers.
"""

from __future__ import annotations

import argparse
import base64
import copy
import errno
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Final, Self
from urllib.parse import quote

from . import kept_pills, outside_panels, pill_projection, plugin_panels, research_panels, swift_panels
from .block_lua import PanelScripts, panel_scripts
from .block_store import BlockStore, SurfaceId
from .blocks import BlockRefused
from .client import bound_workspace
from .labels import code_label
from .limits import LIMITS
from .panel_mux_runner import (
    PANEL_PLACEMENTS,
    PanelNotFoundError,
    PanelPlacement,
    SupervisedPanelManager,
)
from .panel_pill import PillItem, PillOf, place_text
from .panel_screenshot import (
    DEFAULT_CARD_HEIGHT,
    DEFAULT_CARD_WIDTH,
    DEFAULT_MAX_SCREENSHOT_BYTES,
    DEFAULT_OVERVIEW_HEIGHT,
    DEFAULT_OVERVIEW_WIDTH,
    _describe_screenshot_png,
    capture_multiplexer_overview_screenshot,
    capture_panel_screenshot,
)
from .panel_script_sources import gather
from .rex_layers import Bounds, RexLayerError
from .runtime_refusal import RuntimeUnreachable
from .surface_adapters import (
    MAC_PILL_SURFACES_SCHEMA,
    HostAdapter,
    HostSyncResult,
    MacPillHostAdapter,
    SurfaceMultiplexer,
    TuiHostAdapter,
    format_trust_badge,
)
from .surface_graph import (
    SURFACE_GRAPH_SCHEMA,
    ActorKind,
    FocusPolicy,
    SceneApplyResult,
    SceneNotFoundError,
    SceneRollbackResult,
    SceneSpec,
    SceneSurfacePlacement,
    SurfaceEvidence,
    SurfaceGraphError,
    SurfaceGraphStore,
    SurfaceIntent,
    SurfaceKind,
    SurfaceNotFoundError,
    SurfaceRecord,
    SurfaceRole,
    SurfaceStorageError,
    SurfaceValidationError,
    SurfaceVisibility,
    TargetDigest,
    TrustState,
    _atomic_write_json_0600,
    _enforce_trust_policy,
    _normalize_enum,
    _normalize_target_digests,
    _read_regular_json,
    _validate_parent_dir,
    compute_file_sha256,
)
from .surface_lua import (
    LoadedOrchestrationSources,
    LuaOrchestrationPlan,
    LuaScriptSource,
    LuaSurfaceOrchestrator,
    SceneDeclaration,
    SurfaceLuaError,
    SurfaceOpKind,
    redact_surface_mapping,
    redact_surface_text,
    verify_lua_syntax,
)

__all__ = [
    "SURFACE_LUA_CHECK_SCHEMA",
    "SURFACE_RUNTIME_SCHEMA",
    "AppliedSurfaceOp",
    "DaemonPanelSyncResult",
    "MacPillActionConsumeResult",
    "RuntimeDispatchResult",
    "SurfaceRuntime",
    "TargetInvalidationResult",
    "add_surfaces_cli_parser",
    "journal_reader",
    "run_surfaces_cli",
]

SURFACE_RUNTIME_SCHEMA: Final[str] = "synth.surface-runtime.v1"
SURFACE_LUA_CHECK_SCHEMA: Final[str] = "synth.surface-lua-check.v1"
_LOG = logging.getLogger(__name__)
_SCENES_STORE_SCHEMA: Final[str] = "synth.surface-scenes.v1"
_ACTIONS_CURSOR_SCHEMA: Final[str] = "synth.mac-pill-actions-cursor.v1"
_MAX_ACTIONS_BATCH_BYTES: Final[int] = LIMITS.surface_actions_bytes
_SUPPORTED_MAC_PILL_ACTIONS: Final[frozenset[str]] = frozenset(
    {"hide", "show", "retire", "restart", "focus", "view_intent", "block_call", "pill"}
)
_DAEMON_PRIVILEGED_TRUST_STATES: Final[frozenset[TrustState]] = frozenset(
    {TrustState.SEMANTICALLY_VERIFIED, TrustState.HUMAN_APPROVED}
)

_RESERVED_REGISTER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "surface_id",
        "panel_id",
        "title",
        "kind",
        "owner_role",
        "intent",
        "visibility",
        "role",
        "anchor",
        "placement",
        "focus_policy",
        "focus",
        "bounds",
        "pinned",
        "z_order",
        "trust_state",
        "evidence",
        "summary",
        "diagnostics",
        "payload",
        "spec",
        "command",
        "launch_command",
        "snap_command",
        "cwd",
        "read_only_roots",
        "width",
        "height",
        "local_url",
        "active_host",
        "host_id",
        "target_digests",
        "replace_retired",
        "user_typing",
    }
)

_RESERVED_UPDATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "title",
        "summary",
        "diagnostics",
        "payload",
        "spec",
        "cursor",
        "evidence",
        "trust_state",
        "intent",
        "bounds",
        "anchor",
        "placement",
        "role",
        "focus_policy",
        "focus",
        "pinned",
        "z_order",
        "command",
        "local_url",
        "active_host",
        "host_id",
        "target_digests",
    }
)


# ---------------------------------------------------------------------------
# Structured Frozen Result Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AppliedSurfaceOp:
    """Redacted execution record for a single translated ``SurfaceOp``."""

    op: SurfaceOpKind
    surface_id: str | None = None
    scene_name: str | None = None
    status: str = "applied"
    dry_run: bool = False
    badged: bool = False
    visibility: str | None = None
    trust_state: str | None = None
    stale: bool | None = None
    detail: str = ""
    affected_surface_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        safe_detail, _ = redact_surface_text(self.detail) if self.detail else ("", ())
        return {
            "op": self.op.value,
            "surface_id": self.surface_id,
            "scene_name": self.scene_name,
            "status": self.status,
            "dry_run": self.dry_run,
            "badged": self.badged,
            "visibility": self.visibility,
            "trust_state": self.trust_state,
            "stale": self.stale,
            "detail": safe_detail,
            "affected_surface_ids": list(self.affected_surface_ids),
        }


@dataclass(frozen=True, slots=True)
class RuntimeDispatchResult:
    """Strictly secret-redacted result of applying a Lua plan or dispatching an event."""

    schema: str = SURFACE_RUNTIME_SCHEMA
    event_name: str = ""
    dry_run: bool = False
    user_typing: bool = False
    actor_kind: str = ActorKind.LUA_HOOK.value
    plan: LuaOrchestrationPlan | None = None
    applied_ops: tuple[AppliedSurfaceOp, ...] = ()
    snapshots: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    host_sync: Mapping[str, HostSyncResult] = field(default_factory=dict)
    refusals: tuple[dict[str, Any], ...] = ()
    graph_revision: int = 0

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_snaps, _, _ = redact_surface_mapping(dict(self.snapshots))
        safe_event, _ = redact_surface_text(self.event_name)
        return {
            "schema": self.schema,
            "event_name": safe_event,
            "dry_run": self.dry_run,
            "user_typing": self.user_typing,
            "actor_kind": self.actor_kind,
            "plan": self.plan.to_redacted_dict() if self.plan is not None else None,
            "applied_ops": [item.to_dict() for item in self.applied_ops],
            "snapshots": safe_snaps,
            "host_sync": {aid: res.to_dict() for aid, res in sorted(self.host_sync.items())},
            "refusals": [redact_surface_mapping(r)[0] for r in self.refusals],
            "graph_revision": self.graph_revision,
        }

    def to_dict(self) -> dict[str, Any]:
        return self.to_redacted_dict()


@dataclass(frozen=True, slots=True)
class TargetInvalidationResult:
    """Structured result of cascading target SHA-256 invalidation across graph, panels, Lua, and hosts."""

    path: str
    new_sha256: str
    invalidated_surfaces: tuple[SurfaceRecord, ...] = ()
    invalidated_panel_ids: tuple[str, ...] = ()
    lua_result: RuntimeDispatchResult | None = None
    host_sync: Mapping[str, HostSyncResult] = field(default_factory=dict)

    @property
    def invalidated_surface_ids(self) -> tuple[str, ...]:
        return tuple(rec.surface_id for rec in self.invalidated_surfaces)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SURFACE_RUNTIME_SCHEMA,
            "path": self.path,
            "new_sha256": self.new_sha256,
            "invalidated_surface_ids": list(self.invalidated_surface_ids),
            "invalidated_surfaces": [rec.to_dict() for rec in self.invalidated_surfaces],
            "invalidated_panel_ids": list(self.invalidated_panel_ids),
            "lua_result": self.lua_result.to_redacted_dict() if self.lua_result is not None else None,
            "host_sync": {aid: res.to_dict() for aid, res in sorted(self.host_sync.items())},
        }


@dataclass(frozen=True, slots=True)
class DaemonPanelSyncResult:
    """Structured result of projecting daemon ``side_panels_v1`` SQLite rows into ``SurfaceRuntime``."""

    run_id: str
    db_path: str
    panel_ids: tuple[str, ...] = ()
    registered_ids: tuple[str, ...] = ()
    updated_ids: tuple[str, ...] = ()
    unchanged_ids: tuple[str, ...] = ()
    retired_ids: tuple[str, ...] = ()
    stalled_ids: tuple[str, ...] = ()
    lua_results: tuple[RuntimeDispatchResult, ...] = ()
    host_sync: Mapping[str, HostSyncResult] = field(default_factory=dict)
    mac_pill_projection: Mapping[str, Any] | None = None
    export_mac_pill_path: str | None = None
    graph_revision: int = 0
    schema: str = SURFACE_RUNTIME_SCHEMA

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_projection: dict[str, Any] | None = None
        if self.mac_pill_projection is not None:
            safe_projection, _, _ = redact_surface_mapping(dict(self.mac_pill_projection))
        return {
            "schema": self.schema,
            "run_id": self.run_id,
            "db_path": self.db_path,
            "panel_ids": list(self.panel_ids),
            "registered_ids": list(self.registered_ids),
            "updated_ids": list(self.updated_ids),
            "unchanged_ids": list(self.unchanged_ids),
            "retired_ids": list(self.retired_ids),
            "stalled_ids": list(self.stalled_ids),
            "lua_results": [res.to_redacted_dict() for res in self.lua_results],
            "host_sync": {aid: res.to_dict() for aid, res in sorted(self.host_sync.items())},
            "mac_pill_projection": safe_projection,
            "export_mac_pill_path": self.export_mac_pill_path,
            "graph_revision": self.graph_revision,
        }

    def to_dict(self) -> dict[str, Any]:
        return self.to_redacted_dict()


@dataclass(frozen=True, slots=True)
class MacPillActionConsumeResult:
    """Strictly secret-redacted summary of exact-once consumption of ``mac_pill_panel_actions.jsonl``."""

    actions_path: str
    previous_offset: int
    new_offset: int
    consumed_count: int = 0
    applied_count: int = 0
    skipped_count: int = 0
    error_count: int = 0
    actions: tuple[Mapping[str, Any], ...] = ()
    host_sync: Mapping[str, HostSyncResult] = field(default_factory=dict)
    graph_revision: int = 0
    schema: str = SURFACE_RUNTIME_SCHEMA

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_actions = [redact_surface_mapping(dict(item))[0] for item in self.actions]
        return {
            "schema": self.schema,
            "actions_path": self.actions_path,
            "previous_offset": self.previous_offset,
            "new_offset": self.new_offset,
            "consumed_count": self.consumed_count,
            "applied_count": self.applied_count,
            "skipped_count": self.skipped_count,
            "error_count": self.error_count,
            "actions": safe_actions,
            "host_sync": {aid: res.to_dict() for aid, res in sorted(self.host_sync.items())},
            "graph_revision": self.graph_revision,
        }

    def to_dict(self) -> dict[str, Any]:
        return self.to_redacted_dict()


# ---------------------------------------------------------------------------
# Normalization Helpers (Lua Payload <-> SurfaceGraph / SupervisedPanelManager)
# ---------------------------------------------------------------------------


def _normalize_bounds(raw: Any) -> Bounds | None:
    if raw is None:
        return None
    if isinstance(raw, Bounds):
        return raw
    if isinstance(raw, Mapping):
        if not raw:
            return None
        if {"x", "y", "width", "height"} <= set(raw.keys()):
            mapped = {
                "x": float(raw["x"]),
                "y": float(raw["y"]),
                "w": float(raw["width"]),
                "h": float(raw["height"]),
            }
            return Bounds.from_any(mapped)
        try:
            return Bounds.from_any(raw)
        except RexLayerError as exc:
            raise SurfaceValidationError(exc.code, "validation", exc.detail) from exc
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        if len(raw) == 0:
            return None
        try:
            return Bounds.from_any(raw)
        except RexLayerError as exc:
            raise SurfaceValidationError(exc.code, "validation", exc.detail) from exc
    raise SurfaceValidationError(
        "invalid_bounds", "validation", f"Unsupported bounds value type: {type(raw).__name__}."
    )


def _map_placement(
    placement: str | None,
    *,
    anchor: str | None = None,
    role: SurfaceRole | str | None = None,
) -> tuple[str | None, SurfaceRole | str | None]:
    """Translate panel placement hints (`popup`, `beside_pill`, `floating`, `split`, `rex_layer`) into graph fields."""
    eff_anchor = anchor
    eff_role = role
    if not placement:
        return eff_anchor, eff_role
    cleaned = str(placement).strip()
    if cleaned == "split":
        eff_role = eff_role or SurfaceRole.WORKSPACE_PANE
        eff_anchor = eff_anchor or "right"
    elif cleaned == "rex_layer":
        eff_role = eff_role or SurfaceRole.POPUP
        eff_anchor = eff_anchor or "floating"
    elif cleaned == "popup":
        eff_role = eff_role or SurfaceRole.POPUP
        eff_anchor = eff_anchor or "popup"
    elif cleaned in {"beside_pill", "floating", "left", "right", "up", "down"}:
        eff_anchor = eff_anchor or cleaned
    else:
        eff_anchor = eff_anchor or cleaned
    return eff_anchor, eff_role


def _panel_placement_for_record(
    record: SurfaceRecord,
    *,
    requested_placement: str | None = None,
) -> PanelPlacement:
    if requested_placement and requested_placement in PANEL_PLACEMENTS:
        return requested_placement  # type: ignore[return-value]
    if record.intent.role is SurfaceRole.WORKSPACE_PANE:
        return "split"
    if record.intent.anchor == "floating":
        return "floating"
    return "beside_pill"


def _normalize_evidence(raw: Any) -> SurfaceEvidence | None:
    if raw is None:
        return None
    if isinstance(raw, SurfaceEvidence):
        return raw
    if not isinstance(raw, Mapping):
        raise SurfaceValidationError(
            "invalid_evidence", "validation", "evidence must be a mapping or SurfaceEvidence."
        )
    if not raw:
        return None
    run_id = str(raw.get("run_id") or "runtime-run")
    cursor = str(raw["cursor"]) if raw.get("cursor") is not None else None
    source_label = str(raw.get("source_label") or "")

    targets_raw: list[TargetDigest] = []
    if "targets" in raw and raw["targets"] is not None:
        raw_t = raw["targets"]
        if isinstance(raw_t, Mapping):
            for tpath, tsha in sorted(raw_t.items()):
                targets_raw.append(TargetDigest(path=str(tpath), sha256=str(tsha)))
        elif isinstance(raw_t, Sequence) and not isinstance(raw_t, (str, bytes)):
            for entry in raw_t:
                if isinstance(entry, TargetDigest):
                    targets_raw.append(entry)
                elif isinstance(entry, Mapping):
                    targets_raw.append(TargetDigest.from_dict(entry))
    if "target_files" in raw and isinstance(raw["target_files"], Mapping):
        for tpath, tsha in sorted(raw["target_files"].items()):
            targets_raw.append(TargetDigest(path=str(tpath), sha256=str(tsha)))
    if "target_path" in raw and "target_sha256" in raw:
        targets_raw.append(
            TargetDigest(path=str(raw["target_path"]), sha256=str(raw["target_sha256"]))
        )
    elif "path" in raw and "sha256" in raw:
        targets_raw.append(TargetDigest(path=str(raw["path"]), sha256=str(raw["sha256"])))

    # Deduplicate while preserving order
    deduped: dict[str, TargetDigest] = {}
    for td in targets_raw:
        deduped[td.path] = td
    return SurfaceEvidence(
        run_id=run_id,
        cursor=cursor,
        targets=tuple(deduped.values()),
        source_label=source_label,
    )


def _evidence_to_panel_identity(evidence: SurfaceEvidence | None) -> dict[str, Any] | None:
    if evidence is None:
        return None
    result: dict[str, Any] = {
        "run_id": evidence.run_id,
        "target_files": {item.path: item.sha256 for item in evidence.targets},
    }
    if evidence.cursor is not None:
        result["cursor"] = evidence.cursor
    if evidence.source_label:
        result["source_label"] = evidence.source_label
    return result


def _surface_record_to_panel_dict(
    record: SurfaceRecord,
    *,
    panel_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project a canonical ``SurfaceRecord`` (+ optional live ``SupervisedPanelManager`` state) for PNG capture."""
    rec_dict = record.to_dict()
    live = dict(panel_state) if isinstance(panel_state, Mapping) else {}

    stale = bool(record.stale or live.get("stale", False))
    invalidation_reason = record.invalidated_reason or live.get("invalidation_reason")
    visibility = record.intent.visibility.value
    if live.get("status") == "crashed":
        status = "crashed"
    elif visibility == SurfaceVisibility.RETIRED.value:
        status = "retired"
    elif stale:
        status = "stale"
    else:
        status = "active"

    payload_map: dict[str, Any] = {}
    if isinstance(live.get("payload"), Mapping):
        payload_map.update(live["payload"])
    if isinstance(rec_dict.get("payload"), Mapping):
        payload_map.update(rec_dict["payload"])
    if record.summary and "summary" not in payload_map:
        payload_map["summary"] = record.summary
    if record.diagnostics and "diagnostics" not in payload_map:
        payload_map["diagnostics"] = list(record.diagnostics)
    if record.badged:
        payload_map.setdefault("badged", True)
        if record.badge_reason:
            payload_map.setdefault("badge_reason", record.badge_reason)

    invalidated_targets: list[str] = list(live.get("invalidated_targets") or [])
    if not invalidated_targets and stale and record.evidence is not None and record.evidence.targets:
        reason_text = str(invalidation_reason or "")
        matched = [t.path for t in record.evidence.targets if t.path in reason_text]
        invalidated_targets = matched if matched else [t.path for t in record.evidence.targets]

    evidence_identity = _evidence_to_panel_identity(record.evidence) or live.get("evidence_identity")
    cursor = (
        record.evidence.cursor
        if record.evidence is not None and record.evidence.cursor is not None
        else live.get("cursor")
    )

    panel_dict: dict[str, Any] = {
        "panel_id": record.surface_id,
        "title": record.title,
        "kind": record.kind.value,
        "owner_role": record.owner_role,
        "visibility": visibility,
        "status": status,
        "trust_state": record.trust_state.value,
        "placement": _panel_placement_for_record(record),
        "cursor": cursor,
        "spec": dict(live["spec"]) if isinstance(live.get("spec"), Mapping) else {},
        "payload": payload_map,
        "evidence_identity": evidence_identity,
        "stale": stale,
        "invalidation_reason": invalidation_reason,
        "invalidated_targets": invalidated_targets,
        "endpoint": record.local_url or live.get("endpoint"),
        "shm_path": live.get("shm_path")
        or (
            payload_map.get("shm_path")
            if isinstance(payload_map.get("shm_path"), str)
            and payload_map["shm_path"].strip()
            else None
        ),
        "pid": live.get("pid"),
        "last_pid": live.get("last_pid"),
        "exit_code": live.get("exit_code"),
        "restart_count": live.get("restart_count", 0),
        "updated_at": record.updated_at or live.get("updated_at") or "",
    }
    return panel_dict


def _write_user_png_0600(dest: Path, png_bytes: bytes) -> None:
    """Atomically write a ``0o600`` PNG to ``dest`` without refusing or chmodding existing parent dirs."""
    try:
        info = os.lstat(dest)
    except FileNotFoundError:
        info = None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise SurfaceStorageError(
                "screenshot_symlink_refused",
                "storage",
                f"Screenshot output path must not be a symlink: {dest}",
            )
        if stat.S_ISDIR(info.st_mode):
            raise SurfaceStorageError(
                "screenshot_out_is_dir",
                "storage",
                f"Screenshot output path is a directory, not a file: {dest}",
            )
    dest.parent.mkdir(parents=True, exist_ok=True)
    candidate: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as pending:
            candidate = Path(pending.name)
            os.chmod(candidate, 0o600)
            pending.write(png_bytes)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(candidate, dest)
        os.chmod(dest, 0o600)
        candidate = None
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


def _scene_decl_to_spec(decl: SceneDeclaration) -> SceneSpec:
    spec_map = decl.spec if isinstance(decl.spec, Mapping) else {}
    raw_placements = spec_map.get("placements")
    placements_by_id: dict[str, Mapping[str, Any]] = {}
    if isinstance(raw_placements, Mapping):
        for sid, pdata in raw_placements.items():
            if isinstance(pdata, Mapping):
                placements_by_id[str(sid)] = pdata

    raw_show = list(decl.visible) if decl.visible else []
    if not raw_show and isinstance(spec_map.get("show"), Sequence) and not isinstance(
        spec_map.get("show"), (str, bytes)
    ):
        raw_show = list(spec_map["show"])

    show_entries: list[str | SceneSurfacePlacement] = []
    for entry in raw_show:
        if isinstance(entry, Mapping):
            sid = str(entry.get("surface_id") or entry.get("id") or "")
            anchor, role = _map_placement(
                entry.get("placement"),
                anchor=entry.get("anchor"),
                role=entry.get("role"),
            )
            show_entries.append(
                SceneSurfacePlacement(
                    surface_id=sid,
                    role=role,  # type: ignore[arg-type]
                    anchor=anchor,
                    focus_policy=entry.get("focus_policy"),
                    bounds=_normalize_bounds(entry.get("bounds")),
                    pinned=entry.get("pinned"),
                    z_order=entry.get("z_order"),
                )
            )
        else:
            sid = str(entry)
            if sid in placements_by_id:
                pdata = placements_by_id[sid]
                anchor, role = _map_placement(
                    pdata.get("placement"),
                    anchor=pdata.get("anchor"),
                    role=pdata.get("role"),
                )
                show_entries.append(
                    SceneSurfacePlacement(
                        surface_id=sid,
                        role=role,  # type: ignore[arg-type]
                        anchor=anchor,
                        focus_policy=pdata.get("focus_policy"),
                        bounds=_normalize_bounds(pdata.get("bounds")),
                        pinned=pdata.get("pinned"),
                        z_order=pdata.get("z_order"),
                    )
                )
            else:
                show_entries.append(sid)

    raw_hidden = list(decl.hidden) if decl.hidden else []
    if not raw_hidden and isinstance(spec_map.get("warm_hidden"), Sequence) and not isinstance(
        spec_map.get("warm_hidden"), (str, bytes)
    ):
        raw_hidden = [str(item) for item in spec_map["warm_hidden"]]

    owned_only = bool(spec_map.get("owned_only", True))
    return SceneSpec(
        name=decl.name,
        show=tuple(show_entries),
        warm_hidden=tuple(str(item) for item in raw_hidden),
        owned_only=owned_only,
    )


def _scene_spec_to_dict(scene: SceneSpec) -> dict[str, Any]:
    return {
        "name": scene.name,
        "show": [
            item.to_dict() if isinstance(item, SceneSurfacePlacement) else item
            for item in scene.show
        ],
        "warm_hidden": list(scene.warm_hidden),
        "owned_only": scene.owned_only,
    }


def _scene_spec_from_dict(raw: Mapping[str, Any]) -> SceneSpec:
    show_items: list[str | SceneSurfacePlacement] = []
    for entry in raw.get("show", ()):
        if isinstance(entry, Mapping):
            show_items.append(
                SceneSurfacePlacement(
                    surface_id=entry["surface_id"],
                    role=entry.get("role"),
                    anchor=entry.get("anchor"),
                    focus_policy=entry.get("focus_policy"),
                    bounds=_normalize_bounds(entry.get("bounds")),
                    pinned=entry.get("pinned"),
                    z_order=entry.get("z_order"),
                )
            )
        else:
            show_items.append(str(entry))
    return SceneSpec(
        name=str(raw["name"]),
        show=tuple(show_items),
        warm_hidden=tuple(str(item) for item in raw.get("warm_hidden", ())),
        owned_only=bool(raw.get("owned_only", True)),
    )


def _scenes_sidecar_path(store_path: Path) -> Path:
    return store_path.with_name(f"{store_path.stem}.scenes.json")


def _actions_cursor_sidecar_path(store_path: Path) -> Path:
    return store_path.with_name(f"{store_path.stem}.mac_pill_actions_cursor.json")


def _load_actions_cursor_map(cursor_path: Path) -> dict[str, dict[str, int]]:
    raw = _read_regular_json(cursor_path)
    if raw is None:
        return {}
    if raw.get("schema") != _ACTIONS_CURSOR_SCHEMA:
        raise SurfaceStorageError(
            "actions_cursor_schema_mismatch",
            "storage",
            f"Unexpected actions cursor schema {raw.get('schema')!r}.",
        )
    raw_cursors = raw.get("cursors", {})
    if not isinstance(raw_cursors, Mapping):
        raise SurfaceStorageError(
            "actions_cursor_corrupt",
            "storage",
            "Actions cursor 'cursors' field must be an object.",
        )
    loaded: dict[str, dict[str, int]] = {}
    for key, entry in raw_cursors.items():
        if isinstance(entry, Mapping):
            loaded[str(key)] = {
                "offset": max(0, int(entry.get("offset", 0))),
                "inode": int(entry.get("inode", 0)),
                "size": max(0, int(entry.get("size", 0))),
            }
    return loaded


def _save_actions_cursor_map(
    cursor_path: Path, cursors: Mapping[str, Mapping[str, int]]
) -> None:
    payload = {
        "schema": _ACTIONS_CURSOR_SCHEMA,
        "cursors": {
            key: {
                "offset": max(0, int(entry.get("offset", 0))),
                "inode": int(entry.get("inode", 0)),
                "size": max(0, int(entry.get("size", 0))),
            }
            for key, entry in sorted(cursors.items())
        },
    }
    _atomic_write_json_0600(cursor_path, payload)


def _runtime_utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


@contextmanager
def journal_reader(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open an existing regular daemon journal strictly read-only."""
    try:
        info = os.lstat(db_path)
    except FileNotFoundError as exc:
        raise SurfaceStorageError(
            "daemon_sqlite_missing",
            "storage",
            f"Daemon SQLite database does not exist: {db_path}",
        ) from exc
    except OSError as exc:
        raise SurfaceStorageError(
            "daemon_sqlite_unreadable",
            "storage",
            f"Unable to inspect daemon SQLite database {db_path}: {exc}",
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise SurfaceStorageError(
            "daemon_sqlite_symlink_refused",
            "storage",
            f"Daemon SQLite path must not be a symlink: {db_path}",
        )
    if not stat.S_ISREG(info.st_mode):
        raise SurfaceStorageError(
            "daemon_sqlite_not_regular",
            "storage",
            f"Daemon SQLite path must be a regular file: {db_path}",
        )

    encoded_path = quote(os.fspath(db_path), safe="/")
    uri = f"file:{encoded_path}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=LIMITS.surface_sqlite_seconds)
        conn.execute("PRAGMA query_only = ON;")
        yield conn
    except sqlite3.DatabaseError as exc:
        raise SurfaceStorageError(
            "daemon_sqlite_query_failed",
            "storage",
            f"Failed reading panels from {db_path}: {exc}",
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _read_daemon_side_panels_ro(
    db_path: Path, run_id: str
) -> list[tuple[str, str, str, str, int | None]]:
    with journal_reader(db_path) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='side_panels_v1'"
        ).fetchone()
        if has_table is None:
            return []
        cursor = conn.execute(
            "SELECT panel_id, owner_role, source, view_spec, stalled_at_seq "
            "FROM side_panels_v1 WHERE run = ? ORDER BY panel_id ASC",
            (run_id,),
        )
        rows: list[tuple[str, str, str, str, int | None]] = []
        for panel_id, owner_role, source, view_spec, stalled_at_seq in cursor.fetchall():
            rows.append(
                (
                    str(panel_id),
                    str(owner_role),
                    str(source),
                    str(view_spec),
                    int(stalled_at_seq) if stalled_at_seq is not None else None,
                )
            )
        return rows


def _has_panels(state: Path, journal: Path, run: str) -> bool:
    return outside_panels.panels_exist(state, run) or _has_daemon_panels(journal, run)


def _has_daemon_panels(journal: Path, run: str) -> bool:
    with journal_reader(journal) as db:
        if (swift_panels.read_panels(db, run) or swift_panels.read_owner_measurement_mounts(db, run)
                or research_panels.newest_run(db, run) or plugin_panels.read(db, run)
                or pill_projection.agent_pills(db, run)):
            return True
    return bool(_read_daemon_side_panels_ro(journal, run))


def _load_persisted_scenes(store_path: Path) -> dict[str, SceneSpec]:
    sidecar = _scenes_sidecar_path(store_path)
    raw = _read_regular_json(sidecar)
    if raw is None:
        return {}
    if raw.get("schema") != _SCENES_STORE_SCHEMA:
        raise SurfaceStorageError(
            "scenes_schema_mismatch",
            "storage",
            f"Unexpected scenes catalog schema {raw.get('schema')!r}.",
        )
    raw_scenes = raw.get("scenes", {})
    if not isinstance(raw_scenes, Mapping):
        raise SurfaceStorageError(
            "scenes_corrupt", "storage", "Scenes catalog 'scenes' field must be an object."
        )
    loaded: dict[str, SceneSpec] = {}
    for name, entry in raw_scenes.items():
        if isinstance(entry, Mapping):
            loaded[str(name)] = _scene_spec_from_dict(entry)
    return loaded


def _save_persisted_scenes(store_path: Path, scenes: Mapping[str, SceneSpec]) -> None:
    sidecar = _scenes_sidecar_path(store_path)
    payload = {
        "schema": _SCENES_STORE_SCHEMA,
        "scenes": {name: _scene_spec_to_dict(spec) for name, spec in sorted(scenes.items())},
    }
    _atomic_write_json_0600(sidecar, payload)


# ---------------------------------------------------------------------------
# Unified SurfaceRuntime
# ---------------------------------------------------------------------------


def _check_content_intent(record: SurfaceRecord, intent: Mapping[str, Any]) -> None:
    """Match the WebKit document and its first evidence target to the current graph."""
    value = intent.get("value")
    if not isinstance(value, str) or not value.startswith("content."):
        return
    match = re.fullmatch(r"content\.([0-9a-f]{64})\.([a-z][a-z0-9-]{0,47})", value)
    html = record.payload.get("inline_html") or record.payload.get("html")
    if (
        not match or len(intent) != 1 or record.stale
        or record.intent.visibility is not SurfaceVisibility.VISIBLE
        or record.active_host not in (None, "mac_pill")
        or record.kind not in (SurfaceKind.LOCAL_APP, SurfaceKind.GLYPH)
        or record.local_url or not isinstance(html, str) or "data-synth-intent" not in html
    ):
        raise SurfaceValidationError("invalid_content_intent", "view_intent", "Inactive panel control.")
    targets = record.evidence.targets if record.evidence else ()
    digest = targets[0].sha256 if targets else ""
    content = f"{record.surface_id}\0{digest}\0{html}".encode()
    if hashlib.sha256(content).hexdigest() != match[1]:
        raise SurfaceValidationError("stale_content_intent", "view_intent", "The panel has changed.")


def session_panel_directory(client, binding: Mapping[str, Any]) -> Path:
    """A run, its owner binding and its authorization interval own one projection."""
    status = binding.get("status")
    if client.viewer is not None or status not in {"active", "unbound"}:
        raise ValueError("panel_owner_unavailable")
    if status == "active" and (binding.get("run") != client.run or not binding.get("generation")):
        raise ValueError("panel_owner_mismatch")
    identity = [client.run, binding.get("generation"), binding.get("availability", 0)]
    scope = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return client.state / "surfaces" / "runs" / scope


def refresh_session_panels(
    client, binding: Mapping[str, Any] | None = None, *, call: Callable[[BlockStore], None] | None = None,
) -> Path | None:
    """Publish one owner's current panels, after an optional block call. No guest launches and no daemon writes."""
    journal = client.state / "journal.sqlite"
    if client.viewer is not None or not journal.is_file():
        return None
    if binding is None:
        # A supervised plugin can own the only panel. Resolve the current binding
        # before looking up its graph, without enumerating other sessions.
        runs = client.state / "surfaces" / "runs"
        if not runs.is_dir() and not _has_panels(client.state, journal, client.run):
            return None
        binding = client.companion("status")
    root = session_panel_directory(client, binding)
    graph = root / "graph.json"
    if not graph.exists() and not kept_pills.read(root) and not _has_panels(client.state, journal, client.run):
        return None
    _own_directory(root)

    # The TUI and app can refresh concurrently. Keep the action cursor, graph and
    # published projection in one order, separate from the graph's own write lock.
    snapshot = root / "mac_pill_surfaces.json"
    with SurfaceGraphStore(snapshot)._locked(write=True), SurfaceRuntime(graph, auto_sync=False) as runtime:
        runtime.sync_from_daemon_sqlite(journal, client.run, preserve_user_actions=True)
        actions = root / "mac_pill_panel_actions.jsonl"
        if actions.exists() or actions.is_symlink():
            if not stat.S_ISREG(actions.lstat().st_mode):
                raise ValueError("invalid_panel_actions")
            runtime.consume_mac_pill_actions(actions)
        with journal_reader(journal) as db:
            panels = swift_panels.read_panels(db, client.run)
            owner_mounts = swift_panels.read_owner_measurement_mounts(db, client.run)
            research = research_panels.newest_run(db, client.run)
            views = plugin_panels.read(db, client.run, client=client, graph=runtime.store)
            said = pill_projection.agent_pills(db, client.run)
        evidence = research_panels.read(client, research, datetime.now(UTC))
        research_panels.sync(runtime.store, client.run, evidence)
        swift_panels.sync_panels(runtime.blocks, panels)
        plugin_panels.sync(runtime.blocks, views)
        outside_panels.sync(runtime.store, outside_panels.run_state_dir(client.state, client.run), client.run)
        if call is not None:
            visible_before = _visible_plugin_views(runtime.store, views)
            call(runtime.blocks)
            if _visible_plugin_views(runtime.store, views) - visible_before:
                # A saved event panel skipped while hidden must populate on its opening frame.
                with journal_reader(journal) as db:
                    views = plugin_panels.read(db, client.run, client=client, graph=runtime.store)
                plugin_panels.sync(runtime.blocks, views)
        scripts = _owed_scripts(client, runtime.blocks)
        swift_panels.sync_owner_measurement_mounts(runtime.store, client.run, owner_mounts)
        others = kept_pills.read(root)
        if scripts is not None:
            # A script may take seconds, so the click shows its own result first.
            _publish_panels(client, runtime, snapshot, evidence, said, others)
            scripts.run()
        runtime.blocks.settle_pills()
        published = _publish_panels(client, runtime, snapshot, evidence, said, others)
        return root if published["chips"] or published[pill_projection.PILLS] else None


def _visible_plugin_views(
    store: SurfaceGraphStore, views: tuple[plugin_panels.PluginView, ...] | None,
) -> frozenset[str]:
    """Live plugin views visible in the graph that do not yet carry an event projection."""
    if not views:
        return frozenset()
    pending = {view.surface for view in views if not view.from_event}
    if not pending:
        return frozenset()
    return frozenset(
        record.surface_id
        for record in store.list_surfaces()
        if record.surface_id in pending and record.is_live
        and record.intent.visibility is SurfaceVisibility.VISIBLE
    )


def _owed_scripts(client, blocks: BlockStore) -> PanelScripts | None:
    """The scripts that this refresh owes. The runtime names the project they come from; while it is gone none runs, and
    the panels show what the journal says."""
    try:
        return panel_scripts(blocks, lambda: gather(bound_workspace(client)))
    except (ConnectionError, RuntimeUnreachable) as error:
        _LOG.warning("panel scripts did not run, the runtime does not answer: %s", error)
        return None


def _own_directory(root: Path) -> None:
    for path in (root.parent.parent, root.parent, root):
        _validate_parent_dir(path, create=True)
        if path.stat().st_uid != os.getuid():
            raise ValueError("panel_directory_owner")


def keep_pill(client, request: Mapping[str, Any]) -> None:
    """The person keeps a view, an automation or a side panel as a pill, moves that pill, or hides it."""
    root = session_panel_directory(client, client.companion("status"))
    _own_directory(root)
    with SurfaceGraphStore(root / "mac_pill_surfaces.json")._locked(write=True):
        kept_pills.write(root, kept_pills.change(kept_pills.read(root), request))


def _publish_panels(
    client, runtime: SurfaceRuntime, snapshot: Path, evidence: research_panels.Evidence,
    said: tuple[PillItem, ...], others: tuple[kept_pills.KeptPill, ...],
) -> dict[str, Any]:
    projection = runtime.export_mac_pill_snapshot()
    states = swift_panels.render_sources(client, projection, runtime.store, scripts=any(pill.of is PillOf.PANEL for pill in others))
    research_panels.attach(projection, research_panels.owned(runtime.store), evidence)
    # Manager reads the journal only, and cannot ask the runtime.
    asked = client if callable(getattr(client, "send", None)) else None
    shown = pill_projection.attach(asked, projection, runtime.store, states, said, others)
    if gone := {key for key, face in shown.items() if face is None}:
        kept_pills.write(snapshot.parent, (pill for pill in others if pill.key not in gone))
    if snapshot.exists() and not stat.S_ISREG(snapshot.lstat().st_mode):
        raise ValueError("invalid_panel_snapshot")
    if _read_regular_json(snapshot) != projection:
        _atomic_write_json_0600(snapshot, projection)
    return projection


class SurfaceRuntime:
    """Cohesive runtime unifying SurfaceGraph, HostAdapters, Lua orchestration, and SupervisedPanelManager."""

    def __init__(
        self,
        store: SurfaceGraphStore | str | Path,
        *,
        multiplexer: SurfaceMultiplexer | None = None,
        adapters: Sequence[HostAdapter] = (),
        orchestrator: LuaSurfaceOrchestrator | None = None,
        panel_manager: SupervisedPanelManager | None = None,
        auto_sync: bool = True,
        persist_scenes: bool = True,
    ) -> None:
        self.store: SurfaceGraphStore = (
            store if isinstance(store, SurfaceGraphStore) else SurfaceGraphStore(store)
        )
        self.blocks = BlockStore(self.store)
        if multiplexer is not None:
            self.multiplexer = multiplexer
            for adapter in adapters:
                self.multiplexer.attach_adapter(adapter)
        else:
            self.multiplexer = SurfaceMultiplexer(
                self.store, adapters=adapters, auto_sync=auto_sync
            )
        self.orchestrator: LuaSurfaceOrchestrator = (
            orchestrator if orchestrator is not None else LuaSurfaceOrchestrator()
        )
        self.panel_manager: SupervisedPanelManager | None = panel_manager
        self.auto_sync = bool(auto_sync)
        self._persist_scenes = bool(persist_scenes)
        self._scenes: dict[str, SceneSpec] = {}

        if self._persist_scenes and _scenes_sidecar_path(self.store.path).exists():
            self._scenes.update(_load_persisted_scenes(self.store.path))
        self._ingest_lua_scenes(self.orchestrator.scenes, persist=False)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Deterministically clean up any supervised panel child processes."""
        if self.panel_manager is not None:
            self.panel_manager.close_all()

    # -- Adapter & Scene management --

    @property
    def adapters(self) -> Mapping[str, HostAdapter]:
        return self.multiplexer.adapters

    @property
    def scenes(self) -> Mapping[str, SceneSpec]:
        return dict(self._scenes)

    def attach_adapter(self, adapter: HostAdapter) -> None:
        self.multiplexer.attach_adapter(adapter)

    def detach_adapter(self, adapter_id: str) -> None:
        self.multiplexer.detach_adapter(adapter_id)

    def sync_all(self) -> dict[str, HostSyncResult]:
        return self.multiplexer.sync_all()

    def register_scene(self, scene: SceneSpec, *, persist: bool | None = None) -> SceneSpec:
        if not isinstance(scene, SceneSpec):
            raise SurfaceValidationError(
                "invalid_scene", "validation", "scene must be a SceneSpec instance."
            )
        self._scenes[scene.name] = scene
        should_persist = self._persist_scenes if persist is None else bool(persist)
        if should_persist:
            _save_persisted_scenes(self.store.path, self._scenes)
        return scene

    def _ingest_lua_scenes(
        self,
        declarations: Sequence[SceneDeclaration],
        *,
        persist: bool | None = None,
    ) -> None:
        if not declarations:
            return
        changed = False
        for decl in declarations:
            self._scenes[decl.name] = _scene_decl_to_spec(decl)
            changed = True
        should_persist = self._persist_scenes if persist is None else bool(persist)
        if changed and should_persist:
            _save_persisted_scenes(self.store.path, self._scenes)

    def _resolve_scene(
        self,
        scene_name: str,
        *,
        plan_scenes: Sequence[SceneDeclaration] = (),
    ) -> SceneSpec:
        for decl in plan_scenes:
            if decl.name == scene_name:
                return _scene_decl_to_spec(decl)
        if scene_name in self._scenes:
            return self._scenes[scene_name]
        for decl in self.orchestrator.scenes:
            if decl.name == scene_name:
                return _scene_decl_to_spec(decl)
        raise SceneNotFoundError(scene_name)

    def apply_scene(
        self,
        scene: SceneSpec | str,
        *,
        user_typing: bool = False,
        host_id: str | None = None,
    ) -> SceneApplyResult:
        spec = scene if isinstance(scene, SceneSpec) else self._resolve_scene(scene)
        result = self.store.apply_scene(spec, user_typing=user_typing, host_id=host_id)
        self._mirror_scene_to_panels(result)
        if self.auto_sync and self.multiplexer.adapters:
            self.multiplexer.sync_all()
        return result

    def restore_scene(
        self,
        scene_name: str,
        *,
        owned_only: bool = True,
    ) -> SceneRollbackResult:
        result = self.store.restore_scene(scene_name, owned_only=owned_only)
        if self.panel_manager is not None:
            for sid in result.restored:
                rec = self.store.get_surface(sid)
                self._sync_panel_visibility(rec)
        if self.auto_sync and self.multiplexer.adapters:
            self.multiplexer.sync_all()
        return result

    # -- Lua Script Loading --

    def load_lua_script(
        self,
        source: str | Path | LuaScriptSource,
        *,
        name: str | None = None,
        origin: str = "inline",
        apply_registration_ops: bool = True,
        actor_kind: ActorKind | str = ActorKind.LUA_HOOK,
        user_typing: bool = False,
        dry_run: bool = False,
    ) -> RuntimeDispatchResult:
        """Load one Lua orchestration script, register its scenes, and apply top-level ops."""
        plan = self.orchestrator.load_script(
            source,
            name=name,
            origin=origin,  # type: ignore[arg-type]
        )
        self._ingest_lua_scenes(plan.scenes, persist=not dry_run)
        if not apply_registration_ops:
            snap = self.store.redacted_snapshot()
            return RuntimeDispatchResult(
                event_name="script.register",
                dry_run=bool(dry_run),
                user_typing=bool(user_typing),
                actor_kind=str(_normalize_enum(actor_kind, ActorKind, "actor_kind")),
                plan=plan,
                applied_ops=(),
                snapshots={},
                host_sync={},
                refusals=plan.refusals,
                graph_revision=int(snap.get("revision", 0)),
            )
        return self.apply_lua_plan(
            plan,
            actor_kind=actor_kind,
            user_typing=user_typing,
            dry_run=dry_run,
        )

    def load_lua_sources(
        self,
        loaded: LoadedOrchestrationSources,
        *,
        apply_registration_ops: bool = True,
        actor_kind: ActorKind | str = ActorKind.LUA_HOOK,
        user_typing: bool = False,
        dry_run: bool = False,
    ) -> tuple[RuntimeDispatchResult, ...]:
        """Load all resolved pack/user/approved-project Lua scripts in declaration order."""
        results: list[RuntimeDispatchResult] = []
        for script in loaded.scripts:
            results.append(
                self.load_lua_script(
                    script,
                    apply_registration_ops=apply_registration_ops,
                    actor_kind=actor_kind,
                    user_typing=user_typing,
                    dry_run=dry_run,
                )
            )
        return tuple(results)

    # -- SupervisedPanelManager mirroring helpers --

    def _panel_exists(self, panel_id: str) -> bool:
        if self.panel_manager is None:
            return False
        try:
            self.panel_manager.poll_panel(panel_id)
            return True
        except PanelNotFoundError:
            return False

    def _sync_panel_visibility(
        self,
        record: SurfaceRecord,
        *,
        requested_placement: str | None = None,
    ) -> None:
        if self.panel_manager is None or not self._panel_exists(record.surface_id):
            return
        if record.intent.visibility is SurfaceVisibility.VISIBLE:
            placement = _panel_placement_for_record(
                record, requested_placement=requested_placement
            )
            self.panel_manager.show(
                record.surface_id,
                placement=placement,
                focus=(record.intent.focus_policy is FocusPolicy.REQUEST),
            )
        elif record.intent.visibility is SurfaceVisibility.MINIMIZED:
            self.panel_manager.hide(record.surface_id, minimized=True)
        elif record.intent.visibility is SurfaceVisibility.HIDDEN_WARM:
            self.panel_manager.hide(record.surface_id, minimized=False)

    def _mirror_scene_to_panels(self, scene_result: SceneApplyResult) -> None:
        if self.panel_manager is None:
            return
        for sid in scene_result.shown:
            if self._panel_exists(sid):
                rec = self.store.get_surface(sid)
                self._sync_panel_visibility(rec)
        for sid in scene_result.hidden_warm:
            if self._panel_exists(sid):
                self.panel_manager.hide(sid, minimized=False)

    # -- Core Unified Operations --

    def _build_lua_state_context(self) -> dict[str, Any]:
        snapshot = self.store.redacted_snapshot()
        surfaces_by_id = {
            entry["surface_id"]: entry
            for entry in snapshot.get("surfaces", [])
            if isinstance(entry, Mapping) and "surface_id" in entry
        }
        active_scenes = list(snapshot.get("active_scenes", ()))
        return {
            "revision": snapshot.get("revision", 0),
            "live_count": snapshot.get("live_count", 0),
            "max_live_surfaces": snapshot.get("max_live_surfaces", self.store.max_live_surfaces),
            "surfaces": surfaces_by_id,
            "active_scenes": active_scenes,
            "active_scene": active_scenes[-1] if active_scenes else None,
        }

    def apply_lua_plan(
        self,
        plan: LuaOrchestrationPlan,
        *,
        actor_kind: ActorKind | str = ActorKind.LUA_HOOK,
        user_typing: bool = False,
        dry_run: bool = False,
    ) -> RuntimeDispatchResult:
        """Translate every ``SurfaceOp`` from ``plan`` into graph + panel mutations and host syncs."""
        clean_actor: ActorKind = _normalize_enum(actor_kind, ActorKind, "actor_kind")
        effective_dry_run = bool(dry_run or plan.dry_run)
        if plan.scenes:
            self._ingest_lua_scenes(plan.scenes, persist=not effective_dry_run)

        applied: list[AppliedSurfaceOp] = []
        snapshots: dict[str, dict[str, Any]] = {}
        mutated = False

        for op in plan.ops:
            payload = dict(op.payload)
            op_typing = bool(user_typing or payload.get("user_typing", False))

            if op.op is SurfaceOpKind.REGISTER:
                sid = op.surface_id or str(
                    payload.get("id") or payload.get("surface_id") or payload.get("panel_id") or ""
                )
                title = str(payload.get("title") or sid)
                kind = payload.get("kind") or SurfaceKind.GLYPH
                owner_role = str(payload.get("owner_role") or clean_actor.value)
                trust_state = payload.get("trust_state", TrustState.COMPILED_ONLY)
                evidence = _normalize_evidence(payload.get("evidence"))
                target_digests = (
                    _normalize_target_digests(payload["target_digests"])
                    if payload.get("target_digests") is not None
                    else None
                )

                # Lua orchestration scripts may declare non-privileged `"unverified"` or `"stale"`
                # display states (see `surface_lua.ALLOWED_ORCHESTRATION_TRUST_STATES`), which map
                # conservatively to `COMPILED_ONLY` without ever permitting trust escalation.
                effective_trust_input = (
                    TrustState.COMPILED_ONLY
                    if clean_actor is ActorKind.LUA_HOOK
                    and trust_state in {"unverified", "stale"}
                    else trust_state
                )
                clean_trust: TrustState = _normalize_enum(
                    effective_trust_input, TrustState, "trust_state"
                )
                # Enforce trust guardrails even during dry_run preview!
                _enforce_trust_policy(
                    actor_kind=clean_actor,
                    current_trust=None,
                    requested_trust=clean_trust,
                    evidence=evidence,
                    target_digests=target_digests,
                    currently_stale=False,
                )

                raw_intent = payload.get("intent")
                if isinstance(raw_intent, SurfaceIntent):
                    intent = raw_intent
                elif isinstance(raw_intent, Mapping) and raw_intent:
                    intent = SurfaceIntent.from_dict(raw_intent)
                else:
                    anchor, role = _map_placement(
                        payload.get("placement"),
                        anchor=payload.get("anchor"),
                        role=payload.get("role"),
                    )
                    focus_policy = payload.get("focus_policy")
                    if focus_policy is None and "focus" in payload:
                        focus_policy = (
                            FocusPolicy.REQUEST
                            if bool(payload["focus"])
                            else FocusPolicy.NEVER_STEAL
                        )
                    intent = SurfaceIntent(
                        visibility=payload.get("visibility", SurfaceVisibility.HIDDEN_WARM),
                        role=role or SurfaceRole.POPUP,
                        anchor=anchor or "beside_pill",
                        focus_policy=focus_policy or FocusPolicy.NEVER_STEAL,
                        bounds=_normalize_bounds(payload.get("bounds")),
                        pinned=bool(payload.get("pinned", False)),
                        z_order=int(payload.get("z_order", 0)),
                    )

                raw_nested_payload = payload.get("payload")
                nested_payload: dict[str, Any] = (
                    dict(raw_nested_payload) if isinstance(raw_nested_payload, Mapping) else {}
                )
                if isinstance(payload.get("spec"), Mapping) and not nested_payload:
                    nested_payload = dict(payload["spec"])
                for extra_k, extra_v in payload.items():
                    if extra_k not in _RESERVED_REGISTER_KEYS and extra_k not in nested_payload:
                        nested_payload[extra_k] = extra_v

                raw_diags = payload.get("diagnostics")
                diagnostics = (
                    tuple(str(d) for d in raw_diags)
                    if isinstance(raw_diags, Sequence) and not isinstance(raw_diags, (str, bytes))
                    else ()
                )
                raw_cmd = payload.get("command") or payload.get("launch_command")
                command = (
                    tuple(str(c) for c in raw_cmd)
                    if isinstance(raw_cmd, Sequence) and not isinstance(raw_cmd, (str, bytes))
                    else ()
                )

                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            surface_id=sid,
                            status="dry_run",
                            dry_run=True,
                            visibility=intent.visibility.value,
                            trust_state=clean_trust.value,
                            detail="would_register_surface",
                            affected_surface_ids=(sid,),
                        )
                    )
                    continue

                wants_visible = intent.visibility is SurfaceVisibility.VISIBLE
                reg_intent = (
                    SurfaceIntent(
                        visibility=SurfaceVisibility.HIDDEN_WARM,
                        role=intent.role,
                        anchor=intent.anchor,
                        focus_policy=intent.focus_policy,
                        bounds=intent.bounds,
                        pinned=intent.pinned,
                        z_order=intent.z_order,
                    )
                    if wants_visible and op_typing
                    else intent
                )

                record = self.store.register_surface(
                    surface_id=sid,
                    title=title,
                    kind=kind,
                    owner_role=owner_role,
                    intent=reg_intent,
                    trust_state=clean_trust,
                    evidence=evidence,
                    summary=str(payload.get("summary") or ""),
                    diagnostics=diagnostics,
                    payload=nested_payload,
                    command=command,
                    local_url=payload.get("local_url"),
                    active_host=payload.get("active_host") or payload.get("host_id"),
                    actor_kind=clean_actor,
                    target_digests=target_digests,
                    replace_retired=bool(payload.get("replace_retired", False)),
                )
                if wants_visible and op_typing:
                    record = self.store.show_surface(
                        sid,
                        user_typing=True,
                        host_id=payload.get("active_host") or payload.get("host_id"),
                    )

                if self.panel_manager is not None:
                    raw_snap_cmd = payload.get("snap_command")
                    snap_cmd = (
                        list(raw_snap_cmd)
                        if isinstance(raw_snap_cmd, Sequence)
                        and not isinstance(raw_snap_cmd, (str, bytes))
                        else None
                    )
                    raw_roots = payload.get("read_only_roots")
                    ro_roots = (
                        list(raw_roots)
                        if isinstance(raw_roots, Sequence)
                        and not isinstance(raw_roots, (str, bytes))
                        else ()
                    )
                    self.panel_manager.register(
                        panel_id=record.surface_id,
                        title=record.title,
                        kind=record.kind.value,  # type: ignore[arg-type]
                        owner_role=record.owner_role,
                        spec=dict(payload["spec"]) if isinstance(payload.get("spec"), Mapping) else dict(nested_payload),
                        launch_command=list(command) if command else None,
                        snap_command=snap_cmd,
                        cwd=payload.get("cwd"),
                        evidence_identity=_evidence_to_panel_identity(record.evidence),
                        trust_state=record.trust_state.value,  # type: ignore[arg-type]
                        read_only_roots=ro_roots,
                        width=int(payload["width"]) if payload.get("width") is not None else None,
                        height=int(payload["height"]) if payload.get("height") is not None else None,
                        allow_privileged_trust=(
                            clean_actor in {ActorKind.VERIFIER, ActorKind.HUMAN}
                        ),
                    )
                    self._sync_panel_visibility(
                        record, requested_placement=payload.get("placement")
                    )

                mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        surface_id=record.surface_id,
                        status="applied",
                        badged=record.badged,
                        visibility=record.intent.visibility.value,
                        trust_state=record.trust_state.value,
                        stale=record.stale,
                        detail="badged_while_typing" if record.badged else "registered",
                        affected_surface_ids=(record.surface_id,),
                    )
                )

            elif op.op is SurfaceOpKind.SHOW:
                sid = str(op.surface_id or "")
                anchor, role = _map_placement(
                    payload.get("placement"),
                    anchor=payload.get("anchor"),
                    role=payload.get("role"),
                )
                focus_policy = payload.get("focus_policy")
                if focus_policy is None and "focus" in payload:
                    focus_policy = (
                        FocusPolicy.REQUEST if bool(payload["focus"]) else FocusPolicy.NEVER_STEAL
                    )
                bounds = _normalize_bounds(payload.get("bounds"))
                pinned = payload.get("pinned") if "pinned" in payload else None
                z_order = int(payload["z_order"]) if payload.get("z_order") is not None else None
                host_id = payload.get("host_id") or payload.get("active_host")

                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            surface_id=sid,
                            status="dry_run",
                            dry_run=True,
                            detail="would_show_surface",
                            affected_surface_ids=(sid,),
                        )
                    )
                    continue

                record = self.store.show_surface(
                    sid,
                    anchor=anchor,
                    role=role,
                    bounds=bounds,
                    focus_policy=focus_policy,
                    pinned=pinned,
                    z_order=z_order,
                    user_typing=op_typing,
                    host_id=host_id,
                )
                self._sync_panel_visibility(
                    record, requested_placement=payload.get("placement")
                )
                mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        surface_id=record.surface_id,
                        status="applied",
                        badged=record.badged,
                        visibility=record.intent.visibility.value,
                        trust_state=record.trust_state.value,
                        stale=record.stale,
                        detail="badged_while_typing" if record.badged else "shown",
                        affected_surface_ids=(record.surface_id,),
                    )
                )

            elif op.op is SurfaceOpKind.HIDE:
                sid = str(op.surface_id or "")
                minimized = bool(payload.get("minimized", False))
                clear_badge = bool(payload.get("clear_badge", True))
                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            surface_id=sid,
                            status="dry_run",
                            dry_run=True,
                            detail="would_hide_surface",
                            affected_surface_ids=(sid,),
                        )
                    )
                    continue

                record = self.store.hide_surface(
                    sid, minimized=minimized, clear_badge=clear_badge
                )
                if self.panel_manager is not None and self._panel_exists(sid):
                    self.panel_manager.hide(sid, minimized=minimized)
                mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        surface_id=record.surface_id,
                        status="applied",
                        badged=record.badged,
                        visibility=record.intent.visibility.value,
                        trust_state=record.trust_state.value,
                        stale=record.stale,
                        detail="hidden_warm",
                        affected_surface_ids=(record.surface_id,),
                    )
                )

            elif op.op is SurfaceOpKind.TOGGLE:
                sid = str(op.surface_id or "")
                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            surface_id=sid,
                            status="dry_run",
                            dry_run=True,
                            detail="would_toggle_surface",
                            affected_surface_ids=(sid,),
                        )
                    )
                    continue

                current = self.store.get_surface(sid)
                if current.intent.visibility is SurfaceVisibility.VISIBLE:
                    record = self.store.hide_surface(
                        sid, minimized=bool(payload.get("minimized", False))
                    )
                    if self.panel_manager is not None and self._panel_exists(sid):
                        self.panel_manager.hide(
                            sid, minimized=bool(payload.get("minimized", False))
                        )
                    detail = "hidden_warm"
                else:
                    anchor, role = _map_placement(
                        payload.get("placement"),
                        anchor=payload.get("anchor"),
                        role=payload.get("role"),
                    )
                    record = self.store.show_surface(
                        sid,
                        anchor=anchor,
                        role=role,
                        bounds=_normalize_bounds(payload.get("bounds")),
                        focus_policy=payload.get("focus_policy"),
                        user_typing=op_typing,
                        host_id=payload.get("host_id") or payload.get("active_host"),
                    )
                    self._sync_panel_visibility(
                        record, requested_placement=payload.get("placement")
                    )
                    detail = "badged_while_typing" if record.badged else "shown"
                mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        surface_id=record.surface_id,
                        status="applied",
                        badged=record.badged,
                        visibility=record.intent.visibility.value,
                        trust_state=record.trust_state.value,
                        stale=record.stale,
                        detail=detail,
                        affected_surface_ids=(record.surface_id,),
                    )
                )

            elif op.op is SurfaceOpKind.HIDE_ALL:
                keep_pinned = bool(payload.get("keep_pinned", False))
                minimized = bool(payload.get("minimized", False))
                live_visible = [
                    rec
                    for rec in self.store.list_surfaces()
                    if rec.intent.visibility is SurfaceVisibility.VISIBLE
                    and not (keep_pinned and rec.intent.pinned)
                ]
                target_ids = tuple(rec.surface_id for rec in live_visible)
                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            status="dry_run",
                            dry_run=True,
                            detail="would_hide_all_surfaces",
                            affected_surface_ids=target_ids,
                        )
                    )
                    continue

                hidden_ids: list[str] = []
                for sid in target_ids:
                    self.store.hide_surface(sid, minimized=minimized)
                    if self.panel_manager is not None and self._panel_exists(sid):
                        self.panel_manager.hide(sid, minimized=minimized)
                    hidden_ids.append(sid)
                if hidden_ids:
                    mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        status="applied",
                        detail=f"hid_{len(hidden_ids)}_surfaces",
                        affected_surface_ids=tuple(hidden_ids),
                    )
                )

            elif op.op is SurfaceOpKind.UPDATE:
                sid = str(op.surface_id or "")
                anchor, role = _map_placement(
                    payload.get("placement"),
                    anchor=payload.get("anchor"),
                    role=payload.get("role"),
                )
                evidence = (
                    _normalize_evidence(payload["evidence"])
                    if "evidence" in payload and payload["evidence"] is not None
                    else None
                )
                target_digests = (
                    _normalize_target_digests(payload["target_digests"])
                    if payload.get("target_digests") is not None
                    else None
                )
                trust_state_raw = payload.get("trust_state")
                if (
                    clean_actor is ActorKind.LUA_HOOK
                    and trust_state_raw in {"unverified", "stale"}
                ):
                    trust_state_raw = TrustState.COMPILED_ONLY.value

                # Enforce trust guardrails even during dry_run!
                if trust_state_raw is not None:
                    req_trust: TrustState = _normalize_enum(
                        trust_state_raw, TrustState, "trust_state"
                    )
                    current_rec = (
                        self.store.get_surface(sid)
                        if any(r.surface_id == sid for r in self.store.list_surfaces(include_retired=True))
                        else None
                    )
                    _enforce_trust_policy(
                        actor_kind=clean_actor,
                        current_trust=current_rec.trust_state if current_rec is not None else None,
                        requested_trust=req_trust,
                        evidence=evidence or (current_rec.evidence if current_rec is not None else None),
                        target_digests=target_digests,
                        currently_stale=(
                            bool(current_rec.stale)
                            and req_trust is not TrustState.SEMANTICALLY_VERIFIED
                            if current_rec is not None
                            else False
                        ),
                    )

                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            surface_id=sid,
                            status="dry_run",
                            dry_run=True,
                            trust_state=str(trust_state_raw) if trust_state_raw is not None else None,
                            detail="would_update_surface",
                            affected_surface_ids=(sid,),
                        )
                    )
                    continue

                nested_payload: dict[str, Any] | None = None
                if isinstance(payload.get("payload"), Mapping):
                    nested_payload = dict(payload["payload"])
                extra_fields = {
                    k: v for k, v in payload.items() if k not in _RESERVED_UPDATE_KEYS
                }
                if extra_fields:
                    if nested_payload is None:
                        existing = self.store.get_surface(sid)
                        nested_payload = dict(existing.to_dict()["payload"])
                    nested_payload.update(extra_fields)

                raw_diags = payload.get("diagnostics")
                diagnostics = (
                    tuple(str(d) for d in raw_diags)
                    if isinstance(raw_diags, Sequence) and not isinstance(raw_diags, (str, bytes))
                    else None
                )
                raw_cmd = payload.get("command")
                command = (
                    tuple(str(c) for c in raw_cmd)
                    if isinstance(raw_cmd, Sequence) and not isinstance(raw_cmd, (str, bytes))
                    else None
                )
                focus_policy = payload.get("focus_policy")
                if focus_policy is None and "focus" in payload:
                    focus_policy = (
                        FocusPolicy.REQUEST if bool(payload["focus"]) else FocusPolicy.NEVER_STEAL
                    )

                record = self.store.update_surface(
                    sid,
                    title=payload.get("title"),
                    summary=payload.get("summary"),
                    diagnostics=diagnostics,
                    payload=nested_payload,
                    evidence=evidence,
                    trust_state=trust_state_raw,
                    intent=payload.get("intent"),
                    bounds=_normalize_bounds(payload.get("bounds")),
                    anchor=anchor,
                    role=role,
                    focus_policy=focus_policy,
                    pinned=payload.get("pinned") if "pinned" in payload else None,
                    z_order=int(payload["z_order"]) if payload.get("z_order") is not None else None,
                    command=command,
                    local_url=payload.get("local_url"),
                    active_host=payload.get("active_host") or payload.get("host_id"),
                    actor_kind=clean_actor,
                    target_digests=target_digests,
                )

                if self.panel_manager is not None and self._panel_exists(sid):
                    self.panel_manager.update(
                        sid,
                        title=payload.get("title"),
                        spec=dict(payload["spec"]) if isinstance(payload.get("spec"), Mapping) else None,
                        cursor=str(payload["cursor"]) if payload.get("cursor") is not None else None,
                        payload=nested_payload,
                        evidence_identity=_evidence_to_panel_identity(evidence),
                        trust_state=(
                            record.trust_state.value if trust_state_raw is not None else None
                        ),
                        allow_privileged_trust=(
                            clean_actor in {ActorKind.VERIFIER, ActorKind.HUMAN}
                        ),
                    )
                mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        surface_id=record.surface_id,
                        status="applied",
                        badged=record.badged,
                        visibility=record.intent.visibility.value,
                        trust_state=record.trust_state.value,
                        stale=record.stale,
                        detail="updated",
                        affected_surface_ids=(record.surface_id,),
                    )
                )

            elif op.op is SurfaceOpKind.SNAPSHOT:
                sid = str(op.surface_id or "")
                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            surface_id=sid,
                            status="dry_run",
                            dry_run=True,
                            detail="would_snapshot_surface",
                            affected_surface_ids=(sid,),
                        )
                    )
                    continue

                record = self.store.get_surface(sid)
                snap_entry: dict[str, Any] = {
                    "surface": record.to_dict(),
                }
                if self.panel_manager is not None and self._panel_exists(sid):
                    snap_entry["panel_snapshot"] = self.panel_manager.snapshot(
                        sid, include_png=bool(payload.get("include_png", True))
                    )
                snapshots[sid] = snap_entry
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        surface_id=sid,
                        status="applied",
                        badged=record.badged,
                        visibility=record.intent.visibility.value,
                        trust_state=record.trust_state.value,
                        stale=record.stale,
                        detail="snapshotted",
                        affected_surface_ids=(sid,),
                    )
                )

            elif op.op is SurfaceOpKind.RETIRE:
                sid = str(op.surface_id or "")
                reason = str(payload["reason"]) if payload.get("reason") is not None else None
                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            surface_id=sid,
                            status="dry_run",
                            dry_run=True,
                            detail="would_retire_surface",
                            affected_surface_ids=(sid,),
                        )
                    )
                    continue

                record = self.store.retire_surface(sid, reason=reason)
                if self.panel_manager is not None and self._panel_exists(sid):
                    self.panel_manager.retire(sid)
                mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        surface_id=record.surface_id,
                        status="applied",
                        visibility=record.intent.visibility.value,
                        trust_state=record.trust_state.value,
                        stale=record.stale,
                        detail="retired",
                        affected_surface_ids=(record.surface_id,),
                    )
                )

            elif op.op is SurfaceOpKind.APPLY_SCENE:
                scene_name = str(op.scene_name or "")
                scene_spec = self._resolve_scene(scene_name, plan_scenes=plan.scenes)
                if effective_dry_run:
                    applied.append(
                        AppliedSurfaceOp(
                            op=op.op,
                            scene_name=scene_name,
                            status="dry_run",
                            dry_run=True,
                            detail="would_apply_scene",
                            affected_surface_ids=scene_spec.owned_surface_ids,
                        )
                    )
                    continue

                scene_res = self.store.apply_scene(
                    scene_spec,
                    user_typing=op_typing,
                    host_id=payload.get("host_id") or payload.get("active_host"),
                )
                self._mirror_scene_to_panels(scene_res)
                mutated = True
                applied.append(
                    AppliedSurfaceOp(
                        op=op.op,
                        scene_name=scene_name,
                        status="applied",
                        badged=bool(scene_res.badged),
                        detail="scene_applied",
                        affected_surface_ids=scene_res.shown + scene_res.badged + scene_res.hidden_warm,
                    )
                )

        host_sync: dict[str, HostSyncResult] = {}
        if not effective_dry_run and mutated and self.auto_sync and self.multiplexer.adapters:
            host_sync = self.multiplexer.sync_all()

        graph_snap = self.store.redacted_snapshot()
        return RuntimeDispatchResult(
            event_name=plan.event.name if plan.event is not None else "plan.apply",
            dry_run=effective_dry_run,
            user_typing=bool(user_typing),
            actor_kind=clean_actor.value,
            plan=plan,
            applied_ops=tuple(applied),
            snapshots=snapshots,
            host_sync=host_sync,
            refusals=plan.refusals,
            graph_revision=int(graph_snap.get("revision", 0)),
        )

    def dispatch_event(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        *,
        dry_run: bool = False,
        user_typing: bool = False,
        actor_kind: ActorKind | str = ActorKind.LUA_HOOK,
        now_ms: int | None = None,
        raise_on_policy_error: bool = True,
    ) -> RuntimeDispatchResult:
        """Dispatch a local or canonical event through Lua hooks -> SurfaceGraph -> HostAdapters."""
        state = self._build_lua_state_context()
        plan = self.orchestrator.dispatch_event(
            event_type,
            payload,
            dry_run=dry_run,
            state=state,
            now_ms=now_ms,
            raise_on_policy_error=raise_on_policy_error,
        )
        return self.apply_lua_plan(
            plan,
            actor_kind=actor_kind,
            user_typing=user_typing,
            dry_run=dry_run,
        )

    def dispatch_mcp_event(
        self,
        server: str,
        event_name: str,
        payload: Mapping[str, Any] | None = None,
        *,
        event_id: str | None = None,
        subscription_id: str | None = None,
        cursor: str | None = None,
        dry_run: bool = False,
        user_typing: bool = False,
        actor_kind: ActorKind | str = ActorKind.LUA_HOOK,
        now_ms: int | None = None,
        raise_on_policy_error: bool = True,
    ) -> RuntimeDispatchResult:
        """Bridge a SEP-3415 ``mcp:<server>/<event_name>`` event into Lua -> SurfaceGraph -> HostAdapters."""
        state = self._build_lua_state_context()
        plan = self.orchestrator.route_mcp_event(
            server,
            event_name,
            payload,
            event_id=event_id,
            subscription_id=subscription_id,
            cursor=cursor,
            dry_run=dry_run,
            state=state,
            now_ms=now_ms,
            raise_on_policy_error=raise_on_policy_error,
        )
        return self.apply_lua_plan(
            plan,
            actor_kind=actor_kind,
            user_typing=user_typing,
            dry_run=dry_run,
        )

    def dispatch_rex_event(
        self,
        rex_event: Any,
        *,
        dry_run: bool = False,
        user_typing: bool = False,
        actor_kind: ActorKind | str = ActorKind.LUA_HOOK,
        now_ms: int | None = None,
        raise_on_policy_error: bool = True,
    ) -> RuntimeDispatchResult:
        """Bridge a ``RexEvent`` or ``McpEvent`` directly into Lua -> SurfaceGraph -> HostAdapters."""
        state = self._build_lua_state_context()
        plan = self.orchestrator.route_rex_event(
            rex_event,
            dry_run=dry_run,
            state=state,
            now_ms=now_ms,
            raise_on_policy_error=raise_on_policy_error,
        )
        return self.apply_lua_plan(
            plan,
            actor_kind=actor_kind,
            user_typing=user_typing,
            dry_run=dry_run,
        )

    def dispatch_keybind(
        self,
        keys: str,
        *,
        mode: str | None = None,
        dry_run: bool = False,
        user_typing: bool = False,
        actor_kind: ActorKind | str = ActorKind.LUA_HOOK,
        now_ms: int | None = None,
    ) -> RuntimeDispatchResult:
        """Trigger a registered portable Lua keybind and apply its resulting ops."""
        state = self._build_lua_state_context()
        plan = self.orchestrator.dispatch_keybind(
            keys,
            mode=mode,
            dry_run=dry_run,
            state=state,
            now_ms=now_ms,
        )
        return self.apply_lua_plan(
            plan,
            actor_kind=actor_kind,
            user_typing=user_typing,
            dry_run=dry_run,
        )

    def export_mac_pill_snapshot(
        self,
        out_path: str | Path | None = None,
        *,
        sync_first: bool = True,
    ) -> dict[str, Any]:
        """Emit ``MacPillHostAdapter``'s ``synth.mac-pill-surfaces.v1`` JSON (and optional ``0o600`` file)."""
        pill_adapter: MacPillHostAdapter | None = None
        for adapter in self.multiplexer.adapters.values():
            if isinstance(adapter, MacPillHostAdapter):
                pill_adapter = adapter
                break
        if pill_adapter is None:
            pill_adapter = MacPillHostAdapter()
            sync_first = True
        if sync_first:
            pill_adapter.sync(self.store.redacted_snapshot())
        projection = copy.deepcopy(pill_adapter.last_projection)
        if self.panel_manager is not None:
            windows = projection.get("windows")
            if isinstance(windows, list):
                for win in windows:
                    if not isinstance(win, dict):
                        continue
                    content = win.get("content")
                    sid = str(win.get("surface_id") or "")
                    if (
                        not sid
                        or not isinstance(content, dict)
                        or content.get("kind") != SurfaceKind.RUNE_APP.value
                        or content.get("shm_path")
                    ):
                        continue
                    if self._panel_exists(sid):
                        live_panel = self.panel_manager.poll_panel(sid)
                        live_shm = live_panel.get("shm_path")
                        if isinstance(live_shm, str) and live_shm.strip():
                            content["shm_path"] = live_shm.strip()
        if out_path is not None:
            _atomic_write_json_0600(Path(out_path), projection)
        return projection

    def _sync_daemon_stale_state(
        self,
        surface_id: str,
        *,
        stalled_at_seq: int | None,
    ) -> bool:
        """Apply or clear daemon ``stalled_at_seq`` staleness on one live ``SurfaceRecord``."""
        with self.store._locked(write=True):
            surfaces, scenes, revision = self.store._load_state_unlocked()
            record = surfaces.get(surface_id)
            if record is None or not record.is_live:
                return False
            if stalled_at_seq is not None:
                reason = f"daemon_stalled_at_seq:{stalled_at_seq}"
                downgraded_trust = (
                    TrustState.COMPILED_ONLY
                    if record.trust_state in _DAEMON_PRIVILEGED_TRUST_STATES
                    else record.trust_state
                )
                if (
                    record.stale
                    and record.invalidated_reason == reason
                    and record.trust_state is downgraded_trust
                    and not record.approved_targets
                ):
                    return False
                surfaces[surface_id] = replace(
                    record,
                    stale=True,
                    invalidated_reason=reason,
                    trust_state=downgraded_trust,
                    approved_targets=(),
                    version=record.version + 1,
                    updated_at=_runtime_utc_now(),
                )
                self.store._save_state_unlocked(surfaces, scenes, revision + 1)
                return True
            if (
                record.stale
                and isinstance(record.invalidated_reason, str)
                and record.invalidated_reason.startswith("daemon_stalled_at_seq:")
            ):
                surfaces[surface_id] = replace(
                    record,
                    stale=False,
                    invalidated_reason=None,
                    version=record.version + 1,
                    updated_at=_runtime_utc_now(),
                )
                self.store._save_state_unlocked(surfaces, scenes, revision + 1)
                return True
            return False

    def sync_from_daemon_sqlite(
        self,
        db_path: str | Path,
        run_id: str,
        *,
        export_mac_pill_path: str | Path | None = None,
        preserve_user_actions: bool = False,
    ) -> DaemonPanelSyncResult:
        """Project live Rust ``side_panels_v1`` rows from daemon SQLite (strictly ``mode=ro``) into ``SurfaceRuntime``.

        Reconciles mounted/revised/hidden/stalled panels into ``SurfaceGraphStore``, retires
        panels removed from ``side_panels_v1``, runs matching ``LuaSurfaceOrchestrator`` hooks,
        syncs attached ``HostAdapter``s, and optionally exports atomic ``0o600``
        ``synth.mac-pill-surfaces.v1`` JSON to ``export_mac_pill_path``.
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise SurfaceValidationError(
                "invalid_run_id", "validation", "run_id must be a non-empty string."
            )
        clean_run_id = run_id.strip()
        resolved_db_path = Path(db_path)
        daemon_rows = _read_daemon_side_panels_ro(resolved_db_path, clean_run_id)

        parsed_rows: list[dict[str, Any]] = []
        daemon_panel_ids: set[str] = set()
        for panel_id, owner_role, source, view_spec_raw, stalled_at_seq in daemon_rows:
            try:
                spec = json.loads(view_spec_raw)
            except ValueError as exc:
                raise SurfaceStorageError(
                    "daemon_view_spec_corrupt",
                    "storage",
                    f"Corrupt view_spec JSON for panel {panel_id!r}: {exc}",
                ) from exc
            if not isinstance(spec, Mapping):
                raise SurfaceStorageError(
                    "daemon_view_spec_corrupt",
                    "storage",
                    f"view_spec for panel {panel_id!r} must be a JSON object.",
                )

            kind: SurfaceKind = _normalize_enum(spec.get("kind") or "glyph", SurfaceKind, "kind")
            visibility: SurfaceVisibility = _normalize_enum(
                spec.get("visibility") or "visible", SurfaceVisibility, "visibility"
            )
            raw_placement = spec.get("placement")
            placement = (
                str(raw_placement).strip()
                if isinstance(raw_placement, str) and raw_placement.strip()
                else None
            )
            anchor, role = _map_placement(placement)
            focus_flag = bool(spec.get("focus", False))
            focus_policy = FocusPolicy.REQUEST if focus_flag else FocusPolicy.NEVER_STEAL
            intent = SurfaceIntent(
                visibility=visibility,
                role=role or SurfaceRole.POPUP,
                anchor=anchor or "beside_pill",
                focus_policy=focus_policy,
            )

            raw_trust = spec.get("trust_state") or TrustState.COMPILED_ONLY.value
            trust_state: TrustState = _normalize_enum(raw_trust, TrustState, "trust_state")

            raw_target_path = spec.get("target_path")
            target_path = (
                str(raw_target_path).strip()
                if isinstance(raw_target_path, str) and raw_target_path.strip()
                else None
            )
            raw_target_sha = spec.get("target_sha256")
            target_sha256 = (
                str(raw_target_sha).strip().lower()
                if isinstance(raw_target_sha, str) and raw_target_sha.strip()
                else None
            )

            targets: tuple[TargetDigest, ...] = ()
            if target_path is not None and target_sha256 is not None:
                targets = (TargetDigest(path=target_path, sha256=target_sha256),)

            evidence = SurfaceEvidence(
                run_id=clean_run_id,
                cursor=str(stalled_at_seq) if stalled_at_seq is not None else None,
                targets=targets,
                source_label=source,
            )

            effective_trust = trust_state
            effective_actor = ActorKind.SYSTEM
            effective_digests: tuple[TargetDigest, ...] | None = None
            if trust_state is TrustState.SEMANTICALLY_VERIFIED:
                if stalled_at_seq is not None:
                    effective_trust = TrustState.COMPILED_ONLY
                else:
                    effective_actor = ActorKind.VERIFIER
                    effective_digests = targets or None
            elif trust_state is TrustState.HUMAN_APPROVED:
                if stalled_at_seq is None and targets:
                    effective_actor = ActorKind.HUMAN
                    effective_digests = targets
                else:
                    effective_trust = TrustState.COMPILED_ONLY

            view_name = str(spec.get("view") or "").strip()
            comparison = spec.get("comparison")
            title: str
            if (
                isinstance(comparison, Mapping)
                and isinstance(comparison.get("title"), str)
                and comparison["title"].strip()
            ):
                title = comparison["title"].strip()
            elif isinstance(spec.get("title"), str) and spec["title"].strip():
                title = spec["title"].strip()
            elif view_name:
                title = f"{source}:{view_name}"
            else:
                title = panel_id

            row_payload: dict[str, Any] = {
                "managed_by": "daemon_sqlite",
                "daemon_run_id": clean_run_id,
                "source": source,
                "view": view_name,
                "stale_after_ms": spec.get("stale_after_ms"),
                "slot": spec.get("slot"),
                "placement": placement,
                "focus": focus_flag,
                "stalled_at_seq": stalled_at_seq,
                "target_path": target_path,
                "target_sha256": target_sha256,
            }
            if isinstance(comparison, Mapping):
                row_payload["comparison"] = dict(comparison)
            if preserve_user_actions:
                source_record = [owner_role, source, view_spec_raw, stalled_at_seq]
                row_payload["mount_sha256"] = hashlib.sha256(
                    json.dumps(source_record, separators=(",", ":")).encode()
                ).hexdigest()

            daemon_panel_ids.add(panel_id)
            parsed_rows.append(
                {
                    "panel_id": panel_id,
                    "owner_role": owner_role,
                    "source": source,
                    "title": title,
                    "kind": kind,
                    "intent": intent,
                    "placement": placement,
                    "trust_state": effective_trust,
                    "actor_kind": effective_actor,
                    "target_digests": effective_digests,
                    "evidence": evidence,
                    "payload": row_payload,
                    "stalled_at_seq": stalled_at_seq,
                }
            )

        # An evidence reference can be shared by a daemon panel and a plugin.
        # Only the owner of a mount can remove it when its source row disappears.
        retired_ids: list[str] = []
        for existing in self.store.list_surfaces(include_retired=False):
            owned_by_run = (
                existing.payload.get("managed_by") == "daemon_sqlite"
                and existing.payload.get("daemon_run_id") == clean_run_id
            )
            if owned_by_run and existing.surface_id not in daemon_panel_ids:
                self.store.retire_surface(existing.surface_id, reason="daemon_panel_removed")
                if self.panel_manager is not None and self._panel_exists(existing.surface_id):
                    self.panel_manager.retire(existing.surface_id)
                retired_ids.append(existing.surface_id)

        # 2. Register or update every active row from `side_panels_v1`.
        existing_all = {
            rec.surface_id: rec for rec in self.store.list_surfaces(include_retired=True)
        }
        registered_ids: list[str] = []
        updated_ids: list[str] = []
        unchanged_ids: list[str] = []
        stalled_ids: list[str] = []
        newly_stalled_ids: list[str] = []

        for row in parsed_rows:
            pid = row["panel_id"]
            existing_rec = existing_all.get(pid)
            was_stale = bool(existing_rec.stale) if existing_rec is not None else False
            reconciled_rec: SurfaceRecord

            # Re-reading a mount must not undo a Hide, Focus or Retire. A removed
            # and later re-created mount is a new panel even if the bytes match.
            if (preserve_user_actions and existing_rec is not None
                    and existing_rec.payload.get("daemon_run_id") == clean_run_id
                    and existing_rec.payload.get("mount_sha256") == row["payload"]["mount_sha256"]
                    and "retired:daemon_panel_removed" not in existing_rec.diagnostics):
                unchanged_ids.append(pid)
                if was_stale:
                    stalled_ids.append(pid)
                continue

            if existing_rec is None or not existing_rec.is_live:
                reconciled_rec = self.store.register_surface(
                    surface_id=pid,
                    title=row["title"],
                    kind=row["kind"],
                    owner_role=row["owner_role"],
                    intent=row["intent"],
                    trust_state=row["trust_state"],
                    evidence=row["evidence"],
                    payload=row["payload"],
                    actor_kind=row["actor_kind"],
                    target_digests=row["target_digests"],
                    replace_retired=True,
                )
                registered_ids.append(pid)
            elif existing_rec.kind is not row["kind"]:
                self.store.retire_surface(pid, reason="daemon_panel_kind_changed")
                reconciled_rec = self.store.register_surface(
                    surface_id=pid,
                    title=row["title"],
                    kind=row["kind"],
                    owner_role=row["owner_role"],
                    intent=row["intent"],
                    trust_state=row["trust_state"],
                    evidence=row["evidence"],
                    payload=row["payload"],
                    actor_kind=row["actor_kind"],
                    target_digests=row["target_digests"],
                    replace_retired=True,
                )
                updated_ids.append(pid)
            else:
                needs_update = (
                    existing_rec.title != row["title"]
                    or existing_rec.intent != row["intent"]
                    or existing_rec.trust_state is not row["trust_state"]
                    or existing_rec.evidence != row["evidence"]
                    or existing_rec.to_dict()["payload"] != row["payload"]
                )
                if needs_update:
                    reconciled_rec = self.store.update_surface(
                        pid,
                        title=row["title"],
                        payload=row["payload"],
                        evidence=row["evidence"],
                        trust_state=row["trust_state"],
                        intent=row["intent"],
                        actor_kind=row["actor_kind"],
                        target_digests=row["target_digests"],
                    )
                    updated_ids.append(pid)
                else:
                    reconciled_rec = existing_rec
                    unchanged_ids.append(pid)

            stale_changed = self._sync_daemon_stale_state(
                pid, stalled_at_seq=row["stalled_at_seq"]
            )
            if stale_changed:
                reconciled_rec = self.store.get_surface(pid)
                if pid in unchanged_ids:
                    unchanged_ids.remove(pid)
                    updated_ids.append(pid)
            if row["stalled_at_seq"] is not None:
                stalled_ids.append(pid)
                if not was_stale:
                    newly_stalled_ids.append(pid)

            if self.panel_manager is not None and self._panel_exists(pid):
                self._sync_panel_visibility(
                    reconciled_rec, requested_placement=row["placement"]
                )

        # 3. Run any matching `LuaSurfaceOrchestrator` hooks.
        lua_results: list[RuntimeDispatchResult] = []
        if self.orchestrator.hooks:
            hook_events: list[tuple[str, dict[str, Any]]] = []
            rows_by_id = {row["panel_id"]: row for row in parsed_rows}
            for pid in registered_ids:
                row = rows_by_id[pid]
                hook_events.append(
                    (
                        "panel.mounted",
                        {
                            "run_id": clean_run_id,
                            "panel_id": pid,
                            "source": row["source"],
                            "kind": row["kind"].value,
                            "visibility": row["intent"].visibility.value,
                            "stale": row["stalled_at_seq"] is not None,
                        },
                    )
                )
            for pid in newly_stalled_ids:
                row = rows_by_id[pid]
                hook_events.append(
                    (
                        "panel.stale",
                        {
                            "run_id": clean_run_id,
                            "panel_id": pid,
                            "source": row["source"],
                            "stalled_at_seq": row["stalled_at_seq"],
                        },
                    )
                )
            for pid in updated_ids:
                row = rows_by_id[pid]
                hook_events.append(
                    (
                        "panel.updated",
                        {
                            "run_id": clean_run_id,
                            "panel_id": pid,
                            "source": row["source"],
                            "visibility": row["intent"].visibility.value,
                            "stale": row["stalled_at_seq"] is not None,
                        },
                    )
                )
            for pid in retired_ids:
                hook_events.append(
                    (
                        "panel.retired",
                        {
                            "run_id": clean_run_id,
                            "panel_id": pid,
                        },
                    )
                )
            hook_events.append(
                (
                    "daemon.panels.synced",
                    {
                        "run_id": clean_run_id,
                        "panel_ids": [row["panel_id"] for row in parsed_rows],
                        "registered": list(registered_ids),
                        "updated": list(updated_ids),
                        "retired": list(retired_ids),
                        "stalled": list(stalled_ids),
                    },
                )
            )
            for ev_name, ev_payload in hook_events:
                dispatch_res = self.dispatch_event(ev_name, ev_payload)
                matched = bool(
                    dispatch_res.applied_ops
                    or (
                        dispatch_res.plan is not None
                        and dispatch_res.plan.trace is not None
                        and bool(dispatch_res.plan.trace.evaluations)
                    )
                )
                if matched:
                    lua_results.append(dispatch_res)

        # 4. Sync attached host adapters and optionally export atomic `0o600` Mac Pill snapshot.
        host_sync: dict[str, HostSyncResult] = {}
        if self.multiplexer.adapters:
            host_sync = self.multiplexer.sync_all()

        mac_pill_projection: dict[str, Any] | None = None
        export_path_str: str | None = None
        if export_mac_pill_path is not None:
            export_dest = Path(export_mac_pill_path)
            mac_pill_projection = self.export_mac_pill_snapshot(export_dest, sync_first=True)
            export_path_str = str(export_dest)

        graph_snap = self.store.redacted_snapshot()
        return DaemonPanelSyncResult(
            run_id=clean_run_id,
            db_path=str(resolved_db_path),
            panel_ids=tuple(row["panel_id"] for row in parsed_rows),
            registered_ids=tuple(registered_ids),
            updated_ids=tuple(updated_ids),
            unchanged_ids=tuple(unchanged_ids),
            retired_ids=tuple(retired_ids),
            stalled_ids=tuple(stalled_ids),
            lua_results=tuple(lua_results),
            host_sync=host_sync,
            mac_pill_projection=mac_pill_projection,
            export_mac_pill_path=export_path_str,
            graph_revision=int(graph_snap.get("revision", 0)),
        )

    def consume_mac_pill_actions(
        self,
        actions_jsonl_path: str | Path,
        *,
        cursor_path: str | Path | None = None,
        export_mac_pill_path: str | Path | None = None,
    ) -> MacPillActionConsumeResult:
        """Safely consume ``SideAngel`` user actions from ``mac_pill_panel_actions.jsonl`` with exact-once cursor.

        Opens ``actions_jsonl_path`` with ``O_NOFOLLOW`` (refusing symlinks and non-regular files),
        applies ``hide``, ``show``, ``retire``, ``restart``, ``focus``, ``view_intent`` and ``block_call`` records
        to ``SurfaceGraphStore`` and ``SupervisedPanelManager``, persists a durable ``0o600`` cursor
        offset, re-syncs attached adapters, and returns a strictly secret-redacted summary.
        """
        actions_path = Path(actions_jsonl_path)
        effective_cursor_path = (
            Path(cursor_path)
            if cursor_path is not None
            else _actions_cursor_sidecar_path(self.store.path)
        )
        cursor_key = str(actions_path.expanduser().resolve(strict=False))
        cursor_map = _load_actions_cursor_map(effective_cursor_path)
        prior_entry = cursor_map.get(cursor_key, {})
        prior_offset = int(prior_entry.get("offset", 0))
        prior_inode = int(prior_entry.get("inode", 0))

        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(os.fspath(actions_path), open_flags)
        except FileNotFoundError:
            snap = self.store.redacted_snapshot()
            return MacPillActionConsumeResult(
                actions_path=str(actions_path),
                previous_offset=prior_offset,
                new_offset=prior_offset,
                graph_revision=int(snap.get("revision", 0)),
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SurfaceStorageError(
                    "actions_symlink_refused",
                    "storage",
                    f"Actions JSONL path must not be a symlink: {actions_path}",
                ) from exc
            raise SurfaceStorageError(
                "actions_unreadable",
                "storage",
                f"Unable to open actions JSONL {actions_path}: {exc}",
            ) from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise SurfaceStorageError(
                    "actions_not_regular",
                    "storage",
                    f"Actions JSONL path must be a regular file: {actions_path}",
                )
            inode = int(st.st_ino)
            file_size = int(st.st_size)
            start_offset = prior_offset
            if (prior_inode and prior_inode != inode) or start_offset > file_size:
                start_offset = 0
            os.lseek(fd, start_offset, os.SEEK_SET)
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                raw_chunk = stream.read(_MAX_ACTIONS_BATCH_BYTES)
        finally:
            if fd >= 0:
                os.close(fd)

        if not raw_chunk:
            cursor_map[cursor_key] = {
                "offset": start_offset,
                "inode": inode,
                "size": file_size,
            }
            _save_actions_cursor_map(effective_cursor_path, cursor_map)
            snap = self.store.redacted_snapshot()
            return MacPillActionConsumeResult(
                actions_path=str(actions_path),
                previous_offset=start_offset,
                new_offset=start_offset,
                graph_revision=int(snap.get("revision", 0)),
            )

        # Split lines while preserving exact byte offsets; leave an incomplete trailing
        # partial JSON line unconsumed so concurrent writers are never split mid-write.
        entries_to_process: list[tuple[dict[str, Any] | None, str | None]] = []
        consumed_bytes = 0
        pos = 0
        total_len = len(raw_chunk)
        while pos < total_len:
            nl = raw_chunk.find(b"\n", pos)
            has_newline = nl != -1
            end = (nl + 1) if has_newline else total_len
            line_bytes = raw_chunk[pos:end]
            stripped = line_bytes.strip()
            if not stripped:
                consumed_bytes = end
                pos = end
                continue
            try:
                decoded = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                if not has_newline:
                    # Unterminated partial line at EOF: keep cursor before it.
                    break
                entries_to_process.append((None, f"invalid_json:{exc}"))
                consumed_bytes = end
                pos = end
                continue
            if not isinstance(decoded, Mapping):
                entries_to_process.append((None, "action_entry_must_be_object"))
            else:
                entries_to_process.append((dict(decoded), None))
            consumed_bytes = end
            pos = end

        new_offset = start_offset + consumed_bytes
        results: list[dict[str, Any]] = []
        applied_count = 0
        skipped_count = 0
        error_count = 0
        mutated = False

        for raw_entry, parse_error in entries_to_process:
            if parse_error is not None or raw_entry is None:
                safe_err, _ = redact_surface_text(parse_error or "invalid_entry")
                results.append(
                    {
                        "action": None,
                        "surface_id": None,
                        "status": "error",
                        "visibility": None,
                        "detail": safe_err,
                    }
                )
                error_count += 1
                continue

            action_name = str(
                raw_entry.get("action") or raw_entry.get("op") or raw_entry.get("type") or ""
            ).strip().lower()
            sid_raw = (
                raw_entry.get("surface_id")
                or raw_entry.get("panel_id")
                or raw_entry.get("id")
                or ""
            )
            sid = str(sid_raw).strip()
            if action_name not in _SUPPORTED_MAC_PILL_ACTIONS:
                safe_action, _ = redact_surface_text(action_name)
                results.append(
                    {
                        "action": safe_action,
                        "surface_id": sid or None,
                        "status": "skipped",
                        "visibility": None,
                        "detail": "unsupported_action",
                    }
                )
                skipped_count += 1
                continue
            if not sid:
                results.append(
                    {
                        "action": action_name,
                        "surface_id": None,
                        "status": "error",
                        "visibility": None,
                        "detail": "missing_surface_id",
                    }
                )
                error_count += 1
                continue

            try:
                if action_name == "hide":
                    minimized = bool(raw_entry.get("minimized", False))
                    rec = self.store.hide_surface(sid, minimized=minimized)
                    if self.panel_manager is not None and self._panel_exists(sid):
                        self.panel_manager.hide(sid, minimized=minimized)
                    mutated = True
                    applied_count += 1
                    results.append(
                        {
                            "action": "hide",
                            "surface_id": sid,
                            "status": "applied",
                            "visibility": rec.intent.visibility.value,
                            "detail": "minimized" if minimized else "hidden_warm",
                        }
                    )

                elif action_name in {"show", "focus"}:
                    placement_val = raw_entry.get("placement")
                    anchor, role = _map_placement(
                        str(placement_val) if placement_val is not None else None,
                        anchor=raw_entry.get("anchor"),
                        role=raw_entry.get("role"),
                    )
                    bounds = _normalize_bounds(raw_entry.get("bounds"))
                    host_id = str(
                        raw_entry.get("host_id") or raw_entry.get("adapter_id") or "mac_pill"
                    )
                    is_focus = action_name == "focus"
                    rec = self.store.show_surface(
                        sid,
                        anchor=anchor,
                        role=role,
                        bounds=bounds,
                        focus_policy=FocusPolicy.REQUEST if is_focus else None,
                        user_typing=False if is_focus else bool(raw_entry.get("user_typing", False)),
                        host_id=host_id,
                    )
                    if self.panel_manager is not None and self._panel_exists(sid):
                        if is_focus:
                            self.panel_manager.show(
                                sid,
                                placement=_panel_placement_for_record(
                                    rec,
                                    requested_placement=(
                                        str(placement_val) if placement_val is not None else None
                                    ),
                                ),
                                focus=True,
                            )
                        else:
                            self._sync_panel_visibility(
                                rec,
                                requested_placement=(
                                    str(placement_val) if placement_val is not None else None
                                ),
                            )
                    mutated = True
                    applied_count += 1
                    results.append(
                        {
                            "action": action_name,
                            "surface_id": sid,
                            "status": "applied",
                            "visibility": rec.intent.visibility.value,
                            "detail": "focused"
                            if is_focus
                            else ("badged_while_typing" if rec.badged else "shown"),
                        }
                    )

                elif action_name == "retire":
                    raw_reason = raw_entry.get("reason")
                    reason_str = (
                        str(raw_reason).strip()
                        if isinstance(raw_reason, str) and raw_reason.strip()
                        else "mac_pill_user_retired"
                    )
                    rec = self.store.retire_surface(sid, reason=reason_str)
                    if self.panel_manager is not None and self._panel_exists(sid):
                        self.panel_manager.retire(sid)
                    mutated = True
                    applied_count += 1
                    results.append(
                        {
                            "action": "retire",
                            "surface_id": sid,
                            "status": "applied",
                            "visibility": rec.intent.visibility.value,
                            "detail": "retired",
                        }
                    )

                elif action_name == "restart":
                    restarted_panel = False
                    if self.panel_manager is not None and self._panel_exists(sid):
                        self.panel_manager.restart(sid)
                        restarted_panel = True
                    rec_opt: SurfaceRecord | None = None
                    try:
                        rec_opt = self.store.get_surface(sid)
                    except SurfaceNotFoundError:
                        rec_opt = None
                    if rec_opt is not None and rec_opt.is_live:
                        if restarted_panel:
                            self._sync_panel_visibility(rec_opt)
                        next_payload = dict(rec_opt.to_dict()["payload"])
                        next_payload["last_restarted_by"] = "mac_pill"
                        rec_opt = self.store.update_surface(sid, payload=next_payload)
                        mutated = True
                        applied_count += 1
                        results.append(
                            {
                                "action": "restart",
                                "surface_id": sid,
                                "status": "applied",
                                "visibility": rec_opt.intent.visibility.value,
                                "detail": "restarted" if restarted_panel else "restarted_graph_only",
                            }
                        )
                    elif restarted_panel:
                        mutated = True
                        applied_count += 1
                        results.append(
                            {
                                "action": "restart",
                                "surface_id": sid,
                                "status": "applied",
                                "visibility": None,
                                "detail": "restarted_panel_only",
                            }
                        )
                    else:
                        skipped_count += 1
                        results.append(
                            {
                                "action": "restart",
                                "surface_id": sid,
                                "status": "skipped",
                                "visibility": None,
                                "detail": "surface_not_found_or_retired",
                            }
                        )

                elif action_name == "view_intent":
                    intent_raw = (
                        raw_entry.get("view_intent")
                        or raw_entry.get("intent")
                        or raw_entry.get("payload")
                        or raw_entry.get("detail")
                        or {}
                    )
                    intent_map = (
                        dict(intent_raw)
                        if isinstance(intent_raw, Mapping)
                        else {"value": str(intent_raw)}
                    )
                    redacted_intent, _, _ = redact_surface_mapping(intent_map)
                    rec = self.store.get_surface(sid)
                    if not rec.is_live:
                        raise SurfaceValidationError(
                            "surface_retired",
                            "view_intent",
                            f"Cannot apply view_intent to retired surface {sid!r}.",
                        )
                    _check_content_intent(rec, intent_map)
                    next_payload = dict(rec.to_dict()["payload"])
                    next_payload["last_view_intent"] = redacted_intent
                    pinned_override: bool | None = None
                    if isinstance(intent_raw, str):
                        intent_token = intent_raw.strip().lower()
                        if intent_token == "dock":
                            pinned_override = True
                        elif intent_token == "float":
                            pinned_override = False
                    updated_rec = self.store.update_surface(
                        sid,
                        expected=rec,
                        payload=next_payload,
                        pinned=pinned_override,
                    )
                    if self.panel_manager is not None and self._panel_exists(sid):
                        channel = self.panel_manager.panel_channel(sid)
                        if channel is not None:
                            channel.send_state_update({"view_intent": redacted_intent})
                    if self.orchestrator.hooks:
                        self.dispatch_event(
                            "panel.view_intent",
                            {
                                "surface_id": sid,
                                "view_intent": redacted_intent,
                            },
                        )
                    mutated = True
                    applied_count += 1
                    results.append(
                        {
                            "action": "view_intent",
                            "surface_id": sid,
                            "status": "applied",
                            "visibility": updated_rec.intent.visibility.value,
                            "detail": "view_intent_applied",
                            "view_intent": redacted_intent,
                        }
                    )
                elif action_name == "block_call":
                    mutated = True  # A refusal is saved too, as this call's answer.
                    self.blocks.click(SurfaceId(sid), raw_entry.get("detail"))
                    applied_count += 1
                    results.append({"action": action_name, "surface_id": sid, "status": "applied",
                                    "visibility": None, "detail": "block_call_applied"})
                elif action_name == "pill":
                    # The detail is a place over other apps. Without one the pill stands in the app's window.
                    rec = self.store.keep_as_pill(sid, place_text(raw_entry.get("detail")))
                    if self.panel_manager is not None and self._panel_exists(sid):
                        self.panel_manager.hide(sid, minimized=True)
                    mutated = True
                    applied_count += 1
                    results.append({"action": action_name, "surface_id": sid, "status": "applied",
                                    "visibility": rec.intent.visibility.value, "detail": "pill"})
            except BlockRefused as refused:
                results.append({"action": action_name, "surface_id": sid, "status": "error",
                                "visibility": None, **refused.payload()})
                error_count += 1
            except (SurfaceGraphError, PanelNotFoundError, ValueError) as exc:
                safe_detail, _ = redact_surface_text(str(exc))
                results.append(
                    {
                        "action": action_name,
                        "surface_id": sid,
                        "status": "error",
                        "visibility": None,
                        "detail": safe_detail,
                    }
                )
                error_count += 1

        next_entry = {
            "offset": new_offset,
            "inode": inode,
            "size": file_size,
        }
        if prior_entry != next_entry:
            cursor_map[cursor_key] = next_entry
            _save_actions_cursor_map(effective_cursor_path, cursor_map)

        host_sync: dict[str, HostSyncResult] = {}
        if mutated and self.multiplexer.adapters:
            host_sync = self.multiplexer.sync_all()
        if export_mac_pill_path is not None:
            self.export_mac_pill_snapshot(export_mac_pill_path, sync_first=True)

        snap = self.store.redacted_snapshot()
        return MacPillActionConsumeResult(
            actions_path=str(actions_path),
            previous_offset=start_offset,
            new_offset=new_offset,
            consumed_count=len(entries_to_process),
            applied_count=applied_count,
            skipped_count=skipped_count,
            error_count=error_count,
            actions=tuple(results),
            host_sync=host_sync,
            graph_revision=int(snap.get("revision", 0)),
        )

    def invalidate_target_file(
        self,
        path: str | Path,
        new_sha256: str | None = None,
        *,
        reason: str | None = None,
        emit_lua_event: bool = True,
        dry_run: bool = False,
        user_typing: bool = False,
    ) -> TargetInvalidationResult:
        """Invalidate downstream surfaces in SurfaceGraphStore + SupervisedPanelManager, emit ``target.changed``, and re-sync hosts."""
        raw_path = str(path)
        effective_sha = new_sha256
        if effective_sha is None:
            file_candidate = Path(path)
            if not file_candidate.is_file():
                raise SurfaceValidationError(
                    "invalid_target_path",
                    "invalidation",
                    f"Target file {raw_path!r} does not exist and no new_sha256 was provided.",
                )
            effective_sha = compute_file_sha256(file_candidate)

        if dry_run:
            lua_res: RuntimeDispatchResult | None = None
            if emit_lua_event and self.orchestrator.hooks:
                lua_res = self.dispatch_event(
                    "target.changed",
                    {
                        "path": raw_path,
                        "new_sha256": effective_sha,
                        "reason": reason or "target_changed",
                        "invalidated_surfaces": [],
                        "invalidated_panels": [],
                    },
                    dry_run=True,
                    user_typing=user_typing,
                )
            return TargetInvalidationResult(
                path=raw_path,
                new_sha256=effective_sha,
                invalidated_surfaces=(),
                invalidated_panel_ids=(),
                lua_result=lua_res,
                host_sync={},
            )

        invalidated_by_id: dict[str, SurfaceRecord] = {}
        for rec in self.store.invalidate_target(raw_path, effective_sha, reason=reason):
            invalidated_by_id[rec.surface_id] = rec

        resolved_path = str(Path(path).expanduser().resolve(strict=False))
        if resolved_path != raw_path:
            for rec in self.store.invalidate_target(resolved_path, effective_sha, reason=reason):
                invalidated_by_id[rec.surface_id] = rec

        invalidated_panels: list[str] = []
        if self.panel_manager is not None:
            invalidated_panels = self.panel_manager.invalidate_target(
                path,
                new_sha256=effective_sha,
                reason=reason or "target_changed",
            )

        invalidated_records = tuple(
            invalidated_by_id[sid] for sid in sorted(invalidated_by_id)
        )

        lua_result: RuntimeDispatchResult | None = None
        if emit_lua_event and self.orchestrator.hooks:
            lua_result = self.dispatch_event(
                "target.changed",
                {
                    "path": raw_path,
                    "new_sha256": effective_sha,
                    "reason": reason or "target_changed",
                    "invalidated_surfaces": [rec.surface_id for rec in invalidated_records],
                    "invalidated_panels": list(invalidated_panels),
                },
                dry_run=False,
                user_typing=user_typing,
            )
            # Refresh records in case the Lua hook updated summaries/metadata.
            refreshed: list[SurfaceRecord] = []
            for rec in invalidated_records:
                try:
                    refreshed.append(self.store.get_surface(rec.surface_id))
                except SurfaceGraphError:
                    refreshed.append(rec)
            invalidated_records = tuple(refreshed)

        host_sync: dict[str, HostSyncResult] = {}
        if self.auto_sync and self.multiplexer.adapters:
            host_sync = self.multiplexer.sync_all()

        return TargetInvalidationResult(
            path=raw_path,
            new_sha256=effective_sha,
            invalidated_surfaces=invalidated_records,
            invalidated_panel_ids=tuple(invalidated_panels),
            lua_result=lua_result,
            host_sync=host_sync,
        )

    def capture_screenshot(
        self,
        surface_id: str | None = None,
        *,
        overview: bool = False,
        out_dir: str | Path | None = None,
        include_base64: bool = False,
        include_retired: bool = False,
        host_png_path: str | Path | None = None,
        screenshot_dir: str | Path | None = None,
        composite_header: bool = True,
        width: int | None = None,
        height: int | None = None,
        max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
    ) -> dict[str, Any]:
        """Capture a ``0o600`` secret-redacted PNG screenshot for one surface or a full overview grid.

        Bridges ``SurfaceGraphStore`` and any attached ``SupervisedPanelManager`` live state into
        ``capture_panel_screenshot`` / ``capture_multiplexer_overview_screenshot``.
        """
        state_dir = (
            Path(out_dir)
            if out_dir is not None
            else (
                self.panel_manager.state_dir
                if self.panel_manager is not None
                else self.store.path.parent
            )
        )
        use_overview = bool(overview) or surface_id is None or not str(surface_id).strip()

        if use_overview:
            panel_dicts: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for record in self.store.list_surfaces(include_retired=include_retired):
                live_panel: Mapping[str, Any] | None = None
                if self.panel_manager is not None and self._panel_exists(record.surface_id):
                    live_panel = self.panel_manager.poll_panel(record.surface_id)
                panel_dicts.append(_surface_record_to_panel_dict(record, panel_state=live_panel))
                seen_ids.add(record.surface_id)
            if self.panel_manager is not None:
                for panel in self.panel_manager.list_panels(include_retired=include_retired):
                    pid = str(panel.get("panel_id") or "")
                    if pid and pid not in seen_ids:
                        panel_dicts.append(dict(panel))
                        seen_ids.add(pid)
            shot = capture_multiplexer_overview_screenshot(
                state_dir,
                panel_dicts,
                width=DEFAULT_OVERVIEW_WIDTH if width is None else width,
                height=DEFAULT_OVERVIEW_HEIGHT if height is None else height,
                max_bytes=max_bytes,
            )
            receipt = shot.to_dict(include_base64=include_base64)
            receipt.update(
                {
                    "ok": True,
                    "overview": True,
                    "surface_id": None,
                    "panel_id": None,
                    "kind": "overview",
                    "visibility": "overview",
                    "status": "overview",
                    "trust_state": None,
                    "stale": bool(shot.status_summary.get("stale")),
                    "invalidated_reason": shot.status_summary.get("invalidated_reason"),
                    "invalidation_reason": shot.status_summary.get("invalidation_reason"),
                    "panel_count": len(panel_dicts),
                    "surface_count": len(panel_dicts),
                    "panels": list(shot.status_summary.get("panels") or []),
                    "surfaces": list(shot.status_summary.get("panels") or []),
                }
            )
            return receipt

        clean_id = str(surface_id).strip()
        record: SurfaceRecord | None = None
        try:
            record = self.store.get_surface(clean_id)
        except SurfaceNotFoundError:
            if self.panel_manager is None or not self._panel_exists(clean_id):
                raise

        live_panel_state: Mapping[str, Any] | None = None
        child_state: dict[str, Any] | None = None
        if self.panel_manager is not None and self._panel_exists(clean_id):
            live_panel_state = self.panel_manager.poll_panel(clean_id)
            if (
                live_panel_state.get("kind") == "rune_app"
                and live_panel_state.get("status") == "active"
            ):
                channel = self.panel_manager.panel_channel(clean_id)
                if channel is not None:
                    if channel.last_frame_seq == 0:
                        channel.wait_for_frame(min_seq=1, timeout=LIMITS.panel_read_seconds)
                    with channel._lock:
                        child_state = dict(channel.child_state)

        panel_dict = (
            _surface_record_to_panel_dict(record, panel_state=live_panel_state)
            if record is not None
            else dict(live_panel_state or {})
        )
        shot = capture_panel_screenshot(
            state_dir,
            panel_dict,
            child_state=child_state,
            host_png_path=host_png_path,
            screenshot_dir=screenshot_dir,
            composite_header=composite_header,
            width=DEFAULT_CARD_WIDTH if width is None else width,
            height=DEFAULT_CARD_HEIGHT if height is None else height,
            max_bytes=max_bytes,
        )
        receipt = shot.to_dict(include_base64=include_base64)
        receipt.update(
            {
                "ok": True,
                "overview": False,
                "surface_id": panel_dict["panel_id"],
                "panel_id": panel_dict["panel_id"],
                "title": shot.status_summary.get("title"),
                "kind": shot.status_summary.get("kind"),
                "owner_role": shot.status_summary.get("owner_role"),
                "visibility": shot.status_summary.get("visibility"),
                "status": shot.status_summary.get("status"),
                "trust_state": shot.status_summary.get("trust_state"),
                "stale": bool(shot.status_summary.get("stale")),
                "invalidated_reason": shot.status_summary.get("invalidated_reason"),
                "invalidation_reason": shot.status_summary.get("invalidation_reason"),
                "invalidated_targets": list(shot.status_summary.get("invalidated_targets") or []),
                "exit_code": shot.status_summary.get("exit_code"),
            }
        )
        return receipt


# ---------------------------------------------------------------------------
# Standalone Zero-Daemon `synth-code surfaces` CLI Support
# ---------------------------------------------------------------------------


def add_surfaces_cli_parser(parser: argparse.ArgumentParser) -> None:
    """Register standalone zero-daemon ``synth-code surfaces`` subcommands."""
    sub = parser.add_subparsers(dest="surfaces_action", required=True)

    p_list = sub.add_parser("list", help="List surfaces or emit host projection")
    p_list.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_list.add_argument("--host", dest="surfaces_host", choices=("mac-pill", "tui"), default=None, help="Project surfaces for a host adapter")
    p_list.add_argument("--include-retired", dest="surfaces_include_retired", action="store_true", help="Include retired surfaces")
    p_list.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_show = sub.add_parser("show", help="Show a surface in the store")
    p_show.add_argument("surface_id", help="Stable semantic surface identifier")
    p_show.add_argument("--placement", dest="surfaces_placement", default=None, help="Placement hint (beside_pill, floating, split, rex_layer)")
    p_show.add_argument("--host", dest="surfaces_active_host", default=None, help="Target host adapter identifier")
    p_show.add_argument("--user-typing", dest="surfaces_user_typing", action="store_true", help="Defer and badge chip while user is typing")
    p_show.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_show.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_hide = sub.add_parser("hide", help="Hide a surface warm without losing state")
    p_hide.add_argument("surface_id", help="Stable semantic surface identifier")
    p_hide.add_argument("--minimized", dest="surfaces_minimized", action="store_true", help="Mark visibility as minimized instead of hidden_warm")
    p_hide.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_hide.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_hide_all = sub.add_parser("hide-all", help="Hide all visible surfaces warm")
    p_hide_all.add_argument("--keep-pinned", dest="surfaces_keep_pinned", action="store_true", help="Keep pinned surfaces visible")
    p_hide_all.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_hide_all.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_scene = sub.add_parser("scene", help="Apply or roll back a named surface scene")
    p_scene.add_argument("scene_name", help="Named scene preset to apply or roll back")
    p_scene.add_argument("--lua", dest="surfaces_lua", type=Path, default=None, help="Optional Lua orchestration script declaring the scene")
    p_scene.add_argument("--show", dest="surfaces_scene_show", action="append", default=None, help="Surface ID to show (repeatable)")
    p_scene.add_argument("--warm-hidden", dest="surfaces_scene_hidden", action="append", default=None, help="Surface ID to keep warm-hidden (repeatable)")
    p_scene.add_argument("--rollback", dest="surfaces_scene_rollback", action="store_true", help="Roll back a previously applied scene checkpoint")
    p_scene.add_argument("--user-typing", dest="surfaces_user_typing", action="store_true", help="Defer and badge chips while user is typing")
    p_scene.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_scene.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_lua = sub.add_parser("lua-check", help="Validate Lua syntax and preview sandboxed dry-run")
    p_lua.add_argument("script", type=Path, help="Path to Lua orchestration script")
    p_lua.add_argument("--event", dest="surfaces_event", default=None, help="Event type to preview (local or mcp:<server>/<event>)")
    p_lua.add_argument("--payload", dest="surfaces_payload", default=None, help="JSON object payload for the preview event")
    p_lua.add_argument("--dry-run", dest="surfaces_dry_run", action="store_true", help="Run sandboxed dry-run preview without mutating state")
    p_lua.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Optional SurfaceGraph store for read-only preview context")
    p_lua.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_shot = sub.add_parser("screenshot", help="Capture a 0600 PNG status screenshot for one surface or all surfaces")
    p_shot.add_argument("surface_id", nargs="?", default=None, help="Surface ID to capture (omit or pass --overview for grid overview)")
    p_shot.add_argument("--overview", dest="surfaces_overview", action="store_true", help="Capture a multiplexer overview grid PNG of all surfaces")
    p_shot.add_argument("--out", dest="surfaces_out", type=Path, default=None, help="Destination file path (or directory) for the 0600 PNG screenshot")
    p_shot.add_argument("--include-retired", dest="surfaces_include_retired", action="store_true", help="Include retired surfaces in overview screenshots")
    p_shot.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_shot.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")


def _read_snapshot_if_present(
    store_path: Path,
    *,
    include_retired: bool = False,
) -> dict[str, Any]:
    """Read SurfaceGraph snapshot without creating files when the store does not yet exist."""
    try:
        info = os.lstat(store_path)
    except FileNotFoundError:
        return {
            "schema": SURFACE_GRAPH_SCHEMA,
            "revision": 0,
            "live_count": 0,
            "max_live_surfaces": SurfaceGraphStore(store_path).max_live_surfaces,
            "active_scenes": [],
            "surfaces": [],
        }
    if stat.S_ISLNK(info.st_mode):
        raise SurfaceStorageError(
            "store_symlink_refused", "storage", "Store path must not be a symlink."
        )
    return SurfaceGraphStore(store_path).redacted_snapshot(include_retired=include_retired)


def _format_surface_list_text(snapshot: Mapping[str, Any]) -> str:
    surfaces = snapshot.get("surfaces", ())
    if not surfaces:
        return "No active surfaces."
    lines = [
        f"{snapshot.get('live_count', 0)} of {snapshot.get('max_live_surfaces', 4)} surfaces open"
    ]
    for item in surfaces:
        badge = format_trust_badge(item["trust_state"], stale=bool(item.get("stale", False)))
        vis = item["intent"]["visibility"]
        lines.append("  " + " · ".join(filter(None, (
            item["surface_id"], item["title"], code_label(item["kind"]), code_label(vis),
            item.get("badged") and "New", item.get("active_host") and code_label(item["active_host"]), badge,
        ))))
    return "\n".join(lines)


def _format_mac_pill_text(projection: Mapping[str, Any]) -> str:
    chips = projection.get("chips", ())
    if not chips:
        return "No active surfaces for Mac Pill."
    lines = [f"Mac Pill Surfaces ({MAC_PILL_SURFACES_SCHEMA}, rev={projection.get('revision', 0)}):"]
    for chip in chips:
        lines.append(
            f"  {chip['dot']} {chip['surface_id']}: {chip['title']} [{chip['trust_badge']}]"
        )
    return "\n".join(lines)


def run_surfaces_cli(
    args: Mapping[str, Any],
    *,
    default_store_path: Path,
) -> tuple[str, int]:
    """Execute a standalone zero-daemon ``synth-code surfaces`` command and return ``(stdout, exit_code)``."""
    action = str(args["surfaces_action"])
    as_json = bool(args.get("surfaces_json", False))
    store_path = Path(args["surfaces_store"]) if args.get("surfaces_store") is not None else default_store_path

    if action == "list":
        include_retired = bool(args.get("surfaces_include_retired", False))
        snapshot = _read_snapshot_if_present(store_path, include_retired=include_retired)
        host = args.get("surfaces_host")
        if host == "mac-pill":
            pill = MacPillHostAdapter()
            pill.sync(snapshot)
            projection = pill.last_projection
            if as_json:
                return json.dumps(projection, indent=2, sort_keys=True), 0
            return _format_mac_pill_text(projection), 0
        if host == "tui":
            tui = TuiHostAdapter(ansi=False)
            sync_res = tui.sync(snapshot)
            if as_json:
                return json.dumps(sync_res.to_dict(), indent=2, sort_keys=True), 0
            rendered = str(sync_res.projection.get("rendered_frame") or "")
            return rendered if rendered else "No active surfaces.", 0
        if as_json:
            return json.dumps(snapshot, indent=2, sort_keys=True), 0
        return _format_surface_list_text(snapshot), 0

    if action == "show":
        surface_id = str(args["surface_id"])
        store = SurfaceGraphStore(store_path)
        anchor, role = _map_placement(args.get("surfaces_placement"))
        record = store.show_surface(
            surface_id,
            anchor=anchor,
            role=role,
            host_id=args.get("surfaces_active_host"),
            user_typing=bool(args.get("surfaces_user_typing", False)),
        )
        payload = {
            "ok": True,
            "action": "show",
            "surface": record.to_dict(),
        }
        if as_json:
            return json.dumps(payload, indent=2, sort_keys=True), 0
        status_word = "Badged" if record.badged else "Shown"
        return f"{status_word} surface '{record.surface_id}' · {code_label(record.intent.visibility.value)}", 0

    if action == "hide":
        surface_id = str(args["surface_id"])
        store = SurfaceGraphStore(store_path)
        record = store.hide_surface(
            surface_id,
            minimized=bool(args.get("surfaces_minimized", False)),
        )
        payload = {
            "ok": True,
            "action": "hide",
            "surface": record.to_dict(),
        }
        if as_json:
            return json.dumps(payload, indent=2, sort_keys=True), 0
        return f"Hidden surface '{record.surface_id}' · {code_label(record.intent.visibility.value)}", 0

    if action == "hide-all":
        keep_pinned = bool(args.get("surfaces_keep_pinned", False))
        snapshot = _read_snapshot_if_present(store_path)
        hidden_ids: list[str] = []
        if snapshot["surfaces"]:
            store = SurfaceGraphStore(store_path)
            for rec in store.list_surfaces():
                if rec.intent.visibility is SurfaceVisibility.VISIBLE and not (
                    keep_pinned and rec.intent.pinned
                ):
                    store.hide_surface(rec.surface_id)
                    hidden_ids.append(rec.surface_id)
        payload = {
            "ok": True,
            "action": "hide_all",
            "hidden_surface_ids": hidden_ids,
            "count": len(hidden_ids),
        }
        if as_json:
            return json.dumps(payload, indent=2, sort_keys=True), 0
        return f"Hidden {len(hidden_ids)} visible surface(s).", 0

    if action == "scene":
        scene_name = str(args["scene_name"])
        store = SurfaceGraphStore(store_path)
        runtime = SurfaceRuntime(store, auto_sync=False)
        if args.get("surfaces_scene_rollback"):
            rolled = runtime.restore_scene(scene_name, owned_only=True)
            payload = {
                "ok": True,
                "action": "scene_rollback",
                "result": rolled.to_dict(),
            }
            if as_json:
                return json.dumps(payload, indent=2, sort_keys=True), 0
            return f"Rolled back scene '{rolled.scene_name}' (restored {len(rolled.restored)} surface(s)).", 0

        lua_path: Path | None = args.get("surfaces_lua")
        if lua_path is not None:
            runtime.load_lua_script(lua_path, apply_registration_ops=False)

        explicit_show = tuple(args.get("surfaces_scene_show") or ())
        explicit_hidden = tuple(args.get("surfaces_scene_hidden") or ())
        if explicit_show or explicit_hidden:
            spec = SceneSpec(
                name=scene_name,
                show=explicit_show,
                warm_hidden=explicit_hidden,
                owned_only=True,
            )
            runtime.register_scene(spec)
        elif scene_name not in runtime.scenes and scene_name == "quiet":
            live_ids = tuple(rec.surface_id for rec in store.list_surfaces())
            spec = SceneSpec(name="quiet", show=(), warm_hidden=live_ids, owned_only=True)
            runtime.register_scene(spec, persist=False)
        else:
            spec = runtime._resolve_scene(scene_name)

        applied = runtime.apply_scene(
            spec,
            user_typing=bool(args.get("surfaces_user_typing", False)),
        )
        payload = {
            "ok": True,
            "action": "scene_apply",
            "result": applied.to_dict(),
        }
        if as_json:
            return json.dumps(payload, indent=2, sort_keys=True), 0
        msg = (
            f"Applied scene '{applied.scene_name}' "
            f"(shown={len(applied.shown)}, badged={len(applied.badged)}, hidden_warm={len(applied.hidden_warm)})."
        )
        return msg, 0

    if action == "lua-check":
        script_path = Path(args["script"])
        if not script_path.exists():
            raise SurfaceLuaError(
                f"Lua script file does not exist: {script_path}",
                code="missing_file",
                stage="syntax",
            )
        if script_path.is_symlink() or not script_path.is_file():
            raise SurfaceLuaError(
                f"Lua script path must be a regular file (symlinks refused): {script_path.name}",
                code="unsafe_script_path",
                stage="sandbox",
            )
        try:
            script_text = script_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise SurfaceLuaError(
                f"Lua script is not valid UTF-8: {script_path.name}",
                code="invalid_utf8",
                stage="syntax",
            ) from error
        except OSError as error:
            raise SurfaceLuaError(
                f"Unable to read Lua script {script_path.name}: {error.strerror or error}",
                code="unreadable_file",
                stage="syntax",
            ) from error
        script_src = LuaScriptSource(
            name=script_path.name,
            source=script_text,
            origin="pack",
            path=str(script_path),
        )
        syntax_res = verify_lua_syntax(script_src.source, source_name=script_src.name)
        orch = LuaSurfaceOrchestrator()
        reg_plan = orch.load_script(script_src)

        raw_payload_arg = args.get("surfaces_payload")
        event_payload: dict[str, Any] = {}
        if raw_payload_arg is not None:
            try:
                parsed_payload = json.loads(str(raw_payload_arg))
            except json.JSONDecodeError as exc:
                raise SurfaceValidationError(
                    "invalid_payload",
                    "validation",
                    f"--payload must be a valid JSON object: {exc}",
                ) from exc
            if not isinstance(parsed_payload, Mapping):
                raise SurfaceValidationError(
                    "invalid_payload",
                    "validation",
                    "--payload must decode to a JSON object.",
                )
            event_payload = dict(parsed_payload)

        preview_dict: dict[str, Any] | None = None
        event_type = args.get("surfaces_event")
        if event_type:
            state_ctx: dict[str, Any] = {}
            if args.get("surfaces_store") is not None:
                snap = _read_snapshot_if_present(Path(args["surfaces_store"]))
                state_ctx = {
                    "surfaces": {
                        s["surface_id"]: s
                        for s in snap.get("surfaces", ())
                        if isinstance(s, Mapping) and "surface_id" in s
                    },
                    "active_scenes": list(snap.get("active_scenes", ())),
                }
            ev_str = str(event_type).strip()
            if ev_str.startswith("mcp:") and "/" in ev_str.removeprefix("mcp:"):
                server, ev_name = ev_str.removeprefix("mcp:").split("/", 1)
                preview_plan = orch.route_mcp_event(
                    server,
                    ev_name,
                    event_payload,
                    dry_run=True,
                    state=state_ctx,
                )
            else:
                preview_plan = orch.dispatch_event(
                    ev_str,
                    event_payload,
                    dry_run=True,
                    state=state_ctx,
                )
            preview_dict = preview_plan.to_redacted_dict()

        result: dict[str, Any] = {
            "schema": SURFACE_LUA_CHECK_SCHEMA,
            "ok": True,
            "dry_run": True,
            "script": script_src.to_dict(),
            "syntax": syntax_res.to_dict(),
            "declarations": {
                "scenes": [s.to_dict() for s in reg_plan.scenes],
                "hooks": [h.to_dict() for h in reg_plan.hooks],
                "keybinds": [k.to_dict() for k in reg_plan.keybinds],
                "matches": [m.to_dict() for m in reg_plan.matches],
                "registration_ops": [op.to_redacted_dict() for op in reg_plan.ops],
            },
            "preview": preview_dict,
        }
        if as_json:
            return json.dumps(result, indent=2, sort_keys=True), 0
        summary = (
            f"Lua check OK: {script_src.name} "
            f"(scenes={len(reg_plan.scenes)}, hooks={len(reg_plan.hooks)}, "
            f"keybinds={len(reg_plan.keybinds)}, ops={len(reg_plan.ops)})"
        )
        if preview_dict is not None:
            summary += f"; preview event '{event_type}' emitted {len(preview_dict['ops'])} op(s) (dry-run)."
        return summary, 0

    if action == "screenshot":
        surface_id = args.get("surface_id")
        overview = bool(args.get("surfaces_overview", False))
        include_retired = bool(args.get("surfaces_include_retired", False))
        out_arg: Path | None = (
            Path(args["surfaces_out"]) if args.get("surfaces_out") is not None else None
        )
        use_overview = overview or surface_id is None or not str(surface_id).strip()

        # Refuse symlinked store paths without creating files on missing store.
        try:
            store_info = os.lstat(store_path)
        except FileNotFoundError:
            store_info = None
        if store_info is not None and stat.S_ISLNK(store_info.st_mode):
            raise SurfaceStorageError(
                "store_symlink_refused", "storage", "Store path must not be a symlink."
            )
        if store_info is None and not use_overview:
            raise SurfaceNotFoundError(str(surface_id).strip())

        out_is_file = False
        if out_arg is not None:
            try:
                out_info = os.lstat(out_arg)
            except FileNotFoundError:
                out_info = None
            if out_info is not None and stat.S_ISLNK(out_info.st_mode):
                raise SurfaceStorageError(
                    "screenshot_symlink_refused",
                    "storage",
                    f"Screenshot output path must not be a symlink: {out_arg}",
                )
            out_is_file = out_info is None or not stat.S_ISDIR(out_info.st_mode)

        def _capture_into(capture_dir: Path) -> dict[str, Any]:
            if store_info is None:
                shot = capture_multiplexer_overview_screenshot(capture_dir, [])
                receipt = shot.to_dict(include_base64=out_is_file)
                receipt.update(
                    {
                        "ok": True,
                        "overview": True,
                        "surface_id": None,
                        "panel_id": None,
                        "kind": "overview",
                        "visibility": "overview",
                        "status": "overview",
                        "trust_state": None,
                        "stale": False,
                        "invalidated_reason": None,
                        "invalidation_reason": None,
                        "panel_count": 0,
                        "surface_count": 0,
                        "panels": [],
                        "surfaces": [],
                    }
                )
                return receipt
            runtime = SurfaceRuntime(
                SurfaceGraphStore(store_path),
                auto_sync=False,
                persist_scenes=False,
            )
            return runtime.capture_screenshot(
                surface_id=None if use_overview else str(surface_id).strip(),
                overview=use_overview,
                out_dir=capture_dir,
                include_base64=out_is_file,
                include_retired=include_retired,
            )

        if out_arg is not None and out_is_file:
            with TemporaryDirectory(prefix="synth-surf-shot-") as tmp_dir:
                receipt = _capture_into(Path(tmp_dir))
                png_b64 = receipt.pop("base64_png")
                png_bytes = base64.b64decode(png_b64)
            _write_user_png_0600(out_arg, png_bytes)
            receipt["screenshot_path"] = str(out_arg)
            receipt["derived_local_descriptor"] = _describe_screenshot_png(
                out_arg.parent, out_arg.name
            )
        else:
            capture_root = out_arg if out_arg is not None else store_path.parent
            receipt = _capture_into(capture_root)

        if as_json:
            return json.dumps(receipt, indent=2, sort_keys=True), 0
        if receipt["overview"]:
            return (
                f"Picture of {receipt['panel_count']} surfaces" + (" · Out of date" if receipt["stale"] else "")
                + f" · {receipt['width']}×{receipt['height']}\n  {receipt['screenshot_path']}"
            ), 0
        return (
            f"Picture of '{receipt['surface_id']}' · {code_label(receipt['status'])} · {code_label(receipt['trust_state'])}"
            + (" · Out of date" if receipt["stale"] else "")
            + f" · {receipt['width']}×{receipt['height']}\n  {receipt['screenshot_path']}"
        ), 0

    raise SurfaceValidationError(
        "invalid_surfaces_action", "cli", f"Unsupported surfaces action: {action!r}."
    )
