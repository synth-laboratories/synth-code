"""The write-up as one LaTeX file that builds without the notebook (SUB-315).

Every paragraph cites the files it rests on, with a key the paper tools resolve (``ev:<revision>``).
A list after the text names the place of each number, so a reader can look at the same one.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from .notebook_evidence import EvidencePin
from .notebook_paper_evidence import _tex
from .notebook_project import Page, _open_root, new_id
from .notebook_writeup_draft import HeldBack, Section
from .notebook_writeup_evidence import hold_words
from .notebook_writeup_page import NO_NUMBER, Mark, marks
from .notebook_writeup_record import WriteupError, WriteupErrorCode
from .notebook_writeup_tables import CellStyle, Table, proof_table, result_table

__all__ = ("left_out_lines", "page_tables", "paper_path", "render_tex", "write_paper")

_File = tuple[str, str]

_HEADER = "% synth write-up "
# Fewer places than this read better as a sentence than as a table.
_FEW_PLACES = 3
_CODE = re.compile(r"`([^`\n]*)`")
_BREAKS = re.compile(r"(?<=[/.])(?=\w)|(?<=\\_)")
# The last letter that the T1 fonts hold.
_LATIN_END = 0x17F
_PREAMBLE = r"""\documentclass[11pt]{article}
\usepackage[T1]{fontenc}
\usepackage{lmodern}
\usepackage[textwidth=5.5in,textheight=9in]{geometry}
\usepackage{array,booktabs,longtable}
\usepackage[hidelinks]{hyperref}
\setlength{\emergencystretch}{3em}
\setlength{\abovecaptionskip}{0pt}
\setlength{\belowcaptionskip}{6pt}
"""
# The question, the answer and the first limit are the abstract. A paper names the other parts as papers do.
_ABSTRACT = (Section.QUESTION, Section.ANSWER)
_TITLES = {
    Section.EVIDENCE: "Results", Section.LIMITS: "Limits", Section.OPEN: "Open questions",
    Section.REPRODUCE: "Reproduction",
}
_KINDS = {".lean": "Lean source", ".py": "Program", ".md": "Notes", ".log": "Log", ".txt": "Text"}
_MATH = {"−": "$-$", "±": r"$\pm$", "↑": r"$\uparrow$", "↓": r"$\downarrow$", "–": "--", "—": "---",
         "“": "``", "”": "''", "‘": "`", "’": "'", "…": r"\ldots{}", "×": r"$\times$"}


def _escaped(text: str) -> str:
    """Notebook text as TeX. A character no installed font holds is named, so the file still builds."""
    parts = []
    for character in text:
        shown = _MATH.get(character) or _tex(character)
        if shown == character and ord(character) > _LATIN_END:
            shown = f"[U+{ord(character):04X}]"
        parts.append(shown)
    return "".join(parts)


def _code(text: str) -> str:
    """Code in a fixed font that may break after a slash, a dot or an underscore."""
    return rf"\texttt{{{_BREAKS.sub(lambda _: chr(92) + 'allowbreak{}', _escaped(text))}}}"


def _inline(text: str) -> str:
    """Only code quotes become a command; everything else is escaped."""
    return "".join(
        _code(part) if index % 2 else _escaped(part) for index, part in enumerate(_CODE.split(text))
    )


def _paragraph(mark: Mark, pins: Sequence[EvidencePin], keys: Mapping[_File, str]) -> str:
    """The sentence with one reference per file, and its own evidence revisions beside it."""
    text = _inline(" ".join(mark.block.text.split()))
    if not pins:
        return text
    end = text[-1:] if text.endswith((".", "!", "?")) else ""
    lines = [text.removesuffix(end) + "~" + _cite(pins, keys) + end]
    return "\n".join([*lines, *(f"% evidence {pin.revision}" for pin in pins)])


def _cite(pins: Iterable[EvidencePin], keys: Mapping[_File, str]) -> str:
    citations = ",".join(dict.fromkeys(keys[pin.source_path, pin.source_digest] for pin in pins))
    return rf"\cite{{{citations}}}" if citations else ""


def _reference(pin: EvidencePin, key: str) -> str:
    kind = _KINDS.get(PurePosixPath(pin.source_path).suffix.lower(), "Data file")
    of_run = f" of run {_code(pin.run_id)}" if pin.run_id else ""
    return (
        rf"\bibitem{{{key}}} {_code(pin.source_path)}. {kind}{of_run}. SHA-256:"
        rf" {{\footnotesize\ttfamily {pin.source_digest[:32]}\allowbreak {pin.source_digest[32:]}}}."
    )


def page_tables(marked: Iterable[Mark]) -> tuple[Table, ...]:
    """The tables of the sentences that stand on this page now."""
    present = tuple(marked)
    found = (
        result_table([result for mark in present if (result := mark.standing_measure) is not None]),
        proof_table([mark.proof for mark in present if mark.proof is not None]),
    )
    return tuple(table for table in found if table is not None)


_ALIGN = {CellStyle.TEXT: "l", CellStyle.NUMBER: "r", CellStyle.CODE: "l"}


def _table(table: Table, cite: str) -> str:
    suffix = "~" + cite if cite else ""
    align = [_ALIGN[style] for _, style in table.columns]
    if table.name == "proofs":
        align = [rf">{{\raggedright\arraybackslash}}p{{{width}\textwidth}}" for width in ("0.36", "0.27", "0.27")]
    cells = [
        " & ".join(_code(cell) if style is CellStyle.CODE else _inline(cell)
                   for cell, (_, style) in zip(row, table.columns, strict=True))
        for row in table.rows
    ]
    return "\n".join([
        r"\begin{table}[ht]", r"\centering\small",
        rf"\caption{{{_inline(table.caption).removesuffix('.')}{suffix}.}}\label{{tab:{table.name}}}",
        rf"\begin{{tabular}}{{@{{}}{''.join(align)}@{{}}}}", r"\toprule",
        " & ".join(_inline(title) for title, _ in table.columns) + r" \\", r"\midrule",
        *(f"{row} " + r"\\" for row in cells), r"\bottomrule", r"\end{tabular}", r"\end{table}",
    ])


def _places(pins: Sequence[EvidencePin], keys: Mapping[_File, str]) -> list[str]:
    """Where a reader finds each number, one line for each place."""
    places = dict.fromkeys(
        (number if separator else "", location if separator else place, keys[pin.source_path, pin.source_digest])
        for pin in pins if pin.locator != NO_NUMBER for place in pin.locator.split("; ")
        for number, separator, location in [place.partition(": ")]
    )
    if not places:
        return []
    if len(places) <= _FEW_PLACES:
        listed = "; ".join(rf"{_inline(number) + ', ' if number else ''}{_inline(place)} \cite{{{key}}}" for number, place, key in places)
        return [rf"Where each number was read: {listed}."]
    return [
        "", r"\appendix", r"\section{Where each number was read}", "",
        r"\begin{small}",
        r"\begin{longtable}{@{}r>{\raggedright\arraybackslash}p{0.72\textwidth}l@{}}",
        r"\toprule Number & Place in the file & File \\ \midrule \endhead", r"\bottomrule \endfoot",
        *(rf"{_inline(number)} & {_inline(place)} & \cite{{{key}}} \\" for number, place, key in places),
        r"\end{longtable}", r"\end{small}",
    ]


def _parts(page: Page) -> tuple[tuple[Section | None, tuple[Mark, ...]], ...]:
    """The page by section. Blocks before the first heading have none."""
    marked = {mark.block.id: mark for mark in marks(page)}
    parts: list[tuple[Section | None, list[Mark]]] = [(None, [])]
    for block in page.blocks:
        mark = marked.get(block.id) or Mark(block, "", "", "", "")
        if mark.section and not mark.sentence_id:
            parts.append((Section(mark.section), []))
        else:
            parts[-1][1].append(mark)
    return tuple((section, tuple(found)) for section, found in parts if found)


def _body(section: Section | None, texts: Sequence[str], own: Sequence[bool]) -> str:
    """Sentences of the draft run on as one paragraph; what the researcher added stands alone."""
    if section is Section.LIMITS and len(texts) > 1:
        return "\n".join([r"\begin{itemize}", *(rf"\item {text}" for text in texts), r"\end{itemize}"])
    body = ""
    for index, (text, added) in enumerate(zip(texts, own, strict=True)):
        body += ("" if not index else "\n\n" if added or own[index - 1] else "\n") + text
    return body


def left_out_lines(items: Sequence[HeldBack]) -> tuple[str, ...]:
    """One line for each thing the paper leaves out. A private one is named by its kind only."""
    return tuple(
        ("A private claim" if item.private else item.title.rstrip("."))
        + f": {hold_words(item.reason)}" + (f" ({item.detail})." if item.detail and not item.private else ".")
        for item in items
    )


def render_tex(
    page: Page, pins: Sequence[EvidencePin], *, authors: Sequence[str], rights: str, left_out: Sequence[str]
) -> str:
    """The page as it reads now, including the researcher's own edits and added blocks."""
    by_block: dict[str, list[EvidencePin]] = {}
    for pin in pins:
        by_block.setdefault(pin.block_id, []).append(pin)
    ordered = [pin for block in page.blocks for pin in by_block.get(block.id, [])]
    keys: dict[_File, str] = {}
    first: list[EvidencePin] = []
    for pin in ordered:
        if (pin.source_path, pin.source_digest) not in keys:
            keys[pin.source_path, pin.source_digest] = f"ev:{pin.revision}"
            first.append(pin)

    def text(section: Section | None, found: Sequence[Mark]) -> str:
        return _body(
            section, [_paragraph(mark, by_block.get(mark.block.id, []), keys) for mark in found],
            [not mark.sentence_id for mark in found],
        )

    parts = _parts(page)
    abstract = [text(section, found) for section, found in parts if section in _ABSTRACT]
    abstract += [text(section, found[:1]) for section, found in parts if abstract and section is Section.LIMITS]
    tables = page_tables(marks(page))
    cited = {
        "results": [pin for mark in marks(page) if mark.standing_measure for pin in by_block.get(mark.block.id, [])],
        "proofs": [pin for mark in marks(page) if mark.proof for pin in by_block.get(mark.block.id, [])],
    }
    body: list[str] = []
    for section, found in parts:
        if section in _ABSTRACT:
            continue
        if section is not None:
            body.append(rf"\section{{{_TITLES[section]}}}")
        body.append(text(section, found))
        if section is Section.EVIDENCE:
            body[-1] += "".join(f"\n{_SEE[table.name].format(table.name)}" for table in tables)
            body += [_table(table, _cite(cited[table.name], keys)) for table in tables]
    if left_out:
        items = (rf"\item {_inline(' '.join(line.split()))}" for line in left_out)
        body += [r"\section{Left out}", "\n".join([r"\begin{itemize}", *items, r"\end{itemize}"])]
    references = [_reference(pin, keys[pin.source_path, pin.source_digest]) for pin in first]
    source = "\n".join([
        _PREAMBLE + rf"\title{{\vspace{{-3em}}{_inline(page.title)}}}",
        rf"\author{{{_escaped(', '.join(authors))}}}", r"\date{}", r"\begin{document}", r"\maketitle", "",
        *([r"\begin{abstract}", r"\noindent", "\n".join(abstract), r"\end{abstract}", ""] if abstract else []),
        "\n\n".join(body), "",
        *([r"\begin{thebibliography}{9}", r"\raggedright", *references, r"\end{thebibliography}"] if references else []),
        r"\par\medskip\noindent", *([rf"Licence: {_escaped(rights)}.\quad"] if rights else []),
        *_places(ordered, keys), r"\end{document}", "",
    ])
    return _HEADER + hashlib.sha256(source.encode()).hexdigest() + "\n" + source


_SEE = {
    "results": r"Table~\ref{{tab:{}}} gives the values.",
    "proofs": r"Table~\ref{{tab:{}}} gives each statement.",
}


def paper_path(page: Page) -> str:
    slug = "-".join(re.findall(r"[a-z0-9]+", page.title.lower())[:6]) or "write-up"
    return f"paper/{slug[:48].rstrip('-')}-{page.id[:8].rstrip('-')}/main.tex"


def _unedited(text: str) -> bool:
    first, _, rest = text.partition("\n")
    return first == _HEADER + hashlib.sha256(rest.encode()).hexdigest()


def write_paper(root: Path, path: str, text: str) -> str:
    """Write the file inside the project by rename. A file the researcher edited is never replaced."""
    *folders, name = path.split("/")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with _open_root(root) as top, contextlib.ExitStack() as open_folders:
        folder = top
        try:
            for part in folders:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=folder)
                folder = os.open(part, flags, dir_fd=folder)
                open_folders.callback(os.close, folder)
            try:
                existing = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            except FileNotFoundError:
                pass
            else:
                with os.fdopen(existing, encoding="utf-8") as stream:
                    if not _unedited(stream.read(4 * 1024 * 1024)):
                        raise WriteupError(WriteupErrorCode.FILE_EDITED, "latex", "the paper was edited by hand")
            temporary = f".writeup-{new_id()}"
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(text)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.rename(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
            except OSError:
                os.unlink(temporary, dir_fd=folder)
                raise
        except (OSError, UnicodeDecodeError) as exc:
            raise WriteupError(WriteupErrorCode.FILE_UNSAFE, "latex", "a folder or file cannot be used") from exc
    return path
