"""The evidence of a session's newest research run, as panels that every surface can open.

The surface graph keeps only which run and view a panel shows. The document is read from the run's record at each
publish and goes into the disposable projection, so no surface holds a second copy of a measurement.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Final
from weakref import WeakKeyDictionary

from .client import Client, Rejected
from .research_runs.document import EvidenceDocument
from .research_runs.errors import ResearchRefused
from .research_runs.follow import Follower
from .research_runs.journal import DIALECT, RuntimeJournal
from .research_runs.runner import ResearchRun
from .surface_graph import (
    ActorKind,
    SurfaceGraphStore,
    SurfaceIntent,
    SurfaceKind,
    SurfaceRole,
    SurfaceVisibility,
    TrustState,
)

__all__ = ("EVIDENCE", "REFUSED", "Evidence", "attach", "newest_run", "owned", "read", "surface_id", "sync")

EVIDENCE: Final = "evidence_view"
REFUSED: Final = "evidence_refused"
_SOURCE: Final = "research-"
_OWNER: Final = "research_run"
_REPLACED: Final = "research_run_replaced"

# A run's record only grows, so a reader that stays open asks for the new entries alone.
_followed: WeakKeyDictionary[Client, tuple[str, Follower]] = WeakKeyDictionary()


@dataclass(frozen=True, slots=True)
class Evidence:
    """What the newest run shows now, or the code of the reason that it cannot be read."""

    documents: tuple[EvidenceDocument, ...] = ()
    refused: str | None = None


def newest_run(db: sqlite3.Connection, session: str) -> str | None:
    """The name of the last research run that this session started."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='surface_sources'").fetchone() is None:
        return None
    row = db.execute(
        "SELECT source FROM surface_sources WHERE run=? AND json_extract(registration,'$.dialect')=? "
        "ORDER BY seq DESC LIMIT 1", (session, DIALECT),
    ).fetchone()
    return None if row is None else str(row[0]).removeprefix(_SOURCE)


def read(client: Client, run: str | None, now: datetime) -> Evidence:
    if run is None:
        return Evidence()
    held = _followed.get(client)
    if held is None or held[0] != run:
        held = (run, Follower(ResearchRun(RuntimeJournal(client, run)).state, client.run, run))
        _followed[client] = held
    try:
        return Evidence(held[1].documents(now))
    except ResearchRefused as error:
        return Evidence(refused=error.code.value)
    except Rejected as error:
        return Evidence(refused=str((error.refusal or {}).get("code", "runtime_refused")))
    except (OSError, EOFError):
        return Evidence(refused="runtime_unavailable")


def surface_id(document: str) -> str:
    return f"evidence-{sha256(document.encode()).hexdigest()[:24]}"


def sync(store: SurfaceGraphStore, session: str, evidence: Evidence) -> None:
    """One panel for each view, closed until somebody opens it. A run that cannot be read keeps its panels."""
    if evidence.refused is not None:
        return
    records = {record.surface_id: record for record in store.list_surfaces(include_retired=True)}
    wanted = {surface_id(found.id): found for found in evidence.documents}
    for key, record in records.items():
        if record.is_live and record.payload.get("managed_by") == _OWNER and key not in wanted:
            store.retire_surface(key, reason=_REPLACED)
    for key, found in wanted.items():
        old = records.get(key)
        if old is not None and (old.is_live or f"retired:{_REPLACED}" not in old.diagnostics):
            continue
        store.register_surface(
            surface_id=key, title=found.title, kind=SurfaceKind.LOCAL_APP, owner_role="core", active_host="mac_pill",
            actor_kind=ActorKind.SYSTEM, trust_state=TrustState.COMPILED_ONLY, replace_retired=old is not None,
            payload={"managed_by": _OWNER, "daemon_run_id": session, "research_run": found.binding.run,
                     "view": found.view},
            intent=SurfaceIntent(visibility=SurfaceVisibility.HIDDEN_WARM, role=SurfaceRole.POPUP,
                                 anchor="beside_pill"),
        )


def attach(projection: Mapping[str, Iterable[dict[str, object]]], owned: frozenset[str], evidence: Evidence) -> None:
    """Put each document beside its chip, open or closed, or the code of why there is none."""
    documents = {surface_id(found.id): found for found in evidence.documents}
    for chip in projection.get("chips", ()):
        key = str(chip["surface_id"])
        if key in documents:
            chip[EVIDENCE] = documents[key].wire()
        elif evidence.refused is not None and key in owned:
            chip[REFUSED] = evidence.refused


def owned(store: SurfaceGraphStore) -> frozenset[str]:
    return frozenset(record.surface_id for record in store.list_surfaces()
                     if record.payload.get("managed_by") == _OWNER)
