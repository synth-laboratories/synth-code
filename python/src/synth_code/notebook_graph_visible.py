"""Filter graph records before computing any derived hints. See SUB-1953."""

from __future__ import annotations

from typing import Any

from .notebook_evidence import EvidencePin, EvidenceStore
from .notebook_graph import backs
from .notebook_graph_shared import GraphShare
from .notebook_project import NotebookProject

__all__ = ("unlinked", "visible_graph", "visible_pins")


def visible_pins(project: NotebookProject, share: GraphShare) -> dict[str, EvidencePin]:
    latest = {pin.evidence_id: pin for pin in EvidenceStore(project).pins()}
    return {
        pin.revision: pin
        for pin in latest.values()
        if not pin.withdrawn
        and pin.block_id in share.targets
        and share.pin(pin.revision, pin.source_path)
        and all(path in share.targets for path, _ in pin.inputs)
        and all(block in share.targets for block in pin.affected_blocks)
    }


def visible_graph(eff: dict, share: GraphShare, grant_id: str, pins: dict) -> dict:
    # Positions, parent pages, degrees and stale flags describe the full owner's graph.
    # Derive neighborhood hints only after filtering both endpoints.
    own = {item["mutation_id"] for item in eff["stage"]["mutations"] if item.get("grant_id") == grant_id}
    private_nodes = {
        item["payload"]["id"]
        for item in eff["stage"]["mutations"]
        if item["op"] in {"node_add", "node_update"} and item.get("grant_id") != grant_id
    }
    nodes = {}
    for key, node in eff["nodes"].items():
        if not share.node(node) or (node.get("staged") and key in private_nodes):
            continue
        if node.get("evidence_revision") and node["evidence_revision"] not in pins:
            continue
        nodes[key] = {
            name: value
            for name, value in node.items()
            if name not in {"x", "y", "page_id", "degree", "orphan", "unbacked", "open_obligations", "stale"}
        }
    edges = []
    for edge in eff["edges"]:
        if edge["source"] not in nodes or edge["target"] not in nodes:
            continue
        if edge.get("staged") and edge["id"].removeprefix("assertion:") not in own:
            continue
        edges.append(edge)
    return {**eff, "nodes": nodes, "edges": edges}


def unlinked(eff: dict, limit: int) -> dict[str, Any]:
    nodes = eff["nodes"]
    connected = set()
    backed = set()
    for edge in eff["edges"]:
        a, b = edge["source"], edge["target"]
        connected.update((a, b))
        for key, other in ((a, b), (b, a)):
            if backs(edge["kind"], nodes[other], from_work=other == a):
                backed.add(key)
    orphans = []
    unbacked = []
    for key in sorted(nodes):
        node = {field: nodes[key][field] for field in ("id", "kind", "title")}
        if key not in connected:
            orphans.append(node)
        if key not in backed and node["kind"] in {"claim", "question"}:
            unbacked.append(node)
    return {
        "orphan_count": len(orphans),
        "unbacked_count": len(unbacked),
        "orphan_nodes": orphans[:limit],
        "unbacked_claims": unbacked[:limit],
    }
