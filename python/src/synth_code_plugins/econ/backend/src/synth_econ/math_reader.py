"""Portable zero-CDN local LaTeX -> native MathML/HTML sanitizer and renderer.

Design guarantees:
- Pure Python stdlib only; zero network requests and zero external CDN URLs.
- Supports inline math (``$...$`` and ``\\(...\\)``) and display math
  (``$$...$$`` and ``\\[...\\]``).
- Converts common mathematical-economics LaTeX constructs (fractions, roots,
  superscripts/subscripts, Greek symbols, blackboard bold sets, quantifiers,
  sums/integrals, operators, and text labels) into valid native MathML
  (``<math xmlns="http://www.w3.org/1998/Math/MathML" ...>``).
- Strictly HTML-escapes all prose and math text tokens so script injection,
  HTML tags, and event handlers cannot execute in rendered output.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Final

__all__ = [
    "MATHML_NS",
    "RenderedMathBlock",
    "RenderedMathDocument",
    "render_latex_to_mathml",
    "render_markdown_math",
    "render_standalone_html",
]

MATHML_NS: Final[str] = "http://www.w3.org/1998/Math/MathML"

_GREEK_IDENTIFIERS: Final[dict[str, str]] = {
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "delta": "δ",
    "epsilon": "ϵ",
    "varepsilon": "ε",
    "zeta": "ζ",
    "eta": "η",
    "theta": "θ",
    "vartheta": "ϑ",
    "iota": "ι",
    "kappa": "κ",
    "lambda": "λ",
    "mu": "μ",
    "nu": "ν",
    "xi": "ξ",
    "pi": "π",
    "rho": "ρ",
    "sigma": "σ",
    "tau": "τ",
    "upsilon": "υ",
    "phi": "ϕ",
    "varphi": "φ",
    "chi": "χ",
    "psi": "ψ",
    "omega": "ω",
    "Gamma": "Γ",
    "Delta": "Δ",
    "Theta": "Θ",
    "Lambda": "Λ",
    "Xi": "Ξ",
    "Pi": "Π",
    "Sigma": "Σ",
    "Upsilon": "Υ",
    "Phi": "Φ",
    "Psi": "Ψ",
    "Omega": "Ω",
    "infty": "∞",
    "ell": "ℓ",
}

_OPERATORS: Final[dict[str, str]] = {
    "sum": "∑",
    "prod": "∏",
    "int": "∫",
    "partial": "∂",
    "nabla": "∇",
    "cdot": "·",
    "times": "×",
    "pm": "±",
    "mp": "∓",
    "le": "≤",
    "leq": "≤",
    "ge": "≥",
    "geq": "≥",
    "neq": "≠",
    "ne": "≠",
    "approx": "≈",
    "equiv": "≡",
    "sim": "∼",
    "propto": "∝",
    "in": "∈",
    "notin": "∉",
    "subset": "⊂",
    "subseteq": "⊆",
    "supset": "⊃",
    "supseteq": "⊇",
    "cup": "∪",
    "cap": "∩",
    "forall": "∀",
    "exists": "∃",
    "to": "→",
    "rightarrow": "→",
    "leftarrow": "←",
    "leftrightarrow": "↔",
    "Rightarrow": "⇒",
    "Leftarrow": "⇐",
    "iff": "⟺",
    "Leftrightarrow": "⇔",
    "mapsto": "↦",
    "dots": "…",
    "ldots": "…",
    "cdots": "⋯",
    "land": "∧",
    "lor": "∨",
    "neg": "¬",
    "circ": "∘",
    "star": "⋆",
    "ast": "∗",
    "mid": "∣",
    "setminus": "∖",
    "emptyset": "∅",
    "langle": "⟨",
    "rangle": "⟩",
}

_NAMED_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "max",
        "min",
        "sup",
        "inf",
        "lim",
        "log",
        "ln",
        "exp",
        "sin",
        "cos",
        "tan",
        "arg",
        "argmax",
        "argmin",
        "det",
        "dim",
        "Pr",
    }
)

_BLACKBOARD: Final[dict[str, str]] = {
    "R": "ℝ",
    "N": "ℕ",
    "Z": "ℤ",
    "Q": "ℚ",
    "C": "ℂ",
    "E": "𝔼",
    "P": "ℙ",
}

# Match display math first, then inline math, skipping escaped \$ tokens.
_MATH_SPAN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\\)\$\$(?P<dd>.+?)(?<!\\)\$\$"
    r"|\\\[(?P<db>.+?)\\\]"
    r"|\\\((?P<ip>.+?)\\\)"
    r"|(?<!\\)\$(?P<id>(?:\\.|[^$\\])+?)(?<!\\)\$",
    re.DOTALL,
)

_EXTERNAL_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:src|href)\s*=\s*["']https?://[^"']+["']""",
    re.IGNORECASE,
)
_XML_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_PARSE_DEPTH: Final[int] = 64


def _strip_xml_controls(text: str) -> str:
    """Remove NUL and non-whitespace C0/DEL control bytes invalid in XML/MathML."""
    return _XML_CONTROL_RE.sub("", text)


@dataclass(frozen=True, slots=True)
class RenderedMathBlock:
    """Single parsed LaTeX expression and its rendered native MathML."""

    source: str
    display: bool
    mathml: str


@dataclass(frozen=True, slots=True)
class RenderedMathDocument:
    """Sanitized HTML document with native MathML and zero external CDN links."""

    html: str
    math_blocks: tuple[RenderedMathBlock, ...]
    inline_count: int
    display_count: int
    external_urls: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "html": self.html,
            "inline_count": self.inline_count,
            "display_count": self.display_count,
            "math_block_count": len(self.math_blocks),
            "external_urls": list(self.external_urls),
            "zero_cdn": len(self.external_urls) == 0,
        }


class _LatexParser:
    """Bounded recursive-descent parser turning LaTeX math into escaped MathML."""

    def __init__(self, source: str, *, max_depth: int = _MAX_PARSE_DEPTH) -> None:
        self.src = source
        self.n = len(source)
        self.pos = 0
        self._depth = 0
        self._max_depth = max_depth

    def _skip_ws(self) -> None:
        while self.pos < self.n and self.src[self.pos].isspace():
            self.pos += 1

    def parse_sequence(self, stop_chars: str = "") -> str:
        if self._depth >= self._max_depth:
            start = self.pos
            while self.pos < self.n and self.src[self.pos] not in stop_chars:
                self.pos += 1
            remainder = self.src[start : self.pos].strip()
            return f"<mtext>{html.escape(remainder)}</mtext>" if remainder else "<mrow></mrow>"
        self._depth += 1
        try:
            items: list[str] = []
            while self.pos < self.n:
                self._skip_ws()
                if self.pos >= self.n:
                    break
                ch = self.src[self.pos]
                if ch in stop_chars:
                    break
                atom = self._parse_atom()
                atom = self._attach_scripts(atom)
                if atom:
                    items.append(atom)
            if not items:
                return "<mrow></mrow>"
            if len(items) == 1:
                return items[0]
            return f"<mrow>{''.join(items)}</mrow>"
        finally:
            self._depth -= 1

    def _attach_scripts(self, base: str) -> str:
        sub: str | None = None
        sup: str | None = None
        while self.pos < self.n:
            self._skip_ws()
            if self.pos >= self.n:
                break
            ch = self.src[self.pos]
            if ch == "_" and sub is None:
                self.pos += 1
                sub = self._parse_script_arg()
            elif ch == "^" and sup is None:
                self.pos += 1
                sup = self._parse_script_arg()
            else:
                break
        if sub is not None and sup is not None:
            return f"<msubsup>{base}{sub}{sup}</msubsup>"
        if sub is not None:
            return f"<msub>{base}{sub}</msub>"
        if sup is not None:
            return f"<msup>{base}{sup}</msup>"
        return base

    def _parse_script_arg(self) -> str:
        self._skip_ws()
        if self.pos >= self.n:
            return "<mrow></mrow>"
        if self.src[self.pos] == "{":
            return self._parse_braced_group()
        return self._parse_atom()

    def _parse_braced_group(self) -> str:
        if self.pos < self.n and self.src[self.pos] == "{":
            if self._depth >= self._max_depth:
                raw = self._read_raw_braced_text()
                return f"<mtext>{html.escape(raw)}</mtext>"
            self.pos += 1
            inner = self.parse_sequence(stop_chars="}")
            if self.pos < self.n and self.src[self.pos] == "}":
                self.pos += 1
            return inner
        return self._parse_atom()

    def _read_raw_braced_text(self) -> str:
        self._skip_ws()
        if self.pos >= self.n:
            return ""
        if self.src[self.pos] != "{":
            ch = self.src[self.pos]
            self.pos += 1
            return ch
        self.pos += 1
        depth = 1
        start = self.pos
        while self.pos < self.n and depth > 0:
            if self.src[self.pos] == "{":
                depth += 1
            elif self.src[self.pos] == "}":
                depth -= 1
                if depth == 0:
                    text = self.src[start : self.pos]
                    self.pos += 1
                    return text
            self.pos += 1
        return self.src[start : self.pos]

    def _parse_atom(self) -> str:
        self._skip_ws()
        if self.pos >= self.n:
            return ""
        ch = self.src[self.pos]
        if ch == "{":
            return self._parse_braced_group()
        if ch == "\\":
            return self._parse_command()
        if ch.isdigit():
            start = self.pos
            while self.pos < self.n and (self.src[self.pos].isdigit() or self.src[self.pos] == "."):
                self.pos += 1
            return f"<mn>{html.escape(self.src[start : self.pos])}</mn>"
        if ch.isalpha():
            self.pos += 1
            return f"<mi>{html.escape(ch)}</mi>"
        self.pos += 1
        if ch == "'":
            return "<mo>′</mo>"
        return f"<mo>{html.escape(ch)}</mo>"

    def _parse_command(self) -> str:
        self.pos += 1  # consume '\'
        if self.pos >= self.n:
            return "<mo>\\</mo>"
        if not self.src[self.pos].isalpha():
            symbol = self.src[self.pos]
            self.pos += 1
            if symbol in {",", ";", ":", " "}:
                return "<mspace width=\"0.167em\"/>"
            return f"<mo>{html.escape(symbol)}</mo>"
        start = self.pos
        while self.pos < self.n and self.src[self.pos].isalpha():
            self.pos += 1
        cmd = self.src[start : self.pos]

        if cmd == "frac":
            if self._depth >= self._max_depth:
                num_raw = self._read_raw_braced_text()
                den_raw = self._read_raw_braced_text()
                return f"<mfrac><mtext>{html.escape(num_raw)}</mtext><mtext>{html.escape(den_raw)}</mtext></mfrac>"
            self._depth += 1
            try:
                num = self._parse_braced_group()
                den = self._parse_braced_group()
            finally:
                self._depth -= 1
            return f"<mfrac>{num}{den}</mfrac>"
        if cmd == "sqrt":
            self._skip_ws()
            if self._depth >= self._max_depth:
                rad_raw = self._read_raw_braced_text()
                return f"<msqrt><mtext>{html.escape(rad_raw)}</mtext></msqrt>"
            self._depth += 1
            try:
                if self.pos < self.n and self.src[self.pos] == "[":
                    self.pos += 1
                    idx = self.parse_sequence(stop_chars="]")
                    if self.pos < self.n and self.src[self.pos] == "]":
                        self.pos += 1
                    rad = self._parse_braced_group()
                    return f"<mroot>{rad}{idx}</mroot>"
                rad = self._parse_braced_group()
                return f"<msqrt>{rad}</msqrt>"
            finally:
                self._depth -= 1
        if cmd in ("text", "textrm", "operatorname"):
            raw = self._read_raw_braced_text()
            return f"<mtext>{html.escape(raw)}</mtext>"
        if cmd == "mathrm":
            raw = self._read_raw_braced_text()
            return f"<mi mathvariant=\"normal\">{html.escape(raw)}</mi>"
        if cmd in ("mathbf", "boldsymbol"):
            raw = self._read_raw_braced_text()
            return f"<mi mathvariant=\"bold\">{html.escape(raw)}</mi>"
        if cmd == "mathbb":
            raw = self._read_raw_braced_text().strip()
            mapped = "".join(_BLACKBOARD.get(c, c) for c in raw)
            return f"<mi mathvariant=\"double-struck\">{html.escape(mapped)}</mi>"
        if cmd in ("left", "right"):
            self._skip_ws()
            if self.pos < self.n:
                delim = self.src[self.pos]
                if delim == ".":
                    self.pos += 1
                    return ""
                if delim == "\\":
                    return self._parse_command()
                self.pos += 1
                return f"<mo stretchy=\"true\">{html.escape(delim)}</mo>"
            return ""
        if cmd in ("quad", "qquad"):
            width = "2em" if cmd == "qquad" else "1em"
            return f"<mspace width=\"{width}\"/>"
        if cmd in _GREEK_IDENTIFIERS:
            return f"<mi>{_GREEK_IDENTIFIERS[cmd]}</mi>"
        if cmd in _OPERATORS:
            return f"<mo>{_OPERATORS[cmd]}</mo>"
        if cmd in _NAMED_FUNCTIONS:
            return f"<mi mathvariant=\"normal\">{html.escape(cmd)}</mi>"
        return f"<mi>{html.escape(cmd)}</mi>"


def render_latex_to_mathml(expr: str, *, display: bool = False) -> str:
    """Convert a LaTeX math expression into a sanitized native ``<math>`` MathML string."""
    cleaned = _strip_xml_controls(expr).strip()
    parser = _LatexParser(cleaned)
    body = parser.parse_sequence()
    mode = "block" if display else "inline"
    return f'<math xmlns="{MATHML_NS}" display="{mode}">{body}</math>'


def _render_prose_segment(text: str) -> str:
    """HTML-escape plain prose and unescape literal ``\\$`` markers."""
    escaped = html.escape(_strip_xml_controls(text), quote=True)
    return escaped.replace(r"\$", "$")


def render_markdown_math(markdown_text: str) -> RenderedMathDocument:
    """Render prose with inline/display LaTeX into escaped HTML + native MathML (zero CDN)."""
    blocks: list[RenderedMathBlock] = []
    parts: list[str] = []
    inline_count = 0
    display_count = 0
    cursor = 0

    for match in _MATH_SPAN_RE.finditer(markdown_text):
        start, end = match.span()
        if start > cursor:
            parts.append(_render_prose_segment(markdown_text[cursor:start]))
        if match.group("dd") is not None:
            raw_expr = match.group("dd")
            display = True
        elif match.group("db") is not None:
            raw_expr = match.group("db")
            display = True
        elif match.group("ip") is not None:
            raw_expr = match.group("ip")
            display = False
        else:
            raw_expr = match.group("id") or ""
            display = False
        mathml = render_latex_to_mathml(raw_expr, display=display)
        blocks.append(RenderedMathBlock(source=raw_expr.strip(), display=display, mathml=mathml))
        if display:
            display_count += 1
            parts.append(f'<div class="econ-math-display">{mathml}</div>')
        else:
            inline_count += 1
            parts.append(f'<span class="econ-math-inline">{mathml}</span>')
        cursor = end

    if cursor < len(markdown_text):
        parts.append(_render_prose_segment(markdown_text[cursor:]))

    rendered = "".join(parts)
    # Convert blank-line separated paragraphs cleanly without unescaping anything.
    paragraphs = [seg.strip() for seg in re.split(r"\n{2,}", rendered) if seg.strip()]
    if paragraphs:
        html_body = "\n".join(f"<p>{p.replace(chr(10), '<br/>')}</p>" for p in paragraphs)
    else:
        html_body = ""
    external = tuple(_EXTERNAL_URL_RE.findall(html_body))
    return RenderedMathDocument(
        html=html_body,
        math_blocks=tuple(blocks),
        inline_count=inline_count,
        display_count=display_count,
        external_urls=external,
    )


def render_standalone_html(title: str, markdown_body: str) -> str:
    """Wrap rendered MathML in a self-contained zero-network HTML5 page with strict CSP."""
    doc = render_markdown_math(markdown_body)
    safe_title = html.escape(_strip_xml_controls(title), quote=True)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8"/>\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1"/>\n'
        "<meta http-equiv=\"Content-Security-Policy\" "
        "content=\"default-src 'none'; style-src 'unsafe-inline';\"/>\n"
        f"<title>{safe_title}</title>\n"
        "<style>"
        'body{font:clamp(1rem,2vw,1.125rem)/1.65 "Helvetica Neue",-apple-system,sans-serif;'
        "color:#171817;background:white;max-width:44rem;margin:clamp(2rem,7vw,5rem) auto;"
        "padding:0 clamp(1.25rem,5vw,4rem);overflow-wrap:anywhere}"
        "h1{font-size:clamp(2rem,5vw,2.8rem);letter-spacing:-.047em;line-height:1.1;"
        "font-weight:500;padding-bottom:.65em;border-bottom:1px solid #e5e7e3}"
        "h2,h3{font-weight:500;line-height:1.2;letter-spacing:-.03em;margin:1.6em 0 .5em}"
        "p{margin:0 0 1.15em}math{font-size:1.07em}"
        ".econ-math-display{margin:1rem 0;text-align:center;overflow-x:auto;padding:.25em 0}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        f"<h1>{safe_title}</h1>\n"
        f"{doc.html}\n"
        "</body>\n"
        "</html>\n"
    )
