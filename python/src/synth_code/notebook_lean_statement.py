"""What a theorem statement says, with the project definitions behind it, and what no reading of names can settle.

``text`` follows names, the last part of a dotted name, and the symbols of a notation. An unnamed instance,
a ``variable``, an ``open`` or an option can also change what a statement means without a name in it. Their
text is held as ``around``: when only that changed, nobody can say from the source whether the statement did.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from pathlib import Path

from synth_code.notebook_lean_lexer import scan
from synth_code.notebook_lean_outline import DeclarationKind, Outlined, outline
from synth_code.notebook_theory_graph import _Node, _uses, safe_read_text
from synth_code.notebook_theory_source import TheoryError, local_modules

__all__ = ("FullStatement", "statement_in_full")

_PROVED = frozenset({DeclarationKind.THEOREM, DeclarationKind.LEMMA, DeclarationKind.EXAMPLE})
_COMMAND = re.compile(r"(?m)^(?=\S)")
_NOTATION = re.compile(r"(?:@\[[^\]]*\]\s*)?(?:(?:scoped|local)\s+)?(?:notation3?|infix[lr]?|prefix|postfix|macro|syntax)\b")
_SYMBOL = re.compile(r'"([^"\n]+)"')
_WORD = re.compile(r"[^\W\d][\w'!?]*(?:\.[^\W\d][\w'!?]*)*")


@dataclass(frozen=True, slots=True)
class FullStatement:
    """AROUND is the SHA-256 of the text outside named definitions and proofs that the statement can depend on.

    AROUND_TEXT is that text by file, for a person to read.
    """

    text: str
    around: str
    around_text: str


@dataclass(frozen=True, slots=True)
class _Part:
    """One definition or notation: its place in the answer, its text, and the names that it uses."""

    node: _Node
    text: str
    symbols: tuple[str, ...] = ()


def _without_comments(text: str, start: int, end: int, comments: tuple[tuple[int, int], ...]) -> str:
    kept, at = [], start
    for begin, stop in sorted(comments):
        if at <= begin and stop <= end:
            kept.append(text[at:begin])
            at = stop
    return "".join([*kept, text[at:end]])


def _loose(
    text: str, items: tuple[Outlined, ...], end: int, *, include_until: int | None = None
) -> str:
    """The text up to END outside every named definition and every proof. An instance can act without its name.

    When INCLUDE_UNTIL > END, the target declaration's scoped prefix ``[end, include_until)`` is also retained.
    """
    comments = scan(text).comments
    kept, at = [], 0
    for item in sorted(items, key=lambda item: item.start):
        if item.start >= end:
            break
        if item.kind is not DeclarationKind.INSTANCE:
            kept.append(_without_comments(text, at, item.start, comments))
            at = item.end
    tail_end = max(end, include_until) if include_until is not None else end
    kept.append(_without_comments(text, min(at, end), tail_end, comments))
    return "\n".join(line.rstrip() for part in kept for line in part.splitlines() if line.strip())


def _notations(path: str, loose: str, like: Outlined) -> list[_Part]:
    found = []
    for command in _COMMAND.split(loose):
        symbols = tuple(symbol.strip() for symbol in _SYMBOL.findall(command) if symbol.strip())
        if _NOTATION.match(command) and symbols:
            item = replace(like, name=None, namespace="", references=frozenset(_WORD.findall(command)))
            found.append(_Part(_Node(path, command.strip(), item), command.strip(), symbols))
    return found


def statement_in_full(root: Path, file: str, name: str) -> FullStatement | None:
    """The statement of NAME with every project definition and notation that it rests on, or None if it is not there.

    A proof that it uses is not followed: it does not change what the statement says.
    """
    texts, nodes, outlines = {}, [], {}
    for path in (*local_modules(root, file).dependencies, file):
        loaded = safe_read_text(root, path)
        if loaded is None:
            raise TheoryError(f"Lean source unavailable: {path}")
        texts[path], outlines[path] = loaded[0], outline(loaded[0]).declarations
        nodes += [_Node(path, item.name, item) for item in outlines[path] if item.name is not None]
    chosen = [node for node in nodes if node.key == (file, name)]
    if len(chosen) != 1:
        return None
    [target] = chosen
    loose = {
        path: _loose(
            text,
            outlines[path],
            target.item.start if path == file else len(text),
            include_until=target.item.scoped_prefix_end if path == file else None,
        )
        for path, text in texts.items()
    }
    notations = [part for path, text in loose.items() for part in _notations(path, text, target.item)]
    by_name: dict[str, list[_Node]] = {}
    by_last: dict[str, list[_Node]] = {}
    for node in nodes:
        by_name.setdefault(node.name, []).append(node)
        by_last.setdefault(node.item.short_name, []).append(node)

    target_comments = scan(texts[file]).comments
    scoped_prefix = _without_comments(
        texts[file], target.item.start, target.item.scoped_prefix_end, target_comments
    ).strip()
    target_statement = f"{scoped_prefix} {target.item.statement}" if scoped_prefix else target.item.statement
    named = frozenset(word for word in target.item.references if word in target_statement)
    start = _Part(replace(target, item=replace(target.item, references=named)), target_statement)
    waiting, found = [start], {}
    while waiting:
        part = waiting.pop()
        used = [node for key in _uses(part.node, by_name, frozenset(texts)) for node in by_name[key[1]] if node.key == key]
        # `n.Good` and `(f n).Good` name `Nat.Good` by its last part only.
        used += [node for word in part.node.item.references for piece in word.split(".") for node in by_last.get(piece, ())]
        parts = [_Part(node, texts[node.file][node.item.start:node.item.end].strip()) for node in used
                 if node.item.kind not in _PROVED and node.key != target.key]
        parts += [notation for notation in notations if any(symbol in part.text for symbol in notation.symbols)]
        for new in parts:
            if new.node.key not in found:
                found[new.node.key] = new
                waiting.append(new)
    around = "\0".join(f"{path}\0{loose[path]}" for path in sorted(loose))
    return FullStatement(
        "\n\n".join([target_statement, *(found[key].text for key in sorted(found))]),
        hashlib.sha256(around.encode()).hexdigest(),
        "".join(f"-- {path}\n{loose[path]}\n" for path in sorted(loose) if loose[path]))
