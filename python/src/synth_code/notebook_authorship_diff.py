"""Which parts of a line an edit left as they were, found with bounded work.

Words and symbols are compared. Spaces and punctuation are not: they stay when they still stand beside an unchanged
word, and between two changed ones they go with the change. The shortest edit of the whole text comes first. Only when
it costs more than its share of the work is the text cut, at lines that stayed and then at words that occur once in
both sides, and each part tried by itself. A cut can part equal words. So in a text that had to be cut, a new word that
also stood in the old text and found no partner there is doubtful: nobody can say whether it was left as it was.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import accumulate, pairwise
from typing import TypeVar

from .limits import LIMITS

__all__ = ("Comparison", "Kept", "compare", "is_word", "places_left", "tokens_of", "words_across")

# Marks and joiners stay with the sign before them. Scripts without spaces count by sign, all others by word.
_MARK = "\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe00-\ufe0f\ufe20-\ufe2f\U0001f3fb-\U0001f3ff"
_SIGN = "\u0e00-\u0e7f\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
_TOKEN = re.compile(
    rf"\s|[{_SIGN}][{_MARK}]*|(?:[^\W{_SIGN}][{_MARK}]*)+|[^\s](?:[{_MARK}]|\u200d[^\s])*"
)
_LINE = re.compile(r"[^\n]*\n|[^\n]+")

Pair = tuple[int, int]
Item = TypeVar("Item")


@dataclass(frozen=True, slots=True)
class Kept:
    """An unchanged range: where it was, where it is, and its length, in characters."""

    before: int
    after: int
    length: int


@dataclass(frozen=True, slots=True)
class Comparison:
    """The unchanged ranges in order, and the ranges of the new text of which it is not known whether they changed."""

    kept: tuple[Kept, ...]
    doubtful: tuple[Pair, ...]


@dataclass(slots=True)
class _Work:
    left: int

    def share(self, part: int, whole: int) -> _Work:
        """The share of PART in what is left for WHOLE, once reading each item of WHOLE is set aside."""
        return _Work(max(self.left - whole, 0) * part // max(whole, 1))

    def pays(self, amount: int) -> bool:
        self.left -= amount
        return self.left >= 0


@lru_cache(maxsize=LIMITS.notebook_authorship_known_signs)
def _is_word(token: str) -> bool:
    """A word or a symbol. Punctuation, spaces and invisible signs are not."""
    if any(map(str.isalnum, token)):
        return True  # A sign with marks on it.
    kind = unicodedata.category(token[0])
    return kind[0] not in "PZ" and kind not in ("Cc", "Cf")


def is_word(token: str) -> bool:
    return token.isalnum() or _is_word(token)


def tokens_of(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _once(items: Sequence[str]) -> dict[str, int]:
    counts = Counter(items)
    return {item: at for at, item in enumerate(items) if counts[item] == 1}


def _anchors(old: Sequence[str], new: Sequence[str]) -> list[Pair]:
    """The longest row of items in the same order that occur once in each."""
    was, now = _once(old), _once(new)
    pairs = [(at, now[item]) for item, at in was.items() if item in now]
    ends: list[int] = []
    last: list[int] = []
    before: list[int] = []
    for number, (_, at) in enumerate(pairs):
        place = bisect_left(ends, at)
        before.append(last[place - 1] if place else -1)
        ends[place : place + 1] = [at]
        last[place : place + 1] = [number]
    found, number = [], last[-1] if last else -1
    while number >= 0:
        found.append(pairs[number])
        number = before[number]
    return found[::-1]


def _shared(old: Sequence[str], new: Sequence[str]) -> tuple[list[int], list[int]]:
    """The places of the items that both rows have. All others are changed for certain and need no comparison."""
    both = set(old) & set(new)
    return [at for at, item in enumerate(old) if item in both], [at for at, item in enumerate(new) if item in both]


def _shortest(old: Sequence[str], new: Sequence[str], work: _Work) -> list[Pair] | None:
    """The pairs of the shortest edit, or None when it costs more than what is left (Myers 1986)."""
    size_old, size_new = len(old), len(new)
    ends = [0, 0, 0]  # How far each diagonal got: from -CHANGES - 1 to CHANGES + 1.
    trail: list[list[int]] = []
    for changes in range(size_old + size_new + 1):
        trail.append(ends)
        reached = [0] * (2 * changes + 5)
        steps = changes + 1
        for place in range(1, 2 * changes + 2, 2):
            down, right = ends[place + 1], ends[place - 1] + 1
            x = down if place == 1 or place != 2 * changes + 1 and right <= down else right
            y = start = x - (place - 1 - changes)
            while x < size_old and y < size_new and old[x] == new[y]:
                x, y = x + 1, y + 1
            steps += y - start
            reached[place + 1] = x
            if x >= size_old and y >= size_new:
                return _walked(trail, size_old, size_new)
        if not work.pays(steps):
            return None
        ends = reached
    return []


def _walked(trail: Sequence[list[int]], x: int, y: int) -> list[Pair]:
    pairs: list[Pair] = []
    for changes in range(len(trail) - 1, -1, -1):
        ends, place = trail[changes], x - y + changes + 1
        down, right = ends[place + 1], ends[place - 1] + 1
        is_down = place == 1 or place != 2 * changes + 1 and right <= down
        from_x = down if is_down else right - 1
        from_y = from_x - (x - y + (1 if is_down else -1))
        while x > from_x and y > from_y and x and y:
            x, y = x - 1, y - 1
            pairs.append((x, y))
        x, y = max(from_x, 0), max(from_y, 0)
    return pairs[::-1]


Stretch = tuple[int, int, int, int]
# The part of its share that a stretch may spend on its shortest edit while it can still be cut.
_FIRST_TRY = LIMITS.notebook_authorship_first_try


@dataclass(slots=True)
class _Matching:
    """Pairs of equal items of two rows."""

    old: Sequence[str]
    new: Sequence[str]
    work: _Work
    pairs: list[Pair] = field(default_factory=list)

    def run(self, stretches: Sequence[Stretch]) -> None:
        """Compare each A..A_END with B..B_END once the whole was too much.

        The work left is shared by size, so none takes that of a later one.
        """
        waiting = list(reversed(stretches))
        is_whole = len(waiting) == 1
        size = sum(map(_size, waiting))
        while waiting:
            stretch = waiting.pop()
            parts = self._tried(stretch, self.work.share(_size(stretch), size), is_whole)
            is_whole = False
            size += sum(map(_size, parts)) - _size(stretch)
            waiting += reversed(parts)

    def _tried(self, stretch: Stretch, share: _Work, is_known: bool) -> Sequence[Stretch]:
        """Pair one stretch, or say in which parts it is to be tried. One known to be too much is cut at once."""
        a, a_end, b, b_end = self._trimmed(*stretch)
        if a == a_end or b == b_end:
            return ()
        old, new = self.old[a:a_end], self.new[b:b_end]
        if not self.work.pays(len(old) + len(new)):
            return ()
        was, now = _shared(old, new)
        old, new = [old[at] for at in was], [new[at] for at in now]
        anchors = _anchors(old, new)
        limit = share.left // _FIRST_TRY if anchors else share.left
        spent = _Work(limit)
        pairs = None if anchors and is_known else _shortest(old, new, spent)
        self.work.pays(limit - max(spent.left, 0))
        if pairs is not None:
            self.pairs += [(a + was[x], b + now[y]) for x, y in pairs]
            return ()
        if not anchors:
            return ()
        # Each anchor starts the part after it, where it is paired.
        cuts = [(a, b), *((a + was[x], b + now[y]) for x, y in anchors), (a_end, b_end)]
        return [(x, x_end, y, y_end) for (x, y), (x_end, y_end) in pairwise(cuts)]

    def _trimmed(self, a: int, a_end: int, b: int, b_end: int) -> Stretch:
        """The stretch without its equal start and end, which are paired."""
        while a < a_end and b < b_end and self.old[a] == self.new[b]:
            self.pairs.append((a, b))
            a, b = a + 1, b + 1
        while a < a_end and b < b_end and self.old[a_end - 1] == self.new[b_end - 1]:
            a_end, b_end = a_end - 1, b_end - 1
            self.pairs.append((a_end, b_end))
        return a, a_end, b, b_end

    def whole(self) -> bool:
        """Compare all at once within a part of the work. False when that is not enough: then nothing is paired."""
        a, a_end, b, b_end = self._trimmed(0, len(self.old), 0, len(self.new))
        was, now = _shared(self.old[a:a_end], self.new[b:b_end])
        limit = self.work.left // _FIRST_TRY
        spent = _Work(limit)
        pairs = _shortest([self.old[a + at] for at in was], [self.new[b + at] for at in now], spent)
        self.work.pays(limit - max(spent.left, 0))
        if pairs is None:
            self.pairs.clear()
            return False
        self.pairs += [(a + was[x], b + now[y]) for x, y in pairs]
        return True


def _size(stretch: Stretch) -> int:
    a, a_end, b, b_end = stretch
    return a_end - a + b_end - b


@dataclass(frozen=True, slots=True)
class _Words:
    """A text as its tokens, with the place of each and which of them are words."""

    tokens: list[str]
    starts: tuple[int, ...]
    words: list[int]

    @classmethod
    def read(cls, text: str) -> _Words:
        tokens = _TOKEN.findall(text)
        starts = tuple(accumulate(map(len, tokens), initial=0))
        return cls(tokens, starts, [at for at, token in enumerate(tokens) if is_word(token)])

    def named(self) -> list[str]:
        return [self.tokens[at] for at in self.words]

    def at(self, place: int) -> int:
        """The first word at or after a character."""
        return bisect_left(self.words, bisect_left(self.starts, place))


def compare(before: str, after: str, work: int = LIMITS.notebook_authorship_max_work) -> Comparison:
    old, new, budget = _Words.read(before), _Words.read(after), _Work(work)
    matching = _Matching(old.named(), new.named(), budget)
    is_cut = not matching.whole()
    if is_cut:
        matching.run([
            (old.at(a), old.at(a_end), new.at(b), new.at(b_end))
            for a, a_end, b, b_end in _by_line(before, after, budget)
        ])
    pairs = [(old.words[a], new.words[b]) for a, b in sorted(matching.pairs)]
    return Comparison(tuple(_ranges(old, new, pairs)), tuple(_doubtful(new, matching)) if is_cut else ())


def _doubtful(new: _Words, matching: _Matching) -> Iterator[Pair]:
    """The words without a partner that also stand without one in the old text, in characters. Neighbours are one."""
    paired_old, paired_new = {a for a, _ in matching.pairs}, {b for _, b in matching.pairs}
    left = {word for at, word in enumerate(matching.old) if at not in paired_old}
    first = last = None
    for at, word in enumerate(matching.new):
        if at in paired_new or word not in left:
            continue
        if last is not None and first is not None and at > last + 1:
            yield new.starts[new.words[first]], new.starts[new.words[last] + 1]
            first = None
        first, last = at if first is None else first, at
    if first is not None and last is not None:
        yield new.starts[new.words[first]], new.starts[new.words[last] + 1]


def words_across(text: str, places: Sequence[int], before: str) -> Iterator[tuple[int, int, list[int], bool, bool]]:
    """The words of TEXT that PLACES, in order, stand inside of.

    Each has its start and end, the places in it, and whether BEFORE has the word, and any of its parts.
    """
    if not places:
        return
    held, start = set(_TOKEN.findall(before)), 0
    for token in _TOKEN.findall(text):
        end = start + len(token)
        if inside := places[bisect_right(places, start) : bisect_left(places, end)]:
            edges = pairwise((start, *inside, end))
            parts = {part for a, b in edges for part in _TOKEN.findall(text[a:b])}
            yield start, end, list(inside), token in held, not parts.isdisjoint(held)
        start = end


def places_left(old: Sequence[Item], left: Sequence[Item]) -> tuple[list[int], list[int]] | None:
    """LEFT is what stays of OLD when parts of it are deleted: the first and the last place each item can be from.

    An item can be from every place between these two that has the same item. None when LEFT is not a part of OLD.
    """
    first = _first_places(old, left)
    if first is None:
        return None
    last = _first_places(old[::-1], left[::-1])
    assert last is not None
    return first, [len(old) - 1 - at for at in reversed(last)]


def _first_places(old: Sequence[Item], left: Sequence[Item]) -> list[int] | None:
    found, at = [], -1
    for item in left:
        try:
            at = old.index(item, at + 1)
        except ValueError:
            return None
        found.append(at)
    return found


def _by_line(before: str, after: str, work: _Work) -> list[Stretch]:
    """The texts cut at the start of each line that both have, in characters. A text of one line is one stretch."""
    old, new = _LINE.findall(before), _LINE.findall(after)
    cuts: list[Pair] = [(0, 0)]
    if len(old) > 1 and len(new) > 1:
        limit = work.left // 2
        matching = _Matching(old, new, _Work(limit))
        if not matching.whole():
            matching.run([(0, len(old), 0, len(new))])
        work.pays(limit - max(matching.work.left, 0))
        was, now = (tuple(accumulate(map(len, lines), initial=0)) for lines in (old, new))
        for a, b in sorted(matching.pairs):
            cuts += [(was[a], now[b]), (was[a + 1], now[b + 1])]
    cuts.append((len(before), len(after)))
    return [(a, a_end, b, b_end) for (a, b), (a_end, b_end) in pairwise(cuts) if (a, b) != (a_end, b_end)]


def _ranges(old: _Words, new: _Words, pairs: Sequence[Pair]) -> list[Kept]:
    """PAIRS of equal tokens as ranges of characters, with the spaces and punctuation that still stand beside them."""
    found: list[Kept] = []

    def add(a: int, b: int, count: int) -> None:
        if not count:
            return
        was, now, length = old.starts[a], new.starts[b], old.starts[a + count] - old.starts[a]
        if found and found[-1].before + found[-1].length == was and found[-1].after + found[-1].length == now:
            found[-1] = Kept(found[-1].before, found[-1].after, found[-1].length + length)
        else:
            found.append(Kept(was, now, length))

    at, to = -1, -1
    for a, b in (*pairs, (len(old.tokens), len(new.tokens))):
        between_old, between_new = a - at - 1, b - to - 1
        limit, head = min(between_old, between_new), 0
        while head < limit and _same_filler(old.tokens[at + 1 + head], new.tokens[to + 1 + head]):
            head += 1
        tail = 0
        while tail < limit - head and _same_filler(old.tokens[a - 1 - tail], new.tokens[b - 1 - tail]):
            tail += 1
        add(at + 1, to + 1, head)
        add(a - tail, b - tail, tail)
        if a < len(old.tokens):
            add(a, b, 1)
        at, to = a, b
    return found


def _same_filler(one: str, other: str) -> bool:
    return one == other and not _is_word(one)
