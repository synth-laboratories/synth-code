"""The TeX comments that name the notebook source of the text after them. They are written and read here only."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .notebook_paper import require_id

__all__ = ("CLAIM_BOUNDARY", "Mark", "SourceKind", "claim_end", "claim_label", "read_mark", "source_mark")


class SourceKind(StrEnum):
    # A line put into a paper without evidence.
    BLOCK = "synth-block: "
    # A line put into a paper with its evidence, which is named.
    EVIDENCE = "synth-evidence: "
    # A line of a generated manuscript. Its text ends at a comment of its own.
    CLAIM = "synth-begin claim:"
    # The question whose assumptions follow. They are not the words of its line.
    QUESTION = "synth-question: "


_CLAIM_END = "synth-end claim:"
_ID = r"([a-zA-Z0-9_-]{1,128})"
_WORDS = {str(kind).replace(" ", ""): kind for kind in SourceKind} | {_CLAIM_END.replace(" ", ""): None}
_MARK = re.compile(
    r"[ \t]*%[ \t]*("
    + "|".join(r"[ \t]*".join(map(re.escape, str(word).split())) for word in (*SourceKind, _CLAIM_END))
    + rf")[ \t]*{_ID}(?:[ \t]|$)"
)
# Both comments of a generated passage, each on a line of its own.
CLAIM_BOUNDARY = re.compile(rf"(?m)^% synth-(begin|end) (claim:{_ID[1:-1]})\s*$")


@dataclass(frozen=True, slots=True)
class Mark:
    """What the text after a comment comes from. Without a kind the text that came from NAME ends here."""

    kind: SourceKind | None
    name: str


def claim_label(block_id: str) -> str:
    return "claim:" + require_id(block_id)


def source_mark(kind: SourceKind, name: str, revision: str = "") -> str:
    """The comment before text of KIND. A revision is shortened; a generated passage has none."""
    mark = f"% {kind}{require_id(name)}"
    return mark if kind is SourceKind.CLAIM or not revision else f"{mark} rev:{revision[:12]}"


def claim_end(name: str) -> str:
    return f"% {_CLAIM_END}{require_id(name)}"


def read_mark(line: str) -> Mark | None:
    found = _MARK.match(line)
    return None if found is None else Mark(_WORDS[re.sub(r"\s", "", found[1])], found[2])
