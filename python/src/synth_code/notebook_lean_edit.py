"""What an edit does to the declarations of a Lean file.

An agent's edit may cover one declaration and nothing else. The researcher reads a changed statement
as a changed claim, because a proof of another statement proves something else. Nothing here runs Lean.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from enum import StrEnum

from synth_code.notebook_lean_lexer import Scan, TheoryError, scan
from synth_code.notebook_lean_outline import DeclarationKind, Outlined, outline

__all__ = (
    "ClaimChange", "ClaimEffect", "EditRefusal", "LeanEditError", "check_declaration_edit", "claim_changes",
    "find_declaration", "review_claims", "unfenced",
)

_PROVED = frozenset({DeclarationKind.THEOREM, DeclarationKind.LEMMA})
_ATTRIBUTE = re.compile(r"@\[(?:[^\[\]]|\[[^\[\]]*\])*\]")
_KEYWORD = re.compile(r"\b(?:theorem|lemma)\s*$")
_FENCED = re.compile(r"\s*```[\w-]*\n(.*?)\n?```\s*", re.DOTALL)
# Reserved words that begin another command. Lean reads several commands on one line.
_COMMANDS = frozenset({
    *(str(kind) for kind in DeclarationKind), "alias", "declare_syntax_cat", "elab", "elab_rules", "end", "export",
    "import", "infix", "infixl", "infixr", "initialize", "macro", "macro_rules", "mutual", "namespace", "notation",
    "notation3", "postfix", "prefix", "run_cmd", "run_elab", "run_meta", "section", "simproc", "syntax", "universe",
    "variable",
})
# With ``in`` these belong to one proof step. Without it they change what stands below them.
_SCOPED = frozenset({"attribute", "open", "set_option"})


class EditRefusal(StrEnum):
    OUTSIDE = "lean_edit_outside_declaration"
    OTHER = "lean_edit_other_declaration"
    UNREADABLE = "lean_edit_unreadable"


class LeanEditError(TheoryError):
    def __init__(self, code: EditRefusal, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class ClaimEffect(StrEnum):
    CHANGED = "changed"
    DEFINITION_CHANGED = "definition_changed"
    REMOVED = "removed"
    # The text could not be told apart into statement and proof, and it changed.
    UNREAD = "unread"


@dataclass(frozen=True, slots=True)
class ClaimChange:
    """``name`` is None when the file as a whole could not be read."""

    name: str | None
    effect: ClaimEffect
    before: str
    after: str


def find_declaration(text: str, name: str) -> Outlined:
    matches = [item for item in outline(text).declarations if item.name == name]
    if len(matches) != 1:
        raise TheoryError("missing declaration" if not matches else "ambiguous declaration")
    return matches[0]


def unfenced(answer: str) -> str:
    """A model often puts its whole answer into one code fence."""
    found = _FENCED.fullmatch(answer)
    return found.group(1) if found else answer


def _identities(text: str) -> list[tuple[DeclarationKind, str | None]]:
    return [(item.kind, item.name) for item in outline(text).declarations]


def _other_command(text: str, source: Scan, start: int) -> str | None:
    """The first word at or after ``start`` that begins a command of its own."""
    words = [(token.start, token.components[0]) for token in source.tokens
             if token.start >= start and len(token.components) == 1]
    for index, (offset, word) in enumerate(words):
        if word in _COMMANDS and text[offset] != "«":
            return word
        if word in _SCOPED:
            newline = text.find("\n", offset)
            line_end = len(text) if newline == -1 else newline
            if not any(later == "in" and place < line_end for place, later in words[index:]):
                return word
    return None


def check_declaration_edit(before: str, after: str, name: str) -> None:
    """Refuse an edit of ``before`` that is more than a new text for the declaration ``name``."""
    try:
        old, kept = find_declaration(before, name), _identities(before)
    except TheoryError as exc:
        raise LeanEditError(EditRefusal.UNREADABLE, str(exc)) from exc
    head, tail = before[: old.start], before[old.end :]
    if len(after) < len(head) + len(tail) or not (after.startswith(head) and after.endswith(tail)):
        raise LeanEditError(EditRefusal.OUTSIDE, f"only the declaration {name} may change")
    text = after[len(head) : len(after) - len(tail)]
    declared = outline(before[old.start : old.end]).declarations[0]
    try:
        source, found = scan(text), outline(text).declarations
        others = _identities(after)
    except TheoryError as exc:
        raise LeanEditError(EditRefusal.UNREADABLE, str(exc)) from exc
    if [(item.kind, item.name) for item in found] != [(declared.kind, declared.name)]:
        raise LeanEditError(EditRefusal.OTHER, f"the new text must be one {old.kind} with the name {name}")
    if source.masked[: found[0].start].strip():
        raise LeanEditError(EditRefusal.OTHER, "text before the declaration")
    if word := _other_command(text, source, found[0].name_start):
        raise LeanEditError(EditRefusal.OTHER, f"the new text has another command: {word}")
    if others != kept:
        raise LeanEditError(EditRefusal.OTHER, "the edit changes which declarations the file has")


@dataclass(frozen=True, slots=True)
class _Reading:
    """A file with its comments blank. ``bare`` keeps the strings that ``masked`` blanks."""

    text: str
    masked: str
    bare: str
    items: dict[tuple[str, int], Outlined]

    @classmethod
    def of(cls, text: str) -> _Reading:
        source = scan(text)
        pieces, offset = [], 0
        for start, end in source.comments:
            pieces += [text[offset:start], source.masked[start:end]]
            offset = end
        items: dict[tuple[str, int], Outlined] = {}
        for item in outline(text).declarations:
            if item.kind is DeclarationKind.EXAMPLE:
                continue
            name = item.name or str(item.kind)
            items[name, sum(known == name for known, _ in items)] = item
        return cls(text, source.masked, "".join([*pieces, text[offset:]]), items)

    def code(self, start: int, end: int) -> str:
        """Spaces and line breaks do not count, except where a string or a character could hold them."""
        bare = self.bare[start:end]
        return " ".join(bare.split()) if bare == self.masked[start:end] else bare.strip()

    def claim(self, item: Outlined) -> tuple[str, str]:
        prefix = _KEYWORD.sub("", _ATTRIBUTE.sub("", self.bare[item.start : item.name_start]))
        return " ".join(prefix.split()), self.code(item.name_start, item.proof_start)

    def statement_may_go_on(self, item: Outlined) -> bool:
        """The cases of a ``match`` in a statement look like the cases of a proof."""
        return (
            not self.masked.startswith(":=", item.proof_start)
            and re.search(r"\bmatch\b", self.masked[item.name_start : item.proof_start]) is not None
        )


def _compare(old: _Reading, new: _Reading, before: Outlined, after: Outlined) -> ClaimChange | None:
    name = before.name or before.kind.value
    whole = (old.text[before.start : before.end], new.text[after.start : after.end])
    same_text = old.code(before.start, before.end) == new.code(after.start, after.end)
    if before.kind not in _PROVED or after.kind not in _PROVED:
        return None if same_text else ClaimChange(name, ClaimEffect.DEFINITION_CHANGED, *whole)
    if old.claim(before) != new.claim(after):
        # The words before the name, such as `open Real in`, belong to the claim.
        shown = (old.text[before.start : before.proof_start], new.text[after.start : after.proof_start])
        return ClaimChange(name, ClaimEffect.CHANGED, *(text.strip() for text in shown))
    if before.opened != after.opened or not same_text and old.statement_may_go_on(before):
        return ClaimChange(name, ClaimEffect.UNREAD, *whole)
    return None


def claim_changes(before: str, after: str) -> tuple[ClaimChange, ...]:
    """What the edit changes in the claims of a file. An empty answer covers only the declarations themselves:
    a changed ``variable`` or import can still change what they say."""
    try:
        old, new = _Reading.of(before), _Reading.of(after)
    except TheoryError:
        return (ClaimChange(None, ClaimEffect.UNREAD, "", ""),)
    found = []
    for key, item in old.items.items():
        if (now := new.items.get(key)) is None:
            text = old.text[item.start : item.end]
            found.append(ClaimChange(item.name or item.kind.value, ClaimEffect.REMOVED, text, ""))
        elif change := _compare(old, new, item, now):
            found.append(change)
    return tuple(found)


def review_claims(target: str, before: str, after: str) -> list[dict[str, str | None]]:
    """The claim changes of one reviewed file edit, for the review page."""
    return [asdict(change) for change in claim_changes(before, after)] if target.endswith(".lean") else []
