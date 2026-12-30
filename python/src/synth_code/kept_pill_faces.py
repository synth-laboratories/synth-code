"""What a kept view, automation or side panel shows as a pill now. Every value is read from the thing itself.

A thing that is gone has no face, and its pill goes too. One that cannot be read keeps its name and is stale.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Final, TypeAlias

from .automation_model import AutomationRow, AutomationState, StepState
from .automation_wire import AutomationWireError, decode_snapshot
from .client import Client, Rejected, bound_workspace
from .inline_views import read_views
from .kept_pills import KeptPill
from .panel_pill import PillFace, PillOf, PillState, short_name

__all__ = ["Faces", "automation_face", "faces", "panel_face"]

_LOG = logging.getLogger(__name__)
# By the pill's key. None is a thing that is gone.
Faces: TypeAlias = Mapping[str, PillFace | None]
_AUTOMATION: Final = {
    AutomationState.RUNNING: PillState.RUNNING, AutomationState.WAITING: PillState.WAITING, AutomationState.STALE: PillState.STALE,
    AutomationState.PAUSED: PillState.WAITING, AutomationState.DONE: PillState.DONE, AutomationState.FAILED: PillState.FAILED,
    AutomationState.CANCELLED: PillState.DONE,
}
_ASKS: Final = ("waiting", "deferred")
_LOST: Final = ("stale", "unavailable", "superseded", "expired")


def automation_face(row: AutomationRow) -> PillFace:
    """An automation with steps also says how many of them are done."""
    if not row.steps:
        return PillFace(short_name(row.label), _AUTOMATION[row.state])
    done = sum(step.state is StepState.DONE for step in row.steps)
    return PillFace(short_name(row.label), _AUTOMATION[row.state], done, f"of {len(row.steps)}")


def panel_face(standing: Mapping[str, object]) -> PillFace:
    """The face of a comparison, question or search result, from what `companion.panels.standings` says of it."""
    status, lost = str(standing["status"]), standing["status"] in _LOST
    match standing:
        case {"panel": "question", "question": {"prompt": str(prompt)}}:
            state = PillState.STALE if lost else PillState.NEEDS_YOU if status in _ASKS else PillState.DONE
            return PillFace(short_name(prompt), state)
        case {"panel": "comparison", "comparison": {"baseline": base, "candidate": candidate} as result}:
            name = short_name(f"{base} → {candidate}")
            if lost or result["state"] != "matched":
                return PillFace(name, PillState.STALE if lost else PillState.FAILED)
            return PillFace(name, PillState.DONE, float(f"{result['delta']:.4g}"), "mean change")
        case {"panel": "excerpt", "excerpt": {"query": str(query)}}:
            return PillFace(short_name(query), PillState.STALE if lost else PillState.DONE)
    raise ValueError(f"a {standing['panel']} panel that is {status} says nothing for a pill")


def _views(client: Client, kept: Iterable[KeptPill]) -> Faces:
    if (placed := read_views(client)) is None:
        raise ValueError("inline.views could not be read")
    now = {view.id: view.face() for views in placed.values() for view in views}
    return {pill.key: now.get(pill.id) for pill in kept}


def _automations(client: Client, kept: Iterable[KeptPill]) -> Faces:
    found = decode_snapshot(client.send("automation.list"), client.run)
    rows = {pill.key: found.find(pill.id) for pill in kept}
    return {key: None if row is None else automation_face(row) for key, row in rows.items()}


def _panels(client: Client, kept: Iterable[KeptPill], scripts: Mapping[str, PillFace]) -> Faces:
    # `companion` ships with side agents.
    from .companion.panels import standings
    from .companion.state import Session
    from .companion.storage import Local

    now, found = standings(Session(Local(client, bound_workspace(client)))), {}
    for pill in kept:
        standing = now.get(pill.id)
        if standing is None:
            found[pill.key] = None
        elif standing["panel"] == "script":
            if (face := scripts.get(str(standing.get("document")))) is not None:
                found[pill.key] = face
        else:
            try:
                found[pill.key] = panel_face(standing)
            except ValueError as error:
                _LOG.info("pill %s: %s", pill.key, error)
                found[pill.key] = PillFace(pill.name, PillState.STALE)
    return found


def faces(client: Client | None, kept: tuple[KeptPill, ...], scripts: Mapping[str, PillFace]) -> Faces:
    """The face of each pill of KEPT. SCRIPTS are the faces of the session's blocks, by the id a script gives them.
    A pill without an entry has nothing to show here now, and is kept."""
    found: dict[str, PillFace | None] = {}
    if client is None:  # Nobody can be asked, so nothing is confirmed.
        return {pill.key: PillFace(pill.name, PillState.STALE) for pill in kept}
    for of in PillOf:
        mine = tuple(pill for pill in kept if pill.of is of)
        if not mine:
            continue
        try:
            match of:
                case PillOf.VIEW:
                    found |= _views(client, mine)
                case PillOf.AUTOMATION:
                    found |= _automations(client, mine)
                case PillOf.PANEL:
                    found |= _panels(client, mine, scripts)
        except (Rejected, AutomationWireError, OSError, EOFError, ValueError, KeyError) as error:
            _LOG.warning("the pills of kind %s could not be read: %s", of.value, error)
            found |= {pill.key: PillFace(pill.name, PillState.STALE) for pill in mine}
    return found
