"""The TeX of a block that holds more than words: code as typed, a table, or a figure of the project."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Final

from .notebook_links import plain_annotation
from .notebook_page_blocks import Align, Code, Image, Span, Table, Words, page_parts
from .notebook_paper import PaperError, read_file, relative
from .notebook_project import NotebookProject

__all__ = ("GRAPHIC_EXTENSIONS", "SAFE_GRAPHIC_PATH", "block_tex", "figure_lines", "tex_words", "validate_figure_path")

GRAPHIC_EXTENSIONS: Final = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".eps"})
_END: Final = r"\end{verbatim}"
_COLUMN: Final = {Align.LEFT: "l", Align.CENTER: "c", Align.RIGHT: "r"}
SAFE_GRAPHIC_PATH: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,255}")
_TEX_SPECIAL = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "$": r"\$",
    "&": r"\&",
    "#": r"\#",
    "%": r"\%",
    "_": r"\_",
    "^": r"\textasciicircum{}",
    "~": r"\textasciitilde{}",
    "−": r"\ensuremath{-}",
}
_TEX_MATH_COMMANDS = {
    "≤": "leq", "≥": "geq", "≠": "neq", "≈": "approx", "≡": "equiv", "±": "pm",
    "×": "times", "∝": "propto", "→": "to", "↦": "mapsto", "⇒": "Rightarrow",
    "↔": "leftrightarrow", "⇔": "Leftrightarrow", "∞": "infty", "∫": "int",
    "∇": "nabla", "∂": "partial", "∑": "sum", "∈": "in", "∉": "notin",
    "⊆": "subseteq", "∧": "land", "∨": "lor", "∀": "forall", "∃": "exists",
    "¬": "neg", "∅": "emptyset", "α": "alpha", "β": "beta", "γ": "gamma",
    "δ": "delta", "ε": "epsilon", "θ": "theta", "λ": "lambda", "μ": "mu",
    "π": "pi", "σ": "sigma", "ρ": "rho", "τ": "tau", "φ": "phi", "ω": "omega",
    "Δ": "Delta", "Σ": "Sigma", "Ω": "Omega",
}
_TEX_MAP = {
    **_TEX_SPECIAL,
    **{sym: r"\ensuremath{" + "\\" + cmd + "}" for sym, cmd in _TEX_MATH_COMMANDS.items()},
}


def tex_words(text: str) -> str:
    # Emit only known macros. Notebook text must never become a TeX preamble.
    return "".join(_TEX_MAP.get(character, character) for character in text)


def validate_figure_path(project: NotebookProject, value: str) -> str:
    """Validate a strictly relative, project-local figure asset free of shell/TeX characters."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(ch in value for ch in "\0\n\r")
        or value.startswith(("/", "~"))
        or ".." in value.split("/")
        or not SAFE_GRAPHIC_PATH.fullmatch(value)
    ):
        raise PaperError("unsafe figure asset path")
    safe = relative(value)
    if PurePosixPath(safe).suffix.lower() not in GRAPHIC_EXTENSIONS:
        raise PaperError("unsupported figure asset extension")
    # Confirm the asset is a regular non-symlink file inside project.root.
    read_file(project, safe)
    return safe


def figure_lines(path: str, caption: str, cite: str, label: str) -> list[str]:
    return [
        r"\begin{figure}[htbp]",
        r"\centering",
        r"\includegraphics[width=0.9\linewidth]{" + path + "}",
        r"\caption{" + tex_words(plain_annotation(caption)) + cite + "}",
        r"\label{fig:" + label + "}",
        r"\end{figure}",
    ]


def _code(text: str, part: Code) -> list[str]:
    code = part.code.of(text)
    if _END in code:
        raise PaperError(f"code cannot be inserted: it contains {_END}")
    return [r"\begin{verbatim}", *code.split("\n"), _END]


def _row(text: str, cells: tuple[Span, ...]) -> str:
    words = " & ".join(tex_words(plain_annotation(cell.of(text)).replace(r"\|", "|")) for cell in cells)
    # After the end of a row TeX reads a bracket or a star as a setting of it.
    return ("{}" if words.startswith(("[", "*")) else "") + words + r" \\"


def _table(text: str, part: Table) -> list[str]:
    head, *body = (_row(text, cells) for cells in part.rows)
    columns = "".join(_COLUMN[align] for align in part.align)
    return [
        r"\begin{center}", r"\begin{tabular}{" + columns + "}", head, r"\hline", *body, r"\end{tabular}", r"\end{center}",
    ]


def _image(project: NotebookProject, part: Image, label: str) -> list[str]:
    if part.refusal is not None:
        raise PaperError(f"image cannot be inserted: {part.refusal.value}")
    return figure_lines(validate_figure_path(project, part.path), part.alt, "", label)


def block_tex(project: NotebookProject, text: str, *, label: str, cite: str = "") -> list[str]:
    """The lines of TEXT in TeX, with CITE after its last words, or on its own line after code, a table or a figure."""
    lines: list[str] = []
    parts = page_parts(text)
    for number, part in enumerate(parts):
        if isinstance(part, Code):
            lines += _code(text, part)
        elif isinstance(part, Table):
            lines += _table(text, part)
        elif isinstance(part, Image):
            lines += _image(project, part, f"{label}-{number}" if number else label)
        else:
            words = part.span.of(text)
            lines.append(tex_words(plain_annotation(words if len(parts) == 1 else words.strip())))
    if cite and isinstance(parts[-1], Words):
        lines[-1] += cite
    elif cite:
        lines.append(cite.removeprefix("~"))
    return lines
