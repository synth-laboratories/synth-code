"""Whether a value beside a name such as `password` or `token` is ordinary text of code and not a secret (SUB-1529).

An agent reads code all day, and most of what stands behind `token =` names something. A secret looks random: letters
and digits that change places often, or letters in an order that no word has. A password of plain words does not look
random, so it passes: say so where a person decides.
"""

from __future__ import annotations

import re
from typing import Final

from .redact import SecretKind

__all__ = ("looks_random", "ordinary")

_CHANGES_MIN: Final = 3  # between letters and digits, in one word: `Tr0ub4dor` has four, `cl100k` two
_RUN_CHARS_MAX: Final = 2.3  # the mean length of a run in a random word; words of code are longer
_WORD_CHARS_MIN: Final = 8
_MIXED_RUN_CHARS_MAX: Final = 3  # the same, for a word of 12 or more with capitals, small letters and digits
_MIXED_CHARS_MIN: Final = 12
_KEY_CHARS_MIN: Final = 32  # one word this long with capitals, small letters and digits is a key: an AWS secret has 40
_WORD: Final = re.compile(r"[A-Za-z0-9]+")
_RUN: Final = re.compile(r"[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_CHANGE: Final = re.compile(r"(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])")
_MIXED: Final = re.compile(r"(?=.*[a-z])(?=.*[A-Z])(?=.*[0-9])")
_SIGN: Final = re.compile(r"[@!#$%^&*+=]")
_PLACEHOLDER: Final = re.compile(
    r"(?i)(?:your|my|the|a|api|key|keys|here|password|passwd|pass|passw0rd|p4ssw0rd|secret|token|change|me|example|test|testing|dummy|fake|"
    r"sample|placeholder|x{3,}(?!x)|foo|bar|baz|abc|qwerty|value|insert|replace|this|with|todo|none|null|redacted|[^A-Za-z])+")
_VERSION: Final = re.compile(r"\bv[0-9]+(?:alpha|beta|rc)[0-9]+\b")
_REFERENCE: Final = re.compile(r"\$[A-Za-z_{(]|%[A-Z_]+%|\{\{|\b(?:process\.env|os\.environ|getenv|env\.)")
_PATH: Final = re.compile(r"(?:~|\.{1,2})?/|[A-Za-z]:\\|[a-z][a-z0-9+.-]*://")
# `sk`, `loading`, `spinner`, joined by dashes: a class name of short words. A key has a long part.
_CLASS_NAME: Final = re.compile(r"(?:sk|pk|rk)(?:-[a-z]{1,12}){3,}")


def looks_random(value: str) -> bool:
    """Whether VALUE, without its quotes, looks made by a machine and not by a person who names something."""
    if _PLACEHOLDER.fullmatch(value) or _REFERENCE.match(value) or _PATH.match(value):
        return False
    words = _WORD.findall(_VERSION.sub("", value))
    if any(len(_CHANGE.findall(word)) >= _CHANGES_MIN for word in words):
        return True
    if any(len(word) >= _KEY_CHARS_MIN and _MIXED.match(word) for word in re.findall(r"[A-Za-z0-9+/]+", value)):
        return True
    if " " in value:
        return False
    if _SIGN.search(value) and any(sign.isdigit() for sign in value) and any(sign.isalpha() for sign in value):
        return True
    return any(_mean_run(word) < _RUN_CHARS_MAX for word in words if len(word) >= _WORD_CHARS_MIN) or any(
        _mean_run(word) < _MIXED_RUN_CHARS_MAX for word in words if len(word) >= _MIXED_CHARS_MIN and _MIXED.match(word))


def _mean_run(word: str) -> float:
    return len(word) / len(_RUN.findall(word))


def ordinary(kind: SecretKind, found: str) -> bool:
    """Whether FOUND, which has the shape of KIND, is no secret. A key by its own format always is one."""
    match kind:
        case SecretKind.ASSIGNMENT:
            return not looks_random(found.strip("\\'\""))
        case SecretKind.NETRC:  # `login page password reset`
            return found.isalpha() and found.islower()
        case SecretKind.PROVIDER_KEY:
            return _CLASS_NAME.fullmatch(found) is not None
    return False
