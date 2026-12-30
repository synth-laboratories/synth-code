"""A display formula over several terminal rows: fractions with a bar, limits, tall brackets, grids.

Every part is a `Box`: rows of equal cell width and the row its neighbours line up on. One row is
used when the one-line form is just as clear, and a formula wider than the pane breaks before a
relation or a sign. What cannot be read stays as its TeX source; nothing is cut.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from itertools import accumulate

from .cells import cell_width
from .limits import LIMITS
from .math_nodes import (
    Accent,
    Binom,
    Boxed,
    Brace,
    Fence,
    Frac,
    Grid,
    GridKind,
    Kind,
    Node,
    Root,
    Row,
    Scripts,
    Sym,
    Tag,
    bare,
)
from .math_spacing import Placed, spaced
from .math_text import (
    AsWritten,
    Readable,
    accented,
    is_clear,
    joined_cells,
    placed_text,
    primes,
    row_text,
    unicode_script,
)
from .math_tree import Unreadable, parse_math
from .transcript_wrap import wrap_text

__all__ = ["Box", "lay_out_math"]


class Align(Enum):
    LEFT = "l"
    CENTRE = "c"
    RIGHT = "r"


@dataclass(frozen=True, slots=True)
class Box:
    """Rows of equal width; `base` is the row the text beside it stands on."""

    rows: tuple[str, ...]
    base: int
    width: int

    @property
    def height(self) -> int:
        return len(self.rows)


_COLUMN_GAP = 2
_PAIR_GAP = 3
_TAG_GAP = 4
_CONTINUED = "  "
_BARS = {"|": "│", "‖": "║"}
# Top, middle and bottom piece of a bracket taller than one row.
_PIECES = {
    "(": "⎛⎜⎝", ")": "⎞⎟⎠", "[": "⎡⎢⎣", "]": "⎤⎥⎦", "⌊": "⎢⎢⎣", "⌋": "⎥⎥⎦", "⌈": "⎡⎢⎢", "⌉": "⎤⎥⎥",
    "|": "│││", "‖": "║║║", "/": "╱╱╱", "{": "⎧⎪⎩", "}": "⎫⎪⎭", "⟨": "╱╱╲", "⟩": "╲╲╱",
}
_WAISTS = {"{": "⎨", "}": "⎬", "⟨": "⟨", "⟩": "⟩"}
# First, repeated and last piece of an accent over several letters.
_WIDE_MARKS = {"\u0302": "╱‾╲", "\u0303": "~~~", "\u20d7": "──→", "\u0304": "___"}
_LOWER_LINE = "\u0332"


def _box(text: str) -> Box:
    return Box((text,), 0, cell_width(text))


def _padded(text: str, width: int, align: Align) -> str:
    room = width - cell_width(text)
    left = {Align.LEFT: 0, Align.CENTRE: room // 2, Align.RIGHT: room}[align]
    return " " * left + text + " " * (room - left)


def _beside(boxes: Iterable[Box]) -> Box:
    """BOXES side by side on one base row."""
    parts = tuple(boxes)
    above = max((box.base for box in parts), default=0)
    below = max((box.height - box.base for box in parts), default=1)
    rows = tuple(
        "".join(box.rows[at] if 0 <= (at := row - above + box.base) < box.height else " " * box.width for box in parts)
        for row in range(above + below)
    )
    return Box(rows, above, sum(box.width for box in parts))


def _over(boxes: Sequence[Box], base: int, align: Align = Align.CENTRE) -> Box:
    """BOXES from top to bottom; the row BASE of the whole is the one neighbours stand on."""
    width = max(box.width for box in boxes)
    return Box(tuple(_padded(row, width, align) for box in boxes for row in box.rows), base, width)


@lru_cache(maxsize=LIMITS.formulas_cached_max)
def _compact(row: Row) -> Box:
    """ROW inside something else: one line when that is clear."""
    if is_clear(row):
        return _box(row_text(row).strip())
    return _row(row, tall=False)


def _script_box(script: Row) -> Box:
    """A script takes one line whenever it can be read on one."""
    try:
        return _box(row_text(script, tight=True).strip())
    except Unreadable:
        return _compact(script)


def _tall_enough(body: Box, *delimiters: str) -> Box:
    """BODY with a third row when a brace needs one for its middle."""
    if body.height != 2 or not any(mark in _WAISTS for mark in delimiters):
        return body
    blank = " " * body.width
    return Box((blank, *body.rows), 1, body.width) if body.base == 0 else Box((*body.rows, blank), 1, body.width)


def _delimiter(mark: str, body: Box) -> Box:
    if not mark:
        return Box(("",) * body.height, body.base, 0)
    if body.height == 1:
        return _box(mark)
    top, middle, bottom = _PIECES[mark]
    rows = [top, *([middle] * (body.height - 2)), bottom]
    if mark in "⟨⟩":
        rows = [top if row < body.height / 2 else bottom for row in range(body.height)]
    if mark in _WAISTS and body.height > 2 and (mark in "{}" or body.height % 2):
        rows[min(max(body.base, 1), body.height - 2) if mark in "{}" else body.height // 2] = _WAISTS[mark]
    return Box(tuple(rows), body.base, 1)


def _fenced(opening: str, body: Box, closing: str) -> Box:
    body = _tall_enough(body, opening, closing)
    if body.height == 1:
        return _beside((_delimiter(opening, body), body, _delimiter(closing, body)))
    room = Box((" ",) * body.height, body.base, 1)
    left = (_delimiter(opening, body), room) if opening else ()
    right = (room, _delimiter(closing, body)) if closing else ()
    return _beside((*left, body, *right))


def _fraction(top: Box, bottom: Box) -> Box:
    # The outer bar is longer than a bar inside it.
    width = max(top.width, bottom.width) + (2 if max(top.height, bottom.height) > 1 else 0)
    return _over((top, _box("─" * width), bottom), top.height)


def _root(node: Root) -> Box:
    body = _compact(node.body)
    index = row_text(node.index).strip() if node.index is not None else ""
    if body.height == 1:
        return _box(row_text(Row((node,))))
    small = "" if index in {"", "2"} else unicode_script(node.index, above=True) if node.index is not None else ""
    if small is None:
        raise Unreadable(f"root {index}")
    sign = f"{small}√"
    blank = " " * cell_width(sign)
    rows = [f"{blank}┌{'─' * (body.width + 1)}", *(f"{blank}│ {row}" for row in body.rows)]
    rows[-1] = f"{sign}│ {body.rows[-1]}"
    return Box(tuple(rows), body.base + 1, cell_width(rows[0]))


def _accent(node: Accent) -> Box:
    body = _compact(node.body)
    if body.height == 1 and (whole := accented(node.mark, body.rows[0])) is not None:
        return _box(whole)
    if isinstance(bare(node.body), Scripts) and is_clear(node.body):
        return _box(row_text(Row((node,))))
    if node.mark == _LOWER_LINE:
        return _over((body, _box("‾" * body.width)), body.base)
    mark = _WIDE_MARKS.get(node.mark)
    if mark is None:
        raise Unreadable("wide accent")
    first, middle, last = mark
    return _over((_box(first + middle * (body.width - 2) + last), body), body.base + 1)


def _brace(node: Brace) -> Box:
    body = _row(node.body, tall=True)
    width = max(body.width, 3)
    middle = (width - 1) // 2
    left, waist, right = "╭┴╮" if node.over else "╰┬╯"
    line = _box(left + "─" * (middle - 1) + waist + "─" * (width - middle - 2) + right)
    label = (_script_box(node.label),) if node.label is not None else ()
    if node.over:
        parts = (*label, line, body)
        return _over(parts, sum(box.height for box in parts[:-1]) + body.base)
    return _over((body, line, *label), body.base)


def _scripts(node: Scripts) -> Box:
    base = _node(node.base, tall=True) if node.limits else _compact(Row((node.base,)))
    if node.primes:
        mark = primes(node.primes)
        base = _beside((base, Box((mark, *([" " * cell_width(mark)] * (base.height - 1))), base.base, cell_width(mark))))
    if node.limits:
        parts = [base]
        if node.sup is not None:
            parts.insert(0, _script_box(node.sup))
        if node.sub is not None:
            parts.append(_script_box(node.sub))
        return _over(parts, base.base + (parts[0].height if node.sup is not None else 0))
    if isinstance(bare(node.base), Scripts):
        base = _fenced("(", base, ")")
    small_sup = unicode_script(node.sup, above=True) if node.sup is not None else ""
    small_sub = unicode_script(node.sub, above=False) if node.sub is not None else ""
    raised = _box(small_sup) if small_sup else _script_box(node.sup) if node.sup is not None else None
    lowered = _box(small_sub) if small_sub else _script_box(node.sub) if node.sub is not None else None
    if base.height == 1:
        # Small characters stay on the row; anything else goes to a row of its own.
        beside = (small_sub or "") + (small_sup or "")
        raised = None if small_sup else raised
        lowered = None if small_sub else lowered
        above, middle, below = raised.rows if raised else (), (beside,), lowered.rows if lowered else ()
    else:
        # A small character stands at the corner of a tall bracket, anything else clear of it.
        above, below = raised.rows if raised and not small_sup else (), lowered.rows if lowered and not small_sub else ()
        middle = (small_sup or "", *([""] * (base.height - 2)), small_sub or "")
    rows = (*above, *middle, *below)
    width = max(map(cell_width, rows))
    column = Box(tuple(_padded(row, width, Align.LEFT) for row in rows), len(above) + base.base, width)
    return _beside((base, column))


def _node(node: Node, *, tall: bool) -> Box:
    """NODE as a box; `tall` lets large operators take their limits above and below."""
    match node:
        case Row():
            return _row(node, tall=tall)
        case Scripts():
            return _scripts(node)
        case Frac(top=top, bottom=bottom):
            return _fraction(_compact(top), _compact(bottom))
        case Binom(top=top, bottom=bottom):
            upper, lower = _compact(top), _compact(bottom)
            blank = _box("")
            return _fenced("(", _over((upper, blank, lower), upper.height), ")")
        case Root():
            return _root(node)
        case Fence(open=opening, body=body, close=closing):
            return _fenced(opening, _compact(body), closing)
        case Accent():
            return _accent(node)
        case Brace():
            return _brace(node)
        case Boxed(body=body):
            inner = _compact(body)
            line = "─" * (inner.width + 2)
            rows = (f"┌{line}┐", *(f"│ {row} │" for row in inner.rows), f"└{line}┘")
            return Box(rows, inner.base + 1, inner.width + 4)
        case Grid():
            return _laid_grid(node).box
    return _box(row_text(Row((node,))))


def _is_flat(item: Placed) -> bool:
    return is_clear(Row((item.node,))) and not isinstance(bare(item.node), Frac)


def _placed_box(placed: Sequence[Placed], *, tall: bool) -> Box:
    boxes: list[Box] = []
    bars: list[int] = []
    for index, item in enumerate(placed):
        if index and item.gap:
            boxes.append(_box(" " * item.gap))
        stacked = tall and isinstance(item.node, Scripts) and item.node.limits
        if _is_flat(item) and not stacked:
            if isinstance(item.node, Sym) and item.node.kind is Kind.RELATION and item.node.text in _BARS:
                bars.append(len(boxes))
            boxes.append(_box(row_text(Row((item.node,)))))
        else:
            boxes.append(_node(item.node, tall=tall))
    whole = _beside(boxes)
    if whole.height > 1 and bars:
        # `E[X | Y]`: the bar is as tall as the brackets around it.
        for index in bars:
            boxes[index] = Box((_BARS[boxes[index].rows[0]],) * whole.height, whole.base, 1)
        whole = _beside(boxes)
    return whole


def _row(row: Row, *, tall: bool, continued: bool = False) -> Box:
    return _placed_box(spaced(row.items, tall=True, continued=continued), tall=tall)


# Grids -----------------------------------------------------------------------------------------


def _cell(row: Row, *, continued: bool) -> Box:
    if is_clear(row):
        return _box(row_text(row, continued=continued).strip())
    return _row(row, tall=True, continued=continued)


def _column_align(grid: Grid, column: int) -> Align:
    if grid.columns:
        return Align(grid.columns[column])
    if grid.kind is GridKind.ALIGNED:
        return Align.LEFT if column % 2 else Align.RIGHT
    return Align.LEFT if grid.kind is GridKind.CASES else Align.CENTRE


def _separators(grid: Grid, count: int) -> tuple[str, ...]:
    """What stands before each column after the first."""
    if grid.kind is not GridKind.ALIGNED:
        return tuple(" │ " if column in grid.verticals else " " * _COLUMN_GAP for column in range(1, count))
    out = []
    for column in range(1, count):
        joined = False
        for row in grid.rows:
            if column % 2 and column < len(row) and row[column].items:
                items = spaced((*row[column - 1].items, *row[column].items))
                before = len(spaced(row[column - 1].items))
                joined |= before < len(items) and items[before].gap > 0
        out.append((" " if joined else "") if column % 2 else " " * _PAIR_GAP)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class _Grid:
    box: Box
    # The base row of every row of cells.
    bases: tuple[int, ...]


def _grid_line(grid: Grid, boxes: Sequence[Box], widths: Sequence[int], between: Sequence[str]) -> Box:
    parts: list[Box] = []
    height = _beside(boxes)
    for column, box in enumerate(boxes):
        if column and "│" in between[column - 1]:
            parts.append(Box((between[column - 1],) * height.height, height.base, cell_width(between[column - 1])))
        elif column:
            parts.append(_box(between[column - 1]))
        align = _column_align(grid, column)
        parts.append(Box(tuple(_padded(text, widths[column], align) for text in box.rows), box.base, widths[column]))
    return _beside(parts)


def _laid_grid(grid: Grid) -> _Grid:
    count = max(len(grid.columns), *(len(row) for row in grid.rows))
    if grid.columns and count > len(grid.columns):
        raise Unreadable("more cells than columns")
    boxes = [
        [_cell(row[column], continued=grid.kind is GridKind.ALIGNED and column % 2 == 1) if column < len(row) else _box("")
         for column in range(count)]
        for row in grid.rows
    ]
    widths = [max(row[column].width for row in boxes) for column in range(count)]
    between = _separators(grid, count)
    lines = [_grid_line(grid, row, widths, between) for row in boxes]
    rows: list[str] = []
    bases: list[int] = []
    for index, line in enumerate(lines):
        if index and index in grid.horizontals:
            rows.append(_rule(widths, between))
        elif index and max(line.height, lines[index - 1].height) > 1:
            rows.append(" " * line.width)
        bases.append(len(rows) + line.base)
        rows.extend(line.rows)
    if len(rows) == 2 and not grid.columns and grid.kind in {GridKind.CASES, GridKind.MATRIX}:
        # Two rows stand around the row of the text beside them.
        rows, bases = [rows[0], " " * cell_width(rows[0]), rows[1]], [0, 2]
    left, right = 0 in grid.verticals, bool(grid.columns) and count in grid.verticals
    if left or right:
        rows = [("│ " if left else "") + row + (" │" if right else "") for row in rows]
    middle = bases[0] if len(bases) == 1 else (len(rows) - 1) // 2
    return _Grid(Box(tuple(rows), middle, cell_width(rows[0])), tuple(bases))


def _rule(widths: Sequence[int], between: Sequence[str]) -> str:
    out = "─" * widths[0]
    for text, width in zip(between, widths[1:], strict=True):
        out += text.replace(" ", "─").replace("│", "┼") + "─" * width
    return out


# A whole formula -------------------------------------------------------------------------------


def _piece(placed: tuple[Placed, ...], *, flat: bool) -> Box:
    return _box(placed_text(placed)) if flat else _placed_box(placed, tall=True)


# Where a formula may continue on another line, the best place first.
_BREAKS = (frozenset({Kind.RELATION}), frozenset({Kind.BINARY}), frozenset({Kind.LARGE, Kind.FRACTION}))


def _broken(row: Row, width: int) -> tuple[Box, ...] | None:
    """ROW in pieces no wider than WIDTH, each starting at a relation or a sign; None when a part is too wide."""
    # A clear formula that is only too long keeps its small scripts.
    flat = is_clear(row)
    placed = spaced(row.items, tall=not flat)
    # The cells up to the end of each item, measured once however many pieces there are.
    ends = tuple(accumulate(item.gap + _piece((item,), flat=flat).width for item in placed))
    pieces: list[Box] = []
    start = 0
    while start < len(placed):
        room = width - (cell_width(_CONTINUED) if pieces else 0)
        limit = room + (ends[start - 1] if start else 0) + placed[start].gap
        # A space the one-line form adds is not in the sum, so a piece is measured again when it is made.
        fitting = bisect_right(ends, limit, start)
        stop = len(placed) if fitting == len(placed) else next((
            at for kinds in _BREAKS for at in range(fitting, start, -1)
            if placed[at].left in kinds and placed[at - 1].right is not Kind.RELATION
        ), None)
        if stop is None or (piece := _piece(placed[start:stop], flat=flat)).width > room:
            return None
        pieces.append(piece)
        start = stop
    return tuple(pieces)


def _row_lines(row: Row, width: int) -> tuple[str, ...]:
    """One formula: on one line, over several, broken at its relations, or its one-line form wrapped."""
    if is_clear(row) and cell_width(text := row_text(row).strip()) <= width:
        return (text,)
    pieces = _broken(row, width)
    if pieces is None:
        text = row_text(row).strip()
        first, *rest = wrap_text(text, width)
        more = wrap_text(" ".join(part.strip() for part in rest), max(1, width - len(_CONTINUED))) if rest else ()
        return (first.rstrip(), *(f"{_CONTINUED}{part.strip()}" for part in more))
    lines: list[str] = []
    for index, piece in enumerate(pieces):
        if index and max(piece.height, pieces[index - 1].height) > 1:
            lines.append("")
        lines.extend(f"{_CONTINUED if index else ''}{line}".rstrip() for line in piece.rows)
    return tuple(lines)


def _without_tags(grid: Grid) -> tuple[Grid, tuple[str, ...]]:
    """GRID with the tags of its rows apart, so they stand in a column of their own."""
    tags, rows = [], []
    for row in grid.rows:
        found = [item.label for cell in row for item in cell.items if isinstance(item, Tag)]
        tags.append(f"({found[0]})" if found else "")
        rows.append(tuple(Row(tuple(item for item in cell.items if not isinstance(item, Tag))) for cell in row))
    return Grid(grid.kind, tuple(rows), grid.columns, grid.verticals, grid.horizontals), tuple(tags)


def _grid_lines(grid: Grid, width: int) -> tuple[str, ...]:
    plain, tags = _without_tags(grid)
    laid = _laid_grid(plain)
    if laid.box.width <= width:
        rows = list(laid.box.rows)
        for base, tag in zip(laid.bases, tags, strict=True):
            rows[base] += f"{' ' * _TAG_GAP}{tag}" if tag else ""
        if max(map(cell_width, rows)) <= width:
            return tuple(row.rstrip() for row in rows)
    lines: list[str] = []
    before = 0
    for row in grid.rows:
        part = _row_lines(joined_cells(row), width)
        if before and max(before, len(part)) > 1:
            lines.append("")
        before = len(part)
        lines.extend(part)
    return tuple(lines)


@lru_cache(maxsize=LIMITS.formulas_cached_max)
def lay_out_math(source: str, width: int) -> Readable | AsWritten:
    """SOURCE (without its delimiters) as the rows of a display formula at most WIDTH cells wide."""
    try:
        tree = parse_math(source)
        lines = _row_lines(tree, width) if isinstance(tree, Row) else _grid_lines(tree, width)
    except Unreadable:
        return AsWritten(source.strip())
    return Readable(lines) if any(line.strip() for line in lines) else AsWritten(source.strip())
