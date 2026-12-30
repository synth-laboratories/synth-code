"""Name the part of a document that an excerpt shows, and what came out of it.

An excerpt can start after "Hypothesis:" and end before the result, so an idea reads
like a finding. The hosted engine has the same rules (synth-index, index-store labels.rs
and outline.rs). Change both together. Every label and result is copied from the document.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Any

from core import Workspace
from index_limits import LABEL_CHARS_MAX, LABEL_REACH, RESULT_CHARS, RESULT_SEEN

__all__ = ["SHOWS_HELP", "describe", "describe_excerpt"]

SHOWS_HELP = (
    "`shows` names the part of the document that a text comes from. A text that shows a "
    "`Hypothesis` or a `Method` says what somebody expected or did, not what came out: use "
    "`stated_result`, which gives the result from the same document and its offset."
)


class Part(StrEnum):
    HYPOTHESIS = "hypothesis"
    METHOD = "method"
    RESULT = "result"
    CONCLUSION = "conclusion"
    LIMITS = "limits"
    OTHER = "other"


IDEAS = frozenset({Part.HYPOTHESIS, Part.METHOD})
OUTCOMES = frozenset({Part.RESULT, Part.CONCLUSION})
# Only a whole name counts: "Expected results" is a hypothesis.
NAMES: dict[str, Part] = {
    name: part
    for part, names in {
        Part.HYPOTHESIS: (
            "hypothesis|hypotheses|prediction|predictions|expectation|expectations|"
            "expected result|expected results|expected outcome|expected outcomes"
        ),
        Part.METHOD: (
            "method|methods|methodology|experiment|experiments|setup|experimental setup|"
            "experimental design|procedure|protocol|configuration"
        ),
        Part.RESULT: (
            "result|results|main result|main results|finding|findings|key finding|key findings|"
            "outcome|outcomes|observation|observations|null and adverse outcomes|"
            "results and discussion"
        ),
        Part.CONCLUSION: "conclusion|conclusions|takeaway|takeaways|verdict",
        Part.LIMITS: "limit|limits|limitation|limitations|caveat|caveats|threats to validity",
    }.items()
    for name in names.split("|")
}
HEADING = re.compile(r"( {0,3})(#{1,6}) (?=.*\S)")
NAMED_LINE = re.compile(
    r"( {0,3})((?:[-*+>] )*(?:\*\*|__)?)([A-Z][A-Za-z0-9 \-/(),&]*[*_]*):(?=\s|$|\*\*|__)"
)
# An unknown "Name:" with more words than this is a sentence.
UNKNOWN_NAME_WORDS_MAX = 3
SENTENCE_END = re.compile(r"[.!?](?=\s)|\n")


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int

    def shares(self, other: Span) -> int:
        return max(0, min(self.end, other.end) - max(self.start, other.start))


@dataclass(frozen=True, slots=True)
class Mark:
    """A label as it stands in one line, with places counted from the start of that line."""

    part: Part
    label: Span
    covers: int
    level: int = 0
    listed: bool = False


@dataclass(frozen=True, slots=True)
class Section:
    """A labelled part. Its body runs to the next label, without the blanks around it."""

    part: Part
    line: int
    label: Span
    body: Span


def part_named(name: str) -> tuple[Part, int]:
    """The part that `name` stands for, and its number of words."""
    words = re.split(r"[:(]", name)[0].strip("0123456789#*_.) ").split()
    return NAMES.get(" ".join(words).lower(), Part.OTHER), len(words)


def heading(line: str, following: str) -> Mark | None:
    match = HEADING.match(line)
    if not match:
        return None
    part, _ = part_named(line[match.end() :])
    # "# text" right above other text is a comment in a script.
    if len(match[2]) == 1 and part is Part.OTHER and following.strip():
        return None
    start = match.end(1)
    text = line[start:].rstrip()
    if len(text) > LABEL_CHARS_MAX:
        text = text[:LABEL_CHARS_MAX].rsplit(" ", 1)[0].rstrip()
    return Mark(part, Span(start, start + len(text)), len(line), level=len(match[2]))


def named_line(line: str) -> Mark | None:
    match = NAMED_LINE.match(line)
    if not match or match.end() - match.start(3) > LABEL_CHARS_MAX:
        return None
    part, words = part_named(match[3])
    if part is Part.OTHER and words > UNKNOWN_NAME_WORDS_MAX:
        return None
    closing = 2 if line[match.end() :].startswith(("**", "__")) else 0
    label = Span(match.start(3), match.end())
    return Mark(part, label, match.end() + closing, listed=bool(match[2]))


def marks(text: str, *, whole: bool) -> Iterator[tuple[int, Mark]]:
    """Yield the start of each labelled line and its label.

    Unless `text` is `whole`, its first line can be the rest of a longer one.
    """
    enclosing: Mark | None = None
    fenced, opens, at = False, True, 0
    lines = text.splitlines(keepends=True)
    for line, following in zip(lines, [*lines[1:], ""], strict=True):
        start, at = at, at + len(line)
        blank, fence = not line.strip(), line.lstrip().startswith(("```", "~~~"))
        fenced ^= fence
        after_heading = False
        if not (blank or fence or fenced or (start == 0 and not whole)):
            in_known = enclosing is not None and enclosing.part is not Part.OTHER
            if mark := heading(line, following):
                after_heading = True
                below = in_known and enclosing is not None and mark.level > enclosing.level
                # "### Runs" under "## Results" is still about the results.
                if not (below and mark.part is Part.OTHER):
                    enclosing = mark
                    yield start, mark
            elif mark := named_line(line):
                new_topic = opens and not mark.listed and not in_known
                if mark.part is not Part.OTHER or new_topic:
                    yield start, mark
        opens = blank or after_heading


def sections(text: str, base: int) -> list[Section]:
    """Split `text`, which starts at `base` in its document, at the labels its author wrote."""
    found = list(marks(text, whole=base == 0))
    split = []
    for number, (line, mark) in enumerate(found, 1):
        end = found[number][0] if number < len(found) else len(text)
        covered = text[line + mark.covers : end]
        body = base + line + mark.covers + len(covered) - len(covered.lstrip())
        split.append(
            Section(
                mark.part,
                base + line,
                Span(base + line + mark.label.start, base + line + mark.label.end),
                Span(body, body + len(covered.strip())),
            )
        )
    return split


def outcome_of(split: Sequence[Section], idea: Section, *, whole: bool) -> Section | None:
    """The result or conclusion that belongs to `idea`, or None when that is not clear."""
    states = [one for one in split if one.part in OUTCOMES and one.body.end > one.body.start]
    tested = idea.part is Part.METHOD
    for section in split[split.index(idea) + 1 :]:
        if section.part is Part.HYPOTHESIS and tested:
            return None  # The next idea begins, so a later result is not about this one.
        tested = tested or section.part is Part.METHOD
        if section in states:
            return section
    # A report with one idea may state its result first.
    alone = sum(section.part is Part.HYPOTHESIS for section in split) <= 1
    return next(iter(states), None) if whole and alone else None


def opening(text: str) -> str:
    """The start of a result, cut after a sentence or a word."""
    if len(text) <= RESULT_CHARS:
        return text
    room = text[:RESULT_CHARS]
    sentences = [match.end() for match in SENTENCE_END.finditer(text, 0, RESULT_CHARS + 1)]
    if sentences and RESULT_CHARS // 2 <= sentences[-1] <= RESULT_CHARS:
        return room[: sentences[-1]].rstrip()
    return room.rsplit(None, 1)[0].rstrip()


def neighbourhood(w: Workspace, ref: str, shown: Span) -> tuple[int, str]:
    """The indexed text of one document around `shown`, and where it starts."""
    rows = w.rows(
        """SELECT p.start, t.body FROM index_passages p JOIN index_text t ON t.rowid=p.id
           WHERE p.ref=? AND p.start BETWEEN ? AND ? ORDER BY p.start""",
        (ref, shown.start - LABEL_REACH, shown.end + LABEL_REACH),
    )
    return rows[0]["start"], "".join(row["body"] for row in rows)


def describe(w: Workspace, ref: str, start: int, end: int) -> dict[str, Any]:
    """Say which part characters `start` to `end` of a document show.

    `label` is the author's label over the start of the text. `stated_result` is there
    when the text shows an idea without its result. `shows` puts both in words.
    """
    base, text = neighbourhood(w, ref, Span(start, end))
    split = sections(text, base)
    seen = text[start - base : end - base]
    shown = Span(start + len(seen) - len(seen.lstrip()), end)

    def label(section: Section) -> dict[str, Any]:
        place = section.label
        written = text[place.start - base : place.end - base]
        return {"part": section.part, "text": written, "offset": place.start}

    def is_stated(outcome: Section) -> bool:
        size = outcome.body.end - outcome.body.start
        return outcome.body.shares(shown) >= min(RESULT_SEEN, size)

    over = next((one for one in reversed(split) if one.line <= shown.start), None)
    named = label(over) if over else None
    ideas = (one for one in split if one.part in IDEAS and one.body.shares(shown))
    for idea in ideas:
        outcome = outcome_of(split, idea, whole=base == 0)
        if outcome is None or is_stated(outcome):
            continue
        body = text[outcome.body.start - base : outcome.body.end - base]
        stated = label(outcome) | {"body": opening(body), "body_offset": outcome.body.start}
        where = "further up" if outcome.body.end <= shown.start else "further down"
        cut = "" if stated["body"] == body else " …"
        result = f"{stated['text']} {stated['body']}{cut}"
        words = f"{spoken(label(idea)['text'])} (result {where}: {result})"
        return {"label": named, "stated_result": stated, "shows": words}
    return {"label": named, "stated_result": None, "shows": named and spoken(named["text"])}


def spoken(label: str) -> str:
    return label.strip("#*_: ")


def describe_excerpt(w: Workspace, ref: str, offset: int, excerpt: str) -> dict[str, Any]:
    """Describe a search excerpt. SQLite gives its text with marks, but not its place."""
    passage = w.rows(
        """SELECT t.body FROM index_passages p JOIN index_text t ON t.rowid=p.id
           WHERE p.ref=? AND p.start=?""",
        (ref, offset),
    )[0]["body"]
    # The document can hold brackets of its own, so both sides are compared without any.
    kept = [at for at, letter in enumerate(passage) if letter not in "[]"]
    text = re.sub(r"[\[\]]", "", excerpt.removeprefix("…").removesuffix("…"))
    at = "".join(passage[place] for place in kept).find(text)
    # SQLite drops text after a zero byte, so such an excerpt has no exact place.
    if at < 0 or not text:
        return {"label": None, "stated_result": None, "shows": None}
    return describe(w, ref, offset + kept[at], offset + kept[at + len(text) - 1] + 1)
