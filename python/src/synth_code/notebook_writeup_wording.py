"""What a rewritten sentence may not change (SUB-315).

A model may improve the wording of a sentence. It may not move a number, turn a comparison round,
or make a claim stronger or weaker. The check compares the two sentences and needs no model. It is
strict on purpose: a refused good sentence costs a retry, an accepted wrong one costs the paper.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

from .notebook_outline import block_metadata
from .notebook_project import Block
from .notebook_writeup_numbers import Number, numbers_in

__all__ = ("RewriteProblem", "new_words", "rewrite_problems", "write_up_problems")

_MAX_GROWTH = 1.6
_MAX_NEW_SHARE = 0.4
# How far after "lower" its "than" may stand.
_REACH = 8


class RewriteProblem(StrEnum):
    EMPTY = "empty"
    SHAPE = "more_than_one_paragraph"
    LENGTH = "length"
    NUMBER = "number_changed"
    UNIT = "unit_changed"
    COMPARISON = "comparison_changed"
    NEGATION = "negation_changed"
    STRENGTH = "strength_changed"
    CAUSE = "cause_changed"
    SCOPE = "scope_changed"
    NAME = "name_changed"
    NEW_CONTENT = "new_content"


_UP = frozenset("""higher greater more above exceed exceeds exceeded better best improve improves
improved improvement
win wins won beat beats beaten outperform outperforms outperformed gain gains gained increase
increases increased
faster larger longer stronger rise rises rose most ahead""".split())
_DOWN = frozenset("""lower less fewer below worse worst lose loses lost drop drops dropped decrease
decreases decreased
decline declines declined slower smaller shorter weaker fall falls fell least behind reduce reduces reduced
underperform underperforms underperformed regress regresses regressed""".split())
_SAME = frozenset("same equal equals equally identical unchanged tie ties tied match matches matched".split())
_NEGATIVE = frozenset("""not no never none nothing neither nor without cannot fail fails failed
failure unable absent
lacks lack lacked hardly barely""".split())
_WEAK = frozenset("""may might could can suggest suggests suggested indicate indicates indicated
appear appears appeared
seem seems seemed likely unlikely possibly perhaps probably about approximately roughly nearly
almost some sometimes
often partly tentative preliminary expect expected""".split())
_STRONG = frozenset("""prove proves proved proven demonstrate demonstrates demonstrated establish
establishes established
confirm confirms confirmed guarantee guarantees guaranteed always all every each any certainly
clearly significant
significantly substantial substantially dramatic dramatically strongly robust robustly consistently conclusive
conclusively replicated definitive definitively must considerably vastly far much entirely
completely""".split())
_CAUSAL = frozenset("""because cause causes caused causing due drive drives driven explain explains
explained therefore
thus hence lead leads led result results resulted owing attributable enable enables enabled produce
produces""".split())
_SCOPE = frozenset("""only except unless if when where under within held-out alone but however
although despite while
until than against versus over""".split())
_GRAMMAR = frozenset("""a an the this that these those it its they their them we our i he she of in
on at to for from by with
as and or is are was were be been being has have had do does did which who whose what there here
then so also both
into per between across during after before""".split())
_WORD = re.compile(r"[A-Za-z][A-Za-z'’]*(?:-[A-Za-z]+)*")
_NAME = re.compile(
    r"`[^`]*+`|\[\[[^\]]*+\]\]|\{\{[^}]*+\}\}|\\[A-Za-z]++|https?://\S++"
    r"|(?<!\S)[^\s@]++@\S++|(?<![\w.-])[\w.-]++/[\w./-]++|\$[^$]*+\$"
    r"|\b[^\Wa-z0-9_]*+[a-z0-9_][^\WA-Z_]*+[A-Z_]\w*+\b|\b[A-Z]{2,}\w*+\b"
)
_CAPITAL = re.compile(r"(?<=[\w,;:)] )[A-Z][\w-]*")


def _words(text: str) -> list[str]:
    plain = _NAME.sub(" ", text)
    words = []
    for word in _WORD.findall(plain):
        lowered = word.lower().replace("’", "'")
        if lowered.endswith("n't"):
            words.append("not")
            continue
        words.append(lowered)
    return words


def _stem(word: str) -> str:
    for ending in ("ing", "ed", "es", "s", "ly"):
        if word.endswith(ending) and len(word) - len(ending) >= 4:
            return word.removesuffix(ending)
    return word


def _number_key(number: Number) -> tuple[float, float, bool, bool]:
    return (number.value, number.half_unit, number.percent, number.signed and number.value < 0)


def _unit_after(text: str, number: Number) -> str:
    following = _WORD.match(text[number.start + len(number.text):].lstrip(" -"))
    return "" if following is None or following[0].lower() in _GRAMMAR else _stem(following[0].lower())


def _marks(words: list[str], group: frozenset[str]) -> Counter[str]:
    return Counter(_stem(word) for word in words if word in group)


def _directions(words: list[str]) -> list[str]:
    return [
        "up" if word in _UP else "down" if word in _DOWN else "same"
        for word in words if word in _UP or word in _DOWN or word in _SAME
    ]


@dataclass(frozen=True, slots=True)
class _Comparison:
    """One comparison: the words before it, and the thing that is compared with."""

    left: frozenset[str]
    object: str | None
    after_than: bool


def _comparisons(words: list[str]) -> tuple[_Comparison, ...]:
    plain = _GRAMMAR | _SCOPE
    found = []
    for at, word in enumerate(words):
        if word not in _UP and word not in _DOWN and word not in _SAME:
            continue
        rest = words[at + 1:]
        marks = [index for index, item in enumerate(rest[:_REACH]) if item in ("than", "as", "against", "versus")]
        target = next((item for item in rest[marks[0] if marks else 0:] if item not in plain), None)
        found.append(_Comparison(
            frozenset(map(_stem, words[:at])), None if target is None else _stem(target), bool(marks)
        ))
    return tuple(found)


def _turned(old: _Comparison, new: _Comparison) -> bool:
    """"A beats B" became "B beats A", or A is now compared with something else."""
    if old.object is None or new.object is None or old.object == new.object:
        return False
    if old.after_than and new.after_than:
        return True
    return old.object in new.left and new.object in old.left


def _comparison_changed(old: list[str], new: list[str]) -> bool:
    return _directions(old) != _directions(new) or any(
        _turned(a, b) for a, b in zip(_comparisons(old), _comparisons(new), strict=True)
    )


def new_words(before: str, after: str) -> tuple[str, ...]:
    """The content words a reader should look at: they are not in the original."""
    known = {_stem(word) for word in _words(before)}
    return tuple(dict.fromkeys(
        word for word in _words(after) if word not in _GRAMMAR and _stem(word) not in known
    ))


def rewrite_problems(before: str, after: str) -> tuple[RewriteProblem, ...]:
    """Every way the new wording says something else. An empty result is an acceptable rewrite."""
    if not after.strip():
        return (RewriteProblem.EMPTY,)
    problems = []
    if "\n" in after.strip():
        problems.append(RewriteProblem.SHAPE)
    if len(after) > max(len(before) * _MAX_GROWTH, len(before) + 40):
        problems.append(RewriteProblem.LENGTH)
    old, new = _words(before), _words(after)
    old_numbers, new_numbers = numbers_in(before), numbers_in(after)
    if [_number_key(n) for n in old_numbers] != [_number_key(n) for n in new_numbers]:
        problems.append(RewriteProblem.NUMBER)
    elif [_unit_after(before, n) for n in old_numbers] != [_unit_after(after, n) for n in new_numbers] or before.count("±") != after.count("±"):
        problems.append(RewriteProblem.UNIT)
    if _comparison_changed(old, new):
        problems.append(RewriteProblem.COMPARISON)
    if sum(word in _NEGATIVE for word in old) != sum(word in _NEGATIVE for word in new):
        problems.append(RewriteProblem.NEGATION)
    for problem, *groups in (
        (RewriteProblem.STRENGTH, _WEAK, _STRONG), (RewriteProblem.CAUSE, _CAUSAL), (RewriteProblem.SCOPE, _SCOPE),
    ):
        if any(_marks(old, group) != _marks(new, group) for group in groups):
            problems.append(problem)
    if Counter(_NAME.findall(before)) != Counter(_NAME.findall(after)) or (
        {word.lower() for word in _CAPITAL.findall(after)} - {word.lower() for word in _WORD.findall(before)}
    ):
        problems.append(RewriteProblem.NAME)
    content = [word for word in new if word not in _GRAMMAR]
    if content and len(new_words(before, after)) > max(1, _MAX_NEW_SHARE * len(content)):
        problems.append(RewriteProblem.NEW_CONTENT)
    return tuple(problems)


def write_up_problems(block: Block, after: str) -> tuple[RewriteProblem, ...]:
    """The check for an agent's edit of a write-up sentence. Any other block is not held to it."""
    mark = block_metadata(block).get("writeup")
    if not isinstance(mark, dict) or not mark.get("id"):
        return ()
    return rewrite_problems(block.text, after)
