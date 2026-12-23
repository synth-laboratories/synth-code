"""Where the panels of one Rex window are, in the words of a saved layout.

A window is a tree of splits. Taking one pane at a time off the tree, next to the pane it splits, gives
the steps that build the same tree again. Panes that are not panels come off first, so a layout is never
written in terms of somebody else's pane.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from .rex_layers import Bounds, SplitDirection
from .rex_layouts import (
    Detached,
    Fault,
    Floating,
    PanelName,
    Split,
    Spot,
    Tab,
    refuse,
)
from .rex_panels import Panel, Seen, Side

__all__ = ["Branch", "Leaf", "Node", "focus", "spots", "tree"]


@dataclass(frozen=True, slots=True)
class Leaf:
    block: str


@dataclass(frozen=True, slots=True)
class Branch:
    direction: SplitDirection
    ratio: float
    before: Node
    after: Node


Node = Leaf | Branch


@dataclass(frozen=True, slots=True)
class _Taken:
    """The tree without one pane, and how that pane sat beside its neighbour."""

    rest: Node
    side: Side
    share: float
    neighbour: str


def _node(raw: object) -> Node:
    match raw:
        case {"block_id": str(block)}:
            return Leaf(block)
        case {"split": {"direction": "horizontal" | "vertical" as direction, "ratio": int() | float() as ratio,
                        "before": before, "after": after}}:
            return Branch(SplitDirection(direction), float(ratio), _node(before), _node(after))
        case _:
            raise refuse(Fault.REX_REPLY, "Rex described a window without a pane or a known split")


def _leaves(node: Node) -> Iterator[str]:
    match node:
        case Leaf(block):
            yield block
        case Branch(before=before, after=after):
            yield from _leaves(before)
            yield from _leaves(after)


def _take(node: Node, block: str) -> _Taken | None:
    """Only a pane whose neighbour is a single pane can come off."""
    match node:
        case Leaf():
            return None
        case Branch(direction, ratio, Leaf(first), Leaf(second)) if block in (first, second):
            across = direction is SplitDirection.HORIZONTAL
            if block == first:
                return _Taken(Leaf(second), Side.LEFT if across else Side.ABOVE, ratio, second)
            return _Taken(Leaf(first), Side.RIGHT if across else Side.BELOW, 1 - ratio, first)
        case Branch(before=before, after=after):
            if (taken := _take(before, block)) is not None:
                return replace(taken, rest=replace(node, before=taken.rest))
            if (taken := _take(after, block)) is not None:
                return replace(taken, rest=replace(node, after=taken.rest))
            return None


def tree(view: Mapping[str, object], session_pane: str) -> tuple[str, Node]:
    """The window that holds the session's pane, and its splits."""
    for window in view["windows"]:
        for layer in window["layers"]:
            if all(block["block_id"] != session_pane for block in layer["blocks"]):
                continue
            if layer["kind"] == "floating":
                raise refuse(Fault.SESSION_FLOATING, "The session's own pane is floating")
            return window["window_id"], _node(layer.get("layout"))
    raise refuse(Fault.REX_REPLY, "The session's pane is in no window")


def focus(view: Mapping[str, object]) -> str:
    """The pane that takes typing: the focused one of the window that is shown."""
    for window in view["windows"]:
        if window["window_id"] == view["active_window_id"] and type(block := window.get("focused_block_id")) is str:
            return block
    raise refuse(Fault.REX_REPLY, "No pane of the shown window has the focus")


def _alone(view: Mapping[str, object], panel: Panel) -> bool:
    window = next(w for w in view["windows"] if w["window_id"] == panel.window)
    return [block["block_id"] for layer in window["layers"] for block in layer["blocks"]] == [panel.child]


def _splits(root: Node, session_pane: str, names: Mapping[str, PanelName], order: Sequence[PanelName]) -> dict[PanelName, Split]:
    leaves = [block for block in _leaves(root) if block != session_pane]
    wanted = {name: rank for rank, name in enumerate(order)}
    others = [block for block in leaves if block not in names]
    # The later half comes off first, so that a second reading of the same tree gives the same words.
    loose = [block for block in reversed(leaves) if block in names and names[block] not in wanted]
    ours = sorted((block for block in leaves if names.get(block) in wanted), key=lambda b: -wanted[names[b]])
    queue, found = [*others, *loose, *ours], []
    while queue:
        block, taken = next((b, t) for b in queue if (t := _take(root, b)) is not None)
        queue.remove(block)
        root = taken.rest
        if block in names:
            found.append((names[block], Split(taken.side, taken.share, names.get(taken.neighbour))))
    return dict(reversed(found))


def spots(view: Mapping[str, object], session_pane: str, panels: Sequence[Panel], order: Sequence[PanelName] = ()) -> dict[PanelName, Spot]:
    """Each panel's place, in the order that rebuilds the arrangement.

    ``order`` is the order of a saved layout, so that its own way of naming neighbours is used. A panel that
    shares another window, a closed one and one that Rex has not confirmed have no place here.
    """
    window, root = tree(view, session_pane)
    here = {p.child: PanelName(p.name) for p in panels if p.seen is Seen.SPLIT and p.window == window}
    found: dict[PanelName, Spot] = dict(_splits(root, session_pane, here, order))
    for panel in panels:
        match panel.seen:
            case Seen.FLOATING | Seen.MINIMIZED if panel.window == window:
                found[PanelName(panel.name)] = Floating(Bounds.from_any(panel.bounds), panel.seen is Seen.MINIMIZED)
            case Seen.SPLIT if panel.window != window and _alone(view, panel):
                found[PanelName(panel.name)] = Tab()
            case Seen.DETACHED:
                found[PanelName(panel.name)] = Detached()
            case _:
                continue
    return found
