"""When a version of the project was made, and what it changed on a page. Both come from the record of its save."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from . import notebook_project as nb_proj
from .notebook_project import Page, ProjectSnapshot

__all__ = ("VersionChange", "VersionRecord", "page_change", "version_records")

_RECORD_RE = re.compile(r"^applied-.+\.json$")


class VersionChange(StrEnum):
    PAGE_ADDED = "page_added"
    RENAMED = "renamed"
    LINES_ADDED = "lines_added"
    LINES_REMOVED = "lines_removed"
    LINES_MOVED = "lines_moved"
    EDITED = "edited"
    OTHER_PAGE = "other_page"


@dataclass(frozen=True, slots=True)
class VersionRecord:
    """The save that made a version. The record is written once, so its file has the time of the save."""

    base: str
    made_at: str


def version_records(directory: int, limit: int) -> dict[str, VersionRecord]:
    """The latest LIMIT saves, by the revision each made. An older version, or one from a copy, has none."""
    with os.scandir(directory) as entries:
        files = [
            (entry.stat(follow_symlinks=False).st_mtime_ns, entry.name)
            for entry in entries if _RECORD_RE.fullmatch(entry.name)
        ]
    records = {}
    for written, name in sorted(files)[-limit:]:
        data = nb_proj._parse(nb_proj._read(directory, name))
        record = nb_proj._fields(data, {"base_revision", "candidate_revision"})
        made_at = datetime.fromtimestamp(written / 1e9, tz=UTC).isoformat()
        records[record["candidate_revision"]] = VersionRecord(record["base_revision"], made_at)
    return records


def page_change(
    record: VersionRecord | None, versions: Mapping[str, ProjectSnapshot], version: ProjectSnapshot, page_id: str
) -> VersionChange | None:
    """What VERSION did to the page. None when the version before it is not known."""
    if record is None or (base := versions.get(record.base)) is None:
        return None
    before, after = (next((page for page in item.pages if page.id == page_id), None) for item in (base, version))
    if after is None:
        return None
    if before is None:
        return VersionChange.PAGE_ADDED
    if before == after:
        return VersionChange.OTHER_PAGE
    changes = _changes(before, after)
    return changes[0] if len(changes) == 1 else VersionChange.EDITED


def _changes(before: Page, after: Page) -> list[VersionChange]:
    old, new = ({block.id: block for block in page.blocks} for page in (before, after))
    found = {
        VersionChange.RENAMED: before.title != after.title,
        VersionChange.LINES_ADDED: bool(new.keys() - old.keys()),
        VersionChange.LINES_REMOVED: bool(old.keys() - new.keys()),
        VersionChange.LINES_MOVED: [line for line in old if line in new] != [line for line in new if line in old],
        VersionChange.EDITED: any(new[line] != block for line, block in old.items() if line in new),
    }
    return [change for change, there in found.items() if there]
