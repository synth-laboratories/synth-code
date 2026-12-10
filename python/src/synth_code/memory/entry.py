"""One memory entry: a Markdown file with typed frontmatter.

    ---
    id: cost-preference
    kind: preference
    title: Prefer the cheaper model for sweeps
    tags: [cost, models]
    supersedes: old-cost-preference
    ---
    Body in Markdown.

Frontmatter is a closed set of keys; unknown keys, duplicate keys and missing required
keys refuse typed with `memory_entry_invalid`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .errors import MemoryEntryInvalid, MemoryStage

__all__ = ["Entry", "EntryId", "decode_entry", "encode_entry"]

_FENCE = "---"
_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
_TAG = re.compile(r"^[A-Za-z0-9_.-]+$")
_REQUIRED = ("id", "kind", "title")
_OPTIONAL = ("tags", "supersedes")


@dataclass(frozen=True, slots=True)
class EntryId:
    value: str

    def __post_init__(self) -> None:
        if not _ID.match(self.value) or ".." in self.value:
            raise MemoryEntryInvalid(MemoryStage.DECODE, f"invalid entry id {self.value!r}")

    def __str__(self) -> str:
        return self.value

    @property
    def filename(self) -> str:
        return f"{self.value}.md"


@dataclass(frozen=True, slots=True)
class Entry:
    id: EntryId
    kind: str
    title: str
    body: str
    tags: tuple[str, ...] = field(default=())
    supersedes: EntryId | None = None

    def __post_init__(self) -> None:
        if not _ID.match(self.kind):
            raise MemoryEntryInvalid(MemoryStage.ENCODE, f"invalid kind {self.kind!r}")
        if not self.title.strip() or "\n" in self.title:
            raise MemoryEntryInvalid(MemoryStage.ENCODE, "title must be one non-empty line")
        for tag in self.tags:
            if not _TAG.match(tag):
                raise MemoryEntryInvalid(MemoryStage.ENCODE, f"invalid tag {tag!r}")


def encode_entry(entry: Entry) -> str:
    lines = [_FENCE, f"id: {entry.id}", f"kind: {entry.kind}", f"title: {entry.title.strip()}"]
    if entry.tags:
        lines.append(f"tags: [{', '.join(entry.tags)}]")
    if entry.supersedes is not None:
        lines.append(f"supersedes: {entry.supersedes}")
    lines.append(_FENCE)
    body = entry.body.rstrip("\n")
    return "\n".join(lines) + "\n" + (body + "\n" if body else "")


def _tags(raw: str) -> tuple[str, ...]:
    if not (raw.startswith("[") and raw.endswith("]")):
        raise MemoryEntryInvalid(MemoryStage.DECODE, f"tags must be a [a, b] list, got {raw!r}")
    inner = raw[1:-1].strip()
    return tuple(part.strip() for part in inner.split(",")) if inner else ()


def decode_entry(text: str, *, source: str) -> Entry:
    lines = text.split("\n")
    if not lines or lines[0] != _FENCE:
        raise MemoryEntryInvalid(MemoryStage.DECODE, f"{source}: missing frontmatter fence")
    try:
        end = lines.index(_FENCE, 1)
    except ValueError:
        raise MemoryEntryInvalid(MemoryStage.DECODE, f"{source}: unterminated frontmatter") from None
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _REQUIRED + _OPTIONAL:
            raise MemoryEntryInvalid(MemoryStage.DECODE, f"{source}: unknown frontmatter line {line!r}")
        if key in fields:
            raise MemoryEntryInvalid(MemoryStage.DECODE, f"{source}: duplicate key {key!r}")
        fields[key] = value.strip()
    missing = [key for key in _REQUIRED if not fields.get(key)]
    if missing:
        raise MemoryEntryInvalid(MemoryStage.DECODE, f"{source}: missing {', '.join(missing)}")
    supersedes = fields.get("supersedes")
    return Entry(
        id=EntryId(fields["id"]),
        kind=fields["kind"],
        title=fields["title"],
        body="\n".join(lines[end + 1:]).rstrip("\n"),
        tags=_tags(fields["tags"]) if "tags" in fields else (),
        supersedes=EntryId(supersedes) if supersedes else None,
    )
