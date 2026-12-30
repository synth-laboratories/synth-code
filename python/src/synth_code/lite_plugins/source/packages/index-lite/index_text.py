"""Split documents into passages and questions into search terms."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import re

from index_limits import PASSAGE_CHARS, PASSAGE_CHARS_MAX, QUERY_TERMS_MAX

__all__ = ["Lines", "Passage", "moved_to", "passages", "terms", "title_of", "whole_lines"]

# Compound names such as SUB-949, v0.0.7 and low-rank stay together as phrases, and so does
# "Rollout 2": its number alone is in many other traces.
TERM = re.compile(r"\brollout\s+\d+\b|\w+(?:[-.'’]\w+)*", re.IGNORECASE)
# A very long line is cut after one of these where it can be: "0.42" cut in two reads as "0.4".
CUT_AFTER = (" ", "\t", '"')
HEADING = re.compile(r"#{1,6} +(.+)")
# The hosted engine drops the same words (index-core/src/lexical/analyzer.rs).
STOPWORDS = frozenset(
    [
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "also",
        "am",
        "an",
        "and",
        "another",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "cannot",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "may",
        "me",
        "might",
        "more",
        "most",
        "must",
        "my",
        "myself",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "same",
        "shall",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    ]
)


@dataclass(frozen=True, slots=True)
class Passage:
    start: int
    line: int
    heading: str
    text: str


@dataclass(frozen=True, slots=True)
class Lines:
    """Whole lines of a document, and the number of the first one."""

    line: int
    text: str


def number_at(body: str, start: int) -> int:
    """The number of the line that begins at `start`."""
    return len(body[:start].splitlines()) + 1


def whole_lines(body: str, start: int, end: int) -> Lines | None:
    """The lines from `start` to `end`, without blank ones around them. None if all are blank."""
    first = body.rfind("\n", 0, start) + 1
    last = body.find("\n", max(end - 1, first))
    text = body[first : len(body) if last < 0 else last]
    blank = text[: len(text) - len(text.lstrip())].rfind("\n") + 1
    if not text.strip():
        return None
    return Lines(number_at(body, first + blank), text[blank:].rstrip("\r\n"))


def has_lines(body: str, text: str, at: int) -> bool:
    """Whether `text` is at `at` and ends its line there: more words can change what it says."""
    end = at + len(text)
    return body.startswith(text, at) and body[end : end + 1] in ("", "\r", "\n")


def moved_to(body: str, was: Lines) -> int | None:
    """The line where `body` now has the same lines. None if it has not, or has them where they were."""
    same_line = sum(map(len, body.splitlines(keepends=True)[: was.line - 1]))
    if has_lines(body, was.text, same_line):
        return None
    at = body.find(was.text)
    while at >= 0:
        if (at == 0 or body[at - 1] == "\n") and has_lines(body, was.text, at):
            return number_at(body, at)
        following = body.find("\n", at) + 1
        at = body.find(was.text, following) if following else -1
    return None


def terms(query: str) -> list[str]:
    """Return the distinct words that carry meaning, or all of them if none do."""
    found = list(dict.fromkeys(term.casefold() for term in TERM.findall(query)))
    meaningful = [term for term in found if term not in STOPWORDS]
    return (meaningful or found)[:QUERY_TERMS_MAX]


def heading_of(line: str) -> str | None:
    match = HEADING.match(line)
    return match[1].strip() if match else None


def title_of(name: str, body: str) -> str:
    """Name a document by its path and first heading; research folders name both well."""
    headings = map(heading_of, body[:PASSAGE_CHARS_MAX].splitlines())
    first = next((heading for heading in headings if heading), "")
    return f"{re.sub(r'[/_.-]+', ' ', name)} {first}".strip()


def cut(line: str, start: int) -> int:
    """Return where the piece of `line` that begins at `start` ends."""
    end = start + PASSAGE_CHARS_MAX
    if end >= len(line):
        return len(line)
    after = max(line.rfind(mark, start, end) for mark in CUT_AFTER)
    return end if after < 0 else after + 1


def pieces(body: str) -> Iterator[tuple[int, int, str]]:
    """Yield (start, line number, text) for each line, cutting very long lines."""
    start = 0
    for number, line in enumerate(body.splitlines(keepends=True), 1):
        at = 0
        while at < len(line):
            end = cut(line, at)
            yield start + at, number, line[at:end]
            at = end
        start += len(line)


def passages(body: str) -> Iterator[Passage]:
    """Cover `body` exactly once, breaking at headings and blank lines where possible."""
    held: list[str] = []
    size = start = line = 0
    heading = ""
    for piece_start, number, text in pieces(body):
        new_heading = heading_of(text)
        after_blank = size >= PASSAGE_CHARS and not held[-1].strip()
        if held and (new_heading or after_blank or size + len(text) > PASSAGE_CHARS_MAX):
            yield Passage(start, line, heading, "".join(held))
            held, size = [], 0
        if not held:
            start, line = piece_start, number
        heading = new_heading or heading
        held.append(text)
        size += len(text)
    if held:
        yield Passage(start, line, heading, "".join(held))
