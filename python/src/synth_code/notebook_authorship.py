"""Who wrote each part of a notebook line: a person, an agent, or not recorded.

A record is a run of lengths over the line's text and lives in the block's metadata beside a digest of that text.
Offsets and lengths count UTF-16 code units, as the Mac app does. A record that does not fit its text, or does not
read, says nothing: the whole line is then not recorded, and never a person's by default.
"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_right
from collections.abc import Callable, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from heapq import heapify, heappop, heappush
from itertools import accumulate, pairwise
from typing import TypeVar

from .limits import LIMITS
from .notebook_authorship_diff import Comparison, Kept, compare, is_word, places_left, tokens_of, words_across
from .notebook_project import Block

__all__ = (
    "AUTHORSHIP_KEY",
    "NOBODY",
    "PERSON",
    "AuthoredText",
    "Authoring",
    "Copy",
    "Run",
    "Writer",
    "WriterKind",
    "after_edit",
    "after_rewrite",
    "after_split",
    "after_told",
    "authored",
    "fitted",
    "is_withheld",
    "joined",
    "make_room",
    "typed",
    "units",
    "with_authors",
    "with_copies",
    "withheld",
    "without_authors",
    "written_by",
)

AUTHORSHIP_KEY = "authorship"
_MARKED = f'"{AUTHORSHIP_KEY}"'
_MAX_RUNS = LIMITS.notebook_authorship_max_runs
# One change in a line leaves three runs. A record is not made coarser than that to make room for others.
_FEWEST_RUNS = LIMITS.notebook_authorship_least_runs
# The steps a record that does not fit is made coarser by.
_COARSER_RUNS = tuple(_MAX_RUNS >> step for step in range(1, _MAX_RUNS.bit_length())) + (0,)
_DIGEST_CHARS = LIMITS.notebook_authorship_digest_chars
_REFERENCE = re.compile(r"[a-f0-9]{32}")

Item = TypeVar("Item", bound=Hashable)
Mark = TypeVar("Mark", bound=Hashable)


class WriterKind(StrEnum):
    HUMAN = "human"
    AGENT = "agent"
    NOT_RECORDED = "not_recorded"


@dataclass(frozen=True, slots=True)
class Writer:
    """Who a write counts for. The reference names a record of the private owner store and says nothing by itself."""

    kind: WriterKind
    reference: str | None = None

    def __post_init__(self) -> None:
        if self.reference is not None and (
            self.kind is not WriterKind.AGENT or _REFERENCE.fullmatch(self.reference) is None
        ):
            raise ValueError("invalid authorship reference")


PERSON = Writer(WriterKind.HUMAN)
NOBODY = Writer(WriterKind.NOT_RECORDED)


@dataclass(frozen=True, slots=True)
class Run:
    length: int
    writer: Writer


class _Cover:
    """Runs that are asked for many ranges."""

    def __init__(self, runs: tuple[Run, ...]) -> None:
        self._runs = runs
        self._ends = tuple(accumulate(run.length for run in runs))

    def between(self, start: int, end: int) -> Iterator[tuple[int, int, Writer]]:
        """Start, end and writer of each part of START..END."""
        at = bisect_right(self._ends, start)
        while start < end:
            right = min(self._ends[at], end)
            yield start, right, self._runs[at].writer
            start, at = right, at + 1


@dataclass(frozen=True, slots=True)
class AuthoredText:
    """A text and the runs that cover it exactly."""

    text: str
    runs: tuple[Run, ...]

    def __post_init__(self) -> None:
        if any(run.length <= 0 for run in self.runs) or sum(run.length for run in self.runs) != units(self.text):
            raise ValueError("authorship does not cover its text")

    @property
    def is_recorded(self) -> bool:
        return any(run.writer.kind is not WriterKind.NOT_RECORDED for run in self.runs)

    def units_of(self, reference: str | None) -> int:
        """How much of the text has this reference."""
        return sum(run.length for run in self.runs if reference is not None and run.writer.reference == reference)

    def between(self, start: int, end: int) -> tuple[Run, ...]:
        """The runs of START..END, in UTF-16 units."""
        return tuple(Run(right - left, writer) for left, right, writer in _Cover(self.runs).between(start, end))

    def split(self, offset: int) -> tuple[AuthoredText, AuthoredText]:
        """Both sides of OFFSET, which counts characters of the Python text."""
        cut, end = units(self.text[:offset]), units(self.text)
        return (
            AuthoredText(self.text[:offset], self.between(0, cut)),
            AuthoredText(self.text[offset:], self.between(cut, end)),
        )


def units(text: str) -> int:
    """UTF-16 code units, the count of NSString."""
    return len(text) if text.isascii() else len(text) + sum(sign > "\uffff" for sign in text)


def written_by(text: str, writer: Writer) -> AuthoredText:
    return AuthoredText(text, (Run(units(text), writer),) if text else ())


def joined(*parts: AuthoredText) -> AuthoredText:
    return AuthoredText("".join(part.text for part in parts), _bounded(run for part in parts for run in part.runs))


def _equal_joined(runs: Iterable[Run]) -> list[Run]:
    found: list[Run] = []
    for run in runs:
        if found and found[-1].writer == run.writer:
            found[-1] = Run(found[-1].length + run.length, run.writer)
        else:
            found.append(run)
    return found


def _bounded(runs: Iterable[Run], most: int = _MAX_RUNS) -> tuple[Run, ...]:
    """Equal neighbours joined. Over the limit, the shortest stretch that brings the line under it is not recorded."""
    found = _equal_joined(runs)
    if (over := len(found) - most) <= 0:
        return tuple(found)
    ends = tuple(accumulate((run.length for run in found), initial=0))
    first = min(range(len(found) - over), key=lambda at: ends[at + over + 1] - ends[at])
    last = first + over + 1
    lost = Run(ends[last] - ends[first], NOBODY)
    return tuple(_equal_joined((*found[:first], lost, *found[last:])))


def _offsets(text: str) -> Sequence[int]:
    """The UTF-16 offset of each character and of the end."""
    if text.isascii() or units(text) == len(text):
        return range(len(text) + 1)
    return tuple(accumulate((2 if sign > "\uffff" else 1 for sign in text), initial=0))


def after_edit(before: AuthoredText, new_text: str, writer: Writer) -> AuthoredText:
    """BEFORE edited to NEW_TEXT by WRITER. Unchanged ranges keep their writer; a changed word is the writer's.

    Where a change is too large to tell whether a word was left as it was, that word is not recorded.
    """
    if new_text == before.text:
        return before
    found = compare(before.text, new_text)
    was, now = _offsets(before.text), _offsets(new_text)
    covers = _Cover(before.runs)
    changed = _Cover(tuple(_changed(found, len(new_text), writer)))
    runs: list[Run] = []
    at = 0
    for item in (*found.kept, Kept(len(before.text), len(new_text), 0)):
        runs += (Run(now[end] - now[start], by) for start, end, by in changed.between(at, item.after))
        old = covers.between(was[item.before], was[item.before + item.length])
        runs += (Run(end - start, by) for start, end, by in old)
        at = item.after + item.length
    return AuthoredText(new_text, _bounded(runs))


def after_split(before: AuthoredText, new_text: str, cut: int, writer: Writer) -> AuthoredText:
    """BEFORE edited to NEW_TEXT, which becomes two lines at CUT, in characters. Each side is compared by itself."""
    return before if new_text == before.text else _after_cuts(before, new_text, (cut,), writer)


def _after_cuts(before: AuthoredText, new_text: str, cuts: Sequence[int], writer: Writer) -> AuthoredText:
    """BEFORE edited to NEW_TEXT, whose words end at CUTS, in characters and in order.

    A word of BEFORE that is cut keeps its writer. When a part of it is also a word of BEFORE, it can not be told
    whether the rest was typed, and all of it is not recorded.
    """
    ends, doubtful = [], []
    for start, end, inside, is_whole, is_part in words_across(new_text, cuts, before.text):
        if not is_whole or is_part:
            ends += inside
        if is_whole and is_part:
            doubtful.append((start, end))
    if not ends:
        return after_edit(before, new_text, writer)
    # A line end that the text does not have stands at each place where a word ends.
    marked = "\n".join(new_text[a:b] for a, b in pairwise((0, *ends, len(new_text))))
    cover, offsets = _Cover(after_edit(before, marked, writer).runs), _offsets(new_text)
    runs: list[Run] = []
    for number, (a, b) in enumerate(pairwise((0, *ends, len(new_text)))):
        runs += (Run(end - start, by) for start, end, by in cover.between(offsets[a] + number, offsets[b] + number))
    kept, at = _Cover(tuple(runs)), 0
    found: list[Run] = []
    for start, end in (*doubtful, (len(new_text), len(new_text))):
        found += (Run(b - a, by) for a, b, by in kept.between(at, offsets[start]))
        if end > start:
            found.append(Run(offsets[end] - offsets[start], NOBODY))
        at = offsets[end]
    return AuthoredText(new_text, _bounded(found))


def after_told(
    before: AuthoredText, new_text: str, told: Sequence[Copy], cut: int | None, writer: Writer | None
) -> AuthoredText:
    """BEFORE edited to NEW_TEXT, split at CUT, in characters. TOLD are the parts whose writers are known, in order.

    Only the rest is compared with BEFORE. What is new in it is WRITER's. Without one, TOLD names all that is new.
    """
    raw, at, pieces = new_text.encode("utf-16-le", "surrogatepass"), 0, []
    for part in told:
        if not at <= part.start < part.start + part.length <= len(raw) // 2:
            raise ValueError("copied range is outside the text")
        pieces.append((at, part.start))
        at = part.start + part.length
    pieces.append((at, len(raw) // 2))

    def words(start: int, end: int) -> str:
        return raw[start * 2 : end * 2].decode("utf-16-le", "surrogatepass")

    place = None if cut is None else units(new_text[:cut])
    cuts, texts, length = [], [], 0
    for a, b in pieces:
        if place is not None and a < place < b:
            cuts.append(length + len(words(a, place)))
        texts.append(words(a, b))
        length += len(texts[-1])
        cuts.append(length)
    left = "".join(texts)
    if writer is None:
        rest = _Cover(_left(before, left, cuts[:-1]).runs)
    else:
        rest = _Cover(before.runs if left == before.text else _after_cuts(before, left, cuts[:-1], writer).runs)
    runs: list[Run] = []
    at = 0
    for (a, b), part in zip(pieces, (*told, None), strict=True):
        runs += (Run(end - start, by) for start, end, by in rest.between(at, at + b - a))
        at += b - a
        if part is not None:
            runs += after_edit(part.said, words(b, b + part.length), PERSON).runs
    return AuthoredText(new_text, _bounded(runs))


def _left(before: AuthoredText, text: str, cuts: Sequence[int]) -> AuthoredText:
    """TEXT is BEFORE without what was deleted, and each sign has the writer it had there.

    A sign that can be from two writers is not recorded. If TEXT has more than BEFORE had, its words are looked for.
    """
    if text == before.text:
        return before
    if (places := places_left(before.text, text)) is None:
        return _words_left(before, text, cuts)
    by_unit = [run.writer for run in before.runs for _ in range(run.length)]
    offsets = _offsets(before.text)
    writers = [by_unit[a] if by_unit[a] == by_unit[b - 1] else NOBODY for a, b in pairwise(offsets)]
    known = _known(before.text, writers, *places)
    return AuthoredText(text, _bounded(
        Run(units(sign), NOBODY if writer is None else writer) for sign, writer in zip(text, known, strict=True)
    ))


def _known(old: Sequence[Item], marks: Sequence[Mark], first: Sequence[int], last: Sequence[int]) -> list[Mark | None]:
    """The mark of each item that can be from every place of it between FIRST and LAST. None when these have several."""
    other, seen = [len(old)] * len(old), dict[Item, int]()  # The next place of the same item with another mark.
    for at in range(len(old) - 1, -1, -1):
        if (after := seen.get(old[at])) is not None:
            other[at] = other[after] if marks[after] == marks[at] else after
        seen[old[at]] = at
    return [marks[a] if other[a] > b else None for a, b in zip(first, last, strict=True)]


def _words_left(before: AuthoredText, text: str, cuts: Sequence[int]) -> AuthoredText:
    """TEXT has something that BEFORE had not and that the app did not name, and so nothing new in it is anybody's.

    The words that BEFORE had keep their writer when they stand in the same order and can be of that one only. Spaces
    and punctuation do so between two such words that stood beside each other.
    """
    ends, doubtful = [0], set[int]()
    for start, _, inside, is_whole, is_part in words_across(text, cuts, before.text):
        if not is_whole or is_part:
            ends += inside
        if is_whole and is_part:
            doubtful |= {start, *inside}
    old, cover, at = tokens_of(before.text), _Cover(before.runs), 0
    marks: list[tuple[Run, ...]] = []
    for token in old:
        end = at + units(token)
        marks.append(tuple(Run(b - a, by) for a, b, by in cover.between(at, end)))
        at = end
    words = [at for at, token in enumerate(old) if is_word(token)]
    names = [old[at] for at in words]
    held = set(names)
    new: list[str] = []
    kept: list[int] = []
    for a, b in pairwise((*ends, len(text))):
        for token in tokens_of(text[a:b]):
            if token in held and a not in doubtful:
                kept.append(len(new))
            new.append(token)
            a += len(token)
    places = places_left(names, [new[at] for at in kept])
    if places is None:
        return written_by(text, NOBODY)
    known: list[tuple[Run, ...] | None] = [None] * len(new)
    for at, mark in zip(kept, _known(names, [marks[at] for at in words], *places), strict=True):
        known[at] = mark
    # Each kept word with its place when there is one only, and the ends of the line.
    sure = [(-1, -1), *((at, words[a]) for at, a, b in zip(kept, *places, strict=True) if a == b), (len(new), len(old))]
    for (at, was), (end, was_end) in pairwise(sure):
        if new[at + 1 : end] == old[was + 1 : was_end]:
            known[at + 1 : end] = marks[was + 1 : was_end]
    return AuthoredText(text, _bounded(
        run for token, mark in zip(new, known, strict=True) for run in mark or (Run(units(token), NOBODY),)
    ))


def _changed(found: Comparison, length: int, writer: Writer) -> Iterator[Run]:
    """Who the new words of a text count for: WRITER, but for those that may have been there before."""
    at = 0
    for start, end in (*found.doubtful, (length, length)):
        if start > at:
            yield Run(start - at, writer)
        if end > start:
            yield Run(end - start, NOBODY)
        at = end


def after_rewrite(before: AuthoredText, start: int, end: int, replacement: str) -> AuthoredText:
    """The program puts REPLACEMENT for START..END, in characters. The range keeps its writer when it has one."""
    left, rest = before.split(start)
    middle, right = rest.split(end - start)
    writers = {run.writer for run in middle.runs}
    return joined(left, written_by(replacement, writers.pop() if len(writers) == 1 else NOBODY), right)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:_DIGEST_CHARS]


def _run(value: object) -> Run | None:
    if not isinstance(value, list) or len(value) not in (2, 3):
        return None
    length, kind = value[0], value[1]
    if type(length) is not int or length <= 0 or kind not in tuple(WriterKind):
        return None
    if len(value) == 2:
        return Run(length, Writer(WriterKind(kind)))
    if kind != WriterKind.AGENT or not isinstance(value[2], str) or _REFERENCE.fullmatch(value[2]) is None:
        return None
    return Run(length, Writer(WriterKind.AGENT, value[2]))


def _stored(block: Block) -> tuple[Run, ...] | None:
    if _MARKED not in block.metadata:
        return None
    try:
        data = json.loads(block.metadata)
    except (ValueError, RecursionError):
        return None
    record = data.get(AUTHORSHIP_KEY) if isinstance(data, dict) else None
    if not isinstance(record, dict) or record.keys() != {"digest", "runs"} or not isinstance(record["runs"], list):
        return None
    if len(record["runs"]) > _MAX_RUNS or record["digest"] != _digest(block.text):
        return None
    runs = [run for item in record["runs"] if (run := _run(item)) is not None]
    if len(runs) != len(record["runs"]) or sum(run.length for run in runs) != units(block.text):
        return None
    return tuple(_equal_joined(runs))


def authored(block: Block) -> AuthoredText:
    """The block's text with its writers. Without a record that fits the text, nothing of it is recorded."""
    runs = _stored(block)
    return written_by(block.text, NOBODY) if runs is None else AuthoredText(block.text, runs)


def without_authors(block: Block) -> Block:
    """The block as anything outside the private notebook may see it, and as a review compares it."""
    if _MARKED not in block.metadata:
        return replace(block, metadata="") if block.metadata == "{}" else block
    try:
        data = json.loads(block.metadata)
    except (ValueError, RecursionError):
        return block
    if not isinstance(data, dict) or AUTHORSHIP_KEY not in data:
        return block
    del data[AUTHORSHIP_KEY]
    return replace(block, metadata=json.dumps(data, sort_keys=True, separators=(",", ":")) if data else "")


def with_authors(block: Block, said: AuthoredText) -> Block:
    """BLOCK with the text and the record of SAID. A line of which nothing is recorded carries no record."""
    if not said.is_recorded:
        return replace(without_authors(block), text=said.text)
    data = json.loads(block.metadata) if block.metadata else {}
    runs = [
        [run.length, str(run.writer.kind), *(() if run.writer.reference is None else (run.writer.reference,))]
        for run in _bounded(said.runs)
    ]
    data[AUTHORSHIP_KEY] = {"digest": _digest(said.text), "runs": runs}
    return replace(block, text=said.text, metadata=json.dumps(data, sort_keys=True, separators=(",", ":")))


def _coarser(block: Block, most: int) -> Block:
    """BLOCK with at most MOST runs in its record. With none it has no record."""
    said = authored(block)
    return without_authors(block) if most == 0 else with_authors(block, replace(said, runs=_bounded(said.runs, most)))


def fitted(block: Block, room: int) -> Block:
    """BLOCK with a record that leaves its metadata within ROOM: a coarser one, then none. The rest is not touched."""
    if len(block.metadata) <= room or _MARKED not in block.metadata:
        return block
    return next(
        (less for most in _COARSER_RUNS if len((less := _coarser(block, most)).metadata) <= room), without_authors(block)
    )


def withheld(block: Block) -> Block:
    """BLOCK with a record that says that its writers are in doubt, which is more than having none."""
    data = json.loads(without_authors(block).metadata or "{}")
    data[AUTHORSHIP_KEY] = {"digest": _digest(block.text), "runs": [[units(block.text), str(NOBODY.kind)]]}
    marked = replace(block, metadata=json.dumps(data, sort_keys=True, separators=(",", ":")))
    return marked if block.text else without_authors(block)


def is_withheld(block: Block) -> bool:
    return (runs := _stored(block)) is not None and all(run.writer == NOBODY for run in runs)


def _record_size(block: Block) -> int:
    """The bytes the record takes in the notebook file."""
    if _MARKED not in block.metadata:
        return 0
    return len(json.dumps(block.metadata)) - len(json.dumps(without_authors(block).metadata))


def make_room(blocks: Sequence[Block], over: int) -> tuple[Block, ...]:
    """BLOCKS with OVER bytes less of records, and with as many of them left as can be.

    The largest record loses half of its runs, then the one that is the largest now. Only when none has more than
    three are records dropped, the largest first. If all of them are not enough, none is touched.
    """
    kept = list(blocks)
    sizes = {at: size for at, block in enumerate(blocks) if (size := _record_size(block))}
    if sum(sizes.values()) < over:
        return tuple(blocks)
    large = [(-size, at, len(authored(blocks[at]).runs)) for at, size in sizes.items()]
    heapify(large)
    small: list[tuple[int, int]] = []
    while over > 0 and large:
        size, at, runs = heappop(large)
        if runs <= _FEWEST_RUNS:
            small.append((size, at))
            continue
        kept[at] = _coarser(kept[at], max(runs // 2, _FEWEST_RUNS))
        left = _record_size(kept[at])
        over -= -size - left
        heappush(large, (-left, at, len(authored(kept[at]).runs) if left else 0))
    for size, at in sorted(small) if over > 0 else ():
        kept[at] = without_authors(kept[at])
        over += size
        if over <= 0:
            break
    return tuple(kept)


def typed(block: Block, writer: Writer) -> Block:
    """A new block whose whole text WRITER wrote."""
    return with_authors(block, written_by(block.text, writer))


@dataclass(frozen=True, slots=True)
class Copy:
    """Words put into a text from elsewhere, with the writers they had there. Offsets count UTF-16 units."""

    start: int
    length: int
    said: AuthoredText


def with_copies(said: AuthoredText, copies: Sequence[Copy]) -> AuthoredText:
    """SAID with the writers of what was copied into it, in order. What was changed in a copy since is a person's."""
    if not copies:
        return said
    raw, at, runs = said.text.encode("utf-16-le", "surrogatepass"), 0, []
    for copy in copies:
        end = copy.start + copy.length
        if not at <= copy.start < end <= len(raw) // 2:
            raise ValueError("copied range is outside the text")
        words = raw[copy.start * 2 : end * 2].decode("utf-16-le", "surrogatepass")
        runs += [*said.between(at, copy.start), *after_edit(copy.said, words, PERSON).runs]
        at = end
    return AuthoredText(said.text, tuple(_equal_joined((*runs, *said.between(at, len(raw) // 2)))))


@dataclass(frozen=True, slots=True)
class Authoring:
    """How one change of the outline counts. The path of the write makes it: only the owner's own paths say PERSON."""

    writer: Writer = NOBODY
    copies: tuple[Copy, ...] = ()
    # COPIES name all that is new, also what was typed: what else is in a text was there before, or it is not recorded.
    is_told: bool = False
    # The text the copies stand in when it becomes several lines.
    pasted_text: str = ""
    # Fills in a line without a record from what the owner's store proves of it.
    proven: Callable[[Block], AuthoredText] | None = None

    def said(self, block: Block) -> AuthoredText:
        found = authored(block)
        return found if found.is_recorded or not block.text or self.proven is None else self.proven(block)

    @property
    def _unnamed(self) -> Writer:
        """The writer of new words that COPIES do not name."""
        return NOBODY if self.is_told else self.writer

    def edited(self, block: Block, text: str, cut: int | None = None) -> Block:
        """BLOCK with TEXT. The same text is no edit, unless copied words stand where those of another writer were."""
        if text == block.text and not self.copies:
            return block
        before = self.said(block)
        if self.is_told or self.copies:
            said = after_told(before, text, self.copies, cut, None if self.is_told else self.writer)
        elif cut is None:
            said = after_edit(before, text, self.writer)
        else:
            said = after_split(before, text, cut, self.writer)
        return with_authors(block, said)

    def new(self, block: Block) -> Block:
        return with_authors(block, with_copies(written_by(block.text, self._unnamed), self.copies))

    def pasted(self, blocks: Sequence[Block]) -> tuple[Block, ...]:
        """New lines made from one pasted text. Each line of it is found again in what was pasted."""
        if not self.copies:
            return tuple(typed(block, self._unnamed) for block in blocks)
        whole = with_copies(written_by(self.pasted_text, self._unnamed), self.copies)
        cover, offsets, at, found = _Cover(whole.runs), _offsets(whole.text), 0, []
        for block in blocks:
            runs: list[Run] = []
            for number, line in enumerate(block.text.split("\n")):
                if number:
                    runs.append(Run(1, runs[-1].writer if runs else NOBODY))
                place = whole.text.find(line, at)
                if place < 0:
                    runs.append(Run(units(line), NOBODY))
                elif line:
                    at = place + len(line)
                    runs += (Run(b - a, by) for a, b, by in cover.between(offsets[place], offsets[at]))
            found.append(with_authors(block, AuthoredText(block.text, _bounded(runs))))
        return tuple(found)
