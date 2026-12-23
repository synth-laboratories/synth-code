"""A view or tool the owner accepted, shared with the run that proposed it (SUB-1144).

Accepting a proposal gives its run nothing. The owner can share the accepted item with one press,
which names what it adds. The run's other shares, its access and its end time stay.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from . import notebook_connection as connections
from .notebook_agent_names import agent_names
from .notebook_connection import Connection, ConnectionRefused, Project, Refusal, Share, ShareKind
from .notebook_project import ProjectSnapshot
from .notebook_review import ReviewStore
from .notebook_views_document import holds_view
from .notebook_widgets_schema import holds_widget

__all__ = ("Item", "ItemKind", "Offered", "offered", "share")

_ACCEPTED = frozenset({"accepted", "partially_accepted"})
_SHARE = frozenset({"proposal_id", "block_id", "adds", "revision"})


class ItemKind(StrEnum):
    VIEW = "view"
    WIDGET = "widget"


@dataclass(frozen=True, slots=True)
class Item:
    block_id: str
    kind: ItemKind
    title: str
    adds: tuple[str, ...]  # exact targets the run does not hold yet; none means it is shared

    @property
    def files(self) -> tuple[str, ...]:
        return tuple(target for target in self.adds if target != self.block_id)


@dataclass(frozen=True, slots=True)
class Offered:
    """The accepted items of one proposal. ``run`` names its agent while that is connected, else None."""

    revision: str
    run: str | None
    items: tuple[Item, ...]

    def wire(self) -> dict[str, object]:
        return {
            "revision": self.revision, "run": self.run,
            "items": [{**asdict(item), "adds": list(item.adds), "files": list(item.files)} for item in self.items],
        }


def offered(project: Project, owner: Path, proposal_id: str) -> Offered:
    return _read(project, owner, proposal_id)[1]


def share(project: Project, owner: Path, params: Mapping[str, object]) -> Offered:
    """Share one accepted item, exactly as it was shown."""
    if set(params) != _SHARE or not isinstance(params["proposal_id"], str):
        raise ConnectionRefused(Refusal.SHARE_INVALID, "share_item takes proposal_id, block_id, adds and revision")
    connection, found = _read(project, owner, params["proposal_id"])
    item = next((item for item in found.items if item.block_id == params["block_id"]), None)
    if item is None:
        raise ConnectionRefused(Refusal.SHARE_MISSING, "this proposal has no such accepted view or tool")
    if connection is None:
        raise ConnectionRefused(Refusal.NOT_CONNECTED, "the agent that proposed this is not connected")
    if params["revision"] != found.revision or params["adds"] != list(item.adds):
        raise ConnectionRefused(Refusal.NOTEBOOK_CHANGED, "the notebook changed since it was chosen")
    if item.adds:
        connections.add_item(project, owner, connection, item.block_id, item.adds, found.revision)
    return offered(project, owner, params["proposal_id"])


def _read(project: Project, owner: Path, proposal_id: str) -> tuple[Connection | None, Offered]:
    proposal = ReviewStore(project, owner).get(proposal_id)
    snapshot = project.read()
    # A proposal the owner made has no grant.
    active = None if proposal["grant_id"] is None else connections.by_grant(project, owner, proposal["grant_id"])
    connection, held = (None, frozenset()) if active is None else active
    named = [
        edit["after"]["block"]["id"] for group in proposal["groups"] if group["state"] in _ACCEPTED
        for edit in group["edits"] if edit["kind"] in tuple(ItemKind)
    ]
    items = _items(project, owner, snapshot, tuple(dict.fromkeys(named)), held)
    run = None if connection is None else agent_names(project, owner)[connection.identity.agent_id]
    return connection, Offered(snapshot.revision, run, items)


def _items(
    project: Project, owner: Path, snapshot: ProjectSnapshot, named: tuple[str, ...], held: frozenset[str]
) -> tuple[Item, ...]:
    blocks = {block.id: block for page in snapshot.pages for block in page.blocks}
    found = []
    for block in (blocks[i] for i in named if i in blocks):
        if holds_widget(block):
            kind = ItemKind.WIDGET
        elif holds_view(block):
            kind = ItemKind.VIEW
        else:
            continue
        targets = Share(ShareKind.VIEW, (block.id,)).targets(project, owner, snapshot)
        found.append(Item(block.id, kind, block.text, tuple(target for target in targets if target not in held)))
    return tuple(found)
