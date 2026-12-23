"""Deterministic O(N log N + E) clustered radial & focused layout for Notebook Graph."""

from __future__ import annotations

import hashlib
import math
from collections import deque
from typing import Any, Protocol

__all__ = (
    "bfs_hops",
    "cluster_summaries",
    "layout_clustered",
    "layout_focused",
)

_GOLDEN_ANGLE = math.pi * (3.0 - math.sqrt(5.0))


class GraphNodeLike(Protocol):
    id: str
    kind: str
    stale: bool
    open_obligations: int


def _seed_unit(identifier: str) -> float:
    digest = hashlib.blake2b(identifier.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big") / 0xFFFFFFFF


def bfs_hops(
    focus_id: str,
    max_hops: int,
    adjacency: dict[str, list[str]],
) -> dict[str, int]:
    """Return bounded undirected BFS hop distances from ``focus_id``."""
    distances: dict[str, int] = {focus_id: 0}
    queue: deque[str] = deque([focus_id])
    while queue:
        current = queue.popleft()
        depth = distances[current]
        if depth >= max_hops:
            continue
        for neighbor in adjacency.get(current, ()):
            if neighbor not in distances:
                distances[neighbor] = depth + 1
                queue.append(neighbor)
    return distances


def cluster_summaries(
    kept_nodes: list[Any],
    coords: dict[str, tuple[float, float]],
    *,
    node_kinds: tuple[str, ...],
    kind_labels: dict[str, str],
) -> list[dict[str, Any]]:
    """Aggregate centroid, stale count, and open obligations per active kind."""
    by_kind: dict[str, list[Any]] = {}
    for node in kept_nodes:
        by_kind.setdefault(node.kind, []).append(node)
    clusters: list[dict[str, Any]] = []
    for kind in node_kinds:
        members = by_kind.get(kind)
        if not members:
            continue
        cx = sum(coords[n.id][0] for n in members) / len(members)
        cy = sum(coords[n.id][1] for n in members) / len(members)
        clusters.append(
            {
                "id": kind,
                "label": kind_labels[kind],
                "kind": kind,
                "node_count": len(members),
                "stale_count": sum(1 for n in members if n.stale),
                "open_obligations": sum(n.open_obligations for n in members),
                "cx": round(cx, 2),
                "cy": round(cy, 2),
            }
        )
    return clusters


def layout_focused(
    kept_nodes: list[Any],
    hop_distances: dict[str, int],
    degrees: dict[str, int],
    *,
    node_kinds: tuple[str, ...],
    kind_index: dict[str, int],
    kind_labels: dict[str, str],
) -> tuple[dict[str, tuple[float, float]], list[dict[str, Any]]]:
    """Place a focused node at (0, 0) and hop-k neighbors on concentric radial rings."""
    coords: dict[str, tuple[float, float]] = {}
    rings: dict[int, list[Any]] = {}
    for node in kept_nodes:
        rings.setdefault(hop_distances.get(node.id, 1), []).append(node)

    for hop, members in sorted(rings.items()):
        if hop == 0:
            for node in members:
                coords[node.id] = (0.0, 0.0)
            continue
        members.sort(key=lambda n: (kind_index[n.kind], -degrees.get(n.id, 0), n.id))
        radius = hop * 165.0 + max(0.0, (len(members) - 12) * 3.5)
        step = (2.0 * math.pi) / max(1, len(members))
        offset = -math.pi / 2.0 + (hop - 1) * 0.25
        for idx, node in enumerate(members):
            angle = offset + idx * step
            coords[node.id] = (
                round(radius * math.cos(angle), 2),
                round(radius * math.sin(angle), 2),
            )
    return coords, cluster_summaries(
        kept_nodes, coords, node_kinds=node_kinds, kind_labels=kind_labels
    )


def layout_clustered(
    kept_nodes: list[Any],
    kept_edges: list[tuple[str, str, str]],
    degrees: dict[str, int],
    *,
    node_kinds: tuple[str, ...],
    kind_labels: dict[str, str],
) -> tuple[dict[str, tuple[float, float]], list[dict[str, Any]]]:
    """Golden-angle clustered radial placement + bounded O(E) springs + spatial separation."""
    groups: dict[str, list[Any]] = {}
    for node in kept_nodes:
        groups.setdefault(node.kind, []).append(node)

    active_kinds = [kind for kind in node_kinds if kind in groups]
    n_total = len(kept_nodes)
    n_clusters = max(1, len(active_kinds))
    base_spacing = 34.0
    cluster_radius = 0.0 if n_clusters == 1 else max(180.0, 22.0 * math.sqrt(n_total))

    home: dict[str, tuple[float, float]] = {}
    pos_x: dict[str, float] = {}
    pos_y: dict[str, float] = {}

    for c_idx, kind in enumerate(active_kinds):
        members = groups[kind]
        members.sort(key=lambda n: (-degrees.get(n.id, 0), n.id))
        c_angle = -math.pi / 2.0 + (2.0 * math.pi * c_idx) / n_clusters
        cx = cluster_radius * math.cos(c_angle)
        cy = cluster_radius * math.sin(c_angle)
        for idx, node in enumerate(members):
            if idx == 0 and len(members) == 1:
                x, y = cx, cy
            else:
                r = base_spacing * math.sqrt(idx + 0.5)
                theta = idx * _GOLDEN_ANGLE + _seed_unit(node.id) * 0.35
                x = cx + r * math.cos(theta)
                y = cy + r * math.sin(theta)
            home[node.id] = (x, y)
            pos_x[node.id] = x
            pos_y[node.id] = y

    if kept_edges and n_total > 1:
        iterations = 6 if n_total <= 600 else 4
        ideal = 95.0
        for _ in range(iterations):
            fx: dict[str, float] = {}
            fy: dict[str, float] = {}
            for src, dst, _ in kept_edges:
                dx = pos_x[dst] - pos_x[src]
                dy = pos_y[dst] - pos_y[src]
                dist = math.hypot(dx, dy)
                if dist < 1e-3:
                    continue
                pull = min(14.0, (dist - ideal) * 0.045)
                if pull <= 0.0:
                    continue
                ux = (dx / dist) * pull
                uy = (dy / dist) * pull
                fx[src] = fx.get(src, 0.0) + ux
                fy[src] = fy.get(src, 0.0) + uy
                fx[dst] = fx.get(dst, 0.0) - ux
                fy[dst] = fy.get(dst, 0.0) - uy
            for node in kept_nodes:
                nid = node.id
                hx, hy = home[nid]
                dx = fx.get(nid, 0.0) + (hx - pos_x[nid]) * 0.22
                dy = fy.get(nid, 0.0) + (hy - pos_y[nid]) * 0.22
                step = math.hypot(dx, dy)
                if step > 24.0:
                    scale = 24.0 / step
                    dx *= scale
                    dy *= scale
                pos_x[nid] += dx
                pos_y[nid] += dy

    min_dist = 28.0
    inv_cell = 1.0 / min_dist
    if n_total > 1:
        for _ in range(2):
            grid: dict[tuple[int, int], list[str]] = {}
            for node in kept_nodes:
                nid = node.id
                cell = (math.floor(pos_x[nid] * inv_cell), math.floor(pos_y[nid] * inv_cell))
                grid.setdefault(cell, []).append(nid)
            for (gx, gy), bucket in grid.items():
                for ox in (-1, 0, 1):
                    for oy in (-1, 0, 1):
                        neighbors = grid.get((gx + ox, gy + oy))
                        if not neighbors:
                            continue
                        for a in bucket:
                            ax, ay = pos_x[a], pos_y[a]
                            for b in neighbors:
                                if b <= a:
                                    continue
                                dx = pos_x[b] - ax
                                dy = pos_y[b] - ay
                                dist = math.hypot(dx, dy)
                                if dist < min_dist:
                                    if dist < 1e-4:
                                        angle = _seed_unit(a + b) * 2.0 * math.pi
                                        ux, uy = math.cos(angle), math.sin(angle)
                                    else:
                                        ux, uy = dx / dist, dy / dist
                                    push = (min_dist - dist) * 0.52
                                    pos_x[a] -= ux * push
                                    pos_y[a] -= uy * push
                                    pos_x[b] += ux * push
                                    pos_y[b] += uy * push
                                    ax, ay = pos_x[a], pos_y[a]

    coords = {node.id: (round(pos_x[node.id], 2), round(pos_y[node.id], 2)) for node in kept_nodes}
    return coords, cluster_summaries(
        kept_nodes, coords, node_kinds=node_kinds, kind_labels=kind_labels
    )
