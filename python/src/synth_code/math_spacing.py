"""Which brackets of a formula belong together, and the cells between its neighbours."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace

from .math_nodes import Fence, Frac, Kind, Node, Row, Scripts, Soft, Space, Sym, Tag, Text

__all__ = ["Placed", "folded", "spaced"]

# Half-open intervals close with the other bracket.
_PARTNERS = {"(": ")]", "[": "])", "{": "}", "⟨": "⟩", "⌊": "⌋", "⌈": "⌉", "|": "|", "‖": "‖"}


def _delimiter_of(node: Node) -> Sym | None:
    """The bracket or bar NODE is, with or without scripts on it."""
    inner = node.base if isinstance(node, Scripts) else node
    return inner if isinstance(inner, Sym) and inner.kind in {Kind.OPEN, Kind.CLOSE, Kind.BAR} else None


def folded(items: tuple[Node, ...]) -> tuple[Node, ...]:
    """ITEMS with every matching pair of brackets and bars as one `Fence`; the rest stay symbols."""
    frames: list[tuple[Sym | None, list[Node]]] = [(None, [])]

    def spill() -> None:
        """The innermost bracket never closed: it is a symbol of the row around it."""
        opening, inside = frames.pop()
        assert opening is not None
        shown = replace(opening, kind=Kind.RELATION) if opening.kind is Kind.BAR else opening
        frames[-1][1].extend((shown, *inside))

    def close(node: Node, mark: Sym) -> None:
        opening, inside = frames.pop()
        assert opening is not None
        fence = Fence(opening.text, Row(tuple(inside)), mark.text)
        frames[-1][1].append(replace(node, base=fence) if isinstance(node, Scripts) else fence)

    ahead = _bars_ahead(items)
    for index, node in enumerate(items):
        mark = _delimiter_of(node)
        if mark is None or (mark.kind is Kind.OPEN and isinstance(node, Scripts)):
            frames[-1][1].append(node)
        elif mark.kind is Kind.OPEN:
            frames.append((mark, []))
        elif mark.kind is Kind.CLOSE:
            while frames[-1][0] is not None and frames[-1][0].kind is Kind.BAR:
                spill()
            opening = frames[-1][0]
            if opening is not None and mark.text in _PARTNERS[opening.text]:
                close(node, mark)
            else:
                frames[-1][1].append(node)
        elif (opening := frames[-1][0]) is not None and opening.kind is Kind.BAR and opening.text == mark.text and frames[-1][1]:
            close(node, mark)
        elif isinstance(node, Scripts):
            # `f|_{x = 0}`: a restriction, tight on its left.
            frames[-1][1].append(replace(node, base=replace(mark, kind=Kind.CLOSE)))
        elif _opens(items, index, frames[-1][1], ahead[index]):
            frames.append((mark, []))
        else:
            frames[-1][1].append(replace(mark, kind=Kind.RELATION))
    while len(frames) > 1:
        spill()
    return tuple(frames[0][1])


def _bars_ahead(items: tuple[Node, ...]) -> dict[int, int]:
    """Per bar, how many like it stand from there to the end of its bracket, itself included."""
    out: dict[int, int] = {}
    levels: list[Counter[str]] = [Counter()]
    for index in range(len(items) - 1, -1, -1):
        mark = _delimiter_of(items[index])
        if mark is None:
            continue
        if mark.kind is Kind.CLOSE:
            levels.append(Counter())
        elif mark.kind is Kind.OPEN:
            levels.pop()
            levels = levels or [Counter()]
        else:
            levels[-1][mark.text] += 1
            out[index] = levels[-1][mark.text]
    return out


def _opens(items: tuple[Node, ...], index: int, before: list[Node], ahead: int) -> bool:
    """Whether the bar at INDEX starts `|x|`; otherwise it stands between two things, as in `P(A | B)`."""
    if ahead < 2:
        return False
    last = next((node for node in reversed(before) if not isinstance(node, (Soft, Space))), None)
    if last is None or _edges(last)[1] in {
        Kind.BINARY, Kind.RELATION, Kind.PUNCTUATION, Kind.NAME, Kind.LARGE, Kind.PREFIX, Kind.OPEN,
    }:
        return True
    apart = isinstance(items[index - 1], Soft) and index + 1 < len(items) and isinstance(items[index + 1], Soft)
    return ahead % 2 == 0 and not apart


@dataclass(frozen=True, slots=True)
class Placed:
    """One thing on a row, the cells before it, and how it meets its neighbours."""

    gap: int
    node: Node
    left: Kind
    right: Kind


def _edges(node: Node) -> tuple[Kind, Kind]:
    match node:
        case Sym(kind=kind):
            return (Kind.RELATION, Kind.RELATION) if kind is Kind.BAR else (kind, kind)
        case Fence(open=opening, close=closing):
            return (Kind.OPEN if opening else Kind.ORDINARY), (Kind.CLOSE if closing else Kind.ORDINARY)
        case Frac():
            return Kind.FRACTION, Kind.FRACTION
        case Scripts(base=base, sub=sub, limits=limits):
            left, right = _edges(base)
            if left is Kind.PREFIX and sub is not None:
                return Kind.ORDINARY, Kind.ORDINARY
            if left in {Kind.OPEN, Kind.CLOSE} or right is Kind.CLOSE:
                return left, Kind.CLOSE
            if limits and right is Kind.NAME:
                return left, Kind.LARGE
            return left, right
        case Row(items=items) if (solid := [item for item in items if not isinstance(item, (Soft, Space))]):
            if len(solid) > 1 and all(_edges(item)[0] in {Kind.NAME, Kind.LARGE} for item in solid):
                return Kind.NAME, Kind.NAME
            # A group is one symbol, whatever is inside it: `{=}`, `1{,}000`.
            inner = _edges(solid[0]) if len(solid) == 1 else (Kind.ORDINARY, Kind.ORDINARY)
            spacing = {Kind.BINARY, Kind.RELATION, Kind.PUNCTUATION}
            return (Kind.ORDINARY, Kind.ORDINARY) if inner[0] in spacing else inner
    return Kind.ORDINARY, Kind.ORDINARY


_SPLITS = frozenset({Kind.BINARY, Kind.RELATION, Kind.OPEN, Kind.PUNCTUATION, Kind.SIGN, Kind.LARGE, Kind.NAME})


def _solid(items: tuple[Node, ...]) -> Iterator[tuple[Node, bool, int | None]]:
    """Every item that paints, whether the source had a space before it, and the explicit space there."""
    soft, explicit = False, None
    for node in items:
        if isinstance(node, Soft):
            soft = True
        elif isinstance(node, Space):
            explicit = (explicit or 0) + node.cells
        else:
            yield node, soft, explicit
            soft, explicit = False, None


def _gap(left: Placed, node: Node, kind: Kind, soft: bool, *, tight: bool, tall: bool) -> int:
    before = left.right
    if (isinstance(node, Text) and node.text.startswith(" ")) or (isinstance(left.node, Text) and left.node.text.endswith(" ")):
        return 0
    if isinstance(node, Tag):
        return 4 if tall else 1
    if before in {Kind.SIGN, Kind.PREFIX}:
        # A fraction bar must not run into the minus before it.
        return int(tall and kind is Kind.FRACTION)
    if Kind.RELATION in {before, kind}:
        return int(not tight and before is not Kind.OPEN and kind not in {Kind.CLOSE, Kind.PUNCTUATION} and before is not kind)
    if Kind.BINARY in {before, kind}:
        return int(not tight)
    if before is Kind.OPEN or kind in {Kind.CLOSE, Kind.PUNCTUATION}:
        return 0
    if before is Kind.PUNCTUATION:
        return int(not tight or soft)
    if before is Kind.NAME:
        return int(kind is not Kind.OPEN)
    if kind in {Kind.NAME, Kind.LARGE, Kind.FRACTION} or before in {Kind.LARGE, Kind.FRACTION}:
        return 1
    return int(soft and not tight)


def spaced(items: tuple[Node, ...], *, tight: bool = False, tall: bool = False, continued: bool = False) -> tuple[Placed, ...]:
    """ITEMS with the cells between them.

    `tight` is script style, `tall` a row of boxes, and `continued` a cell whose first sign has an
    operand in the cell before it.
    """
    out: list[Placed] = []
    solid = tuple(_solid(items))
    for index, (node, soft, explicit) in enumerate(solid):
        left, right = _edges(node)
        if left is Kind.BINARY:
            alone = out[-1].right in _SPLITS if out else not continued
            following = _edges(solid[index + 1][0])[0] if index + 1 < len(solid) else Kind.CLOSE
            if following in {Kind.RELATION, Kind.CLOSE, Kind.PUNCTUATION}:
                left = right = Kind.ORDINARY
            elif alone:
                left = right = Kind.SIGN
        gap = _gap(out[-1], node, left, soft, tight=tight, tall=tall) if out else 0
        if explicit is not None and out:
            gap = max(gap, explicit) if explicit else (gap if Kind.RELATION in {left, out[-1].right} else 0)
        out.append(Placed(gap, node, left, right))
    return tuple(out)
