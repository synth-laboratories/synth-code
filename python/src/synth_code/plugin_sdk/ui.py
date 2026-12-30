"""Optional, host-neutral, bounded view tree. No rendering dependencies."""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

__all__ = ("Node", "column", "decode", "line", "metric", "plain", "row", "sparkline")

Scalar = float | int | str | None
Kind = Literal["column", "row", "metric", "line", "sparkline"]
Point = tuple[int | float, int | float]


def _text(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.encode()) > 128
        or re.search(r"[\x00-\x1f\x7f-\x9f]", value)
    ):
        raise ValueError("Invalid portable label")
    return value


def _number(value: Any) -> int | float:
    if (
        type(value) not in (float, int)
        or abs(value) > 2**53 - 1
        or not math.isfinite(value)
    ):
        raise ValueError("Invalid plot value")
    return value


@dataclass(frozen=True, slots=True)
class Node:
    kind: Kind
    title: str = ""
    value: Scalar = None
    children: tuple[Node, ...] = ()
    points: tuple[Point, ...] = ()

    def wire(self) -> dict[str, Any]:
        if self.kind in ("column", "row"):
            return {"kind": self.kind, "children": [v.wire() for v in self.children]}
        if self.kind == "metric":
            return {"kind": "metric", "title": self.title, "value": self.value}
        return {
            "kind": self.kind,
            "title": self.title,
            "points": [list(p) for p in self.points],
        }


def _group(kind: Literal["row", "column"], children: tuple[Node, ...]) -> Node:
    if not 1 <= len(children) <= 16 or not all(isinstance(c, Node) for c in children):
        raise ValueError("Expected 1–16 children")
    return Node(kind, children=children)


def column(*nodes: Node) -> Node:
    return _group("column", nodes)


def row(*nodes: Node) -> Node:
    return _group("row", nodes)


def metric(label: str, value: Scalar) -> Node:
    if value is not None:
        if isinstance(value, str):
            _text(value)
        else:
            _number(value)
    return Node("metric", _text(label), value)


def _get(point: object, key: str) -> int | float:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key):
        raise ValueError("Unsupported field")
    try:
        return _number(
            point[key] if isinstance(point, Mapping) else getattr(point, key)
        )
    except (AttributeError, KeyError) as exc:
        raise ValueError("Missing plot key") from exc


def _plot(
    kind: Literal["line", "sparkline"], title: str, points: tuple[Point, ...]
) -> Node:
    if len(points) > 128 or any(
        b[0] <= a[0] for a, b in itertools.pairwise(points)
    ):
        raise ValueError("Expected an ordered series")
    return Node(kind, _text(title), points=points)


def line(data: Sequence[object], *, x: str, y: str, title: str) -> Node:
    if len(data) > 128:
        raise ValueError("Series too long")
    return _plot("line", title, tuple((_get(p, x), _get(p, y)) for p in data))


def sparkline(data: Sequence[object], *, x: str, y: str, title: str) -> Node:
    return _plot("sparkline", title, line(data, x=x, y=y, title=title).points)


def decode(wire: object) -> Node:
    """Validate untrusted view data without importing the author or running callbacks."""
    remaining = 128

    def walk(raw: Any, depth: int) -> Node:
        nonlocal remaining
        remaining -= 1
        if depth > 8 or remaining < 0 or not isinstance(raw, dict):
            raise ValueError("Invalid view tree")
        kind = raw.get("kind")
        if kind in ("row", "column") and set(raw) == {"kind", "children"}:
            children = raw["children"]
            if not isinstance(children, list) or not 1 <= len(children) <= 16:
                raise ValueError("Invalid view group")
            return _group(kind, tuple(walk(child, depth + 1) for child in children))
        if kind == "metric" and set(raw) == {"kind", "title", "value"}:
            return metric(raw["title"], raw["value"])
        if kind in ("line", "sparkline") and set(raw) == {"kind", "title", "points"}:
            points = raw["points"]
            if (
                not isinstance(points, list)
                or len(points) > 128
                or any(not isinstance(p, list) or len(p) != 2 for p in points)
            ):
                raise ValueError("Invalid series")
            return _plot(
                kind, raw["title"], tuple((_number(x), _number(y)) for x, y in points)
            )
        raise ValueError("Unsupported view node")

    return walk(wire, 0)


def plain(node: Node) -> str:
    if node.kind in ("column", "row"):
        return ("\n" if node.kind == "column" else "   ").join(
            plain(child) for child in node.children
        )
    if node.kind == "metric":
        return f"{node.title}  {node.value if node.value is not None else '—'}"
    if not node.points:
        return f"{node.title}  No observations"
    return node.title + "\n" + "   ".join(f"{x:g}  {y:g}" for x, y in node.points)
