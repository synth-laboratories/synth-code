"""One passive outline of a Lean file: its declarations, statements, references and holes.

Everything here is read from the source text. Nothing runs, and nothing here says that a proof is
correct: a declaration without a hole has only no ``sorry`` that can be seen. A receipt of a real
check (``notebook_theory``) is the one thing that says a proof was accepted.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from enum import StrEnum

from synth_code.notebook_lean_lexer import Scan, scan

__all__ = ("DeclarationKind", "Outline", "Outlined", "outline")

_IMPORTED = r"[A-Za-z_][A-Za-z_0-9']*(?:\.[A-Za-z_][A-Za-z_0-9']*)*"
_DECLARED = r"(?:[^\W\d][\w'!?]*|«[^»\n]*»)(?:\.(?:[^\W\d][\w'!?]*|«[^»\n]*»))*"
_MODIFIER = r"(?:private|protected|public|noncomputable|partial|nonrec|unsafe|scoped|local)\s+"
_ATTRIBUTE = r"@\[(?:[^\[\]]|\[[^\[\]]*\])*\]\s*"
_SCOPED_PREFIX = r"(?:open|set_option|variable|universe|omit|include|attribute)\b[^\n]*?\bin\s+"
_COMMAND = re.compile(
    rf"(?m)^[ \t]*(?P<scoped_prefix>(?:{_SCOPED_PREFIX})*)(?:"
    rf"(?:{_MODIFIER}|{_ATTRIBUTE})*(?P<scope>namespace|section|end|mutual)\b(?:[ \t]+(?P<scoped>{_DECLARED}))?|"
    rf"(?:{_MODIFIER}|{_ATTRIBUTE})*(?P<kind>theorem|lemma|axiom|def|abbrev|opaque|structure|inductive|"
    rf"class(?:[ \t]+inductive)?)\b\s+(?P<declared>{_DECLARED})|"
    rf"(?:{_MODIFIER}|{_ATTRIBUTE})*(?P<loose>instance|example)\b"
    rf"(?:\s*\(priority\s*:=[^)]*\))?(?:[ \t]+(?P<instance>{_DECLARED})(?=\s*[:({{\[⦃]))?)"
    # Any other command at the left edge ends the declaration above it.
    rf"|^(?P<other>#[a-z_]+|open|export|variable|universe|set_option|attribute|omit|include|macro_rules|macro|syntax|"
    rf"notation3?|infix[lr]?|prefix|postfix|elab_rules|elab|initialize|builtin_initialize|deriving|import|"
    rf"declare_syntax_cat|register_simp_attr|run_cmd|run_elab|run_meta|suppress_compilation|alias|"
    rf"add_decl_doc|simproc|library_note)\b"
)
_IMPORT = re.compile(rf"(?m)^\s*import\s+({_IMPORTED})[ \t\r]*$")
_OPEN_NAME = re.compile(rf"[ \t]+(?:scoped[ \t]+)?({_IMPORTED})")
_BINDING = re.compile(r"(?:let|have|letI|haveI|let_fun|set)\b")
_STOP = re.compile(r"(?m)^[ \t]+stop[ \t\r]*$")
_ALTERNATIVE = re.compile(r"\n[ \t]*\|[^|\n]*=>")
_WHERE = re.compile(r"where\b")
_HOLES = frozenset({"sorry", "admit", "sorryAx"})


class DeclarationKind(StrEnum):
    THEOREM = "theorem"
    LEMMA = "lemma"
    AXIOM = "axiom"
    DEF = "def"
    ABBREV = "abbrev"
    OPAQUE = "opaque"
    STRUCTURE = "structure"
    INDUCTIVE = "inductive"
    CLASS = "class"
    INSTANCE = "instance"
    EXAMPLE = "example"


@dataclass(frozen=True, slots=True)
class Outlined:
    """``name`` is None for an ``example`` or an instance that Lean names. Lines count from 1.

    ``start`` to ``end`` is the whole declaration in the text, with its attributes and modifiers and
    without the comments around it. The statement goes from ``name_start`` to ``proof_start``.
    """

    kind: DeclarationKind
    name: str | None
    short_name: str
    namespace: str
    opened: tuple[str, ...]
    line: int
    end_line: int
    statement: str
    start: int
    scoped_prefix_end: int
    name_start: int
    proof_start: int
    end: int
    holes: tuple[int, ...]
    references: frozenset[str]


@dataclass(frozen=True, slots=True)
class Outline:
    """``loose_holes`` are the lines of a ``sorry`` that no declaration here contains."""

    declarations: tuple[Outlined, ...]
    imports: tuple[str, ...]
    loose_holes: tuple[int, ...]


@dataclass(slots=True)
class _Scope:
    name: str | None
    opened: list[str]


def _statement_end(masked: str, start: int, end: int) -> int:
    """Where the proof or the body starts. A ``:=`` in a binder or after ``let`` belongs to the statement."""
    depth = 0
    bindings = 0
    offset = start
    while offset < end:
        character = masked[offset]
        if character in "([{⟨⦃":
            depth += 1
        elif character in ")]}⟩⦄":
            depth = max(0, depth - 1)
        elif depth == 0:
            word_start = not (masked[offset - 1].isalnum() or masked[offset - 1] in "_.'")
            if masked.startswith(":=", offset):
                if bindings == 0:
                    return offset
                bindings -= 1
                offset += 1
            elif word_start and _BINDING.match(masked, offset):
                bindings += 1
            elif word_start and _WHERE.match(masked, offset) or character == "\n" and _ALTERNATIVE.match(masked, offset):
                return offset
        offset += 1
    return end


def _declaration_end(text: str, comments: tuple[tuple[int, int], ...], start: int, limit: int) -> int:
    """Where the last word before ``limit`` ends. What follows it are spaces and comments of the next declaration."""
    begins = {end: begin for begin, end in comments if start <= begin and end <= limit}
    end = limit
    while True:
        end = start + len(text[start:end].rstrip())
        if end not in begins:
            return end
        end = begins[end]


def _scoped(scopes: list[_Scope], keyword: str, name: str | None) -> None:
    """Lean opens one scope for each component of a dotted name. Only a namespace adds to names."""
    parts = name.split(".") if name else []
    match keyword:
        case "namespace":
            scopes.extend(_Scope(part, []) for part in parts)
        case "section":
            scopes.extend(_Scope(None, []) for _ in parts or [""])
        case "mutual":
            scopes.append(_Scope(None, []))
        case _:
            del scopes[max(0, len(scopes) - max(1, len(parts))) :]


def _opened(masked: str, start: int) -> list[str]:
    """The namespaces of one ``open``. ``open A (b)`` and ``open A hiding b`` open part of A."""
    names = []
    offset = start
    while (found := _OPEN_NAME.match(masked, offset)) and found.group(1) not in ("in", "hiding", "renaming"):
        names.append(found.group(1))
        offset = found.end()
    return names


def outline(text: str) -> Outline:
    """Raises ``TheoryError`` when a comment, string or name in ``text`` never ends."""
    source: Scan = scan(text)
    masked = source.masked
    newlines = [index for index, character in enumerate(text) if character == "\n"]

    def line_of(offset: int) -> int:
        return bisect_right(newlines, offset - 1) + 1

    holes = sorted({
        *(token.start for token in source.tokens if token.components[-1] in _HOLES),
        *(found.end() for found in _STOP.finditer(masked)),
    })
    file_opens = _Scope(None, [])
    scopes: list[_Scope] = []
    found: list[Outlined] = []
    held: set[int] = set()
    commands = list(_COMMAND.finditer(masked))
    for index, command in enumerate(commands):
        if keyword := command["scope"]:
            _scoped(scopes, keyword, command["scoped"])
            continue
        if other := command["other"]:
            if other == "open":
                (scopes[-1] if scopes else file_opens).opened.extend(_opened(masked, command.end()))
            continue
        kind = DeclarationKind((command["kind"] or command["loose"]).split()[0])
        declared = command["declared"] or command["instance"]
        start = command.start("declared") if command["declared"] else command.start("loose")
        limit = commands[index + 1].start() if index + 1 < len(commands) else len(text)
        named_from = command.end()
        mine = [offset for offset in holes if named_from <= offset <= limit and offset not in held]
        held.update(mine)
        enclosing = [scope.name for scope in scopes if scope.name]
        name = None
        if declared is not None:
            rooted = declared.startswith("_root_.")
            name = ".".join([*([] if rooted else enclosing), declared.removeprefix("_root_.")]).replace("«", "").replace("»", "")
        prefix_start = command.end() - len(command.group().lstrip())
        scoped_prefix_end = command.end("scoped_prefix")
        assert prefix_start <= scoped_prefix_end <= start
        proof_start = _statement_end(masked, named_from, limit)
        end = _declaration_end(text, source.comments, start, limit)
        found.append(Outlined(
            kind=kind, name=name, short_name=(name or "").rpartition(".")[2], namespace=".".join(enclosing),
            opened=tuple(dict.fromkeys([*file_opens.opened, *(item for scope in scopes for item in scope.opened)])),
            line=line_of(start), end_line=line_of(max(start, end - 1)),
            statement=text[start:proof_start].strip(),
            start=prefix_start, scoped_prefix_end=scoped_prefix_end,
            name_start=start, proof_start=proof_start, end=end,
            holes=tuple(sorted({line_of(offset) for offset in mine})),
            references=frozenset(
                ".".join(token.components)
                for token in source.tokens
                if (prefix_start <= token.start < scoped_prefix_end) or (named_from <= token.start < limit)
            ),
        ))
    return Outline(
        tuple(found), tuple(item.group(1) for item in _IMPORT.finditer(masked)),
        tuple(sorted({line_of(offset) for offset in holes if offset not in held})),
    )
