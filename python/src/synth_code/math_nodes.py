"""What a formula is made of: the typed nodes `math_tree` reads and both renderings walk."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

__all__ = [
    "Accent", "Binom", "Boxed", "Brace", "Fence", "Frac", "Grid", "GridKind", "Kind", "Node", "Root", "Row",
    "Scripts", "Soft", "Space", "Sym", "Tag", "Text", "bare",
]


class Kind(Enum):
    """What a symbol does to the space around it (TeX's atom classes, and three of our own)."""

    ORDINARY = "ordinary"
    PREFIX = "prefix"  # binds to what follows: ∂ ∇ ¬ ∀
    SIGN = "sign"  # a plus or minus with nothing before it
    NAME = "name"  # log, max
    LARGE = "large"  # Σ ∫, and a name with limits
    BINARY = "binary"
    RELATION = "relation"
    OPEN = "open"
    CLOSE = "close"
    PUNCTUATION = "punctuation"
    FRACTION = "fraction"
    BAR = "bar"  # `|` until its neighbours say whether it opens, closes or relates


class GridKind(Enum):
    MATRIX = "matrix"
    CASES = "cases"
    ALIGNED = "aligned"
    GATHERED = "gathered"
    LIMITS = "limits"  # \substack


@dataclass(frozen=True, slots=True)
class Sym:
    text: str
    kind: Kind = Kind.ORDINARY
    limits: bool = False


@dataclass(frozen=True, slots=True)
class Text:
    """Words, with their own spaces."""

    text: str


@dataclass(frozen=True, slots=True)
class Soft:
    """A space in the source. TeX ignores it; between two symbols it is kept, to be easier to read."""


@dataclass(frozen=True, slots=True)
class Space:
    """An explicit space command."""

    cells: int


@dataclass(frozen=True, slots=True)
class Row:
    items: tuple[Node, ...]


@dataclass(frozen=True, slots=True)
class Scripts:
    base: Node
    sub: Row | None = None
    sup: Row | None = None
    primes: int = 0
    # The scripts stand below and above the base in a display formula.
    limits: bool = False


@dataclass(frozen=True, slots=True)
class Frac:
    top: Row
    bottom: Row


@dataclass(frozen=True, slots=True)
class Binom:
    top: Row
    bottom: Row


@dataclass(frozen=True, slots=True)
class Root:
    index: Row | None
    body: Row


@dataclass(frozen=True, slots=True)
class Fence:
    """A bracketed group; an empty side paints nothing (`\\left.`)."""

    open: str
    body: Row
    close: str


@dataclass(frozen=True, slots=True)
class Accent:
    mark: str
    body: Row


@dataclass(frozen=True, slots=True)
class Brace:
    body: Row
    over: bool
    label: Row | None = None


@dataclass(frozen=True, slots=True)
class Boxed:
    body: Row


@dataclass(frozen=True, slots=True)
class Tag:
    label: str


@dataclass(frozen=True, slots=True)
class Grid:
    kind: GridKind
    rows: tuple[tuple[Row, ...], ...]
    # One of `l`, `c`, `r` per column of an `array`; empty when the kind decides.
    columns: str = ""
    # Column and row positions with a rule before them.
    verticals: tuple[int, ...] = ()
    horizontals: tuple[int, ...] = ()


Node = (Sym | Text | Soft | Space | Row | Scripts | Frac | Binom | Root | Fence | Accent | Brace | Boxed | Tag | Grid)


def bare(node: Node | None) -> Node | None:
    """NODE without groups that hold only one thing."""
    while isinstance(node, Row):
        solid = [item for item in node.items if not isinstance(item, Soft)]
        if len(solid) != 1:
            return node
        node = solid[0]
    return node
