"""TeX formulas as one line of Unicode text for a terminal, which has no formula renderer.

`read_math` either reads the whole formula or returns the source as written: a formula
with an unknown command is never shown half converted, because a dropped command changes
what the formula says.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from .limits import LIMITS

__all__ = ["AsWritten", "Readable", "read_math"]


@dataclass(frozen=True, slots=True)
class Readable:
    """The formula in Unicode, one entry per displayed line."""

    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AsWritten:
    """Named absence: the TeX uses something this reader does not know, so it stays as written."""

    source: str


class _Unreadable(ValueError):
    """The formula cannot be read; `read_math` turns this into `AsWritten`."""


_TOKEN = re.compile(r"\\[A-Za-z]+\*?|\\.|\s+|.", re.DOTALL)
# A longer or deeper formula is shown as written.
_CHARS = LIMITS.formula_chars_max
_DEPTH = LIMITS.formula_depth_max

_SYMBOLS = {
    name: symbol
    for line in """
    alpha α beta β gamma γ delta δ epsilon ε varepsilon ε zeta ζ eta η theta θ vartheta ϑ iota ι kappa κ
    lambda λ mu μ nu ν xi ξ pi π varpi ϖ rho ρ varrho ϱ sigma σ varsigma ς tau τ upsilon υ phi φ varphi φ
    chi χ psi ψ omega ω Gamma Γ Delta Δ Theta Θ Lambda Λ Xi Ξ Pi Π Sigma Σ Upsilon Υ Phi Φ Psi Ψ Omega Ω
    sum Σ prod ∏ coprod ∐ int ∫ iint ∬ iiint ∭ oint ∮ partial ∂ nabla ∇ infty ∞ ell ℓ hbar ℏ Re ℜ Im ℑ
    aleph ℵ emptyset ∅ varnothing ∅ forall ∀ exists ∃ nexists ∄ neg ¬ lnot ¬ top ⊤ bot ⊥ angle ∠ prime ′
    cdot · bullet • circ ∘ ast ∗ star ⋆ dagger † ldots … dots … cdots ⋯ vdots ⋮ ddots ⋱ colon : backslash \\
    lfloor ⌊ rfloor ⌋ lceil ⌈ rceil ⌉ langle ⟨ rangle ⟩ vert | lvert | rvert | mid | Vert ‖ lVert ‖ rVert ‖
    lbrace { rbrace } lbrack [ rbrack ] square □ triangle △ checkmark ✓ degree ° intercal ⊺
    """.strip().splitlines()
    for name, symbol in zip(line.split()[::2], line.split()[1::2], strict=True)
}
# Operators that read with a space on both sides.
_SPACED = {
    name: symbol
    for line in """
    times × div ÷ pm ± mp ∓ oplus ⊕ otimes ⊗ odot ⊙ wedge ∧ land ∧ vee ∨ lor ∨ cap ∩ cup ∪ setminus ∖
    leq ≤ le ≤ geq ≥ ge ≥ neq ≠ ne ≠ ll ≪ gg ≫ approx ≈ equiv ≡ sim ∼ simeq ≃ cong ≅ propto ∝ triangleq ≜
    coloneqq ≔ in ∈ notin ∉ ni ∋ subset ⊂ subseteq ⊆ supset ⊃ supseteq ⊇ perp ⊥ parallel ∥ models ⊨ vdash ⊢
    to → rightarrow → leftarrow ← leftrightarrow ↔ mapsto ↦ longrightarrow ⟶ implies ⇒ impliedby ⇐ iff ⇔
    Rightarrow ⇒ Leftarrow ⇐ Leftrightarrow ⇔ uparrow ↑ downarrow ↓ gets ← preceq ⪯ succeq ⪰ prec ≺ succ ≻
    """.strip().splitlines()
    for name, symbol in zip(line.split()[::2], line.split()[1::2], strict=True)
}
# These bind to the symbol after them, so the space that ends the command is not shown.
_DIFFERENTIALS = frozenset({"partial", "nabla"})
_FUNCTIONS = frozenset(
    "arccos arcsin arctan arg argmax argmin cos cosh cot csc deg det dim exp gcd hom inf ker lg lim liminf "
    "limsup ln log max min mod Pr sec sin sinh sup tan tanh".split()
)
_SPACES = {
    "\\,": " ", "\\:": " ", "\\;": " ", "\\ ": " ", "\\!": "", "\\quad": "  ", "\\qquad": "    ",
    "\\enspace": " ", "\\thinspace": " ", "~": " ",
}
# Sizing and layout with no meaning of their own.
_IGNORED = frozenset(
    f"\\{name}" for name in
    "left right middle big Big bigg Bigg bigl bigr Bigl Bigr biggl biggr Biggl Biggr displaystyle textstyle "
    "scriptstyle limits nolimits nonumber notag".split()
)
_TEXT_FONTS = frozenset(
    f"\\{name}" for name in
    "text textrm textbf textit texttt textsf mathrm mathbf mathit mathsf mathtt boldsymbol bm operatorname "
    "operatorname* mbox pmb".split()
)
_ACCENTS = {
    "\\hat": "\u0302", "\\widehat": "\u0302", "\\bar": "\u0304", "\\overline": "\u0304", "\\tilde": "\u0303",
    "\\widetilde": "\u0303", "\\vec": "\u20d7", "\\dot": "\u0307", "\\ddot": "\u0308", "\\check": "\u030c",
}
_ALPHABETS = {"\\mathbb": "DOUBLE-STRUCK", "\\mathcal": "SCRIPT", "\\mathscr": "SCRIPT", "\\mathfrak": "FRAKTUR"}
_ROOTS = {"": "√", "2": "√", "3": "∛", "4": "∜"}
_SUPERSCRIPT = dict(zip(
    "0123456789+−=()abcdefghijklmnoprstuvwxyzTβγδθ′*",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻᵀᵝᵞᵟᶿ′*", strict=True,
))
_SUBSCRIPT = dict(zip("0123456789+−=()aehijklmnoprstuvxβγρφχ", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓᵦᵧᵨᵩᵪ", strict=True))
_ENVIRONMENTS = frozenset({"aligned", "align", "align*", "equation", "equation*", "gather", "gathered", "split"})
_RELATIONS = frozenset("=<>")
_JOINS = frozenset("+-")
_OPENERS = frozenset("({[^_=<>,&|+-")
_CLOSERS = frozenset(")}],.;:=<>&|+-^/")


def _script(text: str, table: dict[str, str], mark: str) -> str:
    text = text.strip()
    if not text:
        raise _Unreadable("empty script")
    compact = text.replace(" ", "")
    if all(char in table for char in compact):
        return "".join(table[char] for char in compact)
    return f"{mark}{text}" if len(text) == 1 else f"{mark}({text})"


def _grouped(text: str) -> str:
    """TEXT as an operand of `/` or `√`: bare when it is one term, else in parentheses."""
    text = text.strip()
    closed = text.startswith("(") and text.endswith(")") and ")" not in text[1:-1]
    return text if closed or not re.search(r"[\s/+\-−=]", text) else f"({text})"


def _letter(alphabet: str, char: str) -> str:
    """One letter of a mathematical alphabet, by its Unicode name; anything but a letter or digit is itself."""
    if not (char.isascii() and char.isalnum()):
        return char
    name = unicodedata.name(char).replace("LATIN ", "").replace("LETTER ", "")
    # Letters Unicode had before these alphabets keep their own names: ℝ, ℒ, ℭ.
    older = "BLACK-LETTER" if alphabet == "FRAKTUR" else alphabet
    for full in (f"MATHEMATICAL {alphabet} {name}", f"{older} {name}"):
        try:
            return unicodedata.lookup(full)
        except KeyError:
            continue
    raise _Unreadable(f"no {alphabet} {char}")


class _Reader:
    def __init__(self, source: str) -> None:
        self.tokens = _TOKEN.findall(source)
        self.at = 0
        self.depth = 0

    def peek(self) -> str:
        return self.tokens[self.at] if self.at < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        self.at += 1
        return token

    def skip_space(self) -> None:
        while self.peek().isspace():
            self.at += 1

    def argument(self) -> str:
        """The next group or single token, read."""
        self.skip_space()
        token = self.peek()
        if token == "{":
            self.at += 1
            return self.sequence("}")
        if not token or token in "}^_&":
            raise _Unreadable("missing argument")
        return self.atom()

    def literal(self) -> str:
        """The next brace group exactly as written, for text and environment names."""
        self.skip_space()
        if self.take() != "{":
            raise _Unreadable("missing group")
        start, depth = self.at, 1
        while depth:
            token = self.take()
            if not token:
                raise _Unreadable("open group")
            depth += (token == "{") - (token == "}")
        return "".join(self.tokens[start:self.at - 1])

    def sequence(self, end: str) -> str:
        self.depth += 1
        if self.depth > _DEPTH:
            raise _Unreadable("nested too deeply")
        out: list[str] = []
        while True:
            token = self.peek()
            if token == end:
                self.at += 1
                break
            if not token:
                if end:
                    raise _Unreadable("open group")
                break
            if token == "}":
                raise _Unreadable("unmatched group")
            out.append(self.atom())
        self.depth -= 1
        return re.sub(r"[ ]{2,}", " ", "".join(out)) if end else "".join(out)

    def atom(self) -> str:
        token = self.take()
        if token.isspace():
            return " "
        if token == "{":
            return self.sequence("}")
        if token == "^":
            return _script(self.argument(), _SUPERSCRIPT, "^")
        if token == "_":
            return _script(self.argument(), _SUBSCRIPT, "_")
        if token == "'":
            return "′"
        if token == "&":
            return " "
        if token in _RELATIONS:
            return f" {token} "
        if token in _JOINS:
            return self.sign("−" if token == "-" else token)
        return self.command(token) if token.startswith("\\") else _SPACES.get(token, token)

    def sign(self, symbol: str) -> str:
        """A binary sign is spaced, a leading one is not."""
        return f" {symbol} " if self.follows_operand(self.at - 2) else symbol

    def follows_operand(self, index: int) -> bool:
        """Whether the last token at or before INDEX, spaces aside, ends an operand."""
        while index >= 0 and self.tokens[index].isspace():
            index -= 1
        if index < 0 or self.tokens[index] in _OPENERS or self.tokens[index] in _IGNORED:
            return False
        return self.tokens[index].removeprefix("\\") not in _SPACED

    def fraction(self) -> str:
        """`a/b`, in parentheses when something multiplies it: `(1/n) Σ` is not `1/(n Σ)`."""
        multiplied = self.follows_operand(self.at - 2)
        text = f"{_grouped(self.argument())}/{_grouped(self.argument())}"
        self.skip_space()
        following = self.peek()
        if following and following not in _CLOSERS and following[1:] not in _SPACED and following != "\\right":
            return f"({text}) "
        return f"({text})" if multiplied else text

    def root(self) -> str:
        self.skip_space()
        if self.peek() != "[":
            return _ROOTS[""]
        index = ""
        while (token := self.take()) != "]":
            if not token:
                raise _Unreadable("open root index")
            index += token.strip("[ ")
        if index not in _ROOTS:
            raise _Unreadable(f"root {index}")
        return _ROOTS[index]

    def command(self, token: str) -> str:
        name = token[1:]
        if token in _IGNORED:
            self.skip_space()
            if self.peek() == "." and name in {"left", "right"}:
                self.at += 1
            return ""
        if token in _SPACES:
            return _SPACES[token]
        if name in _SYMBOLS:
            if name in _DIFFERENTIALS:
                self.skip_space()
            return _SYMBOLS[name]
        if name in _SPACED:
            return f" {_SPACED[name]} "
        if name in _FUNCTIONS:
            following = self.peek()
            return name if not following or following in "({[^_)}]," or following.startswith("\\left") else f"{name} "
        if token in _TEXT_FONTS:
            self.skip_space()
            if self.peek() != "{":
                return self.argument()
            inner = self.literal()
            return _Reader(inner).sequence("") if "\\" in inner or "_" in inner or "^" in inner else inner
        if token in _ALPHABETS:
            return "".join(_letter(_ALPHABETS[token], char) for char in self.argument())
        if token in _ACCENTS:
            inner = self.argument().strip()
            if len(inner) != 1:
                return f"{name.removeprefix('wide')}({inner})"
            return unicodedata.normalize("NFC", inner + _ACCENTS[token])
        if name in {"frac", "dfrac", "tfrac"}:
            return self.fraction()
        if name == "binom":
            top, bottom = self.argument(), self.argument()
            return f"C({top.strip()}, {bottom.strip()})"
        if name == "sqrt":
            return f"{self.root()}{_grouped(self.argument())}"
        if name in {"tag", "tag*"}:
            return f"  ({self.literal()})"
        if token in {"\\|", "\\{", "\\}", "\\$", "\\%", "\\#", "\\&", "\\_"}:
            return "‖" if token == "\\|" else name
        raise _Unreadable(name)


_ROW_BREAK = re.compile(r"\\\\(?:\[[^\]]*\])?")
_ENVIRONMENT = re.compile(r"\s*\\begin\{([a-z]+\*?)\}(.*)\\end\{\1\}\s*", re.DOTALL)
_LABEL = re.compile(r"\\label\s*\{[^{}]*\}")


@lru_cache(maxsize=256)
def read_math(source: str) -> Readable | AsWritten:
    """SOURCE (without its delimiters) as Unicode lines, or as written when any part is unknown."""
    if len(source) > _CHARS:
        return AsWritten(source.strip())
    body = _LABEL.sub("", source)
    if (environment := _ENVIRONMENT.fullmatch(body)) is not None:
        if environment[1] not in _ENVIRONMENTS:
            return AsWritten(source.strip())
        body = environment[2]
    lines = []
    try:
        for row in _ROW_BREAK.split(body):
            line = re.sub(r"\s{2,}", lambda gap: "  " if "\n" not in gap[0] and len(gap[0]) > 3 else " ",
                          _Reader(row).sequence(""))
            line = re.sub(r"\s+([,.;)\]])", r"\1", re.sub(r"([(\[])\s+", r"\1", line)).strip()
            if line:
                lines.append(line)
    except _Unreadable:
        return AsWritten(source.strip())
    return Readable(tuple(lines)) if lines else AsWritten(source.strip())
