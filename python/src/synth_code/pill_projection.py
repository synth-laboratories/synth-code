"""The face of each pill in the published document: what a script or an agent said, or the panel's own state.

The data behind the panel has the last word: nothing that stopped arriving is shown as running.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from .block_document import DOCUMENT
from .block_standing import BlockState
from .block_store import SurfaceId, block_id, load
from .blocks import Block, BlockRefused
from .cells import sanitize_text
from .client import Client
from .kept_pill_faces import Faces, faces
from .kept_pills import KeptPill
from .panel_pill import PillFace, PillItem, PillMalformed, PillOf, PillState, face_text, short_name
from .source_standing import Shown, Standing
from .surface_graph import SurfaceGraphStore, SurfaceKind, SurfaceRecord, SurfaceVisibility

__all__ = ["PILLS", "agent_pills", "attach", "block_face", "closed_blocks", "is_pill", "published", "trusted"]

# Beside `chips` and `windows`. A reader older than 0.0.8 reads past it.
PILLS: Final = "pills"
_STANDING: Final = {Standing.LIVE: PillState.RUNNING, Standing.FINISHED: PillState.DONE,
                    Standing.STALE: PillState.STALE, Standing.UNAVAILABLE: PillState.STALE}
# The states of a research document (`research_runs.document.EvidenceState`).
_EVIDENCE: Final = {"waiting": PillState.WAITING, "live": PillState.RUNNING, "stalled": PillState.STALE,
                    "partial": PillState.DONE, "final": PillState.DONE, "failed": PillState.FAILED}
# What stays true after the last data arrived.
_SETTLED: Final = frozenset({PillState.DONE, PillState.FAILED})
_FEEDS: Final = ("daemon_sqlite", "owner_measurement")


def is_pill(record: SurfaceRecord) -> bool:
    return record.intent.visibility is SurfaceVisibility.MINIMIZED


def closed_blocks(store: SurfaceGraphStore, *, scripts: bool = False) -> dict[str, Mapping[str, object]]:
    """The payloads of the pills that have rows. No window of the document carries them. With SCRIPTS, those of every closed block:
    a script panel can be a pill while its block is hidden."""
    return {block_id(SurfaceId(record.surface_id)): record.payload for record in store.list_surfaces()
            if (is_pill(record) or scripts and record.intent.visibility is not SurfaceVisibility.VISIBLE) and "block" in record.payload}


def trusted(face: PillFace, standing: Standing) -> PillFace:
    """FACE as the data behind it allows. Nothing is running that sends no more data."""
    ended = standing is not Standing.LIVE and face.state is PillState.RUNNING
    lost = standing in (Standing.STALE, Standing.UNAVAILABLE) and face.state not in _SETTLED
    return replace(face, state=PillState.STALE) if ended or lost else face


def block_face(block: Block, state: BlockState) -> PillFace:
    """The face that was said, or the title, the standing and the newest number of the main column."""
    if block.pill is not None:
        return trusted(block.pill.face, state.standing)
    name, shown = short_name(block.title), _STANDING[state.standing]
    newest = None if not block.rows else block.rows[-1].value
    if isinstance(newest, int | float):
        return PillFace(name, shown, newest, block.unit)
    return PillFace(name, shown, since=state.recorded_at)


def _feed_state(client: Client | None, record: SurfaceRecord) -> PillState:
    """Whether the source of a drawn panel still sends. A runtime that cannot be asked confirms nothing."""
    if client is None:
        return PillState.STALE
    try:
        snapshot = client.send("source.snapshot", source=record.payload["source"], view_id=record.payload["view"])
        shown = Shown.decode(snapshot)
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        return PillState.STALE
    if shown is None:
        return PillState.RUNNING if (snapshot.get("live") or {}).get("health") == "connected" else PillState.STALE
    return _STANDING[shown.standing]


def _face(client: Client | None, record: SurfaceRecord, chip: Mapping[str, object], state: BlockState | None) -> PillFace:
    name = short_name(str(chip["title"]))
    evidence = chip.get("evidence_view")
    if isinstance(evidence, Mapping):
        return PillFace(name, _EVIDENCE[str(evidence["state"])])
    if record.stale or record.payload.get("stalled_at_seq") is not None or "evidence_refused" in chip:
        return PillFace(name, PillState.STALE)
    if state is not None:
        try:
            return block_face(load(record), state)
        except BlockRefused:
            return PillFace(name, PillState.STALE)
    if record.payload.get("managed_by") in _FEEDS:
        return PillFace(name, _feed_state(client, record))
    # A panel with a program of its own runs until the app sees it stop. Any other holds what was drawn once.
    runs = record.kind in (SurfaceKind.RUNE_APP, SurfaceKind.TERMINAL) or record.local_url is not None
    return PillFace(name, PillState.RUNNING if runs else PillState.DONE)


def agent_pills(db: sqlite3.Connection, run: str) -> tuple[PillItem, ...]:
    """The text pills an agent shows now. The runtime holds their number and length, and its removal ends one here too."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        return ()
    row = db.execute(
        "SELECT json_extract(payload,'$.state.presentation.pills') FROM events "
        "WHERE run=? AND kind='agent.ui.changed' ORDER BY seq DESC LIMIT 1", (run,)).fetchone()
    pills = {} if row is None or row[0] is None else json.loads(row[0])
    if not isinstance(pills, dict) or not all(isinstance(text, str) for text in pills.values()):
        raise PillMalformed("the journal's pills are texts by id")
    return tuple(PillItem(name, sanitize_text(text)) for name, text in pills.items())


def attach(
    client: Client | None, projection: dict[str, object], store: SurfaceGraphStore, states: Mapping[str, BlockState],
    said: Iterable[PillItem], others: tuple[KeptPill, ...] = (),
) -> Faces:
    """Put every pill into the document: the panels the person keeps as pills, the OTHERS they keep, then the ones agents SAID.

    The answer is what each of the others shows, None for one whose thing is gone."""
    chips = {str(chip["surface_id"]): chip for chip in projection["chips"]}
    now, kept = datetime.now(UTC), []
    for record in store.list_surfaces():
        if not is_pill(record) or record.surface_id not in chips:
            continue
        face = _face(client, record, chips[record.surface_id], states.get(block_id(SurfaceId(record.surface_id))))
        kept.append(PillItem(record.surface_id, face_text(face, now), face, record.surface_id, record.pill_place))
    # One thing has one pill, so the pill of a script panel gives way to the one of its own block.
    scripts = {} if not any(pill.of is PillOf.PANEL for pill in others) else {
        str(name): _face(client, record, chips[record.surface_id], states.get(name)) for record in store.list_surfaces()
        if record.surface_id in chips and not is_pill(record) and "block" in record.payload
        for name in (block_id(SurfaceId(record.surface_id)),)}
    shown = faces(client, others, scripts)
    kept += [PillItem(pill.key, face_text(face, now), face, pill.key, pill.place, pill.of)
             for pill in others if (face := shown.get(pill.key)) is not None]
    projection[PILLS] = [item.to_json() for item in (*kept, *said)]
    return shown


def published(root: Path) -> tuple[PillItem, ...]:
    """Every pill of the session's document, for a reader that draws text."""
    try:
        with (root / DOCUMENT).open(encoding="utf-8") as saved:
            return tuple(map(PillItem.decode, json.load(saved).get(PILLS, ())))
    except FileNotFoundError:
        return ()
