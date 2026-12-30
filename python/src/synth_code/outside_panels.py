"""An outside agent's panels in the session's own surface graph.

The agent's panel server owns `panel_mux_state.json`. Each refresh copies from it, so the terminal, the Mac app
and `synth-code surfaces` draw the same record as every other panel. A person's hide or close stays until the
agent asks again. A panel leaves the graph when its server ends, however it ends.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Final

from . import panel_lease
from .limits import LIMITS
from .outside_panel_content import Content, content
from .panel_mux_runner import PanelRecord, read_panel_records
from .surface_graph import (
    ActorKind,
    FocusPolicy,
    SurfaceEvidence,
    SurfaceGraphError,
    SurfaceGraphStore,
    SurfaceIntent,
    SurfaceKind,
    SurfaceRecord,
    SurfaceRole,
    SurfaceVisibility,
    TargetDigest,
    TrustState,
    compute_file_sha256,
)

__all__ = ("STATE_FILE", "Screen", "panels_exist", "run_key", "run_state_dir", "screen", "surface_id", "sync")

STATE_FILE: Final = "panel_mux_state.json"
_MANAGED: Final = "outside_agent"
_LEFT: Final = "agent_panel_left"
_MISSING: Final = "target_missing"
# The person sees who made the panel. The agent's own word for its role is not a proof of anything.
_OWNER: Final = "outside-agent"
_WAITING: Final = frozenset({"awaiting_approval", "starting"})
_DRAWN: Final = frozenset({"active", "stale", "crashed"})
_ANCHORS: Final = {
    "beside_pill": (SurfaceRole.POPUP, "beside_pill"), "floating": (SurfaceRole.POPUP, "floating"),
    "rex_layer": (SurfaceRole.POPUP, "floating"), "split": (SurfaceRole.WORKSPACE_PANE, "right"),
}


class Screen(StrEnum):
    """What the person has of one panel now. The agent reads this word after each call."""

    VISIBLE = "visible"
    HIDDEN = "hidden"
    CLOSED = "closed_by_person"
    WAITING = "waiting_for_approval"
    NO_ROOM = "no_room"
    REFUSED = "refused"
    NONE = "not_drawn"


def run_key(run: str) -> str:
    return hashlib.sha256(run.encode("utf-8")).hexdigest()


def run_state_dir(state: Path, run: str) -> Path:
    """The folder of one run's outside agents."""
    return Path(state) / "side-agents-mcp" / run_key(run)


def surface_id(panel: str) -> str:
    """The prefix keeps an agent's panel apart from the panels of the runtime and of a research run."""
    named = f"agent-{panel}"
    fits = len(named) <= LIMITS.plugin_host_identity_chars_max
    return named if fits else f"agent-{hashlib.sha256(panel.encode()).hexdigest()}"


def panels_exist(state: Path, run: str) -> bool:
    return (run_state_dir(state, run) / STATE_FILE).is_file()


@dataclass(frozen=True, slots=True)
class _Made:
    """What the last refresh took from the agent's record, kept in the surface's payload."""

    registered: str
    asked: int

    @classmethod
    def of(cls, record: SurfaceRecord) -> _Made:
        return cls(str(record.payload["registered"]), int(record.payload["asked"]))


def _records(run_dir: Path) -> dict[str, PanelRecord]:
    """The panels that a person may see: their program was approved or they have none, and their server runs."""
    held = {}
    for record in read_panel_records(run_dir / STATE_FILE).values():
        if record.visibility != "retired" and record.status in _DRAWN and panel_lease.is_held(run_dir, record.server):
            held[surface_id(record.panel_id)] = record
    return held


def sync(store: SurfaceGraphStore, run_dir: Path, run: str) -> None:
    wanted = _records(run_dir)
    before = {record.surface_id: record for record in store.list_surfaces(include_retired=True)}
    for key, old in before.items():
        if old.is_live and _owned(old) and (key not in wanted or _Made.of(old).registered != wanted[key].created_at):
            store.retire_surface(key, reason=_LEFT)
            before[key] = store.get_surface(key)
    for key, record in wanted.items():
        old = before.get(key)
        if old is not None and not _owned(old):
            continue
        if old is not None and not old.is_live and _closed(old, record):
            continue
        try:
            _draw(store, key, old, record, run)
        except SurfaceGraphError:
            # One agent's bad value must not take the other panels away. `screen` tells that agent.
            continue


def _closed(old: SurfaceRecord, record: PanelRecord) -> bool:
    """The person closed this very panel. Only a new registration brings it back."""
    if not _owned(old) or f"retired:{_LEFT}" in old.diagnostics:
        return False
    if "registered" in old.payload:
        return old.payload["registered"] == record.created_at
    # Older compacted graphs kept the retirement time but no registration.
    # A later registration is new. Preserve a close when the dates are ambiguous.
    try:
        return datetime.fromisoformat(record.created_at) <= datetime.fromisoformat(old.updated_at)
    except (TypeError, ValueError):
        return True


def _draw(store: SurfaceGraphStore, key: str, old: SurfaceRecord | None, record: PanelRecord, run: str) -> None:
    fields = _fields(record, content(record), run)
    if old is None or not old.is_live:
        store.register_surface(
            surface_id=key, kind=SurfaceKind(record.kind), owner_role=_OWNER, intent=_intent(record),
            replace_retired=old is not None, **fields,
        )
    else:
        _update(store, old, record, fields)
    _mark_stale(store, key, record)


def _owned(record: SurfaceRecord) -> bool:
    return record.payload.get("managed_by") == _MANAGED


def _intent(record: PanelRecord) -> SurfaceIntent:
    role, anchor = _ANCHORS[record.placement]
    return SurfaceIntent(
        visibility=SurfaceVisibility(record.visibility), role=role, anchor=anchor,
        focus_policy=FocusPolicy.REQUEST if record.focus else FocusPolicy.NEVER_STEAL,
    )


def _fields(record: PanelRecord, shown: Content, run: str) -> dict[str, object]:
    targets = (record.evidence_identity or {}).get("target_files") or {}
    return {
        "title": record.title, "summary": shown.text, "diagnostics": shown.notes, "actor_kind": ActorKind.AGENT,
        "trust_state": TrustState(record.trust_state),
        "evidence": SurfaceEvidence(run_id=run, source_label=record.owner_role, targets=tuple(
            TargetDigest(path=path, sha256=digest) for path, digest in targets.items())) if targets else None,
        "payload": {
            "managed_by": _MANAGED, "panel": record.panel_id, "registered": record.created_at, "asked": record.asked,
            "preferred_width": record.width, "preferred_height": record.height, **shown.payload,
        },
    }


def _update(store: SurfaceGraphStore, old: SurfaceRecord, record: PanelRecord, fields: dict[str, object]) -> None:
    asked_again = _Made.of(old).asked != record.asked
    was = {"title": old.title, "summary": old.summary, "diagnostics": old.diagnostics, "trust_state": old.trust_state,
           "evidence": old.evidence, "payload": old.to_dict()["payload"]}
    if asked_again or any(was[name] != value for name, value in fields.items() if name in was):
        # Only a new request of the agent moves the panel, so a person's hide survives every update.
        store.update_surface(old.surface_id, intent=_intent(record) if asked_again else None, **fields)


def _mark_stale(store: SurfaceGraphStore, key: str, record: PanelRecord) -> None:
    if not record.stale or store.get_surface(key).stale:
        return
    for path in record.invalidated_targets:
        try:
            store.invalidate_target(path, compute_file_sha256(path))
        except OSError:
            store.invalidate_target(path, hashlib.sha256().hexdigest(), reason=f"{_MISSING}:{path}")


def screen(graph: Path | None, panel: PanelRecord) -> Screen:
    """What the person has after the last refresh. Without a session, or before its first panel, there is no graph."""
    if panel.status in _WAITING:
        return Screen.WAITING
    if graph is None or not graph.exists() or panel.visibility == "retired" or panel.status not in _DRAWN:
        return Screen.NONE
    store = SurfaceGraphStore(graph)
    records = store.list_surfaces(include_retired=True)
    found = next((record for record in records if record.surface_id == surface_id(panel.panel_id)), None)
    if found is None or not found.is_live and not _closed(found, panel):
        full = sum(record.is_live for record in records) >= store.max_live_surfaces
        return Screen.NO_ROOM if full else Screen.REFUSED
    if not found.is_live:
        return Screen.CLOSED
    return Screen.VISIBLE if found.intent.visibility is SurfaceVisibility.VISIBLE else Screen.HIDDEN
