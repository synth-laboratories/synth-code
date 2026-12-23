"""Lean declaration names as a manuscript line writes them (§9.2)."""

from __future__ import annotations

import re
from collections.abc import Container

__all__ = ["lean_references"]

_IDENT = r"[A-Za-z_][A-Za-z_0-9']*"
_NOT_IN_NAME = r"(?<![A-Za-z0-9_.-])"
_PREFIXED = re.compile(rf"{_NOT_IN_NAME}lean:({_IDENT}(?:\.{_IDENT})*)")
_FRONTIER = re.compile(rf"{_NOT_IN_NAME}(FE\d+\.{_IDENT}(?:\.{_IDENT})*)")
_QUALIFIED = re.compile(rf"{_NOT_IN_NAME}({_IDENT}(?:\.{_IDENT})+)")


def lean_references(line: str, *, prose: str, known: Container[str]) -> tuple[str, ...]:
    """Names marked `lean:` or `FE<n>.` anywhere in the line, then `known` names in its prose."""
    line, prose = (text.replace(r"\_", "_") for text in (line, prose))
    marked = [match[1] for pattern in (_PREFIXED, _FRONTIER) for match in pattern.finditer(line)]
    qualified = [match[1] for match in _QUALIFIED.finditer(prose) if match[1] in known]
    return tuple(dict.fromkeys(marked + qualified))
