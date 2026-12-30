"""What a TeX build holds that its person has not approved yet (SUB-883).

An approved build stands for its tools, its options and its inputs. The person's own saves carry the
approval on to the saved text; a change by an agent or another program does not.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from enum import StrEnum
from pathlib import Path
from typing import TypedDict

from .notebook_paper import _read_json

__all__ = ["Ask", "AskKind", "unapproved"]

_OPTIONS = ("toolchain", "timeout_seconds", "shell_escape")


class AskKind(StrEnum):
    FIRST_BUILD = "first_build"
    TOOL = "tool"
    OPTION = "option"
    CLAIMS = "claims"
    INPUT_ADDED = "input_added"
    INPUT_REMOVED = "input_removed"
    INPUT_CHANGED = "input_changed"


class Ask(TypedDict):
    kind: AskKind
    name: str


def _saves(state: Path, since_ns: int) -> dict[str, dict[str, set[str]]]:
    """For each path, the texts that the person's own saves and undos have joined since then."""
    joined: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for record_path in state.glob("edit-*.json"):
        record = _read_json(record_path)
        # Use the build clock. Filesystem timestamps may lag it or change on a copy.
        # Older receipts have no reliable way to prove the save followed this build.
        completed = record.get("completed_at_ns")
        if record["state"] not in ("applied", "undone") or type(completed) is not int or completed < since_ns:
            continue
        texts = joined[record["path"]]
        texts[record["before"]].add(record["after"])
        texts[record["after"]].add(record["before"])
    return joined


def _reaches(texts: Mapping[str, set[str]], start: str, goal: str) -> bool:
    seen, waiting = {start}, [start]
    while waiting:
        found = texts.get(waiting.pop(), set()) - seen
        seen |= found
        waiting.extend(found)
    return goal in seen


def unapproved(state: Path, selected: Mapping, receipts: Iterable[Mapping]) -> list[Ask]:
    """Empty when the last build of this root and engine approved everything `selected` will use."""
    same = [
        item for item in receipts
        if all(item.get(key) == selected[key] for key in ("project_id", "root", "engine"))
    ]
    if not same:
        return [Ask(kind=AskKind.FIRST_BUILD, name=selected["root"])]
    last = max(same, key=lambda item: item["started_at_ns"])
    asks = [Ask(kind=AskKind.OPTION, name=key) for key in _OPTIONS if last.get(key) != selected[key]]
    asks += [
        Ask(kind=AskKind.TOOL, name=name)
        for name in sorted({*last["tools"], *selected["tools"]})
        if last["tools"].get(name) != selected["tools"].get(name)
    ]
    if last.get("claim_review") != selected["claim_review"] and selected["claim_review"]:
        asks.append(Ask(kind=AskKind.CLAIMS, name=selected["root"]))
    before, after = last["inputs"], selected["inputs"]
    asks += [Ask(kind=AskKind.INPUT_ADDED, name=path) for path in sorted(after.keys() - before.keys())]
    asks += [Ask(kind=AskKind.INPUT_REMOVED, name=path) for path in sorted(before.keys() - after.keys())]
    changed = [path for path in sorted(before.keys() & after.keys()) if before[path] != after[path]]
    if changed:
        saves = _saves(state, last["started_at_ns"])
        asks += [
            Ask(kind=AskKind.INPUT_CHANGED, name=path)
            for path in changed
            if not _reaches(saves.get(path, {}), before[path], after[path])
        ]
    return asks
