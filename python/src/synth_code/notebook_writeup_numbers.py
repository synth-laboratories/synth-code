"""Find every number of a sentence in the files the sentence cites (SUB-315).

A number that is in no cited file is returned as unbound, never dropped. A match says where the
number was read, so a reader can look at the same place. A whole number is found in almost any file,
so it also needs the name of that place beside it; without one its meaning counts as not checked.
"""

from __future__ import annotations

import csv
import io
import itertools
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from pathlib import PurePosixPath

from .limits import LIMITS
from .notebook_paired import paired_delta

__all__ = (
    "Bound", "Fact", "FactKind", "Number", "Reading", "Unread", "bind", "display", "numbers_in", "read_facts",
    "single_row",
)

_MAX_FACTS = LIMITS.notebook_writeup_facts_max
_MAX_DEPTH = LIMITS.notebook_writeup_json_depth_max
_COLUMN_DEPTH = 2
_COUNTED_ROWS = LIMITS.notebook_writeup_counted_rows_max
_COUNTED_VALUES = LIMITS.notebook_writeup_counted_values_max
# An integer may stand for a fraction only when the rounding loses little of it.
_INTEGER_ROUNDING = 0.05

_NUMBER = re.compile(
    r"(?<![\w.])(?<![A-Za-z_][-_/])(?P<sign>[+\-−])?"
    r"(?P<body>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)(?P<exponent>[eE][+\-−]?\d+)?"
    r"(?P<percent>\s?%|\s+per\s?cent\b)?(?P<unit>[A-Za-z]{1,3})?(?!\w|\.\d)"
)
_ORDINAL = re.compile(r"\d(?:st|nd|rd|th)$")
# Dates and names in code quotes are not measurements.
_NOT_A_NUMBER = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:T[\d:]+Z?)?\b|`[^`\s]*[A-Za-z][^`\s]*`")
# A seed or a row number names a thing. It measures nothing unless the sentence says "seed 2".
_IDENTITY = re.compile(r"(?:^|_)(?:seed|id|index|idx|sha256|digest|revision|cursor|seq|port|pid|timestamp|created_at)$")
_LEVEL_KEYS = frozenset({"method", "level", "confidence", "interval"})
_ROW = re.compile(r"/\d+(?:/|$)|^line ")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|_")
_CLAUSE = re.compile(r"[,;:.]\s|\)|\(|\band\b")
_OF = re.compile(r"\s+(?:of|out of)\s+\d")
_WINDOW = 2
# How far from a whole number the name of its place may stand.
_BESIDE = 10
_TIED = frozenset({"tie", "tied", "equal", "sam"})
_ROWS = frozenset({"row"})
# An identity that says only that rows differ, not what a row is.
_NAMELESS = frozenset({"id", "index", "idx", "seq", "cursor", "digest", "sha256", "revision"})
UNCHECKED = "found, meaning not checked"
# Words of a place that name nothing in it, or that stand beside any number.
_PLAIN = frozenset(["a", "an", "and", "above", "as", "at", "by", "equal", "for", "from", "in", "is", "it", "its", "json", "length", "line", "mean", "minus", "of", "on", "one", "or", "per", "rows", "standard", "error", "than", "that", "the", "this", "to", "was", "were", "with", "column"])
_SCALES = {"k": 1e3, "K": 1e3, "M": 1e6, "B": 1e9}
_UNITS = (
    "zero", "", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty",
)
# "one" is mostly a pronoun, so it is the one number word that is not checked.
WORDS: dict[str, float] = {
    **{word: float(value) for value, word in enumerate(_UNITS) if word},
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000, "dozen": 12, "half": 0.5, "twice": 2, "double": 2, "doubled": 2,
    "doubles": 2, "triple": 3, "tripled": 3,
}
_WORD = re.compile(r"(?<![\w-])(?:" + "|".join(sorted(WORDS, key=len, reverse=True)) + r")(?![\w-])", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Number:
    """One number as printed: its value, and half a unit of its last printed place."""

    text: str
    start: int
    value: float
    half_unit: float
    signed: bool
    percent: bool


class FactKind(IntEnum):
    """How a value stands in a file, the most direct first."""

    LITERAL = 0
    DIFFERENCE = 1
    COUNT = 2
    MEAN = 3
    ERROR = 4


@dataclass(frozen=True, slots=True)
class Fact:
    value: float
    kind: FactKind
    path: str
    where: str
    # The name of an identity column, which binds only a number that the sentence calls by it.
    identity: str = ""
    # The table column a mean or its standard error belongs to, and how many rows it has.
    column: str = ""
    rows: int = 0
    # Words of the line a value stands on, where the place itself has no name.
    beside: frozenset[str] = frozenset()


class Unread(StrEnum):
    """Why a number may stand in a file and still not be found there."""

    NOT_TEXT = "evidence_not_text"
    MALFORMED = "evidence_malformed"
    FORMAT_UNKNOWN = "evidence_format_unknown"
    TOO_LARGE = "evidence_too_large"
    PARTLY_READ = "evidence_partly_read"


@dataclass(frozen=True, slots=True)
class Reading:
    """The values of one file, and what kept the reader from the rest of them."""

    facts: tuple[Fact, ...]
    unread: Unread | None = None


@dataclass(frozen=True, slots=True)
class Bound:
    """``checked`` says that the text beside the number names the place it was found at."""

    number: Number
    fact: Fact | None
    checked: bool = True

    @property
    def place(self) -> str:
        """The place as a reader sees it, with the doubt beside it."""
        assert self.fact is not None
        return self.fact.where if self.checked else f"{self.fact.where} ({UNCHECKED})"


def display(value: float) -> str:
    """A value as the write-up prints it: four significant digits, whole numbers in full, a true minus sign."""
    size = abs(value)
    text = f"{size:,.0f}" if size >= 1000 or size == int(size) else f"{size:.4g}"
    return f"−{text}" if value < 0 and text != "0" else text


def numbers_in(text: str) -> tuple[Number, ...]:
    """Every number and number word, in reading order."""
    masked = _NOT_A_NUMBER.sub(lambda match: " " * len(match[0]), text)
    found = []
    for match in _NUMBER.finditer(masked):
        if match["unit"] and _ORDINAL.search(match[0]):
            continue
        scale = _SCALES.get(match["unit"] or "", 1.0)
        body = match["body"].replace(",", "")
        exponent = (match["exponent"] or "").replace("−", "-")
        power = 10.0 ** int(exponent[1:]) if exponent else 1.0
        places = len(body.partition(".")[2])
        value = float(body) * power * scale
        found.append(Number(
            match[0].strip(), match.start(), -value if match["sign"] in ("-", "−") else value,
            0.5 * 10.0 ** -places * power * scale, match["sign"] is not None, match["percent"] is not None,
        ))
    found += [
        Number(match[0], match.start(), WORDS[match[0].lower()], 0.0, False, False)
        for match in _WORD.finditer(masked)
    ]
    return tuple(sorted(found, key=lambda number: number.start))


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = float(value)
    except OverflowError:
        return None
    return converted if math.isfinite(converted) else None


def _pointer(place: str, key: object) -> str:
    return f"{place}/{str(key).replace('~', '~0').replace('/', '~1')}"


def _flat(row: Mapping[str, object], prefix: str = "", depth: int = 0) -> Iterator[tuple[str, object]]:
    """``{"baseline": {"score": 1}}`` as ``baseline/score``."""
    for key, value in row.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and depth < _COLUMN_DEPTH:
            yield from _flat(value, name + "/", depth + 1)
        else:
            yield name, value


def single_row(fact: Fact) -> bool:
    """A value that stands in one row or one line, and not for the whole file."""
    return _ROW.search(fact.where) is not None


def _of_identity(name: str) -> str:
    """The thing an identity column names: ``world_seed`` names a seed."""
    return name.lower().rpartition("/")[2].rpartition("_")[2]


def _mean_facts(values: Sequence[float], path: str, column: str) -> Iterator[Fact]:
    """The mean, and the standard error that says how many of its digits count."""
    count = len(values)
    mean = math.fsum(values) / count
    yield Fact(mean, FactKind.MEAN, path, f"mean of {column}", column=column, rows=count)
    if count > 1:
        spread = math.sqrt(math.fsum((value - mean) ** 2 for value in values) / (count - 1))
        yield Fact(spread / math.sqrt(count), FactKind.ERROR, path, f"standard error of {column}",
                   column=column, rows=count)


def _paired_facts(columns: Mapping[str, Sequence[float]], path: str, place: str) -> Iterator[Fact | Unread]:
    """Two arms of one table, compared row by row: wins, losses, ties and the mean difference."""
    leaves: dict[str, list[str]] = {}
    for name in columns:
        leaves.setdefault(name.rpartition("/")[2], []).append(name)
    pairs = [pair for names in leaves.values() for pair in itertools.permutations(names, 2)]
    if len(pairs) > _COUNTED_VALUES:
        yield Unread.PARTLY_READ
    for first, second in pairs[:_COUNTED_VALUES]:
        deltas = [paired_delta(a, b) for a, b in zip(columns[first], columns[second], strict=True)]
        yield Fact(float(sum(delta > 0 for delta in deltas)), FactKind.COUNT, path,
                   f"rows of {place or '/'} with {first} above {second}")
        yield from _mean_facts(deltas, path, f"{place}/*/{first} minus {second}")
        if first < second:
            yield Fact(float(deltas.count(0.0)), FactKind.COUNT, path,
                       f"rows of {place or '/'} with {first} equal to {second}", beside=_TIED)


def _one_per(records: Sequence[Mapping[str, object]]) -> str:
    """What one row stands for: the first identity column with a different value in every row."""
    for key in records[0] if records else ():
        values = [str(row.get(key)) for row in records]
        if _of_identity(key) not in _NAMELESS and _IDENTITY.search(key.rpartition("/")[2]) and (
            len(set(values)) == len(values)
        ):
            return _of_identity(key)
    return "row"


def _table_facts(rows: Sequence[object], path: str, place: str) -> Iterator[Fact | Unread]:
    """What a person counts or averages in a list, and nothing a statistic could hide behind."""
    records = [dict(_flat(row)) for row in rows if isinstance(row, dict)]
    each = _one_per(records) if len(records) == len(rows) else "row"
    what = "" if each == "row" else f", one per {each}"
    yield Fact(float(len(rows)), FactKind.COUNT, path, f"length of {place or '/'}{what}", rows=len(rows),
               beside=_ROWS)
    if not records or len(records) != len(rows):
        return
    if len(rows) > _COUNTED_ROWS:
        yield Unread.PARTLY_READ
        return
    columns: dict[str, list[float]] = {}
    for key in dict.fromkeys(key for row in records for key in row):
        column = [row.get(key) for row in records]
        measured = [number for value in column if (number := _number(value)) is not None]
        if len(measured) == len(column) and not _IDENTITY.search(key.rpartition("/")[2]):
            columns[key] = measured
            yield from _mean_facts(measured, path, f"{place}/*/{key}")
        if _IDENTITY.search(key.rpartition("/")[2]):
            continue
        labels = Counter(str(value) for value in column if isinstance(value, (str, bool)))
        if len(labels) <= _COUNTED_VALUES:
            for label, count in labels.items():
                yield Fact(float(count), FactKind.COUNT, path, f"rows of {place or '/'} with {key} = {label}")
        elif len(labels) < len(records):  # Where every row has its own label, each count is one.
            yield Unread.PARTLY_READ
    yield from _paired_facts(columns, path, place)


def _literal(value: float, path: str, where: str, column: str) -> Fact:
    return Fact(value, FactKind.LITERAL, path, where, column if _IDENTITY.search(column.lower()) else "")


def _json_facts(value: object, path: str, place: str = "", depth: int = 0) -> Iterator[Fact | Unread]:
    if depth > _MAX_DEPTH:
        yield Unread.PARTLY_READ
        return
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _json_facts(item, path, _pointer(place, key), depth + 1)
    elif isinstance(value, list):
        yield from _table_facts(value, path, place)
        for index, item in enumerate(value):
            yield from _json_facts(item, path, _pointer(place, index), depth + 1)
    elif (number := _number(value)) is not None:
        yield _literal(number, path, place or "/", place.rpartition("/")[2])
    elif isinstance(value, str) and place.rpartition("/")[2].lower() in _LEVEL_KEYS:
        if len(value) > LIMITS.notebook_writeup_level_text_chars:
            yield Unread.PARTLY_READ
        for level in re.findall(r"(?<!\d)\d{2}(?!\d)", value[:LIMITS.notebook_writeup_level_text_chars]):
            yield Fact(float(level), FactKind.LITERAL, path, place)


def _cell(text: str) -> object:
    try:
        return float(text)
    except ValueError:
        return text


def _csv_facts(text: str, path: str, delimiter: str) -> Iterator[Fact | Unread]:
    rows = [dict(row) for row in csv.DictReader(io.StringIO(text), delimiter=delimiter, strict=True)]
    typed = [{key: _cell(value) for key, value in row.items() if isinstance(value, str)} for row in rows]
    yield from _table_facts(typed, path, "")
    for index, row in enumerate(typed, start=2):
        for key, value in row.items():
            if (number := _number(value)) is not None:
                yield _literal(number, path, f"line {index}, column {key}", key)


def _line_facts(text: str, path: str) -> Iterator[Fact]:
    for index, line in enumerate(text.splitlines(), start=1):
        # A theorem says "TwoType" where the prose says "two types".
        plain = _CAMEL.sub(" ", line) if path.endswith(".lean") else line
        beside = frozenset(map(_stem, _words(plain)))
        for number in numbers_in(plain):
            yield Fact(number.value, FactKind.LITERAL, path, f"line {index}", beside=beside)


def read_facts(path: str, data: bytes) -> Reading:
    """Every value a sentence may quote from one file, and why a value could be missing from them."""
    try:
        text = data.decode("utf-8-sig")
        match PurePosixPath(path).suffix.lower():
            case ".json":
                found = _json_facts(json.loads(text), path)
            case ".jsonl" | ".ndjson":
                found = _json_facts([json.loads(line) for line in text.splitlines() if line.strip()], path)
            case ".csv":
                found = _csv_facts(text, path, ",")
            case ".tsv":
                found = _csv_facts(text, path, "\t")
            case ".txt" | ".md" | ".log" | ".tex" | ".toml" | ".yaml" | ".yml" | ".lean" | ".py":
                found = _line_facts(text, path)
            case _:
                return Reading((), Unread.FORMAT_UNKNOWN)
        return _kept(found)
    except UnicodeDecodeError:
        return Reading((), Unread.NOT_TEXT)
    except (ValueError, csv.Error):
        return Reading((), Unread.MALFORMED)
    except RecursionError:
        return Reading((), Unread.TOO_LARGE)


def _kept(found: Iterable[Fact | Unread]) -> Reading:
    facts: list[Fact] = []
    unread: Unread | None = None
    for item in found:
        if isinstance(item, Unread):
            unread = item
        elif len(facts) == _MAX_FACTS:
            return Reading(tuple(facts), Unread.PARTLY_READ)
        else:
            facts.append(item)
    return Reading(tuple(facts), unread)


def _agrees(number: Number, value: float) -> bool:
    if not number.signed:
        value = abs(value)
    error = abs(value - number.value)
    slack = max(abs(value), 1.0) * 1e-9
    if number.half_unit >= 0.5 and error > slack:
        return error <= number.half_unit and error <= _INTEGER_ROUNDING * abs(value)
    return error <= number.half_unit + slack


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.lower())


def _stem(word: str) -> str:
    """``scored``, ``scores`` and ``score`` are one name."""
    for ending in ("ing", "ed", "es", "s", "e"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word.removesuffix(ending)
    return word


def _names_place(fact: Fact, beside: frozenset[str]) -> bool:
    """The text beside the number says a word that also names the place."""
    place = {_stem(word) for word in _words(fact.where) if word not in _PLAIN} | fact.beside
    return bool(fact.identity) or not beside.isdisjoint(place)


def _beside(text: str, number: Number) -> frozenset[str]:
    """The words of the same clause around a number, without the words that stand beside any number."""
    before = _words(_CLAUSE.split(text[:number.start])[-1])[-_BESIDE:]
    rest = _CLAUSE.split(text[number.start + len(number.text):])[0]
    after = _words(rest)
    # In "on 7 of 8 paired seeds it scored lower" the seeds belong to the 8 and the score to the 7.
    after = after[_WINDOW + 1:_BESIDE] if _OF.match(rest) else after[:_WINDOW + 1]
    words = (*before, *after)
    return frozenset(_stem(word) for word in words if word not in _PLAIN or word == "rows")


def _needs_name(number: Number) -> bool:
    return number.half_unit in (0.0, 0.5) and not number.percent and number.value == int(number.value)


def _named(fact: Fact, before: Sequence[str]) -> bool:
    """``seed`` binds "seed 2" and "seeds 2", and no other 2."""
    name = fact.identity.lower().rpartition("_")[2]
    return not fact.identity or any(word in (name, name + "s") for word in before)


def _rank(fact: Fact, near: frozenset[str], sentence: frozenset[str]) -> tuple[int, bool, int, int]:
    """A stated value before a computed one, a summary before a row, then the words around it."""
    where = frozenset(_words(fact.where))
    return fact.kind, single_row(fact), -len(where & near), -len(where & sentence)


def bind(text: str, facts: Iterable[Fact]) -> tuple[Bound, ...]:
    """Each number of the text with the place that holds it, or with None."""
    pool = tuple(facts)
    sentence = frozenset(_words(text))
    bound = []
    for number in numbers_in(text):
        before = _words(text[:number.start])[-_WINDOW:]
        after = text[number.start + len(number.text):]
        # In "crashed in 3 of 4 runs" the runs belong to the 4.
        near = frozenset(before if _OF.match(after) else (*before, *_words(after)[:_WINDOW]))
        beside = _beside(text, number)
        by_name = _needs_name(number)
        matches = [
            (by_name and not _names_place(fact, beside), *_rank(fact, near, sentence), order, fact)
            for order, fact in enumerate(pool)
            if (_agrees(number, fact.value) or (number.percent and _agrees(number, fact.value * 100)))
            and _named(fact, before)
        ]
        best = min(matches, key=lambda match: match[:-1]) if matches else None
        bound.append(Bound(number, None) if best is None else Bound(number, best[-1], not best[0]))
    return tuple(bound)
