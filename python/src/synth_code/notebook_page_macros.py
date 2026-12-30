"""Which lines of a page define the macros that a later line can use, and which of them a paper lacks."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from .math_macros import NO_MACROS, Definition, Owner, Scope, definitions, may_define
from .notebook_page_blocks import Words, page_parts

__all__ = ["macros_before", "missing_macros"]

_CODE = re.compile(r"`[^`\n]*`")


def _defined(text: str) -> tuple[Definition, ...]:
    if not may_define(text):
        return ()
    words = "\n\n".join(part.span.of(text) for part in page_parts(text) if isinstance(part, Words))
    return definitions(_CODE.sub("", words))


def macros_before(texts: Iterable[str]) -> list[list[str]]:
    """For each text of a page, in order, the earlier ones with a definition that it can use."""
    scope = NO_MACROS
    definers: list[tuple[str, frozenset[str]]] = []
    found: list[list[str]] = []
    for text in texts:
        used = scope.for_text(text).own
        found.append([earlier for earlier, names in definers if not names.isdisjoint(used)] if used else [])
        if defined := _defined(text):
            scope = scope.with_all(defined, Owner.AGENT)
            definers.append((text, frozenset(one.name for one in defined)))
    return found


def missing_macros(text: str, page: Sequence[str], manuscript: Scope) -> tuple[str, ...]:
    """The macros of its PAGE that TEXT uses and the MANUSCRIPT does not define."""
    scope = NO_MACROS.with_all((one for line in page for one in _defined(line)), Owner.AGENT)
    return tuple(sorted(name for name in scope.for_text(text).own if name not in manuscript.shared))
