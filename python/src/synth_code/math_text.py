"""TeX formulas as one line of Unicode text for a terminal, which has no formula renderer.

`read_math` either reads the whole formula or returns the source as written: a formula
with an unknown command is never shown half converted, because a dropped command changes
what the formula says. A display formula that needs several rows is `math_layout`'s.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from .cells import graphemes
from .limits import LIMITS
from .math_nodes import (
    Accent,
    Binom,
    Boxed,
    Fence,
    Frac,
    Grid,
    GridKind,
    Kind,
    Node,
    Root,
    Row,
    Scripts,
    Space,
    Sym,
    Tag,
    Text,
    bare,
)
from .math_spacing import Placed, spaced
from .math_tree import Unreadable, parse_math

__all__ = ["AsWritten", "Readable", "accented", "is_clear", "joined_cells", "one_line", "placed_text", "primes", "read_math", "row_text", "unicode_script"]


@dataclass(frozen=True, slots=True)
class Readable:
    """The formula in Unicode, one entry per displayed line."""

    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AsWritten:
    """Named absence: the TeX uses something this reader does not know, so it stays as written."""

    source: str


_SUPERSCRIPT = dict(zip(
    "0123456789+−=()abcdefghijklmnoprstuvwxyzABDEGHIJKLMNOPRTUVWβγδθ*∗⋆†‡∘⊤⊺,",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂᵝᵞᵟᶿ**⋆†‡°ᵀᵀ,", strict=True,
))
_SUBSCRIPT = dict(zip("0123456789+−=()aehijklmnoprstuvxβγρφχ,", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓᵦᵧᵨᵩᵪ,", strict=True))
_ROOTS = {"": "√", "2": "√", "3": "∛", "4": "∜"}
_LINE = "\u0305"  # joins across letters: A̅B̅
_BAR = "\u0304"
_PRIMES = ("", "′", "″", "‴")
_SIGNS = frozenset("+−±∓")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_OPERANDS_BEFORE = frozenset({Kind.ORDINARY, Kind.CLOSE, Kind.NAME, Kind.LARGE, Kind.FRACTION, Kind.PREFIX})
_OPERANDS_AFTER = frozenset({Kind.ORDINARY, Kind.OPEN, Kind.NAME, Kind.LARGE, Kind.FRACTION, Kind.PREFIX})
# A fraction next to one of these stands alone; a wider space separates too.
_APART = 2


def unicode_script(script: Row, *, above: bool) -> str | None:
    """SCRIPT in Unicode's own small characters, or None when one of them does not exist."""
    text = row_text(script, tight=True).replace(" ", "")
    table = _SUPERSCRIPT if above else _SUBSCRIPT
    if not text or text.startswith(",") or text.endswith(",") or not all(char in table for char in text):
        return None
    return "".join(table[char] for char in text)


def _script(script: Row, *, above: bool, last: bool) -> str:
    small = unicode_script(script, above=above)
    if small is not None:
        return small
    text = row_text(script, tight=True).strip()
    if not text:
        raise Unreadable("empty script")
    inner = bare(script)
    single = len(text) == 1 or (isinstance(inner, Text) and text.isalnum()) or _NUMBER.fullmatch(text) or (
        # `f^{(α)}` is a derivative and keeps its own brackets; `f^α` is a power.
        isinstance(inner, Fence) and inner.open == "(" and len(row_text(inner.body)) == 1
    )
    mark = "^" if above else "_"
    return f"{mark}{text}" if single and last else f"{mark}({text})"


def _scripts(node: Scripts) -> str:
    if isinstance(node.base, Sym) and node.base.kind is Kind.RELATION and node.limits:
        # `→` with letters above it: written after it, and set apart from what follows.
        base = node.base.text
    else:
        inner = bare(node.base)
        base = _text(node.base) if inner is not None else ""
        if isinstance(inner, (Scripts, Frac, Root)) or (isinstance(inner, Binom) and node.sup):
            base = f"({base})"
    sub = _script(node.sub, above=False, last=node.sup is None) if node.sub is not None else ""
    sup = _script(node.sup, above=True, last=True) if node.sup is not None else ""
    return f"{base}{primes(node.primes)}{sub}{sup}"


def _atoms(row: Row) -> list[Node]:
    return [item.node for item in spaced(row.items)]


def primes(count: int) -> str:
    """`f″` in Unicode's own signs; more than three are counted out."""
    return _PRIMES[count] if count < len(_PRIMES) else "′" * count


def _is_call(atoms: list[Node]) -> bool:
    """`P(B)`: one name and its bracket, which may stand under a `/` as it is. `a(b + c)` may be a product."""
    if len(atoms) != 2 or not isinstance(atoms[1], Fence) or atoms[1].open not in {"(", "["}:
        return False
    signs = any(isinstance(item, Sym) and item.text in _SIGNS for item in _atoms(atoms[1].body)[1:])
    return not signs and isinstance(atoms[0], (Sym, Text, Scripts, Accent))


def _is_slash(node: Node) -> bool:
    return isinstance(node, Sym) and node.text == "/"


def _ends_open(text: str) -> bool:
    """TEXT ends in a script Unicode has no small form for, which would swallow what follows: `e^α`."""
    return re.search(r"[\^_][^\s()]+$", text) is not None


def _operand(row: Row, *, below: bool) -> str:
    """ROW as one side of `/` or under `√`: bare when it can only be read one way, else in brackets."""
    inner = bare(row)
    text = _text(row).strip()
    if not text:
        raise Unreadable("empty operand")
    atoms = _atoms(row) if inner is row else [inner]
    if len(atoms) == 1:
        simple = isinstance(inner, (Sym, Text, Accent, Scripts, Root, Binom, Boxed)) or (
            isinstance(inner, Fence) and bool(inner.open and inner.close)
        )
        # A script Unicode does not have would swallow the slash.
        loose = isinstance(inner, Scripts) and _ends_open(text)
        spaced_out = " " in (text if not isinstance(inner, Scripts) or not isinstance(bare(inner.base), Fence) else "")
        return text if simple and not (loose and not below) and not spaced_out else f"({text})"
    if below:
        first, last = atoms[0], atoms[-1]
        one = len(atoms) == 2 and " " not in text and (
            # `dx`, `∂x` and `n!` are one thing under the slash.
            (isinstance(first, Sym) and first.text in {"d", "∂"}) or (isinstance(last, Sym) and last.text == "!"))
        return text if one or _is_call(atoms) else f"({text})"
    # A product over the slash reads the same with or without brackets; a sum, a space or an open exponent does not.
    plain = all(isinstance(atom, (Sym, Scripts, Accent, Fence, Text)) and not _is_slash(atom) for atom in atoms)
    joined = all(item.gap == 0 and item.left not in {Kind.BINARY, Kind.RELATION} for item in spaced(row.items))
    return text if plain and joined and not re.search(r"[\^_]", text) else f"({text})"


def _root(node: Root) -> str:
    index = _text(node.index).strip() if node.index is not None else ""
    sign = _ROOTS.get(index)
    if sign is None:
        small = unicode_script(node.index, above=True) if node.index is not None else None
        if small is None:
            raise Unreadable(f"root {index}")
        sign = f"{small}√"
    inner = bare(node.body)
    text = _text(node.body).strip()
    if not text:
        raise Unreadable("empty root")
    closed = isinstance(inner, Fence) and inner.open == "("
    # `√x²` would read as (√x)².
    single = isinstance(inner, Sym) or _NUMBER.fullmatch(text) or (
        isinstance(inner, Scripts) and inner.sup is None and not inner.primes and "_" not in text)
    return f"{sign}{text}" if closed or single or isinstance(inner, Accent) else f"{sign}({text})"


def accented(mark: str, text: str) -> str | None:
    """TEXT with MARK over all of it in one row, or None when Unicode cannot say that clearly."""
    clusters = [cluster for cluster, _ in graphemes(text)]
    if len(clusters) == 1:
        return unicodedata.normalize("NFC", text + mark)
    if mark in {_BAR, "\u0332"} and clusters and " " not in text:
        return "".join(cluster + (_LINE if mark == _BAR else mark) for cluster in clusters)
    return None


def _accent(node: Accent) -> str:
    inner = bare(node.body)
    if isinstance(inner, Scripts) and accented(node.mark, _text(inner.base)) and not isinstance(bare(inner.base), Row):
        # `\hat{x_i}` paints as `\hat{x}_i` does.
        return _scripts(Scripts(Accent(node.mark, Row((inner.base,))), inner.sub, inner.sup, inner.primes, inner.limits))
    text = _text(node.body).strip()
    if not text:
        raise Unreadable("empty accent")
    whole = accented(node.mark, text)
    # The mark sits on the closing bracket: it belongs to the group, not to its last letter.
    return whole if whole is not None else f"({text}){node.mark}"


def _text(node: Node) -> str:
    match node:
        case Sym(text=text) | Text(text=text):
            return text
        case Row():
            return row_text(node)
        case Scripts():
            return _scripts(node)
        case Frac(top=top, bottom=bottom):
            return f"{_operand(top, below=False)}/{_operand(bottom, below=True)}"
        case Binom(top=top, bottom=bottom):
            return f"C({row_text(top).strip()}, {row_text(bottom).strip()})"
        case Root():
            return _root(node)
        case Fence(open=opening, body=body, close=closing):
            return f"{opening}{row_text(body).strip()}{closing}"
        case Accent():
            return _accent(node)
        case Boxed(body=body):
            return row_text(body)
        case Tag(label=label):
            return f"({label})"
        case Grid(kind=GridKind.LIMITS, rows=rows):
            return ", ".join(row_text(Row(tuple(item for cell in row for item in cell.items)), tight=True).strip() for row in rows)
    raise Unreadable(f"{type(node).__name__} needs several rows")


def joined_cells(cells: tuple[Row, ...]) -> Row:
    """One row of an aligned formula without its columns; every second `&` starts another formula."""
    out: list[Node] = []
    for column, cell in enumerate(cells):
        if column and column % 2 == 0:
            out.append(Space(_APART))
        out.extend(cell.items)
    return Row(tuple(out))


def _multiplied(placed: tuple[Placed, ...], index: int) -> bool:
    """Whether something multiplies the fraction at INDEX: `(1/n) Σ` is not `1/(n Σ)`."""
    before = placed[index - 1] if index and placed[index].gap < _APART else None
    after = placed[index + 1] if index + 1 < len(placed) and placed[index + 1].gap < _APART else None
    return (before is not None and before.right in _OPERANDS_BEFORE and not isinstance(before.node, Text)) or (
        after is not None and after.left in _OPERANDS_AFTER and not isinstance(after.node, (Text, Tag)))


def _is_fraction(node: Node) -> bool:
    return isinstance(bare(node), Frac)


# Each level of nesting asks for the text of the level below more than once.
@lru_cache(maxsize=LIMITS.formulas_cached_max)
def row_text(row: Row, *, tight: bool = False, continued: bool = False) -> str:
    """ROW on one line. Raises `Unreadable` for what needs several rows."""
    return placed_text(spaced(row.items, tight=tight, continued=continued), tight=tight)


def placed_text(placed: tuple[Placed, ...], *, tight: bool = False) -> str:
    """Neighbours of one row on one line."""
    out: list[str] = []
    for index, item in enumerate(placed):
        if isinstance(item.node, Row) and tight:
            text = row_text(item.node, tight=True)
        else:
            text = _text(item.node)
        if _is_fraction(item.node) and _multiplied(placed, index):
            text = f"({text})"
        gap = item.gap
        if gap == 0 and out and item.left in _OPERANDS_AFTER and _ends_open(out[-1]):
            # `e^α x`: without the space the x would join the exponent. `f_X(x)` is clear as it is.
            gap = int(item.left is not Kind.OPEN or out[-1].rfind("^") > out[-1].rfind("_"))
        out.append(" " * gap + text)
    return "".join(out)


def _clear(node: Node | None) -> bool:
    match node:
        case None | Sym() | Text() | Tag() | Space():
            return True
        case Row():
            return is_clear(node)
        case Scripts(base=base, sub=sub, sup=sup, limits=limits):
            stacked = limits and _text(base) in {"→", "←", "⇒", "="}
            return not stacked and _clear(base) and not isinstance(bare(base), (Frac, Root, Scripts)) and all(
                script is None or unicode_script(script, above=above) is not None
                for script, above in ((sub, False), (sup, True)))
        case Frac(top=top, bottom=bottom):
            return all(isinstance(bare(side), (Sym, Scripts, Accent)) and _clear(bare(side)) for side in (top, bottom))
        case Root(body=body):
            return _clear(body)
        case Fence(body=body):
            return _clear(body)
        case Accent(mark=mark, body=body):
            inner = bare(body)
            return accented(mark, _text(body).strip()) is not None or (isinstance(inner, Scripts) and _clear(inner))
    return False


@lru_cache(maxsize=LIMITS.formulas_cached_max)
def is_clear(row: Row) -> bool:
    """Whether the one-line form of ROW reads as well as a typeset one."""
    placed = spaced(row.items)
    try:
        return all(
            _clear(item.node) and not (_is_fraction(item.node) and _multiplied(placed, index))
            for index, item in enumerate(placed)
        )
    except Unreadable:
        return False


def one_line(lines: tuple[str, ...]) -> str:
    """The rows of an aligned formula in running text: `a = b; c = d`, and `a = b = c` when one goes on."""
    out = lines[0]
    for line in lines[1:]:
        goes_on = not (line[0].isalnum() or line[0] in "([{⟨|‖√∂∇Σ∏∫−") or out[-1] in ",;=+−"
        out += f"{' ' if goes_on else '; '}{line}"
    return out


@lru_cache(maxsize=LIMITS.formulas_cached_max)
def read_math(source: str) -> Readable | AsWritten:
    """SOURCE (without its delimiters) as Unicode lines, or as written when any part is unknown."""
    try:
        tree = parse_math(source)
        if isinstance(tree, Row):
            lines = (row_text(tree).strip(),)
        elif tree.kind in {GridKind.ALIGNED, GridKind.GATHERED}:
            lines = tuple(
                row_text(joined_cells(row), continued=not row[0].items).strip()
                for row in tree.rows
            )
        else:
            return AsWritten(source.strip())
    except Unreadable:
        return AsWritten(source.strip())
    return Readable(lines) if all(lines) else AsWritten(source.strip())
