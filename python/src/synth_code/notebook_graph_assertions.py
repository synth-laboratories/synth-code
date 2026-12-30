"""Independent citations on explicit graph edges. See SUB-1953."""

from __future__ import annotations

from typing import Any

from .notebook_evidence import claim_digest
from .notebook_graph_delta import digest
from .notebook_project import ProjectSnapshot

__all__ = ("assertion", "conflicts", "decorate", "remove_one")


def _endpoints(snapshot: ProjectSnapshot, nodes: dict) -> dict:
    endpoints = {
        "block:" + block.id: (claim_digest(block), block.text) for page in snapshot.pages for block in page.blocks
    }
    endpoints.update(
        {key: (digest(node), "\n".join([node["title"], node.get("summary", "")])) for key, node in nodes.items()}
    )
    return endpoints


def _select(text: str, quote: str) -> list[int] | None:
    if not quote:
        return None
    start = text.find(quote)
    if start < 0 or text.find(quote, start + 1) >= 0:
        raise ValueError("passage is missing or ambiguous")
    return [start, start + len(quote)]


def assertion(snapshot: ProjectSnapshot, nodes: dict, payload: dict, actor: str, mutation_id: str) -> dict:
    endpoints = _endpoints(snapshot, nodes)
    selectors = {}
    versions = {}
    for which in ("source", "target"):
        key = payload[which]
        if key not in endpoints:
            raise ValueError("assertions require notebook blocks or committed graph nodes")
        revision, text = endpoints[key]
        quote = payload.get(which + "_passage", "")
        selectors[which] = {"quote": quote, "range": _select(text, quote)}
        versions[key] = revision
    return {
        "id": "assertion:" + mutation_id,
        "author": actor,
        "reason": payload["reason"],
        "project_revision": snapshot.revision,
        "selector": selectors,
        "inputs": versions,
        "source_revision": versions[payload["source"]],
        "target_revision": versions[payload["target"]],
    }


def decorate(snapshot: ProjectSnapshot, graph: dict) -> list[dict[str, Any]]:
    """Derive current selector positions without writing over the reviewed versions."""
    endpoints = _endpoints(snapshot, graph["nodes"])
    edges = []
    for edge in graph["edges"]:
        if "selector" not in edge:
            edges.append(edge)
            continue
        history = []
        standing = "committed"
        for which in ("source", "target"):
            key = edge[which]
            if key not in endpoints:
                standing = "missing"
                break
            revision, text = endpoints[key]
            if revision == edge[which + "_revision"]:
                continue
            original = edge["selector"][which]
            try:
                current = _select(text, original["quote"])
            except ValueError:
                current = None
            history.append(
                {
                    "endpoint": which,
                    "before": original["range"],
                    "after": current,
                    "before_revision": edge[which + "_revision"],
                    "after_revision": revision,
                }
            )
            if current is None:
                standing = "review_required"
            elif standing == "committed":
                standing = "stale"
        edges.append({**edge, "standing": standing, "anchor_history": history})
    return edges


def remove_one(edges: list[dict], payload: dict) -> list[dict]:
    matching = [
        edge
        for edge in edges
        if all(edge[k] == payload[k] for k in ("source", "target", "kind"))
        and ("assertion_id" not in payload or edge["id"] == payload["assertion_id"])
    ]
    if len(matching) > 1:
        raise ValueError("several assertions match; select one assertion_id")
    return [edge for edge in edges if edge not in matching]


def same_selection(left: dict, right: dict) -> bool:
    if "id" in left and "id" in right:
        return left["id"] == right["id"]
    if "id" not in left and "id" not in right:
        if "reason" in left and "reason" in right:
            return False
        return (left["source"], left["target"], left["kind"]) == (right["source"], right["target"], right["kind"])
    node, edge = (left, right) if "id" in left else (right, left)
    return node["id"] in (edge["source"], edge["target"])


def conflicts(edges: list[dict]) -> list[tuple[str, str]]:
    """Keep independent reasons visible while requiring explicit review of opposite claims."""
    positive = {(e["source"], e["target"]) for e in edges if e["kind"] == "supports"}
    negative = {(e["source"], e["target"]) for e in edges if e["kind"] in {"contradicts", "refutes"}}
    return sorted(positive & negative)
