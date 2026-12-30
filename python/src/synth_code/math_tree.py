"""TeX formulas as a typed tree.

`parse_math` reads the whole formula or raises `Unreadable`: a dropped command changes what a
formula says, so nothing is ever read in part. `math_text` writes the tree on one line,
`math_layout` over several rows. Nothing is executed; the source and its nesting are bounded.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from functools import lru_cache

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
    Soft,
    Space,
    Sym,
    Tag,
    Text,
    bare,
)
from .math_spacing import folded

__all__ = ["Unreadable", "parse_math"]


class Unreadable(ValueError):
    """The formula uses something this reader does not know, or its groups do not close."""


_CHARS = LIMITS.formula_chars_max
_DEPTH = LIMITS.formula_depth_max
_TOKEN = re.compile(r"\\(?:operatorname|tag)\*|\\[A-Za-z]+|\\.|\s+|\d{1,3}(?:,\d{3})+(?![\d,])|\d+(?:\.\d+)?|:=|.", re.DOTALL)


def _pairs(table: str) -> dict[str, str]:
    words = table.split()
    return dict(zip(words[::2], words[1::2], strict=True))


_ORDINARY = _pairs("""
    alpha α beta β gamma γ delta δ epsilon ε varepsilon ε zeta ζ eta η theta θ vartheta ϑ iota ι kappa κ
    lambda λ mu μ nu ν xi ξ pi π varpi ϖ rho ρ varrho ϱ sigma σ varsigma ς tau τ upsilon υ phi φ varphi φ
    chi χ psi ψ omega ω Gamma Γ Delta Δ Theta Θ Lambda Λ Xi Ξ Pi Π Sigma Σ Upsilon Υ Phi Φ Psi Ψ Omega Ω
    infty ∞ ell ℓ hbar ℏ Re ℜ Im ℑ aleph ℵ emptyset ∅ varnothing ∅ top ⊤ bot ⊥ angle ∠ prime ′ imath ı jmath ȷ
    cdot · bullet • circ ∘ ast ∗ star ⋆ dagger † ddagger ‡ ldots … dots … dotsc … dotsb ⋯ cdots ⋯ vdots ⋮ ddots ⋱
    backslash \\ square □ Box □ triangle △ checkmark ✓ degree ° intercal ⊺ blacksquare ■ qed □ complement ∁ wp ℘
""")
_PREFIXES = _pairs("partial ∂ nabla ∇ neg ¬ lnot ¬ forall ∀ exists ∃ nexists ∄")
_LARGE = _pairs("""
    sum Σ prod ∏ coprod ∐ int ∫ iint ∬ iiint ∭ oint ∮ bigcup ⋃ bigcap ⋂ bigvee ⋁ bigwedge ⋀ bigoplus ⨁ bigotimes ⨂
    bigsqcup ⨆ biguplus ⨄
""")
_BINARY = _pairs("""
    times × div ÷ pm ± mp ∓ oplus ⊕ ominus ⊖ otimes ⊗ odot ⊙ wedge ∧ land ∧ vee ∨ lor ∨ cap ∩ cup ∪ setminus ∖
    uplus ⊎ sqcap ⊓ sqcup ⊔ ltimes ⋉ rtimes ⋊
""")
_RELATIONS = _pairs("""
    leq ≤ le ≤ leqslant ≤ geq ≥ ge ≥ geqslant ≥ neq ≠ ne ≠ ll ≪ gg ≫ approx ≈ equiv ≡ sim ∼ simeq ≃ cong ≅ propto ∝
    triangleq ≜ coloneqq ≔ doteq ≐ asymp ≍ in ∈ notin ∉ ni ∋ subset ⊂ subseteq ⊆ subsetneq ⊊ supset ⊃ supseteq ⊇
    supsetneq ⊋ sqsubseteq ⊑ sqsupseteq ⊒ perp ⊥ parallel ∥ models ⊨ vDash ⊨ vdash ⊢ dashv ⊣ Vdash ⊩
    to → rightarrow → leftarrow ← leftrightarrow ↔ mapsto ↦ longmapsto ⟼ longrightarrow ⟶ longleftarrow ⟵
    hookrightarrow ↪ twoheadrightarrow ↠ rightharpoonup ⇀ rightsquigarrow ⇝ implies ⇒ impliedby ⇐ iff ⇔
    Rightarrow ⇒ Leftarrow ⇐ Leftrightarrow ⇔ Longrightarrow ⟹ Longleftrightarrow ⟺ uparrow ↑ downarrow ↓ gets ←
    nearrow ↗ searrow ↘ rightrightarrows ⇉ preceq ⪯ succeq ⪰ prec ≺ succ ≻ preccurlyeq ≼ succcurlyeq ≽ precsim ≾
    succsim ≿ nsucc ⊁ nprec ⊀ lesssim ≲ gtrsim ≳ mid | nmid ∤ trianglelefteq ⊴
""")
_NAMES = frozenset("arccos arcsin arctan arg cos cosh cot coth csc deg dim exp hom ker lg ln log mod sec sin sinh tan tanh".split())
_LIMIT_NAMES = {
    **{name: name for name in "argmax argmin det gcd inf lim max min sup Pr".split()},
    "liminf": "lim inf", "limsup": "lim sup",
}
_SPACES = {
    "\\,": 1, "\\:": 1, "\\;": 1, "\\ ": 1, "~": 1, "\\!": 0, "\\quad": 2, "\\qquad": 4, "\\enspace": 1, "\\thinspace": 1,
    "\\medspace": 1, "\\thickspace": 1,
}
# Sizing and layout with no meaning of their own.
_IGNORED = frozenset(
    f"\\{name}" for name in
    "middle big Big bigg Bigg bigl bigr Bigl Bigr biggl biggr Biggl Biggr bigm Bigm displaystyle textstyle "
    "scriptstyle scriptscriptstyle nolimits nonumber notag mathstrut strut allowbreak".split()
)
_TEXT_FONTS = frozenset(f"\\{name}" for name in "text textrm textbf textit texttt textsf textnormal mbox hbox".split())
_PLAIN_FONTS = frozenset({"\\mathrm", "\\mathit", "\\mathnormal", "\\rm"})
_ALPHABETS = {
    "\\mathbb": "DOUBLE-STRUCK", "\\mathcal": "SCRIPT", "\\mathscr": "SCRIPT", "\\mathfrak": "FRAKTUR",
    "\\mathbf": "BOLD", "\\boldsymbol": "BOLD", "\\bm": "BOLD", "\\pmb": "BOLD", "\\mathsf": "SANS-SERIF",
    "\\mathtt": "MONOSPACE",
}
_ACCENTS = {
    "\\hat": "\u0302", "\\widehat": "\u0302", "\\bar": "\u0304", "\\overline": "\u0304", "\\tilde": "\u0303",
    "\\widetilde": "\u0303", "\\vec": "\u20d7", "\\overrightarrow": "\u20d7", "\\dot": "\u0307", "\\ddot": "\u0308",
    "\\check": "\u030c", "\\breve": "\u0306", "\\mathring": "\u030a", "\\underline": "\u0332",
}
_OPENING = {"(": "(", "[": "[", "\\{": "{", "\\lbrace": "{", "\\lbrack": "[", "\\langle": "⟨", "\\lfloor": "⌊",
            "\\lceil": "⌈", "\\lvert": "|", "\\lVert": "‖"}
_CLOSING = {")": ")", "]": "]", "\\}": "}", "\\rbrace": "}", "\\rbrack": "]", "\\rangle": "⟩", "\\rfloor": "⌋",
            "\\rceil": "⌉", "\\rvert": "|", "\\rVert": "‖"}
_BARS = {"|": "|", "\\vert": "|", "\\|": "‖", "\\Vert": "‖"}
_ARROWS = {"\\xrightarrow": "→", "\\xleftarrow": "←", "\\xRightarrow": "⇒"}
_MATRICES = {"matrix": ("", ""), "smallmatrix": ("", ""), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"),
             "Bmatrix": ("{", "}"), "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"), "array": ("", "")}
_ALIGNED = frozenset({"aligned", "align", "align*", "split", "alignedat", "flalign", "flalign*"})
_GATHERED = frozenset({"gather", "gather*", "gathered", "equation", "equation*", "multline", "multline*"})
_ROW_SPACE = re.compile(r"\[-?[\d.]+\s*(?:pt|em|ex|mm|cm|in)\]")
_LABEL = re.compile(r"\\label\s*\{[^{}]*\}")
_ROW_ENDS = frozenset({"&", "\\\\", "\\cr", "}", "\\end", "\\right", ""})
# Two glyphs TeX tells apart; only a formula that uses both needs both here.
_VARIANTS = {"\\epsilon": ("\\varepsilon", "ϵ"), "\\phi": ("\\varphi", "ϕ")}


@lru_cache(maxsize=1024)
def _letter(alphabet: str, char: str) -> str:
    """One letter of a mathematical alphabet, by its Unicode name; anything but a letter or digit is itself."""
    if not char.isalnum():
        return char
    name = re.sub(r"(?:LATIN|GREEK) |LETTER ", "", unicodedata.name(char))
    # Letters Unicode had before these alphabets keep their own names: ℝ, ℒ, ℭ.
    older = "BLACK-LETTER" if alphabet == "FRAKTUR" else alphabet
    for full in (f"MATHEMATICAL {alphabet} {name}", f"{older} {name}"):
        try:
            return unicodedata.lookup(full)
        except KeyError:
            continue
    raise Unreadable(f"no {alphabet} {char}")


class _Reader:
    def __init__(self, source: str) -> None:
        self.tokens = _TOKEN.findall(source)
        self.at = 0
        self.depth = 0
        self.alphabet = ""
        present = set(self.tokens)
        self.variants = {name: glyph for name, (other, glyph) in _VARIANTS.items() if {name, other} <= present}

    def peek(self) -> str:
        return self.tokens[self.at] if self.at < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        self.at += 1
        return token

    def skip_space(self) -> None:
        while self.peek().isspace():
            self.at += 1

    def expect(self, token: str) -> None:
        if self.take() != token:
            raise Unreadable(f"missing {token}")

    def literal(self) -> str:
        """The next brace group exactly as written, for text and environment names."""
        self.skip_space()
        self.expect("{")
        start, depth = self.at, 1
        while depth:
            token = self.take()
            if not token:
                raise Unreadable("open group")
            depth += (token == "{") - (token == "}")
        return "".join(self.tokens[start:self.at - 1])

    def argument(self) -> Row:
        """The next group or single token, read."""
        self.skip_space()
        token = self.peek()
        if token == "{":
            self.at += 1
            row = self.row()
            self.expect("}")
            return row
        if token in _ROW_ENDS or token in "^_'":
            raise Unreadable("missing argument")
        if token[0].isdigit() and len(token) > 1:
            # `x^12` raises only the 1.
            self.tokens[self.at:self.at + 1] = token
        node = self.atom()
        return Row((node,))

    def filled(self) -> Row:
        """An argument that must hold something: half a fraction says nothing."""
        row = self.argument()
        if bare(row) == Row(()):
            raise Unreadable("empty argument")
        return row

    def option(self) -> Row | None:
        """The next bracket group, read."""
        self.skip_space()
        if self.peek() != "[":
            return None
        self.at += 1
        items = self.items("]")
        self.expect("]")
        return Row(items)

    def row(self) -> Row:
        return Row(folded(self.items("")))

    def items(self, end: str) -> tuple[Node, ...]:
        """Everything up to END or the end of the row, which is left for the caller."""
        self.depth += 1
        if self.depth > _DEPTH:
            raise Unreadable("nested too deeply")
        out: list[Node] = []
        while (token := self.peek()) not in _ROW_ENDS and token != end:
            if token in {"^", "_", "'", "\\limits"}:
                self.at += 1
                self.script(token, out)
                continue
            node = self.atom()
            if node is not None:
                out.append(node)
        self.depth -= 1
        return tuple(out)

    def script(self, token: str, out: list[Node]) -> None:
        """Attach a script to the last symbol of OUT."""
        while out and isinstance(out[-1], Soft):
            out.pop()
        base = out.pop() if out else Sym("")
        if isinstance(base, Brace) and token == ("^" if base.over else "_") and base.label is None:
            out.append(replace(base, label=self.argument()))
            return
        if not isinstance(base, Scripts):
            base = Scripts(base, limits=isinstance(base, Sym) and base.limits)
        if token == "\\limits":
            out.append(replace(base, limits=True))
        elif token == "'":
            if base.sup is not None:
                raise Unreadable("prime after a superscript")
            out.append(replace(base, primes=base.primes + 1))
        elif token == "^":
            script = self.argument()
            inner = bare(script)
            if base.sup is not None:
                raise Unreadable("double superscript")
            if isinstance(inner, Sym) and inner.text == "′":
                out.append(replace(base, primes=base.primes + 1))
            else:
                out.append(replace(base, sup=script))
        else:
            if base.sub is not None:
                raise Unreadable("double subscript")
            out.append(replace(base, sub=self.argument()))

    def atom(self) -> Node | None:
        """The next symbol or structure; None for a command that paints nothing."""
        token = self.take()
        if token.isspace():
            return Soft()
        if token in _SPACES:
            return Space(_SPACES[token])
        if token == "{":
            row = self.row()
            self.expect("}")
            return row
        if token in _OPENING:
            return Sym(_OPENING[token], Kind.OPEN)
        if token in _CLOSING:
            return Sym(_CLOSING[token], Kind.CLOSE)
        if token in _BARS:
            return Sym(_BARS[token], Kind.BAR)
        if token in {"+", "-"}:
            return Sym("−" if token == "-" else token, Kind.BINARY)
        if token in {"=", "<", ">", ":", ":="}:
            return Sym(token, Kind.RELATION)
        if token in {",", ";"}:
            return Sym(token, Kind.PUNCTUATION)
        if token.startswith("\\"):
            return self.command(token)
        if token in "$%#" or unicodedata.category(token[0]) in {"Cc", "Cf", "Mn"}:
            raise Unreadable(f"character {token!r}")
        return Sym(self.styled(token))

    def styled(self, text: str) -> str:
        return "".join(_letter(self.alphabet, char) for char in text) if self.alphabet else text

    def command(self, token: str) -> Node | None:
        name = token[1:]
        if token in _IGNORED:
            return None
        if token in self.variants:
            return Sym(self.variants[token])
        if name in _ORDINARY:
            return Sym(self.styled(_ORDINARY[name]))
        for table, kind in ((_PREFIXES, Kind.PREFIX), (_BINARY, Kind.BINARY), (_RELATIONS, Kind.RELATION)):
            if name in table:
                return Sym(table[name], kind)
        if name in _LARGE:
            return Sym(_LARGE[name], Kind.LARGE, limits=True)
        if name in _NAMES:
            return Sym(name, Kind.NAME)
        if name in _LIMIT_NAMES:
            return Sym(_LIMIT_NAMES[name], Kind.NAME, limits=True)
        if token in {"\\$", "\\%", "\\#", "\\&", "\\_"}:
            return Sym(name)
        if name == "colon":
            return Sym(":", Kind.PUNCTUATION)
        if token in _TEXT_FONTS:
            return self.words(self.literal())
        if token in {"\\operatorname", "\\operatorname*"}:
            words = re.sub(r"\\[,;: ]|~", " ", self.literal())
            if not re.fullmatch(r"[\w .\-]+", words) or "_" in words:
                raise Unreadable("operator name")
            return Sym(words.strip(), Kind.NAME, limits=token.endswith("*"))
        return self.structure(token, name)

    def structure(self, token: str, name: str) -> Node | None:
        if token in _PLAIN_FONTS or token in _ALPHABETS:
            outer, self.alphabet = self.alphabet, _ALPHABETS.get(token, "")
            row = self.argument()
            self.alphabet = outer
            letters = [item.text for item in row.items if isinstance(item, Sym) and item.text.isalnum()]
            # `\mathrm{Var}` is one word.
            return Text("".join(letters)) if token == "\\mathrm" and len(letters) == len(row.items) > 1 else row
        if token in _ACCENTS:
            return Accent(_ACCENTS[token], self.argument())
        if name in {"frac", "dfrac", "tfrac", "cfrac"}:
            return Frac(self.filled(), self.filled())
        if name in {"binom", "dbinom", "tbinom"}:
            return Binom(self.filled(), self.filled())
        if name == "sqrt":
            return Root(self.option(), self.filled())
        if name in {"overset", "stackrel", "underset"}:
            mark, base = self.argument(), self.argument()
            inner = bare(base) or base
            return Scripts(inner, limits=True, **{"sub" if name == "underset" else "sup": mark})
        if token in _ARROWS:
            below, above = self.option(), self.argument()
            return Scripts(Sym(_ARROWS[token], Kind.RELATION), sub=below, sup=above if above.items else None, limits=True)
        if name in {"underbrace", "overbrace"}:
            return Brace(self.argument(), over=name == "overbrace")
        if name in {"boxed", "fbox"}:
            return Boxed(self.argument())
        if name in {"tag", "tag*"}:
            return Tag(self.literal().strip("$ "))
        if name == "not":
            return self.negated()
        if name == "pmod":
            return Row((Space(1), Fence("(", Row((Sym("mod", Kind.NAME), *self.argument().items)), ")")))
        if name == "bmod":
            return Sym("mod", Kind.BINARY)
        if name == "substack":
            self.skip_space()
            self.expect("{")
            grid = self.grid(GridKind.LIMITS)
            self.expect("}")
            return grid
        if name == "left":
            return self.fence()
        if name == "begin":
            return self.environment()
        raise Unreadable(name)

    def negated(self) -> Sym:
        inner = bare(self.argument())
        if not isinstance(inner, Sym) or inner.kind is not Kind.RELATION or len(inner.text) != 1:
            raise Unreadable("not")
        return replace(inner, text=unicodedata.normalize("NFC", inner.text + "\u0338"))

    def words(self, source: str) -> Node:
        """Text with formulas inside it: `if $x > 0$`."""
        out: list[Node] = []
        for index, part in enumerate(re.split(r"(?<!\\)\$", source)):
            if index % 2:
                out.append(_Reader(part).whole())
                continue
            part = re.sub(r"\\text(?:bf|it|rm|sf|tt)?\{([^{}\\]*)\}", r"\1", part)
            part = re.sub(r"\\([%&_#$ ])", r"\1", part).replace("~", " ").replace("--", "–")
            part = re.sub(r"\\[,;]", " ", part)
            if re.search(r"[\\{}]", part):
                raise Unreadable("command in text")
            if part:
                out.append(Text(re.sub(r"\s+", " ", part)))
        if source.count("$") % 2 and "\\$" not in source:
            raise Unreadable("open formula in text")
        return out[0] if len(out) == 1 else Row(tuple(out))

    def delimiter(self) -> str:
        self.skip_space()
        token = self.take()
        if token == ".":
            return ""
        for table in (_OPENING, _CLOSING, _BARS, {"<": "⟨", ">": "⟩", "/": "/"}):
            if token in table:
                return table[token]
        raise Unreadable(f"delimiter {token}")

    def fence(self) -> Fence:
        opening = self.delimiter()
        body = self.row()
        self.expect("\\right")
        return Fence(opening, body, self.delimiter())

    def environment(self) -> Node:
        name = self.literal()
        columns, verticals = "", ()
        if name in {"array", "alignedat"}:
            spec = self.literal().replace(" ", "")
            if name == "array":
                columns, verticals = _column_spec(spec)
        if name in _MATRICES:
            grid = self.grid(GridKind.MATRIX)
            opening, closing = _MATRICES[name]
            node: Node = replace(grid, columns=columns, verticals=verticals)
            node = Fence(opening, Row((node,)), closing) if opening else node
        elif name in {"cases", "dcases", "rcases"}:
            grid = self.grid(GridKind.CASES)
            node = Fence("", Row((grid,)), "}") if name == "rcases" else Fence("{", Row((grid,)), "")
        elif name in _ALIGNED or name in _GATHERED:
            node = self.grid(GridKind.ALIGNED if name in _ALIGNED else GridKind.GATHERED)
        else:
            raise Unreadable(f"environment {name}")
        self.expect("\\end")
        if self.literal() != name:
            raise Unreadable(f"environment {name} does not end")
        return node

    def grid(self, kind: GridKind) -> Grid:
        """Rows of cells up to the end of the group or environment."""
        rows: list[tuple[Row, ...]] = []
        rules: list[int] = []
        cells: list[Row] = []
        while True:
            self.skip_space()
            while not cells and self.peek() in {"\\hline", "\\midrule", "\\toprule", "\\bottomrule"}:
                self.at += 1
                rules.append(len(rows))
                self.skip_space()
            cells.append(self.row())
            token = self.peek()
            if token == "&":
                self.at += 1
                continue
            if any(bare(cell) != Row(()) for cell in cells):
                rows.append(tuple(cells))
            elif token in {"\\\\", "\\cr"}:
                rows.append(())
            cells = []
            if token not in {"\\\\", "\\cr"}:
                break
            self.at += 1
            if (skip := _ROW_SPACE.match("".join(self.tokens[self.at:self.at + _DEPTH]))) is not None:
                length = 0
                while length < skip.end():
                    length += len(self.take())
        while rows and not rows[-1]:
            rows.pop()
        if not rows:
            raise Unreadable("empty environment")
        return Grid(kind, tuple(row for row in rows if row) if kind is not GridKind.MATRIX else tuple(rows),
                    horizontals=tuple(rules))

    def whole(self) -> Row:
        row = self.row()
        if self.peek():
            raise Unreadable(f"unmatched {self.peek()}")
        return row


def _column_spec(spec: str) -> tuple[str, tuple[int, ...]]:
    if not re.fullmatch(r"[lcr|]+", spec):
        raise Unreadable(f"columns {spec}")
    columns, verticals = "", []
    for char in spec:
        if char == "|":
            verticals.append(len(columns))
        else:
            columns += char
    return columns, tuple(dict.fromkeys(verticals))


@lru_cache(maxsize=LIMITS.formulas_cached_max)
def parse_math(source: str) -> Row | Grid:
    """SOURCE, without its delimiters, as a tree: a `Grid` when it has several rows."""
    if len(source) > _CHARS:
        raise Unreadable("too long")
    reader = _Reader(_LABEL.sub("", source))
    grid = reader.grid(GridKind.ALIGNED)
    if reader.peek():
        raise Unreadable(f"unmatched {reader.peek()}")
    if len(grid.rows) > 1 or len(grid.rows[0]) > 1:
        return grid
    row = grid.rows[0][0]
    inner = bare(row)
    solid = [item for item in row.items if not isinstance(item, Soft)]
    if isinstance(inner, Grid) and inner.kind in {GridKind.ALIGNED, GridKind.GATHERED} and len(solid) == 1:
        return inner if len(inner.rows) > 1 or len(inner.rows[0]) > 1 else inner.rows[0][0]
    return row
