"""Agent text in a paper that the owner accepted and nobody edited since. It is information and never an issue."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import assert_never

from .notebook_authorship import authored
from .notebook_authorship_wire import AcceptedText, accepted_text
from .notebook_links import plain_annotation
from .notebook_paper_audit_inputs import Unchecked, UncheckedCode
from .notebook_paper_blocks import tex_words
from .notebook_paper_marks import Mark, SourceKind, read_mark
from .notebook_paper_printed import printed_sources
from .notebook_project import NotebookProject, ProjectSnapshot
from .notebook_threads import ThreadError

__all__ = ("NoticeCode", "author_notices")

_STORE = "record of writers"
_COMMAND = re.compile(r"\\[a-zA-Z]+")
_WORD = re.compile(r"[^\W_]+")


class NoticeCode(StrEnum):
    AGENT_TEXT_NOT_EDITED = "agent_text_not_edited"


def _words(tex: str) -> str:
    """The words of TEX with one space on each side, so that one text can be looked for in another."""
    return f" {' '.join(_WORD.findall(_COMMAND.sub(' ', tex)))} "


def _line_of(mark: Mark, claims: Mapping[str, str]) -> str | None:
    """The notebook line whose words follow MARK."""
    match mark.kind:
        case SourceKind.BLOCK | SourceKind.CLAIM:
            return mark.name
        case SourceKind.EVIDENCE:
            return claims.get(mark.name)
        case SourceKind.QUESTION | None:
            return None
        case _:
            assert_never(mark.kind)


def _passages(tex: str, claims: Mapping[str, str]) -> Iterator[tuple[int, int, str]]:
    """The line of each comment that names a source, the last line before the next such comment, and the notebook line."""
    lines = tex.splitlines()
    marks = [(at, found) for at, line in enumerate(lines) if (found := read_mark(line))]
    for number, (at, mark) in enumerate(marks, start=1):
        end = marks[number][0] if number < len(marks) else len(lines)
        name = _line_of(mark, claims)
        if name is not None:
            yield at + 1, end, name


def _in_paper(item: AcceptedText, text: str, words: str) -> list[dict[str, int]]:
    """The ranges of ITEM whose words the paper still has."""
    raw = text.encode("utf-16-le", "surrogatepass")
    found = []
    for start, length in item.ranges:
        said = _words(tex_words(plain_annotation(raw[start * 2 : (start + length) * 2].decode("utf-16-le"))))
        if said.strip() and said in words:
            found.append({"start": start, "length": length})
    return found


def author_notices(
    project: NotebookProject, owner: Path, snapshot: ProjectSnapshot, sources: Mapping[str, str],
    claims: Mapping[str, str], unchecked: Unchecked,
) -> list[dict[str, object]]:
    """Notices for the TeX SOURCES by path. CLAIMS gives the notebook line of an evidence identity.

    A notice names no agent and no conversation: the app looks them up on the page.
    """
    passages = [(path, *passage) for path, tex in sources.items() for passage in _passages(tex, claims)]
    blocks = {block.id: block for page in snapshot.pages for block in page.blocks}
    named = {name for _, _, _, name in passages if name in blocks}
    if not any(run.writer.reference is not None for name in named for run in authored(blocks[name]).runs):
        return []
    try:
        accepted = [item for item in accepted_text(project, owner, snapshot) if item.is_unedited]
    except ThreadError:
        unchecked.add(UncheckedCode.WRITERS_UNREADABLE, _STORE)
        return []
    notices: list[dict[str, object]] = []
    printed = {path: tex.splitlines() for path, tex in printed_sources(sources, {path for path, *_ in passages}).items()}
    for path, line, end, name in passages:
        words = _words("\n".join(printed[path][line:end]))
        for item in accepted:
            if item.block_id == name and (ranges := _in_paper(item, blocks[name].text, words)):
                assert item.source.accepted is not None
                notices.append({
                    "code": NoticeCode.AGENT_TEXT_NOT_EDITED.value, "label": "Agent text, not edited",
                    "file": path, "line": line, "location": f"{path}:{line}", "target": name,
                    "detail": {
                        "page_id": item.page_id, "ranges": ranges,
                        "accepted": datetime.fromtimestamp(item.source.accepted, UTC).isoformat(),
                    },
                })
    return notices
