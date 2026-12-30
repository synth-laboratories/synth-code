"""What a grant shares of the project graph. Pure: the callers check the grant itself.

Actor: an agent with a read grant. Operation: read the graph, a paper trace or a proof summary.
Resource: names, words, places and counts of the project. Authority: the grant's targets. A node,
pin or declaration outside them is left out, or stays without its name and place where its existence
follows from text that the agent may read.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .notebook_chautauqua_floor import FloorState
from .notebook_graph_links import read_links

__all__ = ("GraphShare",)

_OWNERS_KINDS = frozenset({"page", "thread"})
_PINNED = frozenset({"evidence", "figure"})
_FLOOR_ORDER = tuple(state.value for state in FloorState)


@dataclass(frozen=True, slots=True)
class GraphShare:
    """TARGETS of the grant, the nodes that this grant itself proposed, and the committed nodes that are not shared."""

    targets: frozenset[str]
    proposed: frozenset[str]
    closed: frozenset[str] = frozenset()

    @classmethod
    def new(cls, grant: Mapping[str, Any], stage: Mapping[str, Any], committed: Mapping[str, Any]) -> GraphShare:
        """A proposed change never shares a committed node: only the owner's commit does."""
        added = {item["payload"]["id"]: item.get("grant_id") for item in stage["mutations"] if item["op"] == "node_add"}
        # Somebody else's change to a proposed node can hold words that were not shared.
        changed = {item["payload"]["id"] for item in stage["mutations"]
                   if item["op"] == "node_update" and item.get("grant_id") != grant["grant_id"]}
        own = frozenset(name for name, giver in added.items() if giver == grant["grant_id"] and name not in changed)
        share = cls(frozenset(grant["targets"]), own)
        nodes = committed["nodes"]
        closed = frozenset(name for name, node in nodes.items() if not share._linked(node))
        return cls(share.targets, own - nodes.keys(), closed)

    def _linked(self, node: Mapping[str, Any]) -> bool:
        """What an unreadable link stands for is not known, so its node is not shared."""
        read = read_links(node)
        places = [link.get("file") or link.get("ref") for link in read.links.values()]
        return bool(places) and not read.faults and all(place in self.targets for place in places)

    def node(self, node: Mapping[str, Any]) -> bool:
        """A node is shared when everything it stands for is. The owner's own node must link to something shared."""
        if node.get("origin") == "explicit":
            return node["id"] not in self.closed and (node["id"] in self.proposed or self._linked(node))
        if node.get("kind") in _OWNERS_KINDS:
            return False
        places = [place for place in (node.get("block_id"), node.get("file_path")) if isinstance(place, str)]
        return all(place in self.targets for place in places) and (
            bool(places) or node.get("evidence_revision") in self.targets)

    def pin(self, revision: object, source_path: object) -> bool:
        return revision in self.targets or source_path in self.targets

    def proof(self, summary: Mapping[str, Any]) -> dict[str, Any]:
        """A proof summary whose floor names only shared files. The state itself still counts every dependency."""
        floor = dict(summary["floor"])
        if floor["weakest_file"] not in self.targets:
            floor.update(weakest_declaration=None, weakest_file=None, weakest_line=None, path=[])
        blockers = [item for item in floor["blockers"] if item["file"] in self.targets]
        names = {summary["name"], floor["weakest_declaration"], *(item["declaration"] for item in blockers)}
        floor["blockers"] = [{**item, "path": [name for name in item["path"] if name in names]} for item in blockers]
        floor["path"] = [name for name in floor["path"] if name in names]
        # The locked text holds definitions of other files. The agent reads the shared file itself.
        lock = {**summary["statement_lock"], "locked_statement": None, "statement_diff": "", "around_sha256": None, "around_diff": None}
        return {**summary, "floor": floor, "statement_lock": lock}

    def overview(self, overview: Mapping[str, Any]) -> dict[str, Any]:
        items = [item for item in overview["items"] if item["file"] in self.targets]
        shared_names = {item["name"] for item in items}
        shown = [{**item, "weakest_declaration": item["weakest_declaration"]
                  if item["weakest_declaration"] in shared_names else None} for item in items]
        floors = Counter(item["floor_state"] for item in items)
        return {
            "service": overview["service"], "declarations_count": len(items),
            "locked_count": sum(item["lock_state"].startswith("locked") for item in items),
            "drifted_count": sum(item["lock_state"] == "locked_drifted" for item in items),
            "floors": dict(floors), "weakest_floor": min(floors, key=_FLOOR_ORDER.index, default="none"), "items": shown,
        }

    def trace(self, report: Mapping[str, Any]) -> dict[str, Any]:
        return {**report, "traces": [self._trace_item(item) for item in report["traces"]]}

    def _trace_item(self, item: Mapping[str, Any]) -> dict[str, Any]:
        detail, jump = dict(item["detail"]), dict(item["jump_target"])
        if not self._place(item["kind"], detail):
            return {**item, "label": item["match"], "detail": {}, "jump_target": {}}
        if jump.get("block_id") not in self.targets:
            detail.pop("block_excerpt", None)
            jump.pop("block_id", None)
            jump.pop("page_id", None)
        return {**item, "detail": detail, "jump_target": jump}

    def _place(self, kind: str, detail: Mapping[str, Any]) -> bool:
        if kind in _PINNED:
            return self.pin(detail.get("revision"), detail.get("source_path") or detail.get("path"))
        return detail.get("file" if kind == "lean" else "source") in self.targets

    def counts(self, eff: Mapping[str, Any], kinds: Iterable[str]) -> dict[str, Any]:
        """The numbers of a status answer, of shared nodes and the links between them."""
        nodes = {name: node for name, node in eff["nodes"].items() if self.node(node)}
        edges = [edge for edge in eff["edges"] if edge["source"] in nodes and edge["target"] in nodes]
        held = Counter("theory" if node["kind"] == "proof" else node["kind"] for node in nodes.values())
        return {
            "nodes_total": len(nodes), "edges_total": len(edges), "nodes_by_kind": {kind: held[kind] for kind in kinds},
            "edges_by_kind": dict(Counter(edge["kind"] for edge in edges)),
        }
